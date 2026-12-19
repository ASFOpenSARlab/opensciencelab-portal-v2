import json
import os
import datetime
from cachetools import TTLCache

from objs.user import User
from objs.lab import Lab
from util.responses import wrap_response
from util.exceptions import (
    BadSsoToken,
    UserNotFound,
    UserNotLoggedIn,
    UserIsNotAuthorized,
    UserProfileIncomplete,
)
from util.session import current_session, PortalAuth
import util.cognito
from util.exceptions import MalformedRequest
from util.user_ip_logs_stream import send_user_ip_logs, update_user_ip_in_db
from util.log_timer import measure_time
from util.auth_helpers import get_ip_and_country

import requests
import jwt
from jwt.algorithms import RSAAlgorithm
from opensarlab_backend.auth import encryptedjwt
from aws_lambda_powertools.utilities import parameters
from aws_lambda_powertools import Logger
from aws_lambda_powertools.middleware_factory import lambda_handler_decorator

logger = Logger(child=True)

# Refresh token cache, upto 100 items, max life 10mins
REFRESH_CACHE = TTLCache(maxsize=100, ttl=10 * 60)

PORTAL_USER_COOKIE = "portal-username"
COGNITO_JWT_COOKIE = "portal-jwt"

TOKEN_URL = f"{util.cognito.COGNITO_HOST}/oauth2/token"

REVOKE_TOKEN_URL = f"{util.cognito.COGNITO_HOST}/oauth2/revoke"

SSO_TOKEN_SECRET_NAME = os.getenv("SSO_TOKEN_SECRET_NAME")

JWT_VALIDATION = None
USER_PROFILES = {}


def encrypt_data(data: dict | str) -> str:
    # if not SSO_TOKEN_SECRET_NAME:
    #     raise BadSsoToken("SSO_TOKEN_SECRET_NAME is not set")
    sso_token = parameters.get_secret(SSO_TOKEN_SECRET_NAME)
    try:
        return encryptedjwt.encrypt(data, sso_token=sso_token)
    except encryptedjwt.BadTokenException as e:
        msg = "\n".join(
            [
                "Deploy Error, make sure to change the SSO Secret.",
                "(In Secrets: retrieve the value, then the edit button will appear).",
            ]
        )
        raise BadSsoToken(msg) from e


def decrypt_data(data):
    sso_token = parameters.get_secret(SSO_TOKEN_SECRET_NAME)
    return encryptedjwt.decrypt(data, sso_token=sso_token)


def refresh_map_del(refresh_token) -> bool:
    # Delete an item from refesh cache
    if refresh_token in REFRESH_CACHE:
        del REFRESH_CACHE[refresh_token]
    return True


def refresh_map(refresh_token):
    if refresh_token in REFRESH_CACHE:
        tokens = REFRESH_CACHE[refresh_token]
        access_token = tokens["access_token"]
        if validate_jwt(access_token):
            logger.debug("Access token found in refresh map")
            return tokens

    tokens = get_tokens_from_refresh(refresh_token)
    if not tokens.get("access_token"):
        return {}

    access_token = tokens.get("access_token")

    if validate_jwt(access_token):
        # Save new access token to cache
        REFRESH_CACHE[refresh_token] = tokens
        return tokens

    logger.warning("Refresh token missing or invalid")
    return {}


def get_key_validation():
    global JWT_VALIDATION

    if not JWT_VALIDATION:
        public_keys = {}
        logger.debug({"keys": util.cognito.COGNITO_PUBLIC_KEYS_URL})
        with measure_time(service="cognito-direct", action="load jwks"):
            jwks = requests.get(util.cognito.COGNITO_PUBLIC_KEYS_URL).json()
        for jwk in jwks["keys"]:
            kid = jwk["kid"]
            public_keys[kid] = RSAAlgorithm.from_jwk(json.dumps(jwk))

        JWT_VALIDATION = public_keys

    return JWT_VALIDATION


def get_param_from_jwt(jwt_cookie, param_name="username"):
    decoded = jwt.decode(jwt_cookie, options={"verify_signature": False})
    return decoded[param_name]


def validate_jwt(jwt_cookie, aud=None):
    if not jwt_cookie:
        return False

    jwt_validation = get_key_validation()

    try:
        kid = jwt.get_unverified_header(jwt_cookie)["kid"]
        key = jwt_validation[kid]
        return jwt.decode(jwt_cookie, key, audience=aud, algorithms=["RS256"])
    except jwt.exceptions.ExpiredSignatureError:
        username = get_param_from_jwt(jwt_cookie, "username")
        logger.warning(f"Expired Token for user '{username}'")
    except (jwt.exceptions.InvalidSignatureError, jwt.exceptions.DecodeError):
        logger.warning("Invalid JWT Token")

    return False


def get_token_data_and_headers():
    data = {"client_id": util.cognito.COGNITO_CLIENT_ID}
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    return data, headers


def revoke_refresh_token(refresh_token):
    data, headers = get_token_data_and_headers()
    data["token"] = refresh_token
    with measure_time(service="cognito-direct", action="revoke token"):
        response = requests.post(REVOKE_TOKEN_URL, data=data, headers=headers).content
    logger.debug("Revoke token response: %s", response)


def get_tokens_from_refresh(refresh_token):
    data, headers = get_token_data_and_headers()
    data["grant_type"] = "refresh_token"
    data["refresh_token"] = refresh_token

    logger.debug("Refresh Token exchange @ %s w/ %s", TOKEN_URL, data)

    # Attempt to exchange a code for a Token
    with measure_time(service="cognito-direct", action="token exchange"):
        token_data = requests.post(TOKEN_URL, data=data, headers=headers).json()
    logger.debug("post response token_data: %s", token_data)
    if token_data.get("access_token"):
        logger.debug("Successfully converted refresh to access token")
        return token_data

    logger.warning("Refresh token exchange failed: %s", token_data)
    return {}


def validate_code(code, request_host):
    data, headers = get_token_data_and_headers()

    # Non-generic params
    data["grant_type"] = "authorization_code"
    data["code"] = code
    data["redirect_uri"] = f"https://{request_host}/auth"

    logger.debug(
        {
            "exchange-data": data,
            "auth-host": TOKEN_URL,
        }
    )

    # Attempt to exchange a code for a Token
    with measure_time(service="cognito-direct", action="validate token"):
        token_data = requests.post(TOKEN_URL, data=data, headers=headers).json()

    if token_data.get("id_token"):
        return token_data
    else:
        logger.error(
            {
                "token-exchange-error": token_data,
                "code": code,
            }
        )
        return False


def get_set_cookie_header(name, value):
    return {"Set-Cookie": f"{name}={value}"}


def get_jwt_from_token(token, token_name):
    return token[token_name]


def parse_token(token):
    access_token_jwt = token["access_token"]
    id_token_jwt = token["id_token"]
    refresh_token_jwt = token["refresh_token"]

    # Add tokens to TTL Cache
    REFRESH_CACHE[refresh_token_jwt] = token

    logger.debug({"refresh_token": refresh_token_jwt})
    logger.debug({"access_token": access_token_jwt})
    logger.debug({"id_token": id_token_jwt})

    access_token_decoded = validate_jwt(access_token_jwt)

    ### id_token can be decoded with "aud":COGNITO_CLIENT_ID
    # id_token_decoded = validate_jwt(id_token_jwt)

    cookie_headers = []

    # Grab the username from access_token JWT, and encode it
    username = access_token_decoded.get("username", "Unknown")
    if username == "Unknown":
        raise (UserNotFound("Unknown user from decoded access token"))

    username_cookie_value = encrypt_data(username)

    # Format "Set-Cookie" headers
    cookie_headers.append(f"{PORTAL_USER_COOKIE}={username_cookie_value};")
    cookie_headers.append(f"{COGNITO_JWT_COOKIE}={refresh_token_jwt};")

    logger.debug({"set-cookie-headers": cookie_headers})

    # Create and return parsed token
    token_dict = {
        "username": username,
        "cookie_headers": cookie_headers,
    }

    return token_dict


def get_encoded_username_cookie(username):
    # Return portal-compatible username cookie
    return {PORTAL_USER_COOKIE: decrypt_data(username)}


def get_cookies_from_event(event):
    cookies = {}
    if "cookies" not in event:
        return cookies
    for cookie in event["cookies"]:
        cookie_parts = cookie.split("=")
        cookies[cookie_parts[0]] = "=".join(cookie_parts[1:])
    return cookies


def delete_cookies():
    past_date = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=1)
    expires_str = past_date.strftime("%a, %d %b %Y %H:%M:%S GMT")
    cookies = []
    for cookie in [PORTAL_USER_COOKIE, COGNITO_JWT_COOKIE]:
        cookies.append(f"{cookie}=; Expires={expires_str};")

    return cookies


@lambda_handler_decorator
def process_auth(handler, event, context):
    # Before we know who the user is, reset the username key
    logger.remove_keys(["username"])

    # Skip auth for /static/
    request_uri = event.get("rawPath", "/")[0:1000]
    if request_uri.startswith("/static"):
        return handler(event, context)

    # Tag logger with IP/Country
    ip_address, country_code = get_ip_and_country(event)
    logger.append_keys(ip=ip_address)
    logger.append_keys(country_code=country_code)

    # Cookies we care about:
    cookies = get_cookies_from_event(event)
    current_session.auth = PortalAuth()
    current_session.user = None

    if cookies.get(PORTAL_USER_COOKIE):
        portal_username_cookie = cookies.get(PORTAL_USER_COOKIE)
        current_session.auth.portal_username.raw = portal_username_cookie
    else:
        logger.debug(f"No {PORTAL_USER_COOKIE} cookie provided")

    if cookies.get(COGNITO_JWT_COOKIE):
        # jwt_cookie is the Cognito REFRESH token
        jwt_cookie = cookies.get(COGNITO_JWT_COOKIE)
        current_session.auth.cognito.raw = jwt_cookie

        # Attempt to convert REFRESH to ACCESS token
        tokens = refresh_map(jwt_cookie)
        access_token = tokens.get("access_token")
        validated_access_jwt = validate_jwt(access_token)
        validated_id_jwt = validate_jwt(
            tokens.get("id_token"),
            aud=util.cognito.COGNITO_CLIENT_ID,
        )
        logger.debug({"validated_access_jwt": validated_access_jwt})
        logger.debug({"validated_id_jwt": validated_id_jwt})

        if validated_access_jwt:
            jwt_username = validated_access_jwt["username"]
            logger.debug("JWT Username is %s", jwt_username)
            current_session.auth.cognito.decoded = validated_access_jwt
            current_session.auth.cognito.username = jwt_username
            current_session.auth.cognito.email = validated_id_jwt["email"]
            current_session.auth.cognito.valid = True

            # Get User info
            current_session.user = User(username=jwt_username)
            # Check that we have the correct email
            if current_session.user.email != validated_id_jwt["email"]:
                logger.debug(
                    "Setting user %s email to %s",
                    jwt_username,
                    validated_id_jwt["email"],
                )
                current_session.user.email = validated_id_jwt["email"]

    else:
        logger.debug(f"No {COGNITO_JWT_COOKIE} cookie provided")

    # If we know the username, attach it to the logs
    if current_session.auth.cognito.username:
        logger.append_keys(username=current_session.auth.cognito.username)

    # process the actual request
    return handler(event, context)


def require_access(access: list = ["user"], human: bool = False):
    def inner(func):
        def wrapper(*args, **kwargs):
            # app is pulled in from outer scope via a function attribute

            # Check for cookie auth
            username = current_session.auth.cognito.username

            if not username:
                if not human:
                    if current_session.auth.cognito.raw:
                        raise UserNotLoggedIn(message="Session is invalid or expired")
                    else:
                        raise UserNotLoggedIn(message="User not logged in")

                return_path = (
                    current_session.app.current_event.request_context.http.path
                )

                # If a jwt cookie was provided, it must be bad, destroy it
                if current_session.auth.cognito.raw:
                    cookies = delete_cookies()
                    logger.info(f"Deleting bad cookies: {cookies=}")
                else:
                    cookies = []

                next_location = (
                    current_session.app.current_event.query_string_parameters.get(
                        "next_url"
                    )
                )

                if next_location is not None:
                    redirect_location = f"/?return={next_location}"
                else:
                    redirect_location = f"/?return={return_path}"

                return wrap_response(
                    body="User is not logged in",
                    code=302,
                    headers={"Location": redirect_location},
                    cookies=cookies,
                )

            # Makes sure that capture IPs for human endpoints only.
            # Access role is included in log so that we can filter admin traffic
            if human:
                ip_address, country_code = get_ip_and_country(
                    current_session.app.current_event
                )

                if ip_address != "0.0.0.0" and country_code != "ZZ":
                    send_user_ip_logs(
                        **{
                            "ip_address": ip_address,
                            "country_code": country_code,
                            "username": username,
                            "access_roles": ",".join(current_session.user.access),
                        }
                    )
                    update_user_ip_in_db(
                        **{
                            "ip_address": ip_address,
                            "country_code": country_code,
                            "username": username,
                        }
                    )

            # Ensure user has access they are trying to achieve
            if all(role not in current_session.user.access for role in access):
                logger.warning(
                    "User %s attempted to access %s which requires %s access (user has %s Privs)",
                    username,
                    current_session.app.current_event.request_context.http.path,
                    access,
                    ", ".join(current_session.user.access),
                )

                if not human:
                    raise UserIsNotAuthorized(
                        message="User does not have required access"
                    )

                # Send the user back to home base
                return wrap_response(
                    body="User does not have required access",
                    code=302,
                    headers={"Location": "/portal"},
                )

            # Redirect if user flagged to fill profile
            requested_url = current_session.app.current_event.request_context.http.path
            profile_form_url = f"/portal/profile/form/{username}"
            if (
                current_session.user.require_profile_update
                and requested_url != profile_form_url
            ):
                if not human:
                    raise UserProfileIncomplete(message="User must update profile")

                requested_url = profile_form_url
                return wrap_response(
                    body="User must update profile",
                    code=302,
                    headers={"Location": requested_url},
                )
            logger.debug("User %s has %s access", username, access)

            # If we're checking for lab_manager, make sure we're not an admin and are a lab_manager
            if (
                not current_session.user.is_admin()
                and "lab_manager" in current_session.user.access
                and "lab_manager" in access
            ):
                # Get name of lab attempting to be accessed
                shortname = kwargs.get("shortname")

                if not shortname:
                    # Invalid use of lab_manager
                    raise MalformedRequest(
                        "`shortname` must be a parameter for any function that allows `lab_manager`"
                    )

                # Get lab
                lab = Lab(labname=shortname)

                # Make sure the user is a manager of this lab
                if not current_session.user.is_lab_manager(lab):
                    logger.info(
                        f"User {username} attempted to access requests page for lab {shortname}. Does not have permissions"
                    )
                    return wrap_response(
                        body="Redirecting to Portal",
                        headers={"Location": "/portal"},
                        code=302,
                    )

            # Run the endpoint
            return func(*args, **kwargs)

        return wrapper

    return inner
