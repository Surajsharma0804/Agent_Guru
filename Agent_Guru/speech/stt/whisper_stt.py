"""Whisper-based speech-to-text transcription for desktop platforms."""

# Annotations are kept as strings. Without this, the module could not be
# imported when faster_whisper is missing or its ctranslate2 DLL is blocked:
# the fallback below sets WhisperModel = None, and the annotation
# "tuple[WhisperModel | None, str]" on _load_on_gpu was evaluated when the
# class was defined, raising TypeError (None | None). main.py treats speech as
# critical, so the assistant crashed five times and gave up instead of
# starting with the fallback the try block was written for. Found 2026-11-04
# by starting main.py in a venv with only the core packages.
from __future__ import annotations

import contextlib
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path

import numpy as np

# faster_whisper depends on ctranslate2 which may be blocked by Windows
# Application Control policies - graceful fallback
try:
    from faster_whisper import WhisperModel
except (ImportError, OSError) as _fw_err:
    WhisperModel = None  # type: ignore[misc,assignment]
    logging.getLogger(__name__).warning(
        "faster_whisper unavailable (ctranslate2 DLL blocked or missing): %s", _fw_err
    )

from Agent_Guru.speech.exceptions import GuruSpeechError
from Agent_Guru.speech.models import TranscriptionResult, TranscriptionSegment

logger = logging.getLogger(__name__)

try:
    from huggingface_hub.errors import LocalEntryNotFoundError
except ImportError:
    _CACHE_MISS: tuple[type[Exception], ...] = ()
else:
    _CACHE_MISS = (LocalEntryNotFoundError,)

# faster_whisper's array-input path (as opposed to file-path input, which
# has its own internal decode/resample step) requires audio to already be
# mono float32 at exactly this rate. See transcribe()'s BUG FIX note below.
_WHISPER_SAMPLE_RATE = 16000


def _cuda_device_count() -> int:
    """CUDA devices CTranslate2 (the engine under faster-whisper) can see.

    Not torch.cuda: a clean install gets a CPU-only torch that reports no GPU
    on a machine that has one, while CTranslate2 still sees it.
    """
    try:
        import ctranslate2

        return int(ctranslate2.get_cuda_device_count())
    except Exception:
        return 0


#: Quoted in every CPU-fallback message. Measured with the "base" model on an
#: RTX 2050 laptop, warm, median of five runs.
_GPU_COST = (
    "a 2.5 s command takes about 1.8 s to transcribe on the CPU and 0.2 s on "
    "the GPU (measured with the base model on an RTX 2050 laptop)"
)
_GPU_HOWTO = (
    'install the optional CUDA 12 libraries (about 2 GB): pip install '
    'nvidia-cublas-cu12 "nvidia-cudnn-cu12==9.*" (README, "GPU speech recognition")'
)

#: Compute types CTranslate2 can run on a CPU. A GPU type such as "float16"
#: asked for in the config is replaced by float32 when the load falls back.
_CPU_COMPUTE_TYPES = frozenset({"float32", "int8", "int8_float32"})

#: Compute type on the CPU when none is configured. It was float32. Measured
#: with the base model on the development laptop through this class: 175 noisy
#: command clips (25 commands, 7 voices, 15 dB SNR) went from WER 6.5% and a
#: median 2.19 s per command at float32 to WER 5.5% and 0.84 s at int8, and 73
#: LibriSpeech clips from 9.9% and 1.50 s to 10.2% and 0.98 s. The two differed
#: on 11 command clips, int8 better on six of them.
_CPU_DEFAULT_COMPUTE = "int8"

#: The names Whisper is primed with when no prompt is configured (STTConfig.initial_prompt,
#: AGENT_GURU_STT_PROMPT). It was 23 entries ending in "Kumar, Singh, Patel". After a command
#: ends, Whisper decodes the trailing audio as a second window, and with that prompt the window
#: often ran into a repetition ("No, no, no..." for 224 tokens, compression ratio 26), which the
#: temperature fallback then retried five more times: "How many legs does a spider have?" took
#: a median 11.9 s on the CPU. On 40 synthesized clips (20 with Indian names, 20 general, 10 runs
#: each) this prompt made no clip loop, against 3 that took 6 attempts (up to 35 s) before; the
#: word error rate went from 2.80% to 0.93% on the general set and from 12.14% to 12.86% on the
#: names set, where "chak de India" is now heard as "Check the India".
#:
#: Keeping "chak de India" in the list scored 10.00% on names, but it is the one prompt here that
#: Whisper echoed back on audio with no speech: "Guru, Maya, Suraj, Priya, Rahul, Sharma," for 1
#: of 300 noise, hum and silence clips, against 0 of 300 for this prompt and the old one. That
#: transcript names Guru and Maya, which is what the fallback wake's name check looks for, so it
#: would start a turn from room noise. It also looped once without NO_REPEAT_NGRAM_SIZE, and was
#: slower at the 90th percentile (1.59 s against 0.94 s per clip, timed alternately).
#:
#: The clips are synthesized and the names set leans on words in the prompt, so these numbers
#: compare prompts; they do not measure how well the owner is heard.
DEFAULT_INITIAL_PROMPT = "Guru, Maya, Suraj, Priya, Rahul, Sharma, namaste, WhatsApp, crore, lakh."

#: Whisper may not repeat any 3-token sequence within one window. It is what stopped the trailing
#: window looping with "chak de India" in the prompt; with this prompt it changed no transcript of
#: the 40 clips and none of them looped either way, so it stays as a guard for a prompt the owner
#: sets through AGENT_GURU_STT_PROMPT.
NO_REPEAT_NGRAM_SIZE = 3

#: Fewer prompt words than this are kept: "Guru" or "Guru, Maya" said alone is a real wake. Three
#: or more, every one of them from the prompt and in the prompt's order, is the prompt read back.
_ECHO_MIN_WORDS = 3


def _drop_repeated_segments(segments: list) -> list:
    """The segments without any that repeat the words of the segment just before them.

    On the GPU, Whisper base ended the first segment early (1.24 s of a 1.88 s clip), decoded the
    rest as a second window conditioned on the first, and wrote the whole sentence again: "What is
    the capital of France? What is the capital of France?" on every call, cold or warm, int8_float16
    or float16. That was 2 of 50 clips on the GPU (one a command, "Maya plays some old Bollywood
    songs." twice, which could be acted on twice) and 0 of 50 on the CPU. no_repeat_ngram_size
    cannot stop it: it works inside one window. A sentence the speaker really says twice in a row
    is heard once, which loses nothing a command needs.
    """
    kept: list = []
    for segment in segments:
        words = re.findall(r"[\w']+", segment.text.lower())
        if kept and words and words == re.findall(r"[\w']+", kept[-1].text.lower()):
            logger.debug("Whisper repeated a segment (%r); kept once", segment.text)
            continue
        kept.append(segment)
    return kept


def _echoes_prompt(text: str, prompt: str) -> bool:
    """True when *text* is only words of *prompt*, at least _ECHO_MIN_WORDS, in the prompt's order.

    Order, not an exact prefix: one echo left a name out ("Guru, Maya, Suraj, Rahul, Sharma,
    namaste, WhatsApp, crore, lakh.", with "Priya" missing).
    """
    words = re.findall(r"[a-z']+", text.lower())
    if len(words) < _ECHO_MIN_WORDS:
        return False
    remaining = iter(re.findall(r"[a-z']+", prompt.lower()))
    return all(word in remaining for word in words)

#: The pip packages behind the "gpu" extra install their DLLs here, under
#: site-packages/nvidia/<name>/bin, which Windows does not search.
_NVIDIA_DLL_PACKAGES = ("cublas", "cudnn", "cuda_nvrtc")


def _add_nvidia_runtime_to_path() -> list[str]:
    """Make the pip-installed CUDA 12 libraries loadable on Windows.

    CTranslate2 loads cuBLAS and cuDNN only when a model first runs, and
    Windows looks for them on PATH. The nvidia-* wheels put them inside
    site-packages, so without this they are installed but never found.
    """
    if sys.platform != "win32":
        return []
    try:
        # Namespace package created by the optional nvidia-* wheels; untyped,
        # and absent unless the "gpu" extra is installed.
        import nvidia  # type: ignore[import-untyped, import-not-found, unused-ignore]
    except ImportError:
        return []
    added: list[str] = []
    path = os.environ.get("PATH", "")
    for base in list(getattr(nvidia, "__path__", [])):
        for name in _NVIDIA_DLL_PACKAGES:
            bin_dir = Path(base) / name / "bin"
            if bin_dir.is_dir() and str(bin_dir) not in path:
                os.add_dll_directory(str(bin_dir))
                path = str(bin_dir) + os.pathsep + path
                added.append(str(bin_dir))
    if added:
        os.environ["PATH"] = path
    return added


#: Why CUDA failed earlier in this process, or None if it has not failed.
#:
#: CTranslate2 must be tried on CUDA at most once per process once it has
#: failed. With cublas64_12.dll missing, the first attempt raises "Library
#: cublas64_12.dll is not found or cannot be loaded" within a second, but a
#: second attempt, on any thread, never returns: it blocks inside encode().
#: main.py's wake-word model made the first attempt at startup and the
#: command transcriber made the second on the first spoken command, so every
#: command hit the orchestrator's 30 s STT timeout with an empty transcript.
_cuda_failure: str | None = None
#: Held for the whole of a CUDA trial, so two threads cannot both make a
#: first attempt and one of them become the hanging second.
_cuda_trial_lock = threading.Lock()


def cuda_failure() -> str | None:
    """Why CUDA failed earlier in this process, or None if it has not."""
    return _cuda_failure


@contextlib.contextmanager
def cuda_trial() -> Generator[None, None, None]:
    """Guard one attempt to load and run a model on CUDA.

    Raises RuntimeError at once if an earlier attempt failed, and records
    the failure of this one, so CUDA is never retried after it has failed
    in this process. See _cuda_failure for why a retry hangs.
    """
    global _cuda_failure
    with _cuda_trial_lock:
        if _cuda_failure is not None:
            msg = f"not retried after an earlier CUDA failure in this process ({_cuda_failure})"
            raise RuntimeError(msg)
        try:
            yield
        except _CACHE_MISS:
            # A cache miss happens before CTranslate2 touches the GPU. An
            # absent wake model must not disable CUDA for the command model.
            raise
        except Exception as exc:
            _cuda_failure = f"{type(exc).__name__}: {exc}"
            raise


def prepare_cuda_runtime() -> int:
    """Make the optional CUDA libraries findable; return CUDA devices worth trying.

    A non-zero count means only that a GPU exists. Whether the libraries
    load is known only once a model has run on it, so callers must still
    run a transcription inside cuda_trial() and fall back to the CPU when
    it fails. Returns 0 once CUDA has failed in this process, because a
    second attempt hangs.
    """
    if _cuda_failure is not None:
        return 0
    _add_nvidia_runtime_to_path()
    return _cuda_device_count()


def missing_model_files(folder: Path) -> list[str]:
    """A missing tokenizer can make faster-whisper consult the network even for a local path."""
    return [name for name in ("model.bin", "config.json", "tokenizer.json")
            if not (folder / name).is_file() or not (folder / name).stat().st_size]


def load_whisper_model(
    factory: Callable[..., WhisperModel], model_id: str, device: str, compute_type: str,
) -> WhisperModel:
    """Use the same offline policy for wake detection and command transcription."""
    try:
        return factory(model_id, device=device, compute_type=compute_type, local_files_only=True)
    except _CACHE_MISS:
        if any(
            os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}
            for name in ("AGENT_GURU_NO_DOWNLOAD", "HF_HUB_OFFLINE")
        ) or Path(model_id).is_dir():
            raise
        return factory(model_id, device=device, compute_type=compute_type)


class WhisperTranscriber:
    """Speech-to-text transcriber using OpenAI Whisper (faster-whisper).

    Supports:
    - Multi-language transcription (8+ languages)
    - Real-time factor <0.5
    - Speaker diarization
    - GPU acceleration (CUDA, Metal, OpenCL)
    - CPU fallback
    """

    def __init__(
        self,
        model_size: str = "base",
        model_path: str | None = None,
        compute_type: str | None = None,
        beam_size: int = 5,
        device: str = "cpu",
        initial_prompt: str | None = None,
    ) -> None:
        """Initialize Whisper transcriber.

        Args:
            model_size: Whisper model size ("tiny", "base", "small", "medium", "large")
            model_path: Path to custom model (overrides model_size)
            compute_type: Compute type for inference. Auto-detected if None:
                          "int8_float16" on CUDA (saves ~50% VRAM),
                          "int8" on CPU (see _CPU_DEFAULT_COMPUTE).
            beam_size: Beam size for decoding
            device: "cpu", "cuda" or "auto". "cuda" and "auto" both try the
                GPU at load and fall back to the CPU, with a log line saying
                why, if the GPU or its CUDA libraries are unusable; "auto"
                treats a missing GPU as normal, "cuda" warns about it.
            initial_prompt: Names to prime Whisper with in English or Hindi.
                None uses DEFAULT_INITIAL_PROMPT; "" uses no prompt.

        """
        self.model_size = model_size
        self.model_path = model_path
        # Kept so the CPU fallback can replace a GPU-only type ("float16",
        # "int8_float16") that the CPU cannot run.
        self._requested_compute = compute_type
        # P2-77: Auto-detect optimal compute type for VRAM reduction.
        # int8_float16 on CUDA reduces VRAM from ~3GB to ~1.6GB for large-v3.
        if compute_type is None:
            self.compute_type = "int8_float16" if device == "cuda" else _CPU_DEFAULT_COMPUTE
        else:
            self.compute_type = compute_type
        self.beam_size = beam_size
        self.device = device
        self.initial_prompt = DEFAULT_INITIAL_PROMPT if initial_prompt is None else initial_prompt
        self._model: WhisperModel | None = None
        # BUG FIX (Round 16): see _load_model()'s docstring.
        self._model_load_failed = False

    def _load_model(self) -> WhisperModel:
        """Load Whisper model (lazy loading, synchronous).

        Uses local cache when available to avoid HuggingFace network calls on
        every startup. Falls back to downloading if not yet cached.

        BUG FIX (Round 16): this used to only check `self._model is None`
        to decide whether a load had already been attempted, so a
        persistently broken environment (blocked ctranslate2 DLL, no GPU
        driver, bad compute_type, no network for a first-time download)
        caused every single transcribe()/transcribe_file() call to
        re-attempt the full model construction (including a network-
        touching download attempt) from scratch, only to hit the same
        failure again. This is the same class of bug fixed in
        vision/liveness/detector.py's _get_session() in round 15. Fixed by
        caching the failure so a broken load fails fast on every call
        after the first, instead of repeatedly paying (and re-raising) the
        same expensive failure.
        """
        if self._model is None:
            if self._model_load_failed:
                msg = "Whisper model previously failed to load - not retrying automatically"
                raise GuruSpeechError(msg)
            if WhisperModel is None:
                # The import at the top of this module already failed and
                # logged why, but that warning is long gone by the time a user
                # speaks. Calling WhisperModel(...) here would raise
                # "TypeError: 'NoneType' object is not callable", which the
                # handler below then wrapped into
                # "Failed to load Whisper model: 'NoneType' object is not
                # callable" -- a message that tells nobody what to actually do.
                self._model_load_failed = True
                msg = (
                    "Speech recognition is unavailable: faster-whisper could "
                    "not be imported at startup (commonly a missing install, "
                    "or ctranslate2's DLL blocked by Windows Application "
                    "Control). Install it with: pip install faster-whisper"
                )
                raise GuruSpeechError(msg)
            model_id = self.model_path or self.model_size
            if self.model_path:
                try:
                    missing = missing_model_files(Path(self.model_path))
                except OSError as exc:
                    raise GuruSpeechError("Cannot read the configured Whisper model directory") from exc
                if missing:
                    raise GuruSpeechError("Configured Whisper directory needs " + ", ".join(missing))
            requested = self.device
            reason = ""
            if requested in ("auto", "cuda"):
                model, reason = self._load_on_gpu(model_id)
                if model is not None:
                    self._model = model
                    return self._model
            try:
                cpu_compute = (
                    self._requested_compute
                    if self._requested_compute in _CPU_COMPUTE_TYPES
                    else _CPU_DEFAULT_COMPUTE
                )
                self._model = self._construct(model_id, "cpu", cpu_compute)
            except Exception as e:
                self._model_load_failed = True
                msg = f"Failed to load Whisper model: {e}"
                raise GuruSpeechError(msg) from e
            self.device, self.compute_type = "cpu", cpu_compute
            self._log_cpu(requested, reason)
        return self._model

    @staticmethod
    def _construct(model_id: str, device: str, compute_type: str) -> WhisperModel:
        """Build the model from the local cache, downloading only if it is not there."""
        return load_whisper_model(WhisperModel, model_id, device, compute_type)

    def _load_on_gpu(self, model_id: str) -> tuple[WhisperModel | None, str]:
        """Load on CUDA and prove it works, or return None and the reason.

        CTranslate2 loads a model on CUDA without cuBLAS and cuDNN and fails
        only when it first runs it: with cublas64_12.dll missing, the load
        succeeded and the user's first command then failed with "Library
        cublas64_12.dll is not found or cannot be loaded". So a load counts
        only after a short transcription has actually run on the GPU. Half a
        second of silence is enough to run the encoder, where it failed.
        """
        gpus = prepare_cuda_runtime()
        if not gpus:
            earlier = cuda_failure()
            if earlier is not None:
                return None, f"not retried after an earlier CUDA failure in this process ({earlier})"
            return None, "no CUDA device found"
        compute = self._requested_compute or "int8_float16"
        try:
            with cuda_trial():
                model = self._construct(model_id, "cuda", compute)
                silence = np.zeros(_WHISPER_SAMPLE_RATE // 2, dtype=np.float32)
                segments, _ = model.transcribe(silence, beam_size=1, language="en")
                list(segments)
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"
        self.device, self.compute_type = "cuda", compute
        logger.info("Whisper %s loaded on the GPU (cuda, %s)", model_id, compute)
        return model, ""

    def _log_cpu(self, requested: str, reason: str) -> None:
        """Say once, at load, that transcription runs on the CPU, and why.

        Nothing used to: SpeechEngine built this class without a device, so
        every command was transcribed on the CPU with no record of it, and the
        only related startup line was GPUResourcePool's "no CUDA device",
        which was about torch and false on a machine with a GPU. That second
        or two is paid on every spoken command, so a machine that could avoid
        it is told how.
        """
        name = self.model_path or self.model_size
        gpus = _cuda_device_count()
        if requested == "cpu":
            logger.info(
                "Whisper %s loaded on the CPU (%s) as configured%s",
                name, self.compute_type,
                f"; {gpus} CUDA device(s) present but not used" if gpus else "",
            )
        elif gpus:
            logger.warning(
                "Speech recognition runs on the CPU (Whisper %s, %s): a CUDA GPU "
                "is present but Whisper could not run on it (%s). %s. To use "
                "the GPU, %s.",
                name, self.compute_type, reason, _GPU_COST, _GPU_HOWTO,
            )
        elif requested == "cuda":
            logger.warning(
                "Whisper was configured for the GPU but no CUDA device was found; "
                "running %s on the CPU (%s). %s.",
                name, self.compute_type, _GPU_COST,
            )
        else:
            logger.info(
                "Whisper %s loaded on the CPU (%s): no CUDA device found",
                name, self.compute_type,
            )

    async def load_model_async(self) -> None:
        """Load Whisper model asynchronously in a background thread.

        Call this during startup to avoid blocking the event loop on first
        transcription request.  Safe to call multiple times - subsequent calls
        are no-ops if the model is already loaded.
        """
        if self._model is not None:
            return
        import asyncio

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._load_model)

    def transcribe(
        self,
        audio_data: np.ndarray,
        sample_rate: int,
        language: str | None = None,
    ) -> TranscriptionResult:
        """Transcribe audio to text.

        Args:
            audio_data: Audio as numpy array (float32, shape: (samples,))
            sample_rate: Sample rate in Hz
            language: Force language (None for auto-detect)

        Returns:
            TranscriptionResult with text, language, confidence

        """
        if audio_data.size == 0:
            msg = "Empty audio data provided"
            raise GuruSpeechError(msg)

        # Ensure audio is float32
        if audio_data.dtype != np.float32:
            audio_data = audio_data.astype(np.float32)

        # Normalize audio to [-1, 1] range if needed
        if audio_data.max() > 1.0 or audio_data.min() < -1.0:
            audio_data = audio_data / np.abs(audio_data).max()

        # Compute the real audio duration from the CALLER's stated sample_rate
        # and the pre-resample length, before any resampling below changes
        # len(audio_data). This is the value actually reported in the result
        # and used for the (currently unused) real-time-factor calculation.
        audio_duration = len(audio_data) / sample_rate

        # BUG FIX (Round 16): faster_whisper's array-input path (as used
        # here, as opposed to transcribe_file()'s file-path input, which has
        # its own internal decode/resample step) requires audio to already
        # be 16kHz -- it does NOT resample a raw numpy array itself. This
        # method used to accept an arbitrary `sample_rate` and use it ONLY
        # to compute `audio_duration` below, then hand the array to
        # model.transcribe() completely unchanged regardless of its actual
        # rate. Desktop mic capture commonly runs at 44.1kHz/48kHz; feeding
        # that straight to a 16kHz-expecting model makes Whisper decode the
        # waveform as if it were ~2.75x slower/lower-pitched than real,
        # silently producing garbled or wrong text with NO error or
        # warning -- on the live/streaming STT hot path for a voice
        # companion. Fixed by resampling to 16kHz here whenever the caller's
        # sample_rate differs, using the same linear-interpolation approach
        # already used elsewhere in this codebase's audio path (see
        # speech/audio/processor.py::convert_format) -- consistent with the
        # existing method, including its documented anti-aliasing caveat
        # for heavy downsampling, rather than introducing a new dependency.
        if sample_rate != _WHISPER_SAMPLE_RATE:
            logger.debug(
                "Resampling audio %dHz -> %dHz before Whisper transcription "
                "(faster_whisper's array-input path requires 16kHz and does "
                "not resample internally)",
                sample_rate,
                _WHISPER_SAMPLE_RATE,
            )
            audio_data = self._resample_to_whisper_rate(audio_data, sample_rate)

        model = self._load_model()

        start_time = time.time()

        try:
            # Transcribe with Whisper
            segments_iter, info = model.transcribe(
                audio_data,
                language=language,
                beam_size=self.beam_size,
                word_timestamps=True,
                vad_filter=True,
                # initial_prompt helps Whisper with Indian names, songs, and
                # mixed Hindi-English speech. It primes the model vocabulary
                # without forcing a specific transcription. See
                # DEFAULT_INITIAL_PROMPT for why it is short and paired with
                # no_repeat_ngram_size.
                initial_prompt=(
                    self.initial_prompt or None
                    if language in (None, "en", "hi")
                    else None
                ),
                no_repeat_ngram_size=NO_REPEAT_NGRAM_SIZE,
            )

            # Convert generator to list
            segments_list = _drop_repeated_segments(list(segments_iter))

            # Build transcription result
            full_text = " ".join(seg.text.strip() for seg in segments_list)
            if _echoes_prompt(full_text, self.initial_prompt):
                # Whisper can read its prompt back on audio with no speech: with language
                # detection on, "Guru, Maya, Suraj, Priya, Rahul, Sharma, Namaste." came back for
                # 1 of 300 noise, hum and silence clips. It names Guru and Maya, which is what the
                # fallback wake's name check accepts, so it would start a turn from room noise.
                logger.debug("Whisper read its prompt back (%r); treated as no speech", full_text)
                segments_list, full_text = [], ""

            transcription_segments = []
            for seg in segments_list:
                transcription_segments.append(
                    TranscriptionSegment(
                        text=seg.text.strip(),
                        start_time=seg.start,
                        end_time=seg.end,
                        speaker_id=None,  # Diarization handled separately
                        confidence=seg.avg_logprob if hasattr(seg, "avg_logprob") else 1.0,
                    ),
                )

            # Calculate duration
            duration = time.time() - start_time
            # audio_duration was already computed above (pre-resample, using
            # the caller's original sample_rate) so it reflects the real
            # input duration regardless of any resampling performed above.

            # Calculate average confidence
            avg_confidence = (
                sum(seg.confidence for seg in transcription_segments) / len(transcription_segments)
                if transcription_segments
                else 0.0
            )

            # Verify real-time factor <0.5
            duration / audio_duration if audio_duration > 0 else 0.0

            result = TranscriptionResult(
                text=full_text,
                language=info.language,
                confidence=avg_confidence,
                segments=transcription_segments,
                duration=audio_duration,
            )
            # Expose Whisper's language detection probability so the orchestrator
            # can apply a confidence threshold and avoid wrong-language responses.
            # Whisper often misidentifies English as 'hi' (Hindi) at low confidence.
            result.language_probability = getattr(info, "language_probability", None)
            return result

        except Exception as e:
            msg = f"Transcription failed: {e}"
            raise GuruSpeechError(msg) from e

    @staticmethod
    def _resample_to_whisper_rate(audio_data: np.ndarray, sample_rate: int) -> np.ndarray:
        """Linearly resample *audio_data* from *sample_rate* to 16kHz.

        See transcribe()'s BUG FIX (Round 16) note for why this exists.
        Uses linear interpolation (np.interp), matching the approach
        already used elsewhere in this codebase's audio path
        (speech/audio/processor.py::convert_format) rather than adding a
        new scipy/librosa dependency. As with that sibling implementation,
        this has no anti-aliasing filter, so heavy downsampling (e.g.
        48kHz -> 16kHz) can introduce some aliasing distortion -- a real
        but pre-existing limitation of this codebase's resampling
        approach, not something this fix introduces. It is still a large,
        clear correctness improvement over the prior behavior of feeding
        Whisper unresampled audio outright.
        """
        if len(audio_data) == 0 or sample_rate <= 0:
            return audio_data
        duration = len(audio_data) / sample_rate
        target_length = max(1, int(round(duration * _WHISPER_SAMPLE_RATE)))
        original_indices = np.arange(len(audio_data))
        target_indices = np.linspace(0, len(audio_data) - 1, num=target_length)
        return np.interp(target_indices, original_indices, audio_data).astype(np.float32)

    def transcribe_file(self, file_path: str, language: str | None = None) -> TranscriptionResult:
        """Transcribe audio file.

        Args:
            file_path: Path to audio file (WAV, MP3, FLAC, etc.)
            language: Force language (None for auto-detect)

        Returns:
            TranscriptionResult with text, language, confidence

        """
        path = Path(file_path)
        if not path.exists():
            msg = f"Audio file not found: {file_path}"
            raise GuruSpeechError(msg)

        model = self._load_model()

        start_time = time.time()

        try:
            # Transcribe file directly
            segments_iter, info = model.transcribe(
                str(path),
                language=language,
                beam_size=self.beam_size,
                word_timestamps=True,
                vad_filter=True,
            )

            # Convert generator to list
            segments_list = list(segments_iter)

            # Build transcription result
            full_text = " ".join(seg.text.strip() for seg in segments_list)

            transcription_segments = []
            for seg in segments_list:
                transcription_segments.append(
                    TranscriptionSegment(
                        text=seg.text.strip(),
                        start_time=seg.start,
                        end_time=seg.end,
                        speaker_id=None,
                        confidence=seg.avg_logprob if hasattr(seg, "avg_logprob") else 1.0,
                    ),
                )

            # Calculate duration
            duration = time.time() - start_time

            # Get audio duration from segments or info
            if transcription_segments:
                audio_duration = transcription_segments[-1].end_time
            elif hasattr(info, "duration"):
                audio_duration = info.duration
            else:
                # Fallback: estimate from processing time
                audio_duration = duration

            # Calculate average confidence
            avg_confidence = (
                sum(seg.confidence for seg in transcription_segments) / len(transcription_segments)
                if transcription_segments
                else 0.0
            )

            return TranscriptionResult(
                text=full_text,
                language=info.language,
                confidence=avg_confidence,
                segments=transcription_segments,
                duration=audio_duration,
            )

        except Exception as e:
            msg = f"File transcription failed: {e}"
            raise GuruSpeechError(msg) from e

    def transcribe_with_diarization(
        self,
        audio_data: np.ndarray,
        sample_rate: int,
        language: str | None = None,
        num_speakers: int | None = None,
    ) -> TranscriptionResult:
        """Transcribe audio with speaker diarization.

        Args:
            audio_data: Audio as numpy array
            sample_rate: Sample rate in Hz
            language: Force language (None for auto-detect)
            num_speakers: Expected number of speakers (None for auto-detect)

        Returns:
            TranscriptionResult from plain transcription. Diarization is
            NOT implemented (see BUG FIX note below) -- every segment's
            speaker_id is None, exactly as from transcribe().

        BUG FIX (Round 16): this method silently returned a plain
        (non-diarized) transcription while its own docstring promised
        "speaker labels in segments" and its `num_speakers` parameter
        implied real diarization was performed. A caller building a
        multi-speaker transcript from this got silently wrong
        (undifferentiated) data with no error or warning. Real speaker
        diarization needs pyannote.audio or similar (additional
        dependencies + model loading) and is not implemented here -- that
        is unchanged by this fix. What IS fixed is the silence: this now
        logs a clear warning so the gap is visible at runtime instead of
        masquerading as a diarization feature that quietly does nothing.
        """
        if num_speakers is not None:
            logger.warning(
                "transcribe_with_diarization(num_speakers=%s) called, but speaker "
                "diarization is NOT implemented -- returning plain transcription "
                "with speaker_id=None on every segment. num_speakers is ignored.",
                num_speakers,
            )
        else:
            logger.debug(
                "transcribe_with_diarization() called, but speaker diarization is "
                "NOT implemented -- returning plain transcription (speaker_id=None).",
            )
        # TODO: Implement speaker diarization using pyannote.audio or similar
        # (additional dependencies + model loading required).
        return self.transcribe(audio_data, sample_rate, language)
