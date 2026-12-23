"""The pyttsx3 fallback voice speaks every sentence and never hangs the caller.

In-process, pyttsx3 2.99 on Windows SAPI5 returned from the first
save_to_file + runAndWait and blocked for ever in startLoop on the second.
The fallback voice spoke one sentence and froze the speaking thread; on
the Windows CI runners pytest-timeout then ended the whole test run.
"""

from __future__ import annotations

import io
import logging
import os
import subprocess
import sys
import time
import wave

import pytest

from Agent_Guru.speech.models import PersonalityType
from Agent_Guru.speech.tts import tts_engine
from Agent_Guru.speech.tts.tts_engine import _Pyttsx3Engine


@pytest.mark.parametrize("method", ["synthesize", "synthesize_to_array"])
@pytest.mark.parametrize("loaded", [True, False])
def test_one_rejected_phrase_does_not_retire_a_loaded_voice(monkeypatch, method, loaded):
    from unittest.mock import Mock

    import numpy as np

    from Agent_Guru.speech import cloud_speech

    monkeypatch.setattr(cloud_speech, "synthesize", lambda *args: None)
    engine = tts_engine.TTSEngine()
    engine._kokoro._loaded = loaded
    fallback = tts_engine._array_to_wav(np.full(100, 0.25), 16000)
    preferred = tts_engine._array_to_wav(np.full(200, 0.5), 24000)
    result = preferred if method == "synthesize" else tts_engine._wav_to_array(preferred)
    primary = Mock(side_effect=[tts_engine.TTSError("synthesis failed"), result])
    monkeypatch.setattr(engine._kokoro, method, primary)
    monkeypatch.setattr(engine._pyttsx3, "initialize", lambda: True)
    monkeypatch.setattr(engine._pyttsx3, "synthesize", lambda *args: fallback)

    def sample_rate(text):
        audio = getattr(engine, method)(text)
        return (tts_engine._wav_to_array(audio) if method == "synthesize" else audio)[1]

    assert sample_rate("First phrase") == 16000
    assert sample_rate("Next phrase") == (24000 if loaded else 16000)
    assert primary.call_count == (2 if loaded else 1)


def test_filler_startup_uses_bounded_voice_and_rejects_silence(monkeypatch):
    import numpy as np

    from Agent_Guru.speech import filler_response

    cache = filler_response.FillerResponseCache()
    monkeypatch.setattr(cache, "_get_kokoro_engine", lambda: None)
    monkeypatch.setattr(filler_response, "_FILLER_PHRASES", {"english": ["one", "two", "silent"]})
    monkeypatch.setitem(sys.modules, "pyttsx3", None)
    monkeypatch.setattr(_Pyttsx3Engine, "initialize", lambda self: True)

    def render(self, text, personality, speech_rate):
        samples = np.sin(np.arange(800) * 0.2) if text != "silent" else np.zeros(800)
        return tts_engine._array_to_wav(samples * 0.5, 16000)

    monkeypatch.setattr(_Pyttsx3Engine, "synthesize", render)
    cache.initialize()
    assert len(cache._cache["english"]) == 2
    for samples, rate in cache._cache["english"]:
        assert rate == 16000 and np.max(np.abs(samples)) > 0.4


def _engine_with_voices() -> _Pyttsx3Engine:
    engine = _Pyttsx3Engine()
    if not engine.initialize():
        pytest.skip("UNVERIFIED on this host: pyttsx3 has no voice here")
    return engine


def _frames(wav: bytes) -> int:
    with wave.open(io.BytesIO(wav), "rb") as f:
        return f.getnframes()


def test_every_sentence_is_spoken_not_only_the_first(monkeypatch):
    monkeypatch.setattr(tts_engine, "_pyttsx3_no_audio", None)
    engine = _engine_with_voices()
    for i in range(3):
        started = time.perf_counter()
        wav = engine.synthesize(f"Sentence number {i}.", PersonalityType.GURU)
        # A voice that writes no frames now comes back as silence, which would pass a size
        # check; the engine notes it, and that note is what this host is missing.
        if tts_engine._pyttsx3_no_audio is not None:
            pytest.skip(f"UNVERIFIED on this host: {tts_engine._pyttsx3_no_audio}")
        assert wav[:4] == b"RIFF" and _frames(wav) > 0  # nosec B101
        assert time.perf_counter() - started < 10  # nosec B101


#: What SAPI wrote on the Windows CI runner: a PCM header, an 18-byte fmt chunk, no frames (46 bytes).
_HEADER_ONLY_CHILD = """
import sys, struct
fmt = struct.pack("<HHIIHHH", 1, 1, 22050, 44100, 2, 16, 0)
body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", 0)
open(sys.argv[1], "wb").write(b"RIFF" + struct.pack("<I", len(body)) + body)
"""


def test_a_wav_with_no_frames_is_silence_and_the_backend_says_none(monkeypatch, caplog):
    """A header-only WAV used to go back as audio: 46 bytes, 0 frames, no log, backend "pyttsx3"."""
    monkeypatch.setattr(tts_engine, "_pyttsx3_no_audio", None)
    monkeypatch.setattr(tts_engine, "_PYTTSX3_SCRIPT", _HEADER_ONLY_CHILD)
    engine = tts_engine.TTSEngine()
    engine._use_kokoro = False
    engine._pyttsx3._engine = object()  # initialised; the child process does the work
    engine._pyttsx3_ready = True
    assert engine.active_backend == "pyttsx3"  # nosec B101

    with caplog.at_level(logging.WARNING, logger=tts_engine.logger.name):
        first = engine.synthesize("Hello there.", PersonalityType.GURU)
        second = engine.synthesize("Hello again.", PersonalityType.GURU)

    assert first == tts_engine._silence_wav("Hello there.") and _frames(first) > 0  # nosec B101
    assert second == tts_engine._silence_wav("Hello again.")  # nosec B101
    assert engine.active_backend == "none"  # nosec B101
    other = tts_engine.TTSEngine()
    other._use_kokoro = False
    other._pyttsx3._engine = object()
    other._pyttsx3_ready = True
    assert other.active_backend == "none"  # nosec B101  the note is process-wide, not per engine
    warned = [r for r in caplog.records if "no audio frames" in r.getMessage()]
    assert len(warned) == 1  # nosec B101  said once, not once per sentence


def test_a_stalled_synthesis_is_ended_and_gives_silence(monkeypatch):
    engine = _Pyttsx3Engine()
    engine._engine = object()  # initialised; the child process does the work
    monkeypatch.setattr(tts_engine, "_PYTTSX3_SCRIPT", "import time\ntime.sleep(60)\n")
    monkeypatch.setattr(tts_engine, "_PYTTSX3_BASE_TIMEOUT_S", 1.0)
    monkeypatch.setattr(tts_engine, "_PYTTSX3_CHARS_PER_S", 1e9)
    started = time.perf_counter()
    wav = engine.synthesize("Hello there.", PersonalityType.MAYA)
    assert time.perf_counter() - started < 10  # nosec B101
    assert wav == tts_engine._silence_wav("Hello there.")  # nosec B101


def test_the_text_goes_on_stdin_not_on_the_command_line(monkeypatch):
    engine = _Pyttsx3Engine()
    engine._engine = object()
    seen = {}

    def run(args, **kwargs):
        seen["args"], seen["input"] = args, kwargs.get("input")
        return subprocess.CompletedProcess(args, 1, b"", b"stopped by the test")

    monkeypatch.setattr(subprocess, "run", run)
    text = 'say "; rm -rf ~" & other text'
    engine.synthesize(text, PersonalityType.GURU)
    assert text not in " ".join(seen["args"])  # nosec B101
    assert seen["input"] == text.encode("utf-8")  # nosec B101


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="pyttsx3 uses eSpeak NG only on Linux")
def test_the_child_speaks_through_the_espeak_the_parent_loaded():
    """CI Ubuntu has no system eSpeak NG; only espeakng-loader's copy, mapped by Kokoro.

    The per-sentence child loaded no eSpeak at all, so pyttsx3 raised in it
    and the fallback voice returned silence on every call (RMS 0.0 in the
    audio quality test on Python 3.11, 3.12 and 3.13). Run in a child so the
    library loaded here does not leak into the rest of the suite.
    """
    child = "\n".join([
        "import ctypes, io, wave, espeakng_loader",
        # What Kokoro's phonemizer does before any fallback can happen.
        "ctypes.CDLL(espeakng_loader.get_library_path(), mode=ctypes.RTLD_GLOBAL)",
        "from Agent_Guru.speech.models import PersonalityType",
        "from Agent_Guru.speech.tts.tts_engine import _Pyttsx3Engine",
        "engine = _Pyttsx3Engine()",
        "assert engine.initialize()",
        "wav = wave.open(io.BytesIO(engine.synthesize('Hello there.', PersonalityType.GURU)))",
        "print('audible', any(wav.readframes(wav.getnframes())))",
    ])
    env = {k: v for k, v in os.environ.items() if k != "ESPEAK_DATA_PATH"}
    done = subprocess.run([sys.executable, "-c", child], env=env, capture_output=True, text=True, timeout=60)  # nosec B603
    assert done.returncode == 0, done.stderr[-500:]  # nosec B101
    assert "audible True" in done.stdout, done.stderr[-500:]  # nosec B101


def test_a_failed_child_gives_silence_not_an_exception(monkeypatch):
    engine = _Pyttsx3Engine()
    engine._engine = object()
    monkeypatch.setattr(tts_engine, "_PYTTSX3_SCRIPT", "import sys\nsys.exit(3)\n")
    assert engine.synthesize("Hi.", PersonalityType.GURU) == tts_engine._silence_wav("Hi.")  # nosec B101


@pytest.mark.parametrize("available", [False, True])
def test_array_synthesis_reports_missing_or_silent_fallback(monkeypatch, available):
    from Agent_Guru.speech import cloud_speech

    monkeypatch.setattr(cloud_speech, "synthesize", lambda *args: None)
    engine = tts_engine.CoquiTTSEngine()
    engine._use_kokoro = False
    monkeypatch.setattr(engine._pyttsx3, "initialize", lambda: available)
    monkeypatch.setattr(engine._pyttsx3, "synthesize", lambda *args: tts_engine._silence_wav("test"))
    with pytest.raises(tts_engine.TTSError):
        engine.synthesize_to_array("test")
