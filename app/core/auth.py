"""Fail-closed local/Firebase authentication for protected FastAPI routes."""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

from fastapi import Depends, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import settings


logger = logging.getLogger(__name__)
bearer_scheme = HTTPBearer(auto_error=False)
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _is_explicit_local_bypass(request: Request) -> bool:
    """Allow bypass only for an explicitly enabled local loopback request."""
    return (
        settings.APP_ENV == "local"
        and settings.AUTH_MODE == "local"
        and settings.ALLOW_LOCAL_AUTH is True
        and not settings.REQUIRE_FIREBASE_AUTH
        and request.client is not None
        and request.client.host in LOOPBACK_HOSTS
        and request.url.hostname in LOOPBACK_HOSTS
    )


def _initialize_firebase_admin():
    """Use ADC and a named app pinned to CWB; never accept emulator tokens."""
    import firebase_admin
    if os.environ.get("FIREBASE_AUTH_EMULATOR_HOST"):
        raise RuntimeError("Firebase Auth emulator is not permitted in this configuration")
    name = "cwb-receipt-backend"
    try:
        app = firebase_admin.get_app(name)
    except ValueError:
        try:
            app = firebase_admin.initialize_app(
                options={"projectId": settings.FIREBASE_PROJECT_ID}, name=name
            )
        except ValueError:
            # Another concurrent first request may have initialized the app.
            app = firebase_admin.get_app(name)
    if app.project_id != "cwb-receipt":
        raise RuntimeError("Firebase project mismatch")
    return app


def verify_firebase_id_token(token: str) -> dict[str, Any]:
    from firebase_admin import auth as firebase_auth
    app = _initialize_firebase_admin()
    return firebase_auth.verify_id_token(token, app=app, check_revoked=True)


def _authorize_firebase_claims(claims: dict[str, Any]) -> dict[str, Any]:
    uid = str(claims.get("uid") or claims.get("sub") or "").strip()
    email = str(claims.get("email") or "").strip().lower()
    email_verified = claims.get("email_verified") is True

    # Only exact server-configured administrator UIDs may bypass the email
    # allowlist/verification requirement. Token verification is never bypassed.
    is_admin = bool(uid) and uid in settings.admin_firebase_uids
    if not uid or (not is_admin and (not email or not email_verified)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="확인된 이메일이 있는 Firebase 계정만 접근할 수 있습니다.",
        )

    allowed = (
        is_admin
        or uid in settings.allowed_firebase_uids
        or email in settings.allowed_firebase_emails
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="허용되지 않은 사용자입니다.",
        )

    return {
        "id": uid,
        "uid": uid,
        "email": email,
        "email_verified": email_verified,
        "is_admin": is_admin,
        "user_metadata": {},
    }


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
) -> dict[str, Any]:
    if _is_explicit_local_bypass(request):
        return {
            "id": "local-dev-user",
            "uid": "local-dev-user",
            "email": "",
            "email_verified": False,
            "is_admin": False,
            "user_metadata": {},
        }

    # Production can never reach a local bypass, regardless of DEBUG.
    if settings.AUTH_MODE != "firebase" or credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="인증이 필요합니다.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        claims = await run_in_threadpool(verify_firebase_id_token, credentials.credentials)
    except Exception as error:
        logger.warning("Firebase token verification failed (%s)", type(error).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="유효하지 않은 인증 토큰입니다.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
    return _authorize_firebase_claims(claims)


async def get_optional_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
) -> Optional[dict[str, Any]]:
    try:
        return await get_current_user(request, credentials)
    except HTTPException:
        return None


def check_subscription_access(user_id: str, _client: Any = None) -> bool:
    from app.services.subscription_service import get_user_subscription
    return bool(get_user_subscription(user_id))


def check_usage_limit(user_id: str, _client: Any = None) -> bool:
    from app.services.subscription_service import can_process_receipt
    return can_process_receipt(user_id)
