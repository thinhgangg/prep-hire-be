from __future__ import annotations

import logging
import re
import threading
from typing import Any, Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]")


class EvidenceStorageService:
    """
    Storage adapter for full-session video+audio evidence recordings.
    Currently backed by Supabase Storage (Private Bucket + Signed URLs).
    Designed as a self-contained adapter so swapping to Cloudflare R2/S3 later
    only requires replacing this class without touching API routes or Frontend.
    """

    def __init__(self) -> None:
        self._client: Any | None = None
        self._lock = threading.Lock()
        self._bucket_ready = False

    def is_configured(self) -> bool:
        return bool(
            (settings.SUPABASE_URL or "").strip()
            and (settings.SUPABASE_SERVICE_ROLE_KEY or "").strip()
        )

    def _get_client(self) -> Any:
        if not self.is_configured():
            raise RuntimeError(
                "Supabase Storage chưa được cấu hình (thiếu SUPABASE_URL hoặc SUPABASE_SERVICE_ROLE_KEY)."
            )
        if self._client is not None:
            return self._client
        with self._lock:
            if self._client is None:
                from supabase import create_client

                self._client = create_client(
                    settings.SUPABASE_URL.strip(),
                    settings.SUPABASE_SERVICE_ROLE_KEY.strip(),
                )
        return self._client

    def ensure_bucket(self) -> str:
        bucket = (settings.EVIDENCE_STORAGE_BUCKET or "interview-evidence").strip()
        if self._bucket_ready:
            return bucket
        client = self._get_client()
        with self._lock:
            if self._bucket_ready:
                return bucket
            try:
                existing = {b.name for b in client.storage.list_buckets()}
                if bucket not in existing:
                    client.storage.create_bucket(
                        bucket,
                        options={
                            "public": False,
                            "file_size_limit": 50 * 1024 * 1024,
                            "allowed_mime_types": [
                                "video/webm",
                                "video/mp4",
                                "application/octet-stream",
                            ],
                        },
                    )
                    logger.info("Created private Supabase Storage bucket '%s'", bucket)
            except Exception as exc:
                # Ignore "already exists" race conditions; surface real permission errors
                if "already exists" not in str(exc).lower() and "duplicate" not in str(exc).lower():
                    logger.warning("ensure_bucket('%s') warning: %s", bucket, exc)
            self._bucket_ready = True
        return bucket

    @staticmethod
    def sanitize_session_id(session_id: str) -> str:
        clean = _SAFE_ID_RE.sub("", (session_id or "").strip())
        if not clean:
            raise ValueError("Invalid session_id")
        return clean[:80]

    @classmethod
    def build_object_path(cls, session_id: str, mime_type: str = "video/webm") -> str:
        sid = cls.sanitize_session_id(session_id)
        ext = "mp4" if "mp4" in (mime_type or "").lower() else "webm"
        return f"sessions/{sid}/recording.{ext}"

    def upload_video(
        self,
        session_id: str,
        data: bytes,
        content_type: str = "video/webm",
    ) -> dict[str, Any]:
        bucket = self.ensure_bucket()
        client = self._get_client()
        clean_mime = (content_type or "video/webm").split(";")[0].strip().lower()
        if clean_mime not in {"video/webm", "video/mp4"}:
            clean_mime = "video/webm"
        object_path = self.build_object_path(session_id, clean_mime)

        client.storage.from_(bucket).upload(
            path=object_path,
            file=data,
            file_options={
                "content-type": clean_mime,
                "upsert": "true",
                "cache-control": "3600",
            },
        )
        signed_url = self.create_signed_url(object_path)
        return {
            "storage_path": object_path,
            "mime_type": clean_mime,
            "size_bytes": len(data),
            "signed_url": signed_url,
            "expires_in": settings.EVIDENCE_SIGNED_URL_TTL_SECONDS,
        }

    def create_signed_url(
        self,
        object_path: str,
        expires_in: Optional[int] = None,
    ) -> Optional[str]:
        if not self.is_configured():
            return None
        bucket = self.ensure_bucket()
        client = self._get_client()
        ttl = int(expires_in or settings.EVIDENCE_SIGNED_URL_TTL_SECONDS or 3600)
        try:
            res = client.storage.from_(bucket).create_signed_url(object_path, ttl)
            if isinstance(res, dict):
                return res.get("signedURL") or res.get("signedUrl") or res.get("signed_url")
            return getattr(res, "signedURL", None) or getattr(res, "signed_url", None)
        except Exception as exc:
            logger.debug("create_signed_url(%s) miss: %s", object_path, exc)
            return None

    def get_session_video(self, session_id: str) -> Optional[dict[str, Any]]:
        if not self.is_configured():
            return None
        sid = self.sanitize_session_id(session_id)
        bucket = self.ensure_bucket()
        client = self._get_client()
        folder = f"sessions/{sid}"
        try:
            items = client.storage.from_(bucket).list(path=folder)
        except Exception as exc:
            logger.debug("list(%s) failed: %s", folder, exc)
            return None

        if not items:
            return None

        # Prefer recording.webm, fallback to recording.mp4 or first video object
        chosen = None
        for candidate_name in ("recording.webm", "recording.mp4"):
            for item in items:
                if isinstance(item, dict) and item.get("name") == candidate_name:
                    chosen = item
                    break
            if chosen:
                break
        if chosen is None:
            for item in items:
                if isinstance(item, dict) and item.get("name"):
                    chosen = item
                    break
        if chosen is None:
            return None

        name = str(chosen["name"])
        object_path = f"{folder}/{name}"
        signed_url = self.create_signed_url(object_path)
        if not signed_url:
            return None
        metadata = chosen.get("metadata") if isinstance(chosen.get("metadata"), dict) else {}
        mime_type = (
            metadata.get("mimetype")
            or ("video/mp4" if name.endswith(".mp4") else "video/webm")
        )
        size_bytes = metadata.get("size")
        return {
            "storage_path": object_path,
            "signed_url": signed_url,
            "mime_type": mime_type,
            "size_bytes": int(size_bytes) if isinstance(size_bytes, (int, float)) else None,
            "expires_in": settings.EVIDENCE_SIGNED_URL_TTL_SECONDS,
        }

    def delete_session_video(self, session_id: str) -> bool:
        if not self.is_configured():
            return False
        try:
            sid = self.sanitize_session_id(session_id)
            bucket = self.ensure_bucket()
            client = self._get_client()
            paths = [f"sessions/{sid}/recording.webm", f"sessions/{sid}/recording.mp4"]
            client.storage.from_(bucket).remove(paths)
            return True
        except Exception as exc:
            logger.debug("delete_session_video(%s) ignored: %s", session_id, exc)
            return False


evidence_storage = EvidenceStorageService()

