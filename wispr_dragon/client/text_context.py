"""Fits dictated text to the cursor: spacing, capital letter, full stop.

:func:`fit` is the pure rule set. :class:`ContextReader` asks Windows UI
Automation for a few characters on either side of the cursor. What it reads is
used for that one paste only: never stored, logged or sent anywhere.
"""

from __future__ import annotations

import contextlib
import logging
import queue
import re
import sys
import threading
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

_BEFORE_CHARS = 200
_AFTER_CHARS = 20
_READ_TIMEOUT_S = 0.3

_OPENERS = "([{<“‘«"
_JOINERS = "-–—/\\_@#$~=+*&|`"  # nothing is added after these
_CLOSERS = ".,;:!?)]}>”’»%…"
_SENTENCE_END = ".!?:…"
# Capitalised wherever they stand, so never lower-cased mid-sentence.
_ALWAYS_CAPITAL = frozenset((
    "i monday tuesday wednesday thursday friday saturday sunday january february april "
    "june july august september october november december christmas easter thanksgiving "
    "english spanish french german italian chinese japanese american british canadian "
    "european african asian mexican internet"
).split())


@dataclass(frozen=True)
class TextContext:
    """Text on either side of the cursor (or of the selection to replace)."""

    before: str = ""
    after: str = ""
    terminal: bool = False  # a terminal inside another app, e.g. VS Code


@dataclass(frozen=True)
class Fitted:
    """``lead + text + trail`` is what gets pasted."""

    text: str
    lead: str = ""
    trail: str = ""

    @property
    def payload(self) -> str:
        return self.lead + self.text + self.trail


def _plain_trail(text: str) -> str:
    # So consecutive phrases don't run together — but not after a dictated
    # newline/tab (it would start the next line with a stray space).
    return "" if text[-1:].isspace() else " "


def _opens_quote(before: str) -> bool:
    """``before`` ends in a straight quote that opens a quotation."""
    line = re.split(r"[\r\n]", before)[-1]
    if line.endswith('"'):
        return line.count('"') % 2 == 1
    return line.endswith("'") and (len(line) == 1 or not line[-2].isalnum())


def _starts_sentence(before: str) -> bool:
    text = before.rstrip(" \t\xa0").rstrip(_OPENERS + "\"'”’»)]").rstrip(" \t\xa0")
    return not text or text[-1] in _SENTENCE_END + "\r\n\v\f•"


def _lower_first(text: str) -> str:
    """Lower-case the first word, unless it looks like a name or "I"."""
    match = re.match(r"([A-Z])([a-z]*)(['’][a-z]+)?(?!\w|\.\w)", text)
    if not match:
        return text  # acronym, mixed case, number, punctuation…
    word = (match[1] + match[2]).lower()
    if word in _ALWAYS_CAPITAL:
        return text
    if word not in _COMMON_STARTS and re.match(r" [A-Z][a-z]", text[match.end():]):
        return text  # "San Lorenzo", "John Smith"
    return text[0].lower() + text[1:]


# Words that can precede a name without being part of it ("The Smith report").
_COMMON_STARTS = frozenset((
    "a an the and or but so if in on at to of for from with by my your his her its our "
    "their this that these those when while because then as is are was were"
).split())


def fit(text: str, context: Optional[TextContext]) -> Fitted:
    """Adjust ``text`` to what surrounds the cursor.

    With no context (the app doesn't share its text) the result is what was
    always pasted: the text plus a space.
    """
    if context is None or not text.strip():
        return Fitted(text, trail=_plain_trail(text))
    before, after = context.before, context.after

    lead = ""
    prev = before[-1:]
    if (prev and not prev.isspace() and not text[0].isspace()
            and text[0] not in _CLOSERS
            and prev not in _OPENERS + _JOINERS and not _opens_quote(before)):
        lead = " "
    if not (_starts_sentence(before) or prev in ("“", "«") or _opens_quote(before)):
        text = _lower_first(text)

    line_after = re.split(r"[\r\n\v\f]", after, maxsplit=1)[0]
    rest = line_after.lstrip(" \t\xa0")
    if not rest:  # end of the line: room for the next phrase
        return Fitted(text, lead, _plain_trail(text) if not line_after else "")
    # The sentence goes on after the cursor, so it doesn't end here.
    if (rest[0].islower() or rest[0] in _CLOSERS) and re.search(r"[^.]\.$", text):
        text = text[:-1]
    joined = line_after[0].isspace() or line_after[0] in _CLOSERS + "\"'" + "-–—/"
    return Fitted(text, lead, "" if joined or text[-1:].isspace() else " ")


class ContextReader:
    """Reads the text around the cursor on a thread of its own.

    An app that is slow to answer costs at most ``timeout`` seconds and is then
    treated as not sharing its text; while it is stuck, later reads return at
    once.
    """

    def __init__(self) -> None:
        self._requests: queue.Queue = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._busy = threading.Event()

    def _submit(self) -> Optional[queue.Queue]:
        if sys.platform != "win32" or self._busy.is_set():
            return None
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._work, name="wispr-text-context", daemon=True)
            self._thread.start()
        reply: queue.Queue = queue.Queue()
        self._busy.set()
        self._requests.put(reply)
        return reply

    def warm_up(self) -> None:
        """Start a read and ignore it. Browsers switch their accessibility
        support on at the first request, so make it while the user speaks."""
        self._submit()

    def read(self, timeout: float = _READ_TIMEOUT_S) -> Optional[TextContext]:
        reply = self._submit()
        if reply is None:
            return None
        try:
            return reply.get(timeout=timeout)
        except queue.Empty:
            logger.debug("The focused app was too slow to share its text")
            return None

    def _work(self) -> None:  # pragma: no cover - Windows only
        automation = None
        try:
            automation = _create_automation()
            logger.info("Cursor-aware pasting is ready")
        except Exception as e:
            logger.warning("Cursor-aware pasting is unavailable (%s); pasting plainly", e)
        while True:
            reply = self._requests.get()
            result = None
            try:
                if automation is not None:
                    result = _read_focused(*automation)
            except Exception as e:
                # The type only: a COM error can quote the app.
                logger.debug("No text context (%s)", type(e).__name__)
            finally:
                self._busy.clear()
                reply.put(result)


def _create_automation():  # pragma: no cover - Windows only
    # comtypes initialises COM for the importing thread, in the mode given here;
    # asking for another mode afterwards fails.
    sys.coinit_flags = 0  # type: ignore[attr-defined]  # COINIT_MULTITHREADED
    import comtypes
    import comtypes.client

    with contextlib.suppress(OSError):  # already imported by another thread
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    comtypes.client.GetModule("UIAutomationCore.dll")
    from comtypes.gen import UIAutomationClient as uia

    automation = comtypes.client.CreateObject(uia.CUIAutomation8, interface=uia.IUIAutomation2)
    automation.ConnectionTimeout = automation.TransactionTimeout = 1000
    return automation, uia


def _read_focused(automation, uia) -> Optional[TextContext]:  # pragma: no cover - Windows only
    element = automation.GetFocusedElement()
    return _read_element(element, uia) if element else None


def _read_element(element, uia) -> Optional[TextContext]:  # pragma: no cover - Windows only
    if element.CurrentIsPassword:
        return None
    if "xterm" in (element.CurrentClassName or "").lower():
        return TextContext(terminal=True)
    pattern = element.GetCurrentPattern(uia.UIA_TextPatternId)
    if not pattern:
        return None
    pattern = pattern.QueryInterface(uia.IUIAutomationTextPattern)
    selection = pattern.GetSelection()
    if not selection or not selection.Length:
        return None
    selected = selection.GetElement(0)
    start, end = uia.TextPatternRangeEndpoint_Start, uia.TextPatternRangeEndpoint_End
    # In browsers a range can run past the text box into the rest of the page.
    box = pattern.DocumentRange
    if (selected.CompareEndpoints(start, box, start) < 0
            or selected.CompareEndpoints(end, box, end) > 0):
        return None

    before = selected.Clone()
    before.MoveEndpointByRange(end, selected, start)
    before.MoveEndpointByUnit(start, uia.TextUnit_Character, -_BEFORE_CHARS)
    if before.CompareEndpoints(start, box, start) < 0:
        before.MoveEndpointByRange(start, box, start)
    after = selected.Clone()
    after.MoveEndpointByRange(start, selected, end)
    after.MoveEndpointByUnit(end, uia.TextUnit_Character, _AFTER_CHARS)
    if after.CompareEndpoints(end, box, end) > 0:
        after.MoveEndpointByRange(end, box, end)
    return TextContext(
        (before.GetText(_BEFORE_CHARS * 2) or "").replace("\ufffc", ""),
        (after.GetText(_AFTER_CHARS * 2) or "").replace("\ufffc", ""),
    )
