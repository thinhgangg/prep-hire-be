from __future__ import annotations

import logging
from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

_INSECURE_JWT_PLACEHOLDERS = {
    "",
    "local-demo-only-change-me",
    "change-me",
    "secret",
    "dev-insecure-jwt-secret-change-in-env",
    "replace-with-strong-random-64-char-secret",
    "replace_me_access_secret",
}

_INSECURE_INTERNAL_PLACEHOLDERS = {
    "",
    "change-me",
    "secret",
    "replace-with-shared-internal-service-secret",
}

_PRODUCTION_ENVS = {"production", "prod", "staging"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    APP_ENV: str = "development"
    CORS_ORIGINS: str = (
        "http://localhost:5173,http://localhost:5174,"
        "http://127.0.0.1:5173,http://127.0.0.1:5174"
    )

    # AI Service Connection
    AI_SERVICE_URL: str = "http://localhost:8001"

    # In-process text-to-speech (KorvaTTS, lazy-loaded on first request)
    TTS_MAX_TEXT_LENGTH: int = 1500
    KORVA_VOICE: str = "hoang_nam"
    KORVA_TOTAL_STEPS: int = 16
    KORVA_SPEED: float = 1.05
    KORVA_CACHE_DIR: str = "data/tts_cache"
    KORVA_HF_HOME: str = "data/huggingface"

    # Supabase & PostgreSQL Database (must be provided via .env — never hardcode credentials!)
    SUPABASE_URL: str = ""
    SUPABASE_ANON_KEY: str = ""
    SUPABASE_SERVICE_ROLE_KEY: str = ""
    DATABASE_URL: str = ""

    # Video Evidence Storage (Supabase Storage Private Bucket — swappable to Cloudflare R2)
    EVIDENCE_STORAGE_BUCKET: str = "interview-evidence"
    EVIDENCE_MAX_UPLOAD_MB: int = 48
    EVIDENCE_MAX_CLIP_MB: int = 8
    EVIDENCE_MAX_CLIPS_PER_SESSION: int = 12
    EVIDENCE_MAX_THUMBNAIL_KB: int = 250
    EVIDENCE_SIGNED_URL_TTL_SECONDS: int = 3600

    # JWT & Inter-service Authentication
    JWT_SECRET: str = "dev-insecure-jwt-secret-change-in-env"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    REFRESH_COOKIE_NAME: str = "prephire_refresh_token"
    REFRESH_COOKIE_PATH: str = "/api/v1/auth"
    REFRESH_COOKIE_SECURE: bool = False
    INTERNAL_SERVICE_SECRET: str = ""

    # Proxy & Security
    TRUSTED_PROXIES: str = ""
    ENABLE_API_DOCS: bool = True

    # Rate limiting
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_AUTH_PER_MIN: int = 20
    RATE_LIMIT_API_PER_MIN: int = 120
    RATE_LIMIT_LOGIN_FAIL_MAX: int = 10
    RATE_LIMIT_LOGIN_FAIL_WINDOW_SECONDS: int = 900

    # Speech-to-text
    STT_MODEL: str = "small"
    STT_PREWARM_ENABLED: bool = True
    STT_DEVICE: str = "cpu"
    STT_COMPUTE_TYPE: str = "int8"
    STT_LANGUAGE: str = "vi"
    STT_BEAM_SIZE: int = 1
    STT_DATASTORE_PATH: str = ""
    STT_UPLOAD_DIR: str = "data/stt_uploads"
    STT_MAX_UPLOAD_MB: int = 100
    STT_MAX_WORKERS: int = 2
    STT_JOB_TTL_SECONDS: int = 1800
    STT_CLEANUP_AUDIO: bool = True
    STT_REMOTE_BASE_URL: str = ""
    STT_REMOTE_AUTH_TOKEN: str = ""
    STT_REMOTE_TIMEOUT_SECONDS: int = 180
    STT_REMOTE_POLL_INTERVAL_SECONDS: float = 0.25
    STT_DATASTORE_CACHE_SECONDS: int = 300

    @property
    def is_production(self) -> bool:
        return self.APP_ENV.strip().lower() in _PRODUCTION_ENVS

    def validate_production_security(self) -> None:
        is_prod = self.is_production
        jwt_secret = self.JWT_SECRET.strip()
        if jwt_secret in _INSECURE_JWT_PLACEHOLDERS or (is_prod and len(jwt_secret) < 32):
            msg = "JWT_SECRET is using a weak/placeholder value (<32 chars). Set a strong secret in .env."
            if is_prod:
                raise RuntimeError(msg)
            logger.warning(msg)
        if is_prod and not self.DATABASE_URL.strip():
            raise RuntimeError("DATABASE_URL must be configured in production.")
        internal_secret = self.INTERNAL_SERVICE_SECRET.strip()
        if is_prod and (
            internal_secret in _INSECURE_INTERNAL_PLACEHOLDERS
            or len(internal_secret) < 24
        ):
            raise RuntimeError(
                "INTERNAL_SERVICE_SECRET must be a strong secret (>=24 chars) in production."
            )
        origins = [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]
        if is_prod and ("*" in origins or not origins):
            raise RuntimeError("CORS_ORIGINS cannot be empty or '*' in production.")


@lru_cache()
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
