"""
injector.py
===========

macOS active application context detection, clipboard management, and cursor
text injection (`Cmd+V` via Quartz CGEventPost or AppleScript fallback).
"""

from __future__ import annotations

import ctypes
import logging
import platform
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any

from config import InjectorConfig
from logger import get_logger, log_event, log_exception_with_context

logger = get_logger(__name__)

_kCGHIDEventTap = 0
_kCGEventFlagMaskCommand = 0x00100000
_kVK_ANSI_V = 9


@dataclass
class ActiveAppContext:
    """Lightweight context about the frontmost macOS application."""

    app_name: str = "Unknown"
    bundle_id: str = ""
    window_title: str = ""


def get_active_app_context(timeout_sec: float = 1.5) -> ActiveAppContext:
    """Query active application name and window title (macOS System Events or Linux X11 xdotool)."""
    system = platform.system()
    if system == "Linux":
        if shutil.which("xdotool"):
            try:
                proc = subprocess.run(
                    ["xdotool", "getactivewindow", "getwindowname"],
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                )
                if proc.returncode == 0:
                    title = proc.stdout.strip()
                    ctx = ActiveAppContext(app_name=title[:32] or "Linux", window_title=title)
                    log_event(
                        logger,
                        "active_app_captured",
                        level=logging.DEBUG,
                        app_name=ctx.app_name,
                        window_title=ctx.window_title,
                    )
                    return ctx
            except Exception as exc:
                log_event(logger, "active_app_capture_warning", level=logging.DEBUG, error=str(exc))
        return ActiveAppContext(app_name="Linux")

    if system != "Darwin":
        return ActiveAppContext(app_name=system)

    script = (
        'tell application "System Events"\n'
        '  set frontApp to first application process whose frontmost is true\n'
        '  set appName to name of frontApp\n'
        '  set bundleId to ""\n'
        '  try\n'
        '    set bundleId to bundle identifier of frontApp\n'
        '  end try\n'
        '  set winTitle to ""\n'
        '  try\n'
        '    set winTitle to name of front window of frontApp\n'
        '  end try\n'
        '  return appName & "|||" & bundleId & "|||" & winTitle\n'
        'end tell'
    )
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parts = proc.stdout.strip().split("|||")
            ctx = ActiveAppContext(
                app_name=parts[0].strip() if len(parts) > 0 and parts[0].strip() else "Unknown",
                bundle_id=parts[1].strip() if len(parts) > 1 else "",
                window_title=parts[2].strip() if len(parts) > 2 else "",
            )
            log_event(
                logger,
                "active_app_captured",
                level=logging.DEBUG,
                app_name=ctx.app_name,
                bundle_id=ctx.bundle_id,
                window_title=ctx.window_title,
            )
            return ctx
    except Exception as exc:
        log_event(logger, "active_app_capture_warning", level=logging.DEBUG, error=str(exc))

    return ActiveAppContext()


def read_from_clipboard() -> str | None:
    """Read current UTF-8 text from the system clipboard (`pbpaste` on macOS, `xclip`/`xsel` on Linux)."""
    system = platform.system()
    if system == "Linux":
        cmd: list[str] | None = None
        if shutil.which("xclip"):
            cmd = ["xclip", "-selection", "clipboard", "-o"]
        elif shutil.which("xsel"):
            cmd = ["xsel", "--clipboard", "--output"]
        if cmd is None:
            return None
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=1.5)
            if proc.returncode == 0:
                return proc.stdout.decode("utf-8", errors="replace")
        except Exception as exc:
            log_event(logger, "clipboard_read_failed", level=logging.WARNING, error=str(exc))
        return None

    if system != "Darwin":
        return None
    try:
        proc = subprocess.run(
            ["pbpaste"],
            capture_output=True,
            timeout=1.5,
            env={"LANG": "en_US.UTF-8"},
        )
        if proc.returncode == 0:
            return proc.stdout.decode("utf-8", errors="replace")
    except Exception as exc:
        log_event(logger, "clipboard_read_failed", level=logging.WARNING, error=str(exc))
    return None


def copy_to_clipboard(text: str) -> bool:
    """Write UTF-8 text to the system clipboard (`pbcopy` on macOS, `xclip`/`xsel` on Linux)."""
    system = platform.system()
    if system == "Linux":
        cmd: list[str] | None = None
        if shutil.which("xclip"):
            cmd = ["xclip", "-selection", "clipboard"]
        elif shutil.which("xsel"):
            cmd = ["xsel", "--clipboard", "--input"]
        if cmd is None:
            return False
        try:
            proc = subprocess.run(
                cmd,
                input=text.encode("utf-8"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
            )
            return proc.returncode == 0
        except Exception as exc:
            log_exception_with_context(logger, "clipboard_write_failed", exc)
            return False

    if system != "Darwin":
        return False
    try:
        proc = subprocess.run(
            ["pbcopy"],
            input=text.encode("utf-8"),
            timeout=1.5,
            env={"LANG": "en_US.UTF-8"},
        )
        return proc.returncode == 0
    except Exception as exc:
        log_exception_with_context(logger, "clipboard_write_failed", exc)
        return False


def _send_cmd_v_quartz() -> bool:
    """Synthesize Cmd+V using Quartz CGEventCreateKeyboardEvent + CGEventPost."""
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

    cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
    cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p

    cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
    cg.CGEventSetFlags.restype = None

    cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    cg.CGEventPost.restype = None

    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None

    key_down = cg.CGEventCreateKeyboardEvent(None, _kVK_ANSI_V, True)
    key_up = cg.CGEventCreateKeyboardEvent(None, _kVK_ANSI_V, False)
    if not key_down or not key_up:
        return False
    try:
        cg.CGEventSetFlags(key_down, _kCGEventFlagMaskCommand)
        cg.CGEventSetFlags(key_up, _kCGEventFlagMaskCommand)
        cg.CGEventPost(_kCGHIDEventTap, key_down)
        time.sleep(0.015)
        cg.CGEventPost(_kCGHIDEventTap, key_up)
        return True
    finally:
        cf.CFRelease(key_down)
        cf.CFRelease(key_up)


def _send_cmd_v_applescript() -> bool:
    """Synthesize Cmd+V using System Events AppleScript."""
    proc = subprocess.run(
        ["osascript", "-e", 'tell application "System Events" to keystroke "v" using command down'],
        capture_output=True,
        text=True,
        timeout=2.5,
    )
    if proc.returncode != 0:
        log_event(
            logger,
            "paste_applescript_error",
            level=logging.WARNING,
            exit_code=proc.returncode,
            stderr=proc.stderr.strip(),
        )
        return False
    return True


class TextInjector:
    """Pastes finalized dictation text into the active cursor while preserving clipboard."""

    def __init__(self, config: InjectorConfig) -> None:
        self.config = config

    def inject_text(self, text: str) -> dict[str, Any]:
        """Copy text, synthesize Cmd+V, and restore prior clipboard after a short delay."""
        if not text:
            return {"pasted": False, "reason": "empty_text"}

        if self.config.dry_run_no_paste:
            log_event(logger, "inject_dry_run_skipped", chars=len(text))
            return {"pasted": False, "reason": "dry_run_no_paste"}

        system = platform.system()
        if system not in ("Darwin", "Linux"):
            log_event(logger, "inject_unsupported_platform_skipped", level=logging.WARNING, system=system)
            return {"pasted": False, "reason": "non_macos"}

        previous_clipboard: str | None = None
        if self.config.preserve_clipboard:
            previous_clipboard = read_from_clipboard()

        if not copy_to_clipboard(text):
            return {"pasted": False, "reason": "pbcopy_failed" if system == "Darwin" else "clipboard_copy_failed"}

        if self.config.pre_paste_delay_ms > 0:
            time.sleep(self.config.pre_paste_delay_ms / 1000.0)

        method_used = self.config.paste_method.lower()
        pasted = False

        if system == "Darwin":
            if method_used in ("auto", "quartz"):
                try:
                    pasted = _send_cmd_v_quartz()
                    if pasted:
                        method_used = "quartz"
                except Exception as exc:
                    log_event(logger, "paste_quartz_error", level=logging.WARNING, error=str(exc))
                    pasted = False

            if not pasted and self.config.paste_method.lower() in ("auto", "applescript"):
                pasted = _send_cmd_v_applescript()
                if pasted:
                    method_used = "applescript"
        else:
            # Linux X11 paste via xdotool
            if shutil.which("xdotool"):
                try:
                    proc = subprocess.run(
                        ["xdotool", "key", "--clearmodifiers", "ctrl+v"],
                        capture_output=True,
                        text=True,
                        timeout=2.5,
                    )
                    pasted = proc.returncode == 0
                    if pasted:
                        method_used = "xdotool"
                    else:
                        log_event(
                            logger,
                            "paste_xdotool_error",
                            level=logging.WARNING,
                            exit_code=proc.returncode,
                            stderr=proc.stderr.strip(),
                        )
                except Exception as exc:
                    log_event(logger, "paste_xdotool_error", level=logging.WARNING, error=str(exc))
            else:
                log_event(logger, "paste_xdotool_missing", level=logging.WARNING)
                method_used = "xdotool_missing"

        log_event(
            logger,
            "text_injected",
            pasted=pasted,
            method=method_used,
            chars=len(text),
            clipboard_preserved=self.config.preserve_clipboard,
        )

        # Restore previous clipboard asynchronously so target app has time to read pasteboard
        if self.config.preserve_clipboard and previous_clipboard is not None:
            delay_sec = max(0.08, self.config.clipboard_restore_delay_ms / 1000.0)

            def _restore() -> None:
                time.sleep(delay_sec)
                restored = copy_to_clipboard(previous_clipboard)
                log_event(
                    logger,
                    "clipboard_restored",
                    level=logging.DEBUG,
                    restored=restored,
                    delay_ms=self.config.clipboard_restore_delay_ms,
                )

            threading.Thread(target=_restore, name="ClipboardRestore", daemon=True).start()

        return {"pasted": pasted, "method": method_used, "chars": len(text)}
