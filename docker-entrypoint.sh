#!/usr/bin/env sh
set -eu

# Auto-detect GGML whisper.cpp model if FLOW_WHISPER_CPP_MODEL is unset
if [ -z "${FLOW_WHISPER_CPP_MODEL:-}" ]; then
    for model_file in /app/models/ggml-*.bin; do
        if [ -f "$model_file" ]; then
            FLOW_WHISPER_CPP_MODEL="$model_file"
            export FLOW_WHISPER_CPP_MODEL
            break
        fi
    done
fi

# Initialize config.json from config.example.json if missing
if [ ! -f /app/config.json ] && [ -f /app/config.example.json ]; then
    cp /app/config.example.json /app/config.json
    python3 - <<'PY'
import json
import os
from pathlib import Path

cfg_path = Path("/app/config.json")
data = json.loads(cfg_path.read_text(encoding="utf-8"))

if os.getenv("FLOW_STT_ENGINE"):
    data.setdefault("stt", {})["engine"] = os.environ["FLOW_STT_ENGINE"]
if os.getenv("FLOW_WHISPER_CPP_MODEL"):
    data.setdefault("stt", {})["whisper_cpp_model"] = os.environ["FLOW_WHISPER_CPP_MODEL"]
if os.getenv("FLOW_OLLAMA_URL"):
    data.setdefault("ollama", {})["base_url"] = os.environ["FLOW_OLLAMA_URL"]
if os.getenv("FLOW_SHOW_PILL"):
    data.setdefault("ui", {})["show_floating_pill"] = os.environ["FLOW_SHOW_PILL"].lower() in ("1", "true", "yes")

cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY
fi

exec python3 /app/app.py "$@"
