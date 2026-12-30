from __future__ import annotations

import logging
import re
import threading
from typing import Any, Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]")
_VIDEO_EXTENSIONS = (".webm", ".mp4")
_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".webp", ".png")
_ALLOWED_BUCKET_MIMES = [
    "video/webm",
    "video/mp4",
    "image/jpeg",
    "image/webp",
    "image/png",
    "application/octet-stream",
]


class EvidenceStorageService:
    """
    Storage adapter for interview violation clips, preview thumbnails, and legacy full-session videos.
    Backed by Supabase Storage (Private Bucket + Signed URLs).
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
            max_limit = max(1, int(settings.EVIDENCE_MAX_UPLOAD_MB)) * 1024 * 1024
            bucket_options = {
                "public": False,
                "file_size_limit": max_limit,
                "allowed_mime_types": _ALLOWED_BUCKET_MIMES,
            }
            try:
                existing = {b.name for b in client.storage.list_buckets()}
                if bucket not in existing:
                    client.storage.create_bucket(bucket, options=bucket_options)
                    logger.info("Created private Supabase Storage bucket '%s'", bucket)
                else:
                    # Ensure existing buckets also allow preview thumbnail image MIME types.
                    try:
                        client.storage.update_bucket(bucket, options=bucket_options)
                    except Exception as update_exc:
                        logger.debug("update_bucket('%s') skipped: %s", bucket, update_exc)
                self._bucket_ready = True
            except Exception as exc:
                err_lower = str(exc).lower()
                if "already exists" in err_lower or "duplicate" in err_lower:
                    self._bucket_ready = True
                else:
                    logger.warning("ensure_bucket('%s') transient warning: %s", bucket, exc)
        return bucket

    @staticmethod
    def sanitize_session_id(session_id: str) -> str:
        clean = _SAFE_ID_RE.sub("", (session_id or "").strip())
        if not clean:
            raise ValueError("Invalid session_id")
        return clean[:80]

    @staticmethod
    def sanitize_clip_id(clip_id: str) -> str:
        clean = _SAFE_ID_RE.sub("", (clip_id or "").strip())
        if len(clean) < 3:
            raise ValueError("Invalid clip_id")
        return clean[:64]

    @classmethod
    def build_object_path(cls, session_id: str, mime_type: str = "video/webm") -> str:
        sid = cls.sanitize_session_id(session_id)
        ext = "mp4" if "mp4" in (mime_type or "").lower() else "webm"
        return f"sessions/{sid}/recording.{ext}"

    @classmethod
    def build_clip_path(
        cls,
        session_id: str,
        clip_id: str,
        mime_type: str = "video/webm",
    ) -> str:
        sid = cls.sanitize_session_id(session_id)
        cid = cls.sanitize_clip_id(clip_id)
        ext = "mp4" if "mp4" in (mime_type or "").lower() else "webm"
        return f"sessions/{sid}/clips/{cid}.{ext}"

    @classmethod
    def build_thumbnail_path(
        cls,
        session_id: str,
        clip_id: str,
        mime_type: str = "image/jpeg",
    ) -> str:
        sid = cls.sanitize_session_id(session_id)
        cid = cls.sanitize_clip_id(clip_id)
        lower = (mime_type or "image/jpeg").lower()
        ext = "webp" if "webp" in lower else "png" if "png" in lower else "jpg"
        return f"sessions/{sid}/thumbnails/{cid}.{ext}"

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

    def upload_violation_clip(
        self,
        session_id: str,
        clip_id: str,
        video_data: bytes,
        video_content_type: str = "video/webm",
        thumbnail_data: Optional[bytes] = None,
        thumbnail_content_type: str = "image/jpeg",
    ) -> dict[str, Any]:
        bucket = self.ensure_bucket()
        client = self._get_client()

        clean_video_mime = (video_content_type or "video/webm").split(";")[0].strip().lower()
        if clean_video_mime not in {"video/webm", "video/mp4"}:
            clean_video_mime = "video/webm"

        cid = self.sanitize_clip_id(clip_id)
        clip_path = self.build_clip_path(session_id, cid, clean_video_mime)

        client.storage.from_(bucket).upload(
            path=clip_path,
            file=video_data,
            file_options={
                "content-type": clean_video_mime,
                "upsert": "true",
                "cache-control": "3600",
            },
        )
        clip_signed_url = self.create_signed_url(clip_path)

        thumbnail_path: Optional[str] = None
        thumbnail_signed_url: Optional[str] = None
        if thumbnail_data:
            clean_thumb_mime = (thumbnail_content_type or "image/jpeg").split(";")[0].strip().lower()
            if clean_thumb_mime not in {"image/jpeg", "image/webp", "image/png"}:
                clean_thumb_mime = "image/jpeg"
            candidate_thumb_path = self.build_thumbnail_path(session_id, cid, clean_thumb_mime)
            try:
                client.storage.from_(bucket).upload(
                    path=candidate_thumb_path,
                    file=thumbnail_data,
                    file_options={
                        "content-type": clean_thumb_mime,
                        "upsert": "true",
                        "cache-control": "3600",
                    },
                )
                thumbnail_path = candidate_thumb_path
                thumbnail_signed_url = self.create_signed_url(candidate_thumb_path)
            except Exception as exc:
                # Never fail the violation clip upload if optional preview thumbnail fails.
                logger.warning(
                    "Thumbnail upload skipped for session=%s clip=%s: %s",
                    session_id,
                    cid,
                    exc,
                )

        return {
            "clip_id": cid,
            "clip_path": clip_path,
            "signed_url": clip_signed_url,
            "mime_type": clean_video_mime,
            "size_bytes": len(video_data),
            "thumbnail_path": thumbnail_path,
            "thumbnail_signed_url": thumbnail_signed_url,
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
        """Return legacy full-session video object if present (ignoring clips/ and thumbnails/ subfolders)."""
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

        video_items = [
            item
            for item in items
            if isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and item["name"].lower().endswith(_VIDEO_EXTENSIONS)
        ]
        if not video_items:
            return None

        chosen = None
        for candidate_name in ("recording.webm", "recording.mp4"):
            for item in video_items:
                if item["name"] == candidate_name:
                    chosen = item
                    break
            if chosen:
                break
        if chosen is None:
            chosen = video_items[0]

        name = str(chosen["name"])
        object_path = f"{folder}/{name}"
        signed_url = self.create_signed_url(object_path)
        if not signed_url:
            return None
        metadata = chosen.get("metadata") if isinstance(chosen.get("metadata"), dict) else {}
        mime_type = (
            metadata.get("mimetype")
            or ("video/mp4" if name.lower().endswith(".mp4") else "video/webm")
        )
        size_bytes = metadata.get("size")
        return {
            "storage_path": object_path,
            "signed_url": signed_url,
            "mime_type": mime_type,
            "size_bytes": int(size_bytes) if isinstance(size_bytes, (int, float)) else None,
            "expires_in": settings.EVIDENCE_SIGNED_URL_TTL_SECONDS,
        }

    def list_session_clip_ids(self, session_id: str) -> list[str]:
        """List stored clip IDs without signing URLs (fast check for quota & duplicate protection)."""
        if not self.is_configured():
            return []
        sid = self.sanitize_session_id(session_id)
        bucket = self.ensure_bucket()
        client = self._get_client()
        clips_folder = f"sessions/{sid}/clips"
        try:
            items = client.storage.from_(bucket).list(path=clips_folder) or []
        except Exception as exc:
            logger.debug("list(%s) failed: %s", clips_folder, exc)
            return []

        ids: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            lower = name.lower()
            if not lower.endswith(_VIDEO_EXTENSIONS):
                continue
            stem = name.rsplit(".", 1)[0]
            if stem:
                ids.append(stem)
        return sorted(set(ids))

    def list_session_clips(self, session_id: str) -> list[dict[str, Any]]:
        """List all violation clips and their signed preview thumbnail URLs for a session."""
        if not self.is_configured():
            return []
        sid = self.sanitize_session_id(session_id)
        bucket = self.ensure_bucket()
        client = self._get_client()
        clips_folder = f"sessions/{sid}/clips"
        thumbs_folder = f"sessions/{sid}/thumbnails"

        try:
            clip_items = client.storage.from_(bucket).list(path=clips_folder) or []
        except Exception as exc:
            logger.debug("list(%s) failed: %s", clips_folder, exc)
            return []

        valid_clips = [
            item
            for item in clip_items
            if isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and item["name"].lower().endswith(_VIDEO_EXTENSIONS)
        ]
        if not valid_clips:
            return []

        thumb_map: dict[str, str] = {}
        try:
            thumb_items = client.storage.from_(bucket).list(path=thumbs_folder) or []
            for item in thumb_items:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "")
                if not name.lower().endswith(_IMAGE_EXTENSIONS):
                    continue
                stem = name.rsplit(".", 1)[0]
                if stem:
                    thumb_map[stem] = f"{thumbs_folder}/{name}"
        except Exception as exc:
            logger.debug("list(%s) failed: %s", thumbs_folder, exc)

        results: list[dict[str, Any]] = []
        for item in sorted(valid_clips, key=lambda x: str(x.get("name") or "")):
            name = str(item["name"])
            clip_id = name.rsplit(".", 1)[0]
            clip_path = f"{clips_folder}/{name}"
            signed_url = self.create_signed_url(clip_path)
            if not signed_url:
                continue
            thumb_path = thumb_map.get(clip_id)
            thumb_signed_url = self.create_signed_url(thumb_path) if thumb_path else None
            metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            mime_type = (
                metadata.get("mimetype")
                or ("video/mp4" if name.lower().endswith(".mp4") else "video/webm")
            )
            size_bytes = metadata.get("size")
            results.append(
                {
                    "clip_id": clip_id,
                    "clip_path": clip_path,
                    "signed_url": signed_url,
                    "mime_type": mime_type,
                    "size_bytes": int(size_bytes) if isinstance(size_bytes, (int, float)) else None,
                    "thumbnail_path": thumb_path,
                    "thumbnail_signed_url": thumb_signed_url,
                    "expires_in": settings.EVIDENCE_SIGNED_URL_TTL_SECONDS,
                }
            )
        return results

    def delete_session_video(self, session_id: str) -> bool:
        """Delete legacy full-session video plus all violation clips and thumbnails for a session."""
        if not self.is_configured():
            return False
        try:
            sid = self.sanitize_session_id(session_id)
            bucket = self.ensure_bucket()
            client = self._get_client()
            paths: list[str] = []
            for folder in (
                f"sessions/{sid}",
                f"sessions/{sid}/clips",
                f"sessions/{sid}/thumbnails",
            ):
                try:
                    items = client.storage.from_(bucket).list(path=folder) or []
                except Exception:
                    continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name") or "")
                    if not name:
                        continue
                    # Skip subfolder placeholders at root level
                    if folder == f"sessions/{sid}" and name in {"clips", "thumbnails"}:
                        continue
                    paths.append(f"{folder}/{name}")
            if not paths:
                return False
            client.storage.from_(bucket).remove(paths)
            return True
        except Exception as exc:
            logger.warning("delete_session_video(%s) failed: %s", session_id, exc)
            return False


evidence_storage = EvidenceStorageService()
