from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

import httpx

from app.core.config import settings

_VAD_PARAMETERS = {
    "min_speech_duration_ms": 200,
    "min_silence_duration_ms": 400,
    "speech_pad_ms": 200,
}

_WHISPER_HALLUCINATION_PATTERNS = [
    re.compile(r"(?:hãy|hay)\s*(?:subscribe|subcribe|đăng\s*k[ýí]\s*kênh)", re.IGNORECASE),
    re.compile(r"\b(?:subscribe|subcribe)\b.*\b(?:kênh|channel|video)\b", re.IGNORECASE),
    re.compile(r"la\s*la\s*school", re.IGNORECASE),
    re.compile(r"ghiền\s*mì\s*gõ", re.IGNORECASE),
    re.compile(r"để\s*không\s*bỏ\s*lỡ\s*những\s*video\s*(?:hấp\s*dẫn|mới\s*nhất|tiếp\s*theo)", re.IGNORECASE),
    re.compile(r"cảm\s*ơn\s*(?:các\s*bạn|quý\s*vị)\s*đã\s*(?:theo\s*dõi|xem\s*video|lắng\s*nghe).*(?:hẹn\s*gặp\s*lại|đăng\s*ký|subscribe)", re.IGNORECASE),
    re.compile(r"\b(?:thanks?\s+for\s+watching|please\s+subscribe|subtitles?\s+by|amara\.org)\b", re.IGNORECASE),
]


def _strip_accents(text: str) -> str:
    text = text.replace("đ", "d").replace("Đ", "D")
    return "".join(
        ch for ch in unicodedata.normalize("NFD", text) if unicodedata.category(ch) != "Mn"
    )


def _filter_whisper_hallucination(raw_text: str) -> tuple[str, bool]:
    """Loại bỏ câu ảo giác phụ đề YouTube kinh điển do Whisper sinh ra khi audio im lặng/nhiễu."""
    cleaned = (raw_text or "").strip()
    if not cleaned:
        return "", False
    ascii_cleaned = _strip_accents(cleaned)
    for pat in _WHISPER_HALLUCINATION_PATTERNS:
        if pat.search(cleaned) or pat.search(ascii_cleaned):
            return "", True
    return cleaned, False


class STTService:
    """Lazy-loaded Whisper engine plus conservative terminology correction."""

    def __init__(self) -> None:
        self._model: Any | None = None
        self._model_lock = threading.Lock()
        self._alias_patterns: list[tuple[re.Pattern[str], str, dict[str, Any]]] | None = None
        self._alias_lock = threading.Lock()
        self._alias_loaded_at = 0.0

    def warmup(self) -> None:
        """Load the model and terminology matcher before the first answer."""
        if not settings.STT_REMOTE_BASE_URL:
            self._get_model()
        self._get_alias_patterns()

    def _get_model(self) -> Any:
        if self._model is not None:
            return self._model
        with self._model_lock:
            if self._model is None:
                try:
                    from faster_whisper import WhisperModel
                except ImportError as exc:
                    raise RuntimeError(
                        "faster-whisper chưa được cài. Chạy: pip install -r requirements.txt"
                    ) from exc
                self._model = WhisperModel(
                    settings.STT_MODEL,
                    device=settings.STT_DEVICE,
                    compute_type=settings.STT_COMPUTE_TYPE,
                )
        return self._model

    def transcribe(self, audio_path: Path, context: str = "") -> dict[str, Any]:
        started = time.perf_counter()
        if settings.STT_REMOTE_BASE_URL:
            if self._has_speech(audio_path) is False:
                return {
                    "raw_transcript": "",
                    **self.correct_terminology(""),
                    "no_speech": True,
                    "segments": [],
                    "language": settings.STT_LANGUAGE,
                    "latency_ms": round((time.perf_counter() - started) * 1000, 3),
                    "model": "remote-whisper",
                }
            try:
                return self._transcribe_remote(audio_path, context)
            except Exception:
                pass

        model = self._get_model()
        inference_started = time.perf_counter()
        segments_iter, info = model.transcribe(
            str(audio_path),
            language=settings.STT_LANGUAGE,
            task="transcribe",
            beam_size=settings.STT_BEAM_SIZE,
            vad_filter=True,
            vad_parameters=_VAD_PARAMETERS,
            no_speech_threshold=0.6,
            log_prob_threshold=-1.0,
            compression_ratio_threshold=2.4,
            initial_prompt=context.strip() or None,
            condition_on_previous_text=False,
        )
        no_speech = getattr(info, "duration_after_vad", None) == 0
        segments = [] if no_speech else [
            {
                "start": round(segment.start, 3),
                "end": round(segment.end, 3),
                "text": segment.text.strip(),
            }
            for segment in segments_iter
        ]
        raw_unfiltered = " ".join(segment["text"] for segment in segments).strip()
        raw, hallucination_filtered = _filter_whisper_hallucination(raw_unfiltered)
        if hallucination_filtered:
            segments = []
        inference_ms = round((time.perf_counter() - inference_started) * 1000, 3)
        correction_started = time.perf_counter()
        correction = self.correct_terminology(raw)
        if hallucination_filtered:
            correction["needs_review"] = True
        correction_ms = round((time.perf_counter() - correction_started) * 1000, 3)
        return {
            "raw_transcript": raw,
            **correction,
            "no_speech": no_speech,
            "hallucination_filtered": hallucination_filtered,
            "segments": segments,
            "language": getattr(info, "language", settings.STT_LANGUAGE),
            "language_probability": getattr(info, "language_probability", None),
            "latency_ms": round((time.perf_counter() - started) * 1000, 3),
            "inference_ms": inference_ms,
            "correction_ms": correction_ms,
            "model": settings.STT_MODEL,
        }

    @staticmethod
    def _has_speech(audio_path: Path) -> bool | None:
        try:
            from faster_whisper.audio import decode_audio
            from faster_whisper.vad import get_speech_timestamps
        except ImportError:
            # Lightweight deployments leave audio detection to the remote worker.
            return None

        audio = decode_audio(str(audio_path))
        return bool(audio.size and get_speech_timestamps(audio, **_VAD_PARAMETERS))

    _ORIGINAL_HTTPX_CLIENT = httpx.Client

    def _get_remote_client(self) -> httpx.Client:
        if not hasattr(self, "_remote_http_client") or self._remote_http_client is None or self._remote_http_client.is_closed:
            headers = {"ngrok-skip-browser-warning": "true"}
            token = (getattr(settings, "STT_REMOTE_AUTH_TOKEN", "") or "").strip()
            if token:
                headers["Authorization"] = f"Bearer {token}"
            self._remote_http_client = httpx.Client(
                timeout=httpx.Timeout(
                    connect=10.0,
                    read=float(settings.STT_REMOTE_TIMEOUT_SECONDS),
                    write=60.0,
                    pool=10.0,
                ),
                limits=httpx.Limits(max_keepalive_connections=4, max_connections=10),
                headers=headers,
            )
        return self._remote_http_client

    def close(self) -> None:
        client = getattr(self, "_remote_http_client", None)
        if client is not None and not client.is_closed:
            try:
                client.close()
            except Exception:
                pass
            self._remote_http_client = None

    def _transcribe_remote(self, audio_path: Path, context: str) -> dict[str, Any]:
        started = time.perf_counter()
        base_url = settings.STT_REMOTE_BASE_URL.rstrip("/")

        def _execute_with_client(client: Any) -> dict[str, Any]:
            with audio_path.open("rb") as audio_stream:
                response = client.post(
                    f"{base_url}/api/v1/stt/jobs",
                    files={
                        "audio": (
                            audio_path.name,
                            audio_stream,
                            self._audio_content_type(audio_path),
                        )
                    },
                    data={
                        "interview_id": "local-proxy",
                        "question_id": audio_path.stem,
                        "context": context,
                    },
                )
            response.raise_for_status()
            job_payload = response.json()
            remote_job_id = job_payload["id"]
            deadline = time.monotonic() + settings.STT_REMOTE_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                response = client.get(f"{base_url}/api/v1/stt/jobs/{remote_job_id}")
                response.raise_for_status()
                job_payload = response.json()
                if job_payload.get("status") == "completed":
                    return job_payload
                if job_payload.get("status") == "failed":
                    raise RuntimeError(
                        job_payload.get("error") or "Whisper GPU worker failed"
                    )
                time.sleep(settings.STT_REMOTE_POLL_INTERVAL_SECONDS)
            raise TimeoutError("Whisper GPU worker timed out")

        try:
            if httpx.Client is self._ORIGINAL_HTTPX_CLIENT:
                remote_job = _execute_with_client(self._get_remote_client())
            else:
                headers = {"ngrok-skip-browser-warning": "true"}
                token = (getattr(settings, "STT_REMOTE_AUTH_TOKEN", "") or "").strip()
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                with httpx.Client(
                    timeout=httpx.Timeout(settings.STT_REMOTE_TIMEOUT_SECONDS),
                    headers=headers,
                ) as client:
                    remote_job = _execute_with_client(client)
        except Exception as exc:
            raise RuntimeError("Remote STT worker unavailable") from exc

        remote_result = remote_job.get("result") or {}
        no_speech = remote_result.get("no_speech") is True
        hallucination_filtered_by_worker = remote_result.get("hallucination_filtered") is True
        raw_unfiltered = "" if no_speech or hallucination_filtered_by_worker else str(
            remote_result.get("raw_transcript") or ""
        ).strip()
        raw, hallucination_filtered = _filter_whisper_hallucination(raw_unfiltered)
        hallucination_filtered = hallucination_filtered or hallucination_filtered_by_worker
        correction_started = time.perf_counter()
        correction = self.correct_terminology(raw)
        if hallucination_filtered:
            correction["needs_review"] = True
        correction_ms = round((time.perf_counter() - correction_started) * 1000, 3)
        datastore_source = (
            "supabase"
            if settings.SUPABASE_URL
            and (settings.SUPABASE_SERVICE_ROLE_KEY or settings.SUPABASE_ANON_KEY)
            else "jsonl"
        )
        return {
            **remote_result,
            "raw_transcript": raw,
            **correction,
            "no_speech": no_speech,
            "hallucination_filtered": hallucination_filtered,
            "segments": remote_result.get("segments", []) if raw else [],
            "correction_ms": correction_ms,
            "remote_roundtrip_ms": round((time.perf_counter() - started) * 1000, 3),
            "latency_ms": round((time.perf_counter() - started) * 1000, 3),
            "datastore_source": datastore_source,
            "model": f"{remote_result.get('model', 'whisper')}-{datastore_source}-corrected",
        }

    @staticmethod
    def _audio_content_type(audio_path: Path) -> str:
        return {
            ".webm": "audio/webm",
            ".ogg": "audio/ogg",
            ".m4a": "audio/mp4",
            ".mp3": "audio/mpeg",
            ".wav": "audio/wav",
        }.get(audio_path.suffix.lower(), "application/octet-stream")

    def correct_terminology(self, text: str) -> dict[str, Any]:
        if not text.strip():
            return {"corrected_transcript": "", "edits": [], "needs_review": False}

        candidates: list[tuple[int, int, str, dict[str, Any]]] = []
        for pattern, canonical, item in self._get_alias_patterns():
            for match in pattern.finditer(text):
                candidates.append((match.start(), match.end(), canonical, item))

        candidates.sort(key=lambda value: (value[0], -(value[1] - value[0])))
        accepted: list[tuple[int, int, str, dict[str, Any]]] = []
        cursor = -1
        needs_review = False
        for start, end, canonical, item in candidates:
            if start < cursor:
                needs_review = True
                continue
            accepted.append((start, end, canonical, item))
            cursor = end

        corrected = text
        edits: list[dict[str, Any]] = []
        for start, end, canonical, item in reversed(accepted):
            before = text[start:end]
            corrected = corrected[:start] + canonical + corrected[end:]
            edits.append(
                {
                    "start": start,
                    "end": end,
                    "before": before,
                    "after": canonical,
                    "method": "exact_verified_alias",
                    "evidence": item.get("evidence", "verified datastore alias"),
                }
            )
        edits.reverse()
        return {
            "corrected_transcript": corrected,
            "edits": edits,
            "needs_review": needs_review,
        }

    def refresh_datastore(self) -> int:
        with self._alias_lock:
            self._alias_patterns = None
            self._alias_loaded_at = 0.0
        return len(self._get_alias_patterns())

    def _get_alias_patterns(self) -> list[tuple[re.Pattern[str], str, dict[str, Any]]]:
        cache_age = time.monotonic() - self._alias_loaded_at
        if self._alias_patterns is not None and cache_age < settings.STT_DATASTORE_CACHE_SECONDS:
            return self._alias_patterns
        with self._alias_lock:
            cache_age = time.monotonic() - self._alias_loaded_at
            if self._alias_patterns is None or cache_age >= settings.STT_DATASTORE_CACHE_SECONDS:
                patterns: list[tuple[re.Pattern[str], str, dict[str, Any]]] = []
                for item in self._load_verified_aliases():
                    canonical = item["canonical"]
                    for alias in item["aliases"]:
                        if alias.casefold() == canonical.casefold():
                            continue
                        pattern = re.compile(
                            r"(?<!\w)" + re.escape(alias) + r"(?!\w)",
                            re.IGNORECASE,
                        )
                        patterns.append((pattern, canonical, item))
                self._alias_patterns = patterns
                self._alias_loaded_at = time.monotonic()
        return self._alias_patterns

    def _load_verified_aliases(self) -> list[dict[str, Any]]:
        if settings.SUPABASE_URL and (
            settings.SUPABASE_SERVICE_ROLE_KEY or settings.SUPABASE_ANON_KEY
        ):
            try:
                rows = self._load_supabase_aliases()
                if rows:
                    return rows
            except Exception as exc:
                import logging

                logging.getLogger(__name__).warning("STT datastore Supabase fallback: %s", exc)

        path = self._resolve_datastore_path()
        if path is None:
            return []
        rows = []
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                row = json.loads(line)
                aliases = list(row.get("aliases", []))
                for observation in row.get("observed_asr_variants", []):
                    if observation.get("verified"):
                        aliases.append(observation["text"])
                if row.get("verified") or aliases:
                    rows.append(
                        {
                            "canonical": row["canonical"],
                            "aliases": list(dict.fromkeys(aliases)),
                            "evidence": row.get("evidence", f"datastore:{row.get('term_id', 'unknown')}"),
                        }
                    )
        return rows

    @staticmethod
    def _fetch_all_table_rows(client: Any, table_name: str, columns: str, page_size: int = 1000) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        offset = 0
        while True:
            batch = (
                client.table(table_name)
                .select(columns)
                .range(offset, offset + page_size - 1)
                .execute()
                .data
                or []
            )
            rows.extend(batch)
            if len(batch) < page_size:
                break
            offset += page_size
        return rows

    @classmethod
    def _load_supabase_aliases(cls) -> list[dict[str, Any]]:
        from app.core.database import get_supabase_admin

        client = get_supabase_admin()
        if client is None:
            return []
        terms = cls._fetch_all_table_rows(
            client, "stt_terms", "id,canonical_text,normalized_key,auto_correct,ambiguity_level"
        )
        pronunciations = cls._fetch_all_table_rows(
            client, "stt_term_pronunciations", "term_id,pronunciation_text,is_verified"
        )

        aliases_by_term: dict[Any, list[str]] = {}
        for row in pronunciations:
            if row.get("is_verified") is False:
                continue
            value = str(row.get("pronunciation_text") or "").strip()
            if value:
                aliases_by_term.setdefault(row.get("term_id"), []).append(value)

        try:
            variants = cls._fetch_all_table_rows(client, "stt_asr_variants", "*")
        except Exception:
            variants = []
        for row in variants:
            if row.get("is_verified") is False:
                continue
            value = next(
                (
                    str(row.get(key) or "").strip()
                    for key in ("variant_text", "observed_text", "asr_text", "text")
                    if row.get(key)
                ),
                "",
            )
            if value:
                aliases_by_term.setdefault(row.get("term_id"), []).append(value)

        result = []
        for term in terms:
            if term.get("auto_correct") is False:
                continue
            canonical = str(term.get("canonical_text") or "").strip()
            if not canonical:
                continue
            aliases = [canonical, *aliases_by_term.get(term.get("id"), [])]
            result.append(
                {
                    "canonical": canonical,
                    "aliases": list(dict.fromkeys(aliases)),
                    "evidence": f"supabase:stt_terms:{term.get('id')}",
                }
            )
        return result

    @staticmethod
    def _resolve_datastore_path() -> Path | None:
        if settings.STT_DATASTORE_PATH:
            configured = Path(settings.STT_DATASTORE_PATH).expanduser()
            if configured.is_file():
                return configured
            raise RuntimeError(f"Không tìm thấy STT_DATASTORE_PATH: {configured}")

        bundled = Path(__file__).resolve().parents[2] / "data" / "verified_aliases.jsonl"
        return bundled if bundled.is_file() else None


stt_service = STTService()
