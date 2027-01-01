"""Dictation goes only where it was started, and never runs a command."""

import pytest

from wispr_dragon.client import app as app_mod
from wispr_dragon.client import win_focus
from wispr_dragon.client.app import WisprDragonClient
from wispr_dragon.client.text_context import TextContext

EDITOR = win_focus.Window(1, "notepad.exe", "Notepad")
BROWSER = win_focus.Window(2, "msedge.exe", "Chrome_WidgetWin_1")
TERMINAL = win_focus.Window(3, "WindowsTerminal.exe", "CASCADIA_HOSTING_WINDOW_CLASS")


class Injector:
    available = True
    method = "paste"

    def __init__(self):
        self.injected, self.replaced = [], []

    def inject(self, text):
        self.injected.append(text)
        return True

    def replace_last(self, old_len, text):
        self.replaced.append((old_len, text))
        return True


class Link:
    transcript_id = None


class Tray:
    def __init__(self):
        self.held, self.notes = False, []

    def set_held(self, waiting):
        self.held = waiting

    def notify(self, title, message):
        self.notes.append(title)


class Reader:
    context = None

    def warm_up(self):
        pass

    def read(self):
        return self.context


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """A client, plus ``focus(window)`` and ``say(text, into=window)``."""
    client = WisprDragonClient(config_path=tmp_path / "config.json")
    client.injector, client.ws_client = Injector(), Link()
    client.tray, client.context_reader = Tray(), Reader()
    client._call_later = lambda delay, callback: None  # checks are driven by hand
    state = {"window": EDITOR, "now": 0.0, "n": 0}
    monkeypatch.setattr(win_focus, "foreground", lambda: state["window"])
    monkeypatch.setattr(win_focus, "modifiers_down", lambda: state.get("alt", False))
    monkeypatch.setattr(app_mod, "_monotonic", lambda: state["now"])

    def say(text, then=None):
        state["n"] += 1
        client._remember_target(str(state["n"]))
        if then is not None:
            state["window"] = then
        client.ws_client.transcript_id = str(state["n"])
        client._on_transcript(text)

    client.say, client.state = say, state
    return client


def settle(client):
    client._check_held()
    client._check_held(client.state["window"])


def test_same_window_pastes(desk):
    desk.say("Hello.")
    assert desk.injector.injected == ["Hello. "] and not desk.tray.held


def test_switching_windows_holds_then_pastes_on_return(desk):
    desk.say("One.", then=BROWSER)
    desk.state["window"] = EDITOR
    desk.say("Two.", then=BROWSER)
    assert desk.tray.held and desk.tray.notes == ["Dictation is waiting"]
    settle(desk)
    assert desk.injector.injected == [], "never into the other window"
    desk.state["window"] = EDITOR
    settle(desk)
    assert desk.injector.injected == ["One. Two. "]
    assert not desk.tray.held and desk._held == []


def test_waits_for_alt_tab_to_be_released(desk):
    desk.say("One.", then=BROWSER)
    desk.state.update(window=EDITOR, alt=True)
    settle(desk)
    assert desk.injector.injected == []
    desk.state["alt"] = False
    settle(desk)
    assert desk.injector.injected == ["One. "]


def test_old_dictation_is_no_longer_pasted_but_can_be_copied(desk):
    desk.say("One.", then=BROWSER)
    desk.state.update(window=EDITOR, now=1000.0)
    settle(desk)
    assert desk.injector.injected == [] and desk.tray.held
    assert desk.take_held() == "One." and not desk.tray.held


def test_waiting_text_comes_before_new_text(desk):
    desk.say("One.", then=BROWSER)
    desk.state["window"] = EDITOR
    desk.say("Two.")
    assert desk.injector.injected == ["One. ", "Two. "]


def test_can_be_turned_off(desk):
    desk.config["stay_in_window"] = False
    desk.say("One.", then=BROWSER)
    assert desk.injector.injected == ["One. "]


def test_unknown_start_window_pastes_as_before(desk):
    desk.state["window"] = None
    desk.say("One.", then=BROWSER)
    assert desk.injector.injected == ["One. "]


def test_terminal_never_gets_a_line_break(desk):
    desk.state["window"] = TERMINAL
    desk.say("git status\nrm file\n")
    assert desk.injector.injected == ["git status rm file "]
    assert desk.tray.notes == ["Line breaks removed"]
    desk.say("\n")
    assert len(desk.injector.injected) == 1


def test_terminal_inside_an_editor_is_protected_too(desk):
    desk.config["fit_to_cursor"] = False
    desk.context_reader.context = TextContext(terminal=True)
    desk.say("git status\nrm file")
    assert desk.injector.injected == ["git status rm file "]


def test_correction_keeps_the_spacing(desk):
    desk.context_reader.context = TextContext("I went to the", " store")
    desk.say("Grocery.")
    assert desk.injector.injected == [" grocery"]
    assert desk._last_injection_text == "grocery" and desk._last_injection_len == 8

    class Dialog:
        def result_correction(self):
            return "hardware", False

        def deleteLater(self):  # noqa: N802 - Qt name
            pass

    desk._on_correction_finished(Dialog(), "grocery", 1)
    assert desk.injector.replaced == [(8, " hardware")]


def test_fitting_can_be_turned_off(desk):
    desk.config["fit_to_cursor"] = False
    desk.context_reader.context = TextContext("the", " store")
    desk.say("Grocery.")
    assert desk.injector.injected == ["Grocery. "]
