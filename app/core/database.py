from __future__ import annotations

import logging
import threading
from typing import Generator

try:
    from supabase import create_client, Client
except ImportError:
    create_client = None
    Client = None
from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from app.core.config import settings

logger = logging.getLogger(__name__)

_init_lock = threading.Lock()
_supabase_client: Client | None = None
_supabase_admin_client: Client | None = None
_engine = None
_SessionLocal = None

Base = declarative_base()


def get_supabase() -> Client | None:
    """Trả về Supabase client (anon key - dùng cho user requests)."""
    global _supabase_client
    if create_client is None:
        logger.warning("Thư viện 'supabase' chưa được cài đặt.")
        return None
    if _supabase_client is None:
        with _init_lock:
            if _supabase_client is None:
                _supabase_client = create_client(
                    settings.SUPABASE_URL,
                    settings.SUPABASE_ANON_KEY,
                )
    return _supabase_client


def get_supabase_admin() -> Client | None:
    """Trả về Supabase admin client dùng chung (service role key - bypass RLS)."""
    global _supabase_admin_client
    if create_client is None:
        logger.warning("Thư viện 'supabase' chưa được cài đặt.")
        return None
    if _supabase_admin_client is None:
        with _init_lock:
            if _supabase_admin_client is None:
                _supabase_admin_client = create_client(
                    settings.SUPABASE_URL,
                    settings.SUPABASE_SERVICE_ROLE_KEY,
                )
    return _supabase_admin_client


def get_engine():
    """Khởi tạo hoặc trả về SQLAlchemy engine (thread-safe) tái sử dụng connection pool."""
    global _engine
    if _engine is None:
        with _init_lock:
            if _engine is None:
                db_url = (settings.DATABASE_URL or "").strip()
                if db_url:
                    try:
                        connect_args = {}
                        if db_url.startswith("postgresql"):
                            connect_args["connect_timeout"] = 10
                        _engine = create_engine(
                            db_url,
                            pool_pre_ping=True,
                            pool_recycle=300,
                            pool_size=5,
                            max_overflow=10,
                            pool_timeout=30,
                            connect_args=connect_args,
                        )
                    except Exception as exc:
                        logger.error("Lỗi khởi tạo SQLAlchemy engine: %s", exc)
                        return None
    return _engine


def dispose_engine() -> None:
    """Đóng toàn bộ kết nối DB trong pool khi ứng dụng shutdown."""
    global _engine, _SessionLocal
    with _init_lock:
        if _engine is not None:
            try:
                _engine.dispose()
            except Exception as exc:
                logger.warning("Failed to dispose DB engine cleanly: %s", exc)
            _engine = None
        _SessionLocal = None


def get_session_factory():
    """Trả về sessionmaker factory (thread-safe)."""
    global _SessionLocal
    if _SessionLocal is None:
        with _init_lock:
            if _SessionLocal is None:
                engine = get_engine()
                if engine is not None:
                    _SessionLocal = sessionmaker(
                        autocommit=False, autoflush=False, bind=engine
                    )
    return _SessionLocal


def get_db() -> Generator[Session | None, None, None]:
    """Dependency cung cấp SQLAlchemy session cho FastAPI router."""
    factory = get_session_factory()
    if factory is None:
        yield None
        return

    db = factory()
    try:
        yield db
    finally:
        db.close()
