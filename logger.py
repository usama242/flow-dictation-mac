"""
logger.py
=========

Structured, timestamped diagnostic logging built for iterative IDE debugging.
Writes rotating debug logs to `logs/dictation_debug.log` and optionally mirrors
to stdout/stderr with millisecond precision, thread names, and structured fields.
"""

from __future__ import annotations

import json
import logging
import sys
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

ROOT_LOGGER_NAME = "flow_dictation"


class StructuredFormatter(logging.Formatter):
    """Readable single-line diagnostic formatter with milliseconds and source location."""

    def __init__(self) -> None:
        super().__init__(
            fmt="%(asctime)s.%(msecs)03d | %(levelname)-7s | %(threadName)-14s | %(name)s:%(funcName)s:%(lineno)d | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )


def setup_logging(
    log_dir: Path,
    log_filename: str = "dictation_debug.log",
    level: str = "DEBUG",
    console_enabled: bool = True,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 5,
) -> tuple[logging.Logger, Path]:
    """Configure rotating file logging and optional console logging."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = (log_dir / log_filename).resolve()

    logger = logging.getLogger(ROOT_LOGGER_NAME)
    numeric_level = getattr(logging, level.upper(), logging.DEBUG)
    logger.setLevel(numeric_level)
    logger.propagate = False

    # Avoid duplicate handlers if re-initialized during tests
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    formatter = StructuredFormatter()

    file_handler = RotatingFileHandler(
        filename=str(log_path),
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    if console_enabled:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(numeric_level)
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)

    return logger, log_path


def get_logger(module_name: str) -> logging.Logger:
    """Return a child logger under the application root namespace."""
    clean = module_name.split(".")[-1]
    return logging.getLogger(f"{ROOT_LOGGER_NAME}.{clean}")


def _safe_json(value: Any) -> str:
    """Safely format structured field values for single-line log readability."""
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, str):
        compact = value.replace("\r", "\\r").replace("\n", "\\n")
        if len(compact) > 400:
            compact = compact[:397] + "..."
        return json.dumps(compact, ensure_ascii=False)
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        return repr(value)


def log_event(
    logger: logging.Logger,
    event: str,
    level: int = logging.INFO,
    **fields: Any,
) -> None:
    """Emit a consistently structured event line with key=value pairs."""
    if not logger.isEnabledFor(level):
        return
    if fields:
        kv = " ".join(f"{k}={_safe_json(v)}" for k, v in fields.items())
        logger.log(level, "[%s] %s", event, kv)
    else:
        logger.log(level, "[%s]", event)


def log_exception_with_context(
    logger: logging.Logger,
    event: str,
    exc: BaseException,
    context: dict[str, Any] | None = None,
) -> None:
    """Log an exception with full traceback and contextual state dump."""
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    log_event(
        logger,
        event,
        level=logging.ERROR,
        error_type=type(exc).__name__,
        error_message=str(exc),
        context=context or {},
    )
    logger.error("Full traceback for [%s]:\n%s", event, tb)
