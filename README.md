# Flow Dictation

A modular, privacy-first, local voice-to-text dictation utility inspired by **Wispr Flow** — available natively on **macOS** and **Linux**, or containerized via **Docker** for **Linux**, **macOS (XQuartz + PulseAudio)**, and **Windows PC (WSL2/WSLg)**.

- **Zero audio retention:** Temporary 16 kHz mono WAV files are deleted immediately after transcription completes.
- **100% local AI pipeline:** Local Whisper (`mlx-whisper` on Apple Silicon, `whisper.cpp` in Docker/Linux/Intel, or `whisper` CLI) + local **Ollama** text cleanup (`llama3.2:3b` by default, with automatic raw-text fallback if Ollama is unavailable).
- **Native `Fn` / Globe & cross-platform hotkeys:** Press-and-Hold to dictate, Double-Tap for hands-free mode, plus configurable fallback hotkeys (`right_option`) and X11 hotkey support via `pynput`.
- **Multi-language + spoken key-phrase override:** Say `"Language: Italian. ..."` (or `"Switch to Spanish, ..."`) at the start of an utterance to strip the trigger phrase and force transcription + cleanup in that language.
- **Enhanced Companion UI & Floating Status Pill:**
  - **Floating Overlay Pill** (`ui.show_floating_pill` / `FLOW_SHOW_PILL=true`): Always-on-top HUD showing live animated pipeline states (`Idle`, `Listening (Hold)`, `Listening (Hands-Free)`, `Transcribing`, `Cleaning`, `Pasted`, `Error`), active/detected language badge, target app name, and a History toggle.
  - **Companion History Window:** Search and filter text-only past dictations, inspect **Raw vs. Cleaned** output side-by-side, one-click Copy Cleaned / Copy Raw, Delete / Clear History, manual Record/Stop toggle, and language lock selector — with automatic headless CLI fallback when no display is available.
- **Verbose diagnostics:** Structured millisecond logs in `logs/dictation_debug.log`.

---

## Cross-Platform Support

| Platform | Recommended Mode | STT Engine | Audio & Display |
| :--- | :--- | :--- | :--- |
| **macOS (Apple Silicon)** | Native (`make setup && make run`) | `mlx-whisper` | CoreAudio (`sox`/`ffmpeg`) + native Tkinter |
| **macOS (Docker)** | `make docker-run` | `whisper.cpp` (`whisper-cli`) | XQuartz + PulseAudio TCP |
| **Linux (Native / Docker)** | `make docker-run` or native | `whisper.cpp` (`whisper-cli`) | X11 (`/tmp/.X11-unix`) + PulseAudio / PipeWire |
| **Windows PC (WSL2/WSLg)** | `make docker-run` or `docker compose` | `whisper.cpp` (`whisper-cli`) | WSLg (`/mnt/wslg/.X11-unix` + `PulseServer`) |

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

## Docker Setup & Usage (Linux, macOS, Windows WSL2/WSLg)

Flow Dictation includes a multi-stage `Dockerfile` (`debian:bookworm-slim` builder for static `whisper-cli` + `python:3.12-slim-bookworm` runtime) and `docker-compose.yml`. By default it bundles the `ggml-tiny.bin` (~75 MB) model for out-of-the-box offline transcription.

### 1. Build & Verify

```bash
make docker-build     # Build image with WHISPER_MODEL=tiny (set WHISPER_MODEL=base or WHISPER_MODEL=none to customize)
make docker-check     # Run --check-env inside the container
make docker-test      # Run --selftest inside the container
```

### 2. Run (`make docker-run` / `make docker-headless`)

`make docker-run` automatically detects your OS and wires up X11 + PulseAudio sockets:

```bash
make docker-run       # GUI + floating status pill
make docker-headless  # Terminal CLI mode (--headless)
```

Or use Docker Compose directly (`docker compose up`):

- **Linux (X11 + PulseAudio / PipeWire):**
  1. Allow local Docker X11 access: `xhost +local:docker`
  2. Uncomment the Linux X11 and PulseAudio socket mounts in `docker-compose.yml` (or use `make docker-run`), and set:
     ```bash
     export DISPLAY=:0
     export PULSE_SERVER=unix:/run/user/$(id -u)/pulse/native
     ```
- **macOS (XQuartz + PulseAudio over TCP):**
  1. Install XQuartz and PulseAudio (`brew install --cask xquartz && brew install pulseaudio`).
  2. In XQuartz Preferences → Security, enable **"Allow connections from network clients"**, then run:
     ```bash
     xhost +127.0.0.1
     pulseaudio --load="module-native-protocol-tcp auth-ip-acl=127.0.0.1;172.16.0.0/12" --exit-idle-time=-1
     ```
  3. Run `make docker-run` (defaults to `DISPLAY=host.docker.internal:0` and `PULSE_SERVER=tcp:host.docker.internal:4713`).
- **Windows PC (WSL2 / WSLg):**
  1. Run inside your WSL2 distro with Docker Desktop (WSL2 backend).
  2. Uncomment the WSLg mounts in `docker-compose.yml` (or use `make docker-run`):
     ```bash
     export DISPLAY=:0
     export PULSE_SERVER=unix:/mnt/wslg/PulseServer
     ```

### 3. Ollama Host Networking

The container connects to Ollama running on your host machine via `http://host.docker.internal:11434` (`FLOW_OLLAMA_URL`, with `host.docker.internal:host-gateway` configured in `docker-compose.yml` and `Makefile`). Make sure Ollama on the host is listening on `0.0.0.0:11434` (e.g. `OLLAMA_HOST=0.0.0.0 ollama serve`) if running from Linux/WSL2.

### 4. Custom Models

To use a different GGML model without rebuilding, place `ggml-*.bin` in `./models/` and mount `- ./models:/app/models` in `docker-compose.yml`. `docker-entrypoint.sh` auto-detects `/app/models/ggml-*.bin` and exports `FLOW_WHISPER_CPP_MODEL`.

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
├── Dockerfile              # Multi-stage build (whisper.cpp builder + slim Python 3.12 runtime)
├── docker-compose.yml      # Cross-platform Compose service with X11/PulseAudio & Ollama host networking
├── docker-entrypoint.sh    # Auto-detects GGML model, initializes config.json, launches app.py
├── .dockerignore           # Excludes .git, .venv, caches, logs, data, and local config.json
├── Makefile                # Native macOS & Docker setup, check, test, and run targets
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
├── ui_app.py               # Floating status pill + History & Controls window + CLI fallback
├── run.sh                  # Convenience launcher (auto-detects .venv)
├── data/                   # Text-only history.jsonl (never contains audio)
└── logs/                   # Rotating dictation_debug.log
```
