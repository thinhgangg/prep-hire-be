from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt
from fastapi import HTTPException, Response, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.refresh_token import RefreshToken
from app.models.user import User

logger = logging.getLogger(__name__)


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def set_refresh_cookie(response: Response, refresh_token: str) -> None:
    """Attach refresh token as an HttpOnly cookie scoped strictly to /api/v1/auth."""
    max_age = max(60, int(settings.REFRESH_TOKEN_EXPIRE_DAYS) * 86400)
    secure = bool(settings.REFRESH_COOKIE_SECURE or settings.is_production)
    samesite = "none" if secure else "lax"
    response.set_cookie(
        key=settings.REFRESH_COOKIE_NAME,
        value=refresh_token,
        max_age=max_age,
        httponly=True,
        secure=secure,
        samesite=samesite,
        path=settings.REFRESH_COOKIE_PATH,
    )


def clear_refresh_cookie(response: Response) -> None:
    secure = bool(settings.REFRESH_COOKIE_SECURE or settings.is_production)
    samesite = "none" if secure else "lax"
    response.delete_cookie(
        key=settings.REFRESH_COOKIE_NAME,
        path=settings.REFRESH_COOKIE_PATH,
        httponly=True,
        secure=secure,
        samesite=samesite,
    )


def _encode_refresh_jwt(user_id: int, family_id: str, jti: str, expires_at: datetime) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "jti": jti,
        "fam": family_id,
        "typ": "refresh",
        "iat": now,
        "exp": expires_at,
    }
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def _decode_refresh_jwt(raw_token: str) -> dict:
    try:
        payload = jwt.decode(
            raw_token,
            settings.JWT_SECRET,
            algorithms=[settings.JWT_ALGORITHM],
            options={"require": ["exp", "sub", "jti", "fam", "typ"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.",
        ) from exc
    except jwt.InvalidTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Phiên đăng nhập không hợp lệ hoặc đã hết hạn. Vui lòng đăng nhập lại.",
        ) from exc

    if payload.get("typ") != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Phiên đăng nhập không hợp lệ hoặc đã hết hạn. Vui lòng đăng nhập lại.",
        )
    return payload


def issue_refresh_token(
    db: Session,
    user: User,
    *,
    family_id: Optional[str] = None,
    user_agent: Optional[str] = None,
    ip_address: Optional[str] = None,
    commit: bool = True,
) -> tuple[str, RefreshToken]:
    """Create and persist a new hashed refresh token record for the user."""
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(days=max(1, int(settings.REFRESH_TOKEN_EXPIRE_DAYS)))
    fam = family_id or secrets.token_urlsafe(24)
    jti = secrets.token_urlsafe(24)
    raw_token = _encode_refresh_jwt(user.user_id, fam, jti, expires_at)

    record = RefreshToken(
        user_id=user.user_id,
        family_id=fam,
        jti=jti,
        token_hash=_hash_token(raw_token),
        expires_at=expires_at,
        revoked_at=None,
        replaced_by_jti=None,
        user_agent=(user_agent or "")[:255] or None,
        ip_address=(ip_address or "")[:64] or None,
        created_at=now,
    )
    db.add(record)

    # Opportunistically prune already-expired tokens for this user
    try:
        with db.begin_nested():
            db.query(RefreshToken).filter(
                RefreshToken.user_id == user.user_id,
                RefreshToken.expires_at < now,
            ).delete(synchronize_session=False)
    except SQLAlchemyError:
        pass

    if commit:
        db.commit()
        db.refresh(record)
    else:
        db.flush()
    return raw_token, record


def revoke_family(db: Session, family_id: str, *, commit: bool = True) -> int:
    """Revoke every token in a rotation family (used on reuse detection & logout)."""
    now = datetime.now(timezone.utc)
    updated = (
        db.query(RefreshToken)
        .filter(
            RefreshToken.family_id == family_id,
            RefreshToken.revoked_at.is_(None),
        )
        .update({RefreshToken.revoked_at: now}, synchronize_session=False)
    )
    if commit:
        db.commit()
    return int(updated or 0)


def revoke_all_user_tokens(db: Session, user_id: int, *, commit: bool = True) -> int:
    """Revoke all active refresh tokens belonging to a user across all devices."""
    now = datetime.now(timezone.utc)
    try:
        updated = (
            db.query(RefreshToken)
            .filter(
                RefreshToken.user_id == user_id,
                RefreshToken.revoked_at.is_(None),
            )
            .update({RefreshToken.revoked_at: now}, synchronize_session=False)
        )
        if commit:
            db.commit()
        return int(updated or 0)
    except SQLAlchemyError as exc:
        if commit:
            db.rollback()
        logger.warning("Could not revoke refresh tokens for user %s: %s", user_id, exc)
        return 0


def rotate_refresh_token(
    db: Session,
    raw_token: str,
    *,
    user_agent: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> tuple[User, str]:
    """Validate and rotate a refresh token; revokes entire family on replay/reuse."""
    payload = _decode_refresh_jwt(raw_token)
    sub = str(payload.get("sub") or "").strip()
    if not sub.isdigit():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Phiên đăng nhập không hợp lệ hoặc đã hết hạn. Vui lòng đăng nhập lại.",
        )
    token_uid = int(sub)
    token_hash = _hash_token(raw_token)

    record = (
        db.query(RefreshToken)
        .filter(RefreshToken.token_hash == token_hash)
        .first()
    )
    if record is None or record.user_id != token_uid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Phiên đăng nhập không hợp lệ hoặc đã hết hạn. Vui lòng đăng nhập lại.",
        )

    now = datetime.now(timezone.utc)

    # Reuse / Theft detection: if an already-revoked refresh token is presented again,
    # immediately invalidate the entire session family so both attacker and victim must re-login.
    if record.revoked_at is not None:
        logger.warning(
            "Refresh token reuse detected for user_id=%s family_id=%s jti=%s; revoking family.",
            record.user_id,
            record.family_id,
            record.jti,
        )
        revoke_family(db, record.family_id, commit=True)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Phát hiện phiên đăng nhập bất thường. Toàn bộ thiết bị đã được đăng xuất để bảo mật, vui lòng đăng nhập lại.",
        )

    if _as_utc(record.expires_at) <= now:
        record.revoked_at = now
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.",
        )

    db_user = db.query(User).filter(User.user_id == record.user_id).first()
    if db_user is None:
        revoke_family(db, record.family_id, commit=True)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Tài khoản không còn tồn tại.",
        )
    if getattr(db_user, "is_active", True) is False:
        revoke_all_user_tokens(db, db_user.user_id, commit=True)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tài khoản đã bị khóa. Vui lòng liên hệ Quản trị viên.",
        )

    # Atomic single-use rotation: revoke current token and issue replacement in same family
    new_raw, new_record = issue_refresh_token(
        db,
        db_user,
        family_id=record.family_id,
        user_agent=user_agent,
        ip_address=ip_address,
        commit=False,
    )
    record.revoked_at = now
    record.replaced_by_jti = new_record.jti
    db.commit()
    return db_user, new_raw


def revoke_by_raw_token(db: Session, raw_token: str) -> bool:
    """Revoke the session family identified by a refresh token on logout."""
    if not raw_token:
        return False
    token_hash = _hash_token(raw_token)
    record = (
        db.query(RefreshToken)
        .filter(RefreshToken.token_hash == token_hash)
        .first()
    )
    if record is None:
        return False
    revoke_family(db, record.family_id, commit=True)
    return True

