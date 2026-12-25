import time
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from backend.config import settings
from backend.db.database import init_db, AsyncSessionLocal
from backend.services.deployment_service import init_seed_deployments
from backend.services.auth_service import auth_service
from backend.api.auth import router as auth_router
from backend.api.investments import router as investments_router
from backend.api.diligence import router as diligence_router
from backend.api.deployments import router as deployments_router
from backend.api.failure_lab import router as failure_lab_router
from backend.api.jobs import router as jobs_router
from backend.api.operations import router as operations_router
from backend.api.demo import router as demo_router
from backend.api.institutional import router as institutional_router
from backend.api.rag import router as rag_router
from backend.api.security import router as security_router
from backend.api.voice import router as voice_router
from backend.api.salesforce import router as salesforce_router
from backend.api.settings import router as settings_router
from backend.api.diligence_hub import router as diligence_hub_router
from backend.api.long_horizon import router as long_horizon_router
from backend.api.arca_firm import router as arca_firm_router

from os import path
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from backend.services.seed_service import init_seed_investments_if_empty

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize DB tables on startup
    await init_db()
    async with AsyncSessionLocal() as session:
        await init_seed_deployments(session)
        await init_seed_investments_if_empty(session)
    yield

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    lifespan=lifespan
)

# Explicit CORS allowlist (no wildcard '*' with credentials)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.get_allowed_origins_list(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

PUBLIC_API_PREFIXES = (
    f"{settings.API_V1_STR}/auth/token",
    f"{settings.API_V1_STR}/auth/pilot-readiness",
)


@app.middleware("http")
async def auth_and_observability_middleware(request: Request, call_next):
    start_ts = time.perf_counter()
    req_path = request.url.path

    if req_path.startswith(settings.API_V1_STR) and not req_path.startswith(PUBLIC_API_PREFIXES):
        try:
            user = auth_service.extract_user_from_request(request)
            if user is not None:
                request.state.auth_user = user
            elif settings.AUTH_ENFORCEMENT_MODE.lower() == "strict":
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Authentication required (Bearer JWT or X-API-Key)."},
                    headers={"WWW-Authenticate": "Bearer"},
                )
        except Exception as exc:
            status_code = getattr(exc, "status_code", 401)
            detail = getattr(exc, "detail", str(exc))
            return JSONResponse(status_code=status_code, content={"detail": detail})

    response = await call_next(request)
    elapsed_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
    response.headers["X-Request-Duration-Ms"] = str(elapsed_ms)
    auth_user = getattr(request.state, "auth_user", None)
    if auth_user is not None:
        response.headers["X-Tenant-Id"] = auth_user.org_id
    return response


app.include_router(auth_router, prefix=settings.API_V1_STR)
app.include_router(investments_router, prefix=settings.API_V1_STR)
app.include_router(diligence_router, prefix=settings.API_V1_STR)
app.include_router(deployments_router, prefix=settings.API_V1_STR)
app.include_router(failure_lab_router, prefix=settings.API_V1_STR)
app.include_router(jobs_router, prefix=settings.API_V1_STR)
app.include_router(operations_router, prefix=settings.API_V1_STR)
app.include_router(demo_router, prefix=settings.API_V1_STR)
app.include_router(institutional_router, prefix=settings.API_V1_STR)
app.include_router(rag_router, prefix=settings.API_V1_STR)
app.include_router(security_router, prefix=settings.API_V1_STR)
app.include_router(voice_router, prefix=settings.API_V1_STR)
app.include_router(salesforce_router, prefix=settings.API_V1_STR)
app.include_router(settings_router, prefix=settings.API_V1_STR)
app.include_router(diligence_hub_router, prefix=settings.API_V1_STR)
app.include_router(long_horizon_router, prefix=settings.API_V1_STR)
app.include_router(arca_firm_router, prefix=settings.API_V1_STR)


# Mount frontend static assets if dist directory exists
frontend_dist = path.abspath(path.join(path.dirname(__file__), "..", "frontend", "dist"))
frontend_assets = path.join(frontend_dist, "assets")

if path.isdir(frontend_assets):
    app.mount("/assets", StaticFiles(directory=frontend_assets), name="assets")

@app.get("/health")
async def health_check():
    return {
        "status": "healthy",
        "service": settings.PROJECT_NAME,
        "version": settings.VERSION
    }

@app.get("/")
async def root():
    index_file = path.join(frontend_dist, "index.html")
    if path.isfile(index_file):
        return FileResponse(index_file)
    return {
        "status": "online",
        "service": settings.PROJECT_NAME,
        "version": settings.VERSION,
        "docs_url": "/docs"
    }

from fastapi import HTTPException

@app.get("/{full_path:path}")
async def catch_all_spa(full_path: str):
    # Only serve index.html for non-api routes if frontend/dist exists
    if full_path.startswith("api") or full_path.startswith("health") or full_path.startswith("docs") or full_path.startswith("openapi.json"):
        raise HTTPException(status_code=404, detail="API endpoint not found")
    index_file = path.join(frontend_dist, "index.html")
    if path.isfile(index_file):
        return FileResponse(index_file)
    return {
        "status": "online",
        "service": settings.PROJECT_NAME,
        "version": settings.VERSION,
        "docs_url": "/docs"
    }
