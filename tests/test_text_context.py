"""Fitting dictation to the cursor (pure rules; no Windows needed)."""

import pytest

from wispr_dragon.client.text_context import ContextReader, TextContext, fit


def pasted(text, before, after=""):
    return fit(text, TextContext(before, after)).payload


def test_the_word_lands_between_its_neighbours():
    assert pasted("Grocery.", "I went to the", " store today.") == " grocery"


@pytest.mark.parametrize("text, before, after, expected", [
    # Nothing around the cursor, or a new sentence: unchanged.
    ("Hello there.", "", "", "Hello there. "),
    ("Next one.", "First one. ", "", "Next one. "),
    ("Next one.", "First one.", "", " Next one. "),
    ("Next one.", "First line\r", "", "Next one. "),
    ("Really?", "He asked.", " Then left.", " Really?"),
    # Mid-sentence.
    ("Grocery.", "the ", "store", "grocery "),
    ("Grocery.", "the ", "", "grocery. "),
    ("Milk, eggs.", "buy ", ", and bread", "milk, eggs"),
    ("It's fine.", "I think ", "", "it's fine. "),
    ("A new car.", "I want ", "", "a new car. "),
    # The sentence after the cursor is a new one: keep the full stop.
    ("Another one.", "One. ", "Third one.", "Another one. "),
    ("Another one.", "One. ", " Third one.", "Another one."),
    # Wait, really... is not a full stop.
    ("Well...", "and ", "then", "well... "),
    # Names, "I", acronyms and mixed case keep their capitals.
    ("I agree.", "and ", "", "I agree. "),
    ("I'm here.", "and ", "", "I'm here. "),
    ("Monday works.", "so ", "", "Monday works. "),
    ("San Lorenzo Drive.", "on ", "", "San Lorenzo Drive. "),
    ("NASA called.", "then ", "", "NASA called. "),
    ("GitHub is down.", "because ", "", "GitHub is down. "),
    ("The Smith report.", "read ", "", "the Smith report. "),
    # Brackets, quotes, joined words and punctuation.
    ("Yes.", "(", ")", "Yes"),
    ("Yes.", 'He said "', '"', "Yes."),
    ("Yes.", 'He said "no"', "", " yes. "),
    (", however", "fine", "", ", however "),
    ("Known.", "well-", "", "known. "),
    ("World\n", "Hello ", "", "world\n"),
    ("End.", "the ", "\r\nNext line", "end. "),
    ("Node.js works.", "so ", "", "Node.js works. "),
])
def test_fit(text, before, after, expected):
    assert pasted(text, before, after) == expected


@pytest.mark.parametrize("text, expected", [
    ("Hello.", "Hello. "), ("Hello.\n", "Hello.\n"), ("\n", "\n"),
])
def test_without_context_it_pastes_as_before(text, expected):
    assert fit(text, None).payload == expected


def test_reader_is_silent_where_it_cannot_read(monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    reader = ContextReader()
    reader.warm_up()
    assert reader.read() is None


def test_a_stuck_app_costs_one_timeout(monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    reader = ContextReader()
    monkeypatch.setattr(reader, "_work", lambda: None)  # never answers
    assert reader.read(timeout=0.01) is None
    assert reader._submit() is None, "later reads return at once"
