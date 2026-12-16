"""Win32 clipboard snapshot, Ctrl+V paste, and lossless clipboard restoration."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import logging
import threading
import time

logger = logging.getLogger("ptt.clipboard")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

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


def send_ctrl_v() -> None:
    """Release any stray Alt modifier and inject a clean Ctrl+V chord."""
    inputs: list[INPUT] = []
    # Ensure Alt/Shift aren't logically stuck when pasting right after PTT release
    for mod_vk in (VK_RMENU, VK_LMENU, VK_MENU, VK_SHIFT):
        if user32.GetAsyncKeyState(mod_vk) & 0x8000:
            inputs.append(_make_key_input(mod_vk, key_up=True))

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
        logger.warning("SendInput sent %d/%d events (err=%d)", sent, len(inputs), ctypes.get_last_error())


def paste_text_at_cursor(
    text: str,
    restore: bool = True,
    restore_delay_ms: int = 280,
) -> bool:
    """Copy text to clipboard, paste via Ctrl+V, and optionally restore previous clipboard."""
    if not text:
        return False

    saved = snapshot_clipboard() if restore else {}
    if not set_clipboard_text(text, exclude_from_history=restore):
        return False

    seq_after_set = user32.GetClipboardSequenceNumber()
    time.sleep(0.025)
    send_ctrl_v()

    if restore:
        delay_s = max(0.08, restore_delay_ms / 1000.0)

        def _restore_later() -> None:
            time.sleep(delay_s)
            # Only restore if the user didn't copy something else in the meantime
            if user32.GetClipboardSequenceNumber() == seq_after_set:
                restore_clipboard(saved)

        threading.Thread(target=_restore_later, name="ptt-clip-restore", daemon=True).start()
    return True
