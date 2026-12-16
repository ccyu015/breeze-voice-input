"""Non-focus-stealing floating status pill (HUD) for Windows Push-to-Talk."""
from __future__ import annotations

import ctypes
import logging
import queue
import threading
import tkinter as tk

logger = logging.getLogger("ptt.hud")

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


class FloatingHUD:
    """Thread-safe floating pill that NEVER steals keyboard focus from active apps."""

    def __init__(self, enabled: bool = True) -> None:
        self._enabled = enabled
        self._queue: queue.Queue[tuple[str, dict]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._started = threading.Event()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._tk_main, name="ptt-hud", daemon=True)
        self._thread.start()
        self._started.wait(timeout=2.0)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        if not enabled:
            self.hide()

    def show(
        self,
        text: str,
        bg: str = "#1E1E2E",
        accent: str = "#FF5555",
        auto_hide_ms: int | None = None,
    ) -> None:
        if not self._enabled:
            return
        self._queue.put(
            (
                "show",
                {"text": text, "bg": bg, "accent": accent, "auto_hide_ms": auto_hide_ms},
            )
        )

    def hide(self) -> None:
        self._queue.put(("hide", {}))

    def stop(self) -> None:
        self._queue.put(("quit", {}))

    def _tk_main(self) -> None:
        try:
            root = tk.Tk()
            root.withdraw()
            root.overrideredirect(True)
            root.attributes("-topmost", True)
            root.attributes("-alpha", 0.92)
            root.configure(bg="#1E1E2E")

            frame = tk.Frame(root, bg="#1E1E2E", highlightbackground="#FF5555", highlightthickness=2, padx=14, pady=7)
            frame.pack(fill="both", expand=True)

            label = tk.Label(
                frame,
                text="",
                fg="#F8F8F2",
                bg="#1E1E2E",
                font=("Microsoft JhengHei UI", 11, "bold"),
            )
            label.pack()

            root.update_idletasks()
            hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
            ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(
                hwnd,
                GWL_EXSTYLE,
                ex_style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST | WS_EX_LAYERED,
            )

            hide_after_id: list[str | None] = [None]

            def _do_hide() -> None:
                hide_after_id[0] = None
                try:
                    user32.ShowWindow(hwnd, SW_HIDE)
                    root.withdraw()
                except Exception:
                    pass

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

                root.configure(bg=bg)
                frame.configure(bg=bg, highlightbackground=accent)
                label.configure(text=text, bg=bg)
                root.update_idletasks()

                w = root.winfo_reqwidth()
                h = root.winfo_reqheight()
                sw = root.winfo_screenwidth()
                sh = root.winfo_screenheight()
                x = (sw - w) // 2
                y = sh - h - 76
                root.geometry(f"{w}x{h}+{x}+{y}")

                user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
                user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)

                auto_ms = payload.get("auto_hide_ms")
                if auto_ms:
                    hide_after_id[0] = root.after(int(auto_ms), _do_hide)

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
                root.after(30, _poll)

            self._started.set()
            root.after(30, _poll)
            root.mainloop()
        except Exception:
            logger.exception("HUD thread exited unexpectedly")
            self._started.set()
