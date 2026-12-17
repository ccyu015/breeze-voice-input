"""Win32 clipboard snapshot, Ctrl+V paste, and lossless clipboard restoration."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import logging
import os
import threading
import time
from dataclasses import dataclass

logger = logging.getLogger("breeze.clipboard")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

CF_TEXT = 1
CF_BITMAP = 2
CF_METAFILEPICT = 3
CF_OEMTEXT = 7
CF_DIB = 8
CF_PALETTE = 9
CF_UNICODETEXT = 13
CF_ENHMETAFILE = 14
CF_HDROP = 15
CF_LOCALE = 16
CF_DIBV5 = 17

# Non-HGLOBAL / GDI-object formats that cannot be blindly copied via GlobalLock
_SKIP_FORMATS = {
    CF_BITMAP,
    CF_METAFILEPICT,
    CF_PALETTE,
    CF_ENHMETAFILE,
    0x0080,  # CF_OWNERDISPLAY
    0x0081,  # CF_DSPTEXT
    0x0082,  # CF_DSPBITMAP
    0x0083,  # CF_DSPMETAFILEPICT
    0x008E,  # CF_DSPENHMETAFILE
}

GMEM_MOVEABLE = 0x0002
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
VK_CONTROL = 0x11
VK_V = 0x56
VK_MENU = 0x12
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_SHIFT = 0x10
VK_INSERT = 0x2D

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION = 20
ERROR_ACCESS_DENIED = 5

# Terminal emulators where Ctrl+Shift+V or Shift+Insert pastes reliably
_CTRL_SHIFT_V_TERMINALS = {
    "windowsterminal.exe",
    "wt.exe",
    "alacritty.exe",
    "wezterm-gui.exe",
    "kitty.exe",
    "conemu.exe",
    "conemu64.exe",
    "hyper.exe",
    "tabby.exe",
}
_SHIFT_INSERT_TERMINALS = {
    "mintty.exe",
    "putty.exe",
}


@dataclass(frozen=True)
class PasteResult:
    ok: bool
    method: str = "ctrl+v"
    target_process: str = ""
    uac_blocked: bool = False

    def __bool__(self) -> bool:
        return self.ok

# Proper 64-bit Win32 signatures
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL
user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
user32.EnumClipboardFormats.restype = wintypes.UINT
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
user32.RegisterClipboardFormatW.restype = wintypes.UINT
user32.GetClipboardSequenceNumber.argtypes = []
user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.GetCurrentProcess.argtypes = []
kernel32.GetCurrentProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
advapi32.OpenProcessToken.restype = wintypes.BOOL
advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
advapi32.GetTokenInformation.restype = wintypes.BOOL

kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalFree.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalSize.restype = ctypes.c_size_t


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT


def _open_clipboard_retry(retries: int = 20, delay_s: float = 0.015) -> bool:
    for _ in range(retries):
        if user32.OpenClipboard(None):
            return True
        time.sleep(delay_s)
    return False


def snapshot_clipboard() -> dict[int, bytes]:
    """Capture all memory-backed clipboard formats (Unicode text, files, DIB images, HTML, etc.)."""
    saved: dict[int, bytes] = {}
    if not _open_clipboard_retry():
        logger.warning("Could not open clipboard for snapshot.")
        return saved
    try:
        fmt = user32.EnumClipboardFormats(0)
        while fmt:
            if fmt not in _SKIP_FORMATS:
                handle = user32.GetClipboardData(fmt)
                if handle:
                    size = kernel32.GlobalSize(handle)
                    if 0 < size <= 64 * 1024 * 1024:  # Cap at 64 MB per format
                        ptr = kernel32.GlobalLock(handle)
                        if ptr:
                            try:
                                saved[fmt] = ctypes.string_at(ptr, size)
                            finally:
                                kernel32.GlobalUnlock(handle)
            fmt = user32.EnumClipboardFormats(fmt)
    finally:
        user32.CloseClipboard()
    return saved


def restore_clipboard(saved: dict[int, bytes]) -> bool:
    """Restore a previously captured clipboard snapshot."""
    if not _open_clipboard_retry():
        logger.warning("Could not open clipboard for restore.")
        return False
    try:
        user32.EmptyClipboard()
        for fmt, data in saved.items():
            if not data:
                continue
            h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not h_mem:
                continue
            ptr = kernel32.GlobalLock(h_mem)
            if not ptr:
                kernel32.GlobalFree(h_mem)
                continue
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                kernel32.GlobalUnlock(h_mem)
            if not user32.SetClipboardData(fmt, h_mem):
                kernel32.GlobalFree(h_mem)
        return True
    finally:
        user32.CloseClipboard()


def _set_raw_format(fmt: int, data: bytes) -> bool:
    h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not h_mem:
        return False
    ptr = kernel32.GlobalLock(h_mem)
    if not ptr:
        kernel32.GlobalFree(h_mem)
        return False
    try:
        ctypes.memmove(ptr, data, len(data))
    finally:
        kernel32.GlobalUnlock(h_mem)
    if not user32.SetClipboardData(fmt, h_mem):
        kernel32.GlobalFree(h_mem)
        return False
    return True


def set_clipboard_text(text: str, exclude_from_history: bool = False) -> bool:
    """Put UTF-16LE Unicode text into the Windows clipboard.

    When `exclude_from_history=True`, marks the temporary paste so Windows 10/11
    Clipboard History (Win+V) and cloud sync ignore it.
    """
    encoded = (text + "\x00").encode("utf-16-le")
    if not _open_clipboard_retry():
        logger.error("Could not open clipboard to set text.")
        return False
    try:
        user32.EmptyClipboard()
        if not _set_raw_format(CF_UNICODETEXT, encoded):
            return False
        if exclude_from_history:
            zero_dword = (0).to_bytes(4, "little")
            for fmt_name in (
                "ExcludeClipboardContentFromMonitorProcessing",
                "CanIncludeInClipboardHistory",
                "CanUploadToCloudClipboard",
            ):
                fmt_id = user32.RegisterClipboardFormatW(fmt_name)
                if fmt_id:
                    _set_raw_format(fmt_id, zero_dword)
        return True
    finally:
        user32.CloseClipboard()


def get_clipboard_text() -> str | None:
    """Read current Unicode text from clipboard (utility for testing)."""
    if not _open_clipboard_retry():
        return None
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _make_key_input(vk: int, key_up: bool = False) -> INPUT:
    flags = KEYEVENTF_KEYUP if key_up else 0
    return INPUT(
        type=INPUT_KEYBOARD,
        union=_INPUT_UNION(ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)),
    )


def _is_process_handle_elevated(h_proc: wintypes.HANDLE) -> bool:
    h_tok = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(h_proc, TOKEN_QUERY, ctypes.byref(h_tok)):
        return False
    try:
        elev = wintypes.DWORD(0)
        ret_len = wintypes.DWORD(0)
        if advapi32.GetTokenInformation(h_tok, TOKEN_ELEVATION, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(ret_len)):
            return bool(elev.value)
        return False
    finally:
        kernel32.CloseHandle(h_tok)


def is_current_process_elevated() -> bool:
    return _is_process_handle_elevated(kernel32.GetCurrentProcess())


def inspect_foreground_window() -> tuple[str, bool]:
    """Return (foreground_exe_lowercase, target_is_elevated)."""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return "", False
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return "", False

    h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h_proc:
        err = ctypes.get_last_error()
        # Non-elevated process gets ERROR_ACCESS_DENIED when probing an elevated/protected process
        return "", (err == ERROR_ACCESS_DENIED)
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(len(buf))
        exe_name = ""
        if kernel32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(size)):
            exe_name = os.path.basename(buf.value).lower()
        elevated = _is_process_handle_elevated(h_proc)
        return exe_name, elevated
    finally:
        kernel32.CloseHandle(h_proc)


def send_paste_chord(method: str = "ctrl+v") -> None:
    """Release stray Alt/Shift modifiers and inject Ctrl+V, Ctrl+Shift+V, or Shift+Insert."""
    inputs: list[INPUT] = []
    for mod_vk in (VK_RMENU, VK_LMENU, VK_MENU, VK_SHIFT):
        if user32.GetAsyncKeyState(mod_vk) & 0x8000:
            inputs.append(_make_key_input(mod_vk, key_up=True))

    if method == "ctrl+shift+v":
        inputs.extend(
            [
                _make_key_input(VK_CONTROL, key_up=False),
                _make_key_input(VK_SHIFT, key_up=False),
                _make_key_input(VK_V, key_up=False),
                _make_key_input(VK_V, key_up=True),
                _make_key_input(VK_SHIFT, key_up=True),
                _make_key_input(VK_CONTROL, key_up=True),
            ]
        )
    elif method == "shift+insert":
        inputs.extend(
            [
                _make_key_input(VK_SHIFT, key_up=False),
                _make_key_input(VK_INSERT, key_up=False),
                _make_key_input(VK_INSERT, key_up=True),
                _make_key_input(VK_SHIFT, key_up=True),
            ]
        )
    else:
        inputs.extend(
            [
                _make_key_input(VK_CONTROL, key_up=False),
                _make_key_input(VK_V, key_up=False),
                _make_key_input(VK_V, key_up=True),
                _make_key_input(VK_CONTROL, key_up=True),
            ]
        )

    arr = (INPUT * len(inputs))(*inputs)
    sent = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    if sent != len(inputs):
        logger.warning("SendInput (%s) sent %d/%d events (err=%d)", method, sent, len(inputs), ctypes.get_last_error())


def send_ctrl_v() -> None:
    """Release any stray Alt modifier and inject a clean Ctrl+V chord."""
    send_paste_chord("ctrl+v")


def paste_text_at_cursor(
    text: str,
    restore: bool = True,
    restore_delay_ms: int = 280,
    smart_terminal_paste: bool = True,
) -> PasteResult:
    """Copy text to clipboard, paste cleanly into normal/terminal windows, and optionally restore clipboard.

    If the foreground window runs elevated (UAC Administrator) while this app runs non-elevated,
    Windows UIPI blocks SendInput; in that case we keep the text in the clipboard and report `uac_blocked=True`.
    """
    if not text:
        return PasteResult(ok=False, method="none")

    exe_name, target_elevated = inspect_foreground_window()
    if target_elevated and not is_current_process_elevated():
        # UIPI would silently drop SendInput; keep text on clipboard so user can manually Ctrl+V
        copied = set_clipboard_text(text, exclude_from_history=False)
        logger.warning(
            "Foreground window '%s' is elevated (UAC); copied text to clipboard without SendInput.",
            exe_name or "unknown",
        )
        return PasteResult(
            ok=False,
            method="clipboard_only",
            target_process=exe_name,
            uac_blocked=copied,
        )

    method = "ctrl+v"
    if smart_terminal_paste and exe_name:
        if exe_name in _SHIFT_INSERT_TERMINALS:
            method = "shift+insert"
        elif exe_name in _CTRL_SHIFT_V_TERMINALS:
            method = "ctrl+shift+v"

    saved = snapshot_clipboard() if restore else {}
    if not set_clipboard_text(text, exclude_from_history=restore):
        return PasteResult(ok=False, method=method, target_process=exe_name)

    seq_after_set = user32.GetClipboardSequenceNumber()
    time.sleep(0.025)
    send_paste_chord(method)

    if restore:
        delay_s = max(0.08, restore_delay_ms / 1000.0)

        def _restore_later() -> None:
            time.sleep(delay_s)
            # Only restore if the user didn't copy something else in the meantime
            if user32.GetClipboardSequenceNumber() == seq_after_set:
                restore_clipboard(saved)

        threading.Thread(target=_restore_later, name="breeze-clip-restore", daemon=True).start()
    return PasteResult(ok=True, method=method, target_process=exe_name)
