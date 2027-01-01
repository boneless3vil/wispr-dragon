"""Vocabulary bias for Whisper, built from the user dictionary."""

from .dictionary import UserDictionary


class HotwordManager:
    """Biases Whisper toward the user's vocabulary, via the initial prompt only.

    Whisper must not also get the words as ``hotwords``. Primed with a phrase
    twice, it carries on the pattern: after "San Lorenzo Drive" was learned,
    saying "San Lorenzo" came back as "San Lorenzo San Lorenzo Drive". Long
    hotword lists do worse, so words beyond the prompt's limit are not sent.
    """

    def __init__(self, dictionary: UserDictionary, max_hotwords: int = 100):
        self.dictionary = dictionary
        self.max_hotwords = max_hotwords

    def get_hotwords(self) -> str:
        """Always empty: the vocabulary is in the initial prompt (see class)."""
        return ""

    def get_initial_prompt(self) -> str:
        """Get the current initial_prompt string for Whisper."""
        return self.dictionary.build_initial_prompt(self.max_hotwords)
