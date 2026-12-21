import base64
import binascii
import hashlib
import hmac
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

import requests
from cachetools import TTLCache
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import settings


logger = logging.getLogger(__name__)


bearer_scheme = HTTPBearer(auto_error=False)

TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

# Avoids a call to Google on every API request. Worst-case delay before a
# revoked token is noticed is the TTL.
_token_cache: TTLCache = TTLCache(maxsize=10_000, ttl=300)
# Tokens Google rejected, by their hash, with the answer: a client that
# keeps sending one is answered without asking Google again.
_rejected_tokens: TTLCache = TTLCache(maxsize=10_000, ttl=60)
# TTLCache is not thread-safe, and sync routes run on many threads.
_cache_lock = threading.Lock()
# Calls to Google at once in this process. Each holds one of the threads
# every sync route shares for up to its timeout, so tokens this process has
# not seen, sent faster than Google answers them, are refused at once
# instead of leaving no thread for the others.
GOOGLE_CHECKS = 8
_google_checks = threading.BoundedSemaphore(GOOGLE_CHECKS)


SERVER_PASSWORD_HEADER = "X-Server-Password"
# Probes from Docker and scripts/server.py, which do not know the password.
# /metrics checks a token of its own.
# Stripe's webhooks, which are signed, and the page it sends a buyer's browser
# back to, which holds nothing: neither can send the password.
STRIPE_WEBHOOK_PATH = "/api/billing/stripe/webhook"
PASSWORD_FREE_PATHS = {"/health", "/ready", "/metrics"}
STRIPE_PATHS = {STRIPE_WEBHOOK_PATH, "/api/billing/stripe/return"}


def server_password_required(path: str) -> bool:
    if settings.secrets.server_password is None or path in PASSWORD_FREE_PATHS:
        return False
    return not (settings.billing.stripe and path in STRIPE_PATHS)


def _basic_auth_password(authorization: str | None) -> str | None:
    scheme, _, encoded = (authorization or "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None
    # The username is ignored.
    return decoded.partition(":")[2]


def server_password_matches(headers) -> bool:
    """The password from the X-Server-Password header, which works next to a
    Google bearer token, or from HTTP Basic auth with any username, which
    makes browsers prompt for it."""
    expected = settings.secrets.server_password.get_secret_value().encode("utf-8")
    candidates = [headers.get(SERVER_PASSWORD_HEADER), _basic_auth_password(headers.get("authorization"))]
    return any(
        candidate is not None and hmac.compare_digest(candidate.encode("utf-8"), expected)
        for candidate in candidates
    )


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str
    email: str


def google_allowed_client_ids() -> set[str]:
    return {client_id.strip() for client_id in settings.auth.client_ids if client_id.strip()}


def google_oauth_client_ids() -> list[str]:
    return list(settings.auth.client_ids)


def _unavailable(error: Exception) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="Google authentication service is unavailable",
    )


def verify_google_access_token(token: str) -> dict[str, Any]:
    allowed_client_ids = google_allowed_client_ids()
    if not allowed_client_ids:
        raise HTTPException(
            status_code=503,
            detail="Google authentication is not configured",
        )
    
    with _cache_lock:
        info = _token_cache.get(token)
    if info is None:
        info = _checked_with_google(token, allowed_client_ids)

    now = time.time()
    expires_at = int(info.get("exp", 0))
    if expires_at <= now:
        with _cache_lock:
            _token_cache.pop(token, None)
        raise HTTPException(
            status_code=401,
            detail="Google authentication token has expired",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Test-only: reject tokens older than N seconds (age estimated from exp).
    # age = now - (expires_at - 3600)
    # print(f"Token age: {age:.1f} seconds")
    # if age > 60:
    #     raise HTTPException(
    #         status_code=401,
    #         detail="Google authentication token is too old",
    #         headers={"WWW-Authenticate": "Bearer"},
    #     )
    #
    return info


def _checked_with_google(token: str, allowed_client_ids: set[str]) -> dict[str, Any]:
    """The token's info from Google, remembered either way: as valid for
    _token_cache's time, or as rejected (401) for _rejected_tokens'. An
    outage is not remembered."""
    digest = hashlib.sha256(token.encode()).digest()
    with _cache_lock:
        rejected = _rejected_tokens.get(digest)
    if rejected is not None:
        detail, headers = rejected
        raise HTTPException(status_code=401, detail=detail, headers=headers)
    if not _google_checks.acquire(blocking=False):
        raise HTTPException(
            status_code=503,
            detail="Google authentication service is busy; try again shortly",
            headers={"Retry-After": "2"},
        )
    try:
        info = _fetch_token_info(token, allowed_client_ids)
    except HTTPException as error:
        if error.status_code == 401:
            with _cache_lock:
                _rejected_tokens[digest] = (error.detail, error.headers)
        raise
    finally:
        _google_checks.release()
    with _cache_lock:
        _token_cache[token] = info
    return info


def _fetch_token_info(token: str, allowed_client_ids: set[str]) -> dict[str, Any]:
    try:
        response = requests.get(
            TOKENINFO_URL,
            params={"access_token": token},
            timeout=5,
        )
    except requests.RequestException as error:
        raise _unavailable(error) from error
    
    if response.status_code in (400, 401):
        raise HTTPException(
            status_code=401,
            detail="Invalid Google authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not response.ok:
        raise _unavailable(RuntimeError(f"tokeninfo returned {response.status_code}"))

    info: dict[str, Any] = response.json()

    # SECURITY: the token must have been issued to one of OUR clients.
    if info.get("aud") not in allowed_client_ids:
        raise HTTPException(
            status_code=401,
            detail="Google authentication token was not issued for this app",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        info["exp"] = int(info["exp"])
    except (KeyError, TypeError, ValueError) as error:
        logger.warning("Token info missing or invalid exp field")
        raise HTTPException(status_code=401, detail="Invalid Google authentication token") from error

    # tokeninfo includes `sub` when the openid scope was granted. Fall back to userinfo if not.
    if not info.get("sub"):
        try:
            userinfo = requests.get(
                USERINFO_URL,
                headers={"Authorization": f"Bearer {token}"},
                timeout=5,
            )
        except requests.RequestException as error:
            raise _unavailable(error) from error
        if userinfo.status_code in (400, 401):
            logger.warning("Userinfo request rejected with status %s", userinfo.status_code)
            raise HTTPException(status_code=401, detail="Invalid Google authentication token")
        if not userinfo.ok:
            raise _unavailable(RuntimeError(f"userinfo returned {userinfo.status_code}"))
        userinfo_data = userinfo.json()
        info["sub"] = userinfo_data.get("sub")
        if not info.get("email"):
            info["email"] = userinfo_data.get("email")
        if "email_verified" not in info:
            info["email_verified"] = userinfo_data.get("email_verified")

    if not info.get("sub"):
        raise HTTPException(
            status_code=401,
            detail="Google authentication token has no subject",
        )

    if info.get("email_verified") is not True and str(info.get("email_verified")).lower() != "true":
        raise HTTPException(status_code=401, detail="Google authentication email is not verified")

    return info


def signed_in_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> AuthenticatedUser | None:
    """The Google account a request signs in with, also on a server without
    billing, where nothing else asks; None without one, or while Google
    sign-in is not set up. A token given must be valid."""
    if credentials is None or credentials.scheme.lower() != "bearer" or not google_allowed_client_ids():
        return None
    info = verify_google_access_token(credentials.credentials)
    email = info.get("email")
    if not isinstance(email, str) or not email.strip():
        raise HTTPException(status_code=401, detail="Google authentication token has no email")
    return AuthenticatedUser(user_id=str(info["sub"]), email=email.strip().lower())


def current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> AuthenticatedUser | None:
    if not settings.billing.enabled:
        return None

    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=401,
            detail="Bearer Google authentication is required when billing is enabled",
            headers={"WWW-Authenticate": "Bearer"},
        )

    info = verify_google_access_token(credentials.credentials)
    email = info.get("email")
    if not isinstance(email, str) or not email.strip():
        raise HTTPException(status_code=401, detail="Google authentication token has no email")
    return AuthenticatedUser(user_id=str(info["sub"]), email=email.strip().lower())