"""Spoken quotation marks. The inputs are what Whisper actually returned, or close to it."""

import pytest

from wispr_dragon.correction.dictionary import UserDictionary
from wispr_dragon.correction.post_processor import PostProcessor


@pytest.fixture
def process(tmp_path):
    return PostProcessor(UserDictionary(path=tmp_path / "d.json")).process


@pytest.mark.parametrize("heard, typed", [
    ("Quote I don't like this end quote.", '"I don\'t like this."'),
    ("Quote, I don't like this, end quote.", '"I don\'t like this."'),
    ("Quote, I don't like this, unquote.", '"I don\'t like this."'),
    ("Quote I don't like this end quote", '"I don\'t like this"'),
    ("Open quote. I don't like this. Close quote.", '"I don\'t like this."'),
    ("Open quotes, hello, close quotes.", '"Hello."'),
    ("She said, quote, I don't like this, end quote, and then she left.",
     'She said, "I don\'t like this," and then she left.'),
    ("She said quote I don't like this end quote and left.",
     'She said "I don\'t like this" and left.'),
    ("She asked, quote, are you coming, question mark, end quote.",
     'She asked, "are you coming?"'),
    ("Did she say quote yes end quote?", 'Did she say "yes"?'),
    ("Quote one end quote and quote two end quote.", '"One" and "two."'),
    ("I got a quote and she said quote yes end quote.", 'I got a quote and she said "yes."'),
])
def test_quote_commands(process, heard, typed):
    assert process(heard) == typed


@pytest.mark.parametrize("text", [
    "I got a quote for the kitchen.",
    "Please quote me on that.",
    "The quote unquote expert was wrong.",
])
def test_quote_as_an_ordinary_word(process, text):
    assert process(text) == text


def test_quotation_dictated_in_several_presses(process):
    assert process("Open quote. It was late.") == '"It was late.'
    assert process("and we left. Close quote.") == 'and we left."'
