"""Panel revision: valid-data identification, "Go to Facebook" and voice typing.

No microphone is used: recognition results are fed in as Heard tuples, and typed
keys are captured instead of sent to Windows.
"""

import json

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.voice import commands as cmd
from app.voice import installed_apps, shortcuts
from app.voice.controller import TYPING_IDLE_S, VoiceController
from app.voice.recognizer import Heard, choose_microphone
from app.voice.typing import VK_CONTROL, VK_DELETE, VK_RETURN, VK_SHIFT, VoiceTyper, text_events

SITE = "https://iris-click.example.app"
EVIL = "https://evil.example.com"


@pytest.fixture
def shortcut_file(tmp_path, monkeypatch):
    path = tmp_path / "voice_shortcuts.json"
    monkeypatch.setattr(shortcuts, "SHORTCUTS_PATH", path)
    monkeypatch.setattr(installed_apps, "installed", dict)  # never this computer's own apps
    return path


def names(path=None):
    return frozenset(shortcuts.directory(path) if path else shortcuts.directory())


# --- Classifier: valid navigation / valid action / dictation / invalid ---------------------------

@pytest.mark.parametrize("spoken", ["Go to Facebook", "go to facebook", "Open Facebook.", "Please go to Facebook",
                                    "go to the facebook website", "visit facebook.com", "Launch FACEBOOK!"])
def test_go_to_facebook_is_a_valid_navigation_command(spoken, shortcut_file):
    result = cmd.classify(spoken, 0.9, False, names(shortcut_file))
    assert result.kind == cmd.NAVIGATE and result.valid
    assert shortcuts.directory(shortcut_file)[result.name].value == "https://www.facebook.com"


@pytest.mark.parametrize("spoken,site", [("Go to YouTube", "youtube"), ("Open Google", "google"),
                                         ("go to messenger", "messenger"), ("open gmail", "gmail")])
def test_built_in_sites(spoken, site, shortcut_file):
    result = cmd.classify(spoken, 0.9, False, names(shortcut_file))
    assert (result.kind, result.name) == (cmd.NAVIGATE, site)


@pytest.mark.parametrize("spoken,reason", [
    ("", "No speech heard"), ("   ", "No speech heard"), ("!!!", "No speech heard"),
    ("Go to Blorptv", 'Could not find app or site "blorptv". Say "Search it"'),
    ("what is the weather", "Unrecognized command"),
    ("new line", 'Say "Start typing" first'),
    ("go to javascript:alert(1)", 'Could not find app or site "javascript alert 1". Say "Search it"'),
])
def test_invalid_input_is_rejected_with_a_reason(spoken, reason, shortcut_file):
    result = cmd.classify(spoken, 0.9, False, names(shortcut_file))
    assert result.kind == cmd.INVALID and not result.valid
    assert result.reason == reason


def test_low_confidence_is_never_guessed(shortcut_file):
    result = cmd.classify("go to facebook", 0.2, False, names(shortcut_file))
    assert result.kind == cmd.INVALID and "Not sure" in result.reason


@pytest.mark.parametrize("spoken,action", [("Start typing", cmd.START_TYPING), ("type message", cmd.START_TYPING)])
def test_start_typing_is_a_valid_action(spoken, action):
    assert cmd.classify(spoken).action == action


@pytest.mark.parametrize("spoken,action", [("Send", cmd.SEND), ("press enter", cmd.SEND), ("Clear", cmd.CLEAR),
                                           ("new line", cmd.NEW_LINE), ("Stop typing", cmd.STOP_TYPING)])
def test_typing_actions_only_while_typing(spoken, action):
    assert cmd.classify(spoken, typing=True).action == action


def test_speech_while_typing_is_dictation_and_keeps_its_case():
    result = cmd.classify("Hi I'm Knoxville", 0.6, typing=True)
    assert result.kind == cmd.DICTATION and result.text == "Hi I'm Knoxville"


def test_go_to_facebook_while_typing_is_typed_not_opened():
    assert cmd.classify("go to facebook", typing=True, known_names=frozenset({"facebook"})).kind == cmd.DICTATION


def test_dictation_rejects_noise_and_strips_control_characters():
    assert cmd.classify("...", typing=True).kind == cmd.INVALID
    assert cmd.classify("hello\x00 there\x1b", typing=True).text == "hello there"
    assert len(cmd.classify("a" * 2900, typing=True).text) == cmd.MAX_DICTATION_CHARS


def test_command_phrases_include_go_to_for_every_name():
    phrases = cmd.command_phrases({"facebook", "my school"})
    assert {"go to facebook", "open my school", "start typing", "send", "stop typing"} <= set(phrases)


# --- Shortcuts: only valid http/https addresses ------------------------------------------------

def test_saved_tiles_add_go_to_names_and_bad_addresses_are_dropped(shortcut_file):
    kept, rejected = shortcuts.save([
        {"label": "My School", "url": "https://uc.edu.ph"},
        {"label": "Bad", "url": "javascript:alert(1)"},
        {"label": "Spaces", "url": "https://bad site.com"},
        {"label": "Hidden user", "url": "https://bank.com@evil.com"},
        {"label": "", "url": "https://empty-label.com"},
        {"label": "Typed", "url": "example.com"},
    ], shortcut_file)
    assert (kept, rejected) == (2, 4)
    found = shortcuts.directory(shortcut_file)
    assert found["my school"].value == "https://uc.edu.ph"
    assert found["example"].value == "https://example.com"
    assert cmd.classify("go to my school", known_names=frozenset(found)).kind == cmd.NAVIGATE


def test_a_tampered_file_never_yields_an_invalid_address(shortcut_file):
    shortcut_file.write_text(json.dumps([{"label": "Evil", "url": "file:///C:/Windows"}, "junk", 5]))
    assert shortcuts.load_saved(shortcut_file) == []
    shortcut_file.write_text("not json")
    assert shortcuts.load_saved(shortcut_file) == []


# --- Voice typing: real key presses into the focused text box ----------------------------------

def test_typing_sends_unicode_characters_with_spaces_between_phrases():
    sent = []
    typer = VoiceTyper(send_events=sent.append)
    typer.type_text("Hi I'm Knoxville")
    typer.type_text("Kumusta ka? ñ")
    typed = "".join(e[1] for batch in sent for e in batch if e[0] == "char")
    assert typed == "Hi I'm Knoxville Kumusta ka? ñ"


def test_send_clear_and_new_line_keys():
    sent = []
    typer = VoiceTyper(send_events=sent.append)
    typer.send()
    typer.clear()
    typer.new_line()
    assert sent[0] == [("key", VK_RETURN, False), ("key", VK_RETURN, True)]
    assert sent[1][:4] == [("key", VK_CONTROL, False), ("key", ord("A"), False), ("key", ord("A"), True),
                           ("key", VK_CONTROL, True)]
    assert ("key", VK_DELETE, False) in sent[1]
    assert sent[2] == [("key", VK_SHIFT, False), ("key", VK_RETURN, False), ("key", VK_RETURN, True),
                       ("key", VK_SHIFT, True)]


def test_a_newline_in_text_never_sends_the_message():
    assert ("key", VK_RETURN, False) in text_events("a\nb")
    assert text_events("a\nb")[1] == ("key", VK_SHIFT, False)


# --- Controller: the whole flow, with fakes ---------------------------------------------------

class FakeRecognizer:
    def __init__(self, on_heard, on_error):
        self.on_heard, self.on_error = on_heard, on_error
        self.started, self.typing = False, False

    def start(self, phrases):
        self.started, self.phrases = True, phrases

    def stop(self):
        self.started = False

    def set_awake(self, awake):
        self.awake = awake

    def set_typing(self, typing):
        self.typing = typing


@pytest.fixture
def voice(shortcut_file):
    log = {"feedback": [], "badge": [], "clicks": [], "scrolls": [], "urls": [], "apps": [], "keys": [], "state": []}
    clock = {"t": 0.0}
    controller = VoiceController(
        feedback=lambda text, ok: log["feedback"].append((text, ok)),
        on_state=log["state"].append,
        open_url=log["urls"].append, open_app=log["apps"].append,
        typer=VoiceTyper(send_events=log["keys"].append),
        directory=lambda: shortcuts.directory(shortcut_file),
        recognizer_factory=FakeRecognizer, clock=lambda: clock["t"],
        badge=lambda text, kind: log["badge"].append((text, kind)),
        click=lambda: log["clicks"].append(1) or True,
        scroll=lambda direction: log["scrolls"].append(direction) or True)
    controller.mic_pressed()  # the microphone is open, on standby; toggle() makes it active
    return controller, log, clock


def say(controller, text, confidence=0.9):
    controller._recognizer.on_heard(Heard(text, confidence, True))
    controller.process_pending()


def test_voice_is_on_standby_until_turned_on_and_shows_its_state(voice):
    controller, log, _ = voice
    say(controller, "go to facebook")
    assert log["urls"] == [] and log["state"][-1] == "standby"  # heard on standby: ignored
    assert controller.toggle() is True and controller._recognizer.awake
    assert log["state"][-1] == "command"
    assert controller.toggle() is False and not controller._recognizer.awake
    assert log["state"][-1] == "standby" and controller._recognizer.started


def test_go_to_facebook_opens_facebook_with_green_feedback(voice):
    controller, log, _ = voice
    controller.toggle()
    say(controller, "Go to Facebook")
    assert log["urls"] == ["https://www.facebook.com"]
    assert log["feedback"][-1] == ("\u2714 Valid command: Opening Facebook", True)


def test_unrecognized_speech_does_nothing_and_shows_red_feedback(voice):
    controller, log, _ = voice
    controller.toggle()
    for spoken in ("go to blorptv", "what is the weather", "", "go to facebook"):
        say(controller, spoken, confidence=0.9 if spoken != "go to facebook" else 0.1)
    assert log["urls"] == [] and log["apps"] == [] and log["keys"] == []
    assert all(ok is False for _, ok in log["feedback"][2:])
    assert all(text.startswith("\u2716 Unrecognized / invalid input") for text, _ in log["feedback"][2:])


def test_start_typing_dictation_send_and_stop(voice):
    controller, log, _ = voice
    controller.toggle()
    say(controller, "Start typing")
    assert controller.typing and controller._recognizer.typing
    say(controller, "Hi I'm Knoxville", 0.6)
    say(controller, "Send")
    say(controller, "Stop typing")
    typed = "".join(e[1] for batch in log["keys"] for e in batch if e[0] == "char")
    assert typed == "Hi I'm Knoxville"
    assert ("key", VK_RETURN, False) in log["keys"][-1]
    assert not controller.typing and log["state"][-1] == "command"


def test_voice_typing_switches_itself_off_after_a_quiet_minute(voice):
    controller, log, clock = voice
    controller.toggle()
    say(controller, "start typing")
    clock["t"] = TYPING_IDLE_S + 1
    controller.process_pending()
    assert not controller.typing
    assert "no speech for a minute" in log["feedback"][-1][0]


def test_stop_typing_button_and_mic_off_end_typing(voice):
    controller, _, _ = voice
    controller.toggle()
    say(controller, "start typing")
    controller.toggle_dictation()
    assert not controller.typing and controller.listening
    say(controller, "start typing")
    controller.toggle()
    assert not controller.typing and not controller.listening


def test_a_recogniser_error_turns_the_mic_off(voice):
    controller, log, _ = voice
    controller.toggle()
    controller._recognizer.on_error("No microphone was found.")
    controller.process_pending()
    assert not controller.listening and controller.state == "muted"
    assert log["feedback"][-1] == ("\u2716 No microphone was found.", False)


def test_app_names_open_the_fixed_app_list(voice):
    controller, log, _ = voice
    controller.toggle()
    say(controller, "open calculator")
    assert log["apps"] == ["calculator"] and log["urls"] == []


def test_logs_never_contain_what_was_said(voice, caplog):
    controller, _, _ = voice
    controller.toggle()
    with caplog.at_level("INFO", logger="irisclick.voice"):
        say(controller, "start typing")
        say(controller, "my secret message", 0.6)
    assert "secret" not in caplog.text and "dictation" in caplog.text


def test_microphone_choice_prefers_a_real_microphone():
    names = ["Voicemeeter Out B3", "Microphone Array (Intel)", "Headset"]
    assert choose_microphone(names, None) == 1
    assert choose_microphone(names, "headset") == 2
    assert choose_microphone(["Line In"], None) == 0


# --- Local routes: origin-guarded, checked addresses -----------------------------------------

@pytest.fixture
def client(monkeypatch, shortcut_file):
    from app.api import main
    settings = get_settings().model_copy(update={"cors_origins": [SITE]})
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    return TestClient(main.create_app())


def test_voice_check_route_classifies_like_the_microphone(client):
    ok = client.post("/api/desktop/voice-check", json={"text": "Go to Facebook"}, headers={"Origin": SITE}).json()
    assert ok["valid"] and ok["kind"] == "navigate"
    bad = client.post("/api/desktop/voice-check", json={"text": "Go to Blorptv"}, headers={"Origin": SITE}).json()
    assert not bad["valid"] and bad["kind"] == "invalid"
    typed = client.post("/api/desktop/voice-check", json={"text": "Hi I'm Knoxville", "typing": True},
                        headers={"Origin": SITE}).json()
    assert typed["kind"] == "dictation"


def test_shortcuts_route_keeps_only_valid_addresses(client, shortcut_file):
    body = {"shortcuts": [{"label": "UC", "url": "https://uc.edu.ph"}, {"label": "X", "url": "ftp://files.example.com"}]}
    saved = client.put("/api/desktop/voice-shortcuts", json=body, headers={"Origin": SITE}).json()
    assert saved == {"saved": 1, "rejected": 1}
    listed = client.get("/api/desktop/voice-shortcuts", headers={"Origin": SITE}).json()
    assert "uc" in listed["names"] and "facebook" in listed["names"]


def test_other_websites_cannot_use_the_voice_routes(client):
    assert client.post("/api/desktop/voice-check", json={"text": "go to facebook"},
                       headers={"Origin": EVIL}).status_code == 403
    assert client.put("/api/desktop/voice-shortcuts", json={"shortcuts": []},
                      headers={"Origin": EVIL}).status_code == 403


# --- Live status: Listening / Dictating preview / Unrecognized ----------------------------------

def test_voice_on_says_so(voice):
    controller, log, _ = voice
    controller.toggle()
    assert log["feedback"][-1][0].startswith("\U0001F3A4 Voice commands on")


def test_dictation_preview_says_listening_without_the_words(voice):
    controller, log, clock = voice
    controller.toggle()
    say(controller, "start typing")
    for words in ("hi", "hi I'm", "hi I'm Knox"):  # SAPI hypotheses, all in one tick
        controller._recognizer.on_partial(words)
    controller.process_pending()
    assert log["badge"][-1] == ("\u270e Listening\u2026", "typing")  # Windows' guesses are not shown
    assert not any("Knox" in text or "hi" in text for text, _ in log["badge"])  # no words, no count
    assert log["keys"] == []                                                # nothing typed yet
    clock["t"] += 1.0
    say(controller, "Hi I'm Knoxville")                                     # the final words
    typed = "".join(e[1] for batch in log["keys"] for e in batch if e[0] == "char")
    assert typed == "Hi I'm Knoxville"


def test_no_dictation_preview_in_command_mode(voice):
    controller, log, _ = voice
    controller.toggle()
    before = list(log["feedback"])
    controller._recognizer.on_partial("go to face")
    controller.process_pending()
    assert log["feedback"] == before


def test_dictation_preview_is_throttled_and_keeps_typing_awake(voice):
    controller, log, clock = voice
    controller.toggle()
    say(controller, "start typing")
    count = len(log["badge"])
    controller._recognizer.on_partial("one")
    controller.process_pending()
    controller._recognizer.on_partial("one two")
    controller.process_pending()             # same instant: not refreshed again
    assert len(log["badge"]) == count + 1
    clock["t"] = TYPING_IDLE_S - 1
    controller._recognizer.on_partial("one two three")
    controller.process_pending()
    clock["t"] = TYPING_IDLE_S + 5            # a minute since "start typing", but speech went on
    controller.process_pending()
    assert controller.typing


def test_a_partial_that_is_the_final_phrase_is_not_shown_after_it(voice):
    controller, log, _ = voice
    controller.toggle()
    say(controller, "start typing")
    controller._recognizer.on_partial("hello")
    controller._recognizer.on_heard(Heard("hello", 0.9, False))
    controller.process_pending()
    assert log["feedback"][-1] == ('✔ Typed "hello"', True)


# --- Typing into the focused box: keystrokes, then the paste fallback ---------------------------

def test_typing_uses_keystrokes_and_does_not_paste_when_windows_takes_them():
    sent, pasted = [], []
    typer = VoiceTyper(send_events=lambda events: sent.append(events) or True, paste=pasted.append, mode="keys")
    typer.type_text("Hello")
    assert sent and pasted == [] and typer.pasted == 0


def test_typing_falls_back_to_paste_when_keystrokes_are_dropped():
    pasted = []
    typer = VoiceTyper(send_events=lambda events: False,
                       paste=lambda text: pasted.append(text) or True, mode="keys")
    typer.type_text("Hello")
    typer.type_text("there")
    assert pasted == ["Hello", " there"]   # same spacing as typed phrases
    assert typer.pasted == 2


def test_paste_mode_pastes_every_phrase(monkeypatch):
    monkeypatch.setenv("VOICE_TYPING", "paste")
    sent, pasted = [], []
    typer = VoiceTyper(send_events=sent.append, paste=lambda text: pasted.append(text) or True)
    assert typer.mode == "paste"
    typer.type_text("kumusta")
    typer.send()                             # Enter is still a key press
    assert pasted == ["kumusta"]
    assert sent == [[("key", VK_RETURN, False), ("key", VK_RETURN, True)]]


def test_unknown_typing_mode_means_keystrokes(monkeypatch):
    monkeypatch.setenv("VOICE_TYPING", "telepathy")
    assert VoiceTyper(send_events=lambda e: True, paste=lambda t: True).mode == "keys"


def test_send_input_reports_success_off_windows_without_sending(monkeypatch):
    from app.voice import typing as voice_typing

    monkeypatch.setattr(voice_typing.sys, "platform", "linux")
    assert voice_typing.send_input(text_events("hi")) is True
    assert voice_typing.paste_text("hi") is False


def test_pasted_text_is_kept_out_of_clipboard_history():
    from app.voice import typing as voice_typing

    assert "ExcludeClipboardContentFromMonitorProcessing" in voice_typing.PRIVATE_FORMATS
    assert "CanIncludeInClipboardHistory" in voice_typing.PRIVATE_FORMATS
    assert "CanUploadToCloudClipboard" in voice_typing.PRIVATE_FORMATS


def test_recogniser_ends_dictated_sentences_soon_and_pumps_often():
    from app.voice import recognizer

    assert recognizer.DICTATION_END_MS == 300  # below Windows' 500: the least delay
    assert recognizer.PUMP_EVERY_S <= 0.02


def test_speech_that_matches_no_command_says_so(voice):
    """Windows reports "Go to Netflix" (no such command) as a false recognition with no words."""
    controller, log, _ = voice
    controller.toggle()
    controller._recognizer.on_heard(Heard("", 0.0, False))
    controller.process_pending()
    text, ok = log["feedback"][-1]
    assert ok is False and text.startswith("✖ Unrecognized / invalid input: Not a command I know")
    assert log["urls"] == [] and log["apps"] == []


def test_failed_typing_is_reported_not_shown_as_typed(voice):
    controller, log, _ = voice
    controller.typer = VoiceTyper(send_events=lambda events: False, paste=lambda text: False, mode="keys")
    controller.toggle()
    say(controller, "start typing")
    say(controller, "hello")
    assert log["feedback"][-1] == ("\u2716 Could not type into this app", False)


def test_paste_mode_types_when_the_clipboard_cannot_be_used():
    sent = []
    typer = VoiceTyper(send_events=lambda events: sent.append(events) or True,
                       paste=lambda text: False, mode="paste")
    assert typer.type_text("hi") is True
    assert sent == [text_events("hi")] and typer.pasted == 0


@pytest.mark.parametrize(("formats", "text", "ok"), [
    ([], None, True),                      # empty
    ([13, 16, 1, 7], "copied", True),      # plain text
    ([2, 8, 17], None, False),             # an image
    ([15], None, False),                   # files
    ([13, 1, 7, 16, 49300], "x", False),   # formatted text (HTML, Word)
    ([13], None, False),                   # text that could not be read
])
def test_paste_never_replaces_a_clipboard_it_cannot_put_back(formats, text, ok):
    from app.voice.typing import can_restore

    assert can_restore(formats, text) is ok


# --- Control bar: badge, quick-action buttons, undo, scroll and click ---------------------------

def test_badge_for_valid_typed_and_invalid_speech(voice):
    controller, log, _ = voice
    controller.toggle()
    say(controller, "Go to Facebook")
    assert log["badge"][-1] == ("\u2713 Valid: \u201cGo to Facebook\u201d \u2192 Opening Facebook", "valid")
    controller._recognizer.on_heard(Heard("", 0.0, False))
    controller.process_pending()
    assert log["badge"][-1] == ("\u2715 Invalid / Unrecognized command", "invalid")
    say(controller, "start typing")
    say(controller, "Hi I'm Knoxville")
    assert log["badge"][-1] == ("\u270e Typed: \u201cHi I'm Knoxville\u201d", "typing")


def test_dictate_button_opens_the_microphone_and_stops_only_the_typing(voice):
    controller, log, _ = voice
    assert controller.toggle_dictation() is True
    assert controller._recognizer.started and controller._recognizer.typing
    assert log["state"][-1] == "dictating"
    assert controller.toggle_dictation() is False
    assert log["state"][-1] == "command"       # still listening for commands


def test_mic_button_while_dictating_closes_the_microphone(voice):
    controller, log, _ = voice
    controller.toggle_dictation()
    controller.mic_pressed()
    assert not controller._recognizer.started and log["state"][-1] == "muted"


def test_send_button_presses_enter_with_the_microphone_off(voice):
    controller, log, _ = voice
    controller.mic_pressed()
    controller.send_pressed()
    assert log["keys"] == [[("key", VK_RETURN, False), ("key", VK_RETURN, True)]]
    assert not controller.listening


@pytest.mark.parametrize("how", ["button", "clear", "undo"])
def test_clear_removes_only_the_last_phrase(voice, how):
    from app.voice.typing import VK_BACK

    controller, log, _ = voice
    controller.typer._window = lambda: 7
    controller.toggle_dictation()
    say(controller, "hello")
    say(controller, "there")
    log["keys"].clear()
    controller.clear_pressed() if how == "button" else say(controller, how)
    pressed = [e for e in log["keys"][0] if not e[2]]
    assert pressed == [("key", VK_BACK, False)] * len(" there")


def test_clear_never_backspaces_another_window_or_an_old_phrase():
    sent, where, now = [], [1], [0.0]
    typer = VoiceTyper(send_events=lambda e: sent.append(e) or True, window=lambda: where[0], clock=lambda: now[0])
    assert typer.undo() is False                   # nothing dictated yet
    typer.type_text("hello")
    where[0] = 2
    assert typer.undo() is False
    where[0] = 1
    typer.type_text("again")
    now[0] = 61.0
    assert typer.undo() is False
    typer.type_text("more")
    typer.send()
    assert typer.undo() is False                   # already sent
    assert len(sent) == 4                          # three phrases and Enter, no Backspace


def test_nothing_to_clear_is_shown_as_not_done(voice):
    controller, log, _ = voice
    controller.clear_pressed()
    assert log["badge"][-1] == ("\u2715 No dictated phrase to clear here", "invalid") and log["keys"] == []


def test_scroll_and_click_commands(voice):
    controller, log, _ = voice
    controller.toggle()
    for words in ("scroll up", "Scroll down", "Click"):
        say(controller, words)
    assert log["scrolls"] == ["up", "down"] and log["clicks"] == [1]
    say(controller, "start typing")
    say(controller, "click")                       # while typing it is an ordinary word
    assert log["clicks"] == [1] and log["badge"][-1][0] == "\u270e Typed: \u201cclick\u201d"


def test_voice_click_is_refused_while_tracking_is_paused():
    from types import SimpleNamespace

    from app.workers.tracking_worker import voice_click

    clicks = []
    worker = SimpleNamespace(paused=True, mouse=SimpleNamespace(left_click=lambda: clicks.append(1)))
    assert voice_click(worker) is False and voice_click(None) is False
    worker.paused = False
    assert voice_click(worker) is True and clicks == [1]


@pytest.mark.parametrize(("text", "kept"), [("send", 0.2), ("click", 0.2), ("go to facebook", 0.6)])
def test_unsure_short_commands_are_not_boosted(text, kept):
    from types import SimpleNamespace

    from app.voice.recognizer import CMD_GRAMMAR, Recognizer

    heard = []
    info = SimpleNamespace(GetText=lambda *a: text, Rule=SimpleNamespace(Confidence=-1), GrammarId=CMD_GRAMMAR)
    Recognizer(heard.append)._deliver(SimpleNamespace(PhraseInfo=info))
    assert heard[0].confidence == kept
    assert (cmd.classify(text, kept, typing=text == "send", known_names={"facebook"}).valid) is (kept > 0.35)


def test_every_command_in_the_voice_guide_is_valid():
    from app.desktop.voice_cheatsheet import BAR_LINES, COMMAND_LINES, KEY_LINES, STANDBY_LINES, TYPING_LINES

    from app.desktop.voice_cheatsheet import TAGALOG_LINES
    tagalog = [((say, ""), typing) for say, typing in TAGALOG_LINES]
    for lines, typing in ((STANDBY_LINES, False), (COMMAND_LINES, False), (BAR_LINES, False), (KEY_LINES, False),
                          (TYPING_LINES, True),
                          *(([line], typing) for line, typing in tagalog)):
        for phrases, _ in lines:
            for phrase in phrases.split(" / "):
                result = cmd.classify(phrase, typing=typing, known_names={"facebook", "notepad", "youtube"})
                assert result.kind in (cmd.ACTION, cmd.NAVIGATE), phrase
