"""
audio_recorder.py
=================

Temporary microphone audio capture for macOS (16 kHz mono 16-bit PCM WAV).

Supported backends (auto-detected):
    1. `sox` (`rec` command via Homebrew: `brew install sox`)
    2. `ffmpeg` (AVFoundation via Homebrew: `brew install ffmpeg`)
    3. `sounddevice` (optional Python package if installed in active environment)

Privacy guarantee:
    Audio is written ONLY to an ephemeral temporary WAV file and must be deleted
    immediately after transcription via `safe_delete_audio()`.
"""

from __future__ import annotations

import array
import logging
import math
import os
import platform
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from config import AudioConfig
from logger import get_logger, log_event, log_exception_with_context

logger = get_logger(__name__)

_EXTRA_PATH_DIRS = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"]


@dataclass
class AudioCaptureResult:
    """Metadata and quality metrics for a captured temporary audio clip."""

    file_path: Path
    duration_sec: float
    rms_dbfs: float
    peak_norm: float
    sample_rate: int
    channels: int
    backend: str
    is_silent: bool
    file_size_bytes: int


def _find_binary(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for directory in _EXTRA_PATH_DIRS:
        candidate = Path(directory) / name
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def detect_audio_backends() -> dict[str, str | None]:
    """Detect installed audio capture backends on this machine."""
    sd_available: str | None = None
    try:
        import sounddevice  # type: ignore

        sd_available = getattr(sounddevice, "__version__", "installed")
    except Exception:
        sd_available = None

    return {
        "sox_rec": _find_binary("rec"),
        "ffmpeg": _find_binary("ffmpeg"),
        "sounddevice": sd_available,
    }


def analyze_wav_file(path: Path, silence_threshold_dbfs: float = -52.0) -> tuple[float, float, float, bool]:
    """
    Compute duration (sec), RMS (dBFS), peak amplitude (0..1), and silence flag
    using only Python stdlib (`wave` + `array`, Python 3.9–3.14 safe).
    """
    if not path.exists() or path.stat().st_size <= 44:
        return 0.0, -120.0, 0.0, True

    try:
        with wave.open(str(path), "rb") as wf:
            frame_rate = wf.getframerate() or 16000
            n_frames = wf.getnframes()
            sampwidth = wf.getsampwidth()
            raw = wf.readframes(n_frames)

        duration_sec = n_frames / float(frame_rate)
        if not raw or sampwidth != 2:
            return duration_sec, -120.0, 0.0, duration_sec <= 0.0

        samples = array.array("h")
        samples.frombytes(raw)
        if not samples:
            return duration_sec, -120.0, 0.0, True

        # Downsample very long clips slightly for fast analysis if > 1M samples
        step = 1 if len(samples) <= 1_000_000 else max(1, len(samples) // 500_000)
        sq_sum = 0.0
        peak = 0
        count = 0
        for idx in range(0, len(samples), step):
            val = samples[idx]
            aval = -val if val < 0 else val
            if aval > peak:
                peak = aval
            sq_sum += float(val * val)
            count += 1

        rms = math.sqrt(sq_sum / max(1, count))
        rms_norm = rms / 32768.0
        peak_norm = peak / 32768.0
        rms_dbfs = 20.0 * math.log10(rms_norm) if rms_norm > 1e-9 else -120.0
        is_silent = rms_dbfs < silence_threshold_dbfs
        return round(duration_sec, 3), round(rms_dbfs, 2), round(peak_norm, 4), is_silent
    except Exception as exc:
        log_exception_with_context(logger, "audio_analyze_error", exc, {"path": str(path)})
        return 0.0, -120.0, 0.0, True


def safe_delete_audio(path: Path | None) -> bool:
    """
    Immediately remove a temporary audio file and verify deletion.
    Logs confirmation so privacy compliance is auditable in debug logs.
    """
    if path is None:
        return True
    try:
        if path.exists():
            path.unlink()
        still_exists = path.exists()
        log_event(
            logger,
            "audio_temp_deleted",
            path=str(path),
            confirmed_deleted=(not still_exists),
        )
        return not still_exists
    except Exception as exc:
        log_exception_with_context(logger, "audio_temp_delete_failed", exc, {"path": str(path)})
        return False


class AudioRecorder:
    """Manages ephemeral microphone recording sessions into temporary WAV files."""

    def __init__(self, config: AudioConfig) -> None:
        self.config = config
        self._lock = threading.RLock()
        self._process: subprocess.Popen[bytes] | None = None
        self._current_path: Path | None = None
        self._active_backend: str = ""
        self._started_at: float = 0.0

        # sounddevice fallback state
        self._sd_stream: Any = None
        self._sd_chunks: list[bytes] = []

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._process is not None or self._sd_stream is not None

    def _select_backend(self) -> tuple[str, str | None]:
        detected = detect_audio_backends()
        preferred = (self.config.backend or "auto").lower()

        if preferred == "sox" and detected["sox_rec"]:
            return "sox", detected["sox_rec"]
        if preferred == "ffmpeg" and detected["ffmpeg"]:
            return "ffmpeg", detected["ffmpeg"]
        if preferred == "sounddevice" and detected["sounddevice"]:
            return "sounddevice", "python:sounddevice"

        if preferred == "auto":
            if detected["sox_rec"]:
                return "sox", detected["sox_rec"]
            if detected["ffmpeg"]:
                return "ffmpeg", detected["ffmpeg"]
            if detected["sounddevice"]:
                return "sounddevice", "python:sounddevice"

        raise RuntimeError(
            "No supported audio capture backend found. Install one with:\n"
            "  macOS: brew install sox  (or brew install ffmpeg)\n"
            "  Linux: apt install sox pulseaudio-utils  (or apt install ffmpeg)\n"
            "  or:    pip install sounddevice"
        )

    def _make_temp_wav_path(self) -> Path:
        temp_dir = self.config.temp_dir.strip() or None
        if temp_dir:
            Path(temp_dir).mkdir(parents=True, exist_ok=True)
        fd, raw_path = tempfile.mkstemp(prefix="flow_dict_", suffix=".wav", dir=temp_dir)
        os.close(fd)
        return Path(raw_path)

    def start(self) -> Path:
        """Start capturing 16 kHz mono WAV audio to a temporary file."""
        with self._lock:
            if self.is_recording:
                raise RuntimeError("AudioRecorder is already recording.")

            backend, binary = self._select_backend()
            wav_path = self._make_temp_wav_path()
            self._current_path = wav_path
            self._active_backend = backend
            self._started_at = time.monotonic()

            if backend == "sox":
                assert binary is not None
                cmd = [
                    binary,
                    "-q",
                    "-r",
                    str(self.config.sample_rate),
                    "-c",
                    str(self.config.channels),
                    "-b",
                    "16",
                    "-e",
                    "signed-integer",
                    str(wav_path),
                ]
                log_event(logger, "audio_record_start", backend="sox", cmd=cmd, temp_path=str(wav_path))
                self._process = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )

            elif backend == "ffmpeg":
                assert binary is not None
                device = self.config.avfoundation_device_index or "0"
                system = platform.system()
                if system == "Darwin":
                    input_args = ["-f", "avfoundation", "-i", f":{device}"]
                elif system == "Linux":
                    use_pulse = bool(
                        os.environ.get("PULSE_SERVER")
                        or shutil.which("pactl")
                        or os.environ.get("AUDIO_INPUT_FORMAT", "").lower() == "pulse"
                    )
                    linux_fmt = "pulse" if use_pulse else "alsa"
                    linux_dev = os.environ.get("FLOW_AUDIO_DEVICE", "default")
                    input_args = ["-f", linux_fmt, "-i", linux_dev]
                elif system == "Windows":
                    input_args = ["-f", "dshow", "-i", f"audio={device}"]
                else:
                    input_args = ["-f", "alsa", "-i", os.environ.get("FLOW_AUDIO_DEVICE", "default")]

                cmd = [
                    binary,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    *input_args,
                    "-ar",
                    str(self.config.sample_rate),
                    "-ac",
                    str(self.config.channels),
                    "-sample_fmt",
                    "s16",
                    "-y",
                    str(wav_path),
                ]
                log_event(logger, "audio_record_start", backend="ffmpeg", cmd=cmd, temp_path=str(wav_path))
                self._process = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )

            elif backend == "sounddevice":
                import sounddevice as sd  # type: ignore

                self._sd_chunks = []

                def _callback(indata: Any, frames: int, time_info: Any, status: Any) -> None:
                    self._sd_chunks.append(bytes(indata))

                log_event(
                    logger,
                    "audio_record_start",
                    backend="sounddevice",
                    sample_rate=self.config.sample_rate,
                    temp_path=str(wav_path),
                )
                self._sd_stream = sd.RawInputStream(
                    samplerate=self.config.sample_rate,
                    channels=self.config.channels,
                    dtype="int16",
                    callback=_callback,
                )
                self._sd_stream.start()

            return wav_path

    def stop(self) -> AudioCaptureResult:
        """Stop capturing, finalize the WAV header, and return audio quality metrics."""
        with self._lock:
            if not self.is_recording or self._current_path is None:
                raise RuntimeError("AudioRecorder is not currently recording.")

            wav_path = self._current_path
            backend = self._active_backend
            wall_duration = round(time.monotonic() - self._started_at, 3)
            stderr_text = ""

            try:
                if backend in ("sox", "ffmpeg") and self._process is not None:
                    proc = self._process
                    self._process = None
                    if proc.poll() is None:
                        if backend == "ffmpeg" and proc.stdin is not None:
                            try:
                                proc.stdin.write(b"q\n")
                                proc.stdin.flush()
                            except Exception:
                                proc.send_signal(signal.SIGINT)
                        else:
                            proc.send_signal(signal.SIGINT)
                        try:
                            _, err = proc.communicate(timeout=4.0)
                            stderr_text = (err or b"").decode("utf-8", errors="replace").strip()
                        except subprocess.TimeoutExpired:
                            proc.terminate()
                            try:
                                _, err = proc.communicate(timeout=2.0)
                                stderr_text = (err or b"").decode("utf-8", errors="replace").strip()
                            except subprocess.TimeoutExpired:
                                proc.kill()
                    else:
                        _, err = proc.communicate(timeout=1.0)
                        stderr_text = (err or b"").decode("utf-8", errors="replace").strip()

                elif backend == "sounddevice" and self._sd_stream is not None:
                    stream = self._sd_stream
                    self._sd_stream = None
                    stream.stop()
                    stream.close()
                    pcm_bytes = b"".join(self._sd_chunks)
                    self._sd_chunks = []
                    with wave.open(str(wav_path), "wb") as wf:
                        wf.setnchannels(self.config.channels)
                        wf.setsampwidth(2)
                        wf.setframerate(self.config.sample_rate)
                        wf.writeframes(pcm_bytes)
            finally:
                self._current_path = None
                self._active_backend = ""

            if stderr_text:
                log_event(logger, "audio_backend_stderr", level=logging.DEBUG, backend=backend, stderr=stderr_text)

            duration_sec, rms_dbfs, peak_norm, is_silent = analyze_wav_file(
                wav_path, silence_threshold_dbfs=self.config.silence_threshold_dbfs
            )
            file_size = wav_path.stat().st_size if wav_path.exists() else 0

            result = AudioCaptureResult(
                file_path=wav_path,
                duration_sec=duration_sec if duration_sec > 0 else wall_duration,
                rms_dbfs=rms_dbfs,
                peak_norm=peak_norm,
                sample_rate=self.config.sample_rate,
                channels=self.config.channels,
                backend=backend,
                is_silent=is_silent,
                file_size_bytes=file_size,
            )
            log_event(
                logger,
                "audio_record_stop",
                backend=backend,
                duration_sec=result.duration_sec,
                wall_sec=wall_duration,
                rms_dbfs=result.rms_dbfs,
                peak_norm=result.peak_norm,
                is_silent=result.is_silent,
                size_bytes=result.file_size_bytes,
            )
            return result
