"""Floating, always-on-top control bar for the tracking worker.

Large buttons so they can be hit by looking at them and winking. The window is
non-activating, so pressing a button never takes keyboard focus from the app
the user is working in. Drag it by the IrisClick label.
"""

import queue
import tkinter as tk

from app.desktop import appbar
from app.desktop.display import make_tool_window, toplevel_hwnd
from app.desktop.system_tray import (
    CALIBRATE_HERE,
    MIC,
    CYCLE_EDGE,
    BACK,
    DICTATE,
    FORWARD,
    CHECK_MIC,
    HOME,
    KEYBOARD,
    NEXT_TAB,
    PAUSE,
    QUIT,
    RECALIBRATE,
    RECENTER,
    TOGGLE_PREVIEW,
    TOGGLE_VOICE,
    VOICE,
    VOICE_CLEAR,
    VOICE_SEND,
)
from app.desktop.voice_cheatsheet import VoiceCheatSheet

BACKGROUND = "#0F1B2D"
PANEL = "#1B2B45"
TEXT = "#FFFFFF"
SECONDARY = "#C9D6E8"
PRIMARY = "#4DA3FF"
SUCCESS = "#3DDC84"
WARNING = "#FFB020"
ERROR = "#FF6B6B"
STATUS_COLOURS = {"tracking": SUCCESS, "paused": WARNING, "problem": ERROR}

FONT = ("Segoe UI", 12, "bold")
TOP_MARGIN_PX = 8
DRAG_START_PX = 6  # the bar only counts as dragged (and gives back its strip) after this much movement
STATUS_CHARS = 29  # keeps the first row within 1366 px
STATUS_WRAP_PX = 250
# Voice badge, shown in the status area: green valid, red invalid, amber while typing.
BADGE_MS = 4000
BADGE_CHARS = 56  # two lines of the status area
BADGE_COLOURS = {"valid": SUCCESS, "invalid": ERROR, "typing": WARNING, "info": PRIMARY}
# Fixed widths (characters), so a button never moves under the user's gaze when its text changes.
VOICE_CHARS, DICTATE_CHARS, MIC_CHARS = 14, 10, 9


def fit_badge(text: str, limit: int = BADGE_CHARS) -> str:
    """Shortens the quoted words from the left (the newest stay), keeping the label and outcome."""
    if len(text) <= limit:
        return text
    start, end = text.find("“"), text.rfind("”")
    if 0 <= start < end:
        room = limit - (len(text) - (end - start - 1)) - 1
        if room > 0:
            return text[:start + 1] + "…" + text[end - room:end] + text[end:]
    return text[:limit - 1] + "…"
# A stray wink can land on Quit by accident; require a second press in time.
QUIT_CONFIRM_MS = 4000
# A button said aloud lights up like a press, so people see the voice and the button are the same.
FLASH_MS = 450
GUIDE_BUTTON = "voice_guide"  # the "? Voice Guide" button (as app/voice/commands.GUIDE)


class ControlBar:
    def __init__(self, root: tk.Misc, commands: "queue.Queue[str]", screen_w: int):
        self._commands = commands
        self._quit_armed_job = None
        self._last_state = None
        self._badge_job = None
        self._status_text = "starting"
        self._by_command: dict[str, tk.Button] = {}   # command id -> its button (for flash)
        self._rest: dict[tk.Button, tuple[str, str]] = {}  # each button's colours when not lit
        self._flash_jobs: dict[tk.Button, str] = {}
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=PRIMARY)

        frame = tk.Frame(self.win, bg=BACKGROUND, padx=8, pady=6)
        frame.pack(padx=2, pady=2)

        handle = tk.Label(frame, text="👁 IrisClick", font=FONT, bg=BACKGROUND, fg=TEXT,
                          cursor="fleur", padx=6)
        handle.pack(side="left")
        self._dot = tk.Label(frame, text="●", font=("Segoe UI", 16), bg=BACKGROUND, fg=SECONDARY)
        self._dot.pack(side="left", padx=(6, 2))
        self._status = tk.Label(frame, text="starting", font=("Segoe UI", 11), bg=BACKGROUND,
                                fg=SECONDARY, width=STATUS_CHARS, height=2, anchor="w",
                                justify="left", wraplength=STATUS_WRAP_PX)
        self._status.pack(side="left", padx=(0, 8))

        self._pause = self._button(frame, "Pause", PAUSE)
        # Panel revision: the voice mode. The Mic button (second row) is coloured while the
        # microphone is on (RA 10173: the user always sees when IrisClick can hear).
        self._voice = self._button(frame, "Voice: Off", VOICE, width=VOICE_CHARS)
        self._camera = self._button(frame, "Camera: on", TOGGLE_PREVIEW)
        self._edge = self._button(frame, "Edge: medium", CYCLE_EDGE)
        self._recenter = self._button(frame, "Re-centre", RECENTER)
        self._button(frame, "Recalibrate", RECALIBRATE)
        self._button(frame, "Calibrate", CALIBRATE_HERE)  # desktop calibration window
        # H3: buttons added after the original bar, kept together so they can
        # move to a second row on screens too narrow for one (see below).
        self._extra_row = tk.Frame(self.win, bg=BACKGROUND)
        self._button(self._extra_row, "Home", HOME)  # opens the site's Home Suite
        self._button(self._extra_row, "Back", BACK)  # adviser: Alt+Left
        self._button(self._extra_row, "Forward", FORWARD)  # Phase 6: Alt+Right
        self._button(self._extra_row, "Next Tab", NEXT_TAB)  # Phase 6: Ctrl+Tab
        self._button(self._extra_row, "Keyboard", KEYBOARD)  # Phase 9: on-screen keyboard
        # Panel revision: voice quick actions.
        self._mic = self._button(self._extra_row, "Mic: Muted", MIC, width=MIC_CHARS)
        self._dictate = self._button(self._extra_row, "Dictate: Off", DICTATE, width=DICTATE_CHARS)
        self._button(self._extra_row, "Send / Enter", VOICE_SEND)
        self._button(self._extra_row, "Clear Text", VOICE_CLEAR)
        self._by_command[GUIDE_BUTTON] = self._button(self._extra_row, "? Voice Guide", None,
                                                      command=lambda: self.guide.toggle())
        self._quit = self._button(frame, "Quit", None, command=self._quit_pressed)
        self._extra_row.pack(in_=frame, side="left", before=self._quit)

        for widget in (handle, self._dot, self._status):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._drag)
            widget.bind("<ButtonRelease-1>", self._end_drag)

        self.win.update_idletasks()
        if self.win.winfo_reqwidth() > screen_w:
            # H3: too wide (e.g. 1366 px screens): the added buttons go on a
            # second row; the original row keeps its buttons, order and size.
            self._extra_row.pack_forget()
            self._extra_row.configure(padx=8, pady=4)
            self._extra_row.pack(in_=self.win, side="top", fill="x", padx=2, pady=(0, 2))
            self.win.update_idletasks()
        x = max(0, (screen_w - self.win.winfo_reqwidth()) // 2)
        self.win.geometry(f"+{x}+{TOP_MARGIN_PX}")
        make_tool_window(self.win)
        self.guide = VoiceCheatSheet(
            self.win, {"background": BACKGROUND, "panel": PANEL, "text": TEXT, "secondary": SECONDARY,
                       "primary": PRIMARY}, FONT, lambda: commands.put(TOGGLE_VOICE),
            on_check_mic=lambda: commands.put(CHECK_MIC))
        # Like the taskbar: maximised windows start below the bar, so address bars stay reachable.
        self._strip = appbar.reserve_top(toplevel_hwnd(self.win), screen_w, self._strip_height())

    def _button(self, parent, text, command_name, command=None, width=0):
        button = tk.Button(
            parent, text=text, font=FONT, bg=PANEL, fg=TEXT, activebackground=PRIMARY,
            activeforeground=BACKGROUND, relief="flat", padx=14, pady=8, bd=0,
            highlightthickness=0, cursor="hand2", takefocus=0, width=width,
            command=command or (lambda: self._commands.put(command_name)),
        )
        button.pack(side="left", padx=3)
        if command_name:
            self._by_command[command_name] = button
        return button

    def _paint(self, button: tk.Button, text: str, bg: str, fg: str) -> None:
        """A button's state colours; while it is lit by a spoken command they apply when the light ends."""
        self._rest[button] = (bg, fg)
        if button in self._flash_jobs:
            button.configure(text=text)
        else:
            button.configure(text=text, bg=bg, fg=fg)

    def flash(self, command_name: str) -> None:
        """Lights the button for ``command_name`` briefly, as if it had been pressed."""
        button = self._by_command.get(command_name)
        if button is None:
            return
        if button in self._flash_jobs:
            self.win.after_cancel(self._flash_jobs[button])
        else:
            self._rest.setdefault(button, (button.cget("bg"), button.cget("fg")))
        button.configure(bg=TEXT, fg=BACKGROUND)
        self._flash_jobs[button] = self.win.after(FLASH_MS, lambda: self._end_flash(button))

    def _end_flash(self, button: tk.Button) -> None:
        self._flash_jobs.pop(button, None)
        bg, fg = self._rest.get(button, (PANEL, TEXT))
        button.configure(bg=bg, fg=fg)

    def _quit_pressed(self):
        if self._quit_armed_job is not None:
            self._commands.put(QUIT)
            return
        self._quit.configure(text="Press again to quit", bg=ERROR, fg=BACKGROUND)
        self._quit_armed_job = self.win.after(QUIT_CONFIRM_MS, self._disarm_quit)

    def _disarm_quit(self):
        self._quit_armed_job = None
        self._quit.configure(text="Quit", bg=PANEL, fg=TEXT)

    def _start_drag(self, event):
        self._drag_offset = (event.x_root - self.win.winfo_x(), event.y_root - self.win.winfo_y())
        self._press_at = (event.x_root, event.y_root)
        self._moved = False  # a plain click keeps the strip: windows below must not jump

    def _end_drag(self, _event):
        # Dropped back at the top after a real move: claim the strip again.
        if getattr(self, "_moved", False) and self.win.winfo_y() <= 2 * TOP_MARGIN_PX:
            self._strip.dock(self._strip_height())
        self._moved = False

    def _strip_height(self) -> int:
        return TOP_MARGIN_PX + self.win.winfo_reqheight() + TOP_MARGIN_PX

    def _drag(self, event):
        if not self._moved:
            px, py = self._press_at
            if abs(event.x_root - px) + abs(event.y_root - py) < DRAG_START_PX:
                return  # hand shake during a click is not a drag
            self._moved = True
            self._strip.release()  # moved away from the top: give the space back
        dx, dy = self._drag_offset
        self.win.geometry(f"+{event.x_root - dx}+{event.y_root - dy}")

    def keep_on_top(self):
        self.win.attributes("-topmost", True)
        self.win.lift()

    def set_state(self, status: str, kind: str, paused: bool, voice_enabled: bool):
        """kind: "tracking", "paused" or "problem"."""
        state = (status, kind, paused, voice_enabled)
        if state == self._last_state:
            return
        self._last_state = state
        self.guide.set_guidance(voice_enabled)
        if status != self._status_text and kind != "tracking":
            self._end_badge()  # "Paused" and problems are never hidden behind a voice badge
        self._status_text = status
        if self._badge_job is None:
            self._status.configure(text=status)
        self._dot.configure(fg=STATUS_COLOURS[kind])
        self._paint(self._pause, "Resume" if paused else "Pause",
                    SUCCESS if paused else PANEL, BACKGROUND if paused else TEXT)

    def set_voice(self, state: str):
        """Muted (Voice: Off, grey), Standby (blue text), Command (blue) or Dictating (amber)."""
        typing = state == "dictating"
        mode, colour, text = {"muted": ("Off", PANEL, TEXT), "standby": ("Standby", PANEL, PRIMARY),
                              "command": ("Command", PRIMARY, BACKGROUND),
                              "dictating": ("Dictating", WARNING, BACKGROUND)}[state]
        self._paint(self._voice, f"Voice: {mode}", colour, text)
        muted = state == "muted"
        self._paint(self._mic, "Mic: Muted" if muted else "Mic: On", PANEL if muted else SUCCESS,
                    TEXT if muted else BACKGROUND)
        self._paint(self._dictate, f"Dictate: {'On' if typing else 'Off'}",
                    WARNING if typing else PANEL, BACKGROUND if typing else TEXT)

    def set_badge(self, text: str, kind: str):
        """kind: "valid", "invalid", "typing" or "info". Shown in the status area for a few seconds."""
        if self._badge_job is not None:
            self.win.after_cancel(self._badge_job)
        self._status.configure(text=fit_badge(text), bg=BADGE_COLOURS[kind], fg=BACKGROUND)
        self._badge_job = self.win.after(BADGE_MS, self._end_badge)

    def _end_badge(self):
        if self._badge_job is not None:
            self.win.after_cancel(self._badge_job)
            self._badge_job = None
        self._status.configure(text=self._status_text, bg=BACKGROUND, fg=SECONDARY)

    def set_preview(self, enabled: bool):
        self._camera.configure(text=f"Camera: {'on' if enabled else 'off'}")

    def set_edge_level(self, level: str):
        self._edge.configure(text=f"Edge: {level}")

    def set_recentering(self, active: bool):
        self._paint(self._recenter, "Cancel re-centre" if active else "Re-centre",
                    WARNING if active else PANEL, BACKGROUND if active else TEXT)
