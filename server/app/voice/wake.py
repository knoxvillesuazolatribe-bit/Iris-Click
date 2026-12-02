"""Wake and sleep phrases: "Voice command on" (Standby -> Active) and "Voice command off" (Active -> Standby).

They have their own small recogniser (recognizer.py), so free dictation cannot take the sleep phrase as
words to type. DECOYS are phrases that sound close: the recogniser may match them instead, and then
nothing happens. ``sleep_tail`` finds the sleep phrase at the end of dictated text, also when it was
misheard ("place command of"), so it never reaches the user's text box.
"""

import os
import re
from difflib import SequenceMatcher

# Tagalog: multi-word only, so everyday talk ("gising", "tulog") never switches voice on or off.
WAKE_PHRASES = ("voice command on", "turn voice command on", "start voice command", "open voice command",
                "buksan ang voice command")
SLEEP_PHRASES = ("voice command off", "turn voice command off", "stop voice command", "close voice command",
                 "patayin ang voice command")
# Said while dictating, these end dictation (back to Voice: Command). The small listener hears them far
# better than dictation does (measured 2 Dec: 14 of 14 against "Dictate off" typed as words, score 0.03).
DICTATE_OFF_PHRASES = ("dictate off", "dictation off", "stop dictating", "exit dictation")  # not "stop typing":
# it occurs inside sentences ("I need to stop typing errors" ended dictation in the measurement)
# Other commands said while dictating, heard by the small listener for the same reason (measured 2 Dec:
# dictation typed "Brite it back", "They seem" for "Basahin"). "read it" alone is left to the command list.
STOP, SCRATCH, READ = "stop", "scratch", "read"
DICTATION_ACTIONS = {**{p: STOP for p in DICTATE_OFF_PHRASES}, "scratch that": SCRATCH,
                     "read it back": READ, "basahin": READ}  # not "read my message": "can you read the
# message" was taken for it in the measurement
END_PHRASES = SLEEP_PHRASES + tuple(DICTATION_ACTIONS)  # phrases that end a dictated sentence: never typed
DECOYS = ("voice command", "voice commands", "voice", "command", "turn on", "turn off", "start", "stop", "invoice",
          "noise", "voice command is", "voice command on this", "voice command on the", "voice command and",
          "say voice command on", "start the voice", "stop the voice", "turn on voice", "voice command off topic",
          "voice command offers", "buksan ang", "patayin ang", "buksan mo", "patayin mo", "open", "close", "open the", "close the")
# How sure the recogniser must be (0 to 1). Measured: real phrases 0.86 and up.
MIN_SCORE, SCORE_RANGE, SCORE_ENV = 0.80, (0.60, 0.95), "VOICE_WAKE_MIN"
# How much the end of dictated text must look like a sleep phrase: to be one by itself, and to be
# held for a moment in case the sleep listener says so.
SURE_TAIL, MAYBE_TAIL = 0.93, 0.70
SPLIT_WORD_CHARS, SPLIT_MIN = 3, 0.60  # see ending(): "to take off" heard for "dictate off"


def min_score() -> float:
    try:
        value = float(os.environ.get(SCORE_ENV, MIN_SCORE))
    except ValueError:
        return MIN_SCORE
    return min(max(value, SCORE_RANGE[0]), SCORE_RANGE[1]) if value == value else MIN_SCORE


def sleep_tail(text: str, heard: str | None = None) -> tuple[float, str]:
    """(how much the end of ``text`` is a sleep or dictate-off phrase, 0 to 1; the text before it).
    ``heard``: the phrase the listener heard, when it is known."""
    score, before, _ = ending(text, heard)
    return score, before


def ending(text: str, heard: str | None = None) -> tuple[float, str, str | None]:
    """sleep_tail plus which phrase it was (None when nothing matched at all)."""
    words = list(re.finditer(r"\S+", text))
    letters = lambda ws: re.sub(r"[^a-z]", "", "".join(w.group() for w in ws).lower())
    best: tuple[float, str, str | None] = (0.0, text, None)
    cut = len(words)
    for phrase in (heard,) if heard else sorted(END_PHRASES, key=len, reverse=True):  # longest first
        said = phrase.replace(" ", "")
        length = len(phrase.split())
        for count in range(length - 1, length + 2):
            if not 0 < count <= len(words):
                continue
            score = SequenceMatcher(None, letters(words[-count:]), said).ratio()
            if score > best[0]:
                best, cut = (score, text[:words[-count].start()].rstrip(" ,;:"), phrase), len(words) - count
    # Dictation can split the phrase's first word ("dictate" -> "to take"): a short word just before the
    # match belongs to it when the match stays close, so it is not left behind as typed text.
    score, _, phrase = best
    if phrase and MAYBE_TAIL <= score < SURE_TAIL and cut > 0 and len(letters(words[cut - 1:cut])) <= SPLIT_WORD_CHARS:
        if SequenceMatcher(None, letters(words[cut - 1:]), phrase.replace(" ", "")).ratio() >= SPLIT_MIN:
            best = (score, text[:words[cut - 1].start()].rstrip(" ,;:"), phrase)
    return best
