"""Noisy rooms: the speaker's voice is kept, background noise and distant voices are not.

Real Silero voice activity (bundled with faster-whisper) runs on a real speech clip
(fixtures/speech_hello.wav, Windows text-to-speech) mixed with synthetic room noise made here:
fan hum (60 Hz and harmonics + rumble), air conditioner (pink noise), keyboard clicks and street
noise. No Whisper model is loaded.
"""
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from app.voice import clean_audio, commands as cmd
from app.voice.clean_audio import SpeakerGate, has_speech, high_pass, level_db, silero_spans
from app.voice.recognizer import CMD_GRAMMAR, Heard, Recognizer
from app.voice.room_noise import RoomNoise, phrase_levels
from app.voice.whisper_stt import WhisperDictation

pytest.importorskip("faster_whisper")

SR = 16000
FIXTURE = Path(__file__).parent / "fixtures" / "speech_hello.wav"
RNG = np.random.default_rng(10)


def speech() -> np.ndarray:
    with wave.open(str(FIXTURE)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), "<i2").astype("float32") / 32768


def rms(x) -> float:
    return float(np.sqrt(np.mean(np.square(x, dtype="float64"))))


def colored(n, power):
    freqs = np.fft.rfftfreq(n, 1 / SR)
    spectrum = RNG.normal(size=freqs.size) + 1j * RNG.normal(size=freqs.size)
    spectrum[1:] /= freqs[1:] ** (power / 2)
    spectrum[0] = 0
    x = np.fft.irfft(spectrum, n)
    return (x / rms(x)).astype("float32")


def fan(n):
    t = np.arange(n) / SR
    hum = sum(np.sin(2 * np.pi * 60 * k * t) / k for k in (1, 2, 3, 4))
    return (0.7 * hum / rms(hum) + 0.7 * colored(n, 2.0)).astype("float32")


def aircon(n):
    return colored(n, 1.0)


def keyboard(n):
    x = colored(n, 0.0) * 0.02
    for i in RNG.integers(0, n - 400, n // 2500):
        x[i:i + 300] += RNG.normal(size=300) * np.exp(-np.arange(300) / 40) * 3
    return (x / rms(x)).astype("float32")


def street(n):
    x = colored(n, 2.0)
    for i in RNG.integers(0, n - SR, 2):
        x[i:i + SR // 2] += colored(SR // 2, 1.0) * 2.5 * np.hanning(SR // 2)
    return (x / rms(x)).astype("float32")


NOISES = {"fan": fan, "aircon": aircon, "keyboard": keyboard, "street": street}


def at_snr(noise, reference, snr_db):
    """``noise`` scaled to ``snr_db`` below the loudness of ``reference``."""
    return noise * rms(reference) / (10 ** (snr_db / 20))


def with_pauses(voice, seconds=1.0):
    pad = np.zeros(int(seconds * SR), dtype="float32")
    return np.concatenate([pad, voice, pad])


def pcm(samples) -> bytes:
    return (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()


# ---- noise alone is never speech, a command or typed text ------------------------------------

@pytest.mark.parametrize("name", NOISES)
def test_room_noise_alone_is_not_a_voice(name):
    noise = at_snr(NOISES[name](6 * SR), speech(), 10)  # as loud as a voice 10 dB above it
    assert has_speech(noise) is False


@pytest.mark.parametrize("name", NOISES)
def test_speech_in_room_noise_is_still_a_voice(name):
    voice = with_pauses(speech())
    noisy = voice + at_snr(NOISES[name](voice.size), speech(), 5)  # noise almost as loud as the voice
    assert has_speech(noisy) is True


def test_noise_alone_is_never_sent_to_whisper():
    model = SimpleNamespace(calls=0)

    def transcribe(audio, **_):
        model.calls += 1
        return iter([SimpleNamespace(text=" Thank you.", avg_logprob=-0.2, no_speech_prob=0.1)]), \
            SimpleNamespace(language="en")

    model.transcribe = transcribe
    engine = WhisperDictation(loader=lambda *a, **k: model)
    assert engine.load()
    warmed = model.calls
    text, _ = engine.transcribe(pcm(at_snr(fan(3 * SR), speech(), 10)))
    assert text == "" and model.calls == warmed  # Whisper never saw it: nothing to invent


# ---- the high-pass filter ----------------------------------------------------------------------

def test_high_pass_removes_fan_hum_and_keeps_the_voice_band():
    t = np.arange(SR) / SR
    hum = np.sin(2 * np.pi * 50 * t).astype("float32")
    consonant = np.sin(2 * np.pi * 3000 * t).astype("float32")  # where "h" and "s" live
    assert rms(high_pass(hum)) < 0.02 * rms(hum)
    assert rms(high_pass(consonant)) == pytest.approx(rms(consonant), rel=0.01)
    voice = speech()
    assert level_db(high_pass(voice)) == pytest.approx(level_db(voice), abs=1.0)  # speech unchanged


# ---- the speaker gate: the voice at the microphone, not the room's other voices -------------

def test_a_quieter_voice_in_a_pause_is_dropped_and_the_speaker_kept():
    voice = speech()
    distant = voice * 10 ** (-20 / 20)  # the same words, 20 dB quieter: across the room
    gap = np.zeros(SR, dtype="float32")
    phrase = np.concatenate([distant, gap, voice, gap])
    kept, loudest = SpeakerGate(margin_db=12).select(phrase, silero_spans(phrase))
    assert kept is not None
    assert kept.size < 0.7 * phrase.size  # the distant part is gone...
    assert rms(kept) > 0.8 * rms(voice)   # ...and what is left is the speaker
    assert loudest == pytest.approx(level_db(voice), abs=3)


def test_a_phrase_from_across_the_room_is_dropped_once_the_user_is_known():
    gate = SpeakerGate(margin_db=12)
    for _ in range(clean_audio.LEARN_AFTER):
        gate.learn(-20.0)  # this user speaks at about -20 dB
    chatter = speech() * 10 ** (-20 / 20)
    chatter = chatter * 10 ** ((-45 - level_db(chatter)) / 20)  # a TV at -45 dB, 25 dB below the user
    kept, _ = gate.select(chatter, silero_spans(chatter))
    assert kept is None and "user usually -20 dB" in gate.dropped
    voice = speech() * 10 ** ((-22 - level_db(speech())) / 20)  # the user, a little softer: kept
    assert gate.select(voice, silero_spans(voice))[0] is not None


def test_the_user_reading_farther_from_the_microphone_is_not_dropped():
    # Tested 10 Dec: the user read a long text from the screen, quieter than their earlier phrases,
    # and a 12 dB whole-phrase rule dropped all of it. 15 dB softer is still the user.
    gate = SpeakerGate(margin_db=12)
    for _ in range(5):
        gate.learn(-20.0)
    softer = speech() * 10 ** ((-35 - level_db(speech())) / 20)
    kept, _ = gate.select(softer, silero_spans(softer))
    assert kept is not None and gate.dropped == ""


def test_the_usual_level_is_the_median_so_one_loud_phrase_does_not_shift_it():
    gate = SpeakerGate(margin_db=12)
    for db in (-20, -20, -20, 0, -20):
        gate.learn(db)
    assert gate.usual_db == -20


def test_a_new_user_is_not_judged_before_they_are_known():
    quiet = speech() * 0.01
    assert SpeakerGate(margin_db=12).select(quiet, silero_spans(quiet))[0] is not None


def test_check_microphone_forgets_the_learned_voice():
    gate = SpeakerGate(margin_db=12)
    for _ in range(5):
        gate.learn(-15.0)
    gate.reset()
    assert gate.usual_db is None and gate.heard == 0


def test_the_gate_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("VOICE_SPEAKER_GATE_DB", "0")
    gate = SpeakerGate()
    phrase = np.concatenate([speech() * 0.05, np.zeros(SR, "float32"), speech()])
    kept, _ = gate.select(phrase, silero_spans(phrase))
    assert kept.size == phrase.size


def test_a_failing_voice_check_keeps_the_command():
    def broken(_):
        raise RuntimeError("onnx missing")

    assert has_speech(speech(), broken) is True


# ---- commands: noise that matched one is dropped ---------------------------------------------

class Dictation:
    def __init__(self, speech_found):
        self.speech_found = speech_found
        self.remeasured = 0

    def has_speech(self, pcm):
        return self.speech_found

    def remeasure(self):
        self.remeasured += 1

    def load_async(self):
        pass

    def transcribe(self, pcm, heard=""):
        return ("words", 0.9)


def command_result(text):
    info = SimpleNamespace(GetText=lambda *a: text, Rule=SimpleNamespace(Confidence=0), GrammarId=CMD_GRAMMAR)
    audio = pcm(speech())
    return SimpleNamespace(PhraseInfo=info, Audio=lambda *a: SimpleNamespace(GetData=lambda: audio))


def deliver(speech_found, text="dictation off"):
    heard: list[Heard] = []
    recognizer = Recognizer(heard.append, dictation=Dictation(speech_found))
    recognizer.set_typing(True)
    recognizer._deliver(command_result(text))
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not heard and recognizer._out is not None \
            and not recognizer._out.empty():
        time.sleep(0.01)
    time.sleep(0.1)
    return heard, recognizer


def test_dictation_off_heard_in_air_conditioner_noise_does_not_stop_typing():
    heard, _ = deliver(speech_found=False)
    assert heard == []  # measured 10 Dec: SAPI heard "dictation off" (0.6) in AC noise


def test_a_spoken_command_is_kept():
    heard, recognizer = deliver(speech_found=True)
    assert [h.text for h in heard] == ["dictation off"]
    assert recognizer.room.version == 1  # its audio also measured the room


def test_check_microphone_is_a_command():
    for said in ("check microphone", "test the microphone", "recalibrate mic"):
        result = cmd.classify(said, 0.9, False)
        assert result.kind == cmd.ACTION and result.action == cmd.CHECK_MIC
    assert "check microphone" in cmd.command_phrases(set())


def test_check_microphone_also_works_while_dictating():
    result = cmd.classify("check microphone", 0.9, True)
    assert result.kind == cmd.ACTION and result.action == cmd.CHECK_MIC
    assert "check microphone" in cmd.typing_phrases()


def test_recognizer_check_forgets_room_and_voice():
    dictation = Dictation(True)
    recognizer = Recognizer(lambda h: None, dictation=dictation)
    recognizer.room.observe(speech())
    recognizer.remeasure()
    assert not recognizer.room.measured and dictation.remeasured == 1


# ---- the room-noise meter ----------------------------------------------------------------------

def test_quiet_room_is_not_noisy():
    room = RoomNoise(min_snr=15)
    voice = with_pauses(speech(), 0.5)
    room.observe(voice + at_snr(aircon(voice.size), speech(), 35))
    assert room.measured and not room.noisy
    assert "low" in room.describe()


@pytest.mark.parametrize("name", ["fan", "aircon"])
def test_loud_steady_noise_is_reported(name):
    room = RoomNoise(min_snr=15)
    voice = with_pauses(speech(), 0.5)
    room.observe(voice + at_snr(NOISES[name](voice.size), speech(), 5))
    assert room.noisy
    assert room.describe().startswith("High room noise")


def test_clicks_that_leave_quiet_gaps_are_not_a_noisy_room():
    # Keyboard clicks come and go: the room between them stays quiet and the voice is clear
    # (read correctly in the 10 Dec audit), so the bar does not nag.
    room = RoomNoise(min_snr=15)
    voice = with_pauses(speech(), 0.5)
    room.observe(voice + at_snr(keyboard(voice.size), speech(), 0))
    assert not room.noisy


def test_the_meter_compares_voice_and_room_not_microphone_volume():
    voice = with_pauses(speech(), 0.5)
    mixed = voice + at_snr(fan(voice.size), speech(), 25)
    loud, soft = RoomNoise(min_snr=15), RoomNoise(min_snr=15)
    loud.observe(mixed)
    soft.observe(mixed * 0.05)  # the same room through a quiet microphone
    assert loud.snr_db == pytest.approx(soft.snr_db, abs=0.5)


def test_too_short_audio_is_not_measured():
    assert phrase_levels(np.zeros(100, "float32")) is None


def test_old_measurements_expire():
    now = {"t": 0.0}
    room = RoomNoise(clock=lambda: now["t"], min_snr=15)
    voice = with_pauses(speech(), 0.5)
    room.observe(voice + at_snr(fan(voice.size), speech(), 5))
    assert room.noisy
    now["t"] = 1000.0
    assert not room.measured and not room.noisy


# ---- the controller: warning and "Check microphone" ---------------------------------------------

class FakeRecognizer:
    dictation_delay_s = 0.0

    def __init__(self):
        self.room = RoomNoise(min_snr=15)
        self.remeasured = 0
        self.typing = False

    def remeasure(self):
        self.remeasured += 1
        self.room.reset()

    def set_typing(self, typing):
        self.typing = typing

    def __getattr__(self, name):  # start, stop, set_phrases... are not needed here
        return lambda *a, **k: None


def controller_with(recognizer, clock):
    from app.voice.controller import VoiceController

    told: list[str] = []
    controller = VoiceController(feedback=lambda text, ok=None: told.append(text),
                                 recognizer_factory=lambda heard, error: recognizer, clock=lambda: clock["t"])
    controller.muted = False
    return controller, told


def noisy_phrase():
    voice = with_pauses(speech(), 0.5)
    return voice + at_snr(fan(voice.size), speech(), 5)


def test_high_room_noise_is_warned_once_a_minute():
    clock = {"t": 100.0}
    recognizer = FakeRecognizer()
    controller, told = controller_with(recognizer, clock)
    for _ in range(3):
        recognizer.room.observe(noisy_phrase())
        controller._room_noise()
    assert sum("High room noise" in t for t in told) == 1
    clock["t"] += 61
    recognizer.room.observe(noisy_phrase())
    controller._room_noise()
    assert sum("High room noise" in t for t in told) == 2


def test_check_microphone_measures_again_and_reports():
    clock = {"t": 100.0}
    recognizer = FakeRecognizer()
    controller, told = controller_with(recognizer, clock)
    controller.check_mic()
    assert recognizer.remeasured == 1 and "Testing one two three" in told[-1]
    voice = with_pauses(speech(), 0.5)
    recognizer.room.observe(voice + at_snr(aircon(voice.size), speech(), 35))
    controller._room_noise()
    assert "Room noise is low" in told[-1]


def test_check_microphone_with_the_mic_off_asks_to_turn_it_on():
    clock = {"t": 0.0}
    recognizer = FakeRecognizer()
    controller, told = controller_with(recognizer, clock)
    controller.muted = True
    controller.check_mic()
    assert recognizer.remeasured == 0 and "Turn the Mic on" in told[-1]
