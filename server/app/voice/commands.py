"""Valid-data identification for spoken input.

Every recognised phrase is sorted into exactly one kind before anything happens:

  NAVIGATE   "go to facebook", "open notepad": a known site, saved shortcut or installed app;
             "open reddit dot com": a spoken address; "search for ...": a web search
  ACTION     "start typing", "send", "clear", "new line", "stop typing", "scroll up", "click"
  DICTATION  any other clear speech while typing is on: text to type
  INVALID    empty, unsure, unknown site, no letters, or not a command: nothing happens

Only NAVIGATE and ACTION outside typing mode change anything on the computer, and
a NAVIGATE target is always re-checked: an https address with a normal ending (.com, .ph ...), a
search address with the words quoted, or an app Windows itself lists. Speech is never run as a
command, and file:, javascript: and the like are refused. A search needs a search word ("search
for", "google", "look up"), so talking near the microphone is never sent to a website.
"""

import re
import unicodedata
from dataclasses import dataclass
from difflib import get_close_matches

from app.voice import spoken
from app.voice.wake import SLEEP_PHRASES, WAKE_PHRASES

NAVIGATE, ACTION, DICTATION, INVALID = "navigate", "action", "dictation", "invalid"
START_TYPING, STOP_TYPING, SEND, CLEAR, NEW_LINE = "start_typing", "stop_typing", "send", "clear", "new_line"
CLEAR_ALL, SCROLL_UP, SCROLL_DOWN, CLICK = "clear_all", "scroll_up", "scroll_down", "click"
DELETE_WORD, BACKSPACE, SEARCH_LAST = "delete_word", "backspace", "search_last"
READ_BACK = "read_back"  # reads the dictated message aloud"
CHECK_MIC = "check_mic"  # measures the room noise again (room_noise) and says how clear the voice is
WAKE, SLEEP = "wake", "sleep"  # voice control Standby -> Active, and back
BAR, MIC_OFF = "bar", "mic_off"  # a control bar button said aloud; "Mic off"
KEY = "key"  # keypress navigation: "Tab", "Escape", "Arrow down 3 times", "Switch window"
PREFER_SITE, PREFER_APP = "site", "app"  # "Go to Spotify" the website, "Launch Spotify" the app
# Short words that noise can resemble and that act on the user's app: an unsure match is rejected.
CAREFUL_PHRASES = frozenset({"click", "click here", "send", "send it", "enter", "press enter", "send message",
                             "clear", "clear all", "clear message", "clear text", "undo", "undo that",
                             "type", "dictate", "backspace", "back space", "delete word", "delete last word",
                             "delete the last word", "delete that", "search it", "google it",
                             "calibrate", "recalibrate", "go back", "go forward", "next tab", "go home",
                             "mic off", "pause tracking", "recenter", "re center", "re centre", "magsulat",
                             "scratch that", "read it", "read back", "basahin"})
# Spoken fillers before a command ("uh open Facebook", "paki open YouTube") are dropped.
FILLER_START = re.compile(r"^(?:(?:uh|um|uhm|erm|er|ah|paki)\s+)+")
# Tagalog: only phrases the (English) Windows recogniser hears reliably in Voice: Command. Measured 2 Dec:
# editing words ("Ipadala", "Burahin", "Itigil ang pag-type") lose to English dictation and are left out.

# The recogniser's own confidence (0 to 1); below this the phrase is rejected, not guessed.
MIN_CONFIDENCE = 0.35
# A whole sentence the recogniser is less sure of is still typed (it can be cleared); a lone unsure word is not.
MIN_SENTENCE_CONFIDENCE = 0.15
# Opening a spoken address or sending words to a search site needs a better match.
MIN_OPEN_CONFIDENCE = 0.5
MIN_CAREFUL_CONFIDENCE = 0.5
FUZZY_MATCH, FUZZY_MIN_CHARS = 0.86, 6
MAX_DICTATION_CHARS = 2000

NAV_PREFIXES = ("go to", "open", "launch", "visit", "navigate to", "take me to", "show me", "start", "run", "bring up",
                "pumunta sa", "buksan ang", "buksan")  # Tagalog: "Buksan ang Facebook", "Pumunta sa YouTube"
APP_VERBS, SITE_VERBS = frozenset({"launch", "start", "run"}), frozenset({"go to", "visit", "navigate to", "take me to"})
UNSURE = "Not sure what you said, please say it again"
NAV_PREFIX = re.compile(r"^(?:please\s+)?(?:(?:can|could) you\s+)?(?P<verb>" + "|".join(re.escape(p) for p in NAV_PREFIXES) + r")\s+(?P<name>.+)$")
FILLER = re.compile(r"^(?:the|my|ang)\s+|\s+(?:please|now|website|site|page|app|application|program|dot com)$")

ACTIONS_ANY_MODE = {
    "start typing": START_TYPING, "type message": START_TYPING, "type a message": START_TYPING,
    "start dictation": START_TYPING, "voice typing": START_TYPING, "start dictating": START_TYPING,
    "dictation mode": START_TYPING, "typing mode": START_TYPING,
    "dictate on": START_TYPING, "dictation on": START_TYPING, "turn dictate on": START_TYPING,
    # Tagalog ("Mag-type" is heard as "mag type")
    "mag type": START_TYPING, "magsulat": START_TYPING, "simulang mag type": START_TYPING,
}
# The control bar said aloud: the same as clicking the button (ids as in app/desktop/system_tray.py).
# want: True only turns it on, False only off, a level sets Edge, None presses it.
GUIDE = "voice_guide"  # the "? Voice Guide" button (no worker command of its own)
BAR_ANY_MODE = {
    "voice guide": (GUIDE, True), "open voice guide": (GUIDE, True), "show voice guide": (GUIDE, True),
    "close voice guide": (GUIDE, False), "hide voice guide": (GUIDE, False),
}
BAR_COMMAND = {  # only outside dictation: while typing these could be words of a message
    "pause tracking": ("pause", True), "pause eye tracking": ("pause", True),
    "resume tracking": ("pause", False), "resume eye tracking": ("pause", False),
    "camera on": ("toggle_preview", True), "show camera": ("toggle_preview", True),
    "camera off": ("toggle_preview", False), "hide camera": ("toggle_preview", False),
    "edge off": ("cycle_edge", "off"), "edge low": ("cycle_edge", "low"),
    "edge medium": ("cycle_edge", "medium"), "edge high": ("cycle_edge", "high"),
    "change edge": ("cycle_edge", None),
    "re centre": ("recenter", None), "re center": ("recenter", None), "recenter": ("recenter", None),
    "recalibrate": ("recalibrate", None), "calibrate": ("calibrate_here", None),
    "open calibration": ("calibrate_here", None),
    "go home": ("home", None), "open home": ("home", None),
    "go back": ("back", None), "go forward": ("forward", None), "next tab": ("next_tab", None),
    "keyboard on": ("keyboard", True), "open keyboard": ("keyboard", True), "show keyboard": ("keyboard", True),
    "keyboard off": ("keyboard", False), "close keyboard": ("keyboard", False), "hide keyboard": ("keyboard", False),
}
MIC_OFF_PHRASES = frozenset({"mic off", "mute mic", "microphone off", "mute microphone", "turn mic off"})
# Keypress navigation (only outside dictation: while typing, "tab" or "escape" could be words).
# Key ids as in app.voice.typing.NAV_KEYS. A count may follow: "arrow down 3 times", "press tab twice".
KEY_PHRASES = {
    "tab": "tab", "press tab": "tab", "tab key": "tab", "next field": "tab", "next box": "tab",
    "shift tab": "shift_tab", "press shift tab": "shift_tab", "previous field": "shift_tab",
    "previous box": "shift_tab", "back tab": "shift_tab",
    "escape": "escape", "press escape": "escape", "escape key": "escape",
    "arrow up": "up", "up arrow": "up", "press up": "up", "arrow down": "down", "down arrow": "down",
    "press down": "down", "arrow left": "left", "left arrow": "left", "press left": "left",
    "arrow right": "right", "right arrow": "right", "press right": "right",
    "page up": "page_up", "press page up": "page_up", "page down": "page_down", "press page down": "page_down",
    "press space": "space", "space bar": "space", "spacebar": "space", "press space bar": "space",
    "switch window": "switch_window", "switch windows": "switch_window", "next window": "switch_window",
    "alt tab": "switch_window", "switch app": "switch_window", "switch apps": "switch_window",
    "address bar": "address_bar", "go to address bar": "address_bar", "select address bar": "address_bar",
}
MAX_KEY_TIMES = 10
NUMBER_WORDS = {"one": 1, "two": 2, "to": 2, "too": 2, "three": 3, "four": 4, "for": 4, "five": 5, "six": 6,
                "seven": 7, "eight": 8, "nine": 9, "ten": 10}
KEY_TIMES = re.compile(r"^(?P<key>.+?)\s+(?:(?P<n>\d+|" + "|".join(NUMBER_WORDS) + r")\s+times?|(?P<twice>twice|thrice))$")
# Typing actions that are also control bar buttons: they work outside dictation too.
BUTTON_ACTIONS = frozenset({"send", "send message", "send it", "press enter", "send the message",
                            "press the enter key", "enter", "enter key", "backspace", "back space",
                            "clear", "clear text", "undo", "undo that", "delete that",
                            "scratch that", "read it back", "read it", "read back", "read my message", "basahin"})
ACTIONS_COMMAND = {  # only while not typing: while typing these are ordinary words
    "scroll up": SCROLL_UP, "scroll down": SCROLL_DOWN, "click": CLICK, "click here": CLICK,
    "type": START_TYPING, "dictate": START_TYPING,
    "search it": SEARCH_LAST, "search for it": SEARCH_LAST, "google it": SEARCH_LAST,
    "mag scroll pataas": SCROLL_UP, "mag scroll pababa": SCROLL_DOWN,  # Tagalog
    **{p: CHECK_MIC for p in ("check microphone", "check the microphone", "check mic", "test microphone",
                              "test the microphone", "recalibrate mic", "recalibrate microphone")},
}
ACTIONS_TYPING = {
    "send": SEND, "send message": SEND, "send it": SEND, "press enter": SEND, "enter": SEND,
    "send the message": SEND, "press the enter key": SEND, "enter key": SEND,
    "clear": CLEAR, "clear text": CLEAR, "undo": CLEAR, "undo that": CLEAR,  # the last phrase
    "clear all": CLEAR_ALL, "clear message": CLEAR_ALL,                      # everything in the box
    "new line": NEW_LINE, "next line": NEW_LINE,
    "stop typing": STOP_TYPING, "stop dictation": STOP_TYPING, "stop voice typing": STOP_TYPING,
    "done typing": STOP_TYPING, "exit dictation": STOP_TYPING, "exit typing": STOP_TYPING,
    "command mode": STOP_TYPING, "stop dictating": STOP_TYPING,
    "dictate off": STOP_TYPING, "dictation off": STOP_TYPING, "turn dictate off": STOP_TYPING,
    "scratch that": CLEAR,
    "read it back": READ_BACK, "read it": READ_BACK, "read back": READ_BACK, "read my message": READ_BACK,
    "basahin": READ_BACK,
    "check microphone": CHECK_MIC, "check the microphone": CHECK_MIC, "test microphone": CHECK_MIC,
    "test the microphone": CHECK_MIC,  # also while dictating (tested 10 Dec: Dictate was on)
    "delete last word": DELETE_WORD, "delete the last word": DELETE_WORD, "delete word": DELETE_WORD,
    "backspace": BACKSPACE, "back space": BACKSPACE, "delete that": CLEAR, "new paragraph": NEW_LINE,
}


@dataclass(frozen=True)
class Classified:
    kind: str
    action: str | None = None     # START_TYPING, SEND, ... for ACTION
    name: str | None = None       # what the user asked for, for NAVIGATE
    text: str | None = None       # what to type, for DICTATION
    reason: str = ""              # short, user-facing: shown on screen
    url: str | None = None        # a spoken address or a search, already checked
    prefer: str | None = None     # PREFER_SITE or PREFER_APP when a name is both
    button: str | None = None     # BAR: the control bar button; KEY: the key id
    want: bool | str | None = None  # BAR: True on, False off, an Edge level, None press
    times: int = 1                # KEY: how many presses

    @property
    def valid(self) -> bool:
        return self.kind != INVALID


def normalize(text: str | None) -> str:
    """Lowercase, accents and punctuation removed, single spaces: 'Go to Facebook!' -> 'go to facebook'."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = re.sub(r"[^\w\s.]", " ", text).replace("_", " ")
    text = re.sub(r"(?<!\w)\.|\.(?!\w)", " ", text)  # keep "facebook.com", drop sentence dots
    return " ".join(text.split())


def target_name(phrase: str) -> str:
    """'go to the facebook website please' -> 'facebook'."""
    name = phrase
    for _ in range(3):
        stripped = FILLER.sub("", name).strip()
        if stripped == name:
            break
        name = stripped
    return name


def clean_dictation(text: str | None) -> str:
    """Spoken text as it will be typed: single spaces, no control characters, capped."""
    text = "".join(ch for ch in (text or "") if ch == " " or unicodedata.category(ch)[0] != "C")
    return " ".join(text.split())[:MAX_DICTATION_CHARS]


def classify(text: str | None, confidence: float = 1.0, typing: bool = False,
             known_names: frozenset[str] | set[str] = frozenset()) -> Classified:
    """Sorts one recognised phrase. ``known_names`` are the normalised names "Go to" accepts."""
    phrase = normalize(text)
    if not typing:
        phrase = FILLER_START.sub("", phrase)
    if typing and confidence >= MIN_CONFIDENCE and (text or "").strip() in spoken.ALONE:
        return _dictation((text or "").strip())  # "question mark" said on its own
    if not phrase:
        return Classified(INVALID, reason="No speech heard")
    if phrase in SLEEP_PHRASES or phrase in WAKE_PHRASES:
        if confidence < MIN_CONFIDENCE:
            return Classified(INVALID, reason=UNSURE)
        if phrase in SLEEP_PHRASES:
            return Classified(ACTION, action=SLEEP, reason=_action_label(SLEEP))
        return Classified(ACTION, action=WAKE, reason=_action_label(WAKE))
    bar = BAR_ANY_MODE.get(phrase) or (None if typing else BAR_COMMAND.get(phrase))
    mic_off = phrase in MIC_OFF_PHRASES
    command = phrase in ACTIONS_TYPING or phrase in ACTIONS_ANY_MODE or bool(bar) or mic_off if typing else True
    sentence = typing and not command and len(phrase.split()) > 1
    least = MIN_SENTENCE_CONFIDENCE if sentence else MIN_CONFIDENCE
    if confidence < least or (command and phrase in CAREFUL_PHRASES and confidence < MIN_CAREFUL_CONFIDENCE):
        return Classified(INVALID, reason=UNSURE)

    if bar:
        return Classified(ACTION, action=BAR, button=bar[0], want=bar[1], reason=phrase.capitalize())
    if mic_off:
        return Classified(ACTION, action=MIC_OFF, reason="Microphone muted")
    if typing and phrase in ACTIONS_TYPING:
        return Classified(ACTION, action=ACTIONS_TYPING[phrase], reason=_action_label(ACTIONS_TYPING[phrase]))
    if phrase in ACTIONS_ANY_MODE:
        if typing:
            return Classified(INVALID, reason="Voice typing is already on")
        return Classified(ACTION, action=START_TYPING, reason=_action_label(START_TYPING))

    if typing:
        typed = clean_dictation(text)
        if not re.search(r"\w", typed):
            return Classified(INVALID, reason="Nothing to type")
        return _dictation(spoken.punctuate(typed))

    if phrase in ACTIONS_COMMAND:
        return Classified(ACTION, action=ACTIONS_COMMAND[phrase], reason=_action_label(ACTIONS_COMMAND[phrase]))
    if (key := key_command(phrase)) is not None:
        if confidence < MIN_CAREFUL_CONFIDENCE:  # a key acts on the user's app: never on a guess
            return Classified(INVALID, reason=UNSURE)
        key_id, times = key
        return Classified(ACTION, action=KEY, button=key_id, times=times,
                          reason=f"Pressed {key_id.replace('_', ' ')}" + (f" ×{times}" if times > 1 else ""))
    if phrase in BUTTON_ACTIONS:  # the Send / Enter and Clear Text buttons, said aloud
        return Classified(ACTION, action=ACTIONS_TYPING[phrase], reason=_action_label(ACTIONS_TYPING[phrase]))
    if ACTIONS_TYPING.get(phrase) == STOP_TYPING:
        return Classified(INVALID, reason="Dictate is already off")
    match = NAV_PREFIX.match(phrase)
    name = match.group("name") if match else ""
    if match and (known := known_name(name, known_names)):  # before search: "open google maps"
        prefer = PREFER_APP if match.group("verb") in APP_VERBS else \
            PREFER_SITE if match.group("verb") in SITE_VERBS else None
        return Classified(NAVIGATE, name=known, reason=f"Opening {known.title()}", prefer=prefer)
    search = spoken.web_search(text or "")
    if search:
        if confidence < MIN_OPEN_CONFIDENCE:
            return Classified(INVALID, reason=UNSURE)
        site, query, url = search
        return Classified(NAVIGATE, name=query, url=url, reason=f'Searching {site} for "{query}"')
    if match:
        raw = re.match(r".*?\b" + match.group("verb").replace(" ", r"\s+") + r"\s+(.+)$", text or "", re.I | re.S)
        url = spoken.spoken_domain(raw.group(1)) if raw else None
        if url:
            if confidence < MIN_OPEN_CONFIDENCE:
                return Classified(INVALID, reason=UNSURE)
            return Classified(NAVIGATE, name=target_name(name), url=url, reason=f"Opening {url.removeprefix('https://')}")
        name = target_name(name)
        return Classified(INVALID, name=name, reason=f'Could not find app or site "{name}". Say "Search it"')
    if phrase in ACTIONS_TYPING:
        return Classified(INVALID, reason='Say "Start typing" first')
    return Classified(INVALID, reason="Unrecognized command")


def key_command(phrase: str) -> tuple[str, int] | None:
    """'arrow down 3 times' -> ('down', 3); 'tab' -> ('tab', 1); anything else -> None."""
    if phrase in KEY_PHRASES:
        return KEY_PHRASES[phrase], 1
    counted = KEY_TIMES.match(phrase)
    if not counted or counted.group("key") not in KEY_PHRASES:
        return None
    word = counted.group("n") or counted.group("twice")
    times = {"twice": 2, "thrice": 3}.get(word) or NUMBER_WORDS.get(word) or int(word)
    if not 1 <= times <= MAX_KEY_TIMES:
        return None
    return KEY_PHRASES[counted.group("key")], times


def _dictation(typed: str) -> Classified:
    shown = " ".join(typed.split())
    return Classified(DICTATION, text=typed, reason=f'Typed "{shown}"' if shown else "New line")


def known_name(said: str, known_names: frozenset[str] | set[str]) -> str | None:
    """The known name ``said`` means: exact, without filler words, with other spacing ("face book",
    "facebook dot com"), or one close spelling. None when there is no single good match."""
    for name in (said, target_name(said)):  # "my school" stays a name
        if name in known_names:
            return name
    compact = {n.replace(" ", ""): n for n in known_names}
    for name in (re.sub(r"\s+dot\s+", ".", said), said, target_name(said)):
        if name.replace(" ", "") in compact:
            return compact[name.replace(" ", "")]
    squeezed = target_name(said).replace(" ", "")
    if len(squeezed) < FUZZY_MIN_CHARS or "." in squeezed or " dot " in said:
        return None  # an address must be exact: a near miss could be another website
    close = get_close_matches(squeezed, [c for c in compact if "." not in c], n=1, cutoff=FUZZY_MATCH)
    return compact[close[0]] if close else None


def _action_label(action: str) -> str:
    return {START_TYPING: "Voice typing on: speak your message", STOP_TYPING: "Voice typing off",
            SEND: "Sent (Enter)", CLEAR: "Last phrase cleared", CLEAR_ALL: "Message cleared",
            NEW_LINE: "New line", SCROLL_UP: "Scrolling up", SCROLL_DOWN: "Scrolling down",
            CLICK: "Clicked", DELETE_WORD: "Last word deleted", BACKSPACE: "Backspace",
            SEARCH_LAST: "Searching", READ_BACK: "Reading it back", CHECK_MIC: "Checking the microphone",
            WAKE: "Voice commands on", SLEEP: "Voice on standby"}[action]


def typing_phrases() -> list[str]:
    """What the command grammar listens for while dictating: everything else is ordinary speech."""
    return sorted(set(ACTIONS_TYPING) | {"start typing"} | set(SLEEP_PHRASES) | set(WAKE_PHRASES)
                  | set(BAR_ANY_MODE) | MIC_OFF_PHRASES)


def command_phrases(known_names: set[str] | frozenset[str]) -> list[str]:
    """Every exact phrase the command grammar listens for (helps the recogniser hear them)."""
    phrases = set(ACTIONS_ANY_MODE) | set(ACTIONS_TYPING) | set(ACTIONS_COMMAND) | set(SLEEP_PHRASES) | set(WAKE_PHRASES)
    phrases |= set(BAR_ANY_MODE) | set(BAR_COMMAND) | MIC_OFF_PHRASES | set(KEY_PHRASES)
    for name in known_names:
        said = {name, name.replace(".", " dot ")} if "." in name else {name}
        phrases.update(f"{prefix} {n}" for prefix in ("go to", "open", "launch", "visit", "buksan ang", "pumunta sa")
                       for n in said)
    return sorted(phrases)
