from __future__ import annotations

import logging
import re
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from starlette.concurrency import run_in_threadpool

from app.api.ai_proxy import get_proxy_client
from app.core.config import settings
from app.core.security import AuthenticatedUser, get_current_user_dep, rate_limit
from app.services.evidence_storage import evidence_storage

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/evidence", tags=["Video Evidence"])

_ALLOWED_VIDEO_EXTENSIONS = {".webm", ".mp4"}
_ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".webp", ".png"}
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,80}$")
_CLIP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
_READ_CHUNK_SIZE = 1024 * 1024  # 1 MB


def _validate_session_id(session_id: str) -> str:
    cleaned = (session_id or "").strip()
    if not _SESSION_ID_RE.match(cleaned):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mã phiên phỏng vấn không hợp lệ.",
        )
    return cleaned


def _validate_clip_id(clip_id: str) -> str:
    cleaned = (clip_id or "").strip()
    if not _CLIP_ID_RE.match(cleaned):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mã clip bằng chứng không hợp lệ.",
        )
    return cleaned


def _has_valid_video_magic(data: bytes) -> bool:
    """Validate WebM/MKV EBML magic bytes or MP4/ISO-BMFF ftyp box header."""
    if len(data) < 12:
        return False
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return True  # WebM / Matroska EBML
    if data[4:8] == b"ftyp":
        return True  # MP4 / ISO BMFF
    return False


def _detect_valid_image_mime(data: bytes) -> Optional[str]:
    """Validate JPEG, PNG, or WebP magic bytes and return canonical MIME type."""
    if len(data) < 12:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


async def _read_upload_limited(upload: UploadFile, max_bytes: int, limit_label: str) -> bytes:
    """Read upload in chunks and abort immediately with 413 if limit is exceeded."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(_READ_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"Tệp tải lên vượt quá giới hạn {limit_label}.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def _verify_session_access(
    session_id: str,
    current_user: AuthenticatedUser,
) -> dict[str, Any]:
    """Delegate IDOR/ownership check to prep-hire-ai using trusted gateway identity headers."""
    safe_id = _validate_session_id(session_id)
    ai_url = f"{settings.AI_SERVICE_URL.rstrip('/')}/api/v1/interview/sessions/{safe_id}"
    headers: dict[str, str] = {
        "X-User-Id": str(current_user.user_id_num),
        "X-User-Role": current_user.role.upper(),
        "X-User-Email": current_user.email or "",
    }
    if settings.INTERNAL_SERVICE_SECRET:
        headers["X-Internal-Service-Key"] = settings.INTERNAL_SERVICE_SECRET

    try:
        resp = await get_proxy_client().get(ai_url, headers=headers, timeout=15.0)
    except httpx.RequestError as exc:
        logger.error("Evidence session verification failed for %s: %s", safe_id, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Không thể xác minh phiên phỏng vấn với dịch vụ AI.",
        ) from exc

    if resp.status_code == 404:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Không tìm thấy phiên phỏng vấn.",
        )
    if resp.status_code == 403:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bạn không có quyền truy cập bằng chứng của phiên này.",
        )
    if resp.status_code >= 400:
        raise HTTPException(
            status_code=resp.status_code,
            detail="Không thể xác minh quyền truy cập phiên phỏng vấn.",
        )
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _assert_can_upload_evidence(
    session_info: dict[str, Any],
    current_user: AuthenticatedUser,
) -> None:
    role = current_user.role.upper()
    owner_uid = session_info.get("user_id")
    if role == "HR":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Nhà tuyển dụng không có quyền ghi đè bằng chứng của ứng viên.",
        )
    if role != "ADMIN" and owner_uid is not None and int(owner_uid) != current_user.user_id_num:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bạn không có quyền tải lên bằng chứng cho phiên này.",
        )


@router.post(
    "/sessions/{session_id}/clips/{clip_id}",
    dependencies=[Depends(rate_limit("evidence_clip_upload", settings.RATE_LIMIT_API_PER_MIN))],
)
async def upload_violation_evidence_clip(
    session_id: str,
    clip_id: str,
    clip: UploadFile = File(...),
    thumbnail: Optional[UploadFile] = File(None),
    duration_sec: float = Form(0.0),
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
) -> dict[str, Any]:
    """
    Upload a short (10-15s) violation evidence clip plus an optional tiny JPEG preview thumbnail
    to private Supabase Storage. Designed for background uploads during the interview.
    """
    safe_sid = _validate_session_id(session_id)
    safe_cid = _validate_clip_id(clip_id)
    session_info = (await _verify_session_access(safe_sid, current_user)) or {}
    _assert_can_upload_evidence(session_info, current_user)

    if not evidence_storage.is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Supabase Storage chưa được cấu hình trên máy chủ.",
        )

    role = current_user.role.upper()
    if role != "ADMIN":
        existing_ids = await run_in_threadpool(evidence_storage.list_session_clip_ids, safe_sid)
        if safe_cid in existing_ids:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Clip bằng chứng này đã được lưu và không thể ghi đè.",
            )
        max_clips = max(1, int(settings.EVIDENCE_MAX_CLIPS_PER_SESSION))
        if len(existing_ids) >= max_clips:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Phiên phỏng vấn đã đạt giới hạn tối đa {max_clips} clip bằng chứng.",
            )

    max_clip_bytes = max(1, int(settings.EVIDENCE_MAX_CLIP_MB)) * 1024 * 1024
    clip_bytes = await _read_upload_limited(
        clip,
        max_clip_bytes,
        f"{settings.EVIDENCE_MAX_CLIP_MB} MB",
    )
    if not clip_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tệp clip bằng chứng rỗng.",
        )

    filename = (clip.filename or f"{safe_cid}.webm").lower()
    raw_mime = (clip.content_type or "video/webm").split(";")[0].strip().lower()
    mime_ok = raw_mime in {"video/webm", "video/mp4", "application/octet-stream"}
    ext_ok = any(filename.endswith(ext) for ext in _ALLOWED_VIDEO_EXTENSIONS)
    if not (mime_ok and ext_ok) or not _has_valid_video_magic(clip_bytes):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Chỉ hỗ trợ tệp clip WebM hoặc MP4 hợp lệ.",
        )
    final_video_mime = (
        "video/mp4"
        if (clip_bytes[4:8] == b"ftyp" or "mp4" in raw_mime or filename.endswith(".mp4"))
        else "video/webm"
    )

    thumb_bytes: Optional[bytes] = None
    thumb_mime = "image/jpeg"
    if thumbnail is not None:
        max_thumb_bytes = max(16, int(settings.EVIDENCE_MAX_THUMBNAIL_KB)) * 1024
        raw_thumb = await _read_upload_limited(
            thumbnail,
            max_thumb_bytes,
            f"{settings.EVIDENCE_MAX_THUMBNAIL_KB} KB",
        )
        if raw_thumb:
            thumb_name = (thumbnail.filename or "thumb.jpg").lower()
            detected_mime = _detect_valid_image_mime(raw_thumb)
            thumb_ext_ok = any(thumb_name.endswith(ext) for ext in _ALLOWED_IMAGE_EXTENSIONS)
            if detected_mime and thumb_ext_ok:
                thumb_bytes = raw_thumb
                thumb_mime = detected_mime
            else:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Ảnh thumbnail preview không đúng định dạng JPEG/PNG/WebP.",
                )

    try:
        uploaded = await run_in_threadpool(
            evidence_storage.upload_violation_clip,
            safe_sid,
            safe_cid,
            clip_bytes,
            final_video_mime,
            thumb_bytes,
            thumb_mime,
        )
    except Exception as exc:
        logger.error(
            "Failed to upload violation clip %s for session %s: %s",
            safe_cid,
            safe_sid,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể lưu clip bằng chứng lên hệ thống lưu trữ.",
        ) from exc

    return {
        "status": "ok",
        "session_id": safe_sid,
        "duration_sec": max(0.0, round(float(duration_sec or 0.0), 1)),
        **uploaded,
    }


@router.get(
    "/sessions/{session_id}/clips",
    dependencies=[Depends(rate_limit("evidence_read", settings.RATE_LIMIT_API_PER_MIN))],
)
async def list_session_violation_clips(
    session_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
) -> dict[str, Any]:
    """Return signed URLs for all stored violation clips & preview thumbnails of a session."""
    safe_id = _validate_session_id(session_id)
    await _verify_session_access(safe_id, current_user)

    if not evidence_storage.is_configured():
        return {"session_id": safe_id, "has_clips": False, "clips": []}

    clips = await run_in_threadpool(evidence_storage.list_session_clips, safe_id)
    return {
        "session_id": safe_id,
        "has_clips": len(clips) > 0,
        "clips": clips,
    }


@router.post(
    "/sessions/{session_id}/video",
    dependencies=[Depends(rate_limit("evidence_upload", settings.RATE_LIMIT_API_PER_MIN))],
)
async def upload_session_evidence_video(
    session_id: str,
    video: UploadFile = File(...),
    duration_sec: float = Form(0.0),
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
) -> dict[str, Any]:
    """Upload full-session video+audio evidence recording (legacy compatibility endpoint)."""
    safe_id = _validate_session_id(session_id)
    session_info = (await _verify_session_access(safe_id, current_user)) or {}
    _assert_can_upload_evidence(session_info, current_user)

    if not evidence_storage.is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Supabase Storage chưa được cấu hình trên máy chủ.",
        )

    role = current_user.role.upper()
    if role != "ADMIN":
        existing = await run_in_threadpool(evidence_storage.get_session_video, safe_id)
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Video bằng chứng của phiên này đã được lưu và không thể ghi đè.",
            )

    max_bytes = max(1, int(settings.EVIDENCE_MAX_UPLOAD_MB)) * 1024 * 1024
    content = await _read_upload_limited(
        video,
        max_bytes,
        f"{settings.EVIDENCE_MAX_UPLOAD_MB} MB",
    )
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tệp video rỗng.",
        )

    filename = (video.filename or "recording.webm").lower()
    raw_mime = (video.content_type or "video/webm").split(";")[0].strip().lower()
    mime_ok = raw_mime in {"video/webm", "video/mp4", "application/octet-stream"}
    ext_ok = any(filename.endswith(ext) for ext in _ALLOWED_VIDEO_EXTENSIONS)
    if not (mime_ok and ext_ok) or not _has_valid_video_magic(content):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Chỉ hỗ trợ tệp video WebM hoặc MP4 hợp lệ.",
        )
    final_mime = (
        "video/mp4"
        if (content[4:8] == b"ftyp" or "mp4" in raw_mime or filename.endswith(".mp4"))
        else "video/webm"
    )

    try:
        uploaded = await run_in_threadpool(
            evidence_storage.upload_video,
            safe_id,
            content,
            final_mime,
        )
    except Exception as exc:
        logger.error("Failed to upload evidence video for session %s: %s", safe_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể lưu video bằng chứng lên hệ thống lưu trữ.",
        ) from exc

    return {
        "status": "ok",
        "session_id": safe_id,
        "has_video": True,
        "duration_sec": max(0.0, round(float(duration_sec or 0.0), 1)),
        **uploaded,
    }


@router.get(
    "/sessions/{session_id}/video",
    dependencies=[Depends(rate_limit("evidence_read", settings.RATE_LIMIT_API_PER_MIN))],
)
async def get_session_evidence_video(
    session_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
) -> dict[str, Any]:
    """
    Return signed URLs for a session's violation clips + thumbnails AND (if present)
    the legacy full-session video recording for 100% backward compatibility.
    """
    safe_id = _validate_session_id(session_id)
    await _verify_session_access(safe_id, current_user)

    if not evidence_storage.is_configured():
        return {
            "session_id": safe_id,
            "has_video": False,
            "signed_url": None,
            "has_clips": False,
            "clips": [],
        }

    info: Optional[dict[str, Any]] = await run_in_threadpool(
        evidence_storage.get_session_video, safe_id
    )
    clips: list[dict[str, Any]] = await run_in_threadpool(
        evidence_storage.list_session_clips, safe_id
    )

    if not info:
        return {
            "session_id": safe_id,
            "has_video": False,
            "signed_url": None,
            "has_clips": len(clips) > 0,
            "clips": clips,
        }

    return {
        "session_id": safe_id,
        "has_video": True,
        "has_clips": len(clips) > 0,
        "clips": clips,
        **info,
    }


@router.delete(
    "/sessions/{session_id}/video",
    dependencies=[Depends(rate_limit("evidence_delete", settings.RATE_LIMIT_AUTH_PER_MIN))],
)
async def delete_session_evidence_video(
    session_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
) -> dict[str, Any]:
    safe_id = _validate_session_id(session_id)
    if current_user.role.upper() != "ADMIN":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Chỉ Quản trị viên mới được xóa trực tiếp video bằng chứng.",
        )
    await _verify_session_access(safe_id, current_user)
    deleted = await run_in_threadpool(evidence_storage.delete_session_video, safe_id)
    return {"status": "deleted" if deleted else "not_found", "session_id": safe_id}
