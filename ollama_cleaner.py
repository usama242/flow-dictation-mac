"""
ollama_cleaner.py
=================

Local Ollama context-aware transcript cleanup client (stdlib `urllib.request`).

Responsibilities:
    - Removes spoken filler words ("um", "uh", "like", false starts).
    - Fixes punctuation, capitalization, and sentence boundaries in the active
      or overridden target language.
    - Preserves technical/developer terms, CLI flags, code identifiers, and
      custom glossary entries.
    - Enforces a strict system prompt so Ollama outputs ONLY the cleaned text.
    - Strips accidental `<think>...</think>` blocks from reasoning models.
    - Gracefully falls back to raw Whisper output on timeout or connection error.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from config import OllamaConfig
from logger import get_logger, log_event, log_exception_with_context

logger = get_logger(__name__)

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", flags=re.DOTALL | re.IGNORECASE)


@dataclass
class CleanupResult:
    """Result from the Ollama post-processing stage."""

    cleaned_text: str
    raw_text: str
    model: str
    duration_ms: int
    http_status: int | None
    fallback_used: bool
    error_reason: str = ""


def check_ollama_health(config: OllamaConfig) -> dict[str, Any]:
    """Check whether Ollama is reachable and whether the configured model is pulled."""
    base = config.base_url.rstrip("/")
    url = f"{base}/api/tags"
    started = time.monotonic()
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=min(5, config.timeout_sec)) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            models = [m.get("name", "") for m in body.get("models", []) if isinstance(m, dict)]
            configured = config.model
            model_installed = any(
                m == configured or m.split(":")[0] == configured.split(":")[0] for m in models
            )
            return {
                "reachable": True,
                "http_status": resp.status,
                "latency_ms": int((time.monotonic() - started) * 1000),
                "configured_model": configured,
                "model_installed": model_installed,
                "available_models": models[:20],
            }
    except Exception as exc:
        return {
            "reachable": False,
            "http_status": None,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "configured_model": config.model,
            "model_installed": False,
            "available_models": [],
            "error": str(exc),
        }


class OllamaCleaner:
    """Sends raw dictation transcripts to local Ollama for strict text cleanup."""

    def __init__(self, config: OllamaConfig) -> None:
        self.config = config

    def _build_system_prompt(
        self,
        language_code: str | None,
        language_name: str,
        active_app: str,
        window_title: str,
    ) -> str:
        vocab = ", ".join(self.config.custom_vocabulary) if self.config.custom_vocabulary else "None"
        app_ctx = active_app or "Unknown"
        if window_title:
            app_ctx = f"{app_ctx} ({window_title[:80]})"

        return (
            "You are a precision speech-to-text post-processor for a macOS dictation tool.\n"
            f"Target language: {language_name} ({language_code or 'auto'}).\n"
            f"Active target application: {app_ctx}.\n"
            f"Important technical vocabulary to preserve accurately: {vocab}.\n\n"
            "Rules:\n"
            "1. Output ONLY the cleaned final text ready to paste at the cursor.\n"
            "2. NEVER add greetings, explanations, labels, quotation marks around the output, or markdown fences.\n"
            "3. Keep the output strictly in the target language. Do NOT translate unless the speaker explicitly mixed technical terms.\n"
            "4. Remove verbal fillers (e.g., um, uh, er, ah, like, you know, cioè, allora when used as filler) and obvious false starts.\n"
            "5. Fix punctuation, capitalization, spacing, and sentence boundaries naturally for the target language.\n"
            "6. Preserve developer terminology, CLI flags (e.g., --force, -rf), file paths, API names, and code identifiers verbatim.\n"
            "7. Never invent new facts or alter the speaker's intended meaning."
        )

    @staticmethod
    def _sanitize_model_output(text: str, raw_fallback: str) -> str:
        cleaned = _THINK_BLOCK_RE.sub("", text or "").strip()
        # Strip accidental surrounding triple backticks if a model ignores instructions
        if cleaned.startswith("```") and cleaned.endswith("```"):
            lines = cleaned.splitlines()
            if len(lines) >= 3:
                cleaned = "\n".join(lines[1:-1]).strip()
        # Strip symmetric wrapping quotes only if raw input wasn't quoted
        if (
            len(cleaned) >= 2
            and cleaned[0] == cleaned[-1]
            and cleaned[0] in ('"', "'")
            and not (raw_fallback.startswith(cleaned[0]) and raw_fallback.endswith(cleaned[-1]))
        ):
            cleaned = cleaned[1:-1].strip()
        return cleaned or raw_fallback

    def clean(
        self,
        raw_text: str,
        language_code: str | None,
        language_name: str,
        active_app: str = "Unknown",
        window_title: str = "",
    ) -> CleanupResult:
        """Clean raw transcript via Ollama, falling back gracefully on any failure."""
        raw = (raw_text or "").strip()
        if not raw:
            return CleanupResult(
                cleaned_text="",
                raw_text="",
                model=self.config.model,
                duration_ms=0,
                http_status=None,
                fallback_used=False,
            )

        if not self.config.enabled:
            log_event(logger, "ollama_disabled_passthrough", level=logging.INFO)
            return CleanupResult(
                cleaned_text=raw,
                raw_text=raw,
                model="disabled",
                duration_ms=0,
                http_status=None,
                fallback_used=True,
                error_reason="ollama_disabled_in_config",
            )

        url = f"{self.config.base_url.rstrip('/')}/api/chat"
        system_prompt = self._build_system_prompt(language_code, language_name, active_app, window_title)
        payload = {
            "model": self.config.model,
            "stream": False,
            "options": {"temperature": self.config.temperature},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": raw},
            ],
        }
        body_bytes = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        started = time.monotonic()
        log_event(
            logger,
            "ollama_request_start",
            model=self.config.model,
            url=url,
            language=language_code or "auto",
            active_app=active_app,
            raw_chars=len(raw),
        )

        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout_sec) as resp:
                http_status = resp.status
                resp_data = json.loads(resp.read().decode("utf-8"))
            elapsed_ms = int((time.monotonic() - started) * 1000)

            message = resp_data.get("message") or {}
            content = (message.get("content") or "").strip()
            cleaned = self._sanitize_model_output(content, raw)

            log_event(
                logger,
                "ollama_response_ok",
                model=self.config.model,
                http_status=http_status,
                duration_ms=elapsed_ms,
                cleaned_text=cleaned,
            )
            return CleanupResult(
                cleaned_text=cleaned,
                raw_text=raw,
                model=self.config.model,
                duration_ms=elapsed_ms,
                http_status=http_status,
                fallback_used=False,
            )

        except urllib.error.HTTPError as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            log_event(
                logger,
                "ollama_http_error_fallback",
                level=logging.WARNING,
                http_status=exc.code,
                duration_ms=elapsed_ms,
                model=self.config.model,
                error=err_body or str(exc),
            )
            return CleanupResult(
                cleaned_text=raw,
                raw_text=raw,
                model=self.config.model,
                duration_ms=elapsed_ms,
                http_status=exc.code,
                fallback_used=True,
                error_reason=f"HTTP {exc.code}: {err_body or exc.reason}",
            )

        except Exception as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            log_exception_with_context(
                logger,
                "ollama_fallback_raw",
                exc,
                {"model": self.config.model, "url": url, "duration_ms": elapsed_ms},
            )
            return CleanupResult(
                cleaned_text=raw,
                raw_text=raw,
                model=self.config.model,
                duration_ms=elapsed_ms,
                http_status=None,
                fallback_used=True,
                error_reason=str(exc),
            )
