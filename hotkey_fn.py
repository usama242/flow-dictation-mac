"""
hotkey_fn.py
============

macOS Function (`Fn` / Globe) key gesture detector and fallback hotkey listener.

Architecture:
    1. `FnGestureStateMachine` (pure Python, deterministic, unit-testable):
       - Press-and-Hold `Fn` (>= hold_threshold_ms) -> START_HOLD; release -> STOP_HOLD.
       - Double-Press `Fn` (two taps within double_tap_window_ms) -> START_HANDS_FREE.
       - While in hands-free mode, pressing `Fn` stops recording -> STOP_HANDS_FREE.
       - Accidental quick single tap (< hold_threshold_ms with no second tap) -> ignored.
       - Fallback hotkey toggle/hold support.

    2. `MacOSHotkeyListener` (pure ctypes against CoreGraphics + CoreFoundation):
       - Creates a listen-only `CGEventTap` (`kCGEventTapOptionListenOnly`) so it
         never blocks system input even if paused in a debugger.
       - Inspects `kCGEventFlagsChanged` for `kCGEventFlagMaskSecondaryFn` (0x800000)
         and macOS Fn/Globe keycodes (63, 179), plus optional fallback hotkeys
         (e.g., Right Option keycode 61, Right Command 54, Right Control 62, F18 79).
       - Automatically re-enables the tap if macOS disables it due to timeout.
"""

from __future__ import annotations

import ctypes
import logging
import os
import platform
import threading
import time
from enum import Enum
from typing import Any, Callable

from config import HotkeyConfig
from logger import get_logger, log_event, log_exception_with_context

logger = get_logger(__name__)


class GestureAction(str, Enum):
    """High-level dictation trigger actions emitted by the state machine."""

    START_HOLD = "hold_start"
    STOP_HOLD = "hold_stop"
    START_HANDS_FREE = "hands_free_start"
    STOP_HANDS_FREE = "hands_free_stop"


class ListenerState(str, Enum):
    """Internal states of the Fn key gesture state machine."""

    IDLE = "idle"
    PRESSED_PENDING = "pressed_pending"
    WAITING_SECOND_TAP = "waiting_second_tap"
    HOLD_RECORDING = "hold_recording"
    HANDS_FREE_RECORDING = "hands_free_recording"
    HANDS_FREE_STOP_PENDING = "hands_free_stop_pending"


# Common macOS virtual keycodes for fallback hotkeys
FALLBACK_KEYCODES: dict[str, tuple[str, int, int]] = {
    # name: (event_kind: "modifier" | "key", keycode, modifier_mask)
    "right_option": ("modifier", 61, 0x00080000),
    "right_command": ("modifier", 54, 0x00100000),
    "right_control": ("modifier", 62, 0x00040000),
    "right_shift": ("modifier", 60, 0x00020000),
    "f18": ("key", 79, 0),
    "f19": ("key", 80, 0),
    "ctrl_shift_space": ("key", 49, 0x00040000 | 0x00020000),
    "option_space": ("key", 49, 0x00080000),
}


class FnGestureStateMachine:
    """
    Thread-safe state machine classifying Fn/Globe key down/up transitions into
    Press-and-Hold, Double-Tap Hands-Free toggle, or Ignored accidental tap.
    """

    def __init__(
        self,
        hold_threshold_ms: int,
        double_tap_window_ms: int,
        on_action: Callable[[GestureAction, dict[str, Any]], None],
        clock: Callable[[], float] = time.monotonic,
        timer_factory: Callable[[float, Callable[[], None]], Any] | None = None,
    ) -> None:
        self.hold_threshold_sec = hold_threshold_ms / 1000.0
        self.double_tap_window_sec = double_tap_window_ms / 1000.0
        self._on_action = on_action
        self._clock = clock
        self._timer_factory = timer_factory or (lambda delay, fn: threading.Timer(delay, fn))

        self._lock = threading.RLock()
        self._state: ListenerState = ListenerState.IDLE
        self._fn_is_down: bool = False
        self._press_started_at: float = 0.0
        self._first_tap_up_at: float = 0.0
        self._hold_timer: Any | None = None
        self._double_tap_timer: Any | None = None

    @property
    def state(self) -> ListenerState:
        with self._lock:
            return self._state

    def _cancel_timer(self, attr_name: str) -> None:
        timer = getattr(self, attr_name, None)
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
            setattr(self, attr_name, None)

    def _emit(self, action: GestureAction, **meta: Any) -> None:
        log_event(logger, "fn_gesture_action", action=action.value, state=self._state.value, **meta)
        try:
            self._on_action(action, meta)
        except Exception as exc:
            log_exception_with_context(logger, "fn_gesture_callback_error", exc, {"action": action.value})

    def _transition(self, new_state: ListenerState, reason: str, **meta: Any) -> None:
        old_state = self._state
        self._state = new_state
        log_event(
            logger,
            "fn_state_transition",
            level=logging.DEBUG,
            old_state=old_state.value,
            new_state=new_state.value,
            reason=reason,
            **meta,
        )

    def on_fn_down(self) -> None:
        """Handle Fn key press event."""
        action_to_emit: tuple[GestureAction, dict[str, Any]] | None = None
        with self._lock:
            if self._fn_is_down:
                return  # Ignore OS key-repeat
            self._fn_is_down = True
            now = self._clock()

            if self._state == ListenerState.IDLE:
                self._press_started_at = now
                self._transition(ListenerState.PRESSED_PENDING, "fn_down_from_idle")
                self._cancel_timer("_hold_timer")
                t = self._timer_factory(self.hold_threshold_sec, self._on_hold_threshold_elapsed)
                if hasattr(t, "daemon"):
                    t.daemon = True
                self._hold_timer = t
                t.start()

            elif self._state == ListenerState.WAITING_SECOND_TAP:
                elapsed_ms = round((now - self._first_tap_up_at) * 1000, 1)
                self._cancel_timer("_double_tap_timer")
                if (now - self._first_tap_up_at) <= self.double_tap_window_sec:
                    self._transition(
                        ListenerState.HANDS_FREE_RECORDING,
                        "double_tap_toggle",
                        gap_ms=elapsed_ms,
                    )
                    action_to_emit = (GestureAction.START_HANDS_FREE, {"gap_ms": elapsed_ms, "trigger": "double_tap_fn"})
                else:
                    # Window expired right before timer fired; treat as fresh press
                    self._press_started_at = now
                    self._transition(ListenerState.PRESSED_PENDING, "double_tap_expired_fresh_press", gap_ms=elapsed_ms)
                    self._cancel_timer("_hold_timer")
                    t = self._timer_factory(self.hold_threshold_sec, self._on_hold_threshold_elapsed)
                    if hasattr(t, "daemon"):
                        t.daemon = True
                    self._hold_timer = t
                    t.start()

            elif self._state == ListenerState.HANDS_FREE_RECORDING:
                # Pressing Fn again while in hands-free mode stops recording cleanly
                self._transition(ListenerState.HANDS_FREE_STOP_PENDING, "fn_down_stop_hands_free")
                action_to_emit = (GestureAction.STOP_HANDS_FREE, {"trigger": "fn_press_stop"})

        if action_to_emit is not None:
            self._emit(action_to_emit[0], **action_to_emit[1])

    def _on_hold_threshold_elapsed(self) -> None:
        """Timer callback: user kept holding Fn past the hold debounce threshold."""
        action_to_emit: tuple[GestureAction, dict[str, Any]] | None = None
        with self._lock:
            if self._state == ListenerState.PRESSED_PENDING and self._fn_is_down:
                held_ms = round((self._clock() - self._press_started_at) * 1000, 1)
                self._hold_timer = None
                self._transition(ListenerState.HOLD_RECORDING, "hold_threshold_reached", held_ms=held_ms)
                action_to_emit = (GestureAction.START_HOLD, {"held_ms": held_ms, "trigger": "hold_fn"})

        if action_to_emit is not None:
            self._emit(action_to_emit[0], **action_to_emit[1])

    def on_fn_up(self) -> None:
        """Handle Fn key release event."""
        action_to_emit: tuple[GestureAction, dict[str, Any]] | None = None
        with self._lock:
            if not self._fn_is_down:
                return
            self._fn_is_down = False
            now = self._clock()
            held_ms = round((now - self._press_started_at) * 1000, 1)

            if self._state == ListenerState.HOLD_RECORDING:
                self._transition(ListenerState.IDLE, "hold_released", held_ms=held_ms)
                action_to_emit = (GestureAction.STOP_HOLD, {"held_ms": held_ms, "trigger": "hold_fn"})

            elif self._state == ListenerState.PRESSED_PENDING:
                # Released before hold threshold -> candidate for double-tap
                self._cancel_timer("_hold_timer")
                self._first_tap_up_at = now
                self._transition(ListenerState.WAITING_SECOND_TAP, "quick_tap_1_released", held_ms=held_ms)
                self._cancel_timer("_double_tap_timer")
                t = self._timer_factory(self.double_tap_window_sec, self._on_double_tap_timeout)
                if hasattr(t, "daemon"):
                    t.daemon = True
                self._double_tap_timer = t
                t.start()

            elif self._state == ListenerState.HANDS_FREE_STOP_PENDING:
                self._transition(ListenerState.IDLE, "hands_free_stop_key_released")

            elif self._state == ListenerState.HANDS_FREE_RECORDING:
                # Releasing the second tap of a double-tap keeps hands-free running
                log_event(
                    logger,
                    "fn_state_transition",
                    level=logging.DEBUG,
                    old_state=self._state.value,
                    new_state=self._state.value,
                    reason="second_tap_released_staying_hands_free",
                )

        if action_to_emit is not None:
            self._emit(action_to_emit[0], **action_to_emit[1])

    def _on_double_tap_timeout(self) -> None:
        """Timer callback: no second tap arrived within double_tap_window_ms."""
        with self._lock:
            if self._state == ListenerState.WAITING_SECOND_TAP:
                self._double_tap_timer = None
                self._transition(ListenerState.IDLE, "single_tap_ignored")
                log_event(
                    logger,
                    "fn_gesture_ignored",
                    reason="accidental_single_tap",
                    window_ms=int(self.double_tap_window_sec * 1000),
                )

    def on_fallback_toggle(self, source: str = "fallback_hotkey") -> None:
        """Toggle hands-free dictation from fallback hotkey, UI button, or CLI."""
        action_to_emit: tuple[GestureAction, dict[str, Any]] | None = None
        with self._lock:
            self._cancel_timer("_hold_timer")
            self._cancel_timer("_double_tap_timer")
            if self._state in (ListenerState.HOLD_RECORDING, ListenerState.HANDS_FREE_RECORDING):
                prev = self._state
                self._transition(ListenerState.IDLE, f"{source}_stop")
                action = GestureAction.STOP_HOLD if prev == ListenerState.HOLD_RECORDING else GestureAction.STOP_HANDS_FREE
                action_to_emit = (action, {"trigger": source})
            else:
                self._transition(ListenerState.HANDS_FREE_RECORDING, f"{source}_start")
                action_to_emit = (GestureAction.START_HANDS_FREE, {"trigger": source})

        if action_to_emit is not None:
            self._emit(action_to_emit[0], **action_to_emit[1])

    def reset(self) -> None:
        """Reset state machine back to IDLE and cancel pending timers."""
        with self._lock:
            self._cancel_timer("_hold_timer")
            self._cancel_timer("_double_tap_timer")
            self._fn_is_down = False
            self._state = ListenerState.IDLE


def check_macos_input_permissions() -> dict[str, Any]:
    """
    Probe macOS Accessibility and Input Monitoring trust status via ctypes.
    Never throws on non-macOS systems.
    """
    result: dict[str, Any] = {
        "platform": platform.system(),
        "accessibility_trusted": None,
        "input_monitoring_granted": None,
        "notes": [],
    }
    if platform.system() != "Darwin":
        result["notes"].append("Not running on macOS; Quartz CGEventTap is unavailable.")
        return result

    try:
        app_services = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        app_services.AXIsProcessTrusted.restype = ctypes.c_bool
        result["accessibility_trusted"] = bool(app_services.AXIsProcessTrusted())
    except Exception as exc:
        result["notes"].append(f"AXIsProcessTrusted check failed: {exc}")

    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        if hasattr(cg, "CGPreflightListenEventAccess"):
            cg.CGPreflightListenEventAccess.restype = ctypes.c_bool
            result["input_monitoring_granted"] = bool(cg.CGPreflightListenEventAccess())
        else:
            result["notes"].append("CGPreflightListenEventAccess symbol not available on this macOS version.")
    except Exception as exc:
        result["notes"].append(f"CGPreflightListenEventAccess check failed: {exc}")

    return result


# Quartz / CoreFoundation constants
_kCGSessionEventTap = 1
_kCGHeadInsertEventTap = 0
_kCGEventTapOptionListenOnly = 1
_kCGEventKeyDown = 10
_kCGEventKeyUp = 11
_kCGEventFlagsChanged = 12
_kCGEventTapDisabledByTimeout = 0xFFFFFFFE
_kCGEventTapDisabledByUserInput = 0xFFFFFFFF
_kCGKeyboardEventKeycode = 9

_kCGEventFlagMaskShift = 0x00020000
_kCGEventFlagMaskControl = 0x00040000
_kCGEventFlagMaskAlternate = 0x00080000
_kCGEventFlagMaskCommand = 0x00100000
_kCGEventFlagMaskSecondaryFn = 0x00800000
_OTHER_MODIFIERS_MASK = (
    _kCGEventFlagMaskShift
    | _kCGEventFlagMaskControl
    | _kCGEventFlagMaskAlternate
    | _kCGEventFlagMaskCommand
)

_CGEventTapCallBack = ctypes.CFUNCTYPE(
    ctypes.c_void_p,  # return CGEventRef
    ctypes.c_void_p,  # proxy
    ctypes.c_uint32,  # event type
    ctypes.c_void_p,  # event ref
    ctypes.c_void_p,  # userInfo
)


class MacOSHotkeyListener:
    """
    Background macOS CGEventTap listener for Fn/Globe key gestures and fallback hotkeys.
    Runs its own CFRunLoop in a daemon thread.
    """

    def __init__(self, config: HotkeyConfig, state_machine: FnGestureStateMachine) -> None:
        self.config = config
        self.state_machine = state_machine
        self._thread: threading.Thread | None = None
        self._runloop_ref: ctypes.c_void_p | None = None
        self._tap_ref: ctypes.c_void_p | None = None
        self._callback_ref: Any = None
        self._running = False
        self._started_event = threading.Event()
        self._start_error: str | None = None

        self._fn_flag_active = False
        self._fallback_mod_active = False
        self._fallback_spec = FALLBACK_KEYCODES.get((config.fallback_hotkey or "").lower())

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def start_error(self) -> str | None:
        return self._start_error

    def start(self, wait_timeout: float = 2.0) -> bool:
        """Start the Quartz event tap in a background thread."""
        if platform.system() != "Darwin":
            self._start_error = "CGEventTap is only supported on macOS (Darwin)."
            log_event(logger, "hotkey_listener_skipped", level=logging.WARNING, reason=self._start_error)
            return False

        if not self.config.enable_fn_listener:
            self._start_error = "Fn listener disabled in config.json."
            log_event(logger, "hotkey_listener_disabled", level=logging.INFO)
            return False

        self._started_event.clear()
        self._start_error = None
        self._thread = threading.Thread(target=self._run_loop, name="FnEventTap", daemon=True)
        self._thread.start()
        self._started_event.wait(timeout=wait_timeout)
        return self._running

    def stop(self) -> None:
        """Stop the CFRunLoop and release references."""
        self._running = False
        if self._runloop_ref is not None:
            try:
                cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
                cf.CFRunLoopStop.argtypes = [ctypes.c_void_p]
                cf.CFRunLoopStop.restype = None
                cf.CFRunLoopStop(self._runloop_ref)
            except Exception as exc:
                log_exception_with_context(logger, "hotkey_runloop_stop_error", exc)
        self.state_machine.reset()

    def _run_loop(self) -> None:
        try:
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

            cg.CGEventTapCreate.argtypes = [
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint64,
                _CGEventTapCallBack,
                ctypes.c_void_p,
            ]
            cg.CGEventTapCreate.restype = ctypes.c_void_p

            cg.CGEventTapEnable.argtypes = [ctypes.c_void_p, ctypes.c_bool]
            cg.CGEventTapEnable.restype = None

            cg.CGEventGetFlags.argtypes = [ctypes.c_void_p]
            cg.CGEventGetFlags.restype = ctypes.c_uint64

            cg.CGEventGetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            cg.CGEventGetIntegerValueField.restype = ctypes.c_int64

            cf.CFMachPortCreateRunLoopSource.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long]
            cf.CFMachPortCreateRunLoopSource.restype = ctypes.c_void_p

            cf.CFRunLoopGetCurrent.argtypes = []
            cf.CFRunLoopGetCurrent.restype = ctypes.c_void_p

            cf.CFRunLoopAddSource.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
            cf.CFRunLoopAddSource.restype = None

            cf.CFRunLoopRun.argtypes = []
            cf.CFRunLoopRun.restype = None

            common_modes = ctypes.c_void_p.in_dll(cf, "kCFRunLoopCommonModes")

            def _event_callback(proxy: Any, event_type: int, event_ref: Any, user_info: Any) -> Any:
                try:
                    if event_type in (_kCGEventTapDisabledByTimeout, _kCGEventTapDisabledByUserInput):
                        log_event(logger, "hotkey_tap_reenabled", level=logging.WARNING, event_type=hex(event_type))
                        if self._tap_ref:
                            cg.CGEventTapEnable(self._tap_ref, True)
                        return event_ref

                    flags = int(cg.CGEventGetFlags(event_ref))
                    keycode = int(cg.CGEventGetIntegerValueField(event_ref, _kCGKeyboardEventKeycode))

                    if event_type == _kCGEventFlagsChanged:
                        self._handle_flags_changed(keycode, flags)
                    elif event_type == _kCGEventKeyDown:
                        self._handle_key_event(keycode, flags, is_down=True)
                    elif event_type == _kCGEventKeyUp:
                        self._handle_key_event(keycode, flags, is_down=False)
                except Exception as cb_exc:
                    log_exception_with_context(logger, "hotkey_callback_exception", cb_exc)
                return event_ref

            self._callback_ref = _CGEventTapCallBack(_event_callback)

            event_mask = (
                (1 << _kCGEventFlagsChanged)
                | (1 << _kCGEventKeyDown)
                | (1 << _kCGEventKeyUp)
            )
            tap = cg.CGEventTapCreate(
                _kCGSessionEventTap,
                _kCGHeadInsertEventTap,
                _kCGEventTapOptionListenOnly,
                event_mask,
                self._callback_ref,
                None,
            )

            if not tap:
                self._start_error = (
                    "CGEventTapCreate returned NULL. Grant macOS Input Monitoring and Accessibility "
                    "permissions to your Terminal/IDE/Python binary in System Settings -> Privacy & Security."
                )
                log_event(logger, "hotkey_tap_permission_denied", level=logging.ERROR, error=self._start_error)
                self._running = False
                self._started_event.set()
                return

            self._tap_ref = tap
            source = cf.CFMachPortCreateRunLoopSource(None, tap, 0)
            self._runloop_ref = cf.CFRunLoopGetCurrent()
            cf.CFRunLoopAddSource(self._runloop_ref, source, common_modes)
            cg.CGEventTapEnable(tap, True)

            self._running = True
            log_event(
                logger,
                "hotkey_listener_started",
                fn_keycodes=self.config.fn_keycodes,
                hold_threshold_ms=self.config.hold_threshold_ms,
                double_tap_window_ms=self.config.double_tap_window_ms,
                fallback_hotkey=self.config.fallback_hotkey,
            )
            self._started_event.set()
            cf.CFRunLoopRun()
        except Exception as exc:
            self._start_error = str(exc)
            log_exception_with_context(logger, "hotkey_listener_crash", exc)
            self._running = False
            self._started_event.set()
        finally:
            self._running = False
            log_event(logger, "hotkey_listener_stopped")

    def _handle_flags_changed(self, keycode: int, flags: int) -> None:
        fn_now = bool(flags & _kCGEventFlagMaskSecondaryFn)
        other_mods = bool(flags & _OTHER_MODIFIERS_MASK)

        # 1. Primary Fn / Globe key detection
        if keycode in self.config.fn_keycodes:
            log_event(
                logger,
                "fn_raw_flag_event",
                level=logging.DEBUG,
                keycode=keycode,
                fn_now=fn_now,
                other_mods=other_mods,
                flags_hex=hex(flags),
            )
            if fn_now and not self._fn_flag_active:
                if self.config.ignore_when_other_modifiers_held and other_mods:
                    log_event(logger, "fn_ignored_other_modifiers", level=logging.DEBUG, flags_hex=hex(flags))
                    return
                self._fn_flag_active = True
                self.state_machine.on_fn_down()
            elif not fn_now and self._fn_flag_active:
                self._fn_flag_active = False
                self.state_machine.on_fn_up()
            return

        # 2. Modifier-based fallback hotkey (e.g., right_option)
        if self._fallback_spec and self._fallback_spec[0] == "modifier":
            _, fb_keycode, fb_mask = self._fallback_spec
            if keycode == fb_keycode:
                mod_now = bool(flags & fb_mask)
                if mod_now and not self._fallback_mod_active:
                    self._fallback_mod_active = True
                    log_event(
                        logger,
                        "fallback_hotkey_triggered",
                        hotkey=self.config.fallback_hotkey,
                        mode=self.config.fallback_mode,
                        edge="down",
                    )
                    if self.config.fallback_mode == "hold":
                        self.state_machine.on_fn_down()
                    else:
                        self.state_machine.on_fallback_toggle(source=f"fallback:{self.config.fallback_hotkey}")
                elif not mod_now and self._fallback_mod_active:
                    self._fallback_mod_active = False
                    if self.config.fallback_mode == "hold":
                        self.state_machine.on_fn_up()

    def _handle_key_event(self, keycode: int, flags: int, is_down: bool) -> None:
        if not self._fallback_spec or self._fallback_spec[0] != "key":
            return
        _, fb_keycode, fb_mask = self._fallback_spec
        if keycode != fb_keycode:
            return
        if fb_mask and (flags & fb_mask) != fb_mask:
            return
        if is_down:
            log_event(
                logger,
                "fallback_hotkey_triggered",
                hotkey=self.config.fallback_hotkey,
                mode=self.config.fallback_mode,
                edge="keydown",
            )
            self.state_machine.on_fallback_toggle(source=f"fallback:{self.config.fallback_hotkey}")


class LinuxHotkeyListener:
    """
    Background Linux X11 hotkey listener using `pynput.keyboard.Listener`.
    Provides the same `.start()`, `.stop()`, `.start_error`, `.is_running` interface
    as `MacOSHotkeyListener`.
    """

    def __init__(self, config: HotkeyConfig, state_machine: FnGestureStateMachine) -> None:
        self.config = config
        self.state_machine = state_machine
        self._listener: Any = None
        self._running = False
        self._start_error: str | None = None
        self._key_down = False

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def start_error(self) -> str | None:
        return self._start_error

    @staticmethod
    def _resolve_target_key(pynput_keyboard: Any, hotkey_name: str) -> Any:
        name = (hotkey_name or "right_alt").strip().lower()
        alias_map = {
            "right_option": "alt_r",
            "right_alt": "alt_r",
            "alt_r": "alt_r",
            "left_alt": "alt_l",
            "alt_l": "alt_l",
            "right_control": "ctrl_r",
            "right_ctrl": "ctrl_r",
            "ctrl_r": "ctrl_r",
            "left_ctrl": "ctrl_l",
            "ctrl_l": "ctrl_l",
            "right_shift": "shift_r",
            "shift_r": "shift_r",
        }
        attr = alias_map.get(name, name)
        key_obj = getattr(pynput_keyboard.Key, attr, None)
        if key_obj is not None:
            return key_obj
        if len(name) == 1:
            return pynput_keyboard.KeyCode.from_char(name)
        return pynput_keyboard.Key.alt_r

    def start(self, wait_timeout: float = 2.0) -> bool:
        """Start the X11 pynput keyboard listener in a background thread."""
        del wait_timeout
        if not self.config.enable_fn_listener:
            self._start_error = "Hotkey listener disabled in config.json."
            log_event(logger, "hotkey_listener_disabled", level=logging.INFO)
            return False

        if not os.environ.get("DISPLAY"):
            self._start_error = "X11 DISPLAY is not set; Linux hotkey listener inactive."
            log_event(logger, "linux_hotkey_skipped_no_display", level=logging.WARNING, reason=self._start_error)
            return False

        try:
            from Xlib import display as xlib_display  # type: ignore

            dpy = xlib_display.Display()
            has_record = dpy.has_extension("RECORD")
            dpy.close()
            if not has_record:
                self._start_error = "X11 RECORD extension unavailable (XQuartz); use the Rec button."
                log_event(
                    logger,
                    "linux_hotkey_record_extension_missing",
                    level=logging.INFO,
                    hint="Use the Rec button in the UI (XQuartz does not expose X11 RECORD).",
                )
                return False
        except Exception:
            pass

        try:
            from pynput import keyboard as pynput_keyboard  # type: ignore
        except Exception as exc:
            self._start_error = f"pynput unavailable ({exc}); manual Rec button still works."
            log_event(logger, "linux_hotkey_pynput_unavailable", level=logging.WARNING, error=str(exc))
            return False

        target_key = self._resolve_target_key(pynput_keyboard, self.config.fallback_hotkey)

        def _on_press(key: Any) -> None:
            if key != target_key or self._key_down:
                return
            self._key_down = True
            log_event(
                logger,
                "fallback_hotkey_triggered",
                hotkey=self.config.fallback_hotkey,
                mode=self.config.fallback_mode,
                edge="down",
            )
            if self.config.fallback_mode == "hold":
                self.state_machine.on_fn_down()
            else:
                self.state_machine.on_fallback_toggle(source=f"linux:{self.config.fallback_hotkey}")

        def _on_release(key: Any) -> None:
            if key != target_key or not self._key_down:
                return
            self._key_down = False
            if self.config.fallback_mode == "hold":
                self.state_machine.on_fn_up()

        try:
            listener = pynput_keyboard.Listener(on_press=_on_press, on_release=_on_release)
            listener.daemon = True
            listener.start()
            self._listener = listener
            self._running = True
            self._start_error = None
            log_event(
                logger,
                "linux_hotkey_listener_started",
                fallback_hotkey=self.config.fallback_hotkey,
                target_key=str(target_key),
                mode=self.config.fallback_mode,
            )
            return True
        except Exception as exc:
            self._start_error = f"Failed to start X11 hotkey listener: {exc}"
            log_exception_with_context(logger, "linux_hotkey_listener_failed", exc)
            self._running = False
            return False

    def stop(self) -> None:
        """Stop the pynput listener and reset state machine."""
        self._running = False
        self._key_down = False
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception as exc:
                log_exception_with_context(logger, "linux_hotkey_stop_error", exc)
            self._listener = None
        self.state_machine.reset()


def create_hotkey_listener(
    config: HotkeyConfig,
    state_machine: FnGestureStateMachine,
) -> MacOSHotkeyListener | LinuxHotkeyListener:
    """Create the platform-appropriate background hotkey listener."""
    if platform.system() == "Darwin":
        return MacOSHotkeyListener(config, state_machine)
    return LinuxHotkeyListener(config, state_machine)
