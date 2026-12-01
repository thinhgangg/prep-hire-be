from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Optional

import bcrypt
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import case, func, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    EMAIL_REGEX,
    AuthenticatedUser,
    create_access_token,
    get_current_user_dep,
    normalize_role_for_db,
    normalize_role_for_fe,
    rate_limit,
    require_roles,
)
from app.models.user import User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/auth", tags=["Authentication"])

_role_constraint_checked = False


def _ensure_user_role_constraint(db: Session) -> None:
    """Ensure PostgreSQL users_role_check allows 'user', 'hr', and 'admin'."""
    global _role_constraint_checked
    if _role_constraint_checked:
        return
    try:
        bind = db.get_bind()
        if bind is None or bind.dialect.name != "postgresql":
            _role_constraint_checked = True
            return
        with db.begin_nested():
            db.execute(text("ALTER TABLE public.users DROP CONSTRAINT IF EXISTS users_role_check"))
            db.execute(
                text(
                    "ALTER TABLE public.users ADD CONSTRAINT users_role_check "
                    "CHECK (role = ANY (ARRAY['user'::text, 'hr'::text, 'admin'::text]))"
                )
            )
        _role_constraint_checked = True
    except SQLAlchemyError as exc:
        logger.warning("Could not verify users_role_check constraint: %s", exc)


_active_column_checked = False


def _ensure_user_active_column(db: Session) -> None:
    global _active_column_checked
    if _active_column_checked:
        return
    try:
        with db.begin_nested():
            db.execute(
                text(
                    "ALTER TABLE public.users ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE"
                )
            )
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    _active_column_checked = True


# ============================================================================
# Schemas
# ============================================================================


class LoginRequest(BaseModel):
    username: str
    password: str


class RegisterRequest(BaseModel):
    email: str
    password: str
    name: Optional[str] = None
    # Note: Public registration NEVER trusts client-supplied roles.


class ProfileUpdateRequest(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None
    current_role: Optional[str] = None
    location: Optional[str] = None
    email: Optional[str] = None
    avatar: Optional[str] = None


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
    token_type: str = "bearer"
    user: UserInfo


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


def _issue_login_response(user_info: UserInfo) -> LoginResponse:
    token_payload = {
        "sub": str(user_info.user_id_num),
        "id": user_info.id,
        "user_id_num": user_info.user_id_num,
        "email": user_info.email,
        "role": user_info.role,
        "name": user_info.name,
    }
    return LoginResponse(
        access_token=create_access_token(token_payload),
        token_type="bearer",
        user=user_info,
    )


# ============================================================================
# Auth Endpoints
# ============================================================================


@router.post(
    "/register",
    response_model=LoginResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit("auth_register", settings.RATE_LIMIT_AUTH_PER_MIN))],
)
def register(payload: RegisterRequest, db: Optional[Session] = Depends(get_db)):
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

    _ensure_user_active_column(db)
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

    hashed_password = bcrypt.hashpw(
        payload.password.encode("utf-8"),
        bcrypt.gensalt(rounds=10),
    ).decode("utf-8")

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
        db.commit()
        db.refresh(new_user)
        user_info = _db_user_to_user_info(new_user)
    except Exception as exc:
        db.rollback()
        logger.error("Failed to create new user: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể tạo tài khoản người dùng.",
        ) from exc

    return _issue_login_response(user_info)


@router.post(
    "/login",
    response_model=LoginResponse,
    dependencies=[Depends(rate_limit("auth_login", settings.RATE_LIMIT_AUTH_PER_MIN))],
)
def login(payload: LoginRequest, db: Optional[Session] = Depends(get_db)):
    """Đăng nhập hệ thống bằng JWT."""
    raw_identifier = payload.username.strip()
    identifier_lower = raw_identifier.lower()
    plain_password = payload.password

    if db is not None:
        _ensure_user_active_column(db)
        try:
            candidate_emails = [identifier_lower]
            if "@" not in identifier_lower:
                candidate_emails.append(f"{identifier_lower}@prephire.vn")
            db_user = (
                db.query(User)
                .filter(
                    (func.lower(User.email).in_(candidate_emails))
                    | (func.lower(User.name) == identifier_lower)
                )
                .first()
            )
            if db_user:
                if not db_user.password:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Tài khoản này chưa thiết lập mật khẩu (đăng nhập bằng Google).",
                    )
                try:
                    password_matches = bcrypt.checkpw(
                        plain_password.encode("utf-8"),
                        db_user.password.encode("utf-8"),
                    )
                except Exception as exc:
                    logger.warning("bcrypt check failed: %s", exc)
                    password_matches = False

                if not password_matches:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Mật khẩu không chính xác.",
                    )
                if not bool(getattr(db_user, "is_active", True)):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Tài khoản của bạn đã bị tạm khóa. Vui lòng liên hệ Quản trị viên.",
                    )
                return _issue_login_response(_db_user_to_user_info(db_user))
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("DB query failed during login: %s", exc)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Tên đăng nhập hoặc mật khẩu không chính xác.",
    )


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

    db_user = None
    if current_user.email:
        db_user = (
            db.query(User)
            .filter(func.lower(User.email) == current_user.email.lower())
            .first()
        )
    if not db_user and current_user.user_id_num > 0:
        db_user = (
            db.query(User).filter(User.user_id == current_user.user_id_num).first()
        )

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
        db_user.avatar = payload.avatar.strip()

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
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
    db: Optional[Session] = Depends(get_db),
):
    """Đổi mật khẩu cho người dùng đang đăng nhập."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể kết nối đến cơ sở dữ liệu.",
        )

    db_user = (
        db.query(User)
        .filter(func.lower(User.email) == current_user.email.lower())
        .first()
        if current_user.email
        else None
    )
    if not db_user and current_user.user_id_num > 0:
        db_user = db.query(User).filter(User.user_id == current_user.user_id_num).first()

    if not db_user or not db_user.password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Không tìm thấy tài khoản mật khẩu hợp lệ.",
        )

    if not bcrypt.checkpw(
        payload.current_password.encode("utf-8"),
        db_user.password.encode("utf-8"),
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mật khẩu hiện tại không chính xác.",
        )

    db_user.password = bcrypt.hashpw(
        payload.new_password.encode("utf-8"),
        bcrypt.gensalt(rounds=10),
    ).decode("utf-8")
    db_user.updated_at = datetime.now(timezone.utc)
    db.commit()
    return {"status": "ok", "message": "Đổi mật khẩu thành công."}


# ============================================================================
# Admin User Management Endpoints
# ============================================================================


@router.get("/users", response_model=AdminUserListResponse)
def list_users(
    role: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
    sort_by: str = Query(default="newest"),
    limit: int = Query(default=100, ge=1, le=500),
    _: AuthenticatedUser = Depends(require_roles("ADMIN", "HR")),
    db: Optional[Session] = Depends(get_db),
):
    """Danh sách tài khoản người dùng (chỉ Admin/HR)."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Không thể kết nối đến cơ sở dữ liệu.",
        )

    _ensure_user_active_column(db)
    query = db.query(User)
    if role:
        role_upper = role.strip().upper()
        if role_upper == "HR":
            query = query.filter(func.lower(User.role).in_(["hr", "recruiter"]))
        elif role_upper in {"CANDIDATE", "ADMIN"}:
            query = query.filter(func.lower(User.role) == normalize_role_for_db(role_upper))
    if search and search.strip():
        pattern = f"%{search.strip().lower()}%"
        query = query.filter(
            func.lower(User.name).like(pattern)
            | func.lower(User.email).like(pattern)
            | func.lower(func.coalesce(User.phone, "")).like(pattern)
            | func.lower(func.coalesce(User.current_role, "")).like(pattern)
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

    rows = query.limit(limit).all()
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

    _ensure_user_role_constraint(db)
    hashed = bcrypt.hashpw(
        payload.password.encode("utf-8"), bcrypt.gensalt(rounds=10)
    ).decode("utf-8")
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

    _ensure_user_role_constraint(db)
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

    _ensure_user_active_column(db)
    target = db.query(User).filter(User.user_id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="Không tìm thấy người dùng.")

    target.is_active = bool(payload.is_active)
    target.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(target)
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
        _ensure_user_role_constraint(db)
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

    target.password = bcrypt.hashpw(
        payload.new_password.encode("utf-8"),
        bcrypt.gensalt(rounds=10),
    ).decode("utf-8")
    target.updated_at = datetime.now(timezone.utc)
    db.commit()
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
        "DELETE FROM user_notifications WHERE user_id = :uid",
    ]

    try:
        for stmt in cleanup_statements:
            try:
                with db.begin_nested():
                    db.execute(text(stmt), {"uid": user_id})
            except SQLAlchemyError:
                pass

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


@router.get("/system-health")
async def get_system_health(
    _: AuthenticatedUser = Depends(require_roles("ADMIN")),
    db: Optional[Session] = Depends(get_db),
):
    """Kiểm tra trạng thái hệ thống, DB, AI service, STT và TTS (chỉ ADMIN)."""
    import time
    from pathlib import Path
    import httpx
    from app.services.stt_service import stt_service

    db_status = {"status": "down", "latency_ms": None, "users": {"total": 0, "admin": 0, "hr": 0, "candidate": 0}}
    if db is not None:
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
            db_status = {
                "status": "ok",
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "users": counts,
            }
        except Exception as exc:
            db_status["error"] = str(exc)

    ai_url = (settings.AI_SERVICE_URL or "").rstrip("/")
    ai_status: dict = {"status": "down", "url": ai_url, "latency_ms": None}
    if ai_url:
        t1 = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(f"{ai_url}/health")
            ai_status["latency_ms"] = round((time.perf_counter() - t1) * 1000, 1)
            ai_status["http_status"] = resp.status_code
            ai_status["status"] = "ok" if resp.status_code < 400 else "degraded"
        except Exception as exc:
            ai_status["error"] = str(exc)

    tts_cache_dir = Path("data/tts_cache")
    tts_files = len(list(tts_cache_dir.glob("*"))) if tts_cache_dir.exists() else 0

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
