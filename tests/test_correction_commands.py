"""Tests for client-side correction command parsing (pure)."""

from __future__ import annotations

import pytest

from wispr_dragon.client.correction_commands import (
    is_correct_trigger,
    parse_selection,
)


# --- trigger --------------------------------------------------------------

def test_trigger_correct_that():
    assert is_correct_trigger("correct that") is True
    assert is_correct_trigger("Correct that.") is True
    assert is_correct_trigger("correct this") is True


def test_trigger_negatives():
    assert is_correct_trigger("correct the spelling") is False
    assert is_correct_trigger("that is correct") is False
    assert is_correct_trigger("hello world") is False
    assert is_correct_trigger("") is False


# --- selection grammar ----------------------------------------------------

def test_choose_numeric():
    assert parse_selection("choose 2") == {"action": "choose", "index": 2}


def test_choose_word():
    assert parse_selection("choose two") == {"action": "choose", "index": 2}
    assert parse_selection("pick three") == {"action": "choose", "index": 3}


def test_bare_number():
    assert parse_selection("two") == {"action": "choose", "index": 2}
    assert parse_selection("3") == {"action": "choose", "index": 3}


def test_cancel():
    assert parse_selection("cancel") == {"action": "cancel"}
    assert parse_selection("never mind") == {"action": "cancel"}


def test_freehand_returns_none():
    assert parse_selection("hello world") is None
    assert parse_selection("choose elephant") is None
    assert parse_selection("") is None


@pytest.mark.parametrize("text", [
    "Correct, that.", "Correct. That.", "Correct that...", "Correct... that!", "correct - this",
])
def test_trigger_survives_punctuation_from_a_pause(text):
    """Whisper writes a pause as punctuation; the command was typed instead."""
    assert is_correct_trigger(text) is True


@pytest.mark.parametrize("text", [
    "Correct, that is right.", "Yes, correct that.", "Correct. That works for me.", "Correct.",
])
def test_ordinary_sentences_are_not_the_trigger(text):
    assert is_correct_trigger(text) is False


def test_selection_survives_punctuation_from_a_pause():
    assert parse_selection("Choose, two.") == {"action": "choose", "index": 2}
    assert parse_selection("Never, mind.") == {"action": "cancel"}
    assert parse_selection("San Lorenzo Drive.") is None
