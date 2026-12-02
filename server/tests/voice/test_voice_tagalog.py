"""Tagalog voice commands. The Windows recogniser is English, so only phrases it heard reliably in a
measurement (2 Dec) are commands; Tagalog speech while dictating is typed as heard."""

import pytest

from app.voice import commands as cmd
from app.voice import spoken
from app.voice.wake import SLEEP_PHRASES, WAKE_PHRASES, sleep_tail
from app.voice.typing import VoiceTyper

from tests.voice.test_voice_commands import say, shortcut_file, voice  # noqa: F401 (fixtures)

NAMES = frozenset({"facebook", "youtube", "messenger", "notepad"})


@pytest.mark.parametrize("spoken_text,name", [
    ("Buksan ang Facebook", "facebook"), ("Pumunta sa YouTube", "youtube"),
    ("buksan ang Messenger", "messenger"), ("Buksan Notepad", "notepad"),
])
def test_open_a_site_or_app_in_tagalog(spoken_text, name):
    result = cmd.classify(spoken_text, 0.9, False, NAMES)
    assert (result.kind, result.name) == (cmd.NAVIGATE, name)


def test_tagalog_open_phrases_are_in_the_grammar():
    phrases = set(cmd.command_phrases({"facebook"}))
    assert {"buksan ang facebook", "pumunta sa facebook", "mag type", "magsulat",
            "mag scroll pataas", "mag scroll pababa"} <= phrases


@pytest.mark.parametrize("spoken_text,action", [
    ("Mag-type", cmd.START_TYPING), ("Magsulat", cmd.START_TYPING), ("Simulang mag-type", cmd.START_TYPING),
    ("Mag-scroll pataas", cmd.SCROLL_UP), ("Mag-scroll pababa", cmd.SCROLL_DOWN),
    ("Buksan ang voice command", cmd.WAKE), ("Patayin ang voice command", cmd.SLEEP),
])
def test_tagalog_actions(spoken_text, action):
    assert cmd.classify(spoken_text, 0.9).action == action


def test_wake_and_sleep_in_tagalog_are_whole_phrases_only():
    assert "buksan ang voice command" in WAKE_PHRASES and "patayin ang voice command" in SLEEP_PHRASES
    for word in ("gising", "tulog", "hinto", "makinig ka", "tigil muna"):  # everyday talk
        assert word not in WAKE_PHRASES + SLEEP_PHRASES
        assert cmd.classify(word, 0.95).kind == cmd.INVALID


def test_sleeping_in_tagalog_while_dictating_never_types_the_phrase(voice):
    controller, log, _ = voice
    assert cmd.classify("patayin ang voice command", 0.9, typing=True).action == cmd.SLEEP
    assert sleep_tail("Salamat po patayin ang voice command") == (1.0, "Salamat po")
    controller.toggle()
    say(controller, "mag type")
    assert controller.typing
    say(controller, "patayin ang voice command")
    assert controller.state == "standby" and not any("patayin" in str(k) for k in log["keys"])


def test_tagalog_and_taglish_dictation_is_typed_as_said():
    for text in ("Kumusta ka na, papunta na ako diyan sa Mandaue", "Salamat sa'yo, Señor Niño",
                 "Buksan mo ang pinto", "Pumunta ka sa palengke"):
        result = cmd.classify(text, 0.6, typing=True, known_names=NAMES)
        assert result.kind == cmd.DICTATION and result.text.rstrip(".") == text.rstrip(".")


def test_tagalog_characters_are_typed_exactly():
    sent = []
    typer = VoiceTyper(send_events=sent.append)
    text = "Ñino, sa'yo — Señora ng Cebu"
    typer.type_text(text)
    assert "".join(e[1] for batch in sent for e in batch if e[0] == "char") == text


def test_editing_words_that_the_recogniser_cannot_hear_are_not_commands():
    # Measured: "Ipadala" was never heard and "Itigil ang pag-type" became "type"; while dictating they are words.
    for text in ("ipadala", "burahin", "itigil ang pag type", "bagong linya"):
        assert cmd.classify(text, 0.9, typing=True).kind == cmd.DICTATION, text
        assert text not in cmd.typing_phrases()
    assert cmd.classify("burahin mo na lang yan", 0.9).kind == cmd.INVALID


def test_everyday_tagalog_never_opens_anything():
    for text in ("buksan mo ang pinto", "patayin mo ang ilaw", "pupunta ako sa palengke", "tapos na ako"):
        assert cmd.classify(text, 0.9, False, NAMES).kind == cmd.INVALID, text
    assert spoken.web_search("pumunta ka sa palengke") is None
