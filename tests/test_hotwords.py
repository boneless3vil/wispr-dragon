"""Vocabulary bias sent to the engine (correction/hotwords.py)."""

from unittest.mock import Mock

import numpy as np
import pytest

from wispr_dragon.correction.dictionary import (
    MAX_PROMPT_WORDS,
    UserDictionary,
    terms_to_learn,
)
from wispr_dragon.correction.hotwords import HotwordManager
from wispr_dragon.engine.base import TranscriptionSegment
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


@pytest.mark.parametrize("wrong, correct, learned", [
    ("stab, walk, keep, and drive.", "San Lorenzo Drive", ["San Lorenzo Drive"]),
    ("Turn left on San Lorenso Drive.", "Turn left on San Lorenzo Drive.", ["Lorenzo"]),
    ("I met pre ya ramen today.", "I met Priya Raman today.", ["Priya Raman"]),
    ("We deploy it on kubernetes.", "We deploy it on Kubernetes.", ["Kubernetes"]),
    ("kubernetis", "Kubernetes", ["Kubernetes"]),
    # Real corrections that used to put a whole sentence in the vocabulary:
    ("Correct that. Thank you very much.", "Correct that.", []),
    ("writing into a browser window. Go!", "writing into a browser window.", []),
    ("So far, it's dictating, but not. Correcting anything.",
     "So far, it's dictating, but not correcting anything.", []),
    ('Content, "correct course, battery staple."', 'Content, "correct horse, battery staple."', []),
    ("Their over there.", "They're over there.", []),
    ("teh", "the", []),
])
def test_only_names_and_terms_are_learned(wrong, correct, learned):
    assert terms_to_learn(wrong, correct) == learned


def test_sentences_already_in_the_vocabulary_are_not_sent(dictionary):
    dictionary.custom_words = [
        "San Lorenzo Drive", "Correct that.", '"This is a test sentence."',
        "So far, it's dictating, but not correcting anything.", "Dr. Okonkwo",
    ]
    prompt = HotwordManager(dictionary).get_initial_prompt()
    assert prompt.endswith("quote, end quote, San Lorenzo Drive, Dr. Okonkwo.")


def _segment(*words):
    """(text, seconds, probability) per word."""
    t, out = 0.0, []
    for text, seconds, probability in words:
        out.append({"word": " " + text, "start": t, "end": t + seconds, "probability": probability})
        t += seconds
    return TranscriptionSegment(" ".join(w[0] for w in words), 0.0, t, words=out)


SPEECH = (("San", .4, .9), ("Lorenzo", .48, .46), ("Drive.", .44, .83))


@pytest.mark.parametrize("tail", [  # measured on medium.en, except the last
    (("Thank", 0, .02), ("you", 0, .98), ("very", 0, .19), ("much.", .06, .98)),
    (("Thank", .88, .01), ("you", 0, .98), ("very", 0, .19), ("much.", 0, .98)),
    (("Thank", .10, .07), ("you.", .40, .99), ("Thank", .66, .18), ("you.", 0, .99)),
    (("We'll", .04, .23), ("be", 0, .38), ("right", 0, .64), ("back.", 0, .99)),
    (("you", .3, .1),),
])
def test_invented_endings_are_dropped(tail):
    text = lambda segments: " ".join(s.text for s in segments)  # noqa: E731
    drop = FasterWhisperEngine._drop_invented_tail
    assert text(drop([_segment(*SPEECH), _segment(*tail)])) == "San Lorenzo Drive."
    assert text(drop([_segment(*SPEECH, *tail)])) == "San Lorenzo Drive."


@pytest.mark.parametrize("words", [
    (("tomorrow.", .32, .99), ("Thank", .04, .99), ("you.", .30, .98)),
    (("Ask", .3, .9), ("Okonkwo.", .5, .08)),  # a rare name is a low-confidence word
    (("call", .3, .9), ("Okonkwo", .5, .08), ("about", .3, .9), ("it.", .2, .9)),
    (("Correct", .02, .1), ("that.", .02, .5)),  # badly heard: never drop everything
])
def test_real_endings_are_kept(words):
    segment = _segment(*words)
    before = segment.text
    assert [s.text for s in FasterWhisperEngine._drop_invented_tail([segment])] == [before]
