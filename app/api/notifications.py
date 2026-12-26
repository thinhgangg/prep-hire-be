from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db, get_engine
from app.core.security import AuthenticatedUser, get_current_user_dep, rate_limit
from app.models.notification import UserNotification

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/notifications", tags=["Notifications"])

_table_initialized = False


def _ensure_notifications_table() -> None:
    """Only auto-create table on SQLite tests; PostgreSQL schema is managed via migrations."""
    global _table_initialized
    if _table_initialized:
        return
    engine = get_engine()
    if engine is None:
        return
    if engine.dialect.name != "sqlite":
        _table_initialized = True
        return
    try:
        UserNotification.__table__.create(bind=engine, checkfirst=True)
        _table_initialized = True
    except Exception as exc:
        logger.warning("Could not ensure user_notifications table: %s", exc)


def _validate_notification_link(link: Optional[str]) -> Optional[str]:
    if link is None:
        return None
    cleaned = link.strip()
    if not cleaned:
        return None
    # Allow internal relative routes only (blocks javascript: XSS and open redirects)
    if cleaned.startswith("/") and not cleaned.startswith("//"):
        return cleaned
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
        return cleaned
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Đường dẫn thông báo không hợp lệ.",
    )


def seed_welcome_notification(db: Session, user_id: int, role: str) -> None:
    """Create initial welcome notification during account creation (POST, never on GET)."""
    norm_role = (role or "CANDIDATE").upper()
    welcome = UserNotification(
        user_id=user_id,
        title="Chào mừng đến với PrepHire AI",
        message=(
            "Hệ thống đã sẵn sàng. Bạn có thể đăng tin tuyển dụng, quản lý phiên phỏng vấn và xem báo cáo ứng viên."
            if norm_role in {"ADMIN", "HR"}
            else "Hãy tải CV lên và bắt đầu phiên phỏng vấn thử AI để nhận phân tích năng lực chi tiết."
        ),
        category="system",
        link=(
            "/hr/dashboard"
            if norm_role == "HR"
            else "/admin/dashboard"
            if norm_role == "ADMIN"
            else "/app/interviews/new"
        ),
        is_read=False,
        created_at=datetime.now(timezone.utc),
    )
    try:
        with db.begin_nested():
            db.add(welcome)
            db.flush()
    except SQLAlchemyError as exc:
        logger.debug("Skipped welcome notification seed for user %s: %s", user_id, exc)


class NotificationItem(BaseModel):
    id: int
    title: str
    message: str
    category: str
    link: Optional[str] = None
    is_read: bool
    created_at: datetime


class NotificationListResponse(BaseModel):
    unread_count: int
    items: list[NotificationItem]


class NotificationCreateRequest(BaseModel):
    user_id: Optional[int] = None
    title: str = Field(..., min_length=1, max_length=200)
    message: str = Field(..., min_length=1, max_length=2000)
    category: str = Field(default="system", max_length=40)
    link: Optional[str] = Field(default=None, max_length=255)


def _serialize(row: UserNotification) -> NotificationItem:
    return NotificationItem(
        id=row.notification_id,
        title=row.title,
        message=row.message,
        category=row.category,
        link=row.link,
        is_read=bool(row.is_read),
        created_at=row.created_at,
    )


@router.get(
    "",
    response_model=NotificationListResponse,
    dependencies=[Depends(rate_limit("notifications_read", settings.RATE_LIMIT_API_PER_MIN))],
)
def list_notifications(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    unread_only: bool = Query(default=False),
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
    db: Optional[Session] = Depends(get_db),
):
    if db is None:
        raise HTTPException(status_code=503, detail="Hệ thống đang tạm gián đoạn. Vui lòng thử lại sau ít phút.")
    _ensure_notifications_table()
    try:
        query = db.query(UserNotification).filter(
            UserNotification.user_id == current_user.user_id_num
        )
        if unread_only:
            query = query.filter(UserNotification.is_read.is_(False))
        rows = (
            query.order_by(UserNotification.created_at.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )
        unread_count = (
            db.query(UserNotification)
            .filter(
                UserNotification.user_id == current_user.user_id_num,
                UserNotification.is_read.is_(False),
            )
            .count()
        )
        return NotificationListResponse(
            unread_count=unread_count,
            items=[_serialize(r) for r in rows],
        )
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed to load notifications for user %s: %s", current_user.user_id_num, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể tải danh sách thông báo.",
        ) from exc


@router.post(
    "",
    response_model=NotificationItem,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit("notifications_write", settings.RATE_LIMIT_AUTH_PER_MIN))],
)
def create_notification(
    payload: NotificationCreateRequest,
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
    db: Optional[Session] = Depends(get_db),
):
    if db is None:
        raise HTTPException(status_code=503, detail="Hệ thống đang tạm gián đoạn. Vui lòng thử lại sau ít phút.")
    _ensure_notifications_table()
    safe_link = _validate_notification_link(payload.link)
    target_uid = (
        payload.user_id
        if (payload.user_id is not None and current_user.role in {"ADMIN", "HR"})
        else current_user.user_id_num
    )
    row = UserNotification(
        user_id=target_uid,
        title=payload.title.strip(),
        message=payload.message.strip(),
        category=payload.category.strip() or "system",
        link=safe_link,
        is_read=False,
        created_at=datetime.now(timezone.utc),
    )
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed to create notification: %s", exc)
        raise HTTPException(status_code=500, detail="Không thể tạo thông báo.") from exc
    return _serialize(row)


@router.post(
    "/{notification_id}/read",
    response_model=NotificationItem,
    dependencies=[Depends(rate_limit("notifications_write", settings.RATE_LIMIT_API_PER_MIN))],
)
def mark_notification_read(
    notification_id: int,
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
    db: Optional[Session] = Depends(get_db),
):
    if db is None:
        raise HTTPException(status_code=503, detail="Hệ thống đang tạm gián đoạn. Vui lòng thử lại sau ít phút.")
    _ensure_notifications_table()
    row = (
        db.query(UserNotification)
        .filter(
            UserNotification.notification_id == notification_id,
            UserNotification.user_id == current_user.user_id_num,
        )
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy thông báo.")
    row.is_read = True
    try:
        db.commit()
        db.refresh(row)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed to mark notification %s read: %s", notification_id, exc)
        raise HTTPException(status_code=500, detail="Không thể cập nhật thông báo.") from exc
    return _serialize(row)


@router.post(
    "/read-all",
    dependencies=[Depends(rate_limit("notifications_write", settings.RATE_LIMIT_API_PER_MIN))],
)
def mark_all_notifications_read(
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
    db: Optional[Session] = Depends(get_db),
):
    if db is None:
        raise HTTPException(status_code=503, detail="Hệ thống đang tạm gián đoạn. Vui lòng thử lại sau ít phút.")
    _ensure_notifications_table()
    try:
        updated = (
            db.query(UserNotification)
            .filter(
                UserNotification.user_id == current_user.user_id_num,
                UserNotification.is_read.is_(False),
            )
            .update({"is_read": True})
        )
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed to mark all notifications read: %s", exc)
        raise HTTPException(status_code=500, detail="Không thể cập nhật thông báo.") from exc
    return {"status": "ok", "updated": updated}
