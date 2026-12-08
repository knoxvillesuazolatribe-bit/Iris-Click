"""Types dictated text into whatever text box has focus, like a real keyboard.

Windows SendInput with KEYEVENTF_UNICODE sends each character as a keystroke, so
it works in any app and in rich-text boxes such as Facebook Messenger's chat box
(which ignores text set from outside but accepts real key presses). IrisClick's
control bar never takes focus, so the user's text box keeps it.

Fallback: when Windows takes none of the keystrokes (or VOICE_TYPING=paste is set),
the phrase is pasted instead (clipboard + Ctrl+V), but only when the clipboard is empty
or holds plain text: an image, file or formatted copy could not be put back. The pasted text is marked so Windows leaves it out of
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

VK_RETURN, VK_SHIFT, VK_CONTROL, VK_DELETE, VK_BACK = 0x0D, 0x10, 0x11, 0x2E, 0x08
KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0002, 0x0004
INPUT_KEYBOARD = 1
TYPING_MODE_ENV = "VOICE_TYPING"  # "keys" (default) or "paste"
# Dictated words are never typed into a command window: there, "Send" would run them as a command.
TERMINAL_CLASSES = frozenset({"ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS", "mintty", "PseudoConsoleWindow"})
UNDO_WITHIN_S = 60.0  # after this, "Clear" no longer removes a phrase: the text may have changed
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


# Keypress navigation by voice ("Tab", "Arrow down 3 times", "Switch window"): key id -> (keys, label).
VK_TAB, VK_ESCAPE, VK_SPACE, VK_MENU = 0x09, 0x1B, 0x20, 0x12
VK_PRIOR, VK_NEXT, VK_LEFT, VK_UP, VK_RIGHT, VK_DOWN = 0x21, 0x22, 0x25, 0x26, 0x27, 0x28
# Sent with KEYEVENTF_EXTENDEDKEY, so they are the real arrow / page keys, never the number pad.
EXTENDED_KEYS = frozenset({VK_PRIOR, VK_NEXT, VK_LEFT, VK_UP, VK_RIGHT, VK_DOWN})
KEYEVENTF_EXTENDEDKEY = 0x0001
NAV_KEYS: dict[str, tuple[tuple[int, ...], str]] = {
    "tab": ((VK_TAB,), "Tab"), "shift_tab": ((VK_SHIFT, VK_TAB), "Shift+Tab"),
    "escape": ((VK_ESCAPE,), "Escape"), "space": ((VK_SPACE,), "Space"),
    "up": ((VK_UP,), "Arrow up"), "down": ((VK_DOWN,), "Arrow down"),
    "left": ((VK_LEFT,), "Arrow left"), "right": ((VK_RIGHT,), "Arrow right"),
    "page_up": ((VK_PRIOR,), "Page up"), "page_down": ((VK_NEXT,), "Page down"),
    "switch_window": ((VK_MENU, VK_TAB), "Switch window (Alt+Tab)"),
    "address_bar": ((VK_CONTROL, ord("L")), "Address bar (Ctrl+L)"),
}


def nav_key_events(key: str, times: int = 1) -> list[Event]:
    return key_combo(*NAV_KEYS[key][0]) * max(1, times)


def focused_window() -> int | None:
    """The window that has keyboard focus (IrisClick's own windows never take it)."""
    if sys.platform != "win32":
        return None
    ctypes.windll.user32.GetForegroundWindow.restype = ctypes.c_void_p
    return ctypes.windll.user32.GetForegroundWindow()


def focused_class() -> str:
    """The kind of window that has keyboard focus ("" when unknown)."""
    window = focused_window()
    if not window:
        return ""
    name = ctypes.create_unicode_buffer(128)
    ctypes.windll.user32.GetClassNameW(ctypes.c_void_p(window), name, 128)
    return name.value


def join_phrase(before: str, phrase: str) -> str:
    """``phrase`` ready to follow ``before``: one space between, none before a comma or after a new
    line, and a capital letter at the start of a new sentence."""
    if not before:
        return phrase
    ended = before.rstrip(" ")
    if ended.endswith((".", "?", "!", "\n")):
        phrase = phrase[:1].upper() + phrase[1:]
    if before.endswith("\n") or phrase.startswith("\n") or phrase[0] in ",.?!;:)":
        return phrase
    return " " + phrase


class VoiceTyper:
    """Keeps a space between dictated phrases; send = Enter, clear = Ctrl+A then Delete,
    undo = Backspace over the last phrase.

    ``send_events`` returns False when Windows took no keystrokes; the phrase is then
    pasted with ``paste``. In "paste" mode it is pasted first and typed if that is refused.
    """

    def __init__(self, send_events: Callable[[list[Event]], bool | None] | None = None,
                 paste: Callable[[str], bool] | None = None, mode: str | None = None,
                 window: Callable[[], int | None] = focused_window,
                 clock: Callable[[], float] = time.monotonic,
                 window_class: Callable[[], str] | None = None):
        self._window_class = window_class or (lambda: focused_class())  # looked up each time (tests)
        self._send = send_events or send_input
        self._paste = paste or paste_text
        mode = (mode if mode is not None else os.environ.get(TYPING_MODE_ENV, "keys")).strip().lower()
        self.mode = "paste" if mode == "paste" else "keys"
        self.typed_any = False
        self.pasted = 0  # phrases that went in by paste
        self._window, self._clock = window, clock
        self._phrases: list[tuple[int | None, str, float]] = []  # window, typed text, when
        self._before = ""  # the text typed so far in this box, for spacing

    def reset(self) -> None:
        self.typed_any, self._before = False, ""

    def in_terminal(self) -> bool:
        return self._window_class() in TERMINAL_CLASSES

    def type_text(self, text: str) -> bool:
        """False if the phrase could be neither typed nor pasted."""
        if not text:
            return True
        if self.in_terminal():
            return False
        phrase = join_phrase(self._before if self.typed_any else "", text)
        for way in (("paste", "keys") if self.mode == "paste" else ("keys", "paste")):
            if way == "keys":
                done = self._send(text_events(phrase)) is not False
            else:
                done = self._paste(phrase)
                self.pasted += int(done)
            if done:
                self.typed_any, self._before = True, (self._before + phrase)[-200:]
                self._phrases.append((self._window(), phrase, self._clock()))
                return True
        logger.warning("Voice typing: the phrase could not be typed or pasted")
        return False

    def undo(self) -> bool:
        """Backspaces the last dictated phrase. False when there is none, it is old, or another
        window has focus now: then Backspace would delete something else."""
        if not self._phrases:
            return False
        if not self._last_is_current():
            return False
        if self._send(key_combo(VK_BACK) * len(self._phrases[-1][1])) is False:
            return False
        self._phrases.pop()
        self._rebuild()
        return True

    def delete_word(self) -> bool:
        """The last dictated word, else (nothing dictated here) Ctrl+Backspace in the focused box."""
        if not self._phrases or not self._last_is_current():
            return self._key(key_combo(VK_CONTROL, VK_BACK))
        text = self._phrases[-1][1]
        kept = text.rstrip()
        kept = kept[:len(kept) - len(kept.split()[-1])].rstrip() if kept.split() else ""
        return self._shorten(kept)

    def backspace(self) -> bool:
        if not self._phrases or not self._last_is_current():
            return self._key(key_combo(VK_BACK))
        return self._shorten(self._phrases[-1][1][:-1])

    def _shorten(self, kept: str) -> bool:
        window, text, when = self._phrases[-1]
        if self._send(key_combo(VK_BACK) * (len(text) - len(kept))) is False:
            return False
        self._phrases.pop()
        if kept:
            self._phrases.append((window, kept, when))
        self._rebuild()
        return True

    def _last_is_current(self) -> bool:
        window, _, when = self._phrases[-1]
        if window == self._window() and self._clock() - when <= UNDO_WITHIN_S:
            return True
        self._phrases.clear()
        return False

    def written(self) -> str:
        """What IrisClick typed since dictation started (for "Read it back"); never other text."""
        return "".join(text for _, text, _ in self._phrases).strip()

    def _rebuild(self) -> None:
        self._before = "".join(text for _, text, _ in self._phrases)[-200:]
        self.typed_any = bool(self._phrases)

    def send(self) -> bool:
        return self._key(key_combo(VK_RETURN))

    def new_line(self) -> bool:
        done = self._key(key_combo(VK_SHIFT, VK_RETURN))
        if done:  # the next words start the new line: no space, and a capital letter
            self.typed_any, self._before = True, "\n"
        return done

    def clear(self) -> bool:
        return self._key(key_combo(VK_CONTROL, ord("A")) + key_combo(VK_DELETE))

    def press(self, key: str, times: int = 1) -> bool:
        """A navigation key (``NAV_KEYS``) into the app in front, ``times`` times."""
        return self._key(nav_key_events(key, times))

    def _key(self, events: list[Event]) -> bool:
        self.reset()
        self._phrases.clear()
        return self._send(events) is not False


def send_input(events: list[Event]) -> bool:
    """Windows only: one SendInput call for the whole phrase. False if Windows took none of the keys."""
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
            flags = (KEYEVENTF_KEYUP if up else 0) | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_KEYS else 0)
            ki = KEYBDINPUT(vk, 0, flags, 0, 0)
            inputs.append(INPUT(INPUT_KEYBOARD, _U(ki=ki)))
    array = (INPUT * len(inputs))(*inputs)
    sent = ctypes.windll.user32.SendInput(len(inputs), array, ctypes.sizeof(INPUT))
    return sent > 0  # after a partial send, pasting as well would repeat the words


# ---- clipboard paste fallback -------------------------------------------------------------

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
# CF_TEXT, CF_OEMTEXT, CF_UNICODETEXT, CF_LOCALE: Windows derives the rest from the Unicode text.
PLAIN_TEXT_FORMATS = frozenset({1, 7, CF_UNICODETEXT, 16})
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


def _format_list(user32) -> list[int]:
    """The formats on the (already open) clipboard."""
    formats, fmt = [], user32.EnumClipboardFormats(0)
    while fmt:
        formats.append(fmt)
        fmt = user32.EnumClipboardFormats(fmt)
    return formats


def _read_text(user32, kernel32) -> str | None:
    """The text on the (already open) clipboard."""
    handle = user32.GetClipboardData(CF_UNICODETEXT)
    pointer = kernel32.GlobalLock(handle) if handle else None
    if not pointer:
        return None
    try:
        return ctypes.wstring_at(pointer)
    finally:
        kernel32.GlobalUnlock(handle)


def can_restore(formats: list[int], text: str | None) -> bool:
    """Only an empty clipboard or plain text can be put back whole. An image, file or
    formatted copy cannot, so it is never replaced."""
    return not formats or (text is not None and set(formats) <= PLAIN_TEXT_FORMATS)


def paste_text(text: str, send_events: Callable[[list[Event]], bool | None] | None = None,
               restore_after_s: float = RESTORE_CLIPBOARD_AFTER_S) -> bool:
    """Windows only: pastes ``text`` into the focused box, then puts the earlier clipboard text back.

    False, with the clipboard untouched, if what is on it could not be put back afterwards.
    """
    if sys.platform != "win32" or not text:
        return False
    user32, kernel32 = _clipboard_api()
    if not _open_clipboard(user32):
        return False
    try:
        formats = _format_list(user32)
        previous = _read_text(user32, kernel32) if CF_UNICODETEXT in formats else None
        private = {user32.RegisterClipboardFormatW(name) for name in PRIVATE_FORMATS}
        if not can_restore([f for f in formats if f not in private], previous):
            return False
        _set_private_text(user32, kernel32, text)
    finally:
        user32.CloseClipboard()
    ours = user32.GetClipboardSequenceNumber()
    pasted = (send_events or send_input)(key_combo(VK_CONTROL, ord("V"))) is not False

    def restore():
        if _open_clipboard(user32):
            try:
                if user32.GetClipboardSequenceNumber() == ours:  # else the user copied something new
                    _set_private_text(user32, kernel32, previous)  # None: leaves it empty
            finally:
                user32.CloseClipboard()

    timer = threading.Timer(restore_after_s, restore)
    timer.daemon = True
    timer.start()
    return pasted
