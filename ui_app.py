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
import queue
import subprocess
import sys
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
    UIState.IDLE: "#6B7280",
    UIState.LISTENING_HOLD: "#EF4444",
    UIState.LISTENING_HANDS_FREE: "#F97316",
    UIState.TRANSCRIBING: "#3B82F6",
    UIState.CLEANING: "#8B5CF6",
    UIState.PASTED: "#10B981",
    UIState.ERROR: "#F43F5E",
}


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

    BG_ROOT = "#0E1015"
    BG_SURFACE = "#171A21"
    BG_ELEVATED = "#1F2430"
    BORDER = "#2C3344"
    FG_PRIMARY = "#F3F4F6"
    FG_SECONDARY = "#9CA3AF"
    ACCENT = "#3B82F6"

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
        self._pulse_phase = 0

        self.root = tk.Tk()
        self.root.title("Flow Dictation — History & Controls")
        self.root.geometry("920x600")
        self.root.minsize(740, 480)
        self.root.configure(bg=self.BG_ROOT)
        self.root.protocol("WM_DELETE_WINDOW", self._handle_main_window_close)

        self._configure_styles()
        self._build_main_window()

        self.pill: Any = None
        if config.ui.show_floating_pill:
            self._build_floating_pill()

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
        style.configure("TCombobox", fieldbackground=self.BG_ELEVATED, background=self.BG_ELEVATED, foreground=self.FG_PRIMARY)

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

        inner = tk.Frame(pill, bg="#12141B", padx=14, pady=8)
        inner.pack(padx=1, pady=1, fill="both", expand=True)

        self.pill_canvas = tk.Canvas(inner, width=14, height=14, bg="#12141B", highlightthickness=0)
        self.pill_dot = self.pill_canvas.create_oval(2, 2, 12, 12, fill=_STATE_COLORS[UIState.IDLE], outline="")
        self.pill_canvas.pack(side="left", padx=(0, 8))

        self.pill_state_var = tk.StringVar(value=UIState.IDLE.value)
        tk.Label(
            inner,
            textvariable=self.pill_state_var,
            bg="#12141B",
            fg=self.FG_PRIMARY,
            font=("SF Pro Text", 12, "bold"),
        ).pack(side="left", padx=(0, 10))

        self.pill_lang_var = tk.StringVar(value="AUTO")
        tk.Label(
            inner,
            textvariable=self.pill_lang_var,
            bg="#232938",
            fg="#93C5FD",
            font=("SF Mono", 10, "bold"),
            padx=6,
            pady=2,
        ).pack(side="left", padx=(0, 8))

        self.pill_app_var = tk.StringVar(value="Ready")
        tk.Label(
            inner,
            textvariable=self.pill_app_var,
            bg="#12141B",
            fg=self.FG_SECONDARY,
            font=("SF Pro Text", 11),
            width=18,
            anchor="w",
        ).pack(side="left", padx=(0, 8))

        tk.Button(
            inner,
            text="Rec",
            command=self._on_manual_toggle,
            bg="#252B3B",
            fg=self.FG_PRIMARY,
            activebackground="#374151",
            activeforeground=self.FG_PRIMARY,
            relief="flat",
            font=("SF Pro Text", 10, "bold"),
            padx=8,
            pady=2,
            cursor="hand2",
        ).pack(side="left", padx=(0, 6))

        tk.Button(
            inner,
            text="History",
            command=self._toggle_history_window,
            bg="#252B3B",
            fg=self.FG_PRIMARY,
            activebackground="#374151",
            activeforeground=self.FG_PRIMARY,
            relief="flat",
            font=("SF Pro Text", 10),
            padx=8,
            pady=2,
            cursor="hand2",
        ).pack(side="left")

        pill.update_idletasks()
        w = max(430, pill.winfo_reqwidth())
        h = max(38, pill.winfo_reqheight())
        screen_w = pill.winfo_screenwidth()
        screen_h = pill.winfo_screenheight()
        x = (screen_w - w) // 2
        y = max(40, screen_h - h - int(self.config.ui.pill_bottom_offset_px))
        pill.geometry(f"{w}x{h}+{x}+{y}")

        # Enable drag-to-reposition on the pill
        drag_state = {"x": 0, "y": 0}

        def _start_drag(event: Any) -> None:
            drag_state["x"] = event.x
            drag_state["y"] = event.y

        def _on_drag(event: Any) -> None:
            nx = pill.winfo_x() + (event.x - drag_state["x"])
            ny = pill.winfo_y() + (event.y - drag_state["y"])
            pill.geometry(f"+{nx}+{ny}")

        inner.bind("<Button-1>", _start_drag)
        inner.bind("<B1-Motion>", _on_drag)
        self.pill = pill

    def _build_main_window(self) -> None:
        tk = self.tk

        # Header bar
        header = tk.Frame(self.root, bg=self.BG_SURFACE, padx=16, pady=12)
        header.pack(fill="x")

        left_hdr = tk.Frame(header, bg=self.BG_SURFACE)
        left_hdr.pack(side="left")

        tk.Label(
            left_hdr,
            text="Flow Dictation",
            bg=self.BG_SURFACE,
            fg=self.FG_PRIMARY,
            font=("SF Pro Display", 16, "bold"),
        ).pack(anchor="w")

        self.status_banner_var = tk.StringVar(value="Idle — Hold Fn to dictate, double-tap Fn for hands-free")
        tk.Label(
            left_hdr,
            textvariable=self.status_banner_var,
            bg=self.BG_SURFACE,
            fg=self.FG_SECONDARY,
            font=("SF Pro Text", 11),
        ).pack(anchor="w", pady=(2, 0))

        right_hdr = tk.Frame(header, bg=self.BG_SURFACE)
        right_hdr.pack(side="right")

        tk.Label(right_hdr, text="Language:", bg=self.BG_SURFACE, fg=self.FG_SECONDARY, font=("SF Pro Text", 11)).pack(
            side="left", padx=(0, 6)
        )
        lang_choices = ["auto"] + sorted(self.config.language.supported_languages.keys())
        self.lang_select_var = tk.StringVar(value=self.config.language.default_mode or "auto")
        lang_menu = self.ttk.Combobox(
            right_hdr,
            textvariable=self.lang_select_var,
            values=lang_choices,
            width=8,
            state="readonly",
        )
        lang_menu.pack(side="left", padx=(0, 10))
        lang_menu.bind("<<ComboboxSelected>>", self._handle_language_dropdown)

        self.record_btn = tk.Button(
            right_hdr,
            text="Start Recording",
            command=self._on_manual_toggle,
            bg=self.ACCENT,
            fg="#FFFFFF",
            activebackground="#2563EB",
            activeforeground="#FFFFFF",
            relief="flat",
            font=("SF Pro Text", 11, "bold"),
            padx=12,
            pady=5,
            cursor="hand2",
        )
        self.record_btn.pack(side="left", padx=(0, 8))

        tk.Button(
            right_hdr,
            text="Open Log",
            command=self._open_log_file,
            bg=self.BG_ELEVATED,
            fg=self.FG_PRIMARY,
            relief="flat",
            font=("SF Pro Text", 11),
            padx=10,
            pady=5,
            cursor="hand2",
        ).pack(side="left", padx=(0, 8))

        tk.Button(
            right_hdr,
            text="Quit",
            command=self._quit_app,
            bg="#3F1D2B",
            fg="#FDA4AF",
            relief="flat",
            font=("SF Pro Text", 11),
            padx=10,
            pady=5,
            cursor="hand2",
        ).pack(side="left")

        # Search & filter toolbar
        toolbar = tk.Frame(self.root, bg=self.BG_ROOT, padx=16, pady=10)
        toolbar.pack(fill="x")

        tk.Label(toolbar, text="Search history:", bg=self.BG_ROOT, fg=self.FG_SECONDARY, font=("SF Pro Text", 11)).pack(
            side="left", padx=(0, 8)
        )
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._refresh_history_list())
        search_entry = tk.Entry(
            toolbar,
            textvariable=self.search_var,
            bg=self.BG_ELEVATED,
            fg=self.FG_PRIMARY,
            insertbackground=self.FG_PRIMARY,
            relief="flat",
            font=("SF Pro Text", 12),
            width=34,
        )
        search_entry.pack(side="left", ipady=4, padx=(0, 12))

        tk.Label(toolbar, text="Filter lang:", bg=self.BG_ROOT, fg=self.FG_SECONDARY, font=("SF Pro Text", 11)).pack(
            side="left", padx=(0, 6)
        )
        self.filter_lang_var = tk.StringVar(value="all")
        filter_box = self.ttk.Combobox(
            toolbar,
            textvariable=self.filter_lang_var,
            values=["all"] + sorted(self.config.language.supported_languages.keys()),
            width=8,
            state="readonly",
        )
        filter_box.pack(side="left", padx=(0, 12))
        filter_box.bind("<<ComboboxSelected>>", lambda *_: self._refresh_history_list())

        self.count_var = tk.StringVar(value="0 entries (text-only)")
        tk.Label(toolbar, textvariable=self.count_var, bg=self.BG_ROOT, fg=self.FG_SECONDARY, font=("SF Pro Text", 11)).pack(
            side="left"
        )

        tk.Button(
            toolbar,
            text="Clear History",
            command=self._clear_history,
            bg=self.BG_ELEVATED,
            fg="#FCA5A5",
            relief="flat",
            font=("SF Pro Text", 10),
            padx=10,
            pady=4,
            cursor="hand2",
        ).pack(side="right")

        # Main split pane: left history list, right detail inspector
        body = tk.Frame(self.root, bg=self.BG_ROOT)
        body.pack(fill="both", expand=True, padx=16, pady=(0, 14))

        left_pane = tk.Frame(body, bg=self.BG_SURFACE, width=330)
        left_pane.pack(side="left", fill="both", expand=False, padx=(0, 12))
        left_pane.pack_propagate(False)

        self.history_listbox = tk.Listbox(
            left_pane,
            bg=self.BG_SURFACE,
            fg=self.FG_PRIMARY,
            selectbackground="#25324D",
            selectforeground="#FFFFFF",
            activestyle="none",
            borderwidth=0,
            highlightthickness=0,
            font=("SF Pro Text", 11),
        )
        scrollbar = tk.Scrollbar(left_pane, command=self.history_listbox.yview)
        self.history_listbox.configure(yscrollcommand=scrollbar.set)
        self.history_listbox.pack(side="left", fill="both", expand=True, padx=6, pady=6)
        scrollbar.pack(side="right", fill="y")
        self.history_listbox.bind("<<ListboxSelect>>", self._on_history_select)

        right_pane = tk.Frame(body, bg=self.BG_SURFACE, padx=14, pady=12)
        right_pane.pack(side="right", fill="both", expand=True)

        self.detail_meta_var = tk.StringVar(value="Select a dictation entry to inspect raw vs. cleaned text.")
        tk.Label(
            right_pane,
            textvariable=self.detail_meta_var,
            bg=self.BG_SURFACE,
            fg=self.FG_SECONDARY,
            font=("SF Mono", 10),
            anchor="w",
            justify="left",
        ).pack(fill="x", pady=(0, 8))

        # Cleaned output box
        cleaned_hdr = tk.Frame(right_pane, bg=self.BG_SURFACE)
        cleaned_hdr.pack(fill="x")
        tk.Label(
            cleaned_hdr,
            text="Cleaned Output (Final Pasted Text)",
            bg=self.BG_SURFACE,
            fg="#93C5FD",
            font=("SF Pro Text", 11, "bold"),
        ).pack(side="left")
        tk.Button(
            cleaned_hdr,
            text="Copy Cleaned",
            command=self._copy_selected_cleaned,
            bg=self.BG_ELEVATED,
            fg=self.FG_PRIMARY,
            relief="flat",
            font=("SF Pro Text", 10),
            padx=8,
            pady=2,
            cursor="hand2",
        ).pack(side="right")

        self.cleaned_text_widget = tk.Text(
            right_pane,
            height=9,
            bg=self.BG_ELEVATED,
            fg=self.FG_PRIMARY,
            relief="flat",
            wrap="word",
            font=("SF Pro Text", 12),
            padx=10,
            pady=8,
        )
        self.cleaned_text_widget.pack(fill="both", expand=True, pady=(4, 12))

        # Raw transcript box
        raw_hdr = tk.Frame(right_pane, bg=self.BG_SURFACE)
        raw_hdr.pack(fill="x")
        tk.Label(
            raw_hdr,
            text="Raw Whisper Transcript (Spoken Input)",
            bg=self.BG_SURFACE,
            fg=self.FG_SECONDARY,
            font=("SF Pro Text", 11, "bold"),
        ).pack(side="left")
        tk.Button(
            raw_hdr,
            text="Delete Entry",
            command=self._delete_selected_entry,
            bg=self.BG_ELEVATED,
            fg="#FCA5A5",
            relief="flat",
            font=("SF Pro Text", 10),
            padx=8,
            pady=2,
            cursor="hand2",
        ).pack(side="right", padx=(6, 0))
        tk.Button(
            raw_hdr,
            text="Copy Raw",
            command=self._copy_selected_raw,
            bg=self.BG_ELEVATED,
            fg=self.FG_PRIMARY,
            relief="flat",
            font=("SF Pro Text", 10),
            padx=8,
            pady=2,
            cursor="hand2",
        ).pack(side="right")

        self.raw_text_widget = tk.Text(
            right_pane,
            height=6,
            bg=self.BG_ELEVATED,
            fg="#D1D5DB",
            relief="flat",
            wrap="word",
            font=("SF Pro Text", 11),
            padx=10,
            pady=8,
        )
        self.raw_text_widget.pack(fill="both", expand=True, pady=(4, 0))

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
        color = _STATE_COLORS.get(state, "#6B7280")
        lang = payload.get("language_code")
        app = payload.get("active_app")
        detail = payload.get("detail") or ""

        if self.pill is not None:
            self.pill_state_var.set(state.value)
            self.pill_canvas.itemconfig(self.pill_dot, fill=color)
            if lang:
                self.pill_lang_var.set(lang.upper())
            if app:
                self.pill_app_var.set(app[:20])

        banner = state.value
        if lang:
            banner += f"  |  Lang: {lang.upper()}"
        if app:
            banner += f"  |  App: {app}"
        if detail:
            banner += f"  —  {detail}"
        self.status_banner_var.set(banner)

        if state in (UIState.LISTENING_HOLD, UIState.LISTENING_HANDS_FREE):
            self.record_btn.configure(text="Stop Recording", bg="#DC2626")
        else:
            self.record_btn.configure(text="Start Recording", bg=self.ACCENT)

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
        self._on_language_select(None if choice == "auto" else choice)
        if self.pill is not None:
            self.pill_lang_var.set(choice.upper())

    def _toggle_history_window(self) -> None:
        if self.root.state() == "withdrawn":
            self.root.deiconify()
            self.root.lift()
        else:
            self.root.withdraw()

    def _handle_main_window_close(self) -> None:
        # Keep app alive via floating pill when pill is visible; otherwise quit.
        if self.pill is not None:
            self.root.withdraw()
        else:
            self._quit_app()

    def _open_log_file(self) -> None:
        try:
            subprocess.Popen(["open", str(self.log_path)])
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
