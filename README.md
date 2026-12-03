# Flow Dictation for macOS

A modular, privacy-first, local macOS voice-to-text dictation utility inspired by **Wispr Flow**.

- **Zero audio retention:** Temporary 16 kHz mono WAV files are deleted immediately after transcription completes.
- **100% local AI pipeline:** Local Whisper (`mlx-whisper` or `whisper.cpp`) + local **Ollama** text cleanup (`llama3.2:3b` by default, with automatic raw-text fallback if Ollama is unavailable).
- **Native macOS `Fn` / Globe gestures:** Press-and-Hold to dictate, Double-Tap for hands-free mode, plus configurable fallback hotkeys (`right_option`).
- **Multi-language + spoken key-phrase override:** Say `"Language: Italian. ..."` (or `"Switch to Spanish, ..."`) at the start of an utterance to strip the trigger phrase and force transcription + cleanup in that language.
- **History UI & Headless CLI:** Searchable text-only History window via Tkinter (with automatic headless CLI fallback).
- **Verbose diagnostics:** Structured millisecond logs in `logs/dictation_debug.log`.

---

## Prerequisites (macOS)

- **macOS** (Apple Silicon recommended for `mlx-whisper`; Intel Macs can use `whisper-cpp` or `whisper` CLI)
- **Homebrew** ([brew.sh](https://brew.sh))
- **Python 3.10+**

---

## Quick Setup (Automated via `Makefile`)

Run the automated setup from the project root:

```bash
make setup
```

This will:
1. Install Homebrew dependencies (`sox`, `ffmpeg`, `ollama`, and `python-tk@<version>` if Tkinter is missing).
2. Create a Python virtual environment in `.venv` and install `mlx-whisper`.
3. Create `config.json` from `config.example.json` (if not already present) and initialize `data/` and `logs/`.
4. Pull the default Ollama cleanup model (`llama3.2:3b`).

Then verify your environment and launch:

```bash
make check   # Runs ./run.sh --check-env
make test    # Runs ./run.sh --selftest
make run     # Launches Flow Dictation
```

Other `Makefile` targets:
- `make headless` — Launch in terminal CLI mode (`./run.sh --headless`)
- `make clean` — Remove Python cache directories

---

## Manual Setup (macOS)

If you prefer to install dependencies step by step:

1. **Install audio & UI dependencies via Homebrew:**
   ```bash
   brew install sox ffmpeg
   brew install python-tk@3.15   # Match your Python major.minor version (e.g. 3.12, 3.13, 3.15)
   ```

2. **Create a virtual environment and install `mlx-whisper`:**
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install --upgrade pip
   pip install mlx-whisper
   ```
   *(Alternative STT backend if not using Apple Silicon / `mlx-whisper`: `brew install whisper-cpp` and configure `stt.whisper_cpp_model` in `config.json`.)*

3. **Install and start Ollama (optional, for AI punctuation & cleanup):**
   ```bash
   brew install --cask ollama-app
   ollama pull llama3.2:3b
   ```
   Make sure the Ollama app is open (or `ollama serve` is running) before starting dictation.

4. **Initialize configuration:**
   ```bash
   cp config.example.json config.json
   ```

5. **Verify and run:**
   ```bash
   ./run.sh --check-env
   ./run.sh --selftest
   ./run.sh
   ```
   *(Note: `run.sh` automatically uses `.venv/bin/python3` when `.venv` exists.)*

---

## macOS Permissions

Because Flow Dictation listens for global `Fn` key events, records audio, and pastes text into the active app, macOS requires permissions for the terminal/IDE/app running `./run.sh`:

1. **Microphone:** `System Settings → Privacy & Security → Microphone`
2. **Accessibility:** `System Settings → Privacy & Security → Accessibility` (required for `Cmd+V` paste injection)
3. **Input Monitoring:** `System Settings → Privacy & Security → Input Monitoring` (required for the Quartz `CGEventTap` `Fn`/Globe listener)

Run `./run.sh --check-env` at any time to verify permission status.

---

## Usage & Controls

- **Press & Hold `Fn` (Globe):** Dictate while holding; release to transcribe, clean, and paste at the cursor.
- **Double-Tap `Fn` (Globe):** Toggle hands-free recording ON; press `Fn` again to stop and paste.
- **Fallback Hotkey (`right_option`):** Configurable in `config.json` under `hotkey.fallback_hotkey`.
- **Spoken Language Override:** Start an utterance with `"Language: Italian. ..."` or `"Switch to Spanish, ..."` to override the language for that utterance (or say just `"Language: German"` to set it).
- **CLI Flags:**
  - `./run.sh --check-env` — Inspect permissions, audio backends, STT backends, Ollama reachability, and Tkinter availability.
  - `./run.sh --selftest` — Run internal unit/integration self-tests.
  - `./run.sh --headless` — Run without the GUI window.

---

## Configuration

Local settings live in `config.json` (git-ignored; `config.example.json` is the template):
- `ollama.model`: Default is `"llama3.2:3b"`.
- `stt.engine`: `"auto"` (prefers `mlx-whisper`, then `whisper.cpp`, then `whisper` CLI).
- `ui.show_floating_pill`: Set to `false` by default (can be set to `true` if you want an always-on-top status pill).
- `hotkey`: Customize `hold_threshold_ms`, `double_tap_window_ms`, `fallback_hotkey`, etc.

---

## Project Layout

```text
flow-dictation-mac/
├── Makefile                # Automated macOS setup, check, test, and run targets
├── app.py                  # Main orchestrator + --check-env / --selftest CLI
├── config.py               # Typed configuration dataclasses + JSON loader
├── config.json             # Your local config (git-ignored)
├── config.example.json     # Reference template
├── logger.py               # Rotating structured diagnostic logger
├── hotkey_fn.py            # Quartz CGEventTap Fn/Globe listener + state machine
├── audio_recorder.py       # Ephemeral 16 kHz WAV capture + RMS check + safe deletion
├── language_router.py      # Multi-language routing + spoken key-phrase override parser
├── transcriber.py          # mlx-whisper / whisper.cpp / whisper CLI runner
├── ollama_cleaner.py       # Context-aware Ollama text cleanup + graceful fallback
├── history_store.py        # Text-only JSONL history store (data/history.jsonl)
├── injector.py             # Active macOS app context + clipboard-preserving Cmd+V paste
├── ui_app.py               # History & Controls window + CLI fallback
├── run.sh                  # Convenience launcher (auto-detects .venv)
├── data/                   # Text-only history.jsonl (never contains audio)
└── logs/                   # Rotating dictation_debug.log
```
