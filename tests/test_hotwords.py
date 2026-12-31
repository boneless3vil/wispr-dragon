"""Vocabulary bias sent to the engine (correction/hotwords.py)."""

from unittest.mock import Mock

import numpy as np
import pytest

from wispr_dragon.correction.dictionary import MAX_PROMPT_WORDS, UserDictionary
from wispr_dragon.correction.hotwords import HotwordManager
from wispr_dragon.engine.faster_whisper_engine import FasterWhisperEngine


@pytest.fixture
def dictionary(tmp_path):
    return UserDictionary(path=tmp_path / "dict.json")


def test_learned_phrase_reaches_the_engine_once(dictionary):
    """In prompt *and* hotwords, Whisper repeats the phrase in short dictation."""
    dictionary.add_correction("stab, walk, keep, and drive.", "San Lorenzo Drive")
    manager = HotwordManager(dictionary)

    assert manager.get_initial_prompt().count("San Lorenzo Drive") == 1
    assert manager.get_hotwords() == ""


def test_only_the_newest_words_are_sent(dictionary):
    dictionary.custom_words = [f"word{i:02d}" for i in range(60)]
    manager = HotwordManager(dictionary)

    prompt = manager.get_initial_prompt()

    assert prompt.count("word") == MAX_PROMPT_WORDS
    assert "word59" in prompt
    assert "word00" not in prompt
    assert manager.get_hotwords() == ""


@pytest.mark.parametrize("limit", [0, 5])
def test_max_hotwords_can_lower_the_limit(dictionary, limit):
    dictionary.custom_words = [f"word{i:02d}" for i in range(60)]

    assert HotwordManager(dictionary, limit).get_initial_prompt().count("word") == limit


def test_engine_guards_against_text_invented_after_speech():
    engine = FasterWhisperEngine()
    engine._model = Mock()
    engine._model.transcribe.return_value = (iter([]), Mock(language="en", duration=1.0))

    engine.transcribe(np.zeros(16000, dtype=np.float32))

    kwargs = engine._model.transcribe.call_args.kwargs
    assert kwargs["hallucination_silence_threshold"] == 0.5
    assert kwargs["word_timestamps"] is True  # the guard does nothing without it


def test_prompt_keeps_spoken_quote_commands(dictionary):
    """Without them in the prompt, Whisper drops "quote ... end quote"."""
    assert HotwordManager(dictionary).get_initial_prompt() == ""  # nothing learned
    dictionary.add_custom_word("Grafana")
    assert "quote, end quote, Grafana" in HotwordManager(dictionary).get_initial_prompt()
