PYTHON ?= python3
VENV ?= .venv
VENV_PYTHON := $(VENV)/bin/python3
VENV_PIP := $(VENV)/bin/pip
OLLAMA_MODEL ?= llama3.2:3b
DOCKER_IMAGE ?= flow-dictation:latest
WHISPER_MODEL ?= tiny

.PHONY: help setup install brew-deps venv config ollama-model check test run headless clean \
        docker-build docker-check docker-test docker-run docker-headless

help:
	@echo "Flow Dictation — Available targets:"
	@echo "  make setup           Install Homebrew deps, create .venv, install mlx-whisper, init config, pull Ollama model"
	@echo "  make install         Alias for make setup"
	@echo "  make check           Run environment & permissions diagnostics (./run.sh --check-env)"
	@echo "  make test            Run internal self-tests (./run.sh --selftest)"
	@echo "  make run             Launch Flow Dictation (GUI if Tkinter available, else headless)"
	@echo "  make headless        Launch Flow Dictation in terminal CLI mode"
	@echo "  make clean           Remove Python cache directories"
	@echo ""
	@echo "Docker targets (Linux, macOS XQuartz, Windows WSL2/WSLg):"
	@echo "  make docker-build    Build multi-stage Docker image (WHISPER_MODEL=$(WHISPER_MODEL))"
	@echo "  make docker-check    Run --check-env inside the container"
	@echo "  make docker-test     Run --selftest inside the container"
	@echo "  make docker-run      Run containerized GUI + floating pill (auto-detects X11/PulseAudio)"
	@echo "  make docker-headless Run containerized Flow Dictation in headless CLI mode"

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

docker-build:
	docker build --build-arg WHISPER_MODEL="$(WHISPER_MODEL)" -t "$(DOCKER_IMAGE)" .

docker-check:
	@mkdir -p data logs
	docker run --rm \
		--add-host=host.docker.internal:host-gateway \
		-v "$(CURDIR)/data:/app/data" \
		-v "$(CURDIR)/logs:/app/logs" \
		"$(DOCKER_IMAGE)" --check-env

docker-test:
	@mkdir -p data logs
	docker run --rm \
		--add-host=host.docker.internal:host-gateway \
		-v "$(CURDIR)/data:/app/data" \
		-v "$(CURDIR)/logs:/app/logs" \
		"$(DOCKER_IMAGE)" --selftest

docker-run:
	@mkdir -p data logs
	@OS=$$(uname -s); \
	if [ "$$OS" = "Darwin" ]; then \
		if [ -d /Applications/Utilities/XQuartz.app ]; then \
			defaults write org.xquartz.X11 nolisten_tcp -boolean false 2>/dev/null || true; \
			pgrep -x Xquartz >/dev/null 2>&1 || { open -a XQuartz; sleep 2; }; \
			DISPLAY=:0 /opt/X11/bin/xhost +localhost >/dev/null 2>&1 || true; \
		fi; \
		if command -v pulseaudio >/dev/null 2>&1; then \
			pgrep -x pulseaudio >/dev/null 2>&1 || pulseaudio --load="module-native-protocol-tcp auth-anonymous=1" --exit-idle-time=-1 --daemon 2>/dev/null || true; \
		fi; \
		DISP="$${DISPLAY:-host.docker.internal:0}"; \
		PULSE="$${PULSE_SERVER:-tcp:host.docker.internal:4713}"; \
		docker run --rm -it \
			--add-host=host.docker.internal:host-gateway \
			-e DISPLAY="$$DISP" \
			-e PULSE_SERVER="$$PULSE" \
			-v "$(CURDIR)/data:/app/data" \
			-v "$(CURDIR)/logs:/app/logs" \
			"$(DOCKER_IMAGE)"; \
	else \
		DISP="$${DISPLAY:-:0}"; \
		PULSE="$${PULSE_SERVER:-unix:/run/user/$$(id -u)/pulse/native}"; \
		EXTRA_VOLS=""; \
		[ -d /tmp/.X11-unix ] && EXTRA_VOLS="$$EXTRA_VOLS -v /tmp/.X11-unix:/tmp/.X11-unix:rw"; \
		[ -d /mnt/wslg/.X11-unix ] && EXTRA_VOLS="$$EXTRA_VOLS -v /mnt/wslg/.X11-unix:/tmp/.X11-unix:rw"; \
		[ -S "/run/user/$$(id -u)/pulse/native" ] && EXTRA_VOLS="$$EXTRA_VOLS -v /run/user/$$(id -u)/pulse/native:/run/user/$$(id -u)/pulse/native"; \
		[ -S /mnt/wslg/PulseServer ] && EXTRA_VOLS="$$EXTRA_VOLS -v /mnt/wslg/PulseServer:/mnt/wslg/PulseServer" && PULSE="unix:/mnt/wslg/PulseServer"; \
		docker run --rm -it \
			--add-host=host.docker.internal:host-gateway \
			-e DISPLAY="$$DISP" \
			-e PULSE_SERVER="$$PULSE" \
			$$EXTRA_VOLS \
			-v "$(CURDIR)/data:/app/data" \
			-v "$(CURDIR)/logs:/app/logs" \
			"$(DOCKER_IMAGE)"; \
	fi

docker-headless:
	@mkdir -p data logs
	docker run --rm -it \
		--add-host=host.docker.internal:host-gateway \
		-e PULSE_SERVER="$${PULSE_SERVER:-tcp:host.docker.internal:4713}" \
		-v "$(CURDIR)/data:/app/data" \
		-v "$(CURDIR)/logs:/app/logs" \
		"$(DOCKER_IMAGE)" --headless
