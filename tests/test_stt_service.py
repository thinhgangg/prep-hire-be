import wave
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from app.core.config import settings
from app.services.stt_service import STTService


def test_silent_audio_is_not_sent_to_remote_stt(monkeypatch, tmp_path):
    pytest.importorskip("faster_whisper")
    audio_path = tmp_path / "silence.wav"
    with wave.open(str(audio_path), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes(bytes(16000 * 2 * 2))

    service = STTService()
    monkeypatch.setattr(settings, "STT_REMOTE_BASE_URL", "http://example.invalid")
    remote = Mock()
    monkeypatch.setattr(service, "_transcribe_remote", remote)

    result = service.transcribe(audio_path)

    assert result["no_speech"] is True
    assert result["raw_transcript"] == result["corrected_transcript"] == ""
    assert result["segments"] == result["edits"] == []
    remote.assert_not_called()


def test_local_whisper_does_not_decode_segments_when_vad_detects_no_speech(monkeypatch, tmp_path):
    service = STTService()
    monkeypatch.setattr(settings, "STT_REMOTE_BASE_URL", "")
    segments = Mock()
    model = Mock()
    model.transcribe.return_value = segments, SimpleNamespace(duration_after_vad=0.0)
    monkeypatch.setattr(service, "_get_model", lambda: model)

    result = service.transcribe(tmp_path / "answer.webm")

    assert result["no_speech"] is True
    assert result["raw_transcript"] == result["corrected_transcript"] == ""
    assert result["segments"] == []


def test_remote_no_speech_overrides_worker_text(monkeypatch, tmp_path):
    audio_path = tmp_path / "answer.webm"
    audio_path.touch()
    service = STTService()
    monkeypatch.setattr(settings, "STT_REMOTE_BASE_URL", "http://example.invalid")
    monkeypatch.setattr(service, "_has_speech", lambda _: None)

    client = Mock()
    client.post.return_value.json.return_value = {"id": "job"}
    client.get.return_value.json.return_value = {
        "status": "completed",
        "result": {
            "no_speech": True,
            "raw_transcript": "Unexpected text",
            "corrected_transcript": "Unexpected text",
            "segments": [{"text": "Unexpected text"}],
        },
    }
    context = MagicMock()
    context.__enter__.return_value = client
    monkeypatch.setattr("app.services.stt_service.httpx.Client", lambda **_: context)

    result = service.transcribe(audio_path)

    assert result["no_speech"] is True
    assert result["raw_transcript"] == result["corrected_transcript"] == ""
    assert result["segments"] == result["edits"] == []
