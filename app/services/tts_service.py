from __future__ import annotations

import hashlib
import io
import logging
import os
import tempfile
import threading
import wave
from pathlib import Path

import numpy as np

from app.core.config import settings

logger = logging.getLogger(__name__)


class KorvaTtsService:
    """Lazy-loaded KorvaTTS engine with an atomic, size-bounded local WAV cache."""

    SAMPLE_RATE = 44_100
    MAX_CACHE_BYTES = 200 * 1024 * 1024  # 200 MB cap
    MAX_CACHE_FILES = 500

    def __init__(self) -> None:
        self._model = None
        self._model_lock = threading.Lock()
        self._inference_lock = threading.Lock()
        self._project_root = Path(__file__).resolve().parents[2]
        self._cache_dir = self._resolve_path(settings.KORVA_CACHE_DIR)
        self._hf_home = self._resolve_path(settings.KORVA_HF_HOME)
        os.environ.setdefault("HF_HOME", str(self._hf_home))
        os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
        os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

    def _resolve_path(self, value: str) -> Path:
        path = Path(value)
        return path if path.is_absolute() else self._project_root / path

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _get_model(self):
        if self._model is None:
            with self._model_lock:
                if self._model is None:
                    from korvatts import TTS

                    self._model = TTS()
        return self._model

    @staticmethod
    def normalize_text(text: str) -> str:
        return " ".join((text or "").split())

    @classmethod
    def _to_wav_bytes(cls, audio: np.ndarray) -> bytes:
        samples = np.asarray(audio, dtype=np.float32).reshape(-1)
        samples = np.nan_to_num(samples, nan=0.0, posinf=1.0, neginf=-1.0)
        peak = float(np.max(np.abs(samples))) if samples.size else 0.0
        if peak > 1.0:
            samples = samples / peak
        pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
        output = io.BytesIO()
        with wave.open(output, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(cls.SAMPLE_RATE)
            wav.writeframes(pcm.tobytes())
        return output.getvalue()

    def synthesize(self, text: str) -> tuple[bytes, bool]:
        normalized = self.normalize_text(text)
        cache_key = hashlib.sha256(
            (
                f"korva-v1|{settings.KORVA_VOICE}|{settings.KORVA_TOTAL_STEPS}|"
                f"{settings.KORVA_SPEED}|{normalized}"
            ).encode("utf-8")
        ).hexdigest()
        cache_file = self._cache_dir / f"{cache_key}.wav"
        if cache_file.exists():
            return cache_file.read_bytes(), True

        with self._inference_lock:
            if cache_file.exists():
                return cache_file.read_bytes(), True
            model = self._get_model()
            audio, _duration = model.synthesize(
                normalized,
                voice=settings.KORVA_VOICE,
                lang="vi",
                total_steps=settings.KORVA_TOTAL_STEPS,
                speed=settings.KORVA_SPEED,
            )
            wav_bytes = self._to_wav_bytes(audio)
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            self._write_cache_atomic(cache_file, wav_bytes)
            self._prune_cache_locked()
            return wav_bytes, False

    @staticmethod
    def _write_cache_atomic(target: Path, data: bytes) -> None:
        """Write to a temp file in the same directory and atomically replace to prevent partial reads."""
        fd, tmp_name = tempfile.mkstemp(prefix=".tts_", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _prune_cache_locked(self) -> None:
        """Evict oldest cached WAV files if total files or bytes exceed bounds."""
        try:
            files = [p for p in self._cache_dir.glob("*.wav") if p.is_file()]
            if len(files) <= self.MAX_CACHE_FILES:
                total_bytes = sum(p.stat().st_size for p in files)
                if total_bytes <= self.MAX_CACHE_BYTES:
                    return
            else:
                total_bytes = sum(p.stat().st_size for p in files)

            files.sort(key=lambda p: p.stat().st_mtime)
            while files and (
                len(files) > self.MAX_CACHE_FILES or total_bytes > self.MAX_CACHE_BYTES
            ):
                victim = files.pop(0)
                try:
                    size = victim.stat().st_size
                    victim.unlink(missing_ok=True)
                    total_bytes -= size
                except OSError:
                    pass
        except OSError as exc:
            logger.debug("TTS cache prune skipped: %s", exc)

    def prewarm(self, text: str) -> None:
        try:
            self.synthesize(text)
        except Exception as exc:
            logger.warning("TTS prewarm failed: %s", exc)


tts_service = KorvaTtsService()

