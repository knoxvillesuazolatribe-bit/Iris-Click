"""Voice commands and voice typing inside the tracking worker.

The recogniser thread only queues what it heard; ``process_pending`` runs on the
worker's Tk thread, classifies each phrase (commands.classify) and acts:

  NAVIGATE   open the checked website in the browser, or launch the built-in app
  ACTION     start/stop voice typing, Send (Enter), Clear, New line
  DICTATION  type the words into the focused text box (typing.VoiceTyper)
  INVALID    nothing happens

Every phrase gets on-screen feedback: green "✔ Valid command: ..." or red
"✖ Unrecognized / invalid input: ...". While a sentence is still being spoken in
voice typing, the control bar's badge shows the words heard so far, so the user sees
their speech straight away. The bar's Voice button shows the mode: Voice: Off,
Voice: Command or Voice: Dictating. Logs record only the kind of input and its length, never the words (they can be private).
"""

import logging
import queue
import time
import webbrowser
from collections.abc import Callable

from app.voice import commands as cmd
from app.voice import shortcuts
from app.voice.recognizer import Heard, Recognizer
from app.voice.typing import VoiceTyper

logger = logging.getLogger("irisclick.voice")

# Voice typing switches itself off after this long without speech, so it can never get stuck on.
TYPING_IDLE_S = 60.0
MIC_ON = "🎤 Voice commands on: say “Go to Facebook” or “Start typing”"
# The live dictation preview is refreshed at most this often (s), always with the latest words.
PREVIEW_EVERY_S = 0.15
PREVIEW_CHARS = 80
VALID, BAD, TYPING, INFO = "valid", "invalid", "typing", "info"  # badge kinds
NOT_A_COMMAND = "Not a command I know. Say “Go to Facebook” or “Start typing”"


class Partial(str):
    """Words heard so far in a sentence that is still being spoken (not final)."""


def open_website(url: str) -> None:
    webbrowser.open(url, new=2)


def launch_app(app_id: str) -> None:
    from app.services import apps_service

    apps_service.launch(app_id)


class VoiceController:
    def __init__(self, feedback: Callable[[str, bool | None], None],
                 on_state: Callable[[bool, bool], None] = lambda listening, typing: None,
                 open_url: Callable[[str], None] = open_website,
                 open_app: Callable[[str], None] = launch_app,
                 typer: VoiceTyper | None = None,
                 directory: Callable[[], dict] = shortcuts.directory,
                 recognizer_factory: Callable[..., Recognizer] = Recognizer,
                 clock: Callable[[], float] = time.monotonic,
                 badge: Callable[[str, str], None] = lambda text, kind: None,
                 click: Callable[[], bool] = lambda: False,
                 scroll: Callable[[str], bool] = lambda direction: False):
        self._feedback = feedback
        self._badge = badge        # short status on the control bar
        self._click, self._scroll = click, scroll
        self._said = ""            # the phrase being handled, for the badge
        self._on_state = on_state
        self._open_url, self._open_app = open_url, open_app
        self.typer = typer or VoiceTyper()
        self._directory = directory
        self._recognizer = recognizer_factory(self._heard, self._error)
        self._recognizer.on_partial = self._partial
        self._clock = clock
        self._pending: queue.Queue[Heard | str] = queue.Queue()
        self.listening = False
        self.typing = False
        self._last_speech = 0.0
        self._targets: dict = {}
        self._last_preview = float("-inf")

    # ---- called from any thread ---------------------------------------------------------

    def _heard(self, heard: Heard) -> None:
        self._pending.put(heard)

    def _error(self, text: str) -> None:
        self._pending.put(text)

    def _partial(self, text: str) -> None:
        self._pending.put(Partial(text))

    # ---- Tk thread ---------------------------------------------------------------------

    def toggle(self) -> bool:
        """Voice on/off (control bar). Off also ends voice typing: the microphone is closed."""
        if self.listening:
            self.stop()
            self._tell("Microphone off", None, "Microphone off")
        else:
            self._listen()
            self._tell(MIC_ON, None, "Listening for a command")
        self._state_changed()
        return self.listening

    def _listen(self) -> None:
        self._targets = self._directory()
        self._recognizer.start(cmd.command_phrases(set(self._targets)))
        self.listening = True
        self._last_speech = self._clock()
        logger.info("Voice commands on")

    def toggle_dictation(self) -> bool:
        """Control bar "Dictate": opens the microphone if needed and starts or stops typing."""
        self._said = ""
        if not self.typing and not self.listening:
            self._listen()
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

    def _valid(self, outcome: str) -> None:
        badge = f"✓ Valid: “{self._said}” → {outcome}" if self._said else f"✓ {outcome}"
        self._tell(f"✔ Valid command: {outcome}", True, badge)

    def _invalid(self, reason: str) -> None:
        self._tell(f"✖ Unrecognized / invalid input: {reason}", False, f"✕ Invalid: {reason}")

    def stop(self) -> None:
        self._recognizer.stop()
        self.listening = False
        self._set_typing(False)
        logger.info("Voice commands off")
        self._state_changed()

    def process_pending(self) -> None:
        preview: str | None = None
        while True:
            try:
                item = self._pending.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, Partial):  # keep only the latest words of the sentence
                preview = str(item)
            elif isinstance(item, str):  # recogniser error: say it once and turn the mic off
                self._tell(f"✖ {item}", False, f"✕ {item}")
                self.listening = False
                self._set_typing(False)
                self._state_changed()
            elif self.listening:
                preview = None  # the final words replace the preview
                self.handle(item)
        if preview and self.listening and self.typing:
            self._show_preview(preview)
        if self.typing and self._clock() - self._last_speech > TYPING_IDLE_S:
            self._set_typing(False)
            self._tell("Voice typing off (no speech for a minute)", None, "Typing off: no speech for a minute")
            self._state_changed()

    def _show_preview(self, text: str) -> None:
        now = self._clock()
        if now - self._last_preview < PREVIEW_EVERY_S:
            return
        self._last_preview = now
        self._last_speech = now  # speaking counts as activity: voice typing stays on
        words = cmd.clean_dictation(text)
        if len(words) > PREVIEW_CHARS:
            words = "…" + words[-PREVIEW_CHARS:]
        if words:
            self._badge(f"✎ Typing: “{words}…”", TYPING)

    def handle(self, heard: Heard) -> cmd.Classified:
        if not (heard.text or "").strip() and not heard.from_commands and not self.typing:
            # Speech that matched no command ("Go to Netflix"): Windows reports it with no words.
            result = cmd.Classified(cmd.INVALID, reason=NOT_A_COMMAND)
            logger.info("Voice input: invalid (no command matched)")
            self._tell(f"✖ Unrecognized / invalid input: {result.reason}", False,
                       "✕ Invalid / Unrecognized command")
            return result
        result = cmd.classify(heard.text, heard.confidence, self.typing, frozenset(self._targets))
        logger.info("Voice input: %s (%s, %d chars)", result.kind, result.action or "-", len(heard.text or ""))
        if result.kind != cmd.INVALID:
            self._last_speech = self._clock()
        self._said = " ".join((heard.text or "").split())
        if result.kind == cmd.INVALID:
            self._invalid(result.reason)
        elif result.kind == cmd.NAVIGATE:
            self._navigate(result)
        elif result.kind == cmd.ACTION:
            self._act(result.action or "")
        else:  # DICTATION
            if self.typer.type_text(result.text or ""):
                self._feedback(f"✔ {result.reason}", True)
                self._badge(f"✎ Typed: “{result.text}”", TYPING)
            else:
                self._tell("✖ Could not type into this app", False, "✕ Could not type into this app")
        return result

    def _navigate(self, result: cmd.Classified) -> None:
        target = self._targets.get(result.name or "")
        if target is None:
            self._invalid(f'No website or app called "{result.name}"')
            return
        try:
            if target.kind == shortcuts.WEBSITE:
                url = shortcuts.valid_url(target.value)
                if url is None:  # never open an address that fails the check
                    self._tell("✖ Invalid website address: not opened", False, "✕ Invalid website address")
                    return
                self._open_url(url)
            else:
                self._open_app(target.value)
        except Exception as exc:  # noqa: BLE001 - an app that is not installed, for example
            self._tell(f"✖ Could not open {target.label}: {getattr(exc, 'message', 'not available')}", False,
                       f"✕ Could not open {target.label}")
            return
        self._valid(f"Opening {target.label}")

    def _act(self, action: str) -> None:
        """One valid action, from speech or from a control bar button."""
        if action == cmd.START_TYPING:
            self._set_typing(True)
            self._valid("Voice typing on. Click a text box, then speak")
        elif action == cmd.STOP_TYPING:
            self._set_typing(False)
            self._valid("Voice typing off")
        else:
            do, done, failed = {
                cmd.SEND: (self.typer.send, "Sent (Enter)", "Could not press Enter in this app"),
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

    def _set_typing(self, typing: bool) -> None:
        if typing == self.typing:
            return
        self.typing = typing
        self.typer.reset()
        self._recognizer.set_typing(typing)
        self._last_speech = self._clock()

    def _state_changed(self) -> None:
        self._on_state(self.listening, self.typing)
