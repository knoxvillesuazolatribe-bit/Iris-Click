"""Panel recommendation: "Implement keypress navigation and voice command like Siri".

Keypress navigation by voice ("Tab", "Previous field", "Escape", "Arrow down 3 times", "Switch window",
"Address bar") goes to the app in front, never while dictating (there these are words of a message).
"""

import pytest

from app.voice import commands as cmd
from app.voice.typing import (EXTENDED_KEYS, NAV_KEYS, VK_BACK, VK_CONTROL, VK_DOWN, VK_ESCAPE, VK_MENU,
                              VK_RETURN, VK_SHIFT, VK_TAB, VK_UP, key_combo, nav_key_events)

from tests.voice.test_voice_wake import FakeRecognizer, active, say, typed, voice, wake  # noqa: F401

KEYS = {
    "tab": "tab", "next field": "tab", "press tab": "tab",
    "shift tab": "shift_tab", "previous field": "shift_tab",
    "escape": "escape", "press escape": "escape",
    "arrow up": "up", "up arrow": "up", "arrow down": "down", "press down": "down",
    "arrow left": "left", "arrow right": "right",
    "page up": "page_up", "page down": "page_down", "press space": "space",
    "switch window": "switch_window", "alt tab": "switch_window", "next window": "switch_window",
    "address bar": "address_bar", "go to address bar": "address_bar",
}


@pytest.mark.parametrize("said,key", KEYS.items())
def test_each_key_phrase_is_a_keypress(said, key):
    result = cmd.classify(said, 0.9)
    assert (result.kind, result.action, result.button, result.times) == (cmd.ACTION, cmd.KEY, key, 1)


@pytest.mark.parametrize("said,key,times", [
    ("arrow down 3 times", "down", 3), ("arrow down three times", "down", 3), ("press tab twice", "tab", 2),
    ("page down two times", "page_down", 2), ("tab 10 times", "tab", 10), ("Next field 2 times.", "tab", 2),
])
def test_a_count_repeats_the_key(said, key, times):
    result = cmd.classify(said, 0.9)
    assert (result.action, result.button, result.times) == (cmd.KEY, key, times)


@pytest.mark.parametrize("said", ["arrow down 50 times", "arrow down 0 times", "banana 3 times"])
def test_odd_counts_or_words_are_not_keys(said):
    assert cmd.classify(said, 0.9).action != cmd.KEY


def test_a_guessed_key_is_never_pressed():
    assert cmd.classify("tab", 0.4).kind == cmd.INVALID
    assert cmd.classify("arrow down 3 times", 0.4).kind == cmd.INVALID


def test_while_dictating_key_words_are_typed_as_words():
    assert cmd.classify("arrow down", 0.9, typing=True).kind == cmd.DICTATION
    assert cmd.classify("switch window", 0.9, typing=True).kind == cmd.DICTATION


def test_enter_and_backspace_work_outside_dictation_too():
    assert cmd.classify("enter", 0.9).action == cmd.SEND
    assert cmd.classify("press enter", 0.9).action == cmd.SEND
    assert cmd.classify("backspace", 0.9).action == cmd.BACKSPACE


def test_every_key_phrase_is_in_the_command_grammar():
    assert set(cmd.KEY_PHRASES) <= set(cmd.command_phrases(set()))
    assert not set(cmd.KEY_PHRASES) & set(cmd.typing_phrases())


def test_key_events_are_whole_presses_in_order():
    assert nav_key_events("tab") == key_combo(VK_TAB)
    assert nav_key_events("shift_tab") == [("key", VK_SHIFT, False), ("key", VK_TAB, False),
                                           ("key", VK_TAB, True), ("key", VK_SHIFT, True)]
    assert nav_key_events("switch_window") == key_combo(VK_MENU, VK_TAB)
    assert nav_key_events("address_bar") == key_combo(VK_CONTROL, ord("L"))
    assert nav_key_events("down", 3) == key_combo(VK_DOWN) * 3
    assert {VK_UP, VK_DOWN} <= EXTENDED_KEYS and VK_TAB not in EXTENDED_KEYS
    assert set(KEYS.values()) <= set(NAV_KEYS)


def keys_sent(log):
    return [e for batch in log["keys"] for e in batch]


@pytest.mark.parametrize("said,events", [
    ("tab", key_combo(VK_TAB)), ("previous field", key_combo(VK_SHIFT, VK_TAB)),
    ("escape", key_combo(VK_ESCAPE)), ("arrow down 3 times", key_combo(VK_DOWN) * 3),
    ("switch window", key_combo(VK_MENU, VK_TAB)), ("enter", key_combo(VK_RETURN)),
    ("backspace", key_combo(VK_BACK)),
])
def test_spoken_keys_reach_the_app_and_show_on_the_badge(voice, said, events):  # noqa: F811
    controller, log = voice
    active(controller)
    log["keys"].clear()
    say(controller, said, commands=True)
    assert keys_sent(log) == events
    assert log["badge"][-1][1] == "valid" and log["badge"][-1][0].startswith("✓")
    assert controller.state == "command"


def test_keys_only_while_voice_is_active(voice):  # noqa: F811
    controller, log = voice
    controller.mic_pressed()                       # Standby: only the wake phrase is heard
    say(controller, "tab", commands=True)
    assert keys_sent(log) == []
    wake(controller)
    say(controller, "tab", commands=True)
    assert keys_sent(log) == key_combo(VK_TAB)


def test_siri_like_flow_wake_open_tab_type_send(voice):  # noqa: F811
    controller, log = voice
    controller._known = lambda: frozenset({"facebook"})
    active(controller)                             # "Voice command on"
    say(controller, "go to facebook", commands=True)
    assert log["urls"] and "facebook" in log["urls"][-1]
    say(controller, "next field", commands=True)
    say(controller, "type", commands=True)         # dictation into the field
    say(controller, "hello there", 0.8)
    log["keys"].clear()
    say(controller, "send", commands=True)
    assert typed(log) == "" and keys_sent(log) == key_combo(VK_RETURN)
