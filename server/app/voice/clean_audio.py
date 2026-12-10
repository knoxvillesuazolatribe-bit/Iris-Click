"""Cleans one phrase's audio before Whisper reads it, and checks that a command was spoken.

Windows Speech (SAPI) records the microphone and adapts to steady room noise itself; this runs
on the phrase audio it keeps (16 kHz mono), after the phrase ended, so the microphone path is
unchanged. Tested 10 Dec with synthetic noise: fan hum, air conditioner, keyboard clicks and
street noise at 10 and 5 dB SNR were already read correctly, but a quieter voice in the room
(chatter, a TV) was typed, and noise alone could pass as a command ("dictation off").

* ``high_pass``: removes rumble below 80 Hz (fans, air conditioners, desk bumps). Speech keeps
  everything above, so consonants ("hello", not "halo") are untouched.
* ``speech_spans``: Silero voice activity (bundled with faster-whisper) finds where someone speaks.
* ``SpeakerGate``: keeps the person at the microphone. Inside a phrase, speech much quieter than
  its loudest part is dropped (a distant voice in a pause); a phrase much quieter than this user
  usually speaks is dropped whole (a TV or a conversation across the room). It cannot separate a
  second person who speaks as loudly and as close to the microphone as the user.
* ``has_speech``: a command is acted on only if a voice is in its audio, not noise alone.
"""
from __future__ import annotations

import logging
import math
import os
import statistics
from collections import deque
from collections.abc import Callable

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000
HIGH_PASS_HZ = 80.0
HIGH_PASS_WIDTH_HZ = 30.0      # a soft edge (60-90 Hz), so the cut adds no ringing
GATE_ENV = "VOICE_SPEAKER_GATE_DB"
GATE_DB = 12.0                 # inside a phrase: a voice a quarter as loud as the speaker is not theirs
PHRASE_GATE_DB = 20.0          # a whole phrase is dropped only if a tenth as loud as the user usually is
LEARN_AFTER = 3                # phrases heard before a whole quiet phrase can be dropped
LEARN_PHRASES = 7              # the user's usual loudness: the median of their recent phrases
MIN_SPEECH_MS = 150            # shorter than this is a click or a bump, not a word
PRE_ROLL_S, POST_ROLL_S = 0.35, 0.45   # kept before and after each stretch of speech
SILENCE_DB = -90.0

Span = tuple[int, int]
SpanFinder = Callable[[object], list[Span]]


def level_db(samples) -> float:
    """Loudness (RMS) in dB below full scale; very quiet audio is SILENCE_DB."""
    import numpy as np

    if len(samples) == 0:
        return SILENCE_DB
    rms = float(np.sqrt(np.mean(np.square(samples, dtype="float64"))))
    return max(SILENCE_DB, 20.0 * math.log10(rms)) if rms > 0 else SILENCE_DB


def high_pass(samples, cutoff_hz: float = HIGH_PASS_HZ):
    """Removes low rumble (below ``cutoff_hz``), with a soft edge so speech is not coloured."""
    import numpy as np

    if len(samples) < 64:
        return samples
    spectrum = np.fft.rfft(samples)
    freqs = np.fft.rfftfreq(len(samples), 1.0 / SAMPLE_RATE)
    low = cutoff_hz - HIGH_PASS_WIDTH_HZ / 2
    ramp = np.clip((freqs - low) / HIGH_PASS_WIDTH_HZ, 0.0, 1.0)
    gain = 0.5 - 0.5 * np.cos(np.pi * ramp)  # 0 below the edge, 1 above it, smooth in between
    return np.fft.irfft(spectrum * gain, len(samples)).astype("float32")


def silero_spans(samples) -> list[Span]:
    """Where someone speaks (start, end in samples), by Silero voice activity detection, padded
    PRE_ROLL_S before and POST_ROLL_S after, so a soft first sound ("h" of "hello") and a soft
    ending are never cut. Silero judges how likely the audio is a human voice, not its loudness."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    options = VadOptions(min_speech_duration_ms=MIN_SPEECH_MS, min_silence_duration_ms=300,
                         speech_pad_ms=0)
    found = [(int(s["start"]), int(s["end"])) for s in get_speech_timestamps(samples, options)]
    return pad_spans(found, len(samples))


def pad_spans(spans: list[Span], length: int, pre_s: float = 0.0, post_s: float = 0.0) -> list[Span]:
    """Widens each span (PRE_ROLL_S / POST_ROLL_S by default) and joins the ones that then touch."""
    pre = int((pre_s or PRE_ROLL_S) * SAMPLE_RATE)
    post = int((post_s or POST_ROLL_S) * SAMPLE_RATE)
    merged: list[list[int]] = []
    for a, b in sorted(spans):
        a, b = max(0, a - pre), min(length, b + post)
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged]


# --- Gentle denoising -------------------------------------------------------------------------
FRAME, HOP = 512, 128          # 32 ms frames, 8 ms apart
QUIET_SHARE = 0.2              # the quietest fifth of a phrase's frames is taken as room noise


def _stft(samples):
    import numpy as np

    window = np.hanning(FRAME).astype("float32")
    padded = np.concatenate([np.zeros(FRAME, "float32"), samples.astype("float32"), np.zeros(FRAME, "float32")])
    count = 1 + (len(padded) - FRAME) // HOP
    idx = np.arange(FRAME)[None, :] + HOP * np.arange(count)[:, None]
    return np.fft.rfft(padded[idx] * window, axis=1), window, len(padded)


def _istft(spectrum, window, length: int, original: int):
    import numpy as np

    frames = np.fft.irfft(spectrum, FRAME, axis=1) * window
    out = np.zeros(length, "float64")
    norm = np.zeros(length, "float64")
    for i, frame in enumerate(frames):
        out[i * HOP:i * HOP + FRAME] += frame
        norm[i * HOP:i * HOP + FRAME] += window ** 2
    out /= np.maximum(norm, 1e-8)
    return out[FRAME:FRAME + original].astype("float32")


class NoiseProfile:
    """The room's noise spectrum, kept up to date phrase after phrase (a fan turned on is followed
    within a few phrases), from each phrase's quietest frames."""

    def __init__(self, rate: float = 0.3):
        self.rate = rate
        self.psd = None

    def reset(self) -> None:
        self.psd = None

    def update(self, psd):
        if self.psd is None or len(self.psd) != len(psd):
            self.psd = psd
        else:
            self.psd = (1 - self.rate) * self.psd + self.rate * psd
        return self.psd


def denoise(samples, profile: NoiseProfile | None = None, reduction: float = 0.8):
    """Removes most (``reduction``, 80%) of the steady room noise and none of the voice: a soft
    spectral gate, never a full cut, so the voice does not sound watery to the recogniser."""
    import numpy as np

    if len(samples) < FRAME * 2:
        return samples
    spectrum, window, length = _stft(samples)
    power = np.abs(spectrum) ** 2
    frame_power = power.sum(axis=1)
    quiet = frame_power <= np.quantile(frame_power, QUIET_SHARE)
    noise = power[quiet].mean(axis=0) if quiet.any() else power.min(axis=0)
    if profile is not None:
        noise = profile.update(noise)
    gain = np.clip(1.0 - 1.5 * noise[None, :] / np.maximum(power, 1e-12), 0.0, 1.0)
    # smoothing over neighbouring frames and frequencies: no "musical" chirps
    kernel = np.ones(3) / 3
    gain = np.apply_along_axis(lambda g: np.convolve(g, kernel, mode="same"), 0, gain)
    gain = np.apply_along_axis(lambda g: np.convolve(g, kernel, mode="same"), 1, gain)
    floor = 1.0 - reduction
    return _istft(spectrum * (floor + (1.0 - floor) * gain), window, length, len(samples))


# --- Automatic gain ---------------------------------------------------------------------------
AGC_TARGET_DB = -16.0          # speech level given to the recogniser (between -18 and -14 dBFS)
AGC_MAX_GAIN_DB = 30.0         # a whisper is raised at most this much (noise would come up too)
LIMIT = 0.89                   # -1 dBFS: peaks above are softly limited, never clipped


def normalize(samples, spans: list[Span]):
    """Brings the speech to AGC_TARGET_DB, so a soft and a loud speaker are read alike."""
    import numpy as np

    speech = np.concatenate([samples[a:b] for a, b in spans]) if spans else samples
    level = level_db(speech)
    if level <= SILENCE_DB:
        return samples
    gain = 10 ** (min(AGC_TARGET_DB - level, AGC_MAX_GAIN_DB) / 20)
    out = samples * gain
    over = np.abs(out) > LIMIT * 0.7
    if over.any():  # soft knee from -4 dBFS: peaks bend towards LIMIT instead of clipping
        knee = LIMIT * 0.7
        out = out.copy()
        out[over] = np.sign(out[over]) * (knee + (LIMIT - knee) * np.tanh((np.abs(out[over]) - knee) / (LIMIT - knee)))
    return out.astype("float32")


def gate_db() -> float:
    """How much quieter than the speaker a voice is dropped (dB); 0 switches the gate off."""
    try:
        value = float(os.environ.get(GATE_ENV, GATE_DB))
    except ValueError:
        return GATE_DB
    return max(0.0, value) if value == value else GATE_DB


class SpeakerGate:
    """Keeps the person at the microphone and drops quieter voices; learns how loud they speak."""

    def __init__(self, margin_db: float | None = None, phrase_margin_db: float = PHRASE_GATE_DB):
        self.margin_db = gate_db() if margin_db is None else margin_db
        # Tested 10 Dec: a 12 dB whole-phrase rule dropped the user's own reading (farther from the
        # microphone than before). Losing the user's words is worse than typing a TV line: 20 dB.
        self.phrase_margin_db = max(phrase_margin_db, self.margin_db)
        self._recent: deque[float] = deque(maxlen=LEARN_PHRASES)
        self.dropped = ""   # why the last phrase was dropped, for the log (numbers only)

    @property
    def heard(self) -> int:
        return len(self._recent)

    @property
    def usual_db(self) -> float | None:
        """This user's usual loudness (median of recent phrases), once learned."""
        return statistics.median(self._recent) if self._recent else None

    def reset(self) -> None:
        """Forgets the speaker's loudness (a new room, another microphone, another user)."""
        self._recent.clear()

    def learn(self, loudest_db: float) -> None:
        """A phrase was read as words: its loudest speech is how this user speaks."""
        if loudest_db > SILENCE_DB:
            self._recent.append(loudest_db)

    def select(self, samples, spans: list[Span]) -> tuple[object | None, float]:
        """(the speaker's speech only, its loudest level) or (None, level) when nothing is theirs."""
        import numpy as np

        self.dropped = ""
        if not spans:
            self.dropped = "no voice found"
            return None, SILENCE_DB
        levels = [level_db(samples[a:b]) for a, b in spans]
        loudest = max(levels)
        if not self.margin_db:
            return samples, loudest
        usual = self.usual_db
        if usual is not None and self.heard >= LEARN_AFTER and loudest < usual - self.phrase_margin_db:
            self.dropped = f"voice {loudest:.0f} dB, user usually {usual:.0f} dB"
            return None, loudest  # the whole phrase is a distant voice
        kept = [(a, b) for (a, b), db in zip(spans, levels) if db >= loudest - self.margin_db]
        gap = np.zeros(SAMPLE_RATE // 10, dtype="float32")  # 0.1 s between kept parts
        parts: list = []
        for a, b in kept:
            parts += [samples[a:b], gap]
        return np.concatenate(parts[:-1]).astype("float32"), loudest


def has_speech(samples, spans: SpanFinder = silero_spans) -> bool:
    """True if someone speaks in the audio (not only noise). True as well if it cannot be checked:
    a command is never lost because the check failed."""
    try:
        return bool(spans(high_pass(samples)))
    except Exception:  # noqa: BLE001 - the check is a guard, not a requirement
        logger.warning("Voice activity check failed: the command is kept", exc_info=True)
        return True
