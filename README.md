# Flow Dictation for macOS

A modular, privacy-first, local macOS voice-to-text dictation utility inspired by **Wispr Flow**.

- **Zero audio retention:** Temporary 16 kHz mono WAV files are deleted immediately after transcription completes.
- **100% local AI pipeline:** Local Whisper (`mlx-whisper` or `whisper.cpp`) + local **Ollama** cleanup.
- **Native macOS `Fn` / Globe gestures:** Press-and-Hold to dictate, Double-Tap for hands-free mode, plus configurable fallback hotkeys.
- **Multi-language + spoken key-phrase override:** Say `"Language: Italian. ..."` at the start of an utterance to strip the trigger phrase and force transcription + cleanup in that language.
- **Wispr Flow–inspired UI:** Floating always-on-top status pill + searchable text-only History window (with headless CLI fallback).
- **Verbose IDE-ready diagnostics:** Structured millisecond logs in `logs/dictation_debug.log`.

---

## Project Layout

```text
flow_dictation_mac/
├── app.py                  # Main orchestrator + --check-env / --selftest CLI
├── config.py               # Typed configuration dataclasses + JSON loader
├── config.json             # Your local config (preserved by bootstrapper)
├── config.example.json     # Reference template
├── logger.py               # Rotating structured diagnostic logger
├── hotkey_fn.py            # Quartz CGEventTap Fn/Globe listener + state machine
├── audio_recorder.py       # Ephemeral 16 kHz WAV capture + RMS check + safe deletion
├── language_router.py      # Multi-language routing + spoken key-phrase override parser
├── transcriber.py          # mlx-whisper / whisper.cpp / whisper CLI runner
├── ollama_cleaner.py       # Context-aware Ollama text cleanup + graceful fallback
├── history_store.py        # Text-only JSONL history store (data/history.jsonl)
├── injector.py             # Active macOS app context + clipboard-preserving Cmd+V paste
├── ui_app.py               # Floating status pill + History window + CLI fallback
├── run.sh                  # Convenience launcher
├── data/                   # Text-only history.jsonl (never contains audio)
└── logs/                   # Rotating dictation_debug.log