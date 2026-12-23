# Copyright 2026 Suraj Sharma
"""openWakeWord keeps hearing the audio during the wake cooldown; only the wake is held back.

The detector used to return before the model saw a cooldown chunk. The model scores a rolling
window of the last second or so, so a phrase that began inside the cooldown reached it with its
start missing, and a phrase just after a cooldown was scored spliced onto audio from before the
gap. Through the assistant's detector that missed 3 of the owner's 16 held-back takes, which
the same model caught when fed every frame. The fake model here fires, like the real one, only
once it has heard most of the phrase in consecutive frames.
"""

from __future__ import annotations

import types

import numpy as np
import pytest

import Agent_Guru.speech.audio.wake_word as ww
from Agent_Guru.speech import wake_word_manager as wwm
from Agent_Guru.speech.audio.wake_word import WakeWordConfig, WakeWordDetector
from Agent_Guru.speech.models import PersonalityType

SR, CHUNK_S = 16000, 1.5
FRAMES_TO_FIRE = 16  # 1.28 s of the phrase in a row


class PhraseModel:
    """Scores 1.0 once FRAMES_TO_FIRE loud frames have arrived in a row, else 0."""

    def __init__(self, always: float | None = None) -> None:
        self.run, self.calls, self.always = 0, 0, always

    def predict(self, frame: np.ndarray) -> dict[str, float]:
        self.calls += 1
        self.run = self.run + 1 if np.abs(frame).mean() > 8000 else 0
        if self.always is not None:
            return {"hey_guru": self.always}
        return {"hey_guru": 1.0 if self.run >= FRAMES_TO_FIRE else 0.0}

    def reset(self) -> None:
        self.run = 0


def _detector(monkeypatch, clock: list[float], model: PhraseModel) -> WakeWordDetector:
    monkeypatch.setattr(ww, "time", types.SimpleNamespace(time=lambda: clock[0]))
    det = WakeWordDetector(WakeWordConfig(wake_words={"hey guru": PersonalityType.GURU}, cooldown_seconds=3.0))
    det._backend, det._oww_model, det._oww_phrases = "openwakeword", model, {"hey_guru": "hey guru"}
    return det


async def test_a_phrase_that_starts_inside_the_cooldown_still_wakes_it(monkeypatch):
    # Woken at t=0; the next phrase runs from 0.9 s to 2.5 s, so it starts in the first chunk,
    # which is inside the 3 s cooldown, and ends in the second, which is not.
    audio = np.zeros(int(SR * 2 * CHUNK_S), dtype=np.float32)
    audio[int(SR * 0.9):int(SR * 2.5)] = 0.5
    clock = [0.0]
    det = _detector(monkeypatch, clock, PhraseModel())
    det._last_detection_time = 0.0
    found = []
    for i in range(2):
        n = int(SR * CHUNK_S)
        clock[0] = (i + 1) * CHUNK_S
        found.append(await det.detect(audio[i * n:(i + 1) * n]))
    if found[0] is not None:
        pytest.fail("The detector fired during cooldown")
    if found[1] is None:
        pytest.fail("The phrase that began during cooldown was lost")
    np.testing.assert_equal(found[1].wake_word, "hey guru")


async def test_the_cooldown_still_holds_back_a_second_wake(monkeypatch):
    clock = [1.5]
    model = PhraseModel(always=1.0)
    det = _detector(monkeypatch, clock, model)
    det._last_detection_time = 0.0
    if await det.detect(np.full(int(SR * CHUNK_S), 0.5, dtype=np.float32)) is not None:
        pytest.fail("A second wake escaped cooldown")
    np.testing.assert_equal(model.calls, int(SR * CHUNK_S) // 1280)


async def test_phrase_crossing_microphone_reads_keeps_every_frame(monkeypatch):
    samples = int(SR * CHUNK_S)
    audio = np.zeros(4 * samples, dtype=np.float32)
    audio[12 * 1280 : (12 + FRAMES_TO_FIRE) * 1280] = 0.5
    clock = [1.5]
    model = PhraseModel()
    det = _detector(monkeypatch, clock, model)
    wakes = []
    for chunk in np.split(audio, 4):
        found = await det.detect(chunk)
        if found:
            wakes.append(found.wake_word)
        clock[0] += CHUNK_S
    np.testing.assert_equal(model.calls, len(audio) // 1280)
    np.testing.assert_equal(wakes, ["hey guru"])


async def test_partial_frames_do_not_cross_reset(monkeypatch):
    model = PhraseModel(always=1.0)
    det = _detector(monkeypatch, [5.0], model)
    half = np.zeros(640, dtype=np.float32)
    if await det.detect(half) is not None:
        pytest.fail("An incomplete frame caused a wake")
    det.reset()
    if await det.detect(half) is not None:
        pytest.fail("A partial frame survived reset")
    found = await det.detect(half)
    if found is None:
        pytest.fail("Two half frames did not produce a wake")
    np.testing.assert_equal(found.wake_word, "hey guru")
    np.testing.assert_equal(model.calls, 1)


async def test_manager_rejects_non_speech_without_consuming_cooldown(monkeypatch):
    class Speech:
        def reset(self):
            pass

        def __call__(self, frame):
            return float(np.max(np.abs(frame)) > 0.1)

    clock = [10.0]
    model = PhraseModel(always=0.95)
    manager = wwm.WakeWordManager()
    manager._detector = _detector(monkeypatch, clock, model)
    manager._initialized = True
    manager._wake_vad = Speech()
    quiet = np.zeros(int(SR * CHUNK_S), dtype=np.float32)
    if await manager.detect(quiet) is not None:
        pytest.fail("A high model score without speech reached the caller")
    if manager._last_detection is not None:
        pytest.fail("A rejected sound was recorded as a wake")

    late_speech = quiet.copy()
    late_speech[-512:] = 0.3
    if await manager.detect(late_speech) is not None:
        pytest.fail("Speech after the score peak confirmed an earlier sound")

    model.always = 0.0
    await manager.detect(np.full_like(quiet, 0.3))
    model.always = 0.95
    found = await manager.detect(quiet)
    if found is None:
        pytest.fail("The rejected score blocked a phrase spanning microphone reads")
    np.testing.assert_equal(found.wake_word, "hey guru")


async def test_muting_discards_an_in_flight_speech_check(monkeypatch):
    manager = wwm.WakeWordManager()
    manager._detector = _detector(monkeypatch, [10.0], PhraseModel(always=0.95))
    manager._initialized = True
    manager._wake_vad = object()

    def check(audio, scorer):
        manager.set_muted(True)
        manager.set_muted(False)
        return True

    monkeypatch.setattr(wwm.command_capture, "holds_speech", check)
    if await manager.detect(np.ones(1280, dtype=np.float32)) is not None:
        pytest.fail("A wake escaped after the microphone was muted and reopened")
    np.testing.assert_equal(manager._wake_context.size, 0)


async def test_high_frequency_noise_does_not_wake_or_mask_a_phrase(monkeypatch):
    clock = [10.0]
    det = _detector(monkeypatch, clock, PhraseModel())
    noise = np.tile(np.array([0.35, -0.35], dtype=np.float32), 1280 * FRAMES_TO_FIRE // 2)
    if await det.detect(noise) is not None:
        pytest.fail("High-frequency noise alone triggered a wake")
    speech = 0.6 * np.sin(2 * np.pi * 300 * np.arange(len(noise)) / SR)
    found = await det.detect((speech + noise).astype(np.float32))
    if found is None:
        pytest.fail("High-frequency noise masked a phrase")
    np.testing.assert_equal(found.wake_word, "hey guru")
