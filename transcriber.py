"""
transcriber.py
==============

Local Speech-to-Text (STT) orchestration supporting:
    1. `mlx_whisper` (Python module or CLI — Apple Silicon native MLX acceleration)
    2. `whisper_cpp` (`whisper-cli` / `main` binary with JSON output parsing)
    3. `whisper_cli` (OpenAI `whisper` CLI fallback)
    4. `mock` (offline deterministic backend for selftest/debugging)

Logs exact command/parameters, execution duration (ms), exit code, detected
language, and raw transcript output.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from config import STTConfig
from logger import get_logger, log_event, log_exception_with_context

logger = get_logger(__name__)

_EXTRA_PATH_DIRS = ["/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local/bin")]


@dataclass
class TranscriptionResult:
    """Structured output returned by local STT engines."""

    text: str
    detected_language: str | None
    engine: str
    model: str
    duration_ms: int
    command: str
    exit_code: int
    raw_metadata: dict[str, Any] = field(default_factory=dict)


def _find_executable(configured: str, candidates: list[str]) -> str | None:
    if configured:
        p = Path(configured).expanduser()
        if p.exists() and os.access(p, os.X_OK):
            return str(p)
        resolved = shutil.which(configured)
        if resolved:
            return resolved
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found
        for directory in _EXTRA_PATH_DIRS:
            cand = Path(directory) / name
            if cand.exists() and os.access(cand, os.X_OK):
                return str(cand)
    return None


def _find_whisper_cpp_model(configured: str) -> str | None:
    if configured:
        p = Path(configured).expanduser()
        if p.exists():
            return str(p)
    common_dirs = [
        Path.home() / ".cache/whisper.cpp",
        Path.home() / "whisper.cpp/models",
        Path("/opt/homebrew/share/whisper-cpp"),
        Path("/usr/local/share/whisper-cpp"),
    ]
    for directory in common_dirs:
        if directory.exists():
            for ggml in sorted(directory.glob("ggml-*.bin")):
                return str(ggml)
    return None


def detect_stt_backends(config: STTConfig) -> dict[str, Any]:
    """Probe available local STT backends and model paths."""
    mlx_python = False
    try:
        import mlx_whisper  # type: ignore  # noqa: F401

        mlx_python = True
    except Exception:
        mlx_python = False

    mlx_cli = _find_executable(config.mlx_cli_path, ["mlx_whisper"])
    wcpp_bin = _find_executable(config.whisper_cpp_binary, ["whisper-cli", "whisper-cpp", "main"])
    wcpp_model = _find_whisper_cpp_model(config.whisper_cpp_model)
    whisper_cli = _find_executable(config.whisper_cli_path, ["whisper"])

    return {
        "mlx_whisper_python": mlx_python,
        "mlx_whisper_cli": mlx_cli,
        "whisper_cpp_binary": wcpp_bin,
        "whisper_cpp_model": wcpp_model,
        "whisper_cli": whisper_cli,
    }


class LocalTranscriber:
    """Runs local speech-to-text transcription with automatic engine resolution."""

    def __init__(self, config: STTConfig) -> None:
        self.config = config

    def _resolve_engine(self) -> tuple[str, dict[str, Any]]:
        detected = detect_stt_backends(self.config)
        pref = (self.config.engine or "auto").lower()

        if pref == "mock":
            return "mock", detected

        if pref in ("auto", "mlx_whisper"):
            if detected["mlx_whisper_python"]:
                return "mlx_whisper_python", detected
            if detected["mlx_whisper_cli"]:
                return "mlx_whisper_cli", detected
            if pref == "mlx_whisper":
                raise RuntimeError(
                    "mlx_whisper selected in config, but neither Python package nor `mlx_whisper` CLI was found.\n"
                    "Install on Apple Silicon with: pip install mlx-whisper"
                )

        if pref in ("auto", "whisper_cpp"):
            if detected["whisper_cpp_binary"] and detected["whisper_cpp_model"]:
                return "whisper_cpp", detected
            if pref == "whisper_cpp":
                raise RuntimeError(
                    "whisper_cpp selected, but binary or ggml model file was not found.\n"
                    "Install with: brew install whisper-cpp\n"
                    "And set `stt.whisper_cpp_model` in config.json to your ggml-*.bin file."
                )

        if pref in ("auto", "whisper_cli"):
            if detected["whisper_cli"]:
                return "whisper_cli", detected
            if pref == "whisper_cli":
                raise RuntimeError("whisper_cli selected, but `whisper` executable was not found.")

        raise RuntimeError(
            "No local Whisper STT backend detected.\n"
            "Recommended setup options:\n"
            "  Option A (Apple Silicon fastest): pip install mlx-whisper\n"
            "  Option B (whisper.cpp):           brew install whisper-cpp (and download a ggml model)\n"
            "Then run `python3 app.py --check-env` to verify."
        )

    def transcribe(self, audio_path: Path, language_hint: str | None = None) -> TranscriptionResult:
        """Transcribe a temporary WAV file using the configured/detected local STT backend."""
        engine, detected = self._resolve_engine()
        started = time.monotonic()

        log_event(
            logger,
            "stt_start",
            engine=engine,
            audio_path=str(audio_path),
            language_hint=language_hint or "auto",
        )

        if engine == "mock":
            elapsed_ms = int((time.monotonic() - started) * 1000)
            res = TranscriptionResult(
                text="Language: Italian. Ciao, questo è un test di trascrizione locale.",
                detected_language=language_hint or "en",
                engine="mock",
                model="mock-v1",
                duration_ms=elapsed_ms,
                command="mock",
                exit_code=0,
            )
            log_event(logger, "stt_complete", engine=res.engine, duration_ms=res.duration_ms, raw_text=res.text)
            return res

        if engine == "mlx_whisper_python":
            return self._run_mlx_python(audio_path, language_hint, started)
        if engine == "mlx_whisper_cli":
            return self._run_mlx_cli(detected["mlx_whisper_cli"], audio_path, language_hint, started)
        if engine == "whisper_cpp":
            return self._run_whisper_cpp(
                detected["whisper_cpp_binary"],
                detected["whisper_cpp_model"],
                audio_path,
                language_hint,
                started,
            )
        if engine == "whisper_cli":
            return self._run_whisper_cli(detected["whisper_cli"], audio_path, language_hint, started)

        raise RuntimeError(f"Unsupported resolved STT engine: {engine}")

    def _run_mlx_python(
        self, audio_path: Path, language_hint: str | None, started: float
    ) -> TranscriptionResult:
        import mlx_whisper  # type: ignore

        kwargs: dict[str, Any] = {"path_or_hf_repo": self.config.mlx_model}
        if language_hint:
            kwargs["language"] = language_hint

        output = mlx_whisper.transcribe(str(audio_path), **kwargs)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        text = (output.get("text") or "").strip()
        detected_lang = output.get("language") or language_hint

        res = TranscriptionResult(
            text=text,
            detected_language=detected_lang,
            engine="mlx_whisper_python",
            model=self.config.mlx_model,
            duration_ms=elapsed_ms,
            command=f"mlx_whisper.transcribe(model={self.config.mlx_model}, language={language_hint or 'auto'})",
            exit_code=0,
            raw_metadata={"segments_count": len(output.get("segments", []))},
        )
        log_event(
            logger,
            "stt_complete",
            engine=res.engine,
            model=res.model,
            duration_ms=res.duration_ms,
            detected_language=res.detected_language,
            exit_code=res.exit_code,
            raw_text=res.text,
        )
        return res

    def _run_mlx_cli(
        self, cli_bin: str, audio_path: Path, language_hint: str | None, started: float
    ) -> TranscriptionResult:
        with tempfile.TemporaryDirectory(prefix="flow_mlx_out_") as out_dir:
            cmd = [
                cli_bin,
                str(audio_path),
                "--model",
                self.config.mlx_model,
                "--output-format",
                "json",
                "--output-dir",
                out_dir,
            ]
            if language_hint:
                cmd.extend(["--language", language_hint])
            cmd.extend(self.config.extra_args)

            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.config.timeout_sec,
            )
            elapsed_ms = int((time.monotonic() - started) * 1000)
            if proc.returncode != 0:
                log_event(
                    logger,
                    "stt_cli_error",
                    level=logging.ERROR,
                    engine="mlx_whisper_cli",
                    exit_code=proc.returncode,
                    stderr=proc.stderr.strip(),
                )
                raise RuntimeError(f"mlx_whisper CLI failed (exit {proc.returncode}): {proc.stderr.strip()}")

            json_file = Path(out_dir) / f"{audio_path.stem}.json"
            text = ""
            detected_lang = language_hint
            if json_file.exists():
                payload = json.loads(json_file.read_text(encoding="utf-8"))
                text = (payload.get("text") or "").strip()
                detected_lang = payload.get("language") or language_hint
            else:
                text = proc.stdout.strip()

            res = TranscriptionResult(
                text=text,
                detected_language=detected_lang,
                engine="mlx_whisper_cli",
                model=self.config.mlx_model,
                duration_ms=elapsed_ms,
                command=" ".join(cmd),
                exit_code=proc.returncode,
            )
            log_event(
                logger,
                "stt_complete",
                engine=res.engine,
                model=res.model,
                duration_ms=res.duration_ms,
                detected_language=res.detected_language,
                exit_code=res.exit_code,
                raw_text=res.text,
            )
            return res

    def _run_whisper_cpp(
        self,
        binary: str,
        model_path: str,
        audio_path: Path,
        language_hint: str | None,
        started: float,
    ) -> TranscriptionResult:
        with tempfile.TemporaryDirectory(prefix="flow_wcpp_out_") as out_dir:
            out_prefix = str(Path(out_dir) / "result")
            cmd = [
                binary,
                "-m",
                model_path,
                "-f",
                str(audio_path),
                "-l",
                language_hint or "auto",
                "-oj",
                "-of",
                out_prefix,
                "--no-prints",
            ]
            cmd.extend(self.config.extra_args)

            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.config.timeout_sec,
            )
            elapsed_ms = int((time.monotonic() - started) * 1000)
            if proc.returncode != 0:
                log_event(
                    logger,
                    "stt_cli_error",
                    level=logging.ERROR,
                    engine="whisper_cpp",
                    exit_code=proc.returncode,
                    stderr=proc.stderr.strip(),
                )
                raise RuntimeError(f"whisper.cpp failed (exit {proc.returncode}): {proc.stderr.strip()}")

            json_file = Path(f"{out_prefix}.json")
            text = ""
            detected_lang = language_hint
            if json_file.exists():
                payload = json.loads(json_file.read_text(encoding="utf-8"))
                segments = payload.get("transcription", [])
                text = " ".join((seg.get("text") or "").strip() for seg in segments).strip()
                result_meta = payload.get("result", {})
                if isinstance(result_meta, dict) and result_meta.get("language"):
                    detected_lang = str(result_meta["language"]).lower()
            else:
                text = proc.stdout.strip()

            res = TranscriptionResult(
                text=text,
                detected_language=detected_lang,
                engine="whisper_cpp",
                model=Path(model_path).name,
                duration_ms=elapsed_ms,
                command=" ".join(cmd),
                exit_code=proc.returncode,
            )
            log_event(
                logger,
                "stt_complete",
                engine=res.engine,
                model=res.model,
                duration_ms=res.duration_ms,
                detected_language=res.detected_language,
                exit_code=res.exit_code,
                raw_text=res.text,
            )
            return res

    def _run_whisper_cli(
        self, cli_bin: str, audio_path: Path, language_hint: str | None, started: float
    ) -> TranscriptionResult:
        with tempfile.TemporaryDirectory(prefix="flow_whisper_out_") as out_dir:
            cmd = [
                cli_bin,
                str(audio_path),
                "--model",
                self.config.whisper_cli_model,
                "--output_format",
                "json",
                "--output_dir",
                out_dir,
            ]
            if language_hint:
                cmd.extend(["--language", language_hint])
            cmd.extend(self.config.extra_args)

            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.config.timeout_sec,
            )
            elapsed_ms = int((time.monotonic() - started) * 1000)
            if proc.returncode != 0:
                raise RuntimeError(f"whisper CLI failed (exit {proc.returncode}): {proc.stderr.strip()}")

            json_file = Path(out_dir) / f"{audio_path.stem}.json"
            text = ""
            detected_lang = language_hint
            if json_file.exists():
                payload = json.loads(json_file.read_text(encoding="utf-8"))
                text = (payload.get("text") or "").strip()
                detected_lang = payload.get("language") or language_hint
            else:
                text = proc.stdout.strip()

            res = TranscriptionResult(
                text=text,
                detected_language=detected_lang,
                engine="whisper_cli",
                model=self.config.whisper_cli_model,
                duration_ms=elapsed_ms,
                command=" ".join(cmd),
                exit_code=proc.returncode,
            )
            log_event(
                logger,
                "stt_complete",
                engine=res.engine,
                model=res.model,
                duration_ms=res.duration_ms,
                detected_language=res.detected_language,
                exit_code=res.exit_code,
                raw_text=res.text,
            )
            return res
