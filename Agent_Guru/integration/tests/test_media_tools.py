"""Audio files are transcribed only from the owner's folders; images are made only with cloud switched on."""

from __future__ import annotations

import base64
import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import numpy as np
import pytest

from Agent_Guru.integration.media_tools import MediaTools, allowed_audio

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32


@pytest.fixture
def folders(monkeypatch, tmp_path):
    home = tmp_path / "Documents"
    home.mkdir()
    monkeypatch.setenv("FILES_ROOTS", str(home))
    monkeypatch.setenv("AGENT_GURU_IMAGES_DIR", str(tmp_path / "Pictures"))
    for name in ("AGENT_GURU_ALLOW_CLOUD", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return home


class Whisper:
    def __init__(self):
        self.files = []

    def transcribe_file(self, path, language=None):
        self.files.append(path)
        return SimpleNamespace(text=" call the electrician tomorrow ", duration=4.2, language="en")


async def test_a_voice_note_in_the_owners_folder_is_transcribed(folders):
    note = folders / "note.m4a"
    note.write_bytes(b"audio")
    whisper = Whisper()
    text, is_error, _ = await MediaTools(transcriber=whisper).call("transcribe_audio", {"path": str(note)})
    assert not is_error and "call the electrician tomorrow" in text and "note.m4a" in text  # nosec B101


@pytest.fixture
def local_whisper(monkeypatch):
    from faster_whisper import WhisperModel

    from Agent_Guru.speech.stt.whisper_stt import WhisperTranscriber

    # Keep Whisper's input dispatch and decoder real. A tone would be discarded by
    # voice detection, so pass the whole clip to the feature extractor.
    monkeypatch.setattr(
        "faster_whisper.transcribe.get_speech_timestamps",
        lambda audio, options: [{"start": 0, "end": len(audio)}],
    )
    model = Mock()
    model.transcribe = partial(WhisperModel.transcribe, model, suppress_tokens=None)
    model.model.is_multilingual = False
    model.feature_extractor.sampling_rate = 16000
    model.generate_segments.return_value = [
        SimpleNamespace(text="test recording", start=0.0, end=0.25, words=None, avg_logprob=-0.1)
    ]
    transcriber = WhisperTranscriber(device="cpu")
    monkeypatch.setattr(transcriber, "_load_model", lambda: model)
    return transcriber, model.feature_extractor


@pytest.mark.parametrize("suffix", ["wav", "mp3", "flac"])
async def test_voice_note_decodes_both_channels_at_whisper_rate(folders, local_whisper, suffix):
    import soundfile as sf

    transcriber, features = local_whisper
    path = folders / f"note.{suffix}"
    time = np.arange(24000) / 48000
    tones = np.sin(2 * np.pi * time[:, None] * [440, 880])
    sf.write(path, 0.4 * tones, 48000)

    text, is_error, _ = await MediaTools(transcriber=transcriber).call(
        "transcribe_audio", {"path": str(path), "language": "en"}
    )
    assert not is_error
    assert path.name in text
    assert "test recording" in text
    features.assert_called_once()
    samples = features.call_args.args[0]
    assert samples.dtype == np.float32
    assert samples.shape == (8000,)
    # MP3 is lossy. Both original frequencies must survive the downmix at equal gain.
    amplitudes = 2 * np.abs(np.fft.rfft(samples)) / len(samples)
    np.testing.assert_allclose(amplitudes[[220, 440]], [0.2, 0.2], atol=0.025)
    path.unlink()


def test_microphone_samples_bypass_file_decoder(local_whisper, monkeypatch):
    transcriber, features = local_whisper
    monkeypatch.setattr("faster_whisper.transcribe.decode_audio", Mock(side_effect=AssertionError))
    samples = np.linspace(-0.25, 0.25, 8000, dtype=np.float32)
    result = transcriber.transcribe(samples, 16000, language="en")
    assert result.text == "test recording"
    np.testing.assert_array_equal(features.call_args.args[0], samples)


async def test_invalid_audio_is_released_without_inference(folders, local_whisper):
    from av.error import InvalidDataError

    from Agent_Guru.speech.exceptions import GuruSpeechError

    transcriber, features = local_whisper
    path = folders / "invalid.wav"
    path.write_bytes(b"this is not a recording")
    with pytest.raises(GuruSpeechError, match="File transcription failed") as error:
        await MediaTools(transcriber=transcriber).call("transcribe_audio", {"path": str(path)})
    assert isinstance(error.value.__cause__, InvalidDataError)
    features.assert_not_called()
    path.unlink()


@pytest.mark.parametrize(("make", "why"), [
    (lambda root, tmp: tmp / "elsewhere.wav", "owner's folders"),
    (lambda root, tmp: root / "report.pdf", "not an audio file"),
    (lambda root, tmp: root / "missing.wav", "no such file"),
])
async def test_files_outside_the_rules_are_refused(folders, tmp_path, make, why):
    path = make(folders, tmp_path)
    if "missing" not in path.name:
        path.write_bytes(b"x")
    whisper = Whisper()
    tools = MediaTools(transcriber=whisper)
    assert why in (await tools.precheck("transcribe_audio", {"path": str(path)}))[0]  # nosec B101
    _, is_error, _ = await tools.call("transcribe_audio", {"path": str(path)})
    assert is_error and whisper.files == []  # nosec B101


def test_a_sensitive_file_is_refused_even_in_the_folders(folders):
    key = folders / ".ssh" / "id_rsa.wav"
    key.parent.mkdir()
    key.write_bytes(b"x")
    path, why = allowed_audio(str(key))
    assert path is None and "off limits" in why  # nosec B101


def test_image_generation_is_not_offered_without_cloud(folders, monkeypatch):
    assert [t["name"] for t in MediaTools().tool_list()] == ["transcribe_audio"]  # nosec B101
    monkeypatch.setenv("AGENT_GURU_ALLOW_CLOUD", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert "generate_image" in [t["name"] for t in MediaTools().tool_list()]  # nosec B101


async def test_an_image_is_made_saved_and_read_back(folders, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_GURU_ALLOW_CLOUD", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    sent = []

    def answer(request):
        sent.append(request)
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(PNG).decode()}]})

    tools = MediaTools(client=httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    assert "send this description to OpenAI" in tools.describe("generate_image", {"prompt": "a sunrise"})  # nosec B101
    text, is_error, verified = await tools.call("generate_image", {"prompt": "A sunrise over the Ganga"})
    body = json.loads(sent[0].content)
    assert str(sent[0].url) == "https://api.openai.com/v1/images/generations"  # nosec B101
    assert body["prompt"] == "A sunrise over the Ganga" and body["size"] == "1024x1024"  # nosec B101
    saved = list((tmp_path / "Pictures").glob("*-a-sunrise-over-the-ganga.png"))
    assert not is_error and verified and len(saved) == 1 and saved[0].read_bytes() == PNG  # nosec B101


async def test_an_answer_that_is_not_a_png_saves_nothing(folders, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_GURU_ALLOW_CLOUD", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    bad = base64.b64encode(b"<html>").decode()
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": [{"b64_json": bad}]})))
    _, is_error, _ = await MediaTools(client=client).call("generate_image", {"prompt": "anything"})
    assert is_error and not (tmp_path / "Pictures").exists()  # nosec B101
