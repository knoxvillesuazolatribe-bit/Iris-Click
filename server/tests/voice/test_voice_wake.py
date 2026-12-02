"""Muted / Standby / Active: "Voice command on" and "Voice command off", no leaked text, Muted isolation.

No microphone is used and no keys are sent: results are fed in and key presses are captured.
"""

from types import SimpleNamespace as NS

import pytest

from app.voice import commands as cmd
from app.voice import recognizer as rec
from app.voice import shortcuts, installed_apps
from app.voice.controller import ACTIVE_IDLE_S, CLOSING_S, HOLD_S, UNMUTE_FIRST, VoiceController
from app.voice.recognizer import Heard, Recognizer
from app.voice.typing import VK_BACK, VK_RETURN, VoiceTyper
from app.voice.wake import DECOYS, MIN_SCORE, SLEEP_PHRASES, SURE_TAIL, WAKE_PHRASES, min_score, sleep_tail


class FakeRecognizer:
    free_listening = True

    def __init__(self, on_heard, on_error):
        self.on_heard, self.on_error = on_heard, on_error
        self.started, self.awake, self.typing, self.calls = False, None, False, []

    def start(self, phrases):
        self.started, self.phrases = True, phrases
        self.calls.append("start")

    set_phrases = start

    def stop(self):
        self.started = False
        self.calls.append("stop")

    def set_awake(self, awake):
        self.awake = awake
        self.calls.append(f"awake {awake}")

    def set_typing(self, typing):
        self.typing = typing


@pytest.fixture
def voice(monkeypatch, tmp_path):
    monkeypatch.setattr(shortcuts, "SHORTCUTS_PATH", tmp_path / "v.json")
    monkeypatch.setattr(installed_apps, "installed", dict)
    log = {"badge": [], "urls": [], "keys": [], "state": [], "speaking": False, "t": 100.0}
    controller = VoiceController(
        feedback=lambda text, ok: None, on_state=log["state"].append, open_url=log["urls"].append,
        open_app=lambda a: None, badge=lambda text, kind: log["badge"].append((text, kind)),
        typer=VoiceTyper(send_events=lambda e: log["keys"].append(e) or True, window=lambda: 1,
                         clock=lambda: log["t"], window_class=lambda: ""),
        recognizer_factory=FakeRecognizer, clock=lambda: log["t"], speaking=lambda: log["speaking"],
        apps_version=lambda: 1)
    return controller, log


def wake(controller, text="voice command on", score=0.93):
    controller._recognizer.on_heard(Heard(text, score, True, wake=True))
    controller.process_pending()


def sleep(controller, text="voice command off", score=0.93):
    wake(controller, text, score)


def say(controller, text, confidence=0.9, commands=False):
    controller._recognizer.on_heard(Heard(text, confidence, commands))
    controller.process_pending()


def later(controller, log, seconds):
    log["t"] += seconds
    controller.process_pending()


def typed(log):
    return "".join(e[1] for batch in log["keys"] for e in batch if e[0] == "char")


def active(controller, dictating=False):
    controller.mic_pressed()
    wake(controller)
    if dictating:
        say(controller, "type", commands=True)
    assert controller.state == ("dictating" if dictating else "command")


# --- Muted ---------------------------------------------------------------------------------------

def test_starts_muted_with_nothing_running(voice):
    controller, log = voice
    assert controller.state == "muted" and controller._recognizer.calls == []


@pytest.mark.parametrize("heard", [
    Heard("voice command on", 1.0, True, wake=True), Heard("open facebook", 1.0, True), Heard("type", 1.0, True),
    Heard("hello", 1.0, False), Heard("search for cats", 1.0, False, free=True), Heard("", 0.0, False)])
def test_muted_hears_nothing_and_voice_cannot_unmute(voice, heard):
    controller, log = voice
    controller._recognizer.on_heard(heard)
    controller._recognizer.on_partial("hello")
    later(controller, log, 5)
    assert controller.state == "muted" and not controller._recognizer.started
    assert log["urls"] == log["keys"] == log["badge"] == []


@pytest.mark.parametrize("press", ["toggle", "toggle_dictation"])
def test_muted_is_only_left_with_the_mic_button(voice, press):
    controller, log = voice
    getattr(controller, press)()
    assert controller.state == "muted" and controller._recognizer.calls == []
    assert log["badge"][-1] == (f"✕ {UNMUTE_FIRST}", "invalid")
    assert controller.mic_pressed() is True and controller.state == "standby"
    assert controller._recognizer.calls == ["awake False", "start"]  # asleep before it starts


@pytest.mark.parametrize("dictating", [False, True])
def test_muting_stops_the_recogniser_and_drops_what_was_heard(voice, dictating):
    controller, log = voice
    active(controller, dictating)
    controller._recognizer.on_heard(Heard("hello there", 0.9, False))
    assert controller.mic_pressed() is False
    later(controller, log, 5)
    assert controller.state == "muted" and not controller._recognizer.started and log["keys"] == []
    controller.mic_pressed()
    later(controller, log, 1)
    assert controller.state == "standby" and log["keys"] == []  # nothing from before


def test_send_and_clear_buttons_work_while_muted(voice):
    controller, log = voice
    controller.send_pressed()
    assert ("key", VK_RETURN, False) in log["keys"][-1]
    controller.typer.type_text("hi")
    controller.clear_pressed()
    assert ("key", VK_BACK, False) in log["keys"][-1] and controller.state == "muted"


def test_a_microphone_problem_mutes_and_says_why(voice):
    controller, log = voice
    active(controller, dictating=True)
    controller._recognizer.on_error("The microphone was disconnected.")
    controller.process_pending()
    assert controller.state == "muted" and log["state"][-1] == "muted"
    assert log["badge"][-1] == ("✕ The microphone was disconnected.", "invalid")


# --- Standby -> Active ---------------------------------------------------------------------------

@pytest.mark.parametrize("phrase", WAKE_PHRASES)
def test_wake_phrase_makes_voice_active(voice, phrase):
    controller, log = voice
    controller.mic_pressed()
    wake(controller, phrase)
    assert controller.state == "command" and log["state"][-1] == "command"
    assert controller._recognizer.awake is True and log["badge"][-1][0].startswith("✓ Voice active")
    say(controller, "open facebook", commands=True)
    assert log["urls"] == ["https://www.facebook.com"]


@pytest.mark.parametrize("heard", [
    Heard("open facebook", 1.0, True), Heard("start typing", 1.0, True), Heard("hello there", 1.0, False),
    Heard("search for cats", 1.0, False, free=True), Heard("voice command on", 1.0, True),
    Heard("voice command on", 0.79, True, wake=True), Heard("voice command off", 1.0, True, wake=True)])
def test_standby_ignores_everything_else(voice, heard):
    controller, log = voice
    controller.mic_pressed()
    count = len(log["badge"])
    controller._recognizer.on_heard(heard)
    controller._recognizer.on_partial("hello")
    later(controller, log, 5)
    assert controller.state == "standby" and log["urls"] == log["keys"] == [] and len(log["badge"]) == count


def test_irisclick_cannot_wake_itself(voice):
    controller, log = voice
    controller.mic_pressed()
    log["speaking"] = True
    wake(controller)
    assert controller.state == "standby"


def test_wake_always_means_commands_never_straight_into_typing(voice):
    controller, log = voice
    active(controller, dictating=True)
    sleep(controller)
    later(controller, log, CLOSING_S + 1)
    wake(controller)
    assert controller.state == "command" and not controller._recognizer.typing


def test_voice_button_switches_standby_and_active_and_the_mic_stays_open(voice):
    controller, log = voice
    controller.mic_pressed()
    assert controller.toggle() is True and controller.state == "command"
    assert controller.toggle() is False and controller.state == "standby"
    assert controller._recognizer.started and controller._recognizer.awake is False


def test_dictate_button_works_from_standby(voice):
    controller, _ = voice
    controller.mic_pressed()
    controller.toggle_dictation()
    assert controller.state == "dictating" and controller._recognizer.awake and controller._recognizer.typing


# --- Active -> Standby ---------------------------------------------------------------------------

@pytest.mark.parametrize("phrase", SLEEP_PHRASES)
@pytest.mark.parametrize("dictating", [False, True])
def test_sleep_phrase_goes_to_standby_and_is_never_typed(voice, phrase, dictating):
    controller, log = voice
    active(controller, dictating)
    sleep(controller, phrase)
    assert controller.state == "standby" and log["state"][-1] == "standby"
    for late in (phrase, "Place command of", "voice"):           # the same speech, as dictation
        say(controller, late, 0.5)
    say(controller, phrase, commands=True)
    later(controller, log, CLOSING_S + 1)
    say(controller, "this is private")
    assert log["keys"] == [] and controller._recognizer.awake is False and not controller._recognizer.typing


@pytest.mark.parametrize("phrase", SLEEP_PHRASES)
def test_sleep_phrase_from_the_command_list_also_works(voice, phrase):
    controller, log = voice
    active(controller, dictating=True)
    say(controller, phrase, commands=True)
    assert controller.state == "standby" and log["keys"] == []


@pytest.mark.parametrize("text", ["Hello my friend voice command off", "Hello my friend, voice command off.",
                                  "Hello my friend place command of", "Hello my friend stop voice command"])
@pytest.mark.parametrize("order", ["sleep first", "text first", "no sleep result"])
def test_one_breath_types_only_the_words_before(voice, text, order):
    controller, log = voice
    active(controller, dictating=True)
    if order == "no sleep result" and sleep_tail(text)[0] < SURE_TAIL:
        pytest.skip("a misheard phrase needs the sleep listener")
    if order == "sleep first":
        sleep(controller)
    say(controller, text, 0.6)
    if order == "text first":
        sleep(controller)
    later(controller, log, CLOSING_S + 1)
    assert typed(log) == "Hello my friend" and controller.state == "standby"


def test_text_already_waiting_when_sleep_is_heard_does_not_leak(voice):
    controller, log = voice
    active(controller, dictating=True)
    controller._recognizer.on_heard(Heard("voice command off", 0.93, True, wake=True))
    controller._recognizer.on_heard(Heard("see you voice command of", 0.5, False))
    controller._recognizer.on_heard(Heard("and more private words", 0.9, False))
    controller.process_pending()
    later(controller, log, CLOSING_S + 1)
    assert typed(log) == "see you"


@pytest.mark.parametrize("text", ["During voice command of", "Hello my friend turn voice command off", "turn voice command off"])
def test_the_longer_phrase_leaves_no_word_behind(voice, text):
    controller, log = voice
    active(controller, dictating=True)
    sleep(controller, "turn voice command off")
    say(controller, text, 0.5)
    later(controller, log, CLOSING_S + 1)
    assert typed(log) == ("Hello my friend" if "Hello" in text else "")


@pytest.mark.parametrize("text", ["During voice command of", "Hello my friend turn voice command off"])
def test_text_arriving_before_the_sleep_listener_leaves_no_word_behind(voice, text):
    controller, log = voice
    active(controller, dictating=True)
    say(controller, text, 0.5)
    assert log["keys"] == []                                     # held, not typed yet
    later(controller, log, HOLD_S / 2)
    sleep(controller, "turn voice command off")
    later(controller, log, CLOSING_S + 1)
    assert typed(log) == ("Hello my friend" if "Hello" in text else "") and controller.state == "standby"


def test_words_after_a_sleep_phrase_the_listener_missed_are_not_typed(voice):
    controller, log = voice
    active(controller, dictating=True)
    say(controller, "bye voice command off")
    say(controller, "this is private")
    later(controller, log, CLOSING_S + 1)
    assert typed(log) == "bye" and controller.state == "standby"


def test_words_that_do_not_end_with_the_phrase_are_dropped_after_sleep(voice):
    controller, log = voice
    active(controller, dictating=True)
    sleep(controller)
    say(controller, "Voyager common doff")                       # badly misheard: dropped, not typed
    later(controller, log, CLOSING_S + 1)
    assert log["keys"] == []


def test_a_similar_ending_waits_a_moment_and_is_then_typed(voice):
    controller, log = voice
    active(controller, dictating=True)
    text = "please fix the voice commands"
    assert 0.7 <= sleep_tail(text)[0] < SURE_TAIL
    say(controller, text)
    assert typed(log) == ""
    later(controller, log, HOLD_S + 0.1)
    assert typed(log) == text and controller.state == "dictating"


def test_a_held_sentence_keeps_its_place_before_the_next(voice):
    controller, log = voice
    active(controller, dictating=True)
    say(controller, "please fix the voice commands")
    say(controller, "thank you")
    assert typed(log) == "please fix the voice commands thank you"


@pytest.mark.parametrize("text", ["can you turn off the light", "please send it to my mother", "stop it please",
                                  "I turned the fan off", "what a nice voice", "okay"])
def test_ordinary_sentences_are_typed_at_once(voice, text):
    controller, log = voice
    active(controller, dictating=True)
    say(controller, text)
    assert typed(log) == text and controller.state == "dictating"


def test_an_unsure_sleep_phrase_is_not_acted_on(voice):
    controller, log = voice
    active(controller, dictating=True)
    sleep(controller, score=0.79)
    assert controller.state == "dictating"


def test_waking_again_at_once_brings_back_nothing_old(voice):
    controller, log = voice
    active(controller, dictating=True)
    sleep(controller)
    wake(controller)
    say(controller, "hello my friend voice command off")         # the late sentence, now in command mode
    assert log["keys"] == []


def test_quiet_commands_go_to_standby(voice):
    controller, log = voice
    active(controller)
    later(controller, log, ACTIVE_IDLE_S + 1)
    assert controller.state == "standby" and controller._recognizer.awake is False and controller._recognizer.started


# --- Phrases, scores and the listener --------------------------------------------------------------

def test_decoys_never_contain_a_real_phrase():
    assert not set(DECOYS) & (set(WAKE_PHRASES) | set(SLEEP_PHRASES))


@pytest.mark.parametrize("value,expected", [("0.9", 0.9), ("0.1", 0.6), ("5", 0.95), ("loud", MIN_SCORE), ("nan", MIN_SCORE)])
def test_score_setting_is_bounded(monkeypatch, value, expected):
    monkeypatch.setenv("VOICE_WAKE_MIN", value)
    assert min_score() == expected


def test_listener_passes_on_only_the_phrases():
    def result(text, score):
        return NS(PhraseInfo=NS(GetText=lambda *a: text, GrammarId=1, Rule=NS(EngineConfidence=score, Confidence=1)))

    heard = []
    recognizer = Recognizer(heard.append)
    for text in ("voice commands", "invoice", "Voice command on", "voice command off"):
        recognizer._deliver_wake(result(text, 0.9))
    assert heard == [Heard("voice command on", 0.9, True, wake=True), Heard("voice command off", 0.9, True, wake=True)]


def test_standby_switches_the_other_recognisers_off_and_purges_them():
    recognizer = Recognizer(lambda h: None)
    others = [NS(State=1), NS(State=1)]
    recognizer.set_awake(False)
    recognizer._apply_awake(others)
    assert [o.State for o in others] == [rec.SRSInactiveWithPurge] * 2
    recognizer.set_awake(True)
    recognizer._apply_awake(others)
    assert [o.State for o in others] == [rec.SRSActive] * 2


def test_sleep_is_decided_well_before_dictation_ends():
    assert rec.WAKE_END_MS * 2 <= rec.DICTATION_END_MS


def test_phrases_are_valid_actions_in_the_check_route():
    assert cmd.classify("Voice command off", typing=True).action == cmd.SLEEP
    assert cmd.classify("turn voice command off").action == cmd.SLEEP
    assert cmd.classify("Start voice command").action == cmd.WAKE


def test_open_and_close_voice_command_wake_and_sleep(voice):
    """User request (2 Dec): "Open voice command" did nothing; it and "Close voice command" now work."""
    controller, _ = voice
    controller.mic_pressed()
    assert controller.state == "standby"
    wake(controller, "open voice command")
    assert controller.state == "command"
    sleep(controller, "close voice command")
    assert controller.state == "standby"
    from app.voice import commands as cmd
    assert cmd.classify("open voice command", 0.9).action == cmd.WAKE
    assert cmd.classify("close voice command", 0.9, typing=True).action == cmd.SLEEP


# --- "Dictate off" from the small listener (2 Dec: dictation typed it as words instead) -------------

@pytest.mark.parametrize("phrase", ["dictate off", "dictation off", "stop dictating", "exit dictation"])
def test_dictate_off_from_the_listener_ends_dictation_and_keeps_commands_on(voice, phrase):
    controller, log = voice
    active(controller, dictating=True)
    wake(controller, phrase)
    later(controller, log, CLOSING_S + 1)
    assert controller.state == "command" and controller.listening and log["keys"] == []
    say(controller, "scroll down", commands=True)  # commands still work straight after
    assert controller.state == "command"


@pytest.mark.parametrize("text", ["Hello my friend dictate off", "Hello my friend, dictate off.",
                                  "Hello my friend to take off", "Hello my friend exit dictation"])
@pytest.mark.parametrize("order", ["listener first", "text first", "no listener result"])
def test_one_breath_dictate_off_types_only_the_words_before(voice, text, order):
    from app.voice.wake import ending
    controller, log = voice
    active(controller, dictating=True)
    score, _, phrase = ending(text)
    if order == "no listener result" and score < SURE_TAIL:
        pytest.skip("a misheard phrase needs the listener")
    heard = phrase if phrase and phrase in text.lower() else "dictate off"
    if order == "listener first":
        wake(controller, heard)
    say(controller, text, 0.6)
    if order == "text first":
        wake(controller, heard)
    later(controller, log, CLOSING_S + 1)
    assert typed(log) == "Hello my friend" and controller.state == "command"


def test_dictate_off_heard_twice_shows_no_error(voice):
    controller, log = voice
    active(controller, dictating=True)
    wake(controller, "dictate off")
    later(controller, log, CLOSING_S + 1)
    say(controller, "dictate off", commands=True)  # the command grammar heard it too
    assert not any("already off" in text for text, _ in log["badge"])


def test_dictate_off_outside_dictation_does_nothing_from_the_listener(voice):
    controller, log = voice
    active(controller)
    wake(controller, "dictate off")
    assert controller.state == "command" and log["keys"] == []
