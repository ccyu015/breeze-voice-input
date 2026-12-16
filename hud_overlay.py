"""Non-focus-stealing floating status pill (HUD) with Gemini-style live audio waveform."""
from __future__ import annotations

import ctypes
import logging
import math
import queue
import threading
import time
import tkinter as tk

logger = logging.getLogger("breeze.hud")

GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008
WS_EX_LAYERED = 0x00080000
SW_SHOWNOACTIVATE = 4
SW_HIDE = 0
HWND_TOPMOST = -1
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010

user32 = ctypes.windll.user32

# Symmetric Gemini / Wispr Flow-style 7-bar bell curve weights & phase offsets
_BAR_WEIGHTS = (0.38, 0.68, 0.92, 1.00, 0.92, 0.68, 0.38)
_BAR_PHASES = (0.0, 0.9, 1.8, 2.7, 1.8, 0.9, 0.0)


class FloatingHUD:
    """Thread-safe floating pill that NEVER steals keyboard focus from active apps."""

    def __init__(self, enabled: bool = True) -> None:
        self._enabled = enabled
        self._queue: queue.Queue[tuple[str, dict]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._started = threading.Event()
        self._live_level: float = 0.0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._tk_main, name="breeze-hud", daemon=True)
        self._thread.start()
        self._started.wait(timeout=2.0)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        if not enabled:
            self.hide()

    def set_level(self, level: float) -> None:
        """Update live microphone amplitude [0.0, 1.0] for the Canvas waveform bars."""
        self._live_level = max(0.0, min(1.0, float(level)))

    def show(
        self,
        text: str,
        bg: str = "#1E1E2E",
        accent: str = "#FF5555",
        auto_hide_ms: int | None = None,
        waveform: bool = False,
    ) -> None:
        if not self._enabled:
            return
        self._queue.put(
            (
                "show",
                {
                    "text": text,
                    "bg": bg,
                    "accent": accent,
                    "auto_hide_ms": auto_hide_ms,
                    "waveform": waveform,
                },
            )
        )

    def hide(self) -> None:
        self._live_level = 0.0
        self._queue.put(("hide", {}))

    def stop(self) -> None:
        self._queue.put(("quit", {}))
        if self._thread and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.5)

    def _tk_main(self) -> None:
        try:
            root = tk.Tk()
            root.withdraw()
            root.overrideredirect(True)
            root.attributes("-topmost", True)
            root.attributes("-alpha", 0.94)
            root.configure(bg="#1E1E2E")

            frame = tk.Frame(
                root,
                bg="#1E1E2E",
                highlightbackground="#FF5555",
                highlightthickness=2,
                padx=14,
                pady=7,
            )
            frame.pack(fill="both", expand=True)

            # Gemini-style centered symmetric rounded vertical pill bars
            canvas_w = 50
            canvas_h = 22
            wave_canvas = tk.Canvas(
                frame,
                width=canvas_w,
                height=canvas_h,
                bg="#1E1E2E",
                highlightthickness=0,
                bd=0,
            )
            bar_ids: list[int] = []
            spacing = 6
            start_x = (canvas_w - (len(_BAR_WEIGHTS) - 1) * spacing) // 2
            mid_y = canvas_h / 2.0
            for i in range(len(_BAR_WEIGHTS)):
                x = start_x + i * spacing
                bar_id = wave_canvas.create_line(
                    x,
                    mid_y - 2,
                    x,
                    mid_y + 2,
                    fill="#FF5555",
                    width=3,
                    capstyle=tk.ROUND,
                )
                bar_ids.append(bar_id)

            label = tk.Label(
                frame,
                text="",
                fg="#F8F8F2",
                bg="#1E1E2E",
                font=("Microsoft JhengHei UI", 11, "bold"),
            )
            label.pack(side="left")

            root.update_idletasks()
            hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
            ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(
                hwnd,
                GWL_EXSTYLE,
                ex_style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST | WS_EX_LAYERED,
            )

            hide_after_id: list[str | None] = [None]
            wave_visible = [False]
            wave_accent = ["#FF5555"]
            smooth_heights = [2.0] * len(_BAR_WEIGHTS)
            last_size = [0, 0]

            def _do_hide() -> None:
                hide_after_id[0] = None
                wave_visible[0] = False
                try:
                    wave_canvas.pack_forget()
                    user32.ShowWindow(hwnd, SW_HIDE)
                    root.withdraw()
                except Exception:
                    pass

            def _reposition_if_needed() -> None:
                root.update_idletasks()
                w = root.winfo_reqwidth()
                h = root.winfo_reqheight()
                if abs(w - last_size[0]) >= 6 or h != last_size[1]:
                    last_size[0], last_size[1] = w, h
                    sw = root.winfo_screenwidth()
                    sh = root.winfo_screenheight()
                    x = (sw - w) // 2
                    y = sh - h - 76
                    root.geometry(f"{w}x{h}+{x}+{y}")

            def _do_show(payload: dict) -> None:
                if hide_after_id[0] is not None:
                    try:
                        root.after_cancel(hide_after_id[0])
                    except Exception:
                        pass
                    hide_after_id[0] = None

                bg = payload.get("bg", "#1E1E2E")
                accent = payload.get("accent", "#FF5555")
                text = payload.get("text", "")
                want_wave = bool(payload.get("waveform", False))

                root.configure(bg=bg)
                frame.configure(bg=bg, highlightbackground=accent)
                wave_canvas.configure(bg=bg)
                label.configure(text=text, bg=bg)

                if accent != wave_accent[0]:
                    wave_accent[0] = accent
                    for bid in bar_ids:
                        wave_canvas.itemconfigure(bid, fill=accent)

                if want_wave and not wave_visible[0]:
                    wave_canvas.pack(side="left", before=label, padx=(0, 8))
                    wave_visible[0] = True
                elif not want_wave and wave_visible[0]:
                    wave_canvas.pack_forget()
                    wave_visible[0] = False

                _reposition_if_needed()
                user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
                user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)

                auto_ms = payload.get("auto_hide_ms")
                if auto_ms:
                    hide_after_id[0] = root.after(int(auto_ms), _do_hide)

            def _animate_waveform() -> None:
                if not wave_visible[0]:
                    return
                lvl = self._live_level
                t = time.perf_counter() * 9.5
                max_half = (canvas_h / 2.0) - 2.0
                for i, (bid, weight, phase) in enumerate(zip(bar_ids, _BAR_WEIGHTS, _BAR_PHASES)):
                    # Subtle organic breathing + lively voice response
                    wave_mod = 0.72 + 0.28 * math.sin(t + phase)
                    idle_half = 1.8 + 0.7 * math.sin(t * 0.45 + phase)
                    target_half = idle_half + (max_half - 2.0) * (lvl ** 0.85) * weight * wave_mod
                    smooth_heights[i] = 0.45 * target_half + 0.55 * smooth_heights[i]
                    hh = max(1.5, min(max_half, smooth_heights[i]))
                    x = start_x + i * spacing
                    wave_canvas.coords(bid, x, mid_y - hh, x, mid_y + hh)

            def _poll() -> None:
                try:
                    while True:
                        cmd, payload = self._queue.get_nowait()
                        if cmd == "quit":
                            root.destroy()
                            return
                        if cmd == "hide":
                            _do_hide()
                        elif cmd == "show":
                            _do_show(payload)
                except queue.Empty:
                    pass
                _animate_waveform()
                root.after(35, _poll)

            self._started.set()
            root.after(35, _poll)
            root.mainloop()
        except Exception:
            logger.exception("HUD thread exited unexpectedly")
            self._started.set()
