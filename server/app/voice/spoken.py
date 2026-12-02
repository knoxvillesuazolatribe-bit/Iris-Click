"""Turns spoken words into safe addresses, web searches and punctuation. Nothing here opens anything."""

import re
from urllib.parse import quote_plus

# Only these endings count as a website address: "report.exe" or "notes.txt" never does.
TLDS = ("com", "org", "net", "edu", "gov", "ph", "io", "co", "app", "dev", "me", "tv", "info", "ai", "us", "uk", "ca", "au", "jp", "sg")
HOST = re.compile(r"^(?=.{4,100}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){1,4}(?:" + "|".join(TLDS) + r")$")
UNSAFE = re.compile(r"[\\/@<>\"'|^`{}&;%$]|:")
UNSAFE_FIRST = re.compile(r"^(?:file|javascript|java script|data|vbscript|ftp|shell|cmd|command|powershell|about|view source)\b")
MAX_HOST_WORDS = 6
MAX_QUERY = 200

SEARCH = re.compile(
    r"^(?:please\s+)?(?:(?:can|could) you\s+)?(?:"
    r"search (?:on |in )?(?P<site>youtube|you tube|google|wikipedia)\s+(?:for\s+)?|"
    r"search (?:the (?:web|internet) )?for\s+|search up\s+|search\s+|google\s+|look up\s+|find online\s+|hanapin ang\s+|hanapin\s+)(?P<query>.+)$", re.I)
ON_SITE = re.compile(r"\s+on (?P<site>youtube|you tube|google|wikipedia)$", re.I)
SEARCH_URLS = {"google": "https://www.google.com/search?q=", "youtube": "https://www.youtube.com/results?search_query=",
               "wikipedia": "https://en.wikipedia.org/w/index.php?search="}


def web_search(text: str) -> tuple[str, str, str] | None:
    """'Search for water cycle' -> ('Google', 'water cycle', address), or None if it is not a search."""
    match = SEARCH.match(" ".join(text.split()).rstrip(".?!"))
    if not match:
        return None
    query, site = match.group("query").strip(), match.group("site")
    on_site = ON_SITE.search(query)
    if on_site:
        query, site = query[:on_site.start()].strip(), on_site.group("site")
    if len(re.findall(r"\w", query)) < 2:
        return None
    site = (site or "google").lower().replace(" ", "")
    query = query[:MAX_QUERY]
    return {"youtube": "YouTube"}.get(site, site.title()), query, SEARCH_URLS[site] + quote_plus(query)


def search_address(query: str) -> str:
    return SEARCH_URLS["google"] + quote_plus(query[:MAX_QUERY])


def spoken_domain(words: str) -> str | None:
    """'u c dot e d u dot p h' or 'reddit.com' -> 'https://uc.edu.ph' / 'https://reddit.com'; None if unsafe."""
    text = re.sub(r"^https?\s*:\s*/\s*/", "", words.strip().lower()).rstrip("/. ")
    if UNSAFE.search(text) or UNSAFE_FIRST.match(text):
        return None
    if len(text.split()) > MAX_HOST_WORDS * 3:
        return None
    text = re.sub(r"\s*(?:\bdot\b|\bpoint\b(?=\s+(?:com|org|net|edu)\b)|\.)\s*", ".", text)
    host = re.sub(r"^www\.", "", text.replace(" ", ""))
    return f"https://{host}" if HOST.match(host) else None


# --- Dictated punctuation --------------------------------------------------------------------

MARKS = {"comma": ",", "full stop": ".", "question mark": "?", "exclamation point": "!", "exclamation mark": "!",
         "semicolon": ";", "semi colon": ";"}
# "a long period", "the period of time": an ordinary word, not a full stop.
PERIOD_WORD = re.compile(r"\b(?:a|an|the|this|that|my|your|his|her|our|their|each|every|first|second|third|last|next|"
                         r"trial|time|long|short|grace|class|free|same|comma|question)\s+$", re.I)
ALONE = frozenset(",.?!;:")


def punctuate(text: str) -> str:
    """'hello comma how are you question mark' -> 'hello, how are you?'."""
    def mark(match: re.Match) -> str:
        return MARKS[" ".join(match.group(1).lower().split())]

    text = re.sub(r"\s*\b(" + "|".join(k.replace(" ", r"\s+") for k in MARKS) + r")\b[,.]?", mark, text, flags=re.I)

    def period(match: re.Match) -> str:
        before, after = match.string[:match.start()] + " ", match.string[match.end():]
        if PERIOD_WORD.search(before) or re.match(r"\s+of\b", after, re.I):
            return match.group(0)
        return "."

    text = re.sub(r"\s*\bperiod\b[.]?", period, text, flags=re.I)
    text = re.sub(r"[ ,]*\b(?<!\ba )(?<!\bthe )(?:(new|next)\s+line|(new)\s+paragraph)\b(?!\s+of)[ .,]*",
                  lambda m: "\n" if m.group(1) else "\n\n", text, flags=re.I)
    text = re.sub(r"([,;?!])(?=[^\W\d_])", r"\1 ", text)          # a space after a mark
    text = re.sub(r"([.?!]\s+|\n)([a-z])", lambda m: m.group(1) + m.group(2).upper(), text)
    return text.strip(" ")
