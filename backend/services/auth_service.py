"""
Enterprise JWT Authentication, API Key Verification, and RBAC Enforcement Service.

Implements standards-compliant HMAC-SHA256 JWT signing/verification (RFC 7519)
using Python's standard library (zero external JWT dependencies) alongside
role-based permission dependencies integrated with RBACService and AuditService.
"""

import base64
import hashlib
import hmac
import json
import time
import uuid
from typing import Optional, Dict, Any, Callable
from fastapi import Depends, HTTPException, Request, status
from pydantic import BaseModel

from backend.config import settings
from backend.domain.schemas import UserRole
from backend.services.rbac_service import get_rbac_service
from backend.services.audit_service import audit_service


class AuthenticatedUser(BaseModel):
    user_id: str
    email: str
    org_id: str
    role: UserRole
    auth_method: str = "jwt"  # jwt | api_key | dev_default
    token_id: Optional[str] = None


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


class AuthService:
    """
    Issues and verifies HMAC-SHA256 JWT tokens and scoped pilot API keys.
    """

    def create_access_token(
        self,
        user_id: str,
        email: str,
        org_id: str,
        role: UserRole,
        expires_minutes: Optional[int] = None,
    ) -> str:
        exp_mins = expires_minutes if expires_minutes is not None else settings.JWT_EXPIRY_MINUTES
        now = int(time.time())
        header = {"alg": "HS256", "typ": "JWT"}
        payload = {
            "sub": user_id,
            "email": email,
            "org_id": org_id,
            "role": role.value if isinstance(role, UserRole) else str(role),
            "iat": now,
            "exp": now + (exp_mins * 60),
            "jti": str(uuid.uuid4()),
        }

        header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
        payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")

        secret = settings.JWT_SECRET_KEY.encode("utf-8")
        signature = hmac.new(secret, signing_input, hashlib.sha256).digest()
        sig_b64 = _b64url_encode(signature)
        return f"{header_b64}.{payload_b64}.{sig_b64}"

    def verify_access_token(self, token: str) -> AuthenticatedUser:
        try:
            parts = token.strip().split(".")
            if len(parts) != 3:
                raise ValueError("Malformed JWT structure")

            header_b64, payload_b64, sig_b64 = parts
            signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
            secret = settings.JWT_SECRET_KEY.encode("utf-8")
            expected_sig = hmac.new(secret, signing_input, hashlib.sha256).digest()
            provided_sig = _b64url_decode(sig_b64)

            if not hmac.compare_digest(expected_sig, provided_sig):
                raise ValueError("Invalid JWT signature")

            payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
            exp = payload.get("exp", 0)
            if int(time.time()) > int(exp):
                raise ValueError("Token has expired")

            role_val = payload.get("role", UserRole.ANALYST.value)
            return AuthenticatedUser(
                user_id=payload["sub"],
                email=payload.get("email", "unknown@pilot.local"),
                org_id=payload["org_id"],
                role=UserRole(role_val),
                auth_method="jwt",
                token_id=payload.get("jti"),
            )
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Invalid or expired authentication token: {exc}",
                headers={"WWW-Authenticate": "Bearer"},
            )

    def verify_api_key(self, api_key: str) -> Optional[AuthenticatedUser]:
        """
        Validates scoped pilot API keys configured via PILOT_API_KEYS env var.
        Format: 'org_id:ROLE:secret_key,org_id2:ROLE2:secret_key2'
        """
        raw = settings.PILOT_API_KEYS.strip()
        if not raw or not api_key:
            return None

        for entry in raw.split(","):
            parts = [p.strip() for p in entry.split(":")]
            if len(parts) == 3:
                org_id, role_str, secret_key = parts
                if hmac.compare_digest(api_key.strip(), secret_key):
                    try:
                        role_enum = UserRole(role_str)
                    except ValueError:
                        role_enum = UserRole.ANALYST
                    return AuthenticatedUser(
                        user_id=f"apikey-{org_id}",
                        email=f"service@{org_id}.local",
                        org_id=org_id,
                        role=role_enum,
                        auth_method="api_key",
                    )
        return None

    def extract_user_from_request(self, request: Request) -> Optional[AuthenticatedUser]:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
            return self.verify_access_token(token)

        api_key = request.headers.get("X-API-Key", "")
        if api_key:
            user = self.verify_api_key(api_key)
            if not user:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid X-API-Key credential",
                )
            return user

        return None


auth_service = AuthService()


async def get_current_user(request: Request) -> AuthenticatedUser:
    """
    FastAPI dependency to resolve the authenticated user.
    In 'strict' mode, rejects unauthenticated requests with 401.
    In 'permissive' mode (local dev / legacy tests), falls back to a default dev user
    while still validating any Authorization / X-API-Key header if supplied.
    """
    user = getattr(request.state, "auth_user", None)
    if user is not None:
        return user

    user = auth_service.extract_user_from_request(request)
    if user is not None:
        request.state.auth_user = user
        return user

    if settings.AUTH_ENFORCEMENT_MODE.lower() == "strict":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required (Bearer JWT or X-API-Key).",
            headers={"WWW-Authenticate": "Bearer"},
        )

    dev_user = AuthenticatedUser(
        user_id="dev-local-user",
        email="partner@apexcapital.local",
        org_id="org_sequoia_apex",
        role=UserRole.IC_PARTNER,
        auth_method="dev_default",
    )
    request.state.auth_user = dev_user
    return dev_user


def require_permission(action: str) -> Callable:
    """
    FastAPI dependency factory enforcing RBAC permission checks on an endpoint.
    """
    async def _check(
        request: Request,
        user: AuthenticatedUser = Depends(get_current_user),
    ) -> AuthenticatedUser:
        if not get_rbac_service().check_permission(user.role, action):
            audit_service.log_event(
                actor_id=user.user_id,
                actor_role=user.role.value,
                org_id=user.org_id,
                action=f"RBAC_DENIED:{action}",
                resource_type="API_ENDPOINT",
                resource_id=str(request.url.path),
                client_ip=request.client.host if request.client else "unknown",
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{user.role.value}' lacks required permission '{action}'.",
            )
        return user

    return _check
