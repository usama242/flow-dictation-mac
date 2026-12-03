"""
config.py
=========

Strongly typed configuration loader, validator, and serializer for Flow Dictation.
Uses only Python standard library dataclasses and JSON.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class HotkeyConfig:
    """Configuration for Fn/Globe gesture detection and fallback hotkeys."""

    enable_fn_listener: bool = True
    fn_keycodes: list[int] = field(default_factory=lambda: [63, 179])
    hold_threshold_ms: int = 230
    double_tap_window_ms: int = 400
    fallback_hotkey: str = "right_option"
    fallback_mode: str = "toggle"  # "toggle" | "hold"
    ignore_when_other_modifiers_held: bool = True


@dataclass
class AudioConfig:
    """Configuration for temporary 16 kHz mono WAV microphone capture."""

    backend: str = "auto"  # "auto" | "sox" | "ffmpeg" | "sounddevice"
    sample_rate: int = 16000
    channels: int = 1
    avfoundation_device_index: str = "0"
    min_duration_sec: float = 0.25
    max_duration_sec: float = 180.0
    silence_threshold_dbfs: float = -52.0
    temp_dir: str = ""


@dataclass
class LanguageConfig:
    """Configuration for multi-language detection and spoken key-phrase overrides."""

    default_mode: str = "auto"  # "auto" or an explicit ISO-639-1 code like "en", "it"
    fallback_language: str = "en"
    supported_languages: dict[str, list[str]] = field(
        default_factory=lambda: {
            "en": ["english", "inglese", "inglés", "anglais", "englisch"],
            "it": ["italian", "italiano", "italien", "italienisch"],
            "es": ["spanish", "español", "espanol", "spagnolo", "espagnol", "spanisch"],
            "fr": ["french", "français", "francais", "francese", "französisch"],
            "de": ["german", "deutsch", "tedesco", "allemand", "alemán"],
            "hi": ["hindi", "हिन्दी", "हिंदी"],
            "pt": ["portuguese", "português", "portugues", "portoghese"],
            "nl": ["dutch", "nederlands", "olandese"],
            "ja": ["japanese", "日本語", "giapponese"],
        }
    )
    override_prefixes: list[str] = field(
        default_factory=lambda: [
            "language",
            "lingua",
            "idioma",
            "langue",
            "sprache",
            "switch language to",
            "switch to",
            "dictate in",
        ]
    )
    strip_override_phrase: bool = True
    override_persistence: str = "per_utterance"  # "per_utterance" | "sticky"
    retranscribe_on_override: bool = True


@dataclass
class STTConfig:
    """Configuration for local speech-to-text engines (mlx-whisper / whisper.cpp / whisper)."""

    engine: str = "auto"  # "auto" | "mlx_whisper" | "whisper_cpp" | "whisper_cli" | "mock"
    mlx_model: str = "mlx-community/whisper-large-v3-turbo"
    mlx_cli_path: str = ""
    whisper_cpp_binary: str = ""
    whisper_cpp_model: str = ""
    whisper_cli_path: str = ""
    whisper_cli_model: str = "base"
    timeout_sec: int = 90
    extra_args: list[str] = field(default_factory=list)


@dataclass
class OllamaConfig:
    """Configuration for local Ollama transcript cleanup."""

    enabled: bool = True
    base_url: str = "http://localhost:11434"
    model: str = "qwen2.5:7b"
    timeout_sec: int = 20
    temperature: float = 0.1
    custom_vocabulary: list[str] = field(
        default_factory=lambda: [
            "Kubernetes",
            "Terraform",
            "Ansible",
            "Docker",
            "Ollama",
            "Wispr Flow",
            "macOS",
            "TypeScript",
            "Next.js",
            "PostgreSQL",
        ]
    )


@dataclass
class InjectorConfig:
    """Configuration for active cursor text injection and clipboard restoration."""

    paste_method: str = "auto"  # "auto" | "quartz" | "applescript"
    preserve_clipboard: bool = True
    clipboard_restore_delay_ms: int = 280
    pre_paste_delay_ms: int = 60
    dry_run_no_paste: bool = False


@dataclass
class UIConfig:
    """Configuration for the floating status pill and history companion window."""

    enabled: bool = True
    show_floating_pill: bool = False
    open_history_on_start: bool = True
    pill_opacity: float = 0.94
    pill_bottom_offset_px: int = 56


@dataclass
class HistoryConfig:
    """Configuration for text-only dictation history storage."""

    file_path: str = "data/history.jsonl"
    max_entries: int = 2000


@dataclass
class LoggingConfig:
    """Configuration for structured file and console diagnostic logging."""

    log_dir: str = "logs"
    log_filename: str = "dictation_debug.log"
    level: str = "DEBUG"
    console_enabled: bool = True
    max_bytes: int = 5 * 1024 * 1024
    backup_count: int = 5


@dataclass
class AppConfig:
    """Top-level configuration container."""

    hotkey: HotkeyConfig = field(default_factory=HotkeyConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    language: LanguageConfig = field(default_factory=LanguageConfig)
    stt: STTConfig = field(default_factory=STTConfig)
    ollama: OllamaConfig = field(default_factory=OllamaConfig)
    injector: InjectorConfig = field(default_factory=InjectorConfig)
    ui: UIConfig = field(default_factory=UIConfig)
    history: HistoryConfig = field(default_factory=HistoryConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)


def _merge_dataclass(cls: type, data: dict[str, Any] | None) -> Any:
    """Instantiate a dataclass while ignoring unknown keys and preserving defaults."""
    default_obj = cls()
    if not isinstance(data, dict):
        return default_obj
    valid_fields = set(default_obj.__dataclass_fields__.keys())
    filtered = {k: v for k, v in data.items() if k in valid_fields}
    return cls(**filtered)


def load_config(config_path: Path | None = None, project_root: Path | None = None) -> tuple[AppConfig, Path]:
    """
    Load configuration from JSON, falling back cleanly to defaults if missing.

    Returns:
        (AppConfig, resolved_config_path)
    """
    root = project_root or Path(__file__).resolve().parent
    resolved = config_path or (root / "config.json")

    if not resolved.exists():
        example_path = root / "config.example.json"
        if example_path.exists():
            raw = json.loads(example_path.read_text(encoding="utf-8"))
        else:
            raw = {}
    else:
        raw = json.loads(resolved.read_text(encoding="utf-8"))

    cfg = AppConfig(
        hotkey=_merge_dataclass(HotkeyConfig, raw.get("hotkey")),
        audio=_merge_dataclass(AudioConfig, raw.get("audio")),
        language=_merge_dataclass(LanguageConfig, raw.get("language")),
        stt=_merge_dataclass(STTConfig, raw.get("stt")),
        ollama=_merge_dataclass(OllamaConfig, raw.get("ollama")),
        injector=_merge_dataclass(InjectorConfig, raw.get("injector")),
        ui=_merge_dataclass(UIConfig, raw.get("ui")),
        history=_merge_dataclass(HistoryConfig, raw.get("history")),
        logging=_merge_dataclass(LoggingConfig, raw.get("logging")),
    )

    # Environment variable overrides (useful for containerized / Linux runs)
    ollama_url = os.environ.get("FLOW_OLLAMA_URL") or os.environ.get("OLLAMA_HOST")
    if ollama_url:
        ollama_url = ollama_url.strip()
        if ollama_url and not ollama_url.startswith(("http://", "https://")):
            ollama_url = f"http://{ollama_url}"
        cfg.ollama.base_url = ollama_url.rstrip("/")

    if stt_engine := os.environ.get("FLOW_STT_ENGINE"):
        cfg.stt.engine = stt_engine.strip()

    if whisper_cpp_model := os.environ.get("FLOW_WHISPER_CPP_MODEL"):
        cfg.stt.whisper_cpp_model = whisper_cpp_model.strip()

    if (show_pill := os.environ.get("FLOW_SHOW_PILL")) is not None:
        val = show_pill.strip().lower()
        if val in ("1", "true", "yes", "on"):
            cfg.ui.show_floating_pill = True
        elif val in ("0", "false", "no", "off"):
            cfg.ui.show_floating_pill = False

    if (dry_run := os.environ.get("FLOW_DRY_RUN_NO_PASTE")) is not None:
        val = dry_run.strip().lower()
        if val in ("1", "true", "yes", "on"):
            cfg.injector.dry_run_no_paste = True
        elif val in ("0", "false", "no", "off"):
            cfg.injector.dry_run_no_paste = False

    # Defensive clamping for timing thresholds
    cfg.hotkey.hold_threshold_ms = max(80, min(1500, int(cfg.hotkey.hold_threshold_ms)))
    cfg.hotkey.double_tap_window_ms = max(180, min(1000, int(cfg.hotkey.double_tap_window_ms)))
    cfg.audio.sample_rate = max(8000, int(cfg.audio.sample_rate))
    cfg.audio.channels = 1
    cfg.ollama.timeout_sec = max(2, int(cfg.ollama.timeout_sec))
    cfg.stt.timeout_sec = max(5, int(cfg.stt.timeout_sec))
    return cfg, resolved


def config_to_dict(cfg: AppConfig) -> dict[str, Any]:
    """Serialize AppConfig into a JSON-compatible dictionary."""
    return asdict(cfg)


def resolve_project_path(project_root: Path, configured_path: str) -> Path:
    """Resolve a path that may be relative to project_root or absolute."""
    p = Path(configured_path).expanduser()
    if p.is_absolute():
        return p
    return (project_root / p).resolve()
