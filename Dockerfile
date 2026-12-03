# ==============================================================================
# Stage 1: Build whisper.cpp (static whisper-cli) and optionally fetch GGML model
# ==============================================================================
FROM debian:bookworm-slim AS whisper-builder

ARG WHISPER_MODEL=tiny

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        cmake \
        git \
        curl \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN git clone --depth 1 https://github.com/ggml-org/whisper.cpp.git

WORKDIR /src/whisper.cpp
RUN cmake -B build \
        -DCMAKE_BUILD_TYPE=Release \
        -DGGML_NATIVE=OFF \
        -DBUILD_SHARED_LIBS=OFF \
        -DWHISPER_BUILD_TESTS=OFF \
        -DWHISPER_BUILD_EXAMPLES=ON \
    && cmake --build build --target whisper-cli -j"$(nproc)"

RUN mkdir -p /models \
    && if [ "$WHISPER_MODEL" != "none" ] && [ -n "$WHISPER_MODEL" ]; then \
        curl -fsSL -o "/models/ggml-${WHISPER_MODEL}.bin" \
            "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-${WHISPER_MODEL}.bin"; \
    fi

# ==============================================================================
# Stage 2: Minimal Python 3.12 runtime with Tkinter, audio, X11, and whisper-cli
# ==============================================================================
FROM python:3.12-slim-bookworm AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3-tk \
        sox \
        libsox-fmt-all \
        pulseaudio-utils \
        alsa-utils \
        xclip \
        xdotool \
        libgomp1 \
        ca-certificates \
        libx11-6 \
        libxext6 \
    && rm -rf /var/lib/apt/lists/*

# Install pynput + X11 deps without evdev (avoids needing kernel headers/gcc in slim runtime)
RUN pip install --no-cache-dir --no-deps pynput python-xlib six

COPY --from=whisper-builder /src/whisper.cpp/build/bin/whisper-cli /usr/local/bin/whisper-cli
COPY --from=whisper-builder /models /app/models

WORKDIR /app

COPY \
    __init__.py \
    app.py \
    audio_recorder.py \
    config.py \
    history_store.py \
    hotkey_fn.py \
    injector.py \
    language_router.py \
    logger.py \
    ollama_cleaner.py \
    transcriber.py \
    ui_app.py \
    config.example.json \
    /app/

COPY docker-entrypoint.sh /app/docker-entrypoint.sh

RUN mkdir -p /app/data /app/logs /root/.cache \
    && ln -sfn /app/models /root/.cache/whisper.cpp \
    && chmod +x /app/docker-entrypoint.sh /app/app.py

ENV PYTHONUNBUFFERED=1 \
    FLOW_STT_ENGINE=whisper_cpp \
    FLOW_OLLAMA_URL=http://host.docker.internal:11434 \
    FLOW_SHOW_PILL=true

ENTRYPOINT ["/app/docker-entrypoint.sh"]
