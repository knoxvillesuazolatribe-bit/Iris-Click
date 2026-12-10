"""The control bar's "? Voice Guide": a small list of the valid voice commands.

Non-activating like the bar, so opening it never takes keyboard focus from the
user's text box. It is a child of the bar's window, so its buttons are gaze targets.
"""

import tkinter as tk
from collections.abc import Callable

from app.desktop.display import make_tool_window

# (what to say, what it does). Each line is checked against commands.classify in the tests.
STANDBY_LINES = [
    ("Voice command on / Open voice command", "starts listening for commands"),
]
COMMAND_LINES = [
    ("Open Facebook", "opens a website (Gmail, YouTube...)"),
    ("Open Notepad", "starts an app"),
    ("Go to reddit dot com", "opens a web address"),
    ("Search for water cycle", "searches Google"),
    ("Scroll up / Scroll down", "scrolls the page"),
    ("Click", "clicks at the cursor"),
    ("Type / Dictate on", "types what you say"),
    ("Check microphone", "measures the room noise"),
    ("Voice command off / Close voice command", "back to standby"),
]
# The control bar said aloud (in Voice: Command): the same as pressing the button, which lights up.
BAR_LINES = [
    ("Pause tracking / Resume tracking", ""),
    ("Camera on / Camera off", ""),
    ("Edge low / Edge medium", ""),
    ("Edge high / Edge off", ""),
    ("Recenter / Recalibrate", ""),
    ("Calibrate / Go home", ""),
    ("Go back / Go forward", ""),
    ("Next tab / Open keyboard", ""),
    ("Close keyboard / Mic off", ""),
    ("Send / Clear text", ""),
    ("Voice guide / Close voice guide", ""),
]
# Tagalog (said in Voice: Command unless marked as while dictating). Heard by the English recogniser,
# so they are longer phrases that do not occur in everyday talk.
TAGALOG_LINES = [
    ("Buksan ang voice command", False),
    ("Patayin ang voice command", False),
    ("Buksan ang Facebook / Pumunta sa YouTube", False),
    ("Mag-type / Magsulat", False),
    ("Mag-scroll pataas / Mag-scroll pababa", False),
]
# Keypress navigation (in Voice: Command): the key goes to the app in front. A count may follow.
KEY_LINES = [
    ("Tab / Shift tab", ""),
    ("Next field / Previous field", ""),
    ("Press enter / Escape", ""),
    ("Arrow up / Arrow down", ""),
    ("Arrow left / Arrow right", ""),
    ("Page up / Page down", ""),
    ("Press space / Backspace", ""),
    ("Switch window / Address bar", ""),
    ("Arrow down 3 times", ""),
]
TYPING_LINES = [
    ("Send / Press enter", "presses Enter"),
    ("Delete last word / Backspace", "fixes a mistake"),
    ("Scratch that / Undo", "removes the last phrase"),
    ("Read it back / Basahin", "reads your message aloud"),
    ("Clear all", "empties the text box"),
    ("New line", "starts a new line"),
    ("Dictate off / Stop typing", "back to commands"),
    ("Mic off / Voice guide", "the Mic and Voice Guide buttons"),
]
GAP_PX = 8


class VoiceCheatSheet:
    def __init__(self, bar: tk.Toplevel, palette: dict[str, str], font: tuple,
                 on_guidance: Callable[[], None], on_check_mic: Callable[[], None] | None = None):
        self._bar = bar
        self.win = tk.Toplevel(bar, bg=palette["primary"])
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        body = tk.Frame(self.win, bg=palette["background"], padx=14, pady=10)
        body.pack(padx=2, pady=2)
        row = 0

        def line(left: str, right: str = "", title: bool = False) -> None:
            nonlocal row
            tk.Label(body, text=left, font=font, bg=palette["background"], anchor="w",
                     fg=palette["primary"] if title else palette["text"]).grid(row=row, column=0, sticky="w")
            tk.Label(body, text=right, font=("Segoe UI", 11), bg=palette["background"], anchor="w",
                     fg=palette["secondary"]).grid(row=row, column=1, sticky="w", padx=(16, 0))
            row += 1

        line("Voice: Standby", title=True)
        for say, does in STANDBY_LINES:
            line(f"“{say}”", does)
        line("Voice: Command", title=True)
        for say, does in COMMAND_LINES:
            line(f"“{say}”", does)
        line("Voice: Dictating", title=True)
        for say, does in TYPING_LINES:
            line(f"“{say}”", does)
        line("Mic button", "Muted: nothing is heard")
        # Second column: the control bar said aloud (the button lights up). Quit is never by voice.
        side = tk.Frame(body, bg=palette["background"])
        side.grid(row=0, column=2, rowspan=row, sticky="nw", padx=(24, 0))
        tk.Label(side, text="Control bar: say the button", font=font, bg=palette["background"],
                 fg=palette["primary"], anchor="w").pack(anchor="w")
        for say, _ in BAR_LINES:
            tk.Label(side, text=say.replace(" / ", "  ·  "), font=("Segoe UI", 11), bg=palette["background"],
                     fg=palette["text"], anchor="w").pack(anchor="w")
        tk.Label(side, text="Quit: press the button", font=("Segoe UI", 11), bg=palette["background"],
                 fg=palette["secondary"], anchor="w").pack(anchor="w")
        tk.Label(side, text="Tagalog", font=font, bg=palette["background"], fg=palette["primary"],
                 anchor="w").pack(anchor="w", pady=(8, 0))
        for say, typing in TAGALOG_LINES:
            tk.Label(side, text=say.replace(" / ", "  ·  ") + ("  (dictating)" if typing else ""),
                     font=("Segoe UI", 11), bg=palette["background"], fg=palette["text"], anchor="w").pack(anchor="w")
        tk.Label(side, text="While dictating: Send · Clear text · Dictate off", font=("Segoe UI", 11),
                 bg=palette["background"], fg=palette["secondary"], anchor="w").pack(anchor="w")
        line("Anything else", "✕ Invalid: nothing happens (typed while dictating)")
        # Third column: keypress navigation, like the keys on a keyboard.
        keys = tk.Frame(body, bg=palette["background"])
        keys.grid(row=0, column=3, rowspan=row, sticky="nw", padx=(24, 0))
        tk.Label(keys, text="Keys: say the key", font=font, bg=palette["background"],
                 fg=palette["primary"], anchor="w").pack(anchor="w")
        for say, _ in KEY_LINES:
            tk.Label(keys, text=say.replace(" / ", "  ·  "), font=("Segoe UI", 11), bg=palette["background"],
                     fg=palette["text"], anchor="w").pack(anchor="w")
        tk.Label(keys, text="Goes to the app in front", font=("Segoe UI", 11), bg=palette["background"],
                 fg=palette["secondary"], anchor="w").pack(anchor="w")

        buttons = tk.Frame(body, bg=palette["background"])
        buttons.grid(row=row, column=0, columnspan=2, sticky="w", pady=(10, 0))

        def button(text: str, command: Callable[[], None]) -> tk.Button:
            made = tk.Button(buttons, text=text, font=font, bg=palette["panel"], fg=palette["text"],
                             activebackground=palette["primary"], activeforeground=palette["background"],
                             relief="flat", padx=14, pady=8, bd=0, highlightthickness=0, cursor="hand2",
                             takefocus=0, command=command)
            made.pack(side="left", padx=(0, 6))
            return made

        self.guidance = button("Spoken guidance: on", on_guidance)
        if on_check_mic is not None:  # room noise measured again on the next phrase
            button("Check microphone", on_check_mic)
        button("Close", self.hide)
        self.win.withdraw()
        make_tool_window(self.win)

    @property
    def visible(self) -> bool:
        return self.win.state() != "withdrawn"

    def set_guidance(self, enabled: bool) -> None:
        self.guidance.configure(text=f"Spoken guidance: {'on' if enabled else 'off'}")

    def toggle(self) -> None:
        if self.visible:
            self.hide()
            return
        self.win.update_idletasks()
        bar, width, height = self._bar, self.win.winfo_reqwidth(), self.win.winfo_reqheight()
        x = min(bar.winfo_x() + bar.winfo_width() - width, bar.winfo_screenwidth() - width)
        y = bar.winfo_y() + bar.winfo_height() + GAP_PX
        if y + height > bar.winfo_screenheight():  # the bar was dragged low: open above it
            y = bar.winfo_y() - height - GAP_PX
        self.win.geometry(f"+{max(0, x)}+{max(0, y)}")
        self.win.deiconify()
        make_tool_window(self.win)
        self.win.attributes("-topmost", True)

    def hide(self) -> None:
        self.win.withdraw()
