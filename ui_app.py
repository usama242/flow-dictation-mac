"""
ui_app.py
=========

Wispr Flow-inspired macOS companion UI + compact floating status pill, with an
automatic headless CLI fallback if Tkinter is unavailable or `--no-ui` is passed.

Design:
    - Floating Status Pill (always-on-top HUD near bottom-center):
      Shows animated status indicator, state (`Idle`, `Listening (Hold)`,
      `Listening (Hands-Free)`, `Transcribing`, `Cleaning`, `Pasted`, `Error`),
      active/detected language badge, active target app, and a History toggle.
    - Companion History Window:
      Browse, search, and filter text-only past dictations; inspect Raw vs.
      Cleaned output side-by-side; one-click Copy Cleaned, Copy Raw, Delete,
      Clear History, manual Record/Stop toggle, and language lock selector.
    - Thread-safe event queue: worker threads push state snapshots without ever
      mutating Tkinter widgets off the main thread.
"""

from __future__ import annotations

import logging
import os
import platform
import queue
import subprocess
import threading
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from config import AppConfig
from history_store import DictationRecord, HistoryStore
from injector import copy_to_clipboard
from logger import get_logger, log_event

logger = get_logger(__name__)


class UIState(str, Enum):
    """Visible pipeline states displayed in the status pill and window."""

    IDLE = "Idle"
    LISTENING_HOLD = "Listening (Hold)"
    LISTENING_HANDS_FREE = "Listening (Hands-Free)"
    TRANSCRIBING = "Transcribing"
    CLEANING = "Cleaning"
    PASTED = "Pasted"
    ERROR = "Error"


_STATE_COLORS: dict[UIState, str] = {
    UIState.IDLE: "#64748B",
    UIState.LISTENING_HOLD: "#EF4444",
    UIState.LISTENING_HANDS_FREE: "#F97316",
    UIState.TRANSCRIBING: "#3B82F6",
    UIState.CLEANING: "#8B5CF6",
    UIState.PASTED: "#10B981",
    UIState.ERROR: "#F43F5E",
}


def _ui_font(size: int, weight: str = "normal", mono: bool = False) -> tuple[str, int] | tuple[str, int, str]:
    """Return a platform-appropriate font tuple for Darwin, Windows, or Linux."""
    system = platform.system()
    if system == "Darwin":
        family = "SF Mono" if mono else "SF Pro Text"
    elif system == "Windows":
        family = "Consolas" if mono else "Segoe UI"
    else:
        family = "DejaVu Sans Mono" if mono else "DejaVu Sans"
    return (family, size, weight) if weight != "normal" else (family, size)


def _build_flat_button_class(tk_mod: Any) -> type[Any]:
    """Create a cross-platform flat button widget subclassing tk.Frame.

    Standard tk.Button on macOS Aqua ignores custom bg/fg colors; wrapping a
    tk.Label inside a 1px-bordered tk.Frame guarantees consistent dark-mode
    contrast and hover feedback across macOS, Linux X11, and Windows.
    """

    class _FlatButton(tk_mod.Frame):
        def __init__(
            self,
            parent: Any,
            text: str = "",
            command: Callable[[], None] | None = None,
            bg: str = "#1B2332",
            fg: str = "#F8FAFC",
            hover_bg: str | None = "#242F42",
            active_bg: str | None = None,
            padx: int = 10,
            pady: int = 4,
            font: Any = None,
            border_color: str = "#2A3548",
            **kwargs: Any,
        ) -> None:
            super().__init__(
                parent,
                bg=border_color,
                highlightthickness=0,
                bd=0,
                cursor="hand2",
                **kwargs,
            )
            self._command = command
            self._bg = bg
            self._fg = fg
            self._hover_bg = hover_bg if hover_bg is not None else bg
            self._active_bg = active_bg if active_bg is not None else self._hover_bg
            self._border_color = border_color
            self._hovered = False

            self._label = tk_mod.Label(
                self,
                text=text,
                bg=bg,
                fg=fg,
                font=font or _ui_font(11),
                padx=padx,
                pady=pady,
                cursor="hand2",
            )
            self._label.pack(padx=1, pady=1, fill="both", expand=True)

            for widget in (self, self._label):
                widget.bind("<Enter>", self._on_enter)
                widget.bind("<Leave>", self._on_leave)
                widget.bind("<Button-1>", self._on_press)
                widget.bind("<ButtonRelease-1>", self._on_release)

        def _on_enter(self, _event: Any = None) -> None:
            self._hovered = True
            self._label.configure(bg=self._hover_bg)

        def _on_leave(self, _event: Any = None) -> None:
            self._hovered = False
            self._label.configure(bg=self._bg)

        def _on_press(self, _event: Any = None) -> None:
            self._label.configure(bg=self._active_bg)
            if self._command is not None:
                self._command()

        def _on_release(self, _event: Any = None) -> None:
            self._label.configure(bg=self._hover_bg if self._hovered else self._bg)

        def configure_state(
            self,
            *,
            text: str | None = None,
            bg: str | None = None,
            fg: str | None = None,
            hover_bg: str | None = None,
            active_bg: str | None = None,
            border_color: str | None = None,
        ) -> None:
            if text is not None:
                self._label.configure(text=text)
            if bg is not None:
                self._bg = bg
                self._label.configure(bg=self._hover_bg if self._hovered else bg)
            if fg is not None:
                self._fg = fg
                self._label.configure(fg=fg)
            if hover_bg is not None:
                self._hover_bg = hover_bg
            if active_bg is not None:
                self._active_bg = active_bg
            if border_color is not None:
                self._border_color = border_color
                super().configure(bg=border_color)

    return _FlatButton


class BaseFlowUI:
    """Common interface implemented by both Tkinter GUI and Headless CLI UI."""

    def set_state(
        self,
        state: UIState,
        *,
        language_code: str | None = None,
        active_app: str | None = None,
        detail: str = "",
    ) -> None:
        raise NotImplementedError

    def notify_history_updated(self) -> None:
        raise NotImplementedError

    def run(self) -> None:
        raise NotImplementedError

    def stop(self) -> None:
        raise NotImplementedError


class HeadlessFlowUI(BaseFlowUI):
    """Interactive terminal fallback when running with `--no-ui` or without Tk."""

    def __init__(
        self,
        config: AppConfig,
        history_store: HistoryStore,
        on_manual_toggle: Callable[[], None],
        on_language_select: Callable[[str | None], None],
        on_quit: Callable[[], None],
        log_path: Path,
    ) -> None:
        self.config = config
        self.history_store = history_store
        self._on_manual_toggle = on_manual_toggle
        self._on_language_select = on_language_select
        self._on_quit = on_quit
        self.log_path = log_path
        self._stop_event = threading.Event()
        self._state = UIState.IDLE
        self._lang = "AUTO"
        self._app = "-"

    def set_state(
        self,
        state: UIState,
        *,
        language_code: str | None = None,
        active_app: str | None = None,
        detail: str = "",
    ) -> None:
        self._state = state
        if language_code is not None:
            self._lang = language_code.upper()
        if active_app is not None:
            self._app = active_app
        suffix = f" — {detail}" if detail else ""
        print(f"[Flow UI] State: {state.value} | Lang: {self._lang} | App: {self._app}{suffix}", flush=True)

    def notify_history_updated(self) -> None:
        latest = self.history_store.load_all(newest_first=True)
        if latest:
            rec = latest[0]
            print(f"[History #{rec.id}] ({rec.effective_language.upper()} @ {rec.active_app}) {rec.cleaned_text}", flush=True)

    def run(self) -> None:
        print("\n=== Flow Dictation (Headless CLI Mode) ===")
        print("Commands: [r] toggle record | [h] list history | [s <query>] search | [c] clear history | [q] quit")
        print(f"Debug log: {self.log_path}\n", flush=True)
        try:
            while not self._stop_event.is_set():
                try:
                    cmd = input("flow> ").strip()
                except EOFError:
                    self._stop_event.wait(0.5)
                    continue
                if not cmd:
                    continue
                low = cmd.lower()
                if low == "q":
                    break
                elif low == "r":
                    self._on_manual_toggle()
                elif low == "h":
                    for rec in self.history_store.load_all()[:15]:
                        print(f"  [{rec.timestamp_local}] ({rec.effective_language.upper()} | {rec.active_app}) {rec.cleaned_text}")
                elif low.startswith("s "):
                    query = cmd[2:].strip()
                    for rec in self.history_store.search(query=query)[:15]:
                        print(f"  [{rec.timestamp_local}] ({rec.effective_language.upper()} | {rec.active_app}) {rec.cleaned_text}")
                elif low == "c":
                    removed = self.history_store.clear()
                    print(f"Cleared {removed} entries.")
                else:
                    print("Unknown command. Use: r, h, s <query>, c, q")
        except KeyboardInterrupt:
            pass
        finally:
            self._on_quit()

    def stop(self) -> None:
        self._stop_event.set()


class TkFlowUI(BaseFlowUI):
    """Native-feel dark-mode floating status pill + History Companion window."""

    BG_ROOT = "#0B0F17"
    BG_SURFACE = "#131924"
    BG_ELEVATED = "#1B2332"
    BG_HOVER = "#242F42"
    BORDER = "#2A3548"
    FG_PRIMARY = "#F8FAFC"
    FG_SECONDARY = "#94A3B8"
    FG_MUTED = "#64748B"
    ACCENT = "#3B82F6"
    ACCENT_HOVER = "#2563EB"

    def __init__(
        self,
        config: AppConfig,
        history_store: HistoryStore,
        on_manual_toggle: Callable[[], None],
        on_language_select: Callable[[str | None], None],
        on_quit: Callable[[], None],
        log_path: Path,
    ) -> None:
        import tkinter as tk
        from tkinter import messagebox, ttk

        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self._FlatButton = _build_flat_button_class(tk)

        self.config = config
        self.history_store = history_store
        self._on_manual_toggle = on_manual_toggle
        self._on_language_select = on_language_select
        self._on_quit = on_quit
        self.log_path = log_path

        self._queue: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._records_cache: list[DictationRecord] = []
        self._selected_record: DictationRecord | None = None
        self._current_state = UIState.IDLE
        self._last_lang = (config.language.default_mode or "auto").upper()
        self._last_app = "Ready"
        self._pulse_phase = 0

        self.root = tk.Tk()
        self.root.title("Flow Dictation — History & Controls")
        self.root.geometry("860x580")
        self.root.minsize(680, 460)
        self.root.configure(bg=self.BG_ROOT)
        self.root.protocol("WM_DELETE_WINDOW", self._handle_main_window_close)

        self._configure_styles()
        self._build_main_window()

        self.pill: Any = None
        self._pill_visible = False
        if config.ui.show_floating_pill:
            self._build_floating_pill()
            self._pill_visible = True
            self._sync_overlay_button()

        if not config.ui.open_history_on_start:
            self.root.withdraw()

        self._refresh_history_list()
        self._poll_queue()
        self._animate_pulse()

    def _configure_styles(self) -> None:
        style = self.ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure(
            "TCombobox",
            fieldbackground=self.BG_ELEVATED,
            background=self.BG_ELEVATED,
            foreground=self.FG_PRIMARY,
            arrowcolor=self.FG_SECONDARY,
            bordercolor=self.BORDER,
            lightcolor=self.BORDER,
            darkcolor=self.BORDER,
            selectbackground=self.BG_ELEVATED,
            selectforeground=self.FG_PRIMARY,
            padding=(6, 4),
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", self.BG_ELEVATED)],
            foreground=[("readonly", self.FG_PRIMARY)],
            selectbackground=[("readonly", self.BG_ELEVATED)],
            selectforeground=[("readonly", self.FG_PRIMARY)],
            background=[("active", self.BG_HOVER), ("readonly", self.BG_ELEVATED)],
            arrowcolor=[("active", self.FG_PRIMARY)],
        )

        self.root.option_add("*TCombobox*Listbox.background", self.BG_ELEVATED)
        self.root.option_add("*TCombobox*Listbox.foreground", self.FG_PRIMARY)
        self.root.option_add("*TCombobox*Listbox.selectBackground", self.ACCENT)
        self.root.option_add("*TCombobox*Listbox.selectForeground", "#FFFFFF")
        self.root.option_add("*TCombobox*Listbox.font", _ui_font(11))

        style.configure(
            "Vertical.TScrollbar",
            background=self.BG_ELEVATED,
            troughcolor=self.BG_SURFACE,
            bordercolor=self.BG_SURFACE,
            lightcolor=self.BG_ELEVATED,
            darkcolor=self.BG_ELEVATED,
            arrowcolor=self.FG_SECONDARY,
            relief="flat",
        )
        style.map(
            "Vertical.TScrollbar",
            background=[("active", self.BG_HOVER), ("pressed", self.BORDER)],
        )

    def _build_floating_pill(self) -> None:
        tk = self.tk
        pill = tk.Toplevel(self.root)
        pill.overrideredirect(True)
        pill.attributes("-topmost", True)
        try:
            pill.attributes("-alpha", float(self.config.ui.pill_opacity))
        except Exception:
            pass
        pill.configure(bg=self.BORDER)

        inner = tk.Frame(pill, bg=self.BG_SURFACE, padx=10, pady=6)
        inner.pack(padx=1, pady=1, fill="both", expand=True)

        self.pill_canvas = tk.Canvas(inner, width=12, height=12, bg=self.BG_SURFACE, highlightthickness=0)
        self.pill_dot = self.pill_canvas.create_oval(
            1, 1, 11, 11, fill=_STATE_COLORS[self._current_state], outline=""
        )
        self.pill_canvas.pack(side="left", padx=(0, 7))

        self.pill_state_var = tk.StringVar(value=self._current_state.value)
        state_lbl = tk.Label(
            inner,
            textvariable=self.pill_state_var,
            bg=self.BG_SURFACE,
            fg=self.FG_PRIMARY,
            font=_ui_font(11, "bold"),
        )
        state_lbl.pack(side="left", padx=(0, 8))

        self.pill_lang_var = tk.StringVar(value=self._last_lang)
        lang_lbl = tk.Label(
            inner,
            textvariable=self.pill_lang_var,
            bg=self.BG_ELEVATED,
            fg="#93C5FD",
            font=_ui_font(9, "bold", mono=True),
            padx=5,
            pady=1,
        )
        lang_lbl.pack(side="left", padx=(0, 7))

        self.pill_app_var = tk.StringVar(value=self._last_app[:13])
        app_lbl = tk.Label(
            inner,
            textvariable=self.pill_app_var,
            bg=self.BG_SURFACE,
            fg=self.FG_SECONDARY,
            font=_ui_font(10),
            width=12,
            anchor="w",
        )
        app_lbl.pack(side="left", padx=(0, 8))

        self._FlatButton(
            inner,
            text="Rec",
            command=self._on_manual_toggle,
            bg=self.BG_ELEVATED,
            fg=self.FG_PRIMARY,
            hover_bg=self.BG_HOVER,
            border_color=self.BORDER,
            font=_ui_font(10, "bold"),
            padx=7,
            pady=2,
        ).pack(side="left", padx=(0, 5))

        self._FlatButton(
            inner,
            text="History",
            command=self._toggle_history_window,
            bg=self.BG_ELEVATED,
            fg=self.FG_PRIMARY,
            hover_bg=self.BG_HOVER,
            border_color=self.BORDER,
            font=_ui_font(10),
            padx=7,
            pady=2,
        ).pack(side="left")

        pill.update_idletasks()
        w = max(320, pill.winfo_reqwidth())
        h = max(34, pill.winfo_reqheight())
        screen_w = pill.winfo_screenwidth()
        screen_h = pill.winfo_screenheight()
        x = (screen_w - w) // 2
        y = max(40, screen_h - h - int(self.config.ui.pill_bottom_offset_px))
        pill.geometry(f"{w}x{h}+{x}+{y}")

        # Enable drag-to-reposition from any non-button area of the pill
        drag_state = {"x": 0, "y": 0}

        def _start_drag(event: Any) -> None:
            drag_state["x"] = event.x_root - pill.winfo_x()
            drag_state["y"] = event.y_root - pill.winfo_y()

        def _on_drag(event: Any) -> None:
            nx = event.x_root - drag_state["x"]
            ny = event.y_root - drag_state["y"]
            pill.geometry(f"+{nx}+{ny}")

        for drag_widget in (inner, self.pill_canvas, state_lbl, lang_lbl, app_lbl):
            drag_widget.bind("<Button-1>", _start_drag)
            drag_widget.bind("<B1-Motion>", _on_drag)

        self.pill = pill

    def _build_main_window(self) -> None:
        tk = self.tk

        # Header bar
        header = tk.Frame(self.root, bg=self.BG_SURFACE, padx=16, pady=12)
        header.pack(fill="x")
        tk.Frame(self.root, bg=self.BORDER, height=1).pack(fill="x")

        left_hdr = tk.Frame(header, bg=self.BG_SURFACE)
        left_hdr.pack(side="left", fill="x", expand=True)

        title_row = tk.Frame(left_hdr, bg=self.BG_SURFACE)
        title_row.pack(anchor="w")

        self.header_dot_canvas = tk.Canvas(title_row, width=12, height=12, bg=self.BG_SURFACE, highlightthickness=0)
        self.header_dot = self.header_dot_canvas.create_oval(
            1, 1, 11, 11, fill=_STATE_COLORS[UIState.IDLE], outline=""
        )
        self.header_dot_canvas.pack(side="left", padx=(0, 8))

        tk.Label(
            title_row,
            text="Flow Dictation",
            bg=self.BG_SURFACE,
            fg=self.FG_PRIMARY,
            font=_ui_font(15, "bold"),
        ).pack(side="left")

        self.status_banner_var = tk.StringVar(value="Idle — Hold Fn to dictate, double-tap Fn for hands-free")
        tk.Label(
            left_hdr,
            textvariable=self.status_banner_var,
            bg=self.BG_SURFACE,
            fg=self.FG_SECONDARY,
            font=_ui_font(11),
            anchor="w",
        ).pack(anchor="w", pady=(3, 0))

        right_hdr = tk.Frame(header, bg=self.BG_SURFACE)
        right_hdr.pack(side="right", padx=(12, 0))

        tk.Label(
            right_hdr,
            text="Language:",
            bg=self.BG_SURFACE,
            fg=self.FG_SECONDARY,
            font=_ui_font(10),
        ).pack(side="left", padx=(0, 5))

        lang_choices = ["auto"] + sorted(self.config.language.supported_languages.keys())
        self.lang_select_var = tk.StringVar(value=self.config.language.default_mode or "auto")
        lang_menu = self.ttk.Combobox(
            right_hdr,
            textvariable=self.lang_select_var,
            values=lang_choices,
            width=7,
            state="readonly",
            font=_ui_font(10),
        )
        lang_menu.pack(side="left", padx=(0, 8))
        lang_menu.bind("<<ComboboxSelected>>", self._handle_language_dropdown)

        self.record_btn = self._FlatButton(
            right_hdr,
            text="Start Recording",
            command=self._on_manual_toggle,
            bg=self.ACCENT,
            fg="#FFFFFF",
            hover_bg=self.ACCENT_HOVER,
            active_bg="#1D4ED8",
            border_color=self.ACCENT,
            font=_ui_font(11, "bold"),
            padx=11,
            pady=4,
        )
        self.record_btn.pack(side="left", padx=(0, 6))

        self.overlay_btn = self._FlatButton(
            right_hdr,
            text="Overlay",
            command=self._toggle_floating_pill,
            bg=self.BG_ELEVATED,
            fg=self.FG_PRIMARY,
            hover_bg=self.BG_HOVER,
            border_color=self.BORDER,
            font=_ui_font(10),
            padx=9,
            pady=4,
        )
        self.overlay_btn.pack(side="left", padx=(0, 6))

        self._FlatButton(
            right_hdr,
            text="Log",
            command=self._open_log_file,
            bg=self.BG_ELEVATED,
            fg=self.FG_PRIMARY,
            hover_bg=self.BG_HOVER,
            border_color=self.BORDER,
            font=_ui_font(10),
            padx=9,
            pady=4,
        ).pack(side="left", padx=(0, 6))

        self._FlatButton(
            right_hdr,
            text="Quit",
            command=self._quit_app,
            bg="#3B1822",
            fg="#FDA4AF",
            hover_bg="#4C1D2A",
            active_bg="#5C2434",
            border_color="#5C2434",
            font=_ui_font(10),
            padx=9,
            pady=4,
        ).pack(side="left")

        # Search & filter toolbar
        toolbar = tk.Frame(self.root, bg=self.BG_ROOT, padx=16, pady=10)
        toolbar.pack(fill="x")

        tk.Label(
            toolbar,
            text="Search:",
            bg=self.BG_ROOT,
            fg=self.FG_SECONDARY,
            font=_ui_font(11),
        ).pack(side="left", padx=(0, 6))

        search_wrap = tk.Frame(toolbar, bg=self.BORDER, padx=1, pady=1)
        search_wrap.pack(side="left", padx=(0, 12))
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._refresh_history_list())
        search_entry = tk.Entry(
            search_wrap,
            textvariable=self.search_var,
            bg=self.BG_ELEVATED,
            fg=self.FG_PRIMARY,
            insertbackground=self.FG_PRIMARY,
            selectbackground=self.ACCENT,
            selectforeground="#FFFFFF",
            relief="flat",
            highlightthickness=0,
            bd=0,
            font=_ui_font(11),
            width=26,
        )
        search_entry.pack(ipady=4, ipadx=6)

        tk.Label(
            toolbar,
            text="Filter:",
            bg=self.BG_ROOT,
            fg=self.FG_SECONDARY,
            font=_ui_font(11),
        ).pack(side="left", padx=(0, 6))

        self.filter_lang_var = tk.StringVar(value="all")
        filter_box = self.ttk.Combobox(
            toolbar,
            textvariable=self.filter_lang_var,
            values=["all"] + sorted(self.config.language.supported_languages.keys()),
            width=7,
            state="readonly",
            font=_ui_font(10),
        )
        filter_box.pack(side="left", padx=(0, 12))
        filter_box.bind("<<ComboboxSelected>>", lambda *_: self._refresh_history_list())

        self.count_var = tk.StringVar(value="0 entries")
        tk.Label(
            toolbar,
            textvariable=self.count_var,
            bg=self.BG_ELEVATED,
            fg=self.FG_SECONDARY,
            font=_ui_font(10),
            padx=8,
            pady=3,
        ).pack(side="left")

        self._FlatButton(
            toolbar,
            text="Clear",
            command=self._clear_history,
            bg=self.BG_ELEVATED,
            fg="#FCA5A5",
            hover_bg=self.BG_HOVER,
            border_color=self.BORDER,
            font=_ui_font(10),
            padx=10,
            pady=3,
        ).pack(side="right")

        # Main resizable split pane: left history list, right detail inspector
        body = tk.Frame(self.root, bg=self.BG_ROOT)
        body.pack(fill="both", expand=True, padx=16, pady=(0, 14))

        paned = tk.PanedWindow(
            body,
            orient="horizontal",
            sashwidth=5,
            bg=self.BG_ROOT,
            bd=0,
            relief="flat",
            sashrelief="flat",
        )
        paned.pack(fill="both", expand=True)

        left_border = tk.Frame(paned, bg=self.BORDER, padx=1, pady=1)
        left_pane = tk.Frame(left_border, bg=self.BG_SURFACE)
        left_pane.pack(fill="both", expand=True)

        self.history_listbox = tk.Listbox(
            left_pane,
            bg=self.BG_SURFACE,
            fg=self.FG_PRIMARY,
            selectbackground="#1E3A5F",
            selectforeground=self.FG_PRIMARY,
            activestyle="none",
            borderwidth=0,
            highlightthickness=0,
            font=_ui_font(11),
        )
        scrollbar = self.ttk.Scrollbar(left_pane, orient="vertical", command=self.history_listbox.yview)
        self.history_listbox.configure(yscrollcommand=scrollbar.set)
        self.history_listbox.pack(side="left", fill="both", expand=True, padx=(8, 4), pady=8)
        scrollbar.pack(side="right", fill="y", padx=(0, 2), pady=4)
        self.history_listbox.bind("<<ListboxSelect>>", self._on_history_select)

        paned.add(left_border, minsize=220, width=290, stretch="never")

        right_border = tk.Frame(paned, bg=self.BORDER, padx=1, pady=1)
        right_pane = tk.Frame(right_border, bg=self.BG_SURFACE, padx=14, pady=12)
        right_pane.pack(fill="both", expand=True)

        self.detail_meta_var = tk.StringVar(value="Select a dictation entry to inspect raw vs. cleaned text.")
        tk.Label(
            right_pane,
            textvariable=self.detail_meta_var,
            bg=self.BG_SURFACE,
            fg=self.FG_SECONDARY,
            font=_ui_font(10, mono=True),
            anchor="w",
            justify="left",
        ).pack(fill="x", pady=(0, 10))

        # Cleaned output card
        cleaned_hdr = tk.Frame(right_pane, bg=self.BG_SURFACE)
        cleaned_hdr.pack(fill="x")
        tk.Label(
            cleaned_hdr,
            text="Cleaned Output",
            bg=self.BG_SURFACE,
            fg="#93C5FD",
            font=_ui_font(11, "bold"),
        ).pack(side="left")
        self._FlatButton(
            cleaned_hdr,
            text="Copy Cleaned",
            command=self._copy_selected_cleaned,
            bg=self.BG_ELEVATED,
            fg=self.FG_PRIMARY,
            hover_bg=self.BG_HOVER,
            border_color=self.BORDER,
            font=_ui_font(10),
            padx=8,
            pady=2,
        ).pack(side="right")

        cleaned_card = tk.Frame(right_pane, bg=self.BORDER, padx=1, pady=1)
        cleaned_card.pack(fill="both", expand=True, pady=(5, 12))
        self.cleaned_text_widget = tk.Text(
            cleaned_card,
            height=8,
            bg=self.BG_ELEVATED,
            fg=self.FG_PRIMARY,
            insertbackground=self.FG_PRIMARY,
            selectbackground="#2563EB",
            selectforeground="#FFFFFF",
            relief="flat",
            highlightthickness=0,
            bd=0,
            wrap="word",
            font=_ui_font(12),
            spacing1=2,
            spacing2=3,
            padx=10,
            pady=8,
        )
        self.cleaned_text_widget.pack(fill="both", expand=True)

        # Raw transcript card
        raw_hdr = tk.Frame(right_pane, bg=self.BG_SURFACE)
        raw_hdr.pack(fill="x")
        tk.Label(
            raw_hdr,
            text="Raw Transcript",
            bg=self.BG_SURFACE,
            fg=self.FG_SECONDARY,
            font=_ui_font(11, "bold"),
        ).pack(side="left")
        self._FlatButton(
            raw_hdr,
            text="Delete Entry",
            command=self._delete_selected_entry,
            bg=self.BG_ELEVATED,
            fg="#FCA5A5",
            hover_bg=self.BG_HOVER,
            border_color=self.BORDER,
            font=_ui_font(10),
            padx=8,
            pady=2,
        ).pack(side="right", padx=(6, 0))
        self._FlatButton(
            raw_hdr,
            text="Copy Raw",
            command=self._copy_selected_raw,
            bg=self.BG_ELEVATED,
            fg=self.FG_PRIMARY,
            hover_bg=self.BG_HOVER,
            border_color=self.BORDER,
            font=_ui_font(10),
            padx=8,
            pady=2,
        ).pack(side="right")

        raw_card = tk.Frame(right_pane, bg=self.BORDER, padx=1, pady=1)
        raw_card.pack(fill="both", expand=True, pady=(5, 0))
        self.raw_text_widget = tk.Text(
            raw_card,
            height=6,
            bg=self.BG_ELEVATED,
            fg=self.FG_SECONDARY,
            insertbackground=self.FG_PRIMARY,
            selectbackground="#2563EB",
            selectforeground="#FFFFFF",
            relief="flat",
            highlightthickness=0,
            bd=0,
            wrap="word",
            font=_ui_font(11),
            spacing1=2,
            spacing2=3,
            padx=10,
            pady=8,
        )
        self.raw_text_widget.pack(fill="both", expand=True)

        paned.add(right_border, minsize=360, stretch="always")

    def set_state(
        self,
        state: UIState,
        *,
        language_code: str | None = None,
        active_app: str | None = None,
        detail: str = "",
    ) -> None:
        self._queue.put(
            (
                "state",
                {
                    "state": state,
                    "language_code": language_code,
                    "active_app": active_app,
                    "detail": detail,
                },
            )
        )

    def notify_history_updated(self) -> None:
        self._queue.put(("history", {}))

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self._queue.get_nowait()
                if kind == "state":
                    self._apply_state_ui(payload)
                elif kind == "history":
                    self._refresh_history_list(select_first=True)
                elif kind == "stop":
                    self.root.quit()
                    return
        except queue.Empty:
            pass
        self.root.after(60, self._poll_queue)

    def _apply_state_ui(self, payload: dict[str, Any]) -> None:
        state: UIState = payload["state"]
        self._current_state = state
        color = _STATE_COLORS.get(state, self.FG_MUTED)
        lang = payload.get("language_code")
        app = payload.get("active_app")
        detail = payload.get("detail") or ""

        if lang:
            self._last_lang = lang.upper()
        if app:
            self._last_app = app

        self.header_dot_canvas.itemconfig(self.header_dot, fill=color)

        if self.pill is not None:
            self.pill_state_var.set(state.value)
            self.pill_canvas.itemconfig(self.pill_dot, fill=color)
            if lang:
                self.pill_lang_var.set(self._last_lang)
            if app:
                self.pill_app_var.set(app[:13])

        banner = state.value
        if lang:
            banner += f"  |  Lang: {lang.upper()}"
        if app:
            banner += f"  |  App: {app}"
        if detail:
            banner += f"  —  {detail}"
        self.status_banner_var.set(banner)

        if state in (UIState.LISTENING_HOLD, UIState.LISTENING_HANDS_FREE):
            self.record_btn.configure_state(
                text="Stop Recording",
                bg="#DC2626",
                hover_bg="#B91C1C",
                active_bg="#991B1B",
                border_color="#DC2626",
            )
        else:
            self.record_btn.configure_state(
                text="Start Recording",
                bg=self.ACCENT,
                hover_bg=self.ACCENT_HOVER,
                active_bg="#1D4ED8",
                border_color=self.ACCENT,
            )

    def _animate_pulse(self) -> None:
        if self.pill is not None and self._current_state in (
            UIState.LISTENING_HOLD,
            UIState.LISTENING_HANDS_FREE,
            UIState.TRANSCRIBING,
            UIState.CLEANING,
        ):
            self._pulse_phase = (self._pulse_phase + 1) % 2
            base_color = _STATE_COLORS[self._current_state]
            self.pill_canvas.itemconfig(self.pill_dot, fill=base_color if self._pulse_phase == 0 else "#FFFFFF")
        elif self.pill is not None:
            self.pill_canvas.itemconfig(self.pill_dot, fill=_STATE_COLORS[self._current_state])
        self.root.after(350, self._animate_pulse)

    def _refresh_history_list(self, select_first: bool = False) -> None:
        records = self.history_store.search(
            query=self.search_var.get(),
            language=self.filter_lang_var.get(),
        )
        self._records_cache = records
        self.history_listbox.delete(0, "end")
        for rec in records:
            preview = rec.cleaned_text.replace("\n", " ")[:44]
            row = f"[{rec.timestamp_local[11:16]}] {rec.effective_language.upper()} · {rec.active_app[:12]} — {preview}"
            self.history_listbox.insert("end", row)
        self.count_var.set(f"{len(records)} entries (text-only)")
        if records and (select_first or self._selected_record is None):
            self.history_listbox.selection_clear(0, "end")
            self.history_listbox.selection_set(0)
            self._display_record(records[0])
        elif not records:
            self._selected_record = None
            self._set_text_box(self.cleaned_text_widget, "")
            self._set_text_box(self.raw_text_widget, "")
            self.detail_meta_var.set("No matching dictation entries.")

    def _on_history_select(self, _event: Any = None) -> None:
        selection = self.history_listbox.curselection()
        if not selection:
            return
        idx = selection[0]
        if 0 <= idx < len(self._records_cache):
            self._display_record(self._records_cache[idx])

    def _display_record(self, rec: DictationRecord) -> None:
        self._selected_record = rec
        override_tag = f" | Override: {rec.override_phrase}" if rec.language_overridden else ""
        fb_tag = " (fallback raw)" if rec.ollama_fallback else ""
        meta = (
            f"{rec.timestamp_local}  |  App: {rec.active_app}  |  Lang: {rec.effective_language.upper()} "
            f"(detected: {rec.detected_language or '?'}{override_tag})\n"
            f"STT: {rec.stt_engine} ({rec.stt_ms} ms)  |  Ollama: {rec.ollama_model} ({rec.ollama_ms} ms){fb_tag}"
        )
        self.detail_meta_var.set(meta)
        self._set_text_box(self.cleaned_text_widget, rec.cleaned_text)
        self._set_text_box(self.raw_text_widget, rec.raw_text)

    @staticmethod
    def _set_text_box(widget: Any, value: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", value)
        widget.configure(state="disabled")

    def _copy_selected_cleaned(self) -> None:
        if self._selected_record:
            copy_to_clipboard(self._selected_record.cleaned_text)
            self.status_banner_var.set("Copied cleaned text to clipboard.")

    def _copy_selected_raw(self) -> None:
        if self._selected_record:
            copy_to_clipboard(self._selected_record.raw_text)
            self.status_banner_var.set("Copied raw transcript to clipboard.")

    def _delete_selected_entry(self) -> None:
        if self._selected_record:
            self.history_store.delete(self._selected_record.id)
            self._selected_record = None
            self._refresh_history_list(select_first=True)

    def _clear_history(self) -> None:
        if self.messagebox.askyesno("Clear Dictation History", "Delete all saved text history entries?"):
            self.history_store.clear()
            self._selected_record = None
            self._refresh_history_list()

    def _handle_language_dropdown(self, _event: Any = None) -> None:
        choice = self.lang_select_var.get()
        self._last_lang = choice.upper()
        self._on_language_select(None if choice == "auto" else choice)
        if self.pill is not None:
            self.pill_lang_var.set(self._last_lang)

    def _sync_overlay_button(self) -> None:
        if self._pill_visible:
            self.overlay_btn.configure_state(
                bg=self.BG_HOVER,
                fg="#93C5FD",
                border_color=self.ACCENT,
            )
        else:
            self.overlay_btn.configure_state(
                bg=self.BG_ELEVATED,
                fg=self.FG_PRIMARY,
                border_color=self.BORDER,
            )

    def _toggle_floating_pill(self) -> None:
        if self.pill is None:
            self._build_floating_pill()
            self._pill_visible = True
        elif self._pill_visible:
            self.pill.withdraw()
            self._pill_visible = False
        else:
            self.pill.deiconify()
            self.pill.lift()
            self._pill_visible = True
        self._sync_overlay_button()

    def _toggle_history_window(self) -> None:
        if self.root.state() == "withdrawn":
            self.root.deiconify()
            self.root.lift()
        else:
            self.root.withdraw()

    def _handle_main_window_close(self) -> None:
        # Keep app alive via floating pill when pill is visible; otherwise quit.
        if self.pill is not None and self._pill_visible:
            self.root.withdraw()
        else:
            self._quit_app()

    def _open_log_file(self) -> None:
        try:
            system = platform.system()
            if system == "Darwin":
                subprocess.Popen(["open", str(self.log_path)])
            elif system == "Windows":
                os.startfile(str(self.log_path))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", str(self.log_path)])
        except Exception as exc:
            log_event(logger, "open_log_failed", level=logging.WARNING, error=str(exc))

    def _quit_app(self) -> None:
        self._on_quit()
        self.root.quit()

    def run(self) -> None:
        try:
            self.root.mainloop()
        finally:
            self._on_quit()

    def stop(self) -> None:
        self._queue.put(("stop", {}))


def create_ui(
    config: AppConfig,
    history_store: HistoryStore,
    on_manual_toggle: Callable[[], None],
    on_language_select: Callable[[str | None], None],
    on_quit: Callable[[], None],
    log_path: Path,
    headless: bool = False,
) -> BaseFlowUI:
    """Instantiate the Tkinter UI, falling back cleanly to Headless CLI if unavailable."""
    if headless or not config.ui.enabled:
        log_event(logger, "ui_mode_selected", mode="headless_cli")
        return HeadlessFlowUI(config, history_store, on_manual_toggle, on_language_select, on_quit, log_path)

    try:
        ui = TkFlowUI(config, history_store, on_manual_toggle, on_language_select, on_quit, log_path)
        log_event(logger, "ui_mode_selected", mode="tkinter_macos")
        return ui
    except Exception as exc:
        log_event(
            logger,
            "ui_tk_unavailable_fallback",
            level=logging.WARNING,
            error=str(exc),
            hint="Falling back to headless CLI mode.",
        )
        return HeadlessFlowUI(config, history_store, on_manual_toggle, on_language_select, on_quit, log_path)
