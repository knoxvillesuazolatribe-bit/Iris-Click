"""Offline speech recognition with Windows' own recogniser (SAPI 5, English - US).

Two grammars run together on one in-process recogniser:
  * a command grammar with every exact command phrase ("go to facebook", "open notepad", ...),
    which makes commands easy to hear correctly; while typing, only the editing commands;
  * free dictation, switched on only while voice typing is on, for the words to type.
In command mode a second recogniser listens for free speech as well ("search for water cycle").
It is separate because dictation in the same recogniser out-shouts the commands. What it hears
counts only when no command matched, and only as a search or an address (VoiceController).

A third, very small recogniser hears only the wake and sleep phrases (wake.py). In Standby it is
the only one running: the other two are switched off and hear nothing.

Recognition runs on its own thread (SAPI events need a COM message loop there) and
each result is handed to ``on_heard`` as a Heard tuple. Audio stays on this computer:
nothing is saved or sent. Needs comtypes (already installed with pyttsx3).

Accurate dictation (whisper_stt): Windows still decides where a phrase starts and ends and whether
it was a command; a dictated phrase's own audio, held in memory only, is re-read by Whisper on this
computer, whose words are typed ("Hello" instead of "halo"). Without Whisper, Windows' words are typed.
"""

import logging
import os
import queue
import threading
import time
from collections.abc import Callable
from typing import NamedTuple

from app.voice.commands import CAREFUL_PHRASES, typing_phrases
from app.voice.room_noise import RoomNoise
from app.voice.whisper_stt import CORRECT_MATCH, pcm_to_float
from app.voice.wake import DECOYS, DICTATION_ACTIONS, SLEEP_PHRASES, WAKE_PHRASES, min_score

logger = logging.getLogger("irisclick.voice.recognizer")

SGDSInactive, SGDSActive = 0, 1
SRATopLevel, SRADynamic = 1, 32
SGLexical = 1
CMD_GRAMMAR, DICTATION_GRAMMAR = 1, 2
SRSActive, SRSInactiveWithPurge = 1, 3  # recogniser on; off, with anything it was still hearing thrown away
# Silence (ms) that ends a wake or sleep phrase: well before dictation's pause, so sleep comes first.
WAKE_END_MS = 150
# Live-microphone health in the log (tested 11 Dec: "Voice command on" was not heard and nothing was
# logged). At most one line per kind this often (s): sound reaching the wake listener, interference.
HEALTH_LOG_EVERY_S = 30.0
WAKE_RIVALS = (*WAKE_PHRASES, *SLEEP_PHRASES, *DICTATION_ACTIONS, *DECOYS)
TAGALOG_WORDS = frozenset({"buksan", "patayin", "magsulat", "basahin", "paki", "ang", "mo"})


def is_careful(text: str) -> bool:
    """Commands that act on the user's app or turn something off: Whisper checks them."""
    return text in CAREFUL_PHRASES or text.endswith(" off") or text.startswith("send")
INTERFERENCE = {0: "none", 1: "noise", 2: "no signal", 3: "too loud", 4: "too quiet", 5: "too fast",
                6: "too slow"}
DEVICE_CHECK_S = 3.0  # how often to check that the microphone is still connected
# SAPI's confidence classes (SpeechEngineConfidence) mapped onto 0..1 for the classifier.
CONFIDENCE = {-1: 0.2, 0: 0.6, 1: 0.9}
MIC_ENV = "VOICE_MIC"
# Microsoft Speech Object Library 5.4 (sapi.dll), by type-library id so no path is needed.
SAPI_TYPELIB = ("{C866CA3A-32F7-11D2-9602-00C04F8EE628}", 5, 4)
# Silence (ms) that ends a dictated phrase (Windows' default is 500): short, for the
# least delay (panel revision): a longer pause only starts the next phrase, with correct spacing.
# The words show on the control bar while speaking. Commands use ResponseSpeed (150) and stay quick.
DICTATION_END_MS = 300
PAUSE_ENV = "VOICE_PAUSE_MS"
PAUSE_RANGE_MS = (200, 2000)
# "Patient" pacing (Settings): people who speak slowly or pause to breathe are not cut into pieces.
PATIENT_END_MS = 1500
# With Whisper (accurate dictation) a phrase is read as a whole sentence, punctuation included, so a
# short breath must not cut a sentence in two ("I will go. To the mall"): a slightly longer pause.
WHISPER_END_MS = 600
# How often the recogniser thread hands over SAPI's events (s): small, so results arrive at once.
PUMP_EVERY_S = 0.01
# Each dictated phrase's own audio is kept for Whisper in this format (SpeechAudioFormatType).
SAFT_16KHZ_16BIT_MONO = 18
SRAO_RETAIN_AUDIO = 1


class Heard(NamedTuple):
    text: str
    confidence: float
    from_commands: bool
    free: bool = False  # from the free-speech recogniser of command mode
    wake: bool = False  # from the wake and sleep listener


def dictation_pause_ms(patient: bool = False, whisper: bool = False) -> int:
    if patient:
        return PATIENT_END_MS
    default = WHISPER_END_MS if whisper else DICTATION_END_MS
    try:
        value = int(os.environ.get(PAUSE_ENV, default))
    except ValueError:
        return default
    return min(max(value, PAUSE_RANGE_MS[0]), PAUSE_RANGE_MS[1])


def choose_microphone(names: list[str], wanted: str | None) -> int:
    """VOICE_MIC (part of a device name) if set, else a real microphone, else the first device."""
    lowered = [n.lower() for n in names]
    if wanted:
        for i, name in enumerate(lowered):
            if wanted.lower() in name:
                return i
    for i, name in enumerate(lowered):
        if "microphone" in name or "mic " in name:
            return i
    return 0


def pump_messages() -> None:
    """SAPI posts its events as window messages to this thread: dispatch whatever is waiting."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    msg = wintypes.MSG()
    while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


def engine_confidence(info) -> float:
    """The recogniser's own score (0 to 1); its class when it gives no score."""
    try:
        score = float(info.Rule.EngineConfidence)
        if 0.0 <= score <= 1.0:
            return score
    except Exception:  # noqa: BLE001
        pass
    return CONFIDENCE.get(int(info.Rule.Confidence), 0.6)


class Recognizer:
    def __init__(self, on_heard: Callable[[Heard], None], on_error: Callable[[str], None] | None = None,
                 audio_file: str | None = None, dictation=None):
        self._audio_file = audio_file  # tests and checks only: a WAV file instead of the microphone
        self._on_heard = on_heard
        # Accurate dictation (whisper_stt.WhisperDictation) or None: Windows' words are typed.
        # With it, every result goes through one queue in the order it was heard, so a "Send" said
        # just after a sentence still comes after that sentence's (re-read) words.
        self._dictation = dictation
        self._out: queue.Queue | None = None
        self.room = RoomNoise()  # how noisy the room is, from the audio of the phrases spoken
        self._on_error = on_error or (lambda text: None)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._typing = False
        self._awake = True
        self._awake_dirty = threading.Event()
        self._phrases: list[str] = []
        self._phrases_dirty = threading.Event()
        self._typing_dirty = threading.Event()
        self.microphone = ""
        self.patient = False  # "Patient" pacing: set before start(); a longer pause ends dictated speech
        self.free_listening = False  # the free-speech recogniser of command mode is running
        # Optional: called with the words heard so far while a sentence is still being spoken
        # (SAPI hypotheses), for the live "Listening…" badge (the words are not shown). Never logged.
        self.on_partial: Callable[[str], None] | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def dictation_delay_s(self) -> float:
        """How much later dictated words arrive because Whisper re-reads them (0 without Whisper)."""
        return self._dictation.expected_delay_s if self._dictation is not None else 0.0

    def start(self, phrases: list[str]) -> None:
        if self.running and self._stop.is_set():  # switched off a moment ago: let it finish first
            self._thread.join(2.0)
        if self.running:
            self.set_phrases(phrases)
            return
        if self._dictation is not None:
            self._dictation.load_async()  # ready by the first dictated phrase, usually
        self._phrases = list(phrases)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="irisclick-voice", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def set_typing(self, typing: bool) -> None:
        with self._lock:
            self._typing = typing
        self._typing_dirty.set()

    def set_awake(self, awake: bool) -> None:
        """False: Standby, only the wake and sleep listener hears anything."""
        with self._lock:
            self._awake = awake
        self._awake_dirty.set()

    def set_phrases(self, phrases: list[str]) -> None:
        with self._lock:
            self._phrases = list(phrases)
        self._phrases_dirty.set()

    # ---- recogniser thread -------------------------------------------------------------

    def _run(self) -> None:
        try:
            import comtypes
            import comtypes.client as cc
        except ImportError:
            self._on_error("Voice commands need Windows speech recognition, which is not available.")
            return
        comtypes.CoInitialize()
        try:
            recognizer = cc.CreateObject("SAPI.SpInprocRecognizer")
            if self._audio_file:
                stream = cc.CreateObject("SAPI.SpFileStream")
                stream.Open(self._audio_file, 0, False)  # SSFMOpenForRead
                recognizer.AudioInputStream = stream
                self.microphone = "file"
            else:
                inputs = recognizer.GetAudioInputs()
                names = [inputs.Item(i).GetDescription() for i in range(inputs.Count)]
                if not names:
                    self._on_error("No microphone was found.")
                    return
                index = choose_microphone(names, os.environ.get(MIC_ENV))
                recognizer.AudioInput = inputs.Item(index)
                self.microphone = names[index]
            try:  # how long a pause ends a dictated phrase
                recognizer.SetPropertyNumber("ComplexResponseSpeed",
                                             dictation_pause_ms(self.patient, whisper=self._dictation is not None))
            except Exception:  # noqa: BLE001 - an older recogniser: keep its default
                logger.info("Recogniser kept its own end-of-speech timing")
            context = recognizer.CreateRecoContext()
            if self._dictation is not None:
                self._retain_audio(cc, context)
            commands = context.CreateGrammar(CMD_GRAMMAR)
            dictation = context.CreateGrammar(DICTATION_GRAMMAR)
            dictation.DictationLoad("", 0)
            self._phrases_dirty.clear()
            self._typing_dirty.clear()
            self._apply_typing(dictation)
            self._load_commands(commands)

            outer = self

            class Sink:
                def _ISpeechRecoContextEvents_Recognition(self, _stream, _position, _kind, result):
                    outer._deliver(result)

                def _ISpeechRecoContextEvents_FalseRecognition(self, _stream, _position, result):
                    outer._deliver_unsure(result)

                def _ISpeechRecoContextEvents_Hypothesis(self, _stream, _position, result):
                    outer._partial(result)

            speech_lib = cc.GetModule(SAPI_TYPELIB)  # typed SAPI interfaces (cached by comtypes)
            connection = cc.GetEvents(context, Sink(), interface=speech_lib._ISpeechRecoContextEvents)
            wake = self._start_wake(cc, speech_lib, recognizer)
            free = self._start_free(cc, speech_lib, recognizer)
            others = [recognizer] + ([free[2]] if free else [])
            self._awake_dirty.clear()
            self._apply_awake(others)
            next_check = time.monotonic() + DEVICE_CHECK_S
            logger.info("Voice recogniser listening on %s", self.microphone)
            while not self._stop.is_set():
                if self._awake_dirty.is_set():
                    self._awake_dirty.clear()
                    self._apply_awake(others)
                if not self._audio_file and time.monotonic() >= next_check:
                    next_check = time.monotonic() + DEVICE_CHECK_S
                    inputs = recognizer.GetAudioInputs()
                    if self.microphone not in [inputs.Item(i).GetDescription() for i in range(inputs.Count)]:
                        self._on_error("The microphone was disconnected.")
                        break
                if self._phrases_dirty.is_set():  # new shortcuts: reload the command phrases
                    self._phrases_dirty.clear()
                    self._load_commands(commands)
                if self._typing_dirty.is_set():  # typing on/off: dictation first, then the commands
                    self._typing_dirty.clear()  # (the same order as at start; the other order left
                    self._apply_typing(dictation)  # dictation deaf in tests)
                    self._load_commands(commands)
                    if free:
                        free[0].DictationSetState(SGDSInactive if self._typing else SGDSActive)
                pump_messages()
                self._stop.wait(PUMP_EVERY_S)
            del connection
            others.clear()
            if wake:
                wake[0].CmdSetRuleState("wake", SGDSInactive)
                del wake
            if free:
                free[0].DictationSetState(SGDSInactive)
                del free
            dictation.DictationSetState(SGDSInactive)
            commands.CmdSetRuleState("commands", SGDSInactive)
        except Exception as exc:  # noqa: BLE001 - voice is an add-on: never stop eye tracking
            logger.exception("Voice recogniser stopped")
            self._on_error(f"Voice commands stopped: {type(exc).__name__}")
        finally:
            self.free_listening = False
            comtypes.CoUninitialize()

    def _retain_audio(self, cc, context) -> None:
        """Keeps each phrase's audio (16 kHz mono PCM, from just before the first word) for Whisper."""
        try:
            audio_format = cc.CreateObject("SAPI.SpAudioFormat")
            audio_format.Type = SAFT_16KHZ_16BIT_MONO
            context.RetainedAudioFormat = audio_format
            context.RetainedAudio = SRAO_RETAIN_AUDIO
        except Exception:  # noqa: BLE001 - Windows' own words are typed instead
            logger.warning("Phrase audio is not available: Whisper dictation is off", exc_info=True)
            self._dictation = None

    def remeasure(self) -> None:
        """"Check microphone": the room and the user's loudness are measured again."""
        self.room.reset()
        if self._dictation is not None:
            self._dictation.remeasure()

    @staticmethod
    def _phrase_audio(result) -> bytes:
        try:
            return bytes(result.Audio(0, -1).GetData())
        except Exception:  # noqa: BLE001 - no audio kept for this result
            return b""

    def _emit(self, heard: Heard, audio: bytes = b"") -> None:
        """Hands a result over: straight away, or (with Whisper) through the ordered queue."""
        if self._dictation is None:
            self._on_heard(heard)
            return
        with self._lock:
            if self._out is None:
                self._out = queue.Queue()
                threading.Thread(target=self._deliver_in_order, name="irisclick-whisper", daemon=True).start()
        self._out.put((heard, audio))

    def _deliver_in_order(self) -> None:
        while True:
            heard, audio = self._out.get()
            try:
                checked = self._reread(heard, audio)
                if checked is not None:
                    self._on_heard(checked)
            except Exception:  # noqa: BLE001 - the next phrase must still be delivered
                logger.exception("Could not hand over a phrase")

    def _reread(self, heard: Heard, audio: bytes) -> Heard | None:
        """Whisper's words for a dictated phrase; Windows' words when Whisper cannot read it.
        A command is kept only if a voice is in its audio: noise that matched one is dropped (None)."""
        if not audio:
            return heard
        try:
            self.room.observe(pcm_to_float(audio))  # the room-noise meter (levels only, nothing kept)
        except Exception:  # noqa: BLE001 - the meter is a hint, never a reason to lose a phrase
            logger.warning("Could not measure the room", exc_info=True)
        if heard.wake:
            return self._check_wake(heard, audio)
        if heard.from_commands:
            return self._check_command(heard, audio)
        read = self._dictation.transcribe(audio, heard.text)
        if read is None:
            return heard
        text, confidence = read
        if not text.strip():  # Whisper heard no speech: noise that Windows took for words
            return heard._replace(text="", confidence=0.0)  # shown as "not recognised", never typed
        return heard._replace(text=text, confidence=max(confidence, heard.confidence))

    def _check_wake(self, heard: Heard, audio: bytes) -> Heard | None:
        """A wake or sleep phrase needs a voice in its audio and, once Whisper is loaded, Whisper
        must hear the same phrase. Measured 11 Dec: Windows took speech in fan noise for "voice
        command off" (0.94), and rated a soft "Voice command on" "too quiet" (rejected)."""
        if not self._dictation.has_speech(audio):
            logger.info("A wake phrase matched noise, not a voice: ignored")
            return None
        if not self._needs_whisper(heard.text):
            return heard
        chosen = self._dictation.pick(audio, (heard.text, *WAKE_RIVALS))
        if chosen is None or chosen in DECOYS:
            logger.info("Wake phrase not confirmed by Whisper (Windows score %.2f): ignored", heard.confidence)
            return None
        if chosen != heard.text:  # fixed phrases only, never dictation
            logger.info("Whisper corrected the wake listener: %s -> %s", heard.text, chosen)
        elif heard.confidence < min_score():
            logger.info("Wake phrase confirmed by Whisper (Windows score %.2f)", heard.confidence)
        return heard._replace(text=chosen, confidence=max(heard.confidence, min_score()))

    def _check_command(self, heard: Heard, audio: bytes) -> Heard | None:
        """A command needs a voice in its audio; a careful one (send, click, "... off") also needs
        Whisper to hear it, not another command, once Whisper is loaded."""
        if not self._dictation.has_speech(audio):
            logger.info("A command matched noise, not a voice: ignored")  # never the words
            return None
        text = heard.text.strip().lower()
        if not (is_careful(text) and self._needs_whisper(text)):
            return heard
        with self._lock:
            rivals = typing_phrases() if self._typing else list(self._phrases)
        chosen = self._dictation.pick(audio, (text, *rivals), at_least=CORRECT_MATCH)
        if chosen is None or chosen == text:
            # Whisper heard no command clearly (measured 11 Dec: "next tab" read as "next time" in
            # noise): Windows' command stands, as before this check.
            return heard
        logger.info("Whisper corrected a command (%d -> %d chars)", len(text), len(chosen))
        return heard._replace(text=chosen)

    def _needs_whisper(self, text: str) -> bool:
        """Whisper checks the phrase when it is loaded, and the phrase is English."""
        return bool(getattr(self._dictation, "ready", False)) and not any(
            word in text.split() for word in TAGALOG_WORDS)

    def _apply_awake(self, recognizers: list) -> None:
        if self._audio_file:
            return  # tests read a file: a file cannot be listened to later
        with self._lock:
            awake = self._awake
        for recognizer in recognizers:
            recognizer.State = SRSActive if awake else SRSInactiveWithPurge

    def _start_wake(self, cc, speech_lib, main):
        """The wake and sleep listener. Without it, the Voice and Mic buttons still work."""
        try:
            recognizer = cc.CreateObject("SAPI.SpInprocRecognizer")
            if self._audio_file:
                stream = cc.CreateObject("SAPI.SpFileStream")
                stream.Open(self._audio_file, 0, False)
                recognizer.AudioInputStream = stream
            else:
                recognizer.AudioInput = main.AudioInput
            for name in ("ResponseSpeed", "ComplexResponseSpeed"):
                recognizer.SetPropertyNumber(name, WAKE_END_MS)
            context = recognizer.CreateRecoContext()
            if self._dictation is not None:  # a wake phrase Windows was unsure of is checked by Whisper
                self._retain_audio(cc, context)
            grammar = context.CreateGrammar(CMD_GRAMMAR)
            rule = grammar.Rules.Add("wake", SRATopLevel | SRADynamic, 0)
            for phrase in (*WAKE_PHRASES, *SLEEP_PHRASES, *DICTATION_ACTIONS, *DECOYS):
                rule.InitialState.AddWordTransition(None, phrase, " ", SGLexical, "", 0, None, 1.0)
            grammar.Rules.Commit()
            outer = self

            class WakeSink:
                def _ISpeechRecoContextEvents_Recognition(self, _stream, _position, _kind, result):
                    outer._deliver_wake(result)

                def _ISpeechRecoContextEvents_FalseRecognition(self, _stream, _position, result):
                    outer._deliver_wake(result, unsure=True)

                def _ISpeechRecoContextEvents_SoundStart(self, _stream, _position):
                    outer._health("wake_sound", "Wake listener: sound from the microphone")

                def _ISpeechRecoContextEvents_Interference(self, _stream, _position, interference):
                    outer._health(f"interference_{interference}", "Microphone interference: "
                                  + INTERFERENCE.get(int(interference), str(interference)))

            connection = cc.GetEvents(context, WakeSink(), interface=speech_lib._ISpeechRecoContextEvents)
            grammar.CmdSetRuleState("wake", SGDSActive)
            return grammar, context, recognizer, connection
        except Exception:  # noqa: BLE001
            logger.warning("Wake phrase listener is not available", exc_info=True)
            return None

    def _start_free(self, cc, speech_lib, main):
        """The free-speech recogniser of command mode, or None (commands then work without it)."""
        try:
            recognizer = cc.CreateObject("SAPI.SpInprocRecognizer")
            if self._audio_file:
                stream = cc.CreateObject("SAPI.SpFileStream")
                stream.Open(self._audio_file, 0, False)
                recognizer.AudioInputStream = stream
            else:
                recognizer.AudioInput = main.AudioInput
            recognizer.SetPropertyNumber("ComplexResponseSpeed", dictation_pause_ms(self.patient))
            context = recognizer.CreateRecoContext()
            grammar = context.CreateGrammar(DICTATION_GRAMMAR)
            grammar.DictationLoad("", 0)
            outer = self

            class FreeSink:
                def _ISpeechRecoContextEvents_Recognition(self, _stream, _position, _kind, result):
                    outer._deliver_free(result)

            connection = cc.GetEvents(context, FreeSink(), interface=speech_lib._ISpeechRecoContextEvents)
            with self._lock:
                typing = self._typing
            grammar.DictationSetState(SGDSInactive if typing else SGDSActive)
            self.free_listening = True
            return grammar, context, recognizer, connection
        except Exception:  # noqa: BLE001 - searches by voice are an extra
            logger.warning("Free speech in command mode is not available", exc_info=True)
            return None

    def _apply_typing(self, dictation) -> None:
        """Free dictation only while voice typing is on: in command mode it would out-shout the
        exact command phrases ("face book" instead of "facebook")."""
        with self._lock:
            typing = self._typing
        dictation.DictationSetState(SGDSActive if typing else SGDSInactive)

    def _load_commands(self, grammar) -> None:
        with self._lock:
            phrases = typing_phrases() if self._typing else list(self._phrases)
        rule = None
        if grammar.Rules.Count:
            rule = grammar.Rules.FindRule("commands")
        if not rule:
            rule = grammar.Rules.Add("commands", SRATopLevel | SRADynamic, 0)
        else:
            grammar.CmdSetRuleState("commands", SGDSInactive)
        rule.Clear()
        for phrase in phrases:
            rule.InitialState.AddWordTransition(None, phrase, " ", SGLexical, "", 0, None, 1.0)
        grammar.Rules.Commit()
        grammar.CmdSetRuleState("commands", SGDSActive)

    def _partial(self, result) -> None:
        callback = self.on_partial
        if callback is None:
            return
        try:
            info = result.PhraseInfo
            if int(info.GrammarId) == DICTATION_GRAMMAR:  # only dictation is previewed
                callback(info.GetText(0, -1, True) or "")
        except Exception:  # noqa: BLE001 - a preview must never stop recognition
            pass

    def _health(self, kind: str, message: str) -> None:
        """Logs how the live microphone is doing, each kind at most every HEALTH_LOG_EVERY_S."""
        now = time.monotonic()
        seen = self.__dict__.setdefault("_health_at", {})
        if now - seen.get(kind, float("-inf")) >= HEALTH_LOG_EVERY_S:
            seen[kind] = now
            logger.info(message)

    def _deliver_wake(self, result, unsure: bool = False) -> None:
        """A wake or sleep phrase. ``unsure``: Windows rejected it (often a soft voice, "too quiet");
        it is passed on with its own low score and its audio, for Whisper to confirm (_check_wake)."""
        try:
            info = result.PhraseInfo
            text = (info.GetText(0, -1, True) or "").strip().lower() if info is not None else ""
            if text in WAKE_PHRASES or text in SLEEP_PHRASES or text in DICTATION_ACTIONS:  # decoys: nothing
                audio = self._phrase_audio(result) if self._dictation is not None else b""
                confidence = engine_confidence(info)
                if unsure:
                    confidence = min(confidence, min_score() - 0.01)
                self._emit(Heard(text, confidence, True, wake=True), audio)
            elif unsure:
                self._health("wake_unsure", "Wake listener: heard speech it could not match")
            else:
                self._health("wake_decoy", "Wake listener: a look-alike phrase, ignored")
        except Exception:  # noqa: BLE001
            logger.exception("Could not read a wake phrase result")

    def _deliver_free(self, result) -> None:
        try:
            info = result.PhraseInfo
            text = info.GetText(0, -1, True) or ""
            if text.strip() and not self._typing:
                self._emit(Heard(text, engine_confidence(info), False, free=True))
        except Exception:  # noqa: BLE001
            logger.exception("Could not read a free-speech result")

    def _deliver_unsure(self, result) -> None:
        """Speech that matched nothing well. While typing, the best guess at a sentence is still handed
        over (the classifier keeps or drops it); in command mode it is only "not a command"."""
        text, confidence, audio = "", 0.0, b""
        if self._typing:
            try:
                info = result.PhraseInfo
                if int(info.GrammarId) == DICTATION_GRAMMAR:
                    text, confidence = info.GetText(0, -1, True) or "", engine_confidence(info)
                    if self._dictation is not None:  # Windows was unsure: Whisper may read it well
                        audio = self._phrase_audio(result)
            except Exception:  # noqa: BLE001 - no words came with it
                text = ""
        self._emit(Heard(text, confidence, False), audio)

    def _deliver(self, result) -> None:
        try:
            info = result.PhraseInfo
            text = info.GetText(0, -1, True)
            confidence = CONFIDENCE.get(int(info.Rule.Confidence), 0.6)
            from_commands = int(info.GrammarId) == CMD_GRAMMAR
            if from_commands and (text or "").strip().lower() not in CAREFUL_PHRASES:
                confidence = max(confidence, 0.6)  # an exact command phrase matched in full
            # Commands stay Windows' exact match (fast and sure); dictated words are re-read by Whisper.
            # A command's audio is only checked for a voice (noise once passed as "dictation off").
            audio = b""
            if self._dictation is not None and (from_commands or self._typing):
                audio = self._phrase_audio(result)
            self._emit(Heard(text or "", confidence, from_commands), audio)
        except Exception:  # noqa: BLE001
            logger.exception("Could not read a recognition result")
