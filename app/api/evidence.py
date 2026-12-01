from __future__ import annotations

import logging
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status

from app.core.config import settings
from app.core.security import AuthenticatedUser, get_current_user_dep, rate_limit
from app.services.evidence_storage import evidence_storage

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/evidence", tags=["Video Evidence"])

_ALLOWED_VIDEO_EXTENSIONS = {".webm", ".mp4"}


async def _verify_session_access(
    session_id: str,
    current_user: AuthenticatedUser,
) -> None:
    """Delegate IDOR/ownership check to prep-hire-ai using trusted gateway identity headers."""
    ai_url = f"{settings.AI_SERVICE_URL.rstrip('/')}/api/v1/interview/sessions/{session_id}"
    headers: dict[str, str] = {
        "X-User-Id": str(current_user.user_id_num),
        "X-User-Role": current_user.role.upper(),
        "X-User-Email": current_user.email or "",
    }
    if settings.INTERNAL_SERVICE_SECRET:
        headers["X-Internal-Service-Key"] = settings.INTERNAL_SERVICE_SECRET

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(ai_url, headers=headers)
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Không thể xác minh phiên phỏng vấn với AI service: {exc}",
        ) from exc

    if resp.status_code == 404:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Không tìm thấy phiên phỏng vấn.",
        )
    if resp.status_code == 403:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bạn không có quyền truy cập video bằng chứng của phiên này.",
        )
    if resp.status_code >= 400:
        raise HTTPException(
            status_code=resp.status_code,
            detail="Không thể xác minh quyền truy cập phiên phỏng vấn.",
        )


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
    """Upload full-session video+audio evidence recording to private Supabase Storage."""
    await _verify_session_access(session_id, current_user)

    if not evidence_storage.is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Supabase Storage chưa được cấu hình trên máy chủ.",
        )

    content = await video.read()
    max_bytes = max(1, int(settings.EVIDENCE_MAX_UPLOAD_MB)) * 1024 * 1024
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tệp video rỗng.",
        )
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Video vượt quá giới hạn {settings.EVIDENCE_MAX_UPLOAD_MB} MB.",
        )

    filename = (video.filename or "recording.webm").lower()
    raw_mime = (video.content_type or "video/webm").split(";")[0].strip().lower()
    if raw_mime not in {"video/webm", "video/mp4", "application/octet-stream"} and not any(
        filename.endswith(ext) for ext in _ALLOWED_VIDEO_EXTENSIONS
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Chỉ hỗ trợ định dạng video WebM hoặc MP4.",
        )
    final_mime = "video/mp4" if ("mp4" in raw_mime or filename.endswith(".mp4")) else "video/webm"

    try:
        uploaded = evidence_storage.upload_video(
            session_id=session_id,
            data=content,
            content_type=final_mime,
        )
    except Exception as exc:
        logger.error("Failed to upload evidence video for session %s: %s", session_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Không thể lưu video bằng chứng lên Supabase Storage: {exc}",
        ) from exc

    return {
        "status": "ok",
        "session_id": session_id,
        "has_video": True,
        "duration_sec": max(0.0, round(float(duration_sec or 0.0), 1)),
        **uploaded,
    }


@router.get("/sessions/{session_id}/video")
async def get_session_evidence_video(
    session_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
) -> dict[str, Any]:
    """Return a time-limited Signed URL to stream full-session video+audio evidence."""
    await _verify_session_access(session_id, current_user)

    if not evidence_storage.is_configured():
        return {"session_id": session_id, "has_video": False, "signed_url": None}

    info: Optional[dict[str, Any]] = evidence_storage.get_session_video(session_id)
    if not info:
        return {"session_id": session_id, "has_video": False, "signed_url": None}

    return {
        "session_id": session_id,
        "has_video": True,
        **info,
    }


@router.delete("/sessions/{session_id}/video")
async def delete_session_evidence_video(
    session_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
) -> dict[str, Any]:
    await _verify_session_access(session_id, current_user)
    deleted = evidence_storage.delete_session_video(session_id)
    return {"status": "deleted" if deleted else "not_found", "session_id": session_id}

