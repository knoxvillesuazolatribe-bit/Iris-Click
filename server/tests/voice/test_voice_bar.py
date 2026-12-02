"""The control bar said aloud (panel revision): each button's phrase does what pressing it does,
and the button lights up. Quit is never by voice."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.desktop import system_tray
from app.voice import commands as cmd
from app.workers import tracking_worker as tw

from tests.voice.test_voice_commands import FakeRecognizer, say, shortcut_file, voice  # noqa: F401 (fixtures)

SERVER_DIR = Path(__file__).resolve().parents[2]
BAR_IDS = {getattr(system_tray, n) for n in dir(system_tray) if n.isupper() and isinstance(getattr(system_tray, n), str)}


@pytest.mark.parametrize("spoken,button,want", [
    ("Pause tracking", "pause", True), ("resume tracking", "pause", False),
    ("camera off", "toggle_preview", False), ("Edge high", "cycle_edge", "high"), ("change edge", "cycle_edge", None),
    ("re-centre", "recenter", None), ("Recalibrate", "recalibrate", None), ("calibrate", "calibrate_here", None),
    ("go home", "home", None), ("go back", "back", None), ("go forward", "forward", None),
    ("next tab", "next_tab", None), ("open keyboard", "keyboard", True), ("close keyboard", "keyboard", False),
    ("voice guide", cmd.GUIDE, True), ("close voice guide", cmd.GUIDE, False),
])
def test_each_button_phrase_names_its_button(spoken, button, want):
    result = cmd.classify(spoken, 0.9)
    assert (result.kind, result.action, result.button, result.want) == (cmd.ACTION, cmd.BAR, button, want)
    assert button in BAR_IDS | {cmd.GUIDE} and button != system_tray.QUIT


def test_every_button_phrase_is_in_the_grammar_and_quit_is_not():
    phrases = set(cmd.command_phrases(set()))
    assert set(cmd.BAR_COMMAND) | set(cmd.BAR_ANY_MODE) | cmd.MIC_OFF_PHRASES <= phrases
    assert not {"quit", "quit irisclick", "close irisclick", "exit"} & phrases
    assert cmd.classify("quit", 0.95).kind == cmd.INVALID


@pytest.mark.parametrize("spoken,action", [("clear text", cmd.CLEAR), ("Clear", cmd.CLEAR), ("send", cmd.SEND),
                                           ("press enter", cmd.SEND), ("mic off", cmd.MIC_OFF),
                                           ("dictate on", cmd.START_TYPING)])
def test_send_clear_mic_and_dictate_work_outside_dictation(spoken, action):
    assert cmd.classify(spoken, 0.9).action == action


@pytest.mark.parametrize("spoken,action", [("dictate off", cmd.STOP_TYPING), ("dictation off", cmd.STOP_TYPING),
                                           ("clear text", cmd.CLEAR), ("mic off", cmd.MIC_OFF)])
def test_voice_buttons_work_while_dictating(spoken, action):
    assert cmd.classify(spoken, 0.9, typing=True).action == action
    assert spoken in cmd.typing_phrases()


def test_while_dictating_other_button_names_are_typed_words():
    for spoken in ("go back", "next tab", "pause tracking", "camera off", "go home"):
        assert cmd.classify(spoken, 0.9, typing=True).kind == cmd.DICTATION, spoken
    assert cmd.classify("voice guide", 0.9, typing=True).button == cmd.GUIDE


def test_risky_ones_stay_dictation_only_or_need_a_clear_match():
    assert cmd.classify("clear all", 0.9).reason == 'Say "Start typing" first'  # would empty any document
    assert cmd.classify("dictate off", 0.9).reason == "Dictate is already off"
    for spoken in ("go back", "recalibrate", "mic off", "send", "clear text"):
        assert cmd.classify(spoken, 0.4).kind == cmd.INVALID, spoken


def test_spoken_buttons_reach_the_bar_and_light_up(voice):
    controller, log, _ = voice
    pressed, lit = [], []
    controller._bar = lambda button, want: pressed.append((button, want)) or (True, "Tracking paused")
    controller._flash = lit.append
    controller.toggle()
    say(controller, "pause tracking")
    assert pressed == [("pause", True)] and lit == ["pause"]
    assert log["badge"][-1][0] == "✓ Valid: “pause tracking” → Tracking paused"
    say(controller, "dictate on")
    say(controller, "dictate off")
    assert controller.typing is False and lit[-2:] == ["dictate", "dictate"]
    say(controller, "send")
    assert lit[-1] == "voice_send" and log["keys"]  # Enter pressed outside dictation too
    say(controller, "mic off")
    assert controller.muted and lit[-1] == "mic" and log["state"][-1] == "muted"


def test_a_refused_button_shows_why(voice):
    controller, log, _ = voice
    controller._bar = lambda button, want: (False, "Not a control bar button")
    controller.toggle()
    say(controller, "go back")
    assert log["badge"][-1][0] == "✕ Not a control bar button"


class FakeWorker:
    def __init__(self):
        self.paused, self.commands, self.edges = False, [], []
        self.preview = SimpleNamespace(visible=True)
        self._extras = SimpleNamespace(keyboard=SimpleNamespace(visible=False))
        self.navigator = SimpleNamespace(config=SimpleNamespace(edge_sensitivity="medium"))
        guide = SimpleNamespace(visible=False)
        guide.toggle = lambda: setattr(guide, "visible", not guide.visible)
        self.bar = SimpleNamespace(guide=guide)
        self.commands = SimpleNamespace(put=self.commands.append, sent=self.commands)

    def _set_edge(self, level, now):
        self.edges.append(level)


def test_the_worker_presses_the_button_unless_it_is_already_so():
    w = FakeWorker()
    assert tw.spoken_button(w, "pause", True) == (True, "Tracking paused")
    w.paused = True
    assert tw.spoken_button(w, "pause", True) == (True, "Tracking is already paused")
    assert tw.spoken_button(w, "pause", False) == (True, "Tracking resumed")
    assert tw.spoken_button(w, "toggle_preview", True) == (True, "Camera is already on")
    assert tw.spoken_button(w, "keyboard", True) == (True, "Keyboard open")
    assert w.commands.sent == ["pause", "pause", "keyboard"]  # the same queue as the buttons
    assert tw.spoken_button(w, "voice_guide", True) == (True, "Voice Guide open") and w.bar.guide.visible
    assert tw.spoken_button(w, "cycle_edge", "high") == (True, "Edge high") and w.edges == ["high"]
    assert tw.spoken_button(w, "cycle_edge", "medium") == (True, "Edge is already medium")
    assert tw.spoken_button(w, "back", None) == (True, "Back pressed") and w.commands.sent[-1] == "back"


def test_the_worker_never_quits_by_voice():
    w = FakeWorker()
    assert tw.spoken_button(w, "quit", None) == (False, "Not a control bar button")
    assert tw.spoken_button(None, "pause", True) == (False, "IrisClick is closing")
    assert "quit" not in w.commands.sent


FLASH_SCRIPT = r"""
import json, queue, sys, time, tkinter as tk
sys.path.insert(0, ".")
from app.desktop.main_window import FLASH_MS, PANEL, TEXT, WARNING, ControlBar
from app.voice import commands as cmd

root = tk.Tk(); root.withdraw()
bar = ControlBar(root, queue.Queue(), 1920)
def wait(ms):
    end = time.monotonic() + ms / 1000
    while time.monotonic() < end:
        root.update(); time.sleep(0.01)
out = {}
bar.flash("voice_clear"); root.update()
out["lit"] = bar._by_command["voice_clear"].cget("bg")
wait(FLASH_MS + 200)
out["after"] = bar._by_command["voice_clear"].cget("bg")
bar.flash("dictate"); bar.set_voice("dictating"); root.update()
out["dictate_lit"] = [bar._dictate.cget("bg"), bar._dictate.cget("text")]
wait(FLASH_MS + 200)
out["dictate_after"] = bar._dictate.cget("bg")
bar.flash("nothing")
ids = {b for b, _ in list(cmd.BAR_COMMAND.values()) + list(cmd.BAR_ANY_MODE.values())}
out["missing"] = sorted(ids - set(bar._by_command))
out["quit_listed"] = "quit" in bar._by_command
out["colours"] = [TEXT, PANEL, WARNING]
bar._strip.release(); root.destroy()
print(json.dumps(out))
"""


def test_a_spoken_button_lights_up_then_shows_its_state():
    done = subprocess.run([sys.executable, "-c", FLASH_SCRIPT], cwd=SERVER_DIR, capture_output=True,
                          text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout.strip().splitlines()[-1])
    text, panel, warning = out["colours"]
    assert out["lit"] == text and out["after"] == panel
    assert out["dictate_lit"] == [text, "Dictate: On"] and out["dictate_after"] == warning
    assert out["missing"] == [] and out["quit_listed"] is False
