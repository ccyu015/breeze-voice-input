"""Win32 low-level global hotkey hook for voice input (zero polling, optional suppression)."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import logging
import queue
import threading
import time
from typing import Callable

logger = logging.getLogger("breeze.hotkey")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_QUIT = 0x0012
LLKHF_INJECTED = 0x10
VK_ESCAPE = 0x1B

# Supported key names -> Windows Virtual-Key codes
VK_MAP: dict[str, set[int]] = {
    "right_alt": {0xA5},          # VK_RMENU
    "left_alt": {0xA4},           # VK_LMENU
    "alt": {0xA4, 0xA5},
    "right_ctrl": {0xA3},         # VK_RCONTROL
    "left_ctrl": {0xA2},          # VK_LCONTROL
    "ctrl": {0xA2, 0xA3},
    "right_shift": {0xA1},        # VK_RSHIFT
    "left_shift": {0xA0},         # VK_LSHIFT
    "shift": {0xA0, 0xA1},
    "win": {0x5B, 0x5C},          # VK_LWIN, VK_RWIN
    "left_win": {0x5B},
    "right_win": {0x5C},
    "caps_lock": {0x14},          # VK_CAPITAL
    "scroll_lock": {0x91},        # VK_SCROLL
    "pause": {0x13},              # VK_PAUSE
    "insert": {0x2D},             # VK_INSERT
    "space": {0x20},
    "f1": {0x70}, "f2": {0x71}, "f3": {0x72}, "f4": {0x73},
    "f5": {0x74}, "f6": {0x75}, "f7": {0x76}, "f8": {0x77},
    "f9": {0x78}, "f10": {0x79}, "f11": {0x7A}, "f12": {0x7B},
    "f13": {0x7C}, "f14": {0x7D}, "f15": {0x7E},
}

HOTKEY_PRESETS: list[tuple[str, str]] = [
    ("right_alt", "Right Alt（右 Alt）"),
    ("f9", "F9"),
    ("f8", "F8"),
    ("caps_lock", "CapsLock"),
    ("ctrl+win", "Ctrl + Win"),
    ("right_ctrl", "Right Ctrl（右 Ctrl）"),
]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK

user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT

user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL

user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL

user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostThreadMessageW.restype = wintypes.BOOL

kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE


def parse_hotkey(spec: str) -> list[set[int]]:
    """Parse hotkey string like 'right_alt' or 'ctrl+win' into required VK groups."""
    parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
    if not parts:
        return [VK_MAP["right_alt"]]
    groups: list[set[int]] = []
    for part in parts:
        if part not in VK_MAP:
            raise ValueError(f"Unsupported hotkey token: {part!r}")
        groups.append(VK_MAP[part])
    return groups


class GlobalHotkeyListener:
    """Listens globally for a voice-input key/combo and emits press/release/cancel on a worker thread."""

    def __init__(
        self,
        hotkey: str,
        on_press: Callable[[], None],
        on_release: Callable[[float], None],
        suppress: bool = True,
        on_cancel: Callable[[], None] | None = None,
        is_recording_fn: Callable[[], bool] | None = None,
    ) -> None:
        self._hotkey_spec = hotkey
        self._groups = parse_hotkey(hotkey)
        self._all_target_vks: set[int] = set().union(*self._groups)
        self._on_press = on_press
        self._on_release = on_release
        self._on_cancel = on_cancel
        self._is_recording_fn = is_recording_fn
        self._suppress = suppress

        self._pressed_vks: set[int] = set()
        self._is_active = False
        self._press_time = 0.0

        self._event_q: queue.Queue[tuple[str, float]] = queue.Queue()
        self._hook_thread: threading.Thread | None = None
        self._dispatch_thread: threading.Thread | None = None
        self._hook_thread_id: int = 0
        self._hook_handle: wintypes.HHOOK | None = None
        self._hook_proc_ref: HOOKPROC | None = None
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()

    def set_hotkey(self, hotkey: str, suppress: bool | None = None) -> None:
        groups = parse_hotkey(hotkey)
        self._hotkey_spec = hotkey
        self._groups = groups
        self._all_target_vks = set().union(*groups)
        if suppress is not None:
            self._suppress = suppress
        self._pressed_vks.clear()
        if self._is_active:
            self._is_active = False
            self._event_q.put(("release", 0.0))
        logger.info("Hotkey updated to '%s' (suppress=%s)", hotkey, self._suppress)

    def start(self) -> None:
        if self._hook_thread and self._hook_thread.is_alive():
            return
        self._stop_event.clear()
        self._ready_event.clear()

        self._dispatch_thread = threading.Thread(target=self._dispatch_loop, name="breeze-hotkey-dispatch", daemon=True)
        self._dispatch_thread.start()

        self._hook_thread = threading.Thread(target=self._hook_loop, name="breeze-win32-hook", daemon=True)
        self._hook_thread.start()
        self._ready_event.wait(timeout=3.0)

    def stop(self) -> None:
        self._stop_event.set()
        if self._hook_thread_id:
            user32.PostThreadMessageW(self._hook_thread_id, WM_QUIT, 0, 0)
        self._event_q.put(("quit", 0.0))
        if self._hook_thread and self._hook_thread.is_alive():
            self._hook_thread.join(timeout=2.0)

    def _combo_satisfied(self) -> bool:
        return all(bool(group & self._pressed_vks) for group in self._groups)

    def _should_suppress_vk(self, vk: int) -> bool:
        if not self._suppress:
            return False
        # Suppress standalone trigger keys (e.g. Right Alt, CapsLock, F9) so they don't activate app menus.
        # For combos like Ctrl+Win, suppress only the trigger key when combo is active so normal Ctrl+C works!
        if len(self._groups) == 1:
            return vk in self._all_target_vks
        return self._is_active and (vk in self._groups[-1])

    def _hook_loop(self) -> None:
        self._hook_thread_id = int(kernel32.GetCurrentThreadId())

        def _low_level_keyboard_proc(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0 and l_param:
                kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                # Ignore synthetic SendInput events (e.g., our own Ctrl+V paste)
                if not (kb.flags & LLKHF_INJECTED):
                    vk = int(kb.vkCode)
                    # Allow Esc to cancel an active recording immediately without leaking Esc to apps
                    if (
                        vk == VK_ESCAPE
                        and self._on_cancel is not None
                        and self._is_recording_fn is not None
                        and self._is_recording_fn()
                    ):
                        if w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                            self._is_active = False
                            self._pressed_vks.clear()
                            self._event_q.put(("cancel", 0.0))
                        return 1
                    if vk in self._all_target_vks:
                        if w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                            self._pressed_vks.add(vk)
                            if not self._is_active and self._combo_satisfied():
                                self._is_active = True
                                self._press_time = time.perf_counter()
                                self._event_q.put(("press", self._press_time))
                            if self._should_suppress_vk(vk):
                                return 1
                        elif w_param in (WM_KEYUP, WM_SYSKEYUP):
                            was_active = self._is_active
                            self._pressed_vks.discard(vk)
                            if was_active and not self._combo_satisfied():
                                self._is_active = False
                                held_ms = (time.perf_counter() - self._press_time) * 1000.0
                                self._event_q.put(("release", held_ms))
                            if self._suppress and (len(self._groups) == 1 or was_active):
                                return 1
            return int(user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param))

        self._hook_proc_ref = HOOKPROC(_low_level_keyboard_proc)
        h_mod = kernel32.GetModuleHandleW(None)
        self._hook_handle = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._hook_proc_ref, h_mod, 0)
        if not self._hook_handle:
            err = ctypes.get_last_error()
            logger.error("SetWindowsHookExW failed with error %d", err)
            self._ready_event.set()
            return

        logger.info("Win32 keyboard hook installed for '%s'", self._hotkey_spec)
        self._ready_event.set()

        msg = wintypes.MSG()
        while not self._stop_event.is_set():
            ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret <= 0:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        if self._hook_handle:
            user32.UnhookWindowsHookEx(self._hook_handle)
            self._hook_handle = None
        logger.info("Win32 keyboard hook removed.")

    def _dispatch_loop(self) -> None:
        while True:
            kind, val = self._event_q.get()
            if kind == "quit":
                return
            try:
                if kind == "press":
                    self._on_press()
                elif kind == "release":
                    self._on_release(val)
                elif kind == "cancel" and self._on_cancel is not None:
                    self._on_cancel()
            except Exception:
                logger.exception("Error handling hotkey event %s", kind)
