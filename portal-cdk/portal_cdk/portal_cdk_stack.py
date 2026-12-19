import os
from constructs import Construct
from urllib.parse import urlparse
import pathlib
import base64
import json
import sys

# Add lambda_main as a lookup for importing modules labs
sys.path.insert(0, "./lambda_main/")

from aws_cdk import (
    Duration,
    Stack,
    aws_lambda,
    CfnOutput,
    RemovalPolicy,
    aws_cognito as cognito,
    aws_apigatewayv2 as apigwv2,
    aws_certificatemanager as acm,
    aws_dynamodb as dynamodb,
    aws_ses as ses,
    aws_apigatewayv2_integrations as apigwv2_integrations,
    aws_s3 as s3,
    aws_s3_deployment as s3deploy,
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_iam as iam,
    aws_secretsmanager as secretsmanager,
    aws_logs as logs,
    SecretValue,
)
from aws_solutions_constructs.aws_lambda_dynamodb import LambdaToDynamoDB

from util.labs import LAB_CONFIGS

LAMBDA_RUNTIME = aws_lambda.Runtime.PYTHON_3_13

CWD = pathlib.Path(__file__).parent

# I'd like to see this get spun off into CodeAsConfig collocated with the portal code.


def image_to_encoded_bytes(image_path: str) -> str | None:
    """
    Opens an image file and returns its content as a bytes object.

    Args:
        image_path (str): The path to the image file.

    Returns:
        str: The base64-encoded content of the image file.
    """
    try:
        with open(image_path, "rb") as f:
            image_bytes = f.read()
        return base64.b64encode(image_bytes).decode("utf-8")
    except FileNotFoundError:
        print(f"Error: The file '{image_path}' was not found.")
        raise
    except Exception as e:
        print(f"An error occurred: {e}")
        raise


class PortalCdkStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        vars: dict,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        ##################
        ## Lambda Stuff ##
        ##################
        ## Get the powertools arn from:
        # https://docs.powertools.aws.dev/lambda/python/latest/
        ## Import it with CDK:
        # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_lambda.LayerVersion.html#static-fromwbrlayerwbrversionwbrarnscope-id-layerversionarn
        python_version = LAMBDA_RUNTIME.name.lower().replace(".", "")  # pylint: disable=no-member
        powertools_layer = aws_lambda.LayerVersion.from_layer_version_arn(
            self,
            "LambdaPowertoolsLayer",
            f"arn:aws:lambda:{self.region}:017000801446:layer:AWSLambdaPowertoolsPythonV3-{python_version}-x86_64:7",
        )

        # Provide installs from lambda/requirements.txt
        requirements_layer = aws_lambda.LayerVersion(
            self,
            "RequirementsLayer",
            # /tmp/.build/lambda/ is make in the Makefile @ bundle-deps
            code=aws_lambda.Code.from_asset("/tmp/.build/lambda/"),
            compatible_runtimes=[LAMBDA_RUNTIME],
        )

        # https://constructs.dev/packages/@aws-solutions-constructs/aws-lambda-dynamodb/v/2.84.0?lang=python
        lambda_dynamo = LambdaToDynamoDB(
            self,
            "test_lambda_dynamodb_stack",
            lambda_function_props=aws_lambda.FunctionProps(
                code=aws_lambda.Code.from_asset("lambda_main"),
                description=f"Powertools API with Dynamo ({construct_id})",
                runtime=LAMBDA_RUNTIME,
                handler="main.lambda_handler",
                layers=[powertools_layer, requirements_layer],
                memory_size=1769,
                timeout=Duration.seconds(10),
                environment={
                    "POWERTOOLS_SERVICE_NAME": "APP",
                    "DEBUG": str(vars["deploy_prefix"] != "prod").lower(),
                    "IS_PROD": str(
                        os.getenv("IS_PROD", "false").lower() == "true"
                    ).lower(),
                    "SES_EMAIL": str(os.getenv("SES_EMAIL")),
                    "SES_DOMAIN": str(os.getenv("SES_DOMAIN")),
                    "CALENDAR_URL": str(os.getenv("CALENDAR_URL")),
                },
            ),
            # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_dynamodb.TableProps.html
            dynamo_table_props=dynamodb.TableProps(
                partition_key=dynamodb.Attribute(
                    name="username",
                    type=dynamodb.AttributeType.STRING,
                ),
                deletion_protection=bool(vars["deploy_prefix"] == "prod"),
                # Default removal_policy is always RETAIN:
                removal_policy=(
                    RemovalPolicy.RETAIN
                    if vars["deploy_prefix"] == "prod"
                    else RemovalPolicy.DESTROY
                ),
            ),
        )
        # Need to do this after, since doing it inside lambda_dynamo would be a circular dependency:
        lambda_dynamo.lambda_function.add_environment(
            "DYNAMO_TABLE_USER_NAME", lambda_dynamo.dynamo_table.table_name
        )

        # Another table to hold labs
        labs_table = dynamodb.Table(
            self,
            "LabsTable",
            partition_key=dynamodb.Attribute(
                name="labname",
                type=dynamodb.AttributeType.STRING,
            ),
            deletion_protection=bool(vars["deploy_prefix"] == "prod"),
            # Default removal_policy is always RETAIN:
            removal_policy=(
                RemovalPolicy.RETAIN
                if vars["deploy_prefix"] == "prod"
                else RemovalPolicy.DESTROY
            ),
        )
        # Allow access from Lambda
        labs_table.grant_full_access(lambda_dynamo.lambda_function)
        lambda_dynamo.lambda_function.add_environment(
            "DYNAMO_TABLE_LAB_NAME", labs_table.table_name
        )

        # Another table to hold access requests
        reqs_table = dynamodb.Table(
            self,
            "RequestsTable",
            partition_key=dynamodb.Attribute(
                name="labname",
                type=dynamodb.AttributeType.STRING,
            ),
            sort_key=dynamodb.Attribute(
                name="username", type=dynamodb.AttributeType.STRING
            ),
            deletion_protection=bool(vars["deploy_prefix"] == "prod"),
            # Default removal_policy is always RETAIN:
            removal_policy=(
                RemovalPolicy.RETAIN
                if vars["deploy_prefix"] == "prod"
                else RemovalPolicy.DESTROY
            ),
        )
        # Allow access from Lambda
        reqs_table.grant_full_access(lambda_dynamo.lambda_function)
        lambda_dynamo.lambda_function.add_environment(
            "DYNAMO_TABLE_REQ_NAME", reqs_table.table_name
        )

        ### Integration is after the request is validated:
        # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_apigatewayv2_integrations.HttpLambdaIntegration.html
        lambda_integration = apigwv2_integrations.HttpLambdaIntegration(
            # Added construct_id so we can tell them apart in the console:
            f"LambdaIntegration-{construct_id}",
            lambda_dynamo.lambda_function,
        )

        ###########################
        ## A basic http api for now. A more complex example at:
        # https://github.com/asfadmin/ApigatewayV2/blob/main/apigateway_v2/aws_powertools_lambda_stack.py

        # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_apigatewayv2.HttpApi.html
        http_api = apigwv2.HttpApi(
            self,
            "HttpApiPowertools",
            description=f"Http API ({construct_id})",
            default_integration=lambda_integration,
        )

        ## And a basic CloudFront Endpoint:
        # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cloudfront-readme.html#from-an-http-endpoint

        # Only provide custom domain properties if they're provided.
        if os.getenv("SSL_CERT_ARN") and os.getenv("DEPLOY_DOMAINS"):
            certificate = acm.Certificate.from_certificate_arn(
                self, "Certificate", os.getenv("SSL_CERT_ARN")
            )
            domain_names = os.getenv("DEPLOY_DOMAINS").replace(" ", "").split(",")
            custom_domain_args = {
                "certificate": certificate,
                "domain_names": domain_names,
            }
        else:
            custom_domain_args = {}

        error_bucket = s3.Bucket(
            self,
            "ErrorPages",
            removal_policy=RemovalPolicy.DESTROY,
            versioned=False,
        )

        # Deploy error pages to bucket, in portal-cdk directory
        s3deploy.BucketDeployment(
            self,
            "DeployErrorFile",
            sources=[s3deploy.Source.asset("./lambda_main/static/html")],
            destination_bucket=error_bucket,
            content_type="text/html",
            content_disposition="inline",
        )

        # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cloudfront.Distribution.html
        portal_cloudfront = cloudfront.Distribution(
            self,
            "CloudFront-Portal",
            comment=f"To API Gateway ({construct_id})",  # No idea why this isn't just called description....
            # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cloudfront.BehaviorOptions.html
            default_behavior=cloudfront.BehaviorOptions(
                # This can't contain a colon, but 'str.replace("https://", "")' doesn't work on tokens....
                # Need to craft the origin manually:
                origin=origins.HttpOrigin(
                    f"{http_api.http_api_id}.execute-api.{self.region}.amazonaws.com"
                ),
                origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
                cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                response_headers_policy=cloudfront.ResponseHeadersPolicy.CORS_ALLOW_ALL_ORIGINS_WITH_PREFLIGHT_AND_SECURITY_HEADERS,
            ),
            additional_behaviors={
                "/error*.html": cloudfront.BehaviorOptions(
                    origin=origins.S3Origin(error_bucket),
                    origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                    viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.ALLOW_ALL,
                    allowed_methods=cloudfront.AllowedMethods.ALLOW_GET_HEAD,
                    cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                    response_headers_policy=cloudfront.ResponseHeadersPolicy.CORS_ALLOW_ALL_ORIGINS_WITH_PREFLIGHT,
                ),
            },
            error_responses=[
                cloudfront.ErrorResponse(
                    http_status=500,
                    response_page_path="/error.html",
                    response_http_status=503,
                    ttl=Duration.minutes(5),
                ),
                cloudfront.ErrorResponse(
                    http_status=503,
                    response_page_path="/error.html",
                    response_http_status=503,
                    ttl=Duration.minutes(5),
                ),
            ],
            **custom_domain_args,
        )

        # Host name for all redirects
        primary_host = (
            custom_domain_args["domain_names"][0]
            if "domain_names" in custom_domain_args
            else portal_cloudfront.distribution_domain_name
        )

        primary_domain_or_api_gateway = (
            custom_domain_args["domain_names"][0]
            if "domain_names" in custom_domain_args
            else f"{http_api.http_api_id}.execute-api.{self.region}.amazonaws.com"
        )

        crypto_remediation_arns = []
        # Loop over Labs and add proxy behaviors
        for lab in LAB_CONFIGS.values():
            parsed_url = urlparse(lab.deployment_url)
            # https://docs.aws.amazon.com/cdk/api/v2/python/aws_cdk.aws_cloudfront_origins/HttpOrigin.html
            lab_origin = origins.HttpOrigin(
                parsed_url.netloc + parsed_url.path,
                protocol_policy=cloudfront.OriginProtocolPolicy.HTTP_ONLY,
                custom_headers={
                    # This is the external value we want the cluster to talk back to us at
                    "return-path": primary_domain_or_api_gateway,
                },
            )
            if lab.crypto_remediation_role_arn:
                crypto_remediation_arns.append(lab.crypto_remediation_role_arn)

            # LAB_SHORT_NAME, LAB_DOMAIN
            portal_cloudfront.add_behavior(
                path_pattern=f"/lab/{lab.short_lab_name}/*",
                origin=lab_origin,
                origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
                cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                response_headers_policy=cloudfront.ResponseHeadersPolicy.CORS_ALLOW_ALL_ORIGINS_WITH_PREFLIGHT,
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.ALLOW_ALL,
            )

        # Hub endpoint
        http_api.add_routes(
            path="/portal",
            methods=[apigwv2.HttpMethod.ANY],
            integration=lambda_integration,
        )

        ## Custom log group for User IP CloudWatch logs
        # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_logs.LogGroup.html
        user_ip_filter_indexes = logs.FieldIndexPolicy(
            fields=["username", "ip_address", "country_code", "access_roles"]
        )

        user_ip_log_group = logs.LogGroup(
            self,
            "UserActivityLogGroup",
            log_group_name=f"/aws/lambda/{construct_id}-user-activity",
            field_index_policies=[user_ip_filter_indexes],
            retention=logs.RetentionDays.ONE_YEAR,
            removal_policy=(
                RemovalPolicy.RETAIN
                if vars["deploy_prefix"] == "prod"
                else RemovalPolicy.DESTROY
            ),
        )
        user_ip_log_group.grant_write(lambda_dynamo.lambda_function)
        user_ip_log_group.grant_read(lambda_dynamo.lambda_function)
        user_ip_log_group.grant(
            lambda_dynamo.lambda_function,
            "logs:StartQuery",
            "logs:StopQuery",
            "logs:GetQueryResults",
        )

        lambda_dynamo.lambda_function.add_environment(
            "USER_IP_LOGS_GROUP_NAME", user_ip_log_group.log_group_name
        )

        user_ip_log_stream = logs.LogStream(
            self,
            "UserActivityLogStream",
            log_group=user_ip_log_group,
            # the properties below are optional
            removal_policy=(
                RemovalPolicy.RETAIN
                if vars["deploy_prefix"] == "prod"
                else RemovalPolicy.DESTROY
            ),
        )

        lambda_dynamo.lambda_function.add_environment(
            "USER_IP_LOGS_STREAM_NAME", user_ip_log_stream.log_stream_name
        )

        ## Our Email Identity in SES:
        # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_ses.EmailIdentity.html
        # The domain must be verified in SES
        ses_identity_domain = ses.EmailIdentity.from_email_identity_name(
            self,
            "ImportedSESEmailIdentityDomain",
            vars["ses_domain"],
        )
        ses_identity_domain.grant_send_email(lambda_dynamo.lambda_function)

        lambda_dynamo.lambda_function.role.add_to_policy(
            iam.PolicyStatement(
                actions=["ses:SendEmail"],
                resources=[f"arn:aws:ses:{self.region}:{self.account}:identity/*"],
            )
        )

        ## Cognito Lambda Endpoint for Signup:
        # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_lambda.Function.html
        lambda_cognito_signup = aws_lambda.Function(
            self,
            "LambdaCognitoSignup",
            code=aws_lambda.Code.from_asset("lambda_signup"),
            description=f"Lambda for Cognito Signup ({construct_id})",
            runtime=LAMBDA_RUNTIME,
            handler="main.lambda_handler",
        )

        # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.UserPool.html
        ### NOTE: To change these settings, you HAVE to delete and re-create the stack :(
        user_pool = cognito.UserPool(
            self,
            "UserPool",
            user_pool_name=f"Portal Userpool - {vars['deploy_prefix']}",
            # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.StandardAttributes.html
            standard_attributes=cognito.StandardAttributes(
                # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.StandardAttribute.html
                # All users must have an email:
                email=cognito.StandardAttribute(
                    required=True,
                    mutable=True,
                ),
            ),
            custom_attributes={
                "mfa_reset_code": cognito.StringAttribute(
                    min_len=10, max_len=10, mutable=True
                ),
                "mfa_reset_date": cognito.DateTimeAttribute(mutable=True),
            },
            # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.UserPoolEmail.html
            # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.UserPoolSESOptions.html
            email=cognito.UserPoolEmail.with_ses(
                from_email=f"admin@{ses_identity_domain.email_identity_name}",
                reply_to=vars["ses_email"],
                from_name="ASF OpenScienceLab",
                ses_verified_domain=ses_identity_domain.email_identity_name,
            ),
            # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.Mfa.html
            mfa=cognito.Mfa.REQUIRED,
            ## The different ways users can get a MFA code:
            # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.MfaSecondFactor.html
            mfa_second_factor=cognito.MfaSecondFactor(sms=False, otp=True, email=False),
            deletion_protection=bool(vars["deploy_prefix"] == "prod"),
            # Default removal_policy is always RETAIN:
            removal_policy=(
                RemovalPolicy.RETAIN
                if vars["deploy_prefix"] == "prod"
                else RemovalPolicy.DESTROY
            ),
            ## Let users create accounts:
            self_sign_up_enabled=True,
            ## This is where we can customize info in verification emails/text:
            # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.UserVerificationConfig.html
            user_verification=cognito.UserVerificationConfig(
                ## Email Body Info, required vars change if VerificationEmailStyle is LINK vs CODE
                # https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pool-settings-message-customizations.html#cognito-user-pool-settings-email-verification-message-customization
                email_body="Welcome to OpenScienceLab!<br><br>Please {##click here to verify your account##}.",
                email_subject="Verify Your OpenScienceLab Account",
                email_style=cognito.VerificationEmailStyle.LINK,
            ),
            ## This is where we can customize info in invitation emails/text:
            # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.UserInvitationConfig.html
            user_invitation=cognito.UserInvitationConfig(
                email_body=f"Hello {{username}},<br><br> Your temporary password is: <code>{{####}}</code><br><br><a href='https://{primary_host}'>Sign in here</a>.",
                email_subject="Your OpenScienceLab Temporary Password",
            ),
            auto_verify=cognito.AutoVerifiedAttrs(
                email=True,
                phone=False,
            ),
            # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.SignInAliases.html
            sign_in_aliases=cognito.SignInAliases(
                email=False,
                phone=False,
                preferred_username=False,
                username=True,
            ),
            sign_in_case_sensitive=False,
            # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.UserPoolTriggers.html#presignup
            lambda_triggers=cognito.UserPoolTriggers(
                pre_sign_up=lambda_cognito_signup,
            ),
        )

        # Add to lambda_main env
        lambda_dynamo.lambda_function.add_environment(
            "USER_POOL_ID", user_pool.user_pool_id
        )

        ## User Pool Client, AKA App Client:
        # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.UserPoolClient.html
        callback_hosts = [
            f"https://{http_api.http_api_id}.execute-api.{self.region}.amazonaws.com",
            f"https://{portal_cloudfront.distribution_domain_name}",
        ]
        if "domain_names" in custom_domain_args:
            for custom_domain in custom_domain_args["domain_names"]:
                callback_hosts.append(f"https://{custom_domain}")

        user_pool_client = user_pool.add_client(
            "UserPoolClient",
            # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.OAuthSettings.html
            o_auth=cognito.OAuthSettings(
                # Where to redirect after log IN:
                callback_urls=[f"{host}/auth" for host in callback_hosts],
                # Where to redirect after log OUT:
                logout_urls=[f"{host}/logout" for host in callback_hosts],
            ),
            auth_flows=cognito.AuthFlow(
                custom=True,
                user_password=True,
            ),
            generate_secret=False,
            # supported_identity_providers=[
            #     cognito.UserPoolClientIdentityProvider.COGNITO
            # ],
        )

        ## User Pool Domain:
        # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.UserPoolDomain.html
        user_pool_domain = user_pool.add_domain(
            "UserPoolDomain",
            # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.UserPoolDomainProps.html
            cognito_domain=cognito.CognitoDomainOptions(
                domain_prefix=construct_id.lower(),
            ),
            managed_login_version=cognito.ManagedLoginVersion.NEWER_MANAGED_LOGIN,
        )

        portal_routes = ("access", "profile", "hub")
        for route in portal_routes:
            # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_apigatewayv2.AddRoutesOptions.html
            http_api.add_routes(
                path=f"/portal/{route}",
                methods=[apigwv2.HttpMethod.ANY],
                integration=lambda_integration,
            )

        ## Manged Cognito Login Styles
        # https://docs.aws.amazon.com/cdk/api/v2/python/aws_cdk.aws_cognito/CfnManagedLoginBranding.html

        with open(CWD / "cognito_ui/managed_ui_settings.json", "r") as f:
            branding_settings: dict = json.load(f)

        osl_logo: str = image_to_encoded_bytes(
            CWD / "cognito_ui/assets/OpenScienceLab_logo_50p.svg"
        )

        # category: # 'FAVICON_ICO'|'FAVICON_SVG'|'EMAIL_GRAPHIC'|'SMS_GRAPHIC'|'AUTH_APP_GRAPHIC'|'PASSWORD_GRAPHIC'|
        #   'PASSKEY_GRAPHIC'|'PAGE_HEADER_LOGO'|'PAGE_HEADER_BACKGROUND'|'PAGE_FOOTER_LOGO'|'PAGE_FOOTER_BACKGROUND'|
        #   'PAGE_BACKGROUND'|'FORM_BACKGROUND'|'FORM_LOGO'|'IDP_BUTTON_ICON',
        branding_assets: list = [
            cognito.CfnManagedLoginBranding.AssetTypeProperty(
                category="PAGE_BACKGROUND",
                color_mode="LIGHT",  # 'LIGHT'|'DARK'|'(broken)DYNAMIC'
                extension="SVG",  # 'ICO'|'JPEG'|'PNG'|'SVG'|'WEBP'
                bytes=osl_logo,
            ),
            cognito.CfnManagedLoginBranding.AssetTypeProperty(
                category="PAGE_BACKGROUND",
                color_mode="DARK",  # 'LIGHT'|'DARK'|'(broken)DYNAMIC'
                extension="SVG",  # 'ICO'|'JPEG'|'PNG'|'SVG'|'WEBP'
                bytes=osl_logo,
            ),
        ]

        _ = cognito.CfnManagedLoginBranding(
            self,
            "MyCfnManagedLoginBranding",
            user_pool_id=user_pool.user_pool_id,
            client_id=user_pool_client.user_pool_client_id,
            assets=branding_assets,
            settings=branding_settings,
            use_cognito_provided_values=False,
            return_merged_resources=False,
        )

        if crypto_remediation_arns:
            # Create a list of ArnPrincipal objects from the ARNs
            arn_principals = [iam.ArnPrincipal(arn) for arn in crypto_remediation_arns]

            # Deconflict names in test/dev with consistant name for prod
            role_name = "Cross-Account-Lambda-To-Cognito"
            if vars["deploy_prefix"].lower() != "prod":
                role_name += f"-{vars['deploy_prefix'].title()}"

            lambda_role = iam.Role(
                self,
                "CrossAccountLambdaToCognito",
                assumed_by=iam.CompositePrincipal(*arn_principals),
                role_name=role_name,
                description="IAM Role for cross account crypto remediation lambda access to cognito",
            )
            lambda_role.add_to_policy(
                iam.PolicyStatement(
                    actions=[
                        "cognito-idp:AdminDisableUser",
                    ],
                    resources=[user_pool.user_pool_arn],
                )
            )

        ### Secrets Manager
        sso_token_secret = secretsmanager.Secret(
            self,
            # The console removes non-alpha stuff, so this'll be 'SSOToken<prefix><RANDOM-HASH>' or something:
            f"SSO-Token-{vars['deploy_prefix'].title()}",
            secret_string_value=SecretValue.unsafe_plain_text(
                "Change me or you will always fail"
            ),
            description=f"({construct_id}) SSO Token required to communicate with Labs",
        )
        print("LOOK HERE")
        print(sso_token_secret)
        print(sso_token_secret.secret_name)
        print(sso_token_secret.node.id)

        lambda_dynamo.lambda_function.add_environment("STACK_REGION", self.region)

        lambda_dynamo.lambda_function.add_environment(
            "DEPLOYMENT_HOSTNAME", primary_host
        )

        # Allow lambda to delete users from cognito
        lambda_dynamo.lambda_function.role.add_to_policy(
            iam.PolicyStatement(
                actions=[
                    "cognito-idp:DescribeUserPool",
                    "cognito-idp:ListUsers",
                    "cognito-idp:AdminInitiateAuth",
                    "cognito-idp:AdminCreateUser",
                    "cognito-idp:AdminDeleteUser",
                    "cognito-idp:AdminGetUser",
                    "cognito-idp:InitiateAuth",
                    "cognito-idp:AdminUpdateUserAttributes",
                    "cognito-idp:AdminDeleteUserAttributes",
                    "cognito-idp:AdminSetUserPassword",
                    "cognito-idp:AdminEnableUser",
                    "cognito-idp:AdminDisableUser",
                ],
                resources=[user_pool.user_pool_arn],
            )
        )

        # Configuration to allow Cognito OAuth2
        lambda_dynamo.lambda_function.add_environment(
            "COGNITO_CLIENT_ID", user_pool_client.user_pool_client_id
        )
        lambda_dynamo.lambda_function.add_environment(
            "COGNITO_POOL_ID", user_pool.user_pool_id
        )
        lambda_dynamo.lambda_function.add_environment(
            "COGNITO_DOMAIN_ID", user_pool_domain.domain_name
        )

        lambda_dynamo.lambda_function.add_environment(
            "SSO_TOKEN_SECRET_NAME", sso_token_secret.secret_name
        )
        # Grant lambda permssion to read secret manager
        sso_token_secret.grant_read(lambda_dynamo.lambda_function)

        lambda_dynamo.lambda_function.add_environment(
            "RECAPTCHA_SECRET_KEY", str(os.getenv("RECAPTCHA_SECRET_KEY"))
        )
        lambda_dynamo.lambda_function.add_environment(
            "RECAPTCHA_SITE_KEY", str(os.getenv("RECAPTCHA_SITE_KEY"))
        )
        lambda_dynamo.lambda_function.add_environment(
            "RECAPTCHA_THRESHOLD", str(os.getenv("RECAPTCHA_THRESHOLD"))
        )

        # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.CfnOutput.html
        CfnOutput(
            self,
            "CloudFrontURL",
            value=f"https://{portal_cloudfront.distribution_domain_name}/portal",
            description="CloudFront URL",
        )

        CfnOutput(
            self,
            "ApiGatewayURL",
            value=f"https://{http_api.http_api_id}.execute-api.{self.region}.amazonaws.com/portal",
            description="ApiGateway URL",
        )

        CfnOutput(
            self,
            "CognitoURL",
            # https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito.SignInUrlOptions.html
            value=user_pool_domain.sign_in_url(
                client=user_pool_client,
                redirect_uri=f"https://{primary_host}/portal",
            ),
            description="Endpoint for Cognito User Pool Domain",
        )

        CfnOutput(
            self,
            "PrimaryHostName",
            value=f"https://{primary_host}",
            description="The primary access URL",
        )

        CfnOutput(
            self,
            "SSO-TOKEN-ARN",
            value=sso_token_secret.secret_full_arn,
            description="ARN of SSO Token",
        )

        CfnOutput(
            self,
            "return-path-whitelist-value",
            value=f"{http_api.http_api_id}.execute-api.{self.region}.amazonaws.com",
            description="The return-path value that needs to be added to Lab whitelists (for non-prod)",
        )

        if crypto_remediation_arns:
            CfnOutput(
                self,
                "Cross-Account-Crypto-Remediation-Role",
                value=lambda_role.role_arn,
                description="IAM Role for cross account crypto remediation lambda access to cognito",
            )
