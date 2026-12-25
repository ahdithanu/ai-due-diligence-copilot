"""
Authentication & Pilot Readiness API Router.
"""

from typing import Optional, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from backend.config import settings
from backend.domain.schemas import UserRole
from backend.services.auth_service import (
    auth_service,
    get_current_user,
    AuthenticatedUser,
)
from backend.services.audit_service import audit_service

router = APIRouter(prefix="/auth", tags=["Authentication & Pilot Security"])


class TokenIssueRequest(BaseModel):
    email: str
    org_id: str = "org_sequoia_apex"
    role: UserRole = UserRole.IC_PARTNER
    user_id: Optional[str] = None


class TokenIssueResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in_seconds: int
    user: AuthenticatedUser


@router.post("/token", response_model=TokenIssueResponse)
async def issue_pilot_token(req: TokenIssueRequest, request: Request):
    """
    Issues a signed HS256 JWT for pilot users / automated SSO exchange.
    """
    uid = req.user_id or f"usr-{req.email.split('@')[0]}"
    token = auth_service.create_access_token(
        user_id=uid,
        email=req.email,
        org_id=req.org_id,
        role=req.role,
    )
    user = AuthenticatedUser(
        user_id=uid,
        email=req.email,
        org_id=req.org_id,
        role=req.role,
        auth_method="jwt",
    )
    audit_service.log_event(
        actor_id=uid,
        actor_role=req.role.value,
        org_id=req.org_id,
        action="AUTH_TOKEN_ISSUED",
        resource_type="SESSION",
        resource_id=uid,
        client_ip=request.client.host if request.client else "127.0.0.1",
    )
    return TokenIssueResponse(
        access_token=token,
        expires_in_seconds=settings.JWT_EXPIRY_MINUTES * 60,
        user=user,
    )


@router.get("/me", response_model=AuthenticatedUser)
async def get_authenticated_profile(
    user: AuthenticatedUser = Depends(get_current_user),
):
    """
    Returns the currently authenticated user's tenant, role, and identity claims.
    """
    return user


@router.get("/pilot-readiness")
async def get_pilot_readiness_checklist() -> Dict[str, Any]:
    """
    Live diagnostic check reporting whether the running instance meets
    enterprise pilot security, persistence, and live LLM requirements.
    """
    is_postgres = "postgresql" in settings.DATABASE_URL.lower()
    is_strict_auth = settings.AUTH_ENFORCEMENT_MODE.lower() == "strict"
    has_live_llm = settings.LLM_PROVIDER.lower() in ("gemini", "openai", "routed") and bool(
        settings.GEMINI_API_KEY or settings.OPENAI_API_KEY
    )
    is_s3_storage = settings.STORAGE_BACKEND.lower() == "s3" and bool(settings.S3_BUCKET)
    secret_hardened = settings.JWT_SECRET_KEY != "dev-pilot-secret-change-in-production-32bytes"

    checks = {
        "auth_strict_mode": {
            "ready": is_strict_auth,
            "current": settings.AUTH_ENFORCEMENT_MODE,
            "required_for_pilot": "strict",
        },
        "jwt_secret_rotated": {
            "ready": secret_hardened,
            "current": "custom" if secret_hardened else "default_dev_secret",
            "required_for_pilot": "custom_env_secret",
        },
        "database_backend": {
            "ready": is_postgres,
            "current": "postgresql" if is_postgres else "sqlite",
            "required_for_pilot": "postgresql",
        },
        "object_storage": {
            "ready": is_s3_storage,
            "current": settings.STORAGE_BACKEND,
            "required_for_pilot": "s3",
        },
        "live_llm_provider": {
            "ready": has_live_llm,
            "current": settings.LLM_PROVIDER,
            "required_for_pilot": "gemini|openai|routed with API key",
        },
        "cors_locked_down": {
            "ready": "*" not in settings.get_allowed_origins_list(),
            "current": settings.get_allowed_origins_list(),
            "required_for_pilot": "explicit origin allowlist",
        },
    }

    ready_count = sum(1 for c in checks.values() if c["ready"])
    return {
        "environment": settings.ENVIRONMENT,
        "pilot_ready": ready_count == len(checks),
        "checks_passed": ready_count,
        "total_checks": len(checks),
        "checks": checks,
    }
