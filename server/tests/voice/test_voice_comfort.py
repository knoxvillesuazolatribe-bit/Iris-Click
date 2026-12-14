"""PWD comfort (2 Dec): soft chimes, "Read it back" (only with Dictate off; never typed), "Scratch that", a patient
pause for slow speech, spoken fillers, the Settings route, and bar contrast for low vision."""

import io
import wave

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.desktop import chimes as chimes_mod
from app.desktop.chimes import ECHO_S, TONES, Chimes, duration, tone_wav
from app.voice import commands as cmd
from app.voice import recognizer as rec
from app.voice.controller import CLOSING_S, NOTHING_TO_READ
from app.voice.recognizer import Heard
from app.voice.typing import VK_BACK

from tests.voice.test_voice_wake import FakeRecognizer, active, later, say, typed, voice, wake  # noqa: F401


@pytest.fixture
def comfort(voice):  # noqa: F811
    controller, log = voice
    log["chimes"], log["read"] = [], []
    controller._chime = log["chimes"].append
    controller._read_aloud = lambda text: log["read"].append(text.lower()) or True
    controller._scroll = lambda direction: True
    return controller, log


def backspaces(log):
    return sum(1 for batch in log["keys"] for e in batch if e[0] == "key" and e[1] == VK_BACK and not e[2])


# --- Chimes ----------------------------------------------------------------------------------------

def test_each_chime_is_a_short_soft_wav():
    for kind, notes in TONES.items():
        with wave.open(io.BytesIO(tone_wav(notes))) as w:
            assert (w.getnchannels(), w.getsampwidth()) == (1, 2)
            assert w.getnframes() / w.getframerate() == pytest.approx(duration(kind), abs=0.01)
        assert duration(kind) <= 0.3, kind  # short: never in the way


def test_chimes_play_async_and_count_as_irisclick_speaking(tmp_path):
    played, t = [], {"now": 10.0}
    chimes = Chimes(tmp_path, player=played.append, clock=lambda: t["now"])
    assert chimes.play("wake") and played[0].name == "chime_wake.wav" and played[0].exists()
    assert chimes.playing()
    t["now"] += duration("wake") + ECHO_S + 0.01
    assert not chimes.playing()
    assert chimes.play("nonsense") is False


def test_chimes_off_in_settings_play_nothing_and_errors_never_escape(tmp_path):
    played = []
    assert Chimes(tmp_path, enabled=lambda: False, player=played.append).play("done") is False and played == []

    def broken(_path):
        raise OSError("no sound device")
    assert Chimes(tmp_path, player=broken).play("done") is False


def test_the_controller_chimes_for_each_voice_event(comfort):
    controller, log = comfort
    active(controller)
    assert log["chimes"] == ["wake"]
    say(controller, "scroll down", commands=True)
    assert log["chimes"][-1] == "done"
    say(controller, "what is the weather", commands=True)
    assert log["chimes"][-1] == "invalid"
    say(controller, "type", commands=True)
    assert log["chimes"][-1] == "typing"
    count = len(log["chimes"])
    say(controller, "hello there", 0.8)  # dictated words: typed silently
    say(controller, "...", 0.8)          # noise while dictating: no error chime
    assert len(log["chimes"]) == count and typed(log).lower() == "hello there"
    wake(controller, "voice command off")
    later(controller, log, CLOSING_S + 1)
    assert log["chimes"][-1] == "sleep"


def test_while_a_chime_plays_the_microphone_is_ignored(voice, tmp_path):  # noqa: F811
    controller, log = voice
    t = {"now": 0.0}
    chimes = Chimes(tmp_path, player=lambda p: None, clock=lambda: t["now"])
    controller._speaking = chimes.playing
    active(controller, dictating=True)
    chimes.play("typing")
    say(controller, "beep", 0.9)
    assert typed(log) == ""
    t["now"] += 5
    say(controller, "hello", 0.9)
    assert typed(log).lower() == "hello"


# --- Read it back --------------------------------------------------------------------------------

@pytest.mark.parametrize("phrase", ["read it back", "basahin"])
def test_read_it_back_is_skipped_while_dictating(comfort, phrase):
    controller, log = comfort
    active(controller, dictating=True)
    say(controller, "hello there how are you", 0.8)
    wake(controller, phrase)                 # the small listener heard it (or noise taken for it)
    later(controller, log, CLOSING_S + 0.1)  # no sentence came with it
    assert log["read"] == [] and controller.state == "dictating"
    assert typed(log).lower() == "hello there how are you"  # the phrase is never typed either
    say(controller, phrase, commands=True)   # the command list heard it too: still nothing read
    assert log["read"] == [] and controller.state == "dictating"


@pytest.mark.parametrize("phrase", ["read it back", "basahin"])
def test_read_it_back_reads_what_was_dictated_once_dictate_is_off(comfort, phrase):
    controller, log = comfort
    active(controller, dictating=True)
    say(controller, "hello there how are you", 0.8)
    say(controller, "dictate off", commands=True)
    say(controller, phrase, commands=True)
    assert log["read"] == ["hello there how are you"] and controller.state == "command"


def test_read_it_back_after_sending_or_with_nothing_dictated(comfort):
    controller, log = comfort
    active(controller)
    say(controller, "read it back", commands=True)
    assert log["read"] == [] and log["badge"][-1][0] == f"✕ {NOTHING_TO_READ}"
    say(controller, "type", commands=True)
    say(controller, "on my way", 0.8)
    say(controller, "send", commands=True)
    say(controller, "dictate off", commands=True)
    say(controller, "read it back", commands=True)
    assert log["read"] == ["on my way"]


def test_one_breath_read_it_back_types_the_words_before_and_reads_nothing(comfort):
    controller, log = comfort
    active(controller, dictating=True)
    wake(controller, "read it back")
    say(controller, "I am at home read it back", 0.7)
    assert typed(log).lower() == "i am at home" and log["read"] == []


# --- Scratch that --------------------------------------------------------------------------------

def test_scratch_that_removes_only_the_last_phrase(comfort):
    controller, log = comfort
    active(controller, dictating=True)
    say(controller, "hello there", 0.8)
    say(controller, "how are you", 0.8)
    wake(controller, "scratch that")
    later(controller, log, CLOSING_S + 0.1)
    assert backspaces(log) == len(" how are you") and controller.state == "dictating"


def test_scratch_that_in_one_breath_never_types_those_words(comfort):
    controller, log = comfort
    active(controller, dictating=True)
    say(controller, "hello there", 0.8)
    wake(controller, "scratch that")
    say(controller, "oops wrong person scratch that", 0.7)
    later(controller, log, CLOSING_S + 1)
    assert typed(log).lower() == "hello there" and backspaces(log) == 0


def test_scratch_that_heard_by_both_listeners_removes_one_phrase(comfort):
    controller, log = comfort
    active(controller, dictating=True)
    say(controller, "hello there", 0.8)
    say(controller, "how are you", 0.8)
    say(controller, "scratch that", commands=True)  # the command list won this time
    wake(controller, "scratch that")                # and the small listener heard it too
    later(controller, log, CLOSING_S + 1)
    assert backspaces(log) == len(" how are you")


def test_scratch_that_works_in_command_mode_too():
    assert cmd.classify("scratch that", 0.9).action == cmd.CLEAR
    assert cmd.classify("scratch that", 0.4).kind == cmd.INVALID  # a careful phrase


# --- Patient pace ----------------------------------------------------------------------------------

def test_patient_pace_waits_longer_before_a_sentence_ends(voice, monkeypatch):  # noqa: F811
    monkeypatch.delenv(rec.PAUSE_ENV, raising=False)
    assert rec.dictation_pause_ms() == rec.DICTATION_END_MS == 300
    assert rec.dictation_pause_ms(patient=True) == rec.PATIENT_END_MS == 1500
    controller, _ = voice
    controller._pacing = lambda: "patient"
    controller.mic_pressed()
    assert controller._recognizer.patient is True
    controller.mic_pressed()
    controller._pacing = lambda: "normal"
    controller.mic_pressed()
    assert controller._recognizer.patient is False


def test_a_slow_speaker_pausing_mid_sentence_is_typed_as_one_message(voice):  # noqa: F811
    controller, log = voice
    active(controller, dictating=True)
    for piece in ("I would like", "to go", "to the clinic tomorrow"):  # pauses longer than the setting
        say(controller, piece, 0.7)
    assert typed(log).lower() == "i would like to go to the clinic tomorrow"


# --- Fillers ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("spoken", ["uh open facebook", "um um open facebook", "paki open facebook",
                                    "erm go to facebook"])
def test_spoken_fillers_before_a_command_are_dropped(spoken):
    result = cmd.classify(spoken, 0.9, False, frozenset({"facebook"}))
    assert (result.kind, result.name) == (cmd.NAVIGATE, "facebook")


def test_fillers_are_kept_while_dictating():
    assert cmd.classify("uh I think so", 0.9, typing=True).text.lower() == "uh i think so"


# --- Settings route ------------------------------------------------------------------------------------

def test_voice_comfort_is_saved_on_this_computer(tmp_path, monkeypatch):
    from app.api.routes import desktop_voice
    from app.config import get_settings
    from app.workers.worker_extras import comfort_reader
    settings = get_settings().model_copy(update={"device_settings_path": tmp_path / "device.json"})
    monkeypatch.setattr(desktop_voice, "get_settings", lambda: settings)
    app = FastAPI()
    app.include_router(desktop_voice.router, prefix="/api")
    client = TestClient(app)
    assert client.get("/api/desktop/voice-comfort").json() == {"chimes": True, "pacing": "normal"}
    assert client.put("/api/desktop/voice-comfort", json={"pacing": "patient"}).json() == \
        {"chimes": True, "pacing": "patient"}
    assert client.put("/api/desktop/voice-comfort", json={"chimes": False}).json()["chimes"] is False
    assert client.put("/api/desktop/voice-comfort", json={"pacing": "turbo"}).status_code == 422
    t = {"now": 0.0}
    read = comfort_reader(settings, clock=lambda: t["now"])
    assert (read().voice_chimes, read().voice_pacing) == (False, "patient")


# --- Contrast (low vision) -------------------------------------------------------------------------------

def _luminance(hex_colour: str) -> float:
    channels = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_every_control_bar_button_state_has_at_least_4_5_to_1_contrast():
    from app.desktop import main_window as mw
    pairs = {  # (text, background) for every look a bar button can have
        "plain": (mw.TEXT, mw.PANEL), "voice standby": (mw.PRIMARY, mw.PANEL),
        "voice command": (mw.BACKGROUND, mw.PRIMARY), "dictating": (mw.BACKGROUND, mw.WARNING),
        "mic on / resume": (mw.BACKGROUND, mw.SUCCESS), "spoken flash": (mw.BACKGROUND, mw.TEXT),
        "pressed": (mw.BACKGROUND, mw.PRIMARY), "status": (mw.SECONDARY, mw.BACKGROUND),
        **{f"badge {k}": (mw.BACKGROUND, v) for k, v in mw.BADGE_COLOURS.items()},
    }
    low = {name: round(contrast(*p), 2) for name, p in pairs.items() if contrast(*p) < 4.5}
    assert low == {}
    assert chimes_mod.VOLUME <= 0.2  # and the chimes stay soft
