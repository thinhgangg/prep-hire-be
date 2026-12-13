from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import bcrypt
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import case, func, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.ai_proxy import get_proxy_client
from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    EMAIL_REGEX,
    AuthenticatedUser,
    create_access_token,
    get_client_ip,
    get_current_user_dep,
    normalize_role_for_db,
    normalize_role_for_fe,
    password_fingerprint,
    rate_limit,
    rate_limiter,
    require_roles,
)
from app.models.user import User
from app.services.refresh_token_service import (
    clear_refresh_cookie,
    issue_refresh_token,
    revoke_all_user_tokens,
    revoke_by_raw_token,
    rotate_refresh_token,
    set_refresh_cookie,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/auth", tags=["Authentication"])

_BCRYPT_MAX_BYTES = 72
_BCRYPT_ROUNDS = 12


def _hash_password(plain_password: str) -> str:
    raw = plain_password.encode("utf-8")
    if len(raw) > _BCRYPT_MAX_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mật khẩu vượt quá độ dài tối đa 72 byte.",
        )
    return bcrypt.hashpw(raw, bcrypt.gensalt(rounds=_BCRYPT_ROUNDS)).decode("utf-8")


def _verify_password(plain_password: str, stored_hash: str) -> bool:
    raw = plain_password.encode("utf-8")
    if len(raw) > _BCRYPT_MAX_BYTES:
        return False
    try:
        return bcrypt.checkpw(raw, stored_hash.encode("utf-8"))
    except Exception as exc:
        logger.warning("bcrypt check failed: %s", exc)
        return False


def _validate_safe_avatar_url(avatar: Optional[str]) -> Optional[str]:
    if avatar is None:
        return None
    cleaned = avatar.strip()
    if not cleaned:
        return ""
    if len(cleaned) > 2048:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Đường dẫn ảnh đại diện vượt quá độ dài cho phép.",
        )
    if cleaned.startswith("/"):
        return cleaned
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="URL ảnh đại diện phải sử dụng giao thức http/https hoặc đường dẫn tương đối.",
        )
    return cleaned


def _lookup_db_user_for_actor(db: Session, current_user: AuthenticatedUser) -> Optional[User]:
    """Resolve authoritative DB user preferring immutable user_id over mutable email."""
    if current_user.user_id_num > 0:
        found = db.query(User).filter(User.user_id == current_user.user_id_num).first()
        if found is not None:
            return found
    if current_user.email:
        return (
            db.query(User)
            .filter(func.lower(User.email) == current_user.email.lower())
            .first()
        )
    return None


def _escape_like_pattern(raw: str) -> str:
    return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# ============================================================================
# Schemas
# ============================================================================


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., min_length=1, max_length=128)


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=6, max_length=128)
    name: Optional[str] = Field(default=None, max_length=120)
    # Note: Public registration NEVER trusts client-supplied roles.


class ProfileUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, max_length=120)
    phone: Optional[str] = Field(default=None, max_length=40)
    current_role: Optional[str] = Field(default=None, max_length=120)
    location: Optional[str] = Field(default=None, max_length=120)
    email: Optional[str] = Field(default=None, max_length=255)
    avatar: Optional[str] = Field(default=None, max_length=2048)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1)
    new_password: str = Field(..., min_length=6, max_length=128)


class AdminRoleUpdateRequest(BaseModel):
    role: str = Field(..., description="CANDIDATE | HR | ADMIN")


class AdminStatusUpdateRequest(BaseModel):
    is_active: bool


class AdminCreateUserRequest(BaseModel):
    email: str
    password: str = Field(..., min_length=6, max_length=128)
    name: str = Field(..., min_length=1, max_length=120)
    role: str = Field(default="CANDIDATE")


class AdminUpdateUserRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    email: Optional[str] = None
    phone: Optional[str] = Field(default=None, max_length=40)
    current_role: Optional[str] = Field(default=None, max_length=120)
    location: Optional[str] = Field(default=None, max_length=120)
    role: Optional[str] = None


class AdminResetPasswordRequest(BaseModel):
    new_password: str = Field(..., min_length=6, max_length=128)


class UserInfo(BaseModel):
    id: str
    user_id_num: int
    username: str
    name: str
    email: str
    role: str
    is_active: bool = True
    avatar: Optional[str] = None
    phone: Optional[str] = None
    current_role: Optional[str] = None
    location: Optional[str] = None
    created_at: Optional[datetime] = None


class LoginResponse(BaseModel):
    access_token: str
    refresh_token: Optional[str] = None
    token_type: str = "bearer"
    expires_in: int = 1800
    user: UserInfo


class RefreshTokenRequest(BaseModel):
    refresh_token: Optional[str] = Field(default=None, max_length=2048)


class AdminUserListResponse(BaseModel):
    total: int
    users: list[UserInfo]


# ============================================================================
# Helpers
# ============================================================================


def _db_user_to_user_info(user: User) -> UserInfo:
    email = (user.email or "").strip()
    username = email.split("@")[0] if "@" in email else (user.name or f"user{user.user_id}")
    return UserInfo(
        id=f"user-{user.user_id:03d}",
        user_id_num=user.user_id,
        username=username,
        name=user.name or username,
        email=email,
        role=normalize_role_for_fe(user.role),
        is_active=bool(getattr(user, "is_active", True)),
        avatar=user.avatar,
        phone=user.phone,
        current_role=user.current_role,
        location=user.location,
        created_at=getattr(user, "created_at", None),
    )


def _auth_user_to_user_info(auth_user: AuthenticatedUser) -> UserInfo:
    return UserInfo(
        id=auth_user.id,
        user_id_num=auth_user.user_id_num,
        username=auth_user.username,
        name=auth_user.name,
        email=auth_user.email,
        role=auth_user.role,
        avatar=auth_user.avatar,
        phone=auth_user.phone,
        current_role=auth_user.current_role,
        location=auth_user.location,
    )


def _issue_login_response(
    user_info: UserInfo,
    password_hash: Optional[str] = None,
    refresh_token: Optional[str] = None,
) -> LoginResponse:
    token_payload = {
        "sub": str(user_info.user_id_num),
        "id": user_info.id,
        "user_id_num": user_info.user_id_num,
        "email": user_info.email,
        "role": user_info.role,
        "name": user_info.name,
    }
    if password_hash:
        token_payload["pwd_fp"] = password_fingerprint(password_hash)
    expires_in = max(60, int(getattr(settings, "ACCESS_TOKEN_EXPIRE_MINUTES", 30)) * 60)
    return LoginResponse(
        access_token=create_access_token(token_payload),
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=expires_in,
        user=user_info,
    )


def _safe_issue_refresh(
    db: Session,
    db_user: User,
    request: Request,
    response: Response,
) -> Optional[str]:
    try:
        raw_refresh, _ = issue_refresh_token(
            db,
            db_user,
            user_agent=request.headers.get("user-agent"),
            ip_address=get_client_ip(request),
            commit=True,
        )
        set_refresh_cookie(response, raw_refresh)
        return raw_refresh
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning(
            "Refresh token persistence failed (run alembic upgrade head): %s", exc
        )
        return None


def _extract_refresh_token(
    request: Request,
    payload: Optional[RefreshTokenRequest],
) -> Optional[str]:
    cookie_token = (request.cookies.get(settings.REFRESH_COOKIE_NAME) or "").strip()
    if cookie_token:
        return cookie_token
    if payload and payload.refresh_token and payload.refresh_token.strip():
        return payload.refresh_token.strip()
    return None


# ============================================================================
# Auth Endpoints
# ============================================================================


@router.post(
    "/register",
    response_model=LoginResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit("auth_register", settings.RATE_LIMIT_AUTH_PER_MIN))],
)
def register(
    payload: RegisterRequest,
    request: Request,
    response: Response,
    db: Optional[Session] = Depends(get_db),
):
    """Đăng ký tài khoản ứng viên mới (luôn gán quyền CANDIDATE)."""
    email_clean = payload.email.strip().lower()
    if not EMAIL_REGEX.match(email_clean):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Địa chỉ email không đúng định dạng.",
        )

    if len(payload.password) < 6:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mật khẩu phải có ít nhất 6 ký tự.",
        )

    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể kết nối đến cơ sở dữ liệu.",
        )

    try:
        existing_user = (
            db.query(User).filter(func.lower(User.email) == email_clean).first()
        )
        if existing_user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email này đã được đăng ký. Vui lòng đăng nhập hoặc sử dụng email khác.",
            )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("DB query failed during register: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Lỗi kết nối cơ sở dữ liệu khi kiểm tra tài khoản.",
        ) from exc

    display_name = (payload.name or "").strip()
    if not display_name:
        display_name = email_clean.split("@")[0].replace(".", " ").capitalize()

    hashed_password = _hash_password(payload.password)

    # Security: Public self-registration ALWAYS creates a standard CANDIDATE ("user").
    # HR / ADMIN accounts are provisioned exclusively by Admin.
    db_role = "user"

    try:
        new_user = User(
            email=email_clean,
            password=hashed_password,
            name=display_name,
            role=db_role,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db.add(new_user)
        db.flush()
        from app.api.notifications import seed_welcome_notification

        seed_welcome_notification(db, new_user.user_id, "CANDIDATE")
        db.commit()
        db.refresh(new_user)
        user_info = _db_user_to_user_info(new_user)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email này đã được đăng ký. Vui lòng đăng nhập hoặc sử dụng email khác.",
        ) from exc
    except Exception as exc:
        db.rollback()
        logger.error("Failed to create new user: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể tạo tài khoản người dùng.",
        ) from exc

    refresh_token = _safe_issue_refresh(db, new_user, request, response)
    return _issue_login_response(
        user_info,
        password_hash=new_user.password,
        refresh_token=refresh_token,
    )


@router.post(
    "/login",
    response_model=LoginResponse,
    dependencies=[Depends(rate_limit("auth_login", settings.RATE_LIMIT_AUTH_PER_MIN))],
)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Optional[Session] = Depends(get_db),
):
    """Đăng nhập hệ thống bằng JWT."""
    raw_identifier = payload.username.strip()
    identifier_lower = raw_identifier.lower()
    plain_password = payload.password
    fail_key = f"login_fail:{get_client_ip(request)}:{identifier_lower}"

    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể kết nối đến cơ sở dữ liệu.",
        )

    try:
        candidate_emails = [identifier_lower]
        if "@" not in identifier_lower:
            candidate_emails.append(f"{identifier_lower}@prephire.vn")
        db_user = (
            db.query(User)
            .filter(func.lower(User.email).in_(candidate_emails))
            .first()
        )
        if db_user is None and "@" not in identifier_lower:
            # Legacy fallback: match by display name only if unique
            matches = (
                db.query(User)
                .filter(func.lower(User.name) == identifier_lower)
                .limit(2)
                .all()
            )
            if len(matches) == 1:
                db_user = matches[0]

        if db_user and db_user.password:
            password_matches = _verify_password(plain_password, db_user.password)
            if password_matches:
                if not bool(getattr(db_user, "is_active", True)):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Tài khoản của bạn đã bị tạm khóa. Vui lòng liên hệ Quản trị viên.",
                    )
                refresh_token = _safe_issue_refresh(db, db_user, request, response)
                return _issue_login_response(
                    _db_user_to_user_info(db_user),
                    password_hash=db_user.password,
                    refresh_token=refresh_token,
                )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("DB query failed during login: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Hệ thống xác thực tạm thời gián đoạn. Vui lòng thử lại sau.",
        ) from exc

    if settings.RATE_LIMIT_ENABLED:
        allowed, retry_after = rate_limiter.check(
            fail_key,
            limit=settings.RATE_LIMIT_LOGIN_FAIL_MAX,
            window_seconds=settings.RATE_LIMIT_LOGIN_FAIL_WINDOW_SECONDS,
        )
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Bạn đã nhập sai quá nhiều lần. Vui lòng thử lại sau ít phút.",
                headers={"Retry-After": str(retry_after)},
            )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Tên đăng nhập hoặc mật khẩu không chính xác.",
    )


@router.post(
    "/refresh",
    response_model=LoginResponse,
    dependencies=[Depends(rate_limit("auth_refresh", settings.RATE_LIMIT_AUTH_PER_MIN * 2))],
)
def refresh_session(
    request: Request,
    response: Response,
    payload: Optional[RefreshTokenRequest] = Body(default=None),
    db: Optional[Session] = Depends(get_db),
):
    """Làm mới Access Token bằng Refresh Token Rotation (hỗ trợ HttpOnly Cookie hoặc body)."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể kết nối đến cơ sở dữ liệu.",
        )

    raw_token = _extract_refresh_token(request, payload)
    if not raw_token:
        clear_refresh_cookie(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Thiếu refresh token. Vui lòng đăng nhập lại.",
        )

    try:
        db_user, new_refresh = rotate_refresh_token(
            db,
            raw_token,
            user_agent=request.headers.get("user-agent"),
            ip_address=get_client_ip(request),
        )
    except HTTPException:
        clear_refresh_cookie(response)
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Refresh token DB failure: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể làm mới phiên đăng nhập lúc này.",
        ) from exc

    set_refresh_cookie(response, new_refresh)
    return _issue_login_response(
        _db_user_to_user_info(db_user),
        password_hash=db_user.password,
        refresh_token=new_refresh,
    )


@router.post(
    "/logout",
    dependencies=[Depends(rate_limit("auth_logout", settings.RATE_LIMIT_API_PER_MIN))],
)
def logout(
    request: Request,
    response: Response,
    payload: Optional[RefreshTokenRequest] = Body(default=None),
    db: Optional[Session] = Depends(get_db),
):
    """Thu hồi refresh token hiện tại và xóa HttpOnly cookie."""
    raw_token = _extract_refresh_token(request, payload)
    if db is not None and raw_token:
        try:
            revoke_by_raw_token(db, raw_token)
        except SQLAlchemyError as exc:
            db.rollback()
            logger.warning("Logout token revocation skipped: %s", exc)
    clear_refresh_cookie(response)
    return {"status": "ok", "message": "Đăng xuất thành công."}


@router.post(
    "/logout-all",
    dependencies=[Depends(rate_limit("auth_logout_all", settings.RATE_LIMIT_AUTH_PER_MIN))],
)
def logout_all_sessions(
    response: Response,
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
    db: Optional[Session] = Depends(get_db),
):
    """Thu hồi toàn bộ refresh token trên mọi thiết bị của người dùng đang đăng nhập."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể kết nối đến cơ sở dữ liệu.",
        )
    revoked = revoke_all_user_tokens(db, current_user.user_id_num, commit=True)
    clear_refresh_cookie(response)
    return {"status": "ok", "revoked": revoked, "message": "Đã đăng xuất khỏi toàn bộ thiết bị."}


@router.get("/me", response_model=UserInfo)
def get_current_user(
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
):
    """Lấy thông tin người dùng hiện tại từ JWT Bearer token hợp lệ."""
    return _auth_user_to_user_info(current_user)


@router.get("/profile", response_model=UserInfo)
def get_profile(
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
):
    """Lấy thông tin hồ sơ người dùng hiện tại (alias của /me)."""
    return _auth_user_to_user_info(current_user)


@router.put("/profile", response_model=UserInfo)
def update_profile(
    payload: ProfileUpdateRequest,
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
    db: Optional[Session] = Depends(get_db),
):
    """Cập nhật thông tin hồ sơ người dùng trong PostgreSQL."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể kết nối đến cơ sở dữ liệu.",
        )

    db_user = _lookup_db_user_for_actor(db, current_user)
    if not db_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Không tìm thấy tài khoản trong cơ sở dữ liệu.",
        )

    if payload.name is not None and payload.name.strip():
        db_user.name = payload.name.strip()
    if payload.phone is not None:
        db_user.phone = payload.phone.strip()
    if payload.current_role is not None:
        db_user.current_role = payload.current_role.strip()
    if payload.location is not None:
        db_user.location = payload.location.strip()
    if payload.avatar is not None:
        db_user.avatar = _validate_safe_avatar_url(payload.avatar)

    if payload.email is not None and payload.email.strip():
        new_email = payload.email.strip().lower()
        if new_email != (db_user.email or "").lower():
            if not EMAIL_REGEX.match(new_email):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Địa chỉ email mới không đúng định dạng.",
                )
            dup = (
                db.query(User)
                .filter(
                    (func.lower(User.email) == new_email)
                    & (User.user_id != db_user.user_id)
                )
                .first()
            )
            if dup:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Email này đã được sử dụng bởi tài khoản khác.",
                )
            db_user.email = new_email

    db_user.updated_at = datetime.now(timezone.utc)
    try:
        db.commit()
        db.refresh(db_user)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Thông tin cập nhật bị trùng lặp với tài khoản khác.",
        ) from exc
    except Exception as exc:
        db.rollback()
        logger.error("Commit failed on profile update: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể lưu thông tin vào cơ sở dữ liệu.",
        ) from exc

    return _db_user_to_user_info(db_user)


@router.post(
    "/change-password",
    dependencies=[Depends(rate_limit("auth_change_pw", settings.RATE_LIMIT_AUTH_PER_MIN))],
)
def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    response: Response,
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
    db: Optional[Session] = Depends(get_db),
):
    """Đổi mật khẩu cho người dùng đang đăng nhập (thu hồi mọi token cũ & cấp phiên mới)."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể kết nối đến cơ sở dữ liệu.",
        )

    db_user = _lookup_db_user_for_actor(db, current_user)
    if not db_user or not db_user.password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Không tìm thấy tài khoản mật khẩu hợp lệ.",
        )

    if not _verify_password(payload.current_password, db_user.password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mật khẩu hiện tại không chính xác.",
        )

    db_user.password = _hash_password(payload.new_password)
    db_user.updated_at = datetime.now(timezone.utc)
    try:
        revoke_all_user_tokens(db, db_user.user_id, commit=False)
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed to commit password change for user %s: %s", db_user.user_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể cập nhật mật khẩu.",
        ) from exc

    new_refresh = _safe_issue_refresh(db, db_user, request, response)
    fresh = _issue_login_response(
        _db_user_to_user_info(db_user),
        password_hash=db_user.password,
        refresh_token=new_refresh,
    )
    return {
        "status": "ok",
        "message": "Đổi mật khẩu thành công.",
        "access_token": fresh.access_token,
        "refresh_token": fresh.refresh_token,
        "expires_in": fresh.expires_in,
    }


# ============================================================================
# Admin User Management Endpoints
# ============================================================================


@router.get("/users", response_model=AdminUserListResponse)
def list_users(
    role: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None, max_length=120),
    sort_by: str = Query(default="newest"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_staff: AuthenticatedUser = Depends(require_roles("ADMIN", "HR")),
    db: Optional[Session] = Depends(get_db),
):
    """Danh sách tài khoản người dùng (Admin thấy toàn bộ; HR không xem tài khoản ADMIN)."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể kết nối đến cơ sở dữ liệu.",
        )

    query = db.query(User)
    if current_staff.role.upper() != "ADMIN":
        query = query.filter(func.lower(User.role) != "admin")
    if role:
        role_upper = role.strip().upper()
        if role_upper == "HR":
            query = query.filter(func.lower(User.role).in_(["hr", "recruiter"]))
        elif role_upper in {"CANDIDATE", "ADMIN"}:
            query = query.filter(func.lower(User.role) == normalize_role_for_db(role_upper))
    if search and search.strip():
        pattern = f"%{_escape_like_pattern(search.strip().lower())}%"
        query = query.filter(
            func.lower(User.name).like(pattern, escape="\\")
            | func.lower(User.email).like(pattern, escape="\\")
            | func.lower(func.coalesce(User.phone, "")).like(pattern, escape="\\")
            | func.lower(func.coalesce(User.current_role, "")).like(pattern, escape="\\")
        )

    total = query.count()
    sort_key = (sort_by or "newest").strip().lower()
    if sort_key == "oldest":
        query = query.order_by(User.user_id.asc())
    elif sort_key == "name_asc":
        query = query.order_by(func.lower(User.name).asc(), User.user_id.desc())
    elif sort_key == "name_desc":
        query = query.order_by(func.lower(User.name).desc(), User.user_id.desc())
    elif sort_key == "role":
        role_rank = case(
            (func.lower(User.role) == "admin", 0),
            (func.lower(User.role).in_(["hr", "recruiter"]), 1),
            else_=2,
        )
        query = query.order_by(role_rank.asc(), func.lower(User.name).asc())
    else:
        query = query.order_by(User.user_id.desc())

    rows = query.offset(offset).limit(limit).all()
    return AdminUserListResponse(
        total=total,
        users=[_db_user_to_user_info(u) for u in rows],
    )


@router.post("/users", response_model=UserInfo, status_code=status.HTTP_201_CREATED)
def admin_create_user(
    payload: AdminCreateUserRequest,
    _: AuthenticatedUser = Depends(require_roles("ADMIN")),
    db: Optional[Session] = Depends(get_db),
):
    """Tạo tài khoản với quyền chỉ định (chỉ ADMIN)."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể kết nối đến cơ sở dữ liệu.",
        )
    email_clean = payload.email.strip().lower()
    if not EMAIL_REGEX.match(email_clean):
        raise HTTPException(status_code=400, detail="Địa chỉ email không đúng định dạng.")
    if payload.role.strip().upper() not in {"CANDIDATE", "HR", "ADMIN"}:
        raise HTTPException(
            status_code=400,
            detail="Vai trò phải là CANDIDATE, HR hoặc ADMIN.",
        )
    if db.query(User).filter(func.lower(User.email) == email_clean).first():
        raise HTTPException(status_code=400, detail="Email này đã tồn tại.")

    hashed = _hash_password(payload.password)
    new_user = User(
        email=email_clean,
        password=hashed,
        name=payload.name.strip(),
        role=normalize_role_for_db(payload.role),
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    try:
        db.add(new_user)
        db.commit()
        db.refresh(new_user)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail="Không thể tạo tài khoản do trùng lặp hoặc ràng buộc dữ liệu.",
        ) from exc
    return _db_user_to_user_info(new_user)


@router.patch("/users/{user_id}/role", response_model=UserInfo)
def admin_update_user_role(
    user_id: int,
    payload: AdminRoleUpdateRequest,
    current_admin: AuthenticatedUser = Depends(require_roles("ADMIN")),
    db: Optional[Session] = Depends(get_db),
):
    """Cập nhật quyền của tài khoản (chỉ ADMIN)."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể kết nối đến cơ sở dữ liệu.",
        )
    desired_role = payload.role.strip().upper()
    if desired_role not in {"CANDIDATE", "HR", "ADMIN"}:
        raise HTTPException(status_code=400, detail="Vai trò không hợp lệ.")
    if user_id == current_admin.user_id_num and desired_role != "ADMIN":
        raise HTTPException(
            status_code=400,
            detail="Không thể tự hạ quyền ADMIN của chính bạn.",
        )

    target = db.query(User).filter(User.user_id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="Không tìm thấy người dùng.")

    target.role = normalize_role_for_db(desired_role)
    target.updated_at = datetime.now(timezone.utc)
    try:
        db.commit()
        db.refresh(target)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail="Không thể cập nhật vai trò do ràng buộc cơ sở dữ liệu.",
        ) from exc
    return _db_user_to_user_info(target)


@router.patch("/users/{user_id}/status", response_model=UserInfo)
def admin_update_user_status(
    user_id: int,
    payload: AdminStatusUpdateRequest,
    current_admin: AuthenticatedUser = Depends(require_roles("ADMIN")),
    db: Optional[Session] = Depends(get_db),
):
    """Khóa hoặc mở khóa tài khoản người dùng (chỉ ADMIN)."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể kết nối đến cơ sở dữ liệu.",
        )
    if user_id == current_admin.user_id_num and not payload.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Không thể tự khóa tài khoản Quản trị viên đang đăng nhập.",
        )

    target = db.query(User).filter(User.user_id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="Không tìm thấy người dùng.")

    target.is_active = bool(payload.is_active)
    target.updated_at = datetime.now(timezone.utc)
    try:
        if not target.is_active:
            revoke_all_user_tokens(db, target.user_id, commit=False)
        db.commit()
        db.refresh(target)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed to update user status for %s: %s", user_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể cập nhật trạng thái tài khoản.",
        ) from exc
    return _db_user_to_user_info(target)


@router.put("/users/{user_id}", response_model=UserInfo)
def admin_update_user(
    user_id: int,
    payload: AdminUpdateUserRequest,
    current_admin: AuthenticatedUser = Depends(require_roles("ADMIN")),
    db: Optional[Session] = Depends(get_db),
):
    """Chỉnh sửa thông tin tài khoản người dùng (chỉ ADMIN)."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể kết nối đến cơ sở dữ liệu.",
        )

    target = db.query(User).filter(User.user_id == user_id).first()
    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Không tìm thấy người dùng.",
        )

    if payload.name is not None and payload.name.strip():
        target.name = payload.name.strip()
    if payload.phone is not None:
        target.phone = payload.phone.strip() or None
    if payload.current_role is not None:
        target.current_role = payload.current_role.strip() or None
    if payload.location is not None:
        target.location = payload.location.strip() or None

    if payload.email is not None and payload.email.strip():
        new_email = payload.email.strip().lower()
        if new_email != (target.email or "").lower():
            if not EMAIL_REGEX.match(new_email):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Địa chỉ email mới không đúng định dạng.",
                )
            dup = (
                db.query(User)
                .filter(
                    (func.lower(User.email) == new_email)
                    & (User.user_id != target.user_id)
                )
                .first()
            )
            if dup:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Email này đã được sử dụng bởi tài khoản khác.",
                )
            target.email = new_email

    if payload.role is not None and payload.role.strip():
        desired_role = payload.role.strip().upper()
        if desired_role not in {"CANDIDATE", "HR", "ADMIN"}:
            raise HTTPException(status_code=400, detail="Vai trò không hợp lệ.")
        if user_id == current_admin.user_id_num and desired_role != "ADMIN":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Không thể tự hạ quyền ADMIN của chính bạn.",
            )
        target.role = normalize_role_for_db(desired_role)

    target.updated_at = datetime.now(timezone.utc)
    try:
        db.commit()
        db.refresh(target)
    except IntegrityError as exc:
        db.rollback()
        err_msg = str(exc).lower()
        if "phone" in err_msg:
            detail = "Số điện thoại này đã được sử dụng bởi tài khoản khác."
        elif "email" in err_msg:
            detail = "Email này đã được sử dụng bởi tài khoản khác."
        else:
            detail = "Không thể lưu thông tin do ràng buộc dữ liệu."
        raise HTTPException(status_code=400, detail=detail) from exc
    return _db_user_to_user_info(target)


@router.post("/users/{user_id}/reset-password")
def admin_reset_user_password(
    user_id: int,
    payload: AdminResetPasswordRequest,
    _: AuthenticatedUser = Depends(require_roles("ADMIN")),
    db: Optional[Session] = Depends(get_db),
):
    """Cấp lại mật khẩu mới cho tài khoản người dùng (chỉ ADMIN)."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể kết nối đến cơ sở dữ liệu.",
        )

    target = db.query(User).filter(User.user_id == user_id).first()
    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Không tìm thấy người dùng.",
        )

    target.password = _hash_password(payload.new_password)
    target.updated_at = datetime.now(timezone.utc)
    try:
        revoke_all_user_tokens(db, target.user_id, commit=False)
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed to reset password for user %s: %s", user_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể cấp lại mật khẩu.",
        ) from exc
    return {
        "status": "ok",
        "user_id": user_id,
        "message": f"Đã cấp lại mật khẩu cho {target.email}.",
    }


@router.delete("/users/{user_id}")
def admin_delete_user(
    user_id: int,
    current_admin: AuthenticatedUser = Depends(require_roles("ADMIN")),
    db: Optional[Session] = Depends(get_db),
):
    """Xóa vĩnh viễn tài khoản người dùng và dữ liệu phụ thuộc (chỉ ADMIN)."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể kết nối đến cơ sở dữ liệu.",
        )
    if user_id == current_admin.user_id_num:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Không thể tự xóa tài khoản ADMIN đang đăng nhập.",
        )

    target = db.query(User).filter(User.user_id == user_id).first()
    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Không tìm thấy người dùng.",
        )

    # Clear dependent records in safe nested savepoints (handles both PostgreSQL FKs & SQLite tests)
    cleanup_statements = [
        "UPDATE public.users SET base_cv_id = NULL WHERE user_id = :uid",
        "DELETE FROM public.cv_skills WHERE analysis_id IN (SELECT analysis_id FROM public.cv_analysis_results WHERE user_id = :uid OR cv_id IN (SELECT cv_id FROM public.cvs WHERE user_user_id = :uid))",
        "DELETE FROM public.skill_gaps WHERE analysis_id IN (SELECT analysis_id FROM public.cv_analysis_results WHERE user_id = :uid OR cv_id IN (SELECT cv_id FROM public.cvs WHERE user_user_id = :uid))",
        "DELETE FROM public.cv_analysis_results WHERE user_id = :uid OR cv_id IN (SELECT cv_id FROM public.cvs WHERE user_user_id = :uid)",
        "DELETE FROM public.roadmap_items WHERE roadmap_roadmap_id IN (SELECT roadmap_id FROM public.roadmaps WHERE user_user_id = :uid)",
        "DELETE FROM public.roadmaps WHERE user_user_id = :uid",
        "DELETE FROM public.search_profiles WHERE user_user_id = :uid",
        "UPDATE public.interview_sessions SET user_id = NULL WHERE user_id = :uid",
        "DELETE FROM public.cvs WHERE user_user_id = :uid",
        "DELETE FROM public.user_notifications WHERE user_id = :uid",
        "DELETE FROM user_notifications WHERE user_id = :uid",
        "DELETE FROM public.refresh_tokens WHERE user_id = :uid",
        "DELETE FROM refresh_tokens WHERE user_id = :uid",
    ]

    try:
        for stmt in cleanup_statements:
            try:
                with db.begin_nested():
                    db.execute(text(stmt), {"uid": user_id})
            except SQLAlchemyError as cleanup_exc:
                logger.debug("Optional cleanup skipped (%s): %s", stmt[:40], cleanup_exc)

        db.delete(target)
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.error("Failed to delete user %s: %s", user_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể xóa tài khoản do ràng buộc dữ liệu.",
        ) from exc

    return {"status": "deleted", "user_id": user_id}


def _collect_db_health_sync(db: Optional[Session]) -> dict:
    db_status: dict = {
        "status": "down",
        "latency_ms": None,
        "users": {"total": 0, "admin": 0, "hr": 0, "candidate": 0},
    }
    if db is None:
        return db_status
    t0 = time.perf_counter()
    try:
        db.execute(text("SELECT 1"))
        rows = db.query(User.role, func.count(User.user_id)).group_by(User.role).all()
        counts = {"admin": 0, "hr": 0, "candidate": 0}
        for raw_role, cnt in rows:
            norm = normalize_role_for_fe(raw_role)
            if norm == "ADMIN":
                counts["admin"] += cnt
            elif norm == "HR":
                counts["hr"] += cnt
            else:
                counts["candidate"] += cnt
        counts["total"] = sum(counts.values())
        return {
            "status": "ok",
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            "users": counts,
        }
    except Exception as exc:
        logger.error("System health DB check failed: %s", exc)
        db_status["error"] = "database_unavailable"
        return db_status


def _count_tts_cache_files_sync() -> int:
    tts_cache_dir = Path(settings.KORVA_CACHE_DIR)
    return sum(1 for _ in tts_cache_dir.glob("*")) if tts_cache_dir.exists() else 0


@router.get("/system-health")
async def get_system_health(
    _: AuthenticatedUser = Depends(require_roles("ADMIN")),
    db: Optional[Session] = Depends(get_db),
):
    """Kiểm tra trạng thái hệ thống, DB, AI service, STT và TTS (chỉ ADMIN)."""
    from app.services.stt_service import stt_service

    db_status = await run_in_threadpool(_collect_db_health_sync, db)

    ai_url = (settings.AI_SERVICE_URL or "").rstrip("/")
    ai_status: dict = {"status": "down", "latency_ms": None}
    if ai_url:
        t1 = time.perf_counter()
        try:
            resp = await get_proxy_client().get(f"{ai_url}/health", timeout=5.0)
            ai_status["latency_ms"] = round((time.perf_counter() - t1) * 1000, 1)
            ai_status["http_status"] = resp.status_code
            ai_status["status"] = "ok" if resp.status_code < 400 else "degraded"
        except Exception as exc:
            logger.warning("System health AI check failed: %s", exc)
            ai_status["error"] = "ai_service_unreachable"

    tts_files = await run_in_threadpool(_count_tts_cache_files_sync)

    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "env": settings.APP_ENV,
        "backend": {"status": "ok"},
        "database": db_status,
        "ai_service": ai_status,
        "stt": {
            "status": "ok",
            "model_loaded": getattr(stt_service, "_model", None) is not None,
            "model_size": getattr(stt_service, "model_size", "unknown"),
            "device": getattr(stt_service, "device", "cpu"),
        },
        "tts": {
            "status": "ok",
            "cached_clips": tts_files,
        },
    }
