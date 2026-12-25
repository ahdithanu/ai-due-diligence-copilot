import os
from typing import List
try:
    from pydantic_settings import BaseSettings
except ImportError:
    from pydantic import BaseModel as BaseSettings


class Settings(BaseSettings):
    PROJECT_NAME: str = "AI Investment Due Diligence Copilot"
    VERSION: str = "0.2.0"
    API_V1_STR: str = "/api/v1"

    # Pilot / Production Enforcement Flags
    ENVIRONMENT: str = os.getenv("ENVIRONMENT", "development")  # development | pilot | production
    AUTH_ENFORCEMENT_MODE: str = os.getenv("AUTH_ENFORCEMENT_MODE", "permissive")  # permissive | strict
    JWT_SECRET_KEY: str = os.getenv("JWT_SECRET_KEY", "dev-pilot-secret-change-in-production-32bytes")
    JWT_EXPIRY_MINUTES: int = int(os.getenv("JWT_EXPIRY_MINUTES", "480"))
    PILOT_API_KEYS: str = os.getenv("PILOT_API_KEYS", "")  # comma-separated org_id:role:key entries
    ALLOWED_ORIGINS: str = os.getenv(
        "ALLOWED_ORIGINS",
        "http://localhost:5173,http://localhost:3000,http://127.0.0.1:5173,http://127.0.0.1:8000"
    )
    PILOT_STRICT_NO_MOCK_FALLBACK: bool = os.getenv("PILOT_STRICT_NO_MOCK_FALLBACK", "false").lower() == "true"

    # Database & Storage (Default to /tmp if running on Vercel serverless)
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL",
        "sqlite+aiosqlite:////tmp/diligence_copilot.db" if os.getenv("VERCEL") else "sqlite+aiosqlite:///./diligence_copilot.db"
    )

    # Upload Storage (local | s3)
    STORAGE_BACKEND: str = os.getenv("STORAGE_BACKEND", "local")
    UPLOAD_DIR: str = os.getenv(
        "UPLOAD_DIR",
        "/tmp/uploads" if os.getenv("VERCEL") else "./storage/uploads"
    )
    S3_BUCKET: str = os.getenv("S3_BUCKET", "")
    S3_REGION: str = os.getenv("S3_REGION", "us-east-1")
    S3_ENDPOINT_URL: str = os.getenv("S3_ENDPOINT_URL", "")

    # LLM Settings (Abstracted behind adapter)
    LLM_PROVIDER: str = os.getenv("LLM_PROVIDER", "mock")
    LLM_API_KEY: str = os.getenv("LLM_API_KEY", "")
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
    EMBEDDING_MODEL: str = os.getenv("EMBEDDING_MODEL", "text-embedding-004")

    def get_allowed_origins_list(self) -> List[str]:
        raw = self.ALLOWED_ORIGINS.strip()
        if not raw:
            return ["http://localhost:5173"]
        return [o.strip() for o in raw.split(",") if o.strip()]


settings = Settings()
