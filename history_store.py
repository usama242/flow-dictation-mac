"""
history_store.py
================

Text-only JSONL persistence store for past dictations (`data/history.jsonl`).

Privacy invariant:
    Stores ONLY text and execution metadata (timestamp, language, active app,
    raw transcript, cleaned output). NEVER stores audio files, audio bytes, or
    temporary audio file paths.
"""

from __future__ import annotations

import json
import threading
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from logger import get_logger, log_event, log_exception_with_context

logger = get_logger(__name__)


@dataclass
class DictationRecord:
    """Single text-only dictation history entry."""

    id: str
    timestamp_utc: str
    timestamp_local: str
    trigger_mode: str
    active_app: str
    detected_language: str | None
    effective_language: str
    language_overridden: bool
    override_phrase: str
    raw_text: str
    cleaned_text: str
    stt_engine: str
    stt_ms: int
    ollama_model: str
    ollama_ms: int
    ollama_fallback: bool

    @classmethod
    def create(
        cls,
        *,
        trigger_mode: str,
        active_app: str,
        detected_language: str | None,
        effective_language: str,
        language_overridden: bool,
        override_phrase: str,
        raw_text: str,
        cleaned_text: str,
        stt_engine: str,
        stt_ms: int,
        ollama_model: str,
        ollama_ms: int,
        ollama_fallback: bool,
    ) -> DictationRecord:
        now_utc = datetime.now(timezone.utc)
        now_local = now_utc.astimezone()
        return cls(
            id=uuid.uuid4().hex[:12],
            timestamp_utc=now_utc.isoformat(timespec="seconds"),
            timestamp_local=now_local.strftime("%Y-%m-%d %H:%M:%S"),
            trigger_mode=trigger_mode,
            active_app=active_app or "Unknown",
            detected_language=detected_language,
            effective_language=effective_language or "en",
            language_overridden=language_overridden,
            override_phrase=override_phrase,
            raw_text=raw_text,
            cleaned_text=cleaned_text,
            stt_engine=stt_engine,
            stt_ms=stt_ms,
            ollama_model=ollama_model,
            ollama_ms=ollama_ms,
            ollama_fallback=ollama_fallback,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DictationRecord:
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:12]),
            timestamp_utc=str(data.get("timestamp_utc") or ""),
            timestamp_local=str(data.get("timestamp_local") or ""),
            trigger_mode=str(data.get("trigger_mode") or "unknown"),
            active_app=str(data.get("active_app") or "Unknown"),
            detected_language=data.get("detected_language"),
            effective_language=str(data.get("effective_language") or "en"),
            language_overridden=bool(data.get("language_overridden", False)),
            override_phrase=str(data.get("override_phrase") or ""),
            raw_text=str(data.get("raw_text") or ""),
            cleaned_text=str(data.get("cleaned_text") or ""),
            stt_engine=str(data.get("stt_engine") or ""),
            stt_ms=int(data.get("stt_ms") or 0),
            ollama_model=str(data.get("ollama_model") or ""),
            ollama_ms=int(data.get("ollama_ms") or 0),
            ollama_fallback=bool(data.get("ollama_fallback", False)),
        )


class HistoryStore:
    """Thread-safe JSONL store for browsing, searching, copying, and clearing history."""

    def __init__(self, file_path: Path, max_entries: int = 2000) -> None:
        self.file_path = file_path
        self.max_entries = max(50, int(max_entries))
        self._lock = threading.RLock()
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.file_path.exists():
            self.file_path.touch()

    def append(self, record: DictationRecord) -> None:
        """Append a text-only dictation record safely to the JSONL store."""
        payload = asdict(record)
        line = json.dumps(payload, ensure_ascii=False)
        with self._lock:
            with self.file_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            log_event(
                logger,
                "history_entry_saved",
                record_id=record.id,
                language=record.effective_language,
                active_app=record.active_app,
                cleaned_chars=len(record.cleaned_text),
            )
            self._prune_if_needed_locked()

    def _prune_if_needed_locked(self) -> None:
        try:
            lines = self.file_path.read_text(encoding="utf-8").splitlines()
            if len(lines) > self.max_entries:
                trimmed = lines[-self.max_entries :]
                self._atomic_write_lines_locked(trimmed)
        except Exception as exc:
            log_exception_with_context(logger, "history_prune_error", exc)

    def _atomic_write_lines_locked(self, lines: list[str]) -> None:
        tmp = self.file_path.with_suffix(".jsonl.tmp")
        content = ("\n".join(lines) + "\n") if lines else ""
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(self.file_path)

    def load_all(self, newest_first: bool = True) -> list[DictationRecord]:
        """Load all persisted dictation entries."""
        with self._lock:
            if not self.file_path.exists():
                return []
            records: list[DictationRecord] = []
            for idx, line in enumerate(self.file_path.read_text(encoding="utf-8").splitlines(), start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    data = json.loads(stripped)
                    records.append(DictationRecord.from_dict(data))
                except Exception as exc:
                    log_exception_with_context(
                        logger, "history_corrupt_line", exc, {"line_number": idx}
                    )
            if newest_first:
                records.reverse()
            return records

    def search(self, query: str = "", language: str | None = None) -> list[DictationRecord]:
        """Filter history entries by substring (raw, cleaned, app) and/or language code."""
        q = (query or "").strip().lower()
        lang = (language or "").strip().lower()
        if lang in ("", "all"):
            lang = ""

        results: list[DictationRecord] = []
        for rec in self.load_all(newest_first=True):
            if lang and rec.effective_language.lower() != lang:
                continue
            if q:
                haystack = " ".join(
                    [rec.cleaned_text, rec.raw_text, rec.active_app, rec.effective_language, rec.timestamp_local]
                ).lower()
                if q not in haystack:
                    continue
            results.append(rec)
        return results

    def delete(self, record_id: str) -> bool:
        """Delete a single entry by ID."""
        with self._lock:
            records = self.load_all(newest_first=False)
            kept = [r for r in records if r.id != record_id]
            if len(kept) == len(records):
                return False
            lines = [json.dumps(asdict(r), ensure_ascii=False) for r in kept]
            self._atomic_write_lines_locked(lines)
            log_event(logger, "history_entry_deleted", record_id=record_id)
            return True

    def clear(self) -> int:
        """Clear all history entries and return count removed."""
        with self._lock:
            existing = self.load_all(newest_first=False)
            count = len(existing)
            self._atomic_write_lines_locked([])
            log_event(logger, "history_cleared", removed_count=count)
            return count
