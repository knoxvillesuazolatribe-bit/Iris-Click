"""Accurate dictation: Whisper re-reads dictated phrases (whisper_stt) with Windows' words as fallback.

No real model is loaded here: a fake model stands in, so these tests run anywhere (CI included).
"""

import threading
import time
from types import SimpleNamespace

import pytest

from app.voice import whisper_stt
from app.voice.recognizer import CMD_GRAMMAR, DICTATION_GRAMMAR, Heard, Recognizer
from app.voice.whisper_stt import WhisperDictation, shared_dictation, tidy

ONE_SECOND = b"\x10\x00" * 16000  # 1 s of 16 kHz 16-bit mono audio


def segment(text, logprob=-0.2, no_speech=0.01):
    return SimpleNamespace(text=text, avg_logprob=logprob, no_speech_prob=no_speech)


class FakeModel:
    def __init__(self, segments=None, language="en", fail=False):
        self.segments = segments if segments is not None else [segment(" Hello, how are you?")]
        self.language, self.fail = language, fail
        self.calls = []

    def transcribe(self, audio, **options):
        self.calls.append(options)
        if self.fail:
            raise RuntimeError("model broke")
        if len(audio) == 8000:  # the warm-up
            return iter([]), SimpleNamespace(language="en")
        return iter(self.segments), SimpleNamespace(language=self.language)


def all_speech(audio):
    """Voice activity stand-in: the whole phrase is speech (real Silero is tested in test_voice_noise)."""
    return [(0, len(audio))]


def ready(model=None, **kw) -> WhisperDictation:
    model = model or FakeModel()
    kw.setdefault("spans", all_speech)
    engine = WhisperDictation(loader=lambda *a, **k: model, **kw)
    assert engine.load()
    return engine


# ---- the adapter ----------------------------------------------------------------------------

def test_hello_is_read_as_hello_with_punctuation():
    text, confidence = ready().transcribe(ONE_SECOND, heard="halo how are you")
    assert text == "Hello, how are you?"
    assert 0.8 < confidence <= 1.0


def test_context_prompt_and_voice_detection_are_used():
    model = FakeModel()
    ready(model).transcribe(ONE_SECOND)
    options = model.calls[-1]
    assert "Hello" in options["initial_prompt"] and "Kumusta" in options["initial_prompt"]
    # Voice activity ran before (clean_audio), so the model's own filter is not run twice.
    assert options["vad_filter"] is False and options["language"] == "en"


def test_one_bounded_reading_per_phrase():
    """No re-reading at higher temperatures and no endless text: 41-55 s on noise (11 Dec log)."""
    model = FakeModel()
    engine = ready(model)
    engine.transcribe(ONE_SECOND)
    options = model.calls[-1]
    assert options["temperature"] == 0.0
    assert options["max_new_tokens"] == whisper_stt.token_budget(16000) == 28
    model.segments = [segment(" voice command on")]
    engine.pick(ONE_SECOND, ("voice command on", "voice command off"))
    assert model.calls[-1]["temperature"] == 0.0
    assert model.calls[-1]["max_new_tokens"] == whisper_stt.PICK_TOKENS


def test_token_budget_fits_whisper_with_the_prompt():
    # Whisper's 448 tokens hold the context prompt (up to 224) and the reading.
    assert whisper_stt.token_budget(30 * 16000) == whisper_stt.TOKENS_MAX <= 448 - 224
    assert whisper_stt.token_budget(0) == whisper_stt.TOKENS_EXTRA


def test_not_ready_or_odd_audio_means_windows_words():
    engine = WhisperDictation(loader=lambda *a, **k: FakeModel())
    assert engine.transcribe(ONE_SECOND) is None  # not loaded yet
    engine.load()
    assert engine.transcribe(b"") is None
    assert engine.transcribe(b"\x00\x00" * 1000) is None  # a click, not a word


def test_a_failing_phrase_falls_back_instead_of_stopping():
    engine = ready()
    engine._model = FakeModel(fail=True)
    assert engine.transcribe(ONE_SECOND) is None


def test_no_speech_is_empty_not_invented():
    quiet = FakeModel([segment(" Thank you.", logprob=-1.5, no_speech=0.9)])
    assert ready(quiet).transcribe(ONE_SECOND, heard="the") == ("", 0.0)


def test_stock_phrase_on_noise_is_dropped_but_a_real_thank_you_is_kept():
    stock = FakeModel([segment(" Thank you.")])
    assert ready(stock).transcribe(ONE_SECOND, heard="hmm")[0] == ""
    assert ready(stock).transcribe(ONE_SECOND, heard="thank you")[0] == "Thank you."


def test_auto_language_keeps_english_or_tagalog_only():
    model = FakeModel(language="id")  # "halo" sounds Indonesian: read it again as English
    ready(model, language="auto").transcribe(ONE_SECOND)
    assert [c["language"] for c in model.calls[1:]] == [None, "en"]


def test_missing_package_or_model_means_windows_words(monkeypatch):
    def broken(*a, **k):
        raise ImportError("faster_whisper")

    engine = WhisperDictation(loader=broken)
    assert engine.load() is False and engine.failed
    assert engine.transcribe(ONE_SECOND) is None and engine.expected_delay_s == 0.0


def test_gpu_without_its_libraries_falls_back_to_the_processor():
    devices = []

    def loader(name, device, **k):
        devices.append(device)
        return FakeModel(fail=device == "cuda")

    engine = WhisperDictation(loader=loader, device="cuda")
    assert engine.load() and devices == ["cuda", "cpu"]


def test_expected_delay_follows_measured_speed():
    clock = {"t": 0.0}

    class Slow(FakeModel):
        def transcribe(self, audio, **options):
            clock["t"] += 2.0
            return super().transcribe(audio, **options)

    engine = WhisperDictation(loader=lambda *a, **k: Slow(), clock=lambda: clock["t"], spans=all_speech)
    engine.load()
    engine.transcribe(ONE_SECOND)
    assert engine.expected_delay_s == pytest.approx(3.0)


@pytest.mark.parametrize(("raw", "typed"), [
    ("  Hello,   how are you...", "Hello, how are you"),
    ("I will call you later tonight.", "I will call you later tonight."),  # sentences stay apart
    ("Hello, how are you?", "Hello, how are you?"),
    ("Wow!", "Wow!"),
])
def test_tidy(raw, typed):
    assert tidy(raw) == typed


def test_names_and_tagalog_phrases_are_in_the_context():
    from app.voice.whisper_stt import CONTEXT_PROMPT

    for word in ("Bluewyn", "Magandang araw", "Okay lang ba", "gutom"):
        assert word in CONTEXT_PROMPT


def test_whisper_waits_a_little_longer_for_the_end_of_a_sentence(monkeypatch):
    from app.voice import recognizer as rec

    monkeypatch.delenv("VOICE_PAUSE_MS", raising=False)
    assert rec.dictation_pause_ms(whisper=True) == rec.WHISPER_END_MS == 600
    assert rec.dictation_pause_ms() == rec.DICTATION_END_MS == 300  # Windows words only
    assert rec.dictation_pause_ms(patient=True, whisper=True) == rec.PATIENT_END_MS
    monkeypatch.setenv("VOICE_PAUSE_MS", "450")
    assert rec.dictation_pause_ms(whisper=True) == 450  # .env still decides


def test_windows_only_setting(monkeypatch, tmp_path):
    monkeypatch.setenv("VOICE_DICTATION", "windows")
    assert shared_dictation(tmp_path) is None


# ---- the recogniser -------------------------------------------------------------------------

class FakeDictation:
    expected_delay_s = 2.0

    def __init__(self, reply=("Hello, how are you?", 0.9), delay=0.0):
        self.reply, self.delay, self.read = reply, delay, []

    def load_async(self):
        pass

    def transcribe(self, pcm, heard=""):
        time.sleep(self.delay)
        self.read.append(heard)
        return self.reply

    speech = True  # has_speech: a voice is in a command's audio

    def has_speech(self, pcm):
        return self.speech

    def remeasure(self):
        pass


def collect(recognizer_dictation):
    heard, done = [], threading.Event()

    def on_heard(h):
        heard.append(h)
        if len(heard) >= collect.expected:
            done.set()

    return heard, done, Recognizer(on_heard, dictation=recognizer_dictation)


def result(text, grammar, audio=ONE_SECOND):
    info = SimpleNamespace(GetText=lambda *a: text, Rule=SimpleNamespace(Confidence=0, EngineConfidence=0.4),
                           GrammarId=grammar)
    return SimpleNamespace(PhraseInfo=info, Audio=lambda *a: SimpleNamespace(GetData=lambda: audio))


def test_dictated_phrase_is_typed_as_whisper_read_it():
    collect.expected = 1
    dictation = FakeDictation()
    heard, done, recognizer = collect(dictation)
    recognizer.set_typing(True)
    recognizer._deliver(result("halo how are you", DICTATION_GRAMMAR))
    assert done.wait(2)
    assert heard[0].text == "Hello, how are you?" and heard[0].from_commands is False
    assert dictation.read == ["halo how are you"]


def test_send_after_a_sentence_still_comes_after_it():
    collect.expected = 2
    heard, done, recognizer = collect(FakeDictation(delay=0.3))
    recognizer.set_typing(True)
    recognizer._deliver(result("halo how are you", DICTATION_GRAMMAR))
    recognizer._deliver(result("send", CMD_GRAMMAR))  # heard while the sentence is being read
    assert done.wait(3)
    assert [h.text for h in heard] == ["Hello, how are you?", "send"]


def test_commands_are_never_reread():
    collect.expected = 1
    dictation = FakeDictation()
    heard, done, recognizer = collect(dictation)
    recognizer.set_typing(True)
    recognizer._deliver(result("next field", CMD_GRAMMAR))
    assert done.wait(2)
    assert heard[0].text == "next field" and dictation.read == []  # only checked for a voice


def test_whisper_unavailable_types_windows_words():
    collect.expected = 1
    heard, done, recognizer = collect(FakeDictation(reply=None))
    recognizer.set_typing(True)
    recognizer._deliver(result("hello there", DICTATION_GRAMMAR))
    assert done.wait(2)
    assert heard[0].text == "hello there"


def test_noise_is_shown_as_not_recognised_never_typed():
    collect.expected = 1
    heard, done, recognizer = collect(FakeDictation(reply=("", 0.0)))
    recognizer.set_typing(True)
    recognizer._deliver(result("the", DICTATION_GRAMMAR))
    assert done.wait(2)
    assert heard[0] == Heard("", 0.0, False)


def test_unsure_dictation_is_also_reread():
    collect.expected = 1
    heard, done, recognizer = collect(FakeDictation(reply=("Salamat po.", 0.8)))
    recognizer.set_typing(True)
    recognizer._deliver_unsure(result("salami poe", DICTATION_GRAMMAR))
    assert done.wait(2)
    assert heard[0].text == "Salamat po."


def test_without_whisper_results_arrive_at_once():
    heard = []
    recognizer = Recognizer(heard.append)
    recognizer.set_typing(True)
    recognizer._deliver(result("halo", DICTATION_GRAMMAR))
    assert heard[0].text == "halo" and recognizer.dictation_delay_s == 0.0


def test_controller_waits_longer_for_the_last_sentence_while_whisper_reads():
    from app.voice.controller import CLOSING_S, VoiceController

    recognizer = SimpleNamespace(on_partial=None, dictation_delay_s=2.0)
    controller = VoiceController(feedback=lambda *a, **k: None, recognizer_factory=lambda heard, error: recognizer)
    assert controller._closing_s() == pytest.approx(CLOSING_S + 2.0)
    recognizer.dictation_delay_s = 0.0
    assert controller._closing_s() == pytest.approx(CLOSING_S)


def test_shared_model_is_made_once(monkeypatch, tmp_path):
    monkeypatch.delenv("VOICE_DICTATION", raising=False)
    monkeypatch.setattr(whisper_stt, "_shared", None)
    first = shared_dictation(tmp_path)
    assert first is shared_dictation(tmp_path) and first.download_root == str(tmp_path)
