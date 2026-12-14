"""Voice commands and voice typing inside the tracking worker.

The recogniser thread only queues what it heard; ``process_pending`` runs on the
worker's Tk thread, classifies each phrase (commands.classify) and acts:

  NAVIGATE   open the checked website or search in the browser, or launch an app Windows lists
  ACTION     start/stop voice typing, Send (Enter), Clear, Delete last word, New line
  DICTATION  type the words into the focused text box (typing.VoiceTyper)
  INVALID    nothing happens

Every phrase gets on-screen feedback: green "✔ Valid command: ..." or red
"✖ Unrecognized / invalid input: ...". While a sentence is still being spoken in
voice typing, the control bar's badge shows the words heard so far, so the user sees
their speech straight away.

Voice control has three states. MUTED (at the start): the microphone is closed and only the Mic
button opens it. STANDBY: only "Voice command on" is heard. ACTIVE: commands or dictation; "Voice
command off" goes back to Standby and is never typed. Logs record only the kind of input and its length, never the words (they can be private).
"""

import logging
import queue
import time
import webbrowser
from collections.abc import Callable

from app.voice import commands as cmd
from app.voice import installed_apps, shortcuts, spoken
from app.voice.recognizer import Heard, Recognizer
from app.voice.typing import NAV_KEYS, VoiceTyper
from app.voice.wake import (DICTATION_ACTIONS, MAYBE_TAIL, READ, SCRATCH, SLEEP_PHRASES, STOP, SURE_TAIL, ending,
                            min_score, sleep_tail)

logger = logging.getLogger("irisclick.voice")

# Voice typing switches itself off after this long without speech, so it can never get stuck on.
TYPING_IDLE_S = 60.0
# Commands go to standby after this long without speech.
ACTIVE_IDLE_S = 120.0
# Dictated text that ends like the sleep phrase waits this long (s) for the sleep listener; after it,
# one sentence still on its way is awaited this long, so the words before the phrase are not lost.
HOLD_S, CLOSING_S = 0.6, 1.5
MUTED, STANDBY, COMMAND, DICTATING = "muted", "standby", "command", "dictating"  # states, for the control bar
MIC_ON = "🎤 Voice commands on: say “Go to Facebook” or “Start typing”"
ON_STANDBY = "Mic on, waiting: say “Voice command on”"
# Room noise (room_noise.RoomNoise, measured on the phrases spoken): warned at most once a minute.
NOISE_WARNING = "High room noise: speak closer to the microphone"
NOISE_WARN_EVERY_S = 60.0
CHECKING_MIC = "Checking the microphone: say “Testing one two three”"
UNMUTE_FIRST = "Mic is muted: press Mic first"
# The live dictation preview is refreshed at most this often (s), always with the latest words.
PREVIEW_EVERY_S = 0.15
LISTENING_PREVIEW = "✎ Listening…"  # shown while a dictated sentence is being spoken
# With free speech listening, "not a command" waits this long (s) for it to hear a search or address,
# and free speech this soon after a command is that same command heard twice.
FREE_WAIT_S, SAME_SPEECH_S = 2.0, 2.5
SEARCH_AGAIN_S = 30.0  # "Search it" works this long after an unknown name
VALID, BAD, TYPING, INFO = "valid", "invalid", "typing", "info"  # badge kinds
NOT_A_COMMAND = "Not a command I know. Say “Open Facebook”, “Search for …” or “Start typing”"
TERMINAL = "Voice typing is off in command windows"
NOTHING_TO_READ = "Nothing dictated yet to read back"
CANNOT_READ = "Read back is not available on this computer"
PATIENT = "patient"  # pacing setting: a longer pause ends a dictated sentence
CHIME_WAKE, CHIME_SLEEP, CHIME_TYPING, CHIME_INVALID = "wake", "sleep", "typing", "invalid"
NO_BAR = "The control bar is not available"
# Spoken actions that are also control bar buttons (ids as in app/desktop/system_tray.py): lit when said.
SPOKEN_BUTTON = {cmd.START_TYPING: "dictate", cmd.STOP_TYPING: "dictate", cmd.SEND: "voice_send",
                 cmd.CLEAR: "voice_clear", cmd.MIC_OFF: "mic", cmd.WAKE: "voice", cmd.SLEEP: "voice"}


class Partial(str):
    """Words heard so far in a sentence that is still being spoken (not final)."""


def open_website(url: str) -> None:
    webbrowser.open(url, new=2)


def launch_app(app_id: str) -> None:
    from app.services import apps_service

    apps_service.launch(app_id)


def launch_installed(app_id: str) -> None:
    installed_apps.launch(app_id)


class VoiceController:
    def __init__(self, feedback: Callable[[str, bool | None], None],
                 on_state: Callable[[str], None] = lambda state: None,
                 open_url: Callable[[str], None] = open_website,
                 open_app: Callable[[str], None] = launch_app,
                 typer: VoiceTyper | None = None,
                 directory: Callable[[], dict] = shortcuts.directory,
                 recognizer_factory: Callable[..., Recognizer] = Recognizer,
                 clock: Callable[[], float] = time.monotonic,
                 badge: Callable[[str, str], None] = lambda text, kind: None,
                 click: Callable[[], bool] = lambda: False,
                 scroll: Callable[[str], bool] = lambda direction: False,
                 open_installed: Callable[[str], None] = launch_installed,
                 apps_version: Callable[[], int] = lambda: installed_apps.version,
                 speaking: Callable[[], bool] = lambda: False,
                 bar: Callable[[str, object], tuple[bool, str]] = lambda button, want: (False, NO_BAR),
                 flash: Callable[[str], None] = lambda button: None,
                 chime: Callable[[str], None] = lambda kind: None,
                 read_aloud: Callable[[str], bool] = lambda text: False,
                 pacing: Callable[[], str] = lambda: "normal"):
        self._bar, self._flash = bar, flash  # a control bar button said aloud; light it up
        # PWD comfort: soft chimes (wake, typing, done, invalid, sleep), "Read it back", and a patient pause.
        self._chime, self._read_aloud, self._pacing = chime, read_aloud, pacing
        self._pending_action: tuple[str, float] | None = None  # "Scratch that" / "Read it back" heard
        self._last_message = ""  # the last dictated text, for "Read it back" after dictation ended
        self._recent_spoken: tuple[str, float] | None = None  # the listener and the command list may both hear it
        self._open_installed, self._apps_version = open_installed, apps_version
        self._speaking = speaking      # IrisClick's own spoken guidance is playing: do not listen to it
        self._seen_apps = -1
        self._not_command_at: float | None = None  # when "not a command" will be shown
        self._last_valid = float("-inf")           # when a command last worked
        self._unknown: tuple[str, float] | None = None
        self._feedback = feedback
        self._badge = badge        # short status on the control bar
        self._click, self._scroll = click, scroll
        self._said = ""            # the phrase being handled, for the badge
        self._on_state = on_state
        self._open_url, self._open_app = open_url, open_app
        self.typer = typer or VoiceTyper()
        self._directory = directory
        self._recognizer = recognizer_factory(self._heard, self._error)
        self._mic_check: int | None = None   # "Check microphone": the room measurement it waits for
        self._noise_seen = 0                 # the room measurement already acted on
        self._noise_warned_at = float("-inf")
        self._recognizer.on_partial = self._partial
        self._clock = clock
        self._pending: queue.Queue[Heard | str] = queue.Queue()
        self.muted = True
        self.listening = False     # Active: commands or dictation
        self.typing = False
        self._held: tuple[Heard, float] | None = None  # dictation that may end with the sleep phrase
        self._closing_until: float | None = None       # asleep, but the last sentence is still coming
        self._closing_to_command = False               # closing dictation only ("Dictate off"): stay active
        self._dictate_off_at = float("-inf")           # when the listener ended dictation
        self._sleep_phrase: str | None = None          # what the sleep listener heard
        self._last_speech = 0.0
        self._targets: dict = {}
        self._last_preview = float("-inf")

    # ---- called from any thread ---------------------------------------------------------

    def _heard(self, heard: Heard) -> None:
        self._pending.put(heard)

    def _closing_s(self) -> float:
        """How long to wait for the last dictated sentence: longer while Whisper re-reads it."""
        return CLOSING_S + float(getattr(self._recognizer, "dictation_delay_s", 0.0) or 0.0)

    def _error(self, text: str) -> None:
        self._pending.put(text)

    def _partial(self, text: str) -> None:
        self._pending.put(Partial(text))

    # ---- Tk thread ---------------------------------------------------------------------

    @property
    def state(self) -> str:
        return MUTED if self.muted else DICTATING if self.typing else COMMAND if self.listening else STANDBY

    def mic_pressed(self) -> bool:
        """The Mic button: the only way to open the microphone (to Standby) and to close it."""
        if self.muted:
            self._open_mic()
            self._tell(f"🎤 {ON_STANDBY}", None, ON_STANDBY)
        else:
            self.stop()
            self._tell("Microphone muted", None, "Mic muted: not listening")
        self._state_changed()
        return not self.muted

    def toggle(self) -> bool:
        """The Voice button: Standby or Active. It never opens a muted microphone."""
        if self.muted:
            self._tell(f"✖ {UNMUTE_FIRST}", False, f"✕ {UNMUTE_FIRST}")
        elif self.listening:
            self._sleep()
        else:
            self._wake()
        return self.listening

    def _open_mic(self) -> None:
        self._drop_heard()
        self._seen_apps = self._apps_version()
        self._targets = self._directory()
        self._recognizer.set_awake(False)
        self._recognizer.patient = self._pacing() == PATIENT  # a longer pause ends a dictated sentence
        self._recognizer.start(cmd.command_phrases(set(self._targets)))
        self.muted = False
        logger.info("Microphone on (standby)")

    def _wake(self) -> None:
        self._finish_closing()
        self._drop_heard()
        self._recognizer.set_awake(True)
        self.listening = True
        self._last_speech = self._clock()
        logger.info("Voice commands on")
        self._chime(CHIME_WAKE)
        self._tell(MIC_ON, None, "✓ Voice active: say a command")
        self._state_changed()

    def _sleep(self, wait_for_last: bool = False) -> None:
        """To Standby. ``wait_for_last``: the sentence the sleep phrase ended may still be on its way."""
        self._closing_to_command = False
        if self.typing and wait_for_last:
            self._closing_until = self._clock() + self._closing_s()  # the recogniser sleeps in _finish_closing
            self.typing = False
        else:
            self._closing_until = self._clock()
        self.listening = False
        self._held = self._not_command_at = None
        self._drop_heard(keep_last=self._closing_until > self._clock())
        if self._closing_until <= self._clock():
            self._finish_closing()
        logger.info("Voice on standby")
        self._chime(CHIME_SLEEP)
        self._tell(f"🎤 {ON_STANDBY}", None, "Voice standby: say “Voice command on”")
        self._state_changed()

    def _finish_closing(self) -> None:
        if self._closing_until is None:
            return
        self._closing_until = None
        self.typing = True        # so that _set_typing really switches dictation off
        self._set_typing(False)
        if self._closing_to_command:  # "Dictate off": dictation ends, commands stay on
            self._closing_to_command = False
            return
        self._recognizer.set_awake(False)

    def _finish_spoken(self, action: str, text: str) -> bool:
        """A dictated sentence that ended with "Scratch that" / "Read it back". False when it does not
        end with the phrase (an ordinary sentence: it is handled as usual)."""
        score, before = sleep_tail(text, self._sleep_phrase)
        if score < MAYBE_TAIL:
            return False
        self._pending_action = None
        self._recent_spoken = (action, self._clock())
        if action == SCRATCH and before.strip():  # "Hello friend, scratch that": those words are dropped
            self._flash(SPOKEN_BUTTON[cmd.CLEAR])
            self._last_valid = self._clock()
            self._valid("Scratched: not typed")
            return True
        if before.strip():
            result = cmd.classify(before, typing=True)
            if result.kind == cmd.DICTATION:
                self.typer.type_text(result.text or "")
        self._do_spoken(action)
        return True

    def _command_list_first(self, action: str) -> bool:
        """The command list heard "Scratch that" / "Read it back": True to act on it now (any wait for
        the small listener's sentence is cancelled), False when the listener already acted."""
        if self._pending_action and self._pending_action[0] == action:
            self._pending_action = None
        elif self._heard_twice(action):
            return False
        self._recent_spoken = (action, self._clock())
        return True

    def _heard_twice(self, action: str) -> bool:
        """The same "Scratch that" / "Read it back" from the other listener a moment ago: already done."""
        recent = self._recent_spoken
        return bool(recent and recent[0] == action and self._clock() - recent[1] < SAME_SPEECH_S)

    def _do_spoken(self, action: str) -> None:
        """Scratch that: the last dictated phrase is removed; Read it back: read aloud."""
        self._last_valid = self._clock()
        self._recent_spoken = (action, self._clock())
        if action == SCRATCH:
            self._flash(SPOKEN_BUTTON[cmd.CLEAR])
            self._act(cmd.CLEAR)
        elif action == READ:
            self._act(cmd.READ_BACK)

    def _stop_dictating(self, wait_for_last: bool) -> None:
        """"Dictate off" from the small listener: back to Voice: Command. ``wait_for_last``: the sentence
        that ended with the phrase may still be on its way; only the words before the phrase are typed."""
        self._flash(SPOKEN_BUTTON[cmd.STOP_TYPING])
        self._held = None
        self._dictate_off_at = self._last_valid = self._last_speech = self._clock()
        if wait_for_last:
            self._closing_until, self._closing_to_command = self._clock() + self._closing_s(), True
            self.typing = False
        else:
            self._set_typing(False)
        logger.info("Voice typing off (dictate off)")
        self._valid("Voice typing off")
        self._state_changed()

    def _drop_heard(self, keep_last: bool = False) -> None:
        """Forgets words already heard but not handled; recogniser errors stay."""
        kept = []
        while True:
            try:
                item = self._pending.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, str) and not isinstance(item, Partial):
                kept.append(item)
            elif keep_last and isinstance(item, Heard) and not item.wake:
                kept.append(item)  # the last sentence of dictation
        for item in kept:
            self._pending.put(item)

    def toggle_dictation(self) -> bool:
        """Control bar "Dictate": starts or stops typing (from Standby too), never with the mic muted."""
        self._said = ""
        if self.muted:
            self._tell(f"✖ {UNMUTE_FIRST}", False, f"✕ {UNMUTE_FIRST}")
            return False
        if not self.listening:
            self._wake()
        self._act(cmd.STOP_TYPING if self.typing else cmd.START_TYPING)
        return self.typing

    def send_pressed(self) -> None:
        self._said = ""
        self._act(cmd.SEND)

    def clear_pressed(self) -> None:
        self._said = ""
        self._act(cmd.CLEAR)

    def _tell(self, text: str, ok: bool | None, badge: str) -> None:
        self._feedback(text, ok)
        self._badge(badge, INFO if ok is None else VALID if ok else BAD)

    def _valid(self, outcome: str, chime: str = "done") -> None:
        badge = f"✓ Valid: “{self._said}” → {outcome}" if self._said else f"✓ {outcome}"
        if chime:
            self._chime(chime)
        self._tell(f"✔ Valid command: {outcome}", True, badge)

    def _invalid(self, reason: str) -> None:
        if not self.typing:  # while dictating, rejected noise stays silent
            self._chime(CHIME_INVALID)
        self._tell(f"✖ Unrecognized / invalid input: {reason}", False, f"✕ Invalid: {reason}")

    def stop(self) -> None:
        """Muted: the microphone is closed and everything heard is dropped."""
        self._recognizer.stop()
        self.muted, self.listening = True, False
        self._held = self._not_command_at = self._closing_until = None
        self._set_typing(False)
        self._drop_heard()
        logger.info("Microphone muted")
        self._state_changed()

    def process_pending(self) -> None:
        preview: str | None = None
        self._update_names()
        while True:
            try:
                item = self._pending.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, Partial):  # keep only the latest words of the sentence
                preview = str(item)
            elif isinstance(item, str):  # recogniser error: say it once and turn the mic off
                self.stop()
                self._tell(f"✖ {item}", False, f"✕ {item}")
                preview = None
            elif self.muted or self._speaking():
                # muted, or IrisClick's own voice: not the user. Logged (no words) so a deaf mic can be traced.
                logger.info("Heard while %s: ignored (%d chars)",
                            "muted" if self.muted else "IrisClick was speaking", len(item.text))
                continue
            elif item.wake:
                if self._wake_heard(item):
                    preview = None
            elif self._closing_until is not None:
                self._last_sentence(item)
            elif (self._pending_action and not item.from_commands and not item.free
                  and self._finish_spoken(self._pending_action[0], item.text)):
                preview = None  # the sentence that ended with "Scratch that" / "Read it back"
            elif self.listening:
                preview = None  # the final words replace the preview
                self.handle(item)
        if self._held and self._clock() >= self._held[1]:
            self._release_held()
        if self._pending_action and self._clock() >= self._pending_action[1]:
            action, self._pending_action = self._pending_action[0], None
            self._do_spoken(action)  # no sentence came with it: it was said on its own
        if self._closing_until is not None and self._clock() >= self._closing_until:
            self._finish_closing()
        if self._not_command_at is not None and self._clock() >= self._not_command_at:
            self._not_command_at = None
            if self.listening and not self.typing:
                self._not_a_command()
        if preview and self.listening and self.typing:
            self._show_preview(preview)
        self._room_noise()
        if self.typing and self._clock() - self._last_speech > TYPING_IDLE_S:
            self._set_typing(False)
            self._tell("Voice typing off (no speech for a minute)", None, "Typing off: no speech for a minute")
            self._last_speech = self._clock()
            self._state_changed()
        elif self.listening and not self.typing and self._clock() - self._last_speech > ACTIVE_IDLE_S:
            self._sleep()

    def check_mic(self) -> None:
        """"Check microphone" (said, or the Voice Guide button): the room and the user's loudness are
        measured again on the next phrase, and the result is shown."""
        if self.muted:
            self._tell("✖ Turn the Mic on first, then check it", False, "✕ Mic is off")
            return
        room = getattr(self._recognizer, "room", None)
        remeasure = getattr(self._recognizer, "remeasure", None)
        if room is None or remeasure is None:
            self._tell("✖ The microphone check needs accurate dictation", False, "✕ No microphone check")
            return
        remeasure()
        self._mic_check = room.version
        self._tell(f"🎤 {CHECKING_MIC}", None, CHECKING_MIC)

    def _room_noise(self) -> None:
        """Reports a "Check microphone" result, and warns (at most once a minute) when the room is loud."""
        room = getattr(self._recognizer, "room", None)
        if room is None or self.muted or room.version == self._noise_seen:
            return
        self._noise_seen = room.version
        if self._mic_check is not None:
            self._mic_check = None
            text = room.describe()
            self._tell(f"{'⚠' if room.noisy else '✔'} {text}", not room.noisy, text)
            return
        if room.noisy and self._clock() - self._noise_warned_at >= NOISE_WARN_EVERY_S:
            self._noise_warned_at = self._clock()
            self._tell(f"⚠ {NOISE_WARNING}", None, NOISE_WARNING)

    def _wake_heard(self, heard: Heard) -> bool:
        """"Voice command on" / "off" from the wake and sleep listener. True if it did something."""
        if heard.confidence < min_score():
            logger.info("Wake phrase below the threshold: %s at %.2f (needs %.2f)",
                        heard.text, heard.confidence, min_score())  # fixed phrases only, never dictation
            return False
        action = DICTATION_ACTIONS.get(heard.text)
        if action:
            if not (self.listening and self.typing):
                return False  # in command mode the command grammar hears these by itself
            held, self._sleep_phrase, self._said = self._held, heard.text, heard.text
            self._held = None
            if action != STOP:  # "Scratch that" / "Read it back": dictation goes on
                if self._heard_twice(action):
                    return True
                if not (held and self._finish_spoken(action, held[0].text)):
                    self._pending_action = (action, self._clock() + self._closing_s())
                return True
            if held:  # the words before the phrase are still typed
                self._type_before_sleep(held[0].text, always=True)
            self._stop_dictating(wait_for_last=not held)
            return True
        if heard.text in SLEEP_PHRASES:
            if not self.listening:
                return False
            held, typing, self._sleep_phrase = self._held, self.typing, heard.text
            if held:  # the words before the sleep phrase are still typed
                self._held = None
                self._type_before_sleep(held[0].text, always=True)
            self._sleep(wait_for_last=typing and not held)
            return True
        if self.listening:
            return False
        self._wake()
        return True

    def _last_sentence(self, heard: Heard) -> None:
        """Dictation that ended with the sleep phrase, arriving after it: only the words before are typed."""
        if heard.from_commands or heard.free or not heard.text.strip():
            return
        self._type_before_sleep(heard.text)
        self._finish_closing()

    def _type_before_sleep(self, text: str, always: bool = False) -> None:
        score, before = sleep_tail(text)
        if self._sleep_phrase:  # what the listener heard may reach further back: "turn voice command off"
            heard_score, heard_before = sleep_tail(text, self._sleep_phrase)
            if heard_score >= MAYBE_TAIL and len(heard_before) < len(before):
                score, before = heard_score, heard_before
        if score < MAYBE_TAIL and not always:
            return  # no sign of the phrase: not typed, so that nothing can leak
        if before.strip():
            result = cmd.classify(before, typing=True)
            if result.kind == cmd.DICTATION:
                self.typer.type_text(result.text or "")

    def _release_held(self) -> bool:
        """The held sentence, when the sleep listener said nothing: typed, unless it clearly ends with
        the sleep phrase. False when that put voice on standby."""
        held, self._held = self._held[0], None
        if not self.typing:
            return True
        score, _, phrase = ending(held.text)
        if score >= SURE_TAIL:
            self._sleep_phrase = None
            action = DICTATION_ACTIONS.get(phrase or "")
            if action in (SCRATCH, READ):
                self._said = phrase or ""
                self._finish_spoken(action, held.text)
                return True
            self._type_before_sleep(held.text)
            if action == STOP:
                self._stop_dictating(wait_for_last=False)
                return True
            self._sleep()
            return False
        self._carry_out(self._classify(held), held)
        return True

    def _classify(self, heard: Heard) -> cmd.Classified:
        return cmd.classify(heard.text, heard.confidence, self.typing, frozenset(self._targets))

    def _update_names(self) -> None:
        """The Start menu scan finished after the microphone was turned on: listen for those apps too."""
        if not self.muted and self._apps_version() != self._seen_apps:
            self._seen_apps = self._apps_version()
            self._targets = self._directory()
            self._recognizer.set_phrases(cmd.command_phrases(set(self._targets)))

    def _not_a_command(self) -> cmd.Classified:
        result = cmd.Classified(cmd.INVALID, reason=NOT_A_COMMAND)
        logger.info("Voice input: invalid (no command matched)")
        self._chime(CHIME_INVALID)
        self._tell(f"✖ Unrecognized / invalid input: {result.reason}", False, "✕ Invalid / Unrecognized command")
        return result

    def _show_preview(self, text: str) -> None:
        now = self._clock()
        if now - self._last_preview < PREVIEW_EVERY_S:
            return
        self._last_preview = now
        self._last_speech = now  # speaking counts as activity: voice typing stays on
        # Windows' mid-sentence guesses are not shown (they read as random words; Whisper types the
        # real ones once the sentence ends): only that speech is being heard.
        if cmd.clean_dictation(text):
            self._badge(LISTENING_PREVIEW, TYPING)

    def handle(self, heard: Heard) -> cmd.Classified:
        if not (heard.text or "").strip() and not heard.from_commands and not self.typing:
            # Speech that matched no command ("Go to Netflix"): Windows reports it with no words.
            if getattr(self._recognizer, "free_listening", False):  # it may be a search or an address
                self._not_command_at = self._clock() + FREE_WAIT_S
                return cmd.Classified(cmd.INVALID, reason=NOT_A_COMMAND)
            return self._not_a_command()
        if heard.free:
            return self._handle_free(heard)
        result = self._classify(heard)
        if self._held:  # a held sentence comes before this one
            if not self._release_held():
                return result  # it ended with the sleep phrase: now on standby
        if self.typing and result.kind == cmd.DICTATION:
            if sleep_tail(heard.text)[0] >= MAYBE_TAIL:  # the sleep listener may say more in a moment
                self._held = (heard, self._clock() + HOLD_S)
                return result
        logger.info("Voice input: %s (%s, %d chars)", result.kind, result.action or "-", len(heard.text or ""))
        return self._carry_out(result, heard)

    def _unknown_name(self) -> str:
        """The app or site name that was not found a moment ago, for "Search it"."""
        name, when = self._unknown or ("", float("-inf"))
        return name if self._clock() - when <= SEARCH_AGAIN_S else ""

    def _handle_free(self, heard: Heard) -> cmd.Classified:
        """Free speech in command mode: used only for what the command phrases cannot hold (a search, an
        address, or the name of an unknown app or site), never for clicks, typing or editing."""
        ignored = cmd.Classified(cmd.INVALID, reason=NOT_A_COMMAND)
        if self.typing or self._clock() - self._last_valid < SAME_SPEECH_S:
            return ignored
        result = cmd.classify(heard.text, heard.confidence, False, frozenset(self._targets))
        unknown = result.kind == cmd.INVALID and bool(result.name) and heard.confidence >= cmd.MIN_OPEN_CONFIDENCE
        if result.kind != cmd.NAVIGATE and not unknown:
            return ignored  # ordinary talk: the waiting "not a command" message, if any, is shown
        if result.kind == cmd.NAVIGATE and heard.confidence < cmd.MIN_OPEN_CONFIDENCE:
            return ignored
        logger.info("Voice input: %s (free speech, %d chars)", result.kind, len(heard.text))
        return self._carry_out(result, heard)

    def _carry_out(self, result: cmd.Classified, heard: Heard) -> cmd.Classified:
        if result.action == cmd.SEARCH_LAST and not self._unknown_name() and \
                getattr(self._recognizer, "free_listening", False):
            # "Search YouTube for ..." can sound like "Search it": wait for the free speech instead.
            self._not_command_at = self._clock() + FREE_WAIT_S
            return cmd.Classified(cmd.INVALID, reason=NOT_A_COMMAND)
        self._not_command_at = None
        if result.kind != cmd.INVALID:
            self._last_speech = self._last_valid = self._clock()
        self._said = " ".join((heard.text or "").split())
        if (result.kind == cmd.INVALID and result.reason == "Dictate is already off"
                and self._clock() - self._dictate_off_at < self._closing_s() + SAME_SPEECH_S):
            return result  # the same "Dictate off", also heard by the command grammar: already done
        if result.kind == cmd.INVALID:
            if result.name and not self.typing:
                self._unknown = (result.name, self._clock())
            self._invalid(result.reason)
        elif result.kind == cmd.NAVIGATE:
            self._navigate(result)
        elif result.kind == cmd.ACTION and result.action == cmd.SEND and self.typer.in_terminal():
            self._tell(f"✖ {TERMINAL}", False, f"✕ {TERMINAL}")  # spoken words must never run a command
        elif result.kind == cmd.ACTION and self.typing and DICTATION_ACTIONS.get(cmd.normalize(heard.text)) in (
                SCRATCH, READ) and not self._command_list_first(DICTATION_ACTIONS[cmd.normalize(heard.text)]):
            pass  # the small listener already did it
        elif result.kind == cmd.ACTION and result.action == cmd.BAR:
            self._press(result.button or "", result.want)
        elif result.kind == cmd.ACTION and result.action == cmd.KEY:
            self._press_key(result.button or "", result.times)
        elif result.kind == cmd.ACTION and result.action == cmd.MIC_OFF:
            self._flash(SPOKEN_BUTTON[cmd.MIC_OFF])
            self.mic_pressed()
        elif result.kind == cmd.ACTION:
            if result.action in SPOKEN_BUTTON:
                self._flash(SPOKEN_BUTTON[result.action])
            self._act(result.action or "")
        else:  # DICTATION
            if self.typer.type_text(result.text or ""):
                self._feedback(f"✔ {result.reason}", True)
                self._badge(f"✎ Typed: “{' '.join((result.text or '').split())}”", TYPING)
            elif self.typer.in_terminal():
                self._tell(f"✖ {TERMINAL}", False, f"✕ {TERMINAL}")
            else:
                self._tell("✖ Could not type into this app", False, "✕ Could not type into this app")
        return result

    def _navigate(self, result: cmd.Classified) -> None:
        if result.url:
            target = shortcuts.Target(shortcuts.WEBSITE, result.reason, result.url)
        else:
            target = self._targets.get(result.name or "")
        if target is None:
            self._invalid(f'Could not find app or site "{result.name}"')
            return
        other = target.alternative
        if other and ((result.prefer == cmd.PREFER_SITE and other.kind == shortcuts.WEBSITE) or
                      (result.prefer == cmd.PREFER_APP and other.kind == shortcuts.INSTALLED)):
            target = other
        try:
            if target.kind == shortcuts.WEBSITE:
                url = shortcuts.valid_url(target.value)
                if url is None:  # never open an address that fails the check
                    self._tell("✖ Invalid website address: not opened", False, "✕ Invalid website address")
                    return
                self._open_url(url)
            elif target.kind == shortcuts.INSTALLED:
                self._open_installed(target.value)
            else:
                self._open_app(target.value)
        except Exception as exc:  # noqa: BLE001 - an app that is not installed, for example
            self._tell(f"✖ Could not open {target.label}: {getattr(exc, 'message', 'not available')}", False,
                       f"✕ Could not open {target.label}")
            return
        self._valid(result.reason if result.url else
                    f"{'Opening' if target.kind == shortcuts.WEBSITE else 'Launching'} {target.label}")

    def _press(self, button: str, want: object) -> None:
        """A control bar button said aloud: the worker presses it (unless it is already as asked)."""
        self._flash(button)
        ok, outcome = self._bar(button, want)
        if ok:
            self._valid(outcome)
        else:
            self._tell(f"✖ {outcome}", False, f"✕ {outcome}")
        self._last_valid = self._clock()

    def _press_key(self, key: str, times: int) -> None:
        """Keypress navigation: the key goes to the app in front (the bar never takes focus)."""
        label = NAV_KEYS[key][1] + (f" ×{times}" if times > 1 else "")
        if self.typer.press(key, times):
            self._valid(f"Pressed {label}")
        else:
            self._tell(f"✖ Could not press {label} here", False, f"✕ Could not press {label}")
        self._state_changed()

    def _act(self, action: str) -> None:
        """One valid action, from speech or from a control bar button."""
        if action == cmd.START_TYPING:
            self._set_typing(True)
            self._valid("Voice typing on. Click a text box, then speak", chime=CHIME_TYPING)
        elif action == cmd.READ_BACK:
            text = self._written()
            if self.typing:  # only with Dictate off: a false "basahin" would read every dictation aloud
                logger.info("Read it back skipped: Dictate is on")
            elif not text:
                self._tell(f"✖ {NOTHING_TO_READ}", False, f"✕ {NOTHING_TO_READ}")
            elif self._read_aloud(text):
                self._last_speech = self._clock()
                self._valid("Reading it back", chime="")
            else:
                self._tell(f"✖ {CANNOT_READ}", False, f"✕ {CANNOT_READ}")
        elif action == cmd.STOP_TYPING:
            self._set_typing(False)
            self._valid("Voice typing off")
        elif action == cmd.CHECK_MIC:
            self.check_mic()
        elif action == cmd.SLEEP:
            self._sleep()
            return
        elif action == cmd.WAKE:
            self._valid("Voice is already on")
        elif action == cmd.SEARCH_LAST:
            name = self._unknown_name()
            if not name:
                self._tell("✖ Say “Search for” and your words", False, "✕ Say “Search for” and your words")
            else:
                self._unknown = None
                self._navigate(cmd.Classified(cmd.NAVIGATE, name=name, url=spoken.search_address(name),
                                              reason=f'Searching Google for "{name}"'))
        else:
            do, done, failed = {
                cmd.DELETE_WORD: (self.typer.delete_word, "Last word deleted", "Could not delete here"),
                cmd.BACKSPACE: (self.typer.backspace, "Backspace", "Could not delete here"),
                cmd.SEND: (self._send_message, "Sent (Enter)", "Could not press Enter in this app"),
                cmd.CLEAR: (self.typer.undo, "Last phrase cleared", "No dictated phrase to clear here"),
                cmd.CLEAR_ALL: (self.typer.clear, "Message cleared", "Could not clear this box"),
                cmd.NEW_LINE: (self.typer.new_line, "New line", "Could not add a line in this app"),
                cmd.CLICK: (self._click, "Clicked", "Tracking is paused: not clicked"),
                cmd.SCROLL_UP: (lambda: self._scroll("up"), "Scrolling up", "Could not scroll here"),
                cmd.SCROLL_DOWN: (lambda: self._scroll("down"), "Scrolling down", "Could not scroll here"),
            }[action]
            if do():
                self._valid(done)
            else:
                self._tell(f"✖ {failed}", False, f"✕ {failed}")
        self._state_changed()

    def _written(self) -> str:
        return self.typer.written() or self._last_message

    def _send_message(self) -> bool:
        text = self._written()
        sent = self.typer.send()
        if sent and text:
            self._last_message = text  # "Read it back" still reads what was sent
        return sent

    def _set_typing(self, typing: bool) -> None:
        if typing == self.typing:
            return
        self._last_message = self._written()
        self.typing = typing
        self.typer.reset()
        self._recognizer.set_typing(typing)
        self._last_speech = self._clock()

    def _state_changed(self) -> None:
        self._on_state(self.state)
