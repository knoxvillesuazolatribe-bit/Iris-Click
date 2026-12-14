"""Accurate dictation: Whisper (faster-whisper) re-reads each dictated phrase on this computer.

Windows' recogniser (recognizer.py) still decides when a phrase starts and ends and whether it was
a command. For a dictated phrase it keeps the phrase's own audio (16 kHz, 16-bit mono PCM, starting
a little before the first word) and this module turns that audio into text with Whisper, which
reads the whole phrase in context: "Hello, how are you?" instead of "halo how are you".

Everything runs on this computer (RA 10173): the audio is held in memory for the one phrase and
never saved or sent; the model is downloaded once into app/storage/models. When the model is not
ready, cannot load or fails on a phrase, ``transcribe`` returns None and Windows' own words are
typed instead, so voice typing never stops working.

Settings (.env):
    VOICE_DICTATION          "whisper" (default) or "windows" (Windows' recogniser only)
    VOICE_WHISPER_MODEL      model name, default "small" (multilingual: English, Tagalog, Taglish)
    VOICE_WHISPER_LANGUAGE   "en" (default), "tl", or "auto" (English or Tagalog, chosen per phrase)
    VOICE_WHISPER_DEVICE     "cpu" (default), "cuda" (NVIDIA, needs CUDA 12 libraries) or "auto"
"""

import logging
import math
import os
import re
import threading
import time
from collections.abc import Callable
from difflib import SequenceMatcher
from pathlib import Path

from app.voice import clean_audio

logger = logging.getLogger("irisclick.voice.whisper")

ENGINE_ENV, MODEL_ENV, LANGUAGE_ENV, DEVICE_ENV = (
    "VOICE_DICTATION", "VOICE_WHISPER_MODEL", "VOICE_WHISPER_LANGUAGE", "VOICE_WHISPER_DEVICE")
DEFAULT_MODEL = "small"
SAMPLE_RATE = 16000
# Leaves most of the processor to eye tracking, which runs at the same time.
CPU_THREADS = max(1, min(4, (os.cpu_count() or 4) // 2))
MIN_AUDIO_S = 0.25       # shorter than this is a click or a breath, not a word
MAX_AUDIO_S = 30.0       # Whisper's window; a longer phrase keeps Windows' words
# English mode with this context beat "auto" language on Filipino speech (tested 10 Dec: as good or
# better on every phrase, at half the time), so "en" stays the default.
# Context for Whisper: everyday greetings, Filipino words and IrisClick's names, so it spells
# them as written here ("Hello", "Kumusta", "Messenger") and punctuates whole sentences.
# Tested 10 Dec: "Bluewyn" was typed "BlueWin" and "Magandang araw" as "Manganang aro" without them.
CONTEXT_PROMPT = ("Hello, how are you? How was your day? I'm fine, thank you. Good morning! "
                  "Magandang umaga po. Magandang araw po sa inyo. Magandang gabi. Kumusta ka po? "
                  "Salamat po. Walang anuman. Opo, sige, ingat ka. Mahal kita. Pupunta ako sa mall mamaya. "
                  "Okay lang ba? Okay lang naman. Kain na tayo, gutom na ako. Nasaan ka na? "
                  "Bluewyn, Ryka, Kristel, Knoxville, Lapu-Lapu City, Cebu. "
                  "Facebook Messenger, YouTube, Gmail, Google, IrisClick.")
# Whisper's well-known inventions on noise; dropped unless Windows heard words like them too.
HALLUCINATIONS = frozenset({"thank you", "thanks for watching", "thank you for watching", "you", "bye",
                            "subscribe", "please subscribe", "thank you very much"})
NO_SPEECH_DROP = 0.6     # a segment more likely silence than speech...
LOW_LOGPROB = -1.0       # ...and not confidently read is dropped
# One reading per phrase, of a length that fits its audio. faster-whisper's default re-reads an
# unclear phrase at five higher "temperatures", each up to 448 tokens: on noise or a mumble that
# took 41-55 s (log, 11 Dec) and every phrase after it, wake phrases too, waited in line.
TOKENS_PER_S, TOKENS_EXTRA, TOKENS_MAX = 12, 16, 220   # fast Tagalog: about 8 tokens a second;
# the context prompt (up to 224 tokens) and the reading together must fit Whisper's 448
PICK_TOKENS = 20         # a fixed phrase is at most a few words


def token_budget(samples: int) -> int:
    """The most tokens a phrase of this many samples can need (twice a fast speaker's)."""
    return min(TOKENS_MAX, int(samples / SAMPLE_RATE * TOKENS_PER_S) + TOKENS_EXTRA)


def engine_wanted() -> bool:
    return os.environ.get(ENGINE_ENV, "whisper").strip().lower() != "windows"


def letters(text: str) -> str:
    return re.sub(r"[^a-z]", "", (text or "").lower())


def pcm_to_float(pcm: bytes):
    """16-bit little-endian mono PCM -> float32 samples in -1..1."""
    import numpy as np

    usable = len(pcm) - len(pcm) % 2
    return np.frombuffer(pcm[:usable], dtype="<i2").astype("float32") / 32768.0


def tidy(text: str) -> str:
    """Whisper's text as it will be typed: single spaces and no trailing ellipsis. Its sentence
    punctuation is kept (tested 10 Dec: without the full stop, sentences ran together, "later tonight
    Can you"); the longer pause with Whisper (recognizer.WHISPER_END_MS) keeps sentences whole."""
    text = " ".join((text or "").split())
    return re.sub(r"(?:\.\.\.|…)$", "", text).strip()


def confidence_of(segments: list) -> float:
    """Mean token probability of the kept segments (0 to 1)."""
    if not segments:
        return 0.0
    mean = sum(s.avg_logprob for s in segments) / len(segments)
    return max(0.0, min(1.0, math.exp(mean)))


WAKE_MATCH = 0.8      # how alike Whisper's words and a phrase must be (letters only)
CORRECT_MATCH = 0.9   # to replace a command Windows heard by another one, Whisper must be this close
DENOISE_ENV, DENOISE_DEFAULT = "VOICE_DENOISE", True   # gentle denoise before voice activity
# Automatic gain before Whisper reads dictation. Measured 11 Dec (TTS speech + synthetic noise,
# word error rate): no gain in clean, soft or fan noise, and a much worse one with a TV or people
# talking in the room (60% -> 93%: it raises their voices too). Off; the wake and careful-command
# check (pick) still levels its short clip, where a soft voice was the problem.
AGC_ENV, AGC_DEFAULT = "VOICE_AGC", False


def _switch(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().lower()
    return default if not value else value not in ("0", "off", "false", "no")


class WhisperDictation:
    """Loads the model on a background thread; ``transcribe`` reads one phrase."""

    def __init__(self, model: str | None = None, download_root: Path | str | None = None,
                 language: str | None = None, device: str | None = None,
                 loader: Callable[..., object] | None = None, clock: Callable[[], float] = time.monotonic,
                 spans: clean_audio.SpanFinder | None = None):
        self.model_name = model or os.environ.get(MODEL_ENV, DEFAULT_MODEL)
        self.download_root = str(download_root) if download_root else None
        self.language = (language or os.environ.get(LANGUAGE_ENV, "en")).strip().lower()
        self.device = (device or os.environ.get(DEVICE_ENV, "cpu")).strip().lower()
        self._loader = loader
        self._clock = clock
        self._model = None
        self._lock = threading.Lock()        # one phrase at a time
        self._loading: threading.Thread | None = None
        self.failed: str | None = None       # why it is not available (for the log), else None
        self._average_s = 0.0                # how long a phrase takes, measured
        self._spans = spans or clean_audio.silero_spans   # where someone speaks (voice activity)
        self.speaker = clean_audio.SpeakerGate()          # keeps the voice at the microphone
        self.noise = clean_audio.NoiseProfile()           # the room's noise, followed phrase by phrase
        self.denoise_on = _switch(DENOISE_ENV, DENOISE_DEFAULT)
        self.agc_on = _switch(AGC_ENV, AGC_DEFAULT)

    # ---- loading --------------------------------------------------------------------------

    @property
    def ready(self) -> bool:
        return self._model is not None

    def load_async(self) -> None:
        """Starts loading once; voice typing uses Windows' words until it is ready."""
        if self._model is not None or self.failed or (self._loading and self._loading.is_alive()):
            return
        self._loading = threading.Thread(target=self.load, name="irisclick-whisper-load", daemon=True)
        self._loading.start()

    def load(self) -> bool:
        if self._model is not None:
            return True
        started = self._clock()
        try:
            loader = self._loader or self._default_loader()
            for device, compute in self._devices():
                try:
                    model = loader(self.model_name, device=device, compute_type=compute,
                                   cpu_threads=CPU_THREADS, download_root=self.download_root)
                    self._warm_up(model)  # CUDA libraries load here: a missing one fails now, not mid-phrase
                except Exception as exc:  # noqa: BLE001 - try the next device
                    logger.warning("Whisper could not start on %s: %s", device, type(exc).__name__)
                    continue
                self._model = model
                logger.info("Whisper dictation ready (%s on %s) in %.1f s", self.model_name, device,
                            self._clock() - started)
                return True
            self.failed = "no device could run the model"
        except Exception as exc:  # noqa: BLE001 - not installed: Windows' recogniser types instead
            self.failed = type(exc).__name__
        logger.warning("Whisper dictation not available (%s): Windows speech recognition types instead",
                       self.failed)
        return False

    def _devices(self) -> list[tuple[str, str]]:
        cpu = ("cpu", "int8")
        if self.device == "cuda":
            return [("cuda", "float16"), cpu]
        if self.device == "auto":
            try:
                import ctranslate2

                if ctranslate2.get_cuda_device_count() > 0:
                    return [("cuda", "float16"), cpu]
            except Exception:  # noqa: BLE001
                pass
        return [cpu]

    @staticmethod
    def _default_loader():
        from faster_whisper import WhisperModel

        return WhisperModel

    @staticmethod
    def _warm_up(model) -> None:
        import numpy as np

        segments, _ = model.transcribe(np.zeros(SAMPLE_RATE // 2, dtype="float32"), language="en",
                                       beam_size=1, without_timestamps=True)
        list(segments)

    # ---- reading a phrase -----------------------------------------------------------------

    @property
    def expected_delay_s(self) -> float:
        """How much later a dictated phrase arrives than Windows' own words would (0 when not ready)."""
        if not self.ready:
            return 0.0
        return max(self._average_s * 1.5, 0.5)

    def transcribe(self, pcm: bytes, heard: str = "") -> tuple[str, float] | None:
        """(text, confidence) for one phrase; ("", 0) when Whisper heard no speech in it;
        None when it cannot read it (then Windows' words ``heard`` are typed)."""
        if self._model is None or not pcm:
            return None
        seconds = len(pcm) / 2 / SAMPLE_RATE
        if seconds < MIN_AUDIO_S or seconds > MAX_AUDIO_S:
            return None
        started = self._clock()
        try:
            with self._lock:
                text, confidence = self._read(pcm_to_float(pcm))
        except Exception:  # noqa: BLE001 - one bad phrase must never stop voice typing
            logger.exception("Whisper could not read a phrase")
            return None
        took = self._clock() - started
        self._average_s = took if not self._average_s else 0.7 * self._average_s + 0.3 * took
        if letters(text) and letters(text) in {letters(h) for h in HALLUCINATIONS}:
            if SequenceMatcher(None, letters(text), letters(heard)).ratio() < 0.6:
                text, confidence = "", 0.0  # noise read as a stock phrase
        logger.info("Whisper read a phrase (%d chars) in %.2f s", len(text), took)  # never the words
        return text, confidence

    def confirm(self, pcm: bytes, phrase: str, rivals=()) -> bool:
        """True if Whisper hears ``phrase`` and no rival fits better (see ``pick``)."""
        chosen = self.pick(pcm, (phrase, *rivals))
        return chosen is not None and letters(chosen) == letters(phrase)

    def pick(self, pcm: bytes, phrases, at_least: float = 0.0) -> str | None:
        """Which of ``phrases`` (one grammar's phrases) Whisper hears in this short audio, or None
        when it hears none of them closely. Measured 11 Dec: in fan and air-conditioner noise
        Windows took "voice command on" for "voice command off" (0.95) every time; Whisper read
        "voice command on" every time. The audio is brought to a normal level first (a soft voice
        Windows rated "too quiet"). Never prompted with a phrase, so it cannot be talked into one."""
        if self._model is None or not pcm:
            return None
        try:
            audio = clean_audio.high_pass(pcm_to_float(pcm))
            if self.denoise_on:
                audio = clean_audio.denoise(audio)  # this phrase's own noise only: the profile is kept
            audio = clean_audio.normalize(audio, self._spans(audio))
            with self._lock:
                segments, _ = self._model.transcribe(
                    audio, language="en", beam_size=1, without_timestamps=True, temperature=0.0,
                    max_new_tokens=PICK_TOKENS, condition_on_previous_text=False, vad_filter=False)
                said = letters("".join(s.text for s in segments))
        except Exception:  # noqa: BLE001 - not confirmed is the safe answer
            logger.warning("Could not check a phrase with Whisper", exc_info=True)
            return None
        if not said:
            return None

        def alike(candidate: str) -> float:
            return SequenceMatcher(None, said, letters(candidate)).ratio()
        best = max(dict.fromkeys(phrases), key=alike)
        return best if alike(best) >= max(at_least, WAKE_MATCH) else None

    def has_speech(self, pcm: bytes) -> bool:
        """True if a voice is in this audio (a command), not only noise. Needs no Whisper model."""
        if not pcm:
            return True
        return clean_audio.has_speech(pcm_to_float(pcm), self._spans)

    def remeasure(self) -> None:
        """Forgets how loud the user speaks (new room, microphone or user); it is learned again."""
        with self._lock:
            self.speaker.reset()
            self.noise.reset()

    def _read(self, audio) -> tuple[str, float]:
        audio = clean_audio.high_pass(audio)  # fan and air-conditioner rumble out, speech untouched
        if self.denoise_on:  # most of the steady room noise out, before voice activity is judged
            audio = clean_audio.denoise(audio, self.noise)
        speech, loudest = self.speaker.select(audio, self._spans(audio))
        if speech is None:  # noise, or only a voice far quieter than the user's: nothing typed
            logger.info("Phrase not read: %s", self.speaker.dropped)  # levels only, never words
            return "", 0.0
        if self.agc_on:  # the speech at one level, soft or loud speaker alike
            speech = clean_audio.normalize(speech, [(0, len(speech))])
        language = None if self.language == "auto" else self.language
        segments, info = self._run(speech, language)
        if self.language == "auto" and info.language not in ("en", "tl"):
            segments, info = self._run(speech, "en")  # only English or Tagalog are spoken to IrisClick
        kept = [s for s in segments if not (s.no_speech_prob > NO_SPEECH_DROP and s.avg_logprob < LOW_LOGPROB)]
        text, confidence = tidy("".join(s.text for s in kept)), confidence_of(kept)
        if letters(text) and confidence >= 0.5:
            self.speaker.learn(loudest)  # how loud this user speaks, for the next phrases
        return text, confidence

    def _run(self, audio, language):
        # Voice activity already ran (clean_audio): only the speaker's speech reaches the model.
        segments, info = self._model.transcribe(
            audio, language=language, beam_size=1, without_timestamps=True, temperature=0.0,
            max_new_tokens=token_budget(len(audio)), condition_on_previous_text=False,
            initial_prompt=CONTEXT_PROMPT, vad_filter=False)
        return list(segments), info


_shared: WhisperDictation | None = None
_shared_lock = threading.Lock()


def shared_dictation(download_root: Path | str) -> WhisperDictation | None:
    """The one Whisper model of this process (it is large), or None when switched off in .env."""
    global _shared
    if not engine_wanted():
        return None
    with _shared_lock:
        if _shared is None:
            _shared = WhisperDictation(download_root=download_root)
        return _shared
