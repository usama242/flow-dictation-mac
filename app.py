#!/usr/bin/env python3
"""
app.py
======

Main entry point and pipeline orchestrator for Flow Dictation (macOS).

CLI Modes:
    python3 app.py                 # Launch floating pill, history UI, and Fn listener
    python3 app.py --no-ui         # Run in headless terminal mode
    python3 app.py --check-env     # Run full environment, permissions, STT, and Ollama diagnostics
    python3 app.py --selftest      # Run automated unit/integration self-tests without live mic
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import platform
import shutil
import signal
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any

# Ensure local modules resolve regardless of CWD
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from audio_recorder import AudioRecorder, detect_audio_backends, safe_delete_audio
from config import AppConfig, config_to_dict, load_config, resolve_project_path
from history_store import DictationRecord, HistoryStore
from hotkey_fn import (
    FnGestureStateMachine,
    GestureAction,
    check_macos_input_permissions,
    create_hotkey_listener,
)
from injector import ActiveAppContext, TextInjector, get_active_app_context
from language_router import LanguageRouter
from logger import get_logger, log_event, log_exception_with_context, setup_logging
from ollama_cleaner import OllamaCleaner, check_ollama_health
from transcriber import LocalTranscriber, detect_stt_backends
from ui_app import BaseFlowUI, UIState, create_ui

logger = get_logger(__name__)


class DictationController:
    """Coordinates hotkeys, ephemeral audio capture, STT, language routing, Ollama, paste, and history."""

    def __init__(self, config: AppConfig, project_root: Path, log_path: Path, headless: bool = False) -> None:
        self.config = config
        self.project_root = project_root
        self.log_path = log_path
        self.headless = headless

        history_path = resolve_project_path(project_root, config.history.file_path)
        self.history_store = HistoryStore(history_path, max_entries=config.history.max_entries)
        self.recorder = AudioRecorder(config.audio)
        self.language_router = LanguageRouter(config.language)
        self.transcriber = LocalTranscriber(config.stt)
        self.cleaner = OllamaCleaner(config.ollama)
        self.injector = TextInjector(config.injector)

        self.state_machine = FnGestureStateMachine(
            hold_threshold_ms=config.hotkey.hold_threshold_ms,
            double_tap_window_ms=config.hotkey.double_tap_window_ms,
            on_action=self._handle_gesture_action,
        )
        self.hotkey_listener = create_hotkey_listener(config.hotkey, self.state_machine)

        self._pipeline_lock = threading.Lock()
        self._active_trigger_mode = "hold"
        self._active_app_ctx = ActiveAppContext()
        self._shutdown_done = False

        self.ui: BaseFlowUI = create_ui(
            config=config,
            history_store=self.history_store,
            on_manual_toggle=self.toggle_manual_recording,
            on_language_select=self._on_ui_language_select,
            on_quit=self.shutdown,
            log_path=log_path,
            headless=headless,
        )

    def start(self) -> None:
        """Start background hotkey listener and enter UI event loop."""
        self._log_startup_diagnostics()
        started = self.hotkey_listener.start()
        if not started and self.hotkey_listener.start_error:
            if platform.system() == "Darwin":
                detail = "Fn listener inactive — check Input Monitoring/Accessibility (manual Rec button still works)"
            else:
                detail = f"Hotkey listener inactive — {self.hotkey_listener.start_error}"
            self.ui.set_state(
                UIState.ERROR,
                detail=detail,
            )
        else:
            self.ui.set_state(
                UIState.IDLE,
                language_code=self.language_router.active_sticky_language or "auto",
                active_app="Ready",
            )
        self.ui.run()

    def shutdown(self) -> None:
        """Cleanly stop hotkey listener, abort active recording, and remove temp audio."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        log_event(logger, "app_shutdown_begin")
        self.hotkey_listener.stop()
        if self.recorder.is_recording:
            try:
                cap = self.recorder.stop()
                safe_delete_audio(cap.file_path)
            except Exception as exc:
                log_exception_with_context(logger, "shutdown_recorder_cleanup_error", exc)
        log_event(logger, "app_shutdown_complete")

    def toggle_manual_recording(self) -> None:
        """Triggered by UI button or CLI `r` command."""
        self.state_machine.on_fallback_toggle(source="manual_ui")

    def _on_ui_language_select(self, lang_code: str | None) -> None:
        self.language_router.set_sticky_language(lang_code)

    def _handle_gesture_action(self, action: GestureAction, meta: dict[str, Any]) -> None:
        """Dispatch Fn state machine actions off the Quartz callback thread."""
        if action in (GestureAction.START_HOLD, GestureAction.START_HANDS_FREE):
            mode = "hold" if action == GestureAction.START_HOLD else "hands_free"
            threading.Thread(
                target=self._begin_recording,
                args=(mode, meta),
                name="RecordStart",
                daemon=True,
            ).start()
        elif action in (GestureAction.STOP_HOLD, GestureAction.STOP_HANDS_FREE):
            threading.Thread(
                target=self._stop_and_process,
                args=(meta,),
                name="DictationPipe",
                daemon=True,
            ).start()

    def _begin_recording(self, mode: str, meta: dict[str, Any]) -> None:
        with self._pipeline_lock:
            if self.recorder.is_recording:
                log_event(logger, "record_start_skipped_already_active", level=logging.WARNING)
                return
            self._active_trigger_mode = mode
            self._active_app_ctx = get_active_app_context()
            try:
                self.recorder.start()
                ui_state = UIState.LISTENING_HOLD if mode == "hold" else UIState.LISTENING_HANDS_FREE
                self.ui.set_state(
                    ui_state,
                    language_code=self.language_router.active_sticky_language or "auto",
                    active_app=self._active_app_ctx.app_name,
                    detail=f"trigger={meta.get('trigger', mode)}",
                )
            except Exception as exc:
                log_exception_with_context(logger, "record_start_failed", exc, {"mode": mode})
                self.state_machine.reset()
                self.ui.set_state(UIState.ERROR, detail=str(exc)[:100])

    def _stop_and_process(self, meta: dict[str, Any]) -> None:
        temp_audio_path: Path | None = None
        with self._pipeline_lock:
            if not self.recorder.is_recording:
                log_event(logger, "record_stop_ignored_not_recording", level=logging.DEBUG)
                return

            try:
                capture = self.recorder.stop()
                temp_audio_path = capture.file_path

                # Guard against ultra-short or silent clips
                if capture.duration_sec < self.config.audio.min_duration_sec:
                    log_event(
                        logger,
                        "dictation_discarded_too_short",
                        duration_sec=capture.duration_sec,
                        min_duration_sec=self.config.audio.min_duration_sec,
                    )
                    self.ui.set_state(UIState.IDLE, detail="Too short — ignored")
                    return

                if capture.is_silent:
                    log_event(
                        logger,
                        "dictation_discarded_silent",
                        rms_dbfs=capture.rms_dbfs,
                        threshold_dbfs=self.config.audio.silence_threshold_dbfs,
                    )
                    self.ui.set_state(UIState.IDLE, detail=f"Silence detected ({capture.rms_dbfs} dBFS)")
                    return

                # Stage 1: Local STT (Pass 1)
                self.ui.set_state(
                    UIState.TRANSCRIBING,
                    language_code=self.language_router.active_sticky_language or "auto",
                    active_app=self._active_app_ctx.app_name,
                )
                language_hint = self.language_router.active_sticky_language
                stt_res = self.transcriber.transcribe(temp_audio_path, language_hint=language_hint)

                if not stt_res.text:
                    log_event(logger, "dictation_empty_transcript", engine=stt_res.engine)
                    self.ui.set_state(UIState.IDLE, detail="No speech recognized")
                    return

                # Stage 2: Spoken language key-phrase routing
                lang_match = self.language_router.parse_and_route(
                    transcript=stt_res.text,
                    detected_language=stt_res.detected_language,
                    apply_persistence=True,
                )

                # Optional Pass 2: If spoken override requested a different language than Pass 1 detected,
                # re-transcribe the same ephemeral audio file with forced target language BEFORE deleting it.
                if (
                    lang_match.overridden
                    and not lang_match.command_only
                    and self.config.language.retranscribe_on_override
                    and lang_match.target_language
                    and lang_match.target_language != (stt_res.detected_language or "").lower()
                ):
                    log_event(
                        logger,
                        "stt_retranscribe_with_override_language",
                        pass1_detected=stt_res.detected_language,
                        override_language=lang_match.target_language,
                    )
                    stt_pass2 = self.transcriber.transcribe(
                        temp_audio_path, language_hint=lang_match.target_language
                    )
                    if stt_pass2.text:
                        stt_res = stt_pass2
                        lang_match = self.language_router.parse_and_route(
                            transcript=stt_res.text,
                            detected_language=lang_match.target_language,
                            apply_persistence=False,
                        )
                        # Ensure override metadata stays preserved if pass 2 translated/dropped the English prefix
                        lang_match.overridden = True
                        lang_match.effective_language = lang_match.target_language or lang_match.effective_language
                        lang_match.target_language_name = self.language_router.get_language_name(
                            lang_match.effective_language
                        )

            except Exception as exc:
                log_exception_with_context(
                    logger,
                    "dictation_stt_pipeline_error",
                    exc,
                    {"active_app": self._active_app_ctx.app_name, "trigger_mode": self._active_trigger_mode},
                )
                self.ui.set_state(UIState.ERROR, detail=str(exc)[:100])
                return
            finally:
                # Privacy invariant: ALWAYS delete temp audio immediately after STT finishes
                if temp_audio_path is not None:
                    safe_delete_audio(temp_audio_path)

            # Command-only language switch (e.g., user only said "Language: Italian")
            if lang_match.command_only:
                self.ui.set_state(
                    UIState.IDLE,
                    language_code=lang_match.effective_language,
                    active_app=self._active_app_ctx.app_name,
                    detail=f"Language switched to {lang_match.target_language_name}",
                )
                return

            # Stage 3: Context-aware Ollama cleanup
            try:
                self.ui.set_state(
                    UIState.CLEANING,
                    language_code=lang_match.effective_language,
                    active_app=self._active_app_ctx.app_name,
                )
                clean_res = self.cleaner.clean(
                    raw_text=lang_match.stripped_text,
                    language_code=lang_match.effective_language,
                    language_name=lang_match.target_language_name,
                    active_app=self._active_app_ctx.app_name,
                    window_title=self._active_app_ctx.window_title,
                )

                # Stage 4: Persist text-only dictation history
                record = DictationRecord.create(
                    trigger_mode=self._active_trigger_mode,
                    active_app=self._active_app_ctx.app_name,
                    detected_language=stt_res.detected_language,
                    effective_language=lang_match.effective_language,
                    language_overridden=lang_match.overridden,
                    override_phrase=lang_match.matched_phrase,
                    raw_text=stt_res.text,
                    cleaned_text=clean_res.cleaned_text,
                    stt_engine=stt_res.engine,
                    stt_ms=stt_res.duration_ms,
                    ollama_model=clean_res.model,
                    ollama_ms=clean_res.duration_ms,
                    ollama_fallback=clean_res.fallback_used,
                )
                self.history_store.append(record)
                self.ui.notify_history_updated()

                # Stage 5: Inject cleaned text at active cursor
                inject_res = self.injector.inject_text(clean_res.cleaned_text)
                if inject_res.get("pasted"):
                    self.ui.set_state(
                        UIState.PASTED,
                        language_code=lang_match.effective_language,
                        active_app=self._active_app_ctx.app_name,
                        detail=f"{len(clean_res.cleaned_text)} chars",
                    )
                else:
                    self.ui.set_state(
                        UIState.IDLE,
                        language_code=lang_match.effective_language,
                        active_app=self._active_app_ctx.app_name,
                        detail=f"Saved to history (paste: {inject_res.get('reason', 'skipped')})",
                    )

                # Reset pill back to Idle after brief confirmation
                def _return_idle() -> None:
                    time.sleep(2.2)
                    if not self.recorder.is_recording:
                        self.ui.set_state(
                            UIState.IDLE,
                            language_code=self.language_router.active_sticky_language or lang_match.effective_language,
                            active_app=self._active_app_ctx.app_name,
                        )

                threading.Thread(target=_return_idle, name="IdleReset", daemon=True).start()

            except Exception as exc:
                log_exception_with_context(
                    logger,
                    "dictation_postprocess_error",
                    exc,
                    {"active_app": self._active_app_ctx.app_name},
                )
                self.ui.set_state(UIState.ERROR, detail=str(exc)[:100])

    def _log_startup_diagnostics(self) -> None:
        system = platform.system()
        platform_diag = (
            {"permissions": check_macos_input_permissions()}
            if system == "Darwin"
            else {"linux_env": _check_linux_environment()}
        )
        log_event(
            logger,
            "startup_environment",
            os_version=platform.mac_ver()[0] or platform.platform(),
            python_version=platform.python_version(),
            pid=os.getpid(),
            **platform_diag,
            audio_backends=detect_audio_backends(),
            stt_backends=detect_stt_backends(self.config.stt),
            ollama_health=check_ollama_health(self.config.ollama),
            config_summary={
                "hold_ms": self.config.hotkey.hold_threshold_ms,
                "double_tap_ms": self.config.hotkey.double_tap_window_ms,
                "fallback_hotkey": self.config.hotkey.fallback_hotkey,
                "stt_engine": self.config.stt.engine,
                "ollama_model": self.config.ollama.model,
            },
        )


def _check_linux_environment() -> dict[str, str | None]:
    """Inspect X11 display, PulseAudio server, and X11 clipboard/paste utilities on Linux."""
    return {
        "DISPLAY": os.environ.get("DISPLAY") or None,
        "PULSE_SERVER": os.environ.get("PULSE_SERVER") or None,
        "xdotool": shutil.which("xdotool"),
        "xclip": shutil.which("xclip"),
    }


def run_env_check(config: AppConfig, config_path: Path, log_path: Path) -> int:
    """Run comprehensive environment diagnostics (`--check-env`)."""
    system = platform.system()
    perms = check_macos_input_permissions() if system == "Darwin" else None
    linux_env = _check_linux_environment() if system != "Darwin" else None
    audio = detect_audio_backends()
    stt = detect_stt_backends(config.stt)
    ollama = check_ollama_health(config.ollama)

    tk_ok = False
    try:
        import tkinter  # noqa: F401

        tk_ok = True
    except Exception:
        tk_ok = False

    report = {
        "system": {
            "platform": system,
            "macos_version": platform.mac_ver()[0] or "n/a",
            "architecture": platform.machine(),
            "python_version": platform.python_version(),
            "python_executable": sys.executable,
            "config_path": str(config_path),
            "log_path": str(log_path),
        },
        "macos_permissions": perms,
        "linux_environment": linux_env,
        "audio_backends": audio,
        "stt_backends": stt,
        "ollama": ollama,
        "ui_tkinter_available": tk_ok,
        "active_config": config_to_dict(config),
    }

    log_event(
        logger,
        "env_check_executed",
        permissions=perms,
        linux_env=linux_env,
        audio=audio,
        stt=stt,
        ollama=ollama,
        tk_ok=tk_ok,
    )
    print("\n=== Flow Dictation Environment Check ===")
    print(json.dumps(report, indent=2, ensure_ascii=False))

    print("\n--- Actionable Summary ---")
    if not any(audio.values()):
        hint = "brew install sox  (or brew install ffmpeg)" if system == "Darwin" else "apt install sox pulseaudio-utils"
        print(f"[FAIL] No audio capture backend found. Run: {hint}")
    else:
        print(f"[OK]   Audio backends detected: {[k for k, v in audio.items() if v]}")

    stt_ready = bool(
        stt["mlx_whisper_python"]
        or stt["mlx_whisper_cli"]
        or (stt["whisper_cpp_binary"] and stt["whisper_cpp_model"])
        or stt["whisper_cli"]
    )
    if not stt_ready:
        print("[FAIL] No local Whisper STT backend ready. Run: pip install mlx-whisper  OR  brew install whisper-cpp")
    else:
        print("[OK]   Local Whisper STT backend available.")

    if ollama["reachable"]:
        if ollama["model_installed"]:
            print(f"[OK]   Ollama reachable and model `{config.ollama.model}` is installed.")
        else:
            print(
                f"[WARN] Ollama is reachable, but `{config.ollama.model}` is not pulled yet.\n"
                f"       Run: ollama pull {config.ollama.model}"
            )
    else:
        print(
            f"[WARN] Ollama not reachable at {config.ollama.base_url} (app will fall back to raw Whisper output).\n"
            f"       Start Ollama with: ollama serve"
        )

    if system == "Darwin":
        if perms and (perms.get("accessibility_trusted") is False or perms.get("input_monitoring_granted") is False):
            print(
                "[WARN] Grant Input Monitoring & Accessibility permissions in:\n"
                "       System Settings -> Privacy & Security -> Input Monitoring / Accessibility\n"
                "       Also set Keyboard -> 'Press Globe key to' -> 'Do Nothing' if macOS intercepts Fn."
            )
        else:
            print(f"[INFO] macOS permissions status: {perms}")
    elif linux_env is not None:
        print(
            f"[INFO] Linux X11/Audio: DISPLAY={linux_env['DISPLAY']}, "
            f"PULSE_SERVER={linux_env['PULSE_SERVER']}, "
            f"xdotool={linux_env['xdotool']}, xclip={linux_env['xclip']}"
        )

    return 0


def run_selftest(config: AppConfig, project_root: Path) -> int:
    """Run deterministic self-tests for Fn gestures, language routing, audio cleanup, and history."""
    print("\n=== Flow Dictation Self-Test ===")
    passed = 0
    failed = 0

    def _check(name: str, condition: bool, detail: str = "") -> None:
        nonlocal passed, failed
        if condition:
            passed += 1
            print(f"  [PASS] {name}")
        else:
            failed += 1
            print(f"  [FAIL] {name} — {detail}")

    # 1. Fn Gesture State Machine: Press-and-Hold
    actions: list[GestureAction] = []
    sm = FnGestureStateMachine(
        hold_threshold_ms=100,
        double_tap_window_ms=250,
        on_action=lambda a, _m: actions.append(a),
    )
    sm.on_fn_down()
    time.sleep(0.14)
    sm.on_fn_up()
    _check("Fn Press-and-Hold emits hold_start + hold_stop", actions == [GestureAction.START_HOLD, GestureAction.STOP_HOLD], str(actions))

    # 2. Fn Gesture State Machine: Accidental single tap ignored
    actions.clear()
    sm.on_fn_down()
    time.sleep(0.03)
    sm.on_fn_up()
    time.sleep(0.30)
    _check("Fn accidental single tap is ignored", actions == [], str(actions))

    # 3. Fn Gesture State Machine: Double-Tap Hands-Free start + Fn stop
    actions.clear()
    sm.on_fn_down()
    time.sleep(0.03)
    sm.on_fn_up()
    time.sleep(0.06)
    sm.on_fn_down()
    time.sleep(0.03)
    sm.on_fn_up()
    time.sleep(0.05)
    sm.on_fn_down()
    sm.on_fn_up()
    _check(
        "Fn Double-Tap toggles hands-free ON and next press stops it",
        actions == [GestureAction.START_HANDS_FREE, GestureAction.STOP_HANDS_FREE],
        str(actions),
    )

    # 4. Spoken Language Key-Phrase Override Parser
    router = LanguageRouter(config.language)
    m1 = router.parse_and_route("Language: Italian. Ciao a tutti, verifichiamo il cluster.", detected_language="en")
    _check(
        "Language override 'Language: Italian.' detected and stripped",
        m1.overridden and m1.effective_language == "it" and m1.stripped_text == "Ciao a tutti, verifichiamo il cluster.",
        str(m1),
    )

    m2 = router.parse_and_route("Uh, switch to Spanish, necesito revisar Docker.", detected_language="en")
    _check(
        "Filler + 'switch to Spanish,' detected and stripped",
        m2.overridden and m2.effective_language == "es" and m2.stripped_text == "necesito revisar Docker.",
        str(m2),
    )

    m3 = router.parse_and_route("Normal English sentence without override.", detected_language="en")
    _check(
        "Normal sentence routes via auto-detected language without override",
        (not m3.overridden) and m3.effective_language == "en" and m3.stripped_text == "Normal English sentence without override.",
        str(m3),
    )

    m4 = router.parse_and_route("Language: German", detected_language="en")
    _check(
        "Command-only 'Language: German' marks command_only=True and sets sticky lang",
        m4.overridden and m4.command_only and router.active_sticky_language == "de",
        str(m4),
    )

    # 5. Ephemeral WAV creation + safe deletion check
    with tempfile.NamedTemporaryFile(prefix="flow_selftest_", suffix=".wav", delete=False) as tf:
        tmp_wav = Path(tf.name)
    with wave.open(str(tmp_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 1600)
    deleted = safe_delete_audio(tmp_wav)
    _check("Temporary WAV file is deleted cleanly", deleted and not tmp_wav.exists())

    # 6. Text-Only History Store CRUD + Search
    with tempfile.TemporaryDirectory(prefix="flow_hist_test_") as td:
        store = HistoryStore(Path(td) / "history.jsonl")
        rec = DictationRecord.create(
            trigger_mode="hold",
            active_app="VS Code",
            detected_language="en",
            effective_language="it",
            language_overridden=True,
            override_phrase="Language: Italian.",
            raw_text="Language: Italian. um controlla kubernetes",
            cleaned_text="Controlla Kubernetes.",
            stt_engine="mock",
            stt_ms=120,
            ollama_model="qwen2.5:7b",
            ollama_ms=250,
            ollama_fallback=False,
        )
        store.append(rec)
        found = store.search(query="kubernetes", language="it")
        raw_jsonl = (Path(td) / "history.jsonl").read_text(encoding="utf-8")
        no_audio_refs = ".wav" not in raw_jsonl and "audio_path" not in raw_jsonl
        cleared = store.clear()
        _check(
            "HistoryStore saves, searches, stores text-only, and clears cleanly",
            len(found) == 1 and found[0].cleaned_text == "Controlla Kubernetes." and no_audio_refs and cleared == 1,
        )

    log_event(logger, "selftest_complete", passed=passed, failed=failed)
    print(f"\nSelf-Test Result: {passed} passed, {failed} failed.\n")
    return 0 if failed == 0 else 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Flow Dictation — Local macOS voice-to-text utility")
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json")
    parser.add_argument("--check-env", action="store_true", help="Run environment, permissions, STT, and Ollama checks")
    parser.add_argument("--selftest", action="store_true", help="Run automated internal self-tests")
    parser.add_argument("--no-ui", "--headless", dest="headless", action="store_true", help="Run in terminal CLI mode")
    parser.add_argument("--log-level", default=None, help="Override log level (DEBUG, INFO, WARNING, ERROR)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config, config_path = load_config(config_path=args.config, project_root=PROJECT_ROOT)

    log_dir = resolve_project_path(PROJECT_ROOT, config.logging.log_dir)
    level = args.log_level or config.logging.level
    _, log_path = setup_logging(
        log_dir=log_dir,
        log_filename=config.logging.log_filename,
        level=level,
        console_enabled=config.logging.console_enabled,
        max_bytes=config.logging.max_bytes,
        backup_count=config.logging.backup_count,
    )

    log_event(logger, "app_launch", config_path=str(config_path), log_path=str(log_path), args=vars(args))

    if args.check_env:
        return run_env_check(config, config_path, log_path)
    if args.selftest:
        return run_selftest(config, PROJECT_ROOT)

    controller = DictationController(config, PROJECT_ROOT, log_path, headless=args.headless)

    def _sig_handler(signum: int, _frame: Any) -> None:
        log_event(logger, "signal_received", signum=signum)
        controller.shutdown()
        controller.ui.stop()
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    controller.start()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
