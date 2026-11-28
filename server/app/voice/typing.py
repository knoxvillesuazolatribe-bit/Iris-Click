"""Types dictated text into whatever text box has focus, like a real keyboard.

Windows SendInput with KEYEVENTF_UNICODE sends each character as a keystroke, so
it works in any app and in rich-text boxes such as Facebook Messenger's chat box
(which ignores text set from outside but accepts real key presses). IrisClick's
control bar never takes focus, so the user's text box keeps it.

Fallback: a few programs drop typed Unicode keystrokes. When Windows does not take
every keystroke (or VOICE_TYPING=paste is set), the phrase is pasted instead
(clipboard + Ctrl+V). The pasted text is marked so Windows leaves it out of
clipboard history and the cloud clipboard (RA 10173: a dictated message is
private), and the text that was on the clipboard before is put back a moment later.
"""

import ctypes
import logging
import os
import sys
import threading
import time
from collections.abc import Callable

logger = logging.getLogger("irisclick.voice.typing")

VK_RETURN, VK_SHIFT, VK_CONTROL, VK_DELETE = 0x0D, 0x10, 0x11, 0x2E
KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0002, 0x0004
INPUT_KEYBOARD = 1
TYPING_MODE_ENV = "VOICE_TYPING"  # "keys" (default) or "paste"
RESTORE_CLIPBOARD_AFTER_S = 0.4  # long enough for the app to read the pasted text

# A key event: ("char", "x") or ("key", vk, up?)
Event = tuple


def text_events(text: str) -> list[Event]:
    events = []
    for ch in text:
        if ch == "\n":
            events += key_combo(VK_SHIFT, VK_RETURN)  # new line without sending in chat boxes
        else:
            events.append(("char", ch))
    return events


def key_combo(*vks: int) -> list[Event]:
    return [("key", vk, False) for vk in vks] + [("key", vk, True) for vk in reversed(vks)]


class VoiceTyper:
    """Keeps a space between dictated phrases; send = Enter, clear = Ctrl+A then Delete.

    ``send_events`` returns False when Windows did not take every keystroke; the phrase
    is then pasted with ``paste`` (which is also used for every phrase in "paste" mode).
    """

    def __init__(self, send_events: Callable[[list[Event]], bool | None] | None = None,
                 paste: Callable[[str], bool] | None = None, mode: str | None = None):
        self._send = send_events or send_input
        self._paste = paste or paste_text
        mode = (mode if mode is not None else os.environ.get(TYPING_MODE_ENV, "keys")).strip().lower()
        self.mode = "paste" if mode == "paste" else "keys"
        self.typed_any = False
        self.pasted = 0  # phrases that went in by paste

    def reset(self) -> None:
        self.typed_any = False

    def type_text(self, text: str) -> None:
        if not text:
            return
        phrase = (" " if self.typed_any else "") + text
        if self.mode == "paste" or self._send(text_events(phrase)) is False:
            if self._paste(phrase):
                self.pasted += 1
            else:
                logger.warning("Voice typing: the phrase could not be typed or pasted")
        self.typed_any = True

    def send(self) -> None:
        self._send(key_combo(VK_RETURN))
        self.typed_any = False

    def new_line(self) -> None:
        self._send(key_combo(VK_SHIFT, VK_RETURN))
        self.typed_any = False

    def clear(self) -> None:
        self._send(key_combo(VK_CONTROL, ord("A")) + key_combo(VK_DELETE))
        self.typed_any = False


def send_input(events: list[Event]) -> bool:
    """Windows only: one SendInput call for the whole phrase. False if Windows took fewer keys."""
    if sys.platform != "win32" or not events:
        return True
    from ctypes import wintypes

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

    inputs = []
    for event in events:
        if event[0] == "char":
            code = ord(event[1])
            units = [code] if code < 0x10000 else [0xD800 + ((code - 0x10000) >> 10),
                                                    0xDC00 + ((code - 0x10000) & 0x3FF)]
            for unit in units:
                for up in (False, True):
                    ki = KEYBDINPUT(0, unit, KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0), 0, 0)
                    inputs.append(INPUT(INPUT_KEYBOARD, _U(ki=ki)))
        else:
            _, vk, up = event
            ki = KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP if up else 0, 0, 0)
            inputs.append(INPUT(INPUT_KEYBOARD, _U(ki=ki)))
    array = (INPUT * len(inputs))(*inputs)
    sent = ctypes.windll.user32.SendInput(len(inputs), array, ctypes.sizeof(INPUT))
    return sent == len(inputs)


# ---- clipboard paste fallback -------------------------------------------------------------

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
# Registered clipboard formats that keep a copy out of Win+V history and the cloud clipboard.
PRIVATE_FORMATS = ("ExcludeClipboardContentFromMonitorProcessing", "CanIncludeInClipboardHistory",
                   "CanUploadToCloudClipboard")


def _clipboard_api():
    from ctypes import wintypes

    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.RegisterClipboardFormatW.restype = wintypes.UINT
    user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    return user32, kernel32


def _open_clipboard(user32) -> bool:
    for _ in range(10):  # another program may hold it for a moment
        if user32.OpenClipboard(None):
            return True
        time.sleep(0.01)
    return False


def _put_bytes(user32, kernel32, fmt: int, data: bytes) -> None:
    handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not handle:
        return
    pointer = kernel32.GlobalLock(handle)
    ctypes.memmove(pointer, data, len(data))
    kernel32.GlobalUnlock(handle)
    user32.SetClipboardData(fmt, handle)  # the clipboard now owns the memory


def _set_private_text(user32, kernel32, text: str | None) -> None:
    """Empties the clipboard and puts ``text`` on it, kept out of history and cloud sync."""
    user32.EmptyClipboard()
    if text is None:
        return
    _put_bytes(user32, kernel32, CF_UNICODETEXT, (text + "\0").encode("utf-16-le"))
    for name in PRIVATE_FORMATS:
        fmt = user32.RegisterClipboardFormatW(name)
        if fmt:
            _put_bytes(user32, kernel32, fmt, (0).to_bytes(4, "little"))


def read_clipboard_text() -> str | None:
    if sys.platform != "win32":
        return None
    user32, kernel32 = _clipboard_api()
    if not _open_clipboard(user32):
        return None
    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        pointer = kernel32.GlobalLock(handle) if handle else None
        if not pointer:
            return None
        try:
            return ctypes.wstring_at(pointer)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def paste_text(text: str, send_events: Callable[[list[Event]], bool | None] = send_input,
               restore_after_s: float = RESTORE_CLIPBOARD_AFTER_S) -> bool:
    """Windows only: pastes ``text`` into the focused box, then puts the earlier clipboard text back."""
    if sys.platform != "win32" or not text:
        return False
    previous = read_clipboard_text()
    user32, kernel32 = _clipboard_api()
    if not _open_clipboard(user32):
        return False
    try:
        _set_private_text(user32, kernel32, text)
    finally:
        user32.CloseClipboard()
    send_events(key_combo(VK_CONTROL, ord("V")))

    def restore():
        if _open_clipboard(user32):
            try:
                _set_private_text(user32, kernel32, previous)  # None: leaves it empty
            finally:
                user32.CloseClipboard()

    timer = threading.Timer(restore_after_s, restore)
    timer.daemon = True
    timer.start()
    return True
