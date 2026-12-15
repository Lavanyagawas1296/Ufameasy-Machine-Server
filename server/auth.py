"""Browser authentication helpers.

Login sessions and roles live in ``server.security``; this module keeps the
``require_auth`` dependency used across routes and the machine-control unlock
(a second password, required before sending commands to a machine).
"""

from __future__ import annotations

from collections import deque
import hmac
import logging
import os
import threading
import time

import jwt
from fastapi import Cookie, HTTPException, status
from jwt.exceptions import ExpiredSignatureError, InvalidTokenError
from pydantic import BaseModel


from server.security import AUTH_COOKIE_NAME, authenticate_token, session_idle_seconds

CONTROL_COOKIE_NAME = "ufam_control"
logger = logging.getLogger(__name__)
_unlock_failures: dict[tuple[str, str], deque[float]] = {}
_unlock_failures_lock = threading.Lock()


class LoginRequest(BaseModel):
    username: str
    password: str


class ControlUnlockRequest(BaseModel):
    password: str


def jwt_secret() -> str:
    return os.getenv("UFAM_JWT_SECRET", "")


def validate_jwt_secret() -> None:
    if not jwt_secret():
        raise RuntimeError("UFAM_JWT_SECRET must be set before starting the server")


def cookie_secure() -> bool:
    return os.getenv("UFAM_COOKIE_SECURE", "false").lower() in {"1", "true", "yes", "on"}


def _control_idle_seconds() -> int:
    return max(1, int(os.getenv("UFAM_CONTROL_IDLE_MINUTES", "45"))) * 60


def _control_absolute_seconds() -> int:
    return max(1, int(os.getenv("UFAM_CONTROL_ABSOLUTE_HOURS", "12"))) * 60 * 60


def _control_locked() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"code": "CONTROL_LOCKED", "message": "Control unlock required"},
    )


def create_control_token(username: str, absolute_expires_at: int | None = None) -> tuple[str, int]:
    now = int(time.time())
    absolute_expires_at = absolute_expires_at or now + _control_absolute_seconds()
    expires_at = min(now + _control_idle_seconds(), absolute_expires_at)
    token = jwt.encode(
        {"sub": username, "kind": "control", "exp": expires_at, "abs_exp": absolute_expires_at},
        jwt_secret(),
        algorithm="HS256",
    )
    return token, expires_at


def get_control_session(control_token: str | None, username: str) -> dict | None:
    if not control_token:
        return None
    try:
        payload = jwt.decode(control_token, jwt_secret(), algorithms=["HS256"])
        absolute_expires_at = int(payload.get("abs_exp", 0))
        if (
            payload.get("kind") != "control"
            or not hmac.compare_digest(str(payload.get("sub", "")), username)
            or absolute_expires_at <= int(time.time())
        ):
            return None
        return {
            "username": username,
            "absolute_expires_at": absolute_expires_at,
            "expires_at": int(payload["exp"]),
        }
    except (ExpiredSignatureError, InvalidTokenError, TypeError, ValueError):
        return None


def require_control(control_token: str | None, username: str) -> dict:
    session = get_control_session(control_token, username)
    if not session:
        raise _control_locked()
    return session


def request_is_https(request) -> bool:
    """True when the browser used https, directly or via a trusted proxy."""
    forwarded = ""
    if os.getenv("TRUST_PROXY_HEADERS") == "1":
        forwarded = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


def cookie_secure_for(request=None) -> bool:
    """Secure flag for a cookie: forced by UFAM_COOKIE_SECURE, else per request.

    Per request lets the same server set Secure cookies for the https
    (Cloudflare) site while staff on plain-http Tailscale can still log in.
    """
    return cookie_secure() or (request is not None and request_is_https(request))


def refresh_control_cookie(response, session: dict, request=None) -> int:
    token, expires_at = create_control_token(session["username"], session["absolute_expires_at"])
    response.set_cookie(
        key=CONTROL_COOKIE_NAME,
        value=token,
        max_age=max(0, expires_at - int(time.time())),
        httponly=True,
        samesite="strict",
        secure=cookie_secure_for(request),
        path="/",
    )
    return expires_at


def control_password_matches(password: str) -> bool:
    expected_password = os.getenv("UFAM_CONTROL_PASS", "")
    password_matches = hmac.compare_digest(password, expected_password)
    return bool(expected_password) and password_matches


def failed_control_unlock_retry_after(username: str, client_ip: str, window_seconds: int = 300) -> int | None:
    now = time.monotonic()
    key = (username, client_ip)
    with _unlock_failures_lock:
        attempts = _unlock_failures.setdefault(key, deque())
        while attempts and now - attempts[0] >= window_seconds:
            attempts.popleft()
        if len(attempts) >= 5:
            return max(1, int(window_seconds - (now - attempts[0])) + 1)
        attempts.append(now)
    return None


def clear_failed_control_unlocks(username: str, client_ip: str) -> None:
    with _unlock_failures_lock:
        _unlock_failures.pop((username, client_ip), None)


def require_auth(ufam_auth: str | None = Cookie(default=None)) -> str:
    """Dependency: a valid login session; returns the username."""
    user = authenticate_token(ufam_auth)
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired session")
    return user.username
