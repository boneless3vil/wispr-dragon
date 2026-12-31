"""Persistent user dictionary for word correction learning."""

import json
import logging
import os
import re
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_PATH = Path.home() / ".wispr_dragon" / "user_dictionary.json"

# Most vocabulary the prompt may carry. Longer lists make Whisper append
# invented text ("Thank you very much.") to short dictation. Measured on
# medium.en, beam 10, with the engine's silence guard on: 0 of 36 short clips
# at 5 words, 0-3 at 10, 4 at 20.
MAX_PROMPT_WORDS = 10

# Any prompt steers Whisper toward polished prose, and it then drops spoken
# commands like "quote ... end quote" (kept in 10 of 18 test clips; 18 of 18
# with the words listed here).
PROMPT_COMMAND_WORDS = ("quote", "end quote")


# Longest phrase that counts as a name or term rather than a sentence.
_MAX_TERM_WORDS = 4


def _is_term(phrase: str) -> bool:
    """A name or term, as opposed to a sentence that got into the vocabulary."""
    words = phrase.split()
    if len(words) <= 1:
        return bool(words)
    return len(words) <= _MAX_TERM_WORDS and not re.search(r"[.!?][\"')]*$", phrase)


def terms_to_learn(wrong: str, correct: str) -> list[str]:
    """The names and terms a correction introduced.

    Only the words that changed, and only if they carry a capital or a digit:
    ordinary words need no hint. Whole sentences must never become vocabulary —
    in Whisper's prompt they make it invent text after short dictation.
    """
    def bare(text: str) -> list[str]:
        words = (re.sub(r"^\W+|\W+$", "", w) for w in text.split())
        return [w for w in words if w]

    old, new = bare(wrong), bare(correct)
    if not new:
        return []
    # A sentence's first word is capitalized anyway, so that alone means nothing.
    is_sentence = len(new) > _MAX_TERM_WORDS or not _is_term(correct)
    first = new[0]
    if is_sentence and first[1:] == first[1:].lower():
        new[0] = first.lower()
    if old and old[0].lower() == new[0].lower():
        old[0] = new[0]
    terms = []
    for tag, _i1, _i2, j1, j2 in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        term = " ".join(new[j1:j2])
        if tag in ("replace", "insert") and _is_term(term) and re.search(r"[A-Z0-9]", term):
            terms.append(term)
    return terms


class UserDictionary:
    """Stores and manages user corrections, custom words, and phrase replacements.

    This is the core of the Dragon-like learning system. When users correct
    transcription errors, those corrections are stored here and used to
    improve future transcriptions via hotword biasing and post-processing.
    """

    def __init__(self, path: Optional[Path] = None):
        self.path = path or DEFAULT_PATH
        self.corrections: dict[str, dict] = {}
        self.custom_words: list[str] = []
        self.phrase_replacements: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._save()
            return

        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("top level is not an object")
        except ValueError as e:
            # A half-written or hand-mangled file must not stop the server from
            # starting. Keep it aside for recovery and start empty. (OSError —
            # e.g. a root-owned file — still propagates: that's not corruption,
            # and silently starting empty would hide it.)
            backup = self.path.with_name(
                f"{self.path.name}.corrupt-{datetime.now():%Y%m%d-%H%M%S}"
            )
            logger.error("Unreadable dictionary %s (%s) — moved to %s", self.path, e, backup)
            os.replace(self.path, backup)
            self._save()
            return

        self.corrections = data.get("corrections", {})
        self.custom_words = data.get("custom_words", [])
        self.phrase_replacements = data.get("phrase_replacements", {})
        logger.info(
            "Loaded dictionary: %d corrections, %d custom words, %d replacements",
            len(self.corrections), len(self.custom_words), len(self.phrase_replacements),
        )

    def _save(self) -> None:
        data = {
            "corrections": self.corrections,
            "custom_words": self.custom_words,
            "phrase_replacements": self.phrase_replacements,
        }
        # Write-then-rename so a crash mid-write never leaves truncated JSON.
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            tmp.chmod(0o600)
            os.replace(tmp, self.path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def add_correction(self, wrong: str, correct: str, count: int = 1) -> None:
        """Record a correction from wrong text to correct text.

        ``count`` adds that many observations at once — "always apply" passes
        the auto-apply threshold so the fix applies immediately, with one write.
        """
        wrong_lower = wrong.lower().strip()
        correct = correct.strip()

        known = {w.lower() for w in self.custom_words}
        self.custom_words += [t for t in terms_to_learn(wrong, correct) if t.lower() not in known]

        if wrong_lower in self.corrections:
            entry = self.corrections[wrong_lower]
            entry["correct"] = correct
            entry["frequency"] = entry.get("frequency", 0) + count
            entry["last_used"] = datetime.now().isoformat()
            # setdefault guards entries written without an "alternatives" key
            # (e.g. hand-edited or from an older format) — otherwise this KeyErrors.
            alts = entry.setdefault("alternatives", [])
            if wrong_lower not in alts:
                alts.append(wrong_lower)
        else:
            self.corrections[wrong_lower] = {
                "correct": correct,
                "alternatives": [wrong_lower],
                "frequency": count,
                "last_used": datetime.now().isoformat(),
            }

        self._save()
        logger.debug("Added correction: '%s' -> '%s'", wrong, correct)  # user's words: DEBUG

    def remove_correction(self, wrong: str) -> bool:
        """Remove a correction entry."""
        wrong_lower = wrong.lower().strip()
        if wrong_lower in self.corrections:
            del self.corrections[wrong_lower]
            self._save()
            return True
        return False

    def get_correction(self, text: str) -> Optional[str]:
        """Look up a correction for the given text."""
        entry = self.corrections.get(text.lower().strip())
        if entry:
            return entry["correct"]
        return None

    def get_high_confidence_corrections(self, threshold: int = 3) -> dict[str, str]:
        """Get corrections that have been made enough times to auto-apply."""
        # Snapshot first: the desktop app edits the dictionary on the GUI thread
        # while a worker thread post-processes, and iterating a dict that
        # changes size mid-loop raises.
        return {
            wrong: entry["correct"]
            for wrong, entry in list(self.corrections.items())
            if entry.get("frequency", 0) >= threshold
        }

    def add_custom_word(self, word: str) -> None:
        """Add a custom word to the vocabulary."""
        if word not in self.custom_words:
            self.custom_words.append(word)
            self._save()

    def remove_custom_word(self, word: str) -> bool:
        """Remove a custom word from the vocabulary. Returns True if removed."""
        if word in self.custom_words:
            self.custom_words.remove(word)
            self._save()
            return True
        return False

    def add_phrase_replacement(self, original: str, replacement: str) -> None:
        """Add a phrase replacement rule."""
        self.phrase_replacements[original.lower()] = replacement
        self._save()

    def build_initial_prompt(self, max_words: int = MAX_PROMPT_WORDS) -> str:
        """Build an initial_prompt string containing custom vocabulary.

        Whisper uses this as context to bias toward these words.
        """
        # Keep the newest — words are appended as they're learned, so the
        # head of the list is the oldest.
        limit = min(max_words, MAX_PROMPT_WORDS)
        # Earlier versions learned whole corrected sentences; leave those out.
        terms = [w for w in self.custom_words if _is_term(w)]
        if limit <= 0 or not terms:
            return ""
        words = terms[-limit:]
        return "The following names and terms may appear: " + ", ".join((*PROMPT_COMMAND_WORDS, *words)) + "."
