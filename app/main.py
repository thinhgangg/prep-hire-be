import logging
import sys
import uuid

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.database import dispose_engine, get_db, get_engine
from app.core.logging_config import configure_logging, request_id_ctx
from app.models.refresh_token import RefreshToken
from app.api.stt import (
    cleanup_orphan_stt_uploads,
    router as stt_router,
    shutdown_stt_executor,
)
from app.api.ai_proxy import router as ai_proxy_router, close_proxy_client
from app.api.tts import router as tts_router
from app.api.auth import router as auth_router
from app.api.notifications import router as notifications_router
from app.api.evidence import router as evidence_router
from app.services.stt_service import stt_service

configure_logging(is_production=settings.is_production)
logger = logging.getLogger(__name__)


def _ensure_dev_refresh_table() -> None:
    if settings.is_production:
        return
    engine = get_engine()
    if engine is None:
        return
    try:
        RefreshToken.__table__.create(bind=engine, checkfirst=True)
    except Exception as exc:
        logger.debug("Skipped dev refresh_tokens table init: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.validate_production_security()
    await run_in_threadpool(_ensure_dev_refresh_table)
    await run_in_threadpool(cleanup_orphan_stt_uploads)
    if settings.STT_PREWARM_ENABLED:
        try:
            await run_in_threadpool(stt_service.warmup)
        except Exception as exc:
            logger.warning("STT warmup skipped due to error: %s", exc)
    try:
        yield
    finally:
        await close_proxy_client()
        shutdown_stt_executor()
        stt_service.close()
        dispose_engine()


_show_docs = (not settings.is_production) or settings.ENABLE_API_DOCS

app = FastAPI(
    title="PrepHire AI API",
    version="1.0.0",
    docs_url="/docs" if _show_docs else None,
    redoc_url="/redoc" if _show_docs else None,
    openapi_url="/openapi.json" if _show_docs else None,
    lifespan=lifespan,
)


@app.middleware("http")
async def request_context_and_security_headers(request: Request, call_next):
    req_id = (request.headers.get("x-request-id") or "").strip()[:64] or uuid.uuid4().hex
    request.state.request_id = req_id
    token = request_id_ctx.set(req_id)
    try:
        response = await call_next(request)
    finally:
        request_id_ctx.reset(token)

    response.headers["X-Request-ID"] = req_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), payment=()"
    if settings.is_production:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    req_id = getattr(request.state, "request_id", "-")
    logger.exception("Unhandled error on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=500,
        content={
            "detail": "Đã xảy ra lỗi hệ thống nội bộ. Vui lòng thử lại sau.",
            "request_id": req_id,
        },
    )


app.add_middleware(GZipMiddleware, minimum_size=1000)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        origin.strip()
        for origin in settings.CORS_ORIGINS.split(",")
        if origin.strip()
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "Accept",
        "Origin",
        "Cache-Control",
        "X-Requested-With",
        "X-Request-ID",
        "X-Internal-Service-Key",
        "ngrok-skip-browser-warning",
    ],
)

app.include_router(auth_router)
app.include_router(notifications_router)
app.include_router(evidence_router)
app.include_router(stt_router)
app.include_router(ai_proxy_router)
app.include_router(tts_router)


@app.get("/", tags=["Health"])
def root():
    return {"message": "PrepHire AI API is running"}


@app.get("/health", tags=["Health"])
def health_check():
    return {"status": "ok"}


@app.get("/health/ready", tags=["Health"])
def readiness_check(db: Session | None = Depends(get_db)):
    if db is None:
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "database": "unconfigured"},
        )
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        logger.warning("Readiness DB check failed: %s", exc)
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "database": "unreachable"},
        )
    return {"status": "ready", "database": "ok"}
