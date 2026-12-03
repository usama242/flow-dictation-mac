"""
language_router.py
==================

Multi-language routing and spoken key-phrase override engine.

Examples handled cleanly (case-insensitive, punctuation-tolerant):
    - "Language: Italian. Ciao a tutti, oggi parliamo del deploy."
    - "Uh, language Italian, come stai?"
    - "Switch to Spanish: necesito revisar el servidor."
    - "Lingua: inglese — please check the Kubernetes pod logs."
    - "Language: German" (command-only utterance; locks sticky language if enabled)
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from config import LanguageConfig
from logger import get_logger, log_event

logger = get_logger(__name__)

_CANONICAL_NAMES: dict[str, str] = {
    "en": "English",
    "it": "Italian",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "hi": "Hindi",
    "pt": "Portuguese",
    "nl": "Dutch",
    "ja": "Japanese",
}


@dataclass
class LanguageMatch:
    """Outcome of analyzing a transcript for spoken language overrides."""

    overridden: bool
    target_language: str | None
    target_language_name: str
    matched_phrase: str
    stripped_text: str
    detected_language: str | None
    effective_language: str
    command_only: bool


class LanguageRouter:
    """Detects spoken language override phrases and resolves effective language."""

    def __init__(self, config: LanguageConfig) -> None:
        self.config = config
        self._sticky_language: str | None = (
            None if (config.default_mode or "auto").lower() == "auto" else config.default_mode.lower()
        )
        self._alias_to_code: dict[str, str] = {}
        self._build_alias_table()
        self._pattern = self._compile_override_regex()

    @property
    def active_sticky_language(self) -> str | None:
        return self._sticky_language

    def set_sticky_language(self, lang_code: str | None) -> None:
        """Manually set or clear sticky language mode (None == auto-detect)."""
        normalized = None if not lang_code or lang_code.lower() == "auto" else lang_code.lower()
        self._sticky_language = normalized
        log_event(
            logger,
            "language_sticky_updated",
            sticky_language=normalized or "auto",
            language_name=self.get_language_name(normalized),
        )

    def get_language_name(self, code: str | None) -> str:
        if not code or code.lower() == "auto":
            return "Auto-Detect"
        low = code.lower()
        if low in _CANONICAL_NAMES:
            return _CANONICAL_NAMES[low]
        aliases = self.config.supported_languages.get(low)
        if aliases:
            return aliases[0].capitalize()
        return low.upper()

    def _build_alias_table(self) -> None:
        self._alias_to_code.clear()
        for code, aliases in self.config.supported_languages.items():
            low_code = code.lower().strip()
            self._alias_to_code[low_code] = low_code
            if low_code in _CANONICAL_NAMES:
                self._alias_to_code[_CANONICAL_NAMES[low_code].lower()] = low_code
            for alias in aliases:
                self._alias_to_code[alias.lower().strip()] = low_code

    def _compile_override_regex(self) -> re.Pattern[str]:
        prefixes = sorted(
            {p.strip() for p in self.config.override_prefixes if p.strip()},
            key=len,
            reverse=True,
        )
        aliases = sorted(
            {a.strip() for a in self._alias_to_code.keys() if len(a.strip()) >= 2},
            key=len,
            reverse=True,
        )
        prefix_group = "|".join(re.escape(p) for p in prefixes)
        alias_group = "|".join(re.escape(a) for a in aliases)

        # Allow optional leading filler ("uh", "um", "ok") + trigger prefix +
        # optional punctuation/colon + language name + trailing separator/punctuation.
        pattern_str = (
            r"^\s*"
            r"(?:(?:uh+|um+|erm+|ok(?:ay)?|hey)\s*[,.\-—:]?\s*)?"
            rf"(?P<prefix>{prefix_group})"
            r"\s*(?:[:,\-—]|\bis\b)?\s*"
            rf"(?P<lang>{alias_group})"
            r"(?=\s|$|[,.:;!?\-—])"
            r"\s*[,.:;!?\-—]*\s*"
        )
        return re.compile(pattern_str, flags=re.IGNORECASE | re.UNICODE)

    def parse_and_route(
        self,
        transcript: str,
        detected_language: str | None = None,
        apply_persistence: bool = True,
    ) -> LanguageMatch:
        """
        Inspect the beginning of a transcript for a spoken language key-phrase.

        If matched:
            - Strips the command phrase (unless `strip_override_phrase` is False).
            - Updates sticky language if `override_persistence == "sticky"` or if
              the utterance was command-only (e.g., user just said "Language: Italian").
        """
        raw = (transcript or "").strip()
        norm_detected = detected_language.lower().strip() if detected_language else None

        match = self._pattern.match(raw)
        if match:
            lang_token = match.group("lang").lower().strip()
            target_code = self._alias_to_code.get(lang_token)
            if target_code:
                matched_phrase = match.group(0).strip()
                remainder = raw[match.end() :].strip() if self.config.strip_override_phrase else raw
                command_only = len(raw[match.end() :].strip()) == 0

                if apply_persistence and (
                    self.config.override_persistence == "sticky" or command_only
                ):
                    self._sticky_language = target_code

                result = LanguageMatch(
                    overridden=True,
                    target_language=target_code,
                    target_language_name=self.get_language_name(target_code),
                    matched_phrase=matched_phrase,
                    stripped_text=remainder,
                    detected_language=norm_detected,
                    effective_language=target_code,
                    command_only=command_only,
                )
                log_event(
                    logger,
                    "language_override_matched",
                    matched_phrase=matched_phrase,
                    target_language=target_code,
                    detected_language=norm_detected,
                    stripped_preview=remainder[:120],
                    command_only=command_only,
                    sticky_after=self._sticky_language or "auto",
                )
                return result

        effective = self._sticky_language or norm_detected or self.config.fallback_language
        result = LanguageMatch(
            overridden=False,
            target_language=None,
            target_language_name=self.get_language_name(effective),
            matched_phrase="",
            stripped_text=raw,
            detected_language=norm_detected,
            effective_language=effective,
            command_only=False,
        )
        log_event(
            logger,
            "language_auto_routed",
            level=logging.INFO,
            detected_language=norm_detected,
            sticky_language=self._sticky_language or "auto",
            effective_language=effective,
            effective_name=result.target_language_name,
        )
        return result
