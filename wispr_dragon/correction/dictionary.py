"""Persistent user dictionary for word correction learning."""

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_PATH = Path.home() / ".wispr_dragon" / "user_dictionary.json"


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

        if correct.lower() not in [w.lower() for w in self.custom_words]:
            self.custom_words.append(correct)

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

    def build_hotwords(self, max_words: int = 100) -> str:
        """Build a hotwords string for Whisper from the dictionary.

        Prioritizes high-frequency corrections and custom words.
        """
        scored_words: list[tuple[int, str]] = []

        for entry in self.corrections.values():
            freq = entry.get("frequency", 1)
            scored_words.append((freq, entry["correct"]))

        for word in self.custom_words:
            if not any(w == word for _, w in scored_words):
                scored_words.append((0, word))

        scored_words.sort(key=lambda x: x[0], reverse=True)
        words = [w for _, w in scored_words[:max_words]]
        return ", ".join(words)

    def build_initial_prompt(self) -> str:
        """Build an initial_prompt string containing custom vocabulary.

        Whisper uses this as context to bias toward these words.
        """
        # Newest 50 — words are appended as they're learned, so the head of the
        # list is the oldest and a fresh word would never reach the prompt.
        words = self.custom_words[-50:]
        if not words:
            return ""
        return "The following names and terms may appear: " + ", ".join(words) + "."
