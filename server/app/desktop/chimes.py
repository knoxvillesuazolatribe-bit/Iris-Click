"""Soft chimes for voice events, so a person need not look up at the control bar (PWD comfort).

    wake     two notes up       voice commands on
    sleep    two notes down     voice on standby
    typing   three notes up     dictation on
    done     one short note     a command worked
    invalid  two low notes      not understood

winsound cannot play from memory without blocking, so each tone is written once as a tiny WAV
file and played with SND_ASYNC: the tracker never waits for it. Short and quiet on purpose.
While a chime plays (and a moment after) ``playing()`` is True, and the voice controller ignores
what the microphone hears, so a chime is never taken for speech. Turned off in Settings.
"""

import io
import logging
import math
import struct
import time
import wave
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger("irisclick.chimes")

RATE = 22050
VOLUME = 0.16  # of full scale: soft
FADE_S = 0.012
# The voice controller ignores the microphone this long after a chime ends (s).
ECHO_S = 0.3
TONES: dict[str, list[tuple[float, float]]] = {  # (Hz, seconds) per note
    "wake": [(660.0, 0.07), (880.0, 0.10)],
    "sleep": [(880.0, 0.07), (660.0, 0.10)],
    "typing": [(784.0, 0.06), (988.0, 0.06), (1175.0, 0.09)],
    "done": [(1047.0, 0.09)],
    "invalid": [(392.0, 0.09), (330.0, 0.13)],
}


def tone_wav(notes: list[tuple[float, float]], rate: int = RATE, volume: float = VOLUME) -> bytes:
    """A mono 16-bit WAV of soft sine notes, each faded in and out (no clicks)."""
    frames = bytearray()
    fade = int(FADE_S * rate)
    for hz, seconds in notes:
        count = int(seconds * rate)
        for i in range(count):
            edge = min(1.0, i / fade, (count - 1 - i) / fade) if fade else 1.0
            sample = volume * max(edge, 0.0) * math.sin(2 * math.pi * hz * i / rate)
            frames += struct.pack("<h", int(sample * 32767))
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return out.getvalue()


def duration(kind: str) -> float:
    return sum(seconds for _, seconds in TONES.get(kind, []))


def _play_file(path: Path) -> None:
    import winsound
    winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)


class Chimes:
    def __init__(self, folder: Path, enabled: Callable[[], bool] = lambda: True,
                 player: Callable[[Path], None] = _play_file, clock: Callable[[], float] = time.monotonic):
        self._folder, self._enabled, self._player, self._clock = folder, enabled, player, clock
        self._until = float("-inf")
        self._files: dict[str, Path] = {}

    def play(self, kind: str) -> bool:
        """Plays ``kind`` unless chimes are off; never raises, never blocks. True if it played."""
        if kind not in TONES:
            return False
        try:
            if not self._enabled():
                return False
            self._player(self._file(kind))
        except Exception:  # noqa: BLE001 - a chime must never disturb tracking
            logger.warning("Chime %s could not play", kind, exc_info=True)
            return False
        self._until = self._clock() + duration(kind) + ECHO_S
        return True

    def playing(self) -> bool:
        return self._clock() < self._until

    def _file(self, kind: str) -> Path:
        if kind not in self._files:
            path = self._folder / f"chime_{kind}.wav"
            data = tone_wav(TONES[kind])
            if not path.exists() or path.read_bytes() != data:
                self._folder.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            self._files[kind] = path
        return self._files[kind]
