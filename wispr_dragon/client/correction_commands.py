"""Pure parsing for client-side correction voice commands.

Kept Qt-free and IO-free so it is fully unit-testable. Two grammars:

  * the trigger that opens correction ("correct that"), recognized in the
    normal transcript stream;
  * the in-window selection grammar ("choose 2", bare number words, "cancel"),
    recognized only while the correction window is open.
"""

from __future__ import annotations

import re
from typing import Optional

# All patterns match the output of _words(): lower case, no punctuation.

# "correct that" / "correct this" — the open trigger.
_TRIGGER_RE = re.compile(r"correct (that|this)")

_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9,
}

_CHOOSE_RE = re.compile(r"(?:choose|pick|select|number) (\w+)")
_CANCEL_RE = re.compile(r"cancel|never mind|nevermind|escape")


def _words(text: str) -> str:
    """``text`` as bare lower-case words.

    Whisper turns a short pause into punctuation, so a spoken "correct that"
    can arrive as "Correct, that." or "Correct. That."; only the words count.
    """
    return " ".join(re.findall(r"\w+", (text or "").lower()))


def is_correct_trigger(text: str) -> bool:
    """True if ``text`` is the 'correct that' command."""
    return bool(_TRIGGER_RE.fullmatch(_words(text)))


def _word_to_int(token: str) -> Optional[int]:
    if token.isdigit():
        return int(token)
    return _NUMBER_WORDS.get(token)


def parse_selection(text: str) -> Optional[dict]:
    """Parse an in-window selection utterance.

    Returns one of:
        {"action": "choose", "index": N}   (1-based list position)
        {"action": "cancel"}
    or None if the text isn't a recognized selection command (caller then
    treats it as a freehand correction candidate).
    """
    words = _words(text)
    if _CANCEL_RE.fullmatch(words):
        return {"action": "cancel"}

    m = _CHOOSE_RE.fullmatch(words)
    if m:
        n = _word_to_int(m.group(1))
        if n is not None:
            return {"action": "choose", "index": n}
        return None

    # A bare number ("two", "3") also selects.
    n = _word_to_int(words)
    if n is not None:
        return {"action": "choose", "index": n}

    return None
