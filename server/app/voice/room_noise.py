"""How noisy the room is, from the audio of the phrases the user speaks (nothing else is recorded).

Each phrase's audio (kept by Windows Speech for Whisper) has quiet moments: just before the first
word, between words, and the pause that ends it. The level of those quiet moments is the room;
the loudest moments are the voice. Their distance (dB) is what matters: a fan, air conditioner or
street close to the microphone brings the room up toward the voice, and below MIN_SNR_DB the
control bar says "High room noise: speak closer to the microphone". It compares the voice with
the room, so it works the same with a loud or a quiet microphone.

SAPI's own AudioLevel events would measure between phrases too, but this engine never sends them
(tested 10 Dec, file and live microphone). "Check microphone" forgets what was measured; the next
phrase measures the room again.
"""
from __future__ import annotations

import math
import os
import time
from collections import deque
from collections.abc import Callable

SAMPLE_RATE = 16000
FRAME_S = 0.02            # 20 ms frames
ROOM_PERCENTILE = 0.15    # the quiet moments of a phrase: the room
VOICE_PERCENTILE = 0.95   # the loudest moments: the voice
KEEP_PHRASES = 3          # the room is judged on the last few phrases...
KEEP_S = 120.0            # ...spoken in the last two minutes
SNR_ENV = "VOICE_MIN_SNR_DB"
MIN_SNR_DB = 15.0         # voice less than 15 dB above the room: "High room noise"
SILENCE_DB = -90.0


def min_snr_db() -> float:
    try:
        value = float(os.environ.get(SNR_ENV, MIN_SNR_DB))
    except ValueError:
        return MIN_SNR_DB
    return min(max(value, 3.0), 40.0) if value == value else MIN_SNR_DB


def phrase_levels(samples) -> tuple[float, float] | None:
    """(room dB, voice dB) of one phrase, or None if it is too short to tell."""
    import numpy as np

    frame = int(FRAME_S * SAMPLE_RATE)
    count = len(samples) // frame
    if count < 10:
        return None
    frames = np.asarray(samples[: count * frame], dtype="float64").reshape(count, frame)
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    db = np.where(rms > 0, 20.0 * np.log10(np.maximum(rms, 1e-12)), SILENCE_DB)
    db = np.maximum(db, SILENCE_DB)
    return float(np.quantile(db, ROOM_PERCENTILE)), float(np.quantile(db, VOICE_PERCENTILE))


class RoomNoise:
    def __init__(self, clock: Callable[[], float] = time.monotonic, min_snr: float | None = None):
        self._clock = clock
        self.min_snr = min_snr_db() if min_snr is None else min_snr
        self._phrases: deque[tuple[float, float, float]] = deque(maxlen=KEEP_PHRASES)  # (time, room, voice)
        self.version = 0  # goes up with every measured phrase (the controller reports new results)

    def observe(self, samples) -> None:
        """One phrase's audio (float samples, 16 kHz mono)."""
        levels = phrase_levels(samples)
        if levels is None:
            return
        self._phrases.append((self._clock(), *levels))
        self.version += 1

    def reset(self) -> None:
        self._phrases.clear()

    def _recent(self) -> list[tuple[float, float, float]]:
        now = self._clock()
        return [p for p in self._phrases if now - p[0] <= KEEP_S]

    @property
    def measured(self) -> bool:
        return bool(self._recent())

    @property
    def snr_db(self) -> float | None:
        """How far the voice is above the room (dB), over the last phrases; None before any."""
        recent = self._recent()
        if not recent:
            return None
        gaps = sorted(voice - room for _, room, voice in recent)
        return gaps[len(gaps) // 2]

    @property
    def noisy(self) -> bool:
        snr = self.snr_db
        return snr is not None and snr < self.min_snr

    def describe(self) -> str:
        snr = self.snr_db
        if snr is None:
            return "Say something to measure the room"
        if snr < self.min_snr:
            return "High room noise: speak closer to the microphone"
        return f"Room noise is low: your voice is clear ({math.floor(snr)} dB above the room)"
