PYTHON ?= python3
VENV ?= .venv
VENV_PYTHON := $(VENV)/bin/python3
VENV_PIP := $(VENV)/bin/pip
OLLAMA_MODEL ?= llama3.2:3b

.PHONY: help setup install brew-deps venv config ollama-model check test run headless clean

help:
	@echo "Flow Dictation for macOS — Available targets:"
	@echo "  make setup      Install Homebrew deps, create .venv, install mlx-whisper, init config, pull Ollama model"
	@echo "  make install    Alias for make setup"
	@echo "  make check      Run environment & permissions diagnostics (./run.sh --check-env)"
	@echo "  make test       Run internal self-tests (./run.sh --selftest)"
	@echo "  make run        Launch Flow Dictation (GUI if Tkinter available, else headless)"
	@echo "  make headless   Launch Flow Dictation in terminal CLI mode"
	@echo "  make clean      Remove Python cache directories"

install: setup

setup: brew-deps venv config ollama-model
	@echo ""
	@echo "Setup complete! Next steps:"
	@echo "  1. Ensure macOS permissions are granted (Microphone, Accessibility, Input Monitoring)."
	@echo "  2. Run 'make check' to verify your environment."
	@echo "  3. Run 'make run' to start Flow Dictation."

brew-deps:
	@command -v brew >/dev/null 2>&1 || { echo "Error: Homebrew is required (https://brew.sh)."; exit 1; }
	@echo "==> Installing Homebrew dependencies (sox, ffmpeg, ollama)..."
	@brew list sox >/dev/null 2>&1 || brew install sox
	@brew list ffmpeg >/dev/null 2>&1 || brew install ffmpeg
	@brew list ollama >/dev/null 2>&1 || brew install --cask ollama-app || brew install ollama
	@PY_VER=$$($(PYTHON) -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"); \
	if ! $(PYTHON) -c "import tkinter" >/dev/null 2>&1; then \
		echo "==> Installing python-tk@$$PY_VER for Tkinter UI support..."; \
		brew install "python-tk@$$PY_VER" || echo "Warning: Could not install python-tk@$$PY_VER automatically; headless mode will still work."; \
	else \
		echo "==> Tkinter already available for Python $$PY_VER."; \
	fi

venv:
	@if [ ! -d "$(VENV)" ]; then \
		echo "==> Creating virtual environment in $(VENV)..."; \
		$(PYTHON) -m venv "$(VENV)"; \
	else \
		echo "==> Using existing virtual environment in $(VENV)."; \
	fi
	@echo "==> Upgrading pip and installing mlx-whisper..."
	@$(VENV_PYTHON) -m pip install --upgrade pip
	@$(VENV_PIP) install mlx-whisper

config:
	@mkdir -p data logs
	@if [ ! -f config.json ]; then \
		cp config.example.json config.json; \
		echo "==> Created config.json from config.example.json."; \
	else \
		echo "==> Preserving existing config.json."; \
	fi
	@touch data/history.jsonl
	@chmod +x run.sh app.py

ollama-model:
	@if command -v ollama >/dev/null 2>&1; then \
		echo "==> Pulling Ollama model $(OLLAMA_MODEL)..."; \
		ollama pull "$(OLLAMA_MODEL)" || echo "Warning: Could not pull $(OLLAMA_MODEL). Start Ollama first (open Ollama.app or run 'ollama serve') and run: ollama pull $(OLLAMA_MODEL)"; \
	else \
		echo "Warning: 'ollama' CLI not found on PATH. Install Ollama and run: ollama pull $(OLLAMA_MODEL)"; \
	fi

check:
	./run.sh --check-env

test:
	./run.sh --selftest

run:
	./run.sh

headless:
	./run.sh --headless

clean:
	rm -rf __pycache__ .pytest_cache
