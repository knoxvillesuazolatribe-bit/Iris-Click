"""The control bar's "? Voice Guide": a small list of the valid voice commands.

Non-activating like the bar, so opening it never takes keyboard focus from the
user's text box. It is a child of the bar's window, so its buttons are gaze targets.
"""

import tkinter as tk
from collections.abc import Callable

from app.desktop.display import make_tool_window

# (what to say, what it does). Each line is checked against commands.classify in the tests.
COMMAND_LINES = [
    ("Go to Facebook", "opens a website or app (also Messenger, YouTube)"),
    ("Scroll up / Scroll down", "scrolls the page"),
    ("Click", "clicks where the cursor is"),
    ("Start typing", "types what you say into the text box"),
]
TYPING_LINES = [
    ("Send / Press enter", "presses Enter"),
    ("Clear / Undo", "removes the last phrase"),
    ("Clear all", "empties the text box"),
    ("New line", "starts a new line"),
    ("Stop typing", "back to commands"),
]
GAP_PX = 8


class VoiceCheatSheet:
    def __init__(self, bar: tk.Toplevel, palette: dict[str, str], font: tuple,
                 on_guidance: Callable[[], None]):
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

        line("Voice: Command", title=True)
        for say, does in COMMAND_LINES:
            line(f"“{say}”", does)
        line("Voice: Dictating", title=True)
        for say, does in TYPING_LINES:
            line(f"“{say}”", does)
        line("Anything else", "shows ✕ Invalid and does nothing (or is typed while dictating)")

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
