"""One lock for everything in this process that uses PortAudio.

Recovering a lost microphone sometimes needs PortAudio re-initialised
(``sd._terminate()`` then ``sd._initialize()``): it enumerates devices once,
so a reconnected mic or a new Windows default device is invisible until it
does. That call is process-wide. It destroys every stream PortAudio has open,
not just the dead microphone, and the same PortAudio instance plays the
filler clip, the thinking beep and every spoken answer.

Doing that while another thread was playing was measured on Windows (Intel
Smart Sound laptop, sounddevice 0.5.5, PortAudio 19.7):

- ``sd.play()`` + ``sd.wait()``, one re-initialise: the audio stopped at the
  instant of the re-initialise in 8 of 8 trials, and ``sd.wait()`` returned
  normally, so the caller believed the whole answer had been spoken.
- The same playback against repeated re-initialises (a mic that stays
  unplugged is retried every 10 s): the process died with an access
  violation in 5 of 5 trials.
- A thread writing to an ``OutputStream``: heap corruption
  (0xc0000374) and the process died in 3 of 3 trials.
- Device queries raised ``PortAudioError`` tens of thousands of times.

Re-initialising between two playbacks, on one thread, was clean in every
trial. So the danger is overlap only, and a lock is enough: every PortAudio
user holds it for as long as its stream runs, and the re-initialise only
happens when it can take the lock without waiting.

There is no way to refresh the device list without tearing PortAudio down:
the bundled PortAudio exports no ``Pa_UpdateAvailableDeviceInfo`` or
equivalent.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from Agent_Guru.platform.features.reminders import Delivery

# Re-entrant: a helper that plays audio may be called from code that already
# holds the lock, and must not deadlock against itself.
_PORTAUDIO_LOCK = threading.RLock()


@contextlib.contextmanager
def portaudio_in_use() -> Iterator[None]:
    """Hold while a PortAudio stream runs or its device list is read.

    The microphone recovery path will not re-initialise PortAudio while this
    is held anywhere in the process.
    """
    with _PORTAUDIO_LOCK:
        yield


class PlaybackMeter:
    """Only the current clip's coarse levels are shared with the local window."""

    def __init__(self) -> None:
        self._clip: tuple[float, bytes] | None = None

    def start(self, samples: Any, rate: int) -> None:
        import numpy as np

        started = time.monotonic()
        width = max(1, rate // 10)
        peaks = np.maximum.reduceat(np.abs(samples), np.arange(0, len(samples), width))
        if peaks.ndim == 2:
            peaks = peaks.max(axis=1)
        self._clip = started, np.clip(peaks * 24, 0, 8).astype(np.uint8).tobytes()

    def stop(self) -> None:
        self._clip = None

    @property
    def level(self) -> int:
        clip = self._clip
        if clip is None:
            return 0
        started, peaks = clip
        index = int((time.monotonic() - started) * 10)
        return peaks[index] if 0 <= index < len(peaks) else 0


def play_and_wait(samples: Any, samplerate: int, *, meter: PlaybackMeter | None = None) -> None:
    """Play *samples* and block until done, safe against microphone recovery."""
    import sounddevice as sd  # type: ignore[import]

    with _PORTAUDIO_LOCK:
        sd.play(samples, samplerate=samplerate)
        try:
            if meter is not None:
                try:
                    meter.start(samples, samplerate)
                except Exception:
                    # A display failure must never interrupt or retry audible playback.
                    logging.getLogger(__name__).warning("Playback level unavailable")
            sd.wait()
        finally:
            if meter is not None:
                meter.stop()


def play_notification(samples: Any, samplerate: int, allowed: Callable[[], bool]) -> Delivery:
    """Use a private stream so another global play/stop cannot impersonate a receipt."""
    from Agent_Guru.platform.features.reminders import Delivery

    with _PORTAUDIO_LOCK:
        submitted = False
        try:
            import sounddevice as sd

            stream = sd.OutputStream(samplerate=samplerate, channels=1, dtype="float32")  # type: ignore[attr-defined]
            try:
                stream.start()
                if not allowed():
                    return Delivery.RETRYABLE_FAILURE
                submitted = True
                underflow = stream.write(samples)
                stream.stop(ignore_errors=False)
            finally:
                stream.close(ignore_errors=False)
        except Exception:
            return Delivery.UNKNOWN if submitted else Delivery.RETRYABLE_FAILURE
        return Delivery.DELIVERED if underflow is False else Delivery.UNKNOWN


def reinitialise_if_idle() -> bool:
    """Re-initialise PortAudio unless another thread is using it.

    Never waits: if something is playing, this returns False at once, and the
    caller tries again later rather than cutting off, or crashing, what is
    playing.
    """
    if not _PORTAUDIO_LOCK.acquire(blocking=False):
        return False
    try:
        import sounddevice as sd  # type: ignore[import]

        sd._terminate()
        sd._initialize()
        return True
    finally:
        _PORTAUDIO_LOCK.release()
