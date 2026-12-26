from __future__ import annotations

import hashlib
import logging
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import jwt
from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.models.user import User

logger = logging.getLogger(__name__)

EMAIL_REGEX = re.compile(r"^[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,24}$")


@dataclass(frozen=True)
class AuthenticatedUser:
    id: str
    user_id_num: int
    username: str
    name: str
    email: str
    role: str
    avatar: Optional[str] = None
    phone: Optional[str] = None
    current_role: Optional[str] = None
    location: Optional[str] = None


def normalize_role_for_fe(db_role: Optional[str]) -> str:
    """Convert database role (user, admin, hr, legacy recruiter) to frontend role."""
    if not db_role:
        return "CANDIDATE"
    r = db_role.strip().lower()
    if r == "admin":
        return "ADMIN"
    if r in {"hr", "recruiter"}:
        return "HR"
    return "CANDIDATE"


def normalize_role_for_db(fe_role: Optional[str]) -> str:
    """Convert frontend role (CANDIDATE, HR, ADMIN) to database role."""
    if not fe_role:
        return "user"
    r = fe_role.strip().lower()
    if r == "admin":
        return "admin"
    if r in {"hr", "recruiter"}:
        return "hr"
    return "user"


def password_fingerprint(password_hash: Optional[str]) -> str:
    """Short non-reversible fingerprint of stored password hash for instant token invalidation."""
    if not password_hash:
        return ""
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()[:16]


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """Create a signed JWT access token with expiration and unique token ID."""
    to_encode = data.copy()
    expire_minutes = getattr(settings, "ACCESS_TOKEN_EXPIRE_MINUTES", 1440)
    now = datetime.now(timezone.utc)
    expire = now + (expires_delta or timedelta(minutes=expire_minutes))
    to_encode.update(
        {
            "exp": expire,
            "iat": now,
            "jti": secrets.token_urlsafe(16),
            "typ": "access",
        }
    )
    return jwt.encode(
        to_encode,
        settings.JWT_SECRET,
        algorithm=settings.JWT_ALGORITHM,
    )


def extract_bearer_token(authorization: Optional[str]) -> str:
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Vui lòng đăng nhập để tiếp tục.",
        )
    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Phiên đăng nhập không hợp lệ. Vui lòng đăng nhập lại.",
        )
    return parts[1].strip()


def decode_access_token(token: str) -> dict:
    """Strictly validate JWT signature & expiry. Never accept unsigned mock tokens."""
    if token.startswith("mock-token-"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Phiên đăng nhập không còn hợp lệ. Vui lòng đăng nhập lại.",
        )
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=[settings.JWT_ALGORITHM],
            options={"require": ["exp", "sub"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.",
        ) from exc
    except jwt.InvalidTokenError as exc:
        logger.warning("Invalid JWT token: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Phiên đăng nhập không hợp lệ. Vui lòng đăng nhập lại.",
        ) from exc

    if payload.get("typ") == "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Phiên đăng nhập không hợp lệ. Vui lòng đăng nhập lại.",
        )
    return payload


def _db_user_to_authenticated_user(user: User) -> AuthenticatedUser:
    email = (user.email or "").strip()
    username = email.split("@")[0] if "@" in email else (user.name or f"user{user.user_id}")
    return AuthenticatedUser(
        id=f"user-{user.user_id:03d}",
        user_id_num=user.user_id,
        username=username,
        name=user.name or username,
        email=email,
        role=normalize_role_for_fe(user.role),
        avatar=user.avatar,
        phone=user.phone,
        current_role=user.current_role,
        location=user.location,
    )


def get_current_user_dep(
    authorization: Optional[str] = Header(None),
    db: Optional[Session] = Depends(get_db),
) -> AuthenticatedUser:
    """Authenticate caller from Bearer JWT and load authoritative active user state from DB."""
    token = extract_bearer_token(authorization)
    payload = decode_access_token(token)

    user_id_str = str(payload.get("sub") or "").strip()
    email = (payload.get("email") or "").strip()

    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Hệ thống đang tạm gián đoạn. Vui lòng thử lại sau ít phút.",
        )

    db_user = None
    try:
        # Always prefer immutable user_id (`sub`) over mutable email to prevent identity confusion.
        if user_id_str.isdigit() and int(user_id_str) > 0:
            db_user = (
                db.query(User)
                .filter(User.user_id == int(user_id_str))
                .first()
            )
        elif email:
            db_user = (
                db.query(User)
                .filter(func.lower(User.email) == email.lower())
                .first()
            )
    except Exception as exc:
        logger.error("DB lookup during token auth failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Hệ thống đang tạm gián đoạn. Vui lòng thử lại sau ít phút.",
        ) from exc

    if db_user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Tài khoản không tồn tại hoặc phiên đăng nhập không còn hợp lệ.",
        )

    if getattr(db_user, "is_active", True) is False:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tài khoản đã bị khóa. Vui lòng liên hệ Quản trị viên.",
        )

    token_pwd_fp = payload.get("pwd_fp")
    if token_pwd_fp and db_user.password:
        if not secrets.compare_digest(str(token_pwd_fp), password_fingerprint(db_user.password)):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Mật khẩu tài khoản đã thay đổi. Vui lòng đăng nhập lại.",
            )

    return _db_user_to_authenticated_user(db_user)


def require_roles(*allowed_roles: str) -> Callable:
    allowed = {r.upper() for r in allowed_roles}

    def _dependency(
        current_user: AuthenticatedUser = Depends(get_current_user_dep),
    ) -> AuthenticatedUser:
        if current_user.role.upper() not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bạn không có quyền thực hiện thao tác này.",
            )
        return current_user

    return _dependency


def verify_internal_service_key(provided: Optional[str]) -> bool:
    expected = (settings.INTERNAL_SERVICE_SECRET or "").strip()
    if not expected or not provided:
        return False
    return secrets.compare_digest(provided.strip(), expected)


def require_user_or_internal_service(
    authorization: Optional[str] = Header(None),
    x_internal_service_key: Optional[str] = Header(None, alias="X-Internal-Service-Key"),
    db: Optional[Session] = Depends(get_db),
) -> Optional[AuthenticatedUser]:
    """Allow either a trusted internal service (prep-hire-ai) or an authenticated user."""
    if verify_internal_service_key(x_internal_service_key):
        return None
    return get_current_user_dep(authorization=authorization, db=db)


class SlidingWindowRateLimiter:
    """Thread-safe bounded in-memory sliding-window rate limiter with stale-key eviction."""

    def __init__(self, max_keys: int = 10_000) -> None:
        self._buckets: dict[str, deque[float]] = {}
        self._last_seen: dict[str, float] = {}
        self._max_keys = max_keys
        self._op_count = 0
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._last_seen.clear()
            self._op_count = 0

    def _evict_stale_locked(self, now: float, max_idle_seconds: float) -> None:
        stale = [k for k, ts in self._last_seen.items() if now - ts > max_idle_seconds]
        for k in stale:
            self._buckets.pop(k, None)
            self._last_seen.pop(k, None)
        if len(self._buckets) > self._max_keys:
            overflow = len(self._buckets) - self._max_keys
            oldest_keys = sorted(self._last_seen.items(), key=lambda kv: kv[1])[:overflow]
            for k, _ in oldest_keys:
                self._buckets.pop(k, None)
                self._last_seen.pop(k, None)

    def check(self, key: str, limit: int, window_seconds: int = 60) -> tuple[bool, int]:
        if limit <= 0:
            return True, 0
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            self._op_count += 1
            if self._op_count % 256 == 0 or len(self._buckets) >= self._max_keys:
                self._evict_stale_locked(now, max(float(window_seconds) * 2.0, 300.0))

            dq = self._buckets.get(key)
            if dq is None:
                dq = deque()
                self._buckets[key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            self._last_seen[key] = now
            if len(dq) >= limit:
                retry_after = max(1, int(window_seconds - (now - dq[0])))
                return False, retry_after
            dq.append(now)
            return True, 0


rate_limiter = SlidingWindowRateLimiter()


def get_client_ip(request: Request) -> str:
    """Resolve client IP safely, trusting X-Forwarded-For only from configured trusted proxies."""
    client_host = request.client.host if request.client and request.client.host else "unknown"
    trusted_raw = (getattr(settings, "TRUSTED_PROXIES", "") or "").strip()
    if not trusted_raw:
        return client_host
    trusted_set = {p.strip() for p in trusted_raw.split(",") if p.strip()}
    if "*" not in trusted_set and client_host not in trusted_set:
        return client_host
    xff = request.headers.get("x-forwarded-for", "")
    hops = [h.strip() for h in xff.split(",") if h.strip()]
    if not hops:
        return client_host
    # Pick rightmost non-trusted hop so spoofed leftmost entries cannot bypass limits.
    for hop in reversed(hops):
        if hop not in trusted_set:
            return hop
    return hops[0]


def rate_limit(bucket: str, max_requests: int, window_seconds: int = 60) -> Callable:
    def _dep(request: Request) -> None:
        if not settings.RATE_LIMIT_ENABLED:
            return
        ip = get_client_ip(request)
        allowed, retry_after = rate_limiter.check(
            f"{bucket}:{ip}",
            limit=max_requests,
            window_seconds=window_seconds,
        )
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Quá nhiều yêu cầu. Vui lòng thử lại sau giây lát.",
                headers={"Retry-After": str(retry_after)},
            )

    return _dep

