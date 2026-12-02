"""Control bar layout on wide and narrow screens (H3 buttons wrap only when needed).

Runs in a child process: Tcl cannot start a second interpreter in the
pytest process on Windows (test_tracking_worker.py already owns one).
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parents[2]

SCRIPT = r"""
import json, queue, sys, tkinter as tk
sys.path.insert(0, ".")
from app.desktop.main_window import ControlBar

root = tk.Tk()
root.withdraw()
result = {}
for screen_w in (1920, 1366):
    bar = ControlBar(root, queue.Queue(), screen_w)
    bar.win.update_idletasks()
    first_row = bar._quit.master
    labels = lambda parent: [w.cget("text") for w in parent.pack_slaves() if isinstance(w, tk.Button)]
    result[screen_w] = {
        "width": bar.win.winfo_reqwidth(),
        "height": bar.win.winfo_reqheight(),
        "row1": labels(first_row),
        "row1_has_extras": bar._extra_row in first_row.pack_slaves(),
        "extras": labels(bar._extra_row),
        "extra_height": bar._extra_row.winfo_reqheight(),
        "button_height": bar._quit.winfo_reqheight(),
    }
    bar.win.destroy()
root.destroy()
print(json.dumps(result))
"""

ORIGINAL = ["Pause", "Voice: Off", "Camera: on", "Edge: medium", "Re-centre", "Recalibrate"]
ADDED = ["Home", "Back", "Forward", "Next Tab", "Keyboard",
         "Mic: Muted", "Dictate: Off", "Send / Enter", "Clear Text", "? Voice Guide"]  # panel revision: voice


@pytest.fixture(scope="module")
def layout():
    done = subprocess.run([sys.executable, "-c", SCRIPT], cwd=SERVER_DIR, capture_output=True,
                          text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return {int(k): v for k, v in json.loads(done.stdout.strip().splitlines()[-1]).items()}


@pytest.mark.parametrize("screen_w", [1920, 1366])
def test_added_buttons_are_on_a_second_row_that_fits(layout, screen_w):
    bar = layout[screen_w]
    assert bar["row1_has_extras"] is False
    assert bar["extras"] == ADDED
    assert bar["width"] <= 1366


HUD_SCRIPT = r"""
import json, queue, sys, tkinter as tk, tkinter.font as tkfont
sys.path.insert(0, ".")
from app.desktop.display import GWL_EXSTYLE, WS_EX_NOACTIVATE, _user32, foreground_window, toplevel_hwnd
from app.desktop.main_window import BACKGROUND, ERROR, FONT, PANEL, PRIMARY, SUCCESS, WARNING, ControlBar
from app.desktop.target_assist import tk_button_targets

root = tk.Tk()
root.withdraw()
q = queue.Queue()
bar = ControlBar(root, q, 1920)
bar.win.update()
font = tkfont.Font(font=FONT)
shape = lambda: (bar.win.winfo_reqwidth(), bar.win.winfo_reqheight())
out = {"shapes": [shape()], "modes": [], "badges": [], "overflow": []}
for mode in ("standby", "command", "dictating", "muted"):
    bar.set_voice(mode)
    bar.win.update()
    out["shapes"].append(shape())
    out["modes"].append([bar._voice.cget("text"), bar._voice.cget("bg"), bar._dictate.cget("text"), bar._mic.cget("text"), bar._mic.cget("bg")])
    for b in (bar._voice, bar._dictate, bar._mic):
        out["overflow"].append(font.measure(b.cget("text")) > b.winfo_width())
bar.set_state("Tracking", "tracking", False, True)
long = "\u270e Typing: \u201c" + "word " * 40 + "end\u201d"
for text, kind in (("\u2713 Valid", "valid"), (long, "typing"), ("\u2715 Invalid / Unrecognized command", "invalid")):
    bar.set_badge(text, kind)
    bar.set_state("Tracking", "tracking", False, kind == "valid")
    bar.win.update()
    out["shapes"].append(shape())
    out["badges"].append([bar._status.cget("text"), bar._status.cget("bg")])
out["guidance"] = bar.guide.guidance.cget("text")
bar.set_state("Paused.", "paused", True, True)
out["paused"] = [bar._status.cget("text"), bar._status.cget("bg")]
bar.set_badge("x", "info"); bar._end_badge()
out["after"] = [bar._status.cget("text"), bar._status.cget("bg")]
every = [w for row in (bar._quit.master, bar._extra_row) for w in row.pack_slaves() if isinstance(w, tk.Button)]
out["takefocus"] = sorted({str(w.cget("takefocus")) for w in every})
before = foreground_window()
for w in every:
    if w is not bar._quit:
        w.invoke()
bar.win.update()
out["guide_open"] = bar.guide.visible
out["guide_targets"] = len(tk_button_targets(bar.guide.win)) if bar.guide.visible else 0
out["front_kept"] = foreground_window() == before
out["noactivate"] = [bool(_user32.GetWindowLongW(toplevel_hwnd(w), GWL_EXSTYLE) & WS_EX_NOACTIVATE)
                     for w in (bar.win, bar.guide.win)]
bar.guide.guidance.invoke()
bar.guide.toggle()
out["guide_closed"] = not bar.guide.visible
out["commands"] = []
while not q.empty():
    out["commands"].append(q.get())
out["colours"] = [PRIMARY, WARNING, PANEL, SUCCESS, ERROR, BACKGROUND]
bar._strip.release()
root.destroy()
print(json.dumps(out))
"""


@pytest.fixture(scope="module")
def hud():
    done = subprocess.run([sys.executable, "-c", HUD_SCRIPT], cwd=SERVER_DIR, capture_output=True,
                          text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_voice_button_shows_the_mode(hud):
    primary, warning, panel, success, *_ = hud["colours"]
    assert hud["modes"] == [["Voice: Standby", panel, "Dictate: Off", "Mic: On", success],
                            ["Voice: Command", primary, "Dictate: Off", "Mic: On", success],
                            ["Voice: Dictating", warning, "Dictate: On", "Mic: On", success],
                            ["Voice: Off", panel, "Dictate: Off", "Mic: Muted", panel]]


def test_status_badges_are_coloured_and_keep_the_newest_words(hud):
    _, warning, _, success, error, _ = hud["colours"]
    valid, typing, invalid = hud["badges"]
    assert valid == ["\u2713 Valid", success]
    assert invalid == ["\u2715 Invalid / Unrecognized command", error]
    assert typing[1] == warning and typing[0].startswith("\u270e Typing: \u201c\u2026")
    assert typing[0].endswith("word end\u201d") and len(typing[0]) <= 56


def test_pause_and_problems_replace_a_badge_and_status_comes_back(hud):
    background = hud["colours"][-1]
    assert hud["paused"] == ["Paused.", background] and hud["after"] == ["Paused.", background]


def test_the_bar_never_changes_size_and_text_fits(hud):
    assert len({tuple(s) for s in hud["shapes"]}) == 1
    assert not any(hud["overflow"])


def test_buttons_queue_their_commands_and_never_take_focus(hud):
    assert {"mic", "voice", "dictate", "voice_send", "voice_clear"} <= set(hud["commands"])
    assert hud["takefocus"] == ["0"]
    assert hud["noactivate"] == [True, True]
    assert hud["front_kept"] is True  # pressing every button, with the guide opening


def test_voice_guide_opens_with_spoken_guidance_and_closes(hud):
    assert hud["guide_open"] and hud["guide_closed"]
    assert hud["guidance"] == "Spoken guidance: off" and hud["commands"][-1] == "toggle_voice"


@pytest.mark.parametrize("screen_w", [1920, 1366])
def test_original_buttons_keep_their_order_and_quit_stays_last(layout, screen_w):
    row1 = layout[screen_w]["row1"]
    assert row1[:len(ORIGINAL)] == ORIGINAL
    assert row1[-1] == "Quit"
