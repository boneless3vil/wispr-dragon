"""Pure settings logic: validation (client/settings.py) and hotkey naming,
validation, capture-naming and matching (client/hotkey.py). No Qt, no pynput:
a small fake stands in for ``pynput.keyboard`` where a key object is needed."""

from __future__ import annotations

import enum
import sys
import types

import pytest

import threading

from wispr_dragon.client import hotkey as hotkey_mod
from wispr_dragon.client.hotkey import (
    Hotkey,
    HotkeyCapture,
    HotkeyMode,
    hotkey_label,
    hotkey_presets,
    is_character_hotkey,
    key_to_name,
    suppresses_hotkey,
    validate_hotkey,
)
from wispr_dragon.client.settings import normalize_settings, validate_settings

GOOD = {"server_url": "ws://192.168.1.10:8765", "api_key": "k", "device": None,
        "hotkey": "ctrl_r", "mode": "toggle", "allow_injected_hotkey": True,
        "inject_method": "paste"}


# --- fake pynput.keyboard (mirrors pynput's KeyCode equality) -----------------

class FakeKeyCode:
    def __init__(self, vk=None, char=None, scan=None):
        self.vk, self.char, self._scan = vk, char, scan

    @classmethod
    def from_vk(cls, vk, **kw):
        return cls(vk=vk, **kw)

    @classmethod
    def from_char(cls, char):
        return cls(char=char)

    def __eq__(self, other):
        if not isinstance(other, FakeKeyCode):
            return False
        if self.char is not None and other.char is not None:
            return self.char == other.char
        return self.vk == other.vk and self._scan == other._scan

    def __hash__(self):
        return hash((self.vk, self.char, self._scan))


class FakeKey(enum.Enum):
    ctrl_r = FakeKeyCode(vk=0xA3, scan="ext")
    alt_r = FakeKeyCode(vk=0xA5, scan="ext")
    alt_gr = FakeKeyCode(vk=0xA5)
    esc = FakeKeyCode(vk=0x1B)
    scroll_lock = FakeKeyCode(vk=0x91)


class FakeListener:
    def __init__(self, on_press=None, on_release=None, **options):
        self.on_press, self.on_release = on_press, on_release
        self.options = options  # e.g. win32_event_filter (on real Windows)
        self.started = self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


KB = types.SimpleNamespace(Key=FakeKey, KeyCode=FakeKeyCode, Listener=FakeListener)


@pytest.fixture
def fake_pynput(monkeypatch):
    pkg = types.ModuleType("pynput")
    pkg.keyboard = KB
    monkeypatch.setitem(sys.modules, "pynput", pkg)
    monkeypatch.setitem(sys.modules, "pynput.keyboard", KB)
    return KB


# --- validate_settings --------------------------------------------------------

def test_valid_settings_pass():
    assert validate_settings(GOOD, "win32") == []


def test_unknown_keys_and_legacy_device_index_are_fine():
    assert validate_settings({**GOOD, "device": 1, "future_option": [1, 2]}, "win32") == []


@pytest.mark.parametrize("change, fragment", [
    ({"api_key": " "}, "API key"),
    ({"server_url": "http://h:1"}, "ws://"),
    ({"device": True}, "Microphone"),
    ({"hotkey": "hyper_left"}, "Hotkey"),
    ({"mode": "hold"}, "mode"),
    ({"allow_injected_hotkey": "yes"}, "allow_injected_hotkey"),
])
def test_invalid_settings_are_reported(change, fragment):
    errors = validate_settings({**GOOD, **change}, "win32")
    assert len(errors) == 1 and fragment in errors[0]


def test_defaults_fill_missing_optional_keys():
    assert validate_settings({"server_url": "ws://h:1", "api_key": "k"}, "linux") == []


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_odd_text_output_values_never_block_save(platform):
    """A Windows config read on Linux/macOS (legacy path) can hold values the
    window has no controls for there; they must not disable Save."""
    cfg = {**GOOD, "inject_method": "Paste", "paste_settle_ms": 3000}
    assert validate_settings(cfg, platform) == []
    assert validate_settings(normalize_settings(cfg, platform), platform) == []


@pytest.mark.parametrize("raw, method", [
    ("Paste", "paste"), (" SENDINPUT ", "sendinput"), ("telepathy", "paste"), (None, "paste"),
])
def test_windows_normalises_the_method_like_the_injector(raw, method):
    assert normalize_settings({"inject_method": raw}, "win32")["inject_method"] == method


@pytest.mark.parametrize("raw, expected", [
    (3000, 2000), (-5, 0), (600.4, 600), ("300", 300), ("soon", None), (True, None),
    (float("nan"), None),
])
def test_windows_clamps_the_settle_delay_like_the_injector(raw, expected):
    out = normalize_settings({"paste_settle_ms": raw}, "win32")
    assert out.get("paste_settle_ms") == expected


def test_text_output_keys_are_untouched_off_windows():
    cfg = {"inject_method": "Paste", "paste_settle_ms": 3000, "other": 1}
    assert normalize_settings(cfg, "linux") == cfg
    assert normalize_settings(cfg, "darwin") == cfg


# --- hotkey names ------------------------------------------------------------

@pytest.mark.parametrize("name", ["ctrl_r", "scroll_lock", "pause", "f13", "f24",
                                  "numpad_plus", "<107>", "a", "  CTRL_R "])
def test_windows_hotkeys_validate(name):
    assert validate_hotkey(name, "win32") == (True, "")


def test_platform_specific_keys():
    assert validate_hotkey("f24", "linux")[0] is False, "pynput's X11 backend stops at F20"
    assert validate_hotkey("scroll_lock", "darwin")[0] is False
    ok, msg = validate_hotkey("numpad_plus", "linux")
    assert not ok and "Numpad" in msg
    assert validate_hotkey("numpad_plus", "darwin") == (True, "")


@pytest.mark.parametrize("bad", ["", "hyper", "<0>", "<abc>", "ctrl+v"])
def test_bad_hotkeys_are_rejected(bad):
    assert validate_hotkey(bad, "win32")[0] is False


def test_presets_cover_the_dragon_and_macro_keys_per_platform():
    win = dict(hotkey_presets("win32"))
    assert win["ctrl_r"] == "Right Ctrl" and win["numpad_plus"] == "Numpad +"
    assert {"scroll_lock", "pause", "f13", "f24"} <= set(win)
    # Right Alt alone opens menus / KeyTips: capture-only, still valid.
    assert "alt_r" not in win and validate_hotkey("alt_r", "win32")[0]
    linux = dict(hotkey_presets("linux"))
    assert "numpad_plus" not in linux and "f21" not in linux and "scroll_lock" in linux
    mac = dict(hotkey_presets("darwin"))
    assert "scroll_lock" not in mac and "pause" not in mac and "numpad_plus" in mac
    for platform in ("win32", "linux", "darwin"):
        for name, _ in hotkey_presets(platform):
            assert validate_hotkey(name, platform)[0], (platform, name)


def test_labels():
    assert hotkey_label("ctrl_r") == "Right Ctrl"
    assert hotkey_label("f13") == "F13"
    assert hotkey_label("<96>", "win32") == "Numpad 0"
    assert hotkey_label("<200>", "win32") == "Key code 200"
    assert hotkey_label("media_next") == "Media Next"
    assert is_character_hotkey("a") and not is_character_hotkey("f8")


# --- capture naming (key_to_name) ---------------------------------------------

def test_special_keys_are_named_by_pynput_name():
    assert key_to_name(FakeKey.ctrl_r, KB, "win32") == "ctrl_r"
    assert key_to_name(FakeKey.scroll_lock, KB, "linux") == "scroll_lock"


def test_windows_right_alt_is_stored_as_alt_r():
    """pynput reports Right Alt as alt_gr on Windows; both mean VK_RMENU."""
    assert key_to_name(FakeKey.alt_gr, KB, "win32") == "alt_r"
    assert key_to_name(FakeKey.alt_gr, KB, "linux") == "alt_gr"


def test_numpad_keys_are_named_by_code_not_character():
    numpad_plus = FakeKeyCode(vk=0x6B, char="+", scan=78)
    numpad_one = FakeKeyCode(vk=0x61, char="1", scan=79)
    assert key_to_name(numpad_plus, KB, "win32") == "numpad_plus"
    assert key_to_name(numpad_one, KB, "win32") == "<97>"
    assert key_to_name(FakeKeyCode(vk=69, char="+"), KB, "darwin") == "numpad_plus"


def test_character_and_code_only_keys():
    assert key_to_name(FakeKeyCode(vk=0x41, char="A"), KB, "win32") == "a"
    assert key_to_name(FakeKeyCode(vk=0xFF), KB, "win32") == "<255>"
    assert key_to_name(FakeKeyCode(vk=0x20, char=" "), KB, "win32") == "<32>"
    assert key_to_name(None, KB, "win32") is None


# --- Hotkey matching with a fake pynput ---------------------------------------

def _started(name, platform, events):
    hk = Hotkey(key_name=name, on_active_changed=events.append, platform=platform)
    hk.start()
    return hk


def test_numpad_hotkey_matches_numpad_not_main_keyboard_plus(fake_pynput):
    events = []
    hk = _started("numpad_plus", "win32", events)
    hk._on_press_event(FakeKeyCode(vk=0xBB, char="+", scan=13))  # Shift+= on the main row
    assert events == []
    hk._on_press_event(FakeKeyCode(vk=0x6B, char="+", scan=78))  # numpad +
    hk._on_release_event(FakeKeyCode(vk=0x6B, char="+", scan=78))
    assert events == [True, False]


def test_alt_r_hotkey_fires_on_windows_alt_gr_events(fake_pynput):
    events = []
    hk = _started("alt_r", "win32", events)
    hk._on_press_event(FakeKey.alt_gr)
    assert events == [True]
    other = []
    linux = _started("alt_r", "linux", other)
    linux._on_press_event(FakeKey.alt_gr)
    assert other == [], "no aliasing where they are different keys"


def test_suspended_hotkey_ignores_presses_but_not_releases(fake_pynput):
    events = []
    hk = _started("ctrl_r", "win32", events)
    hk._on_press_event(FakeKey.ctrl_r)      # held before the capture began
    hk.set_suspended(True)
    hk._on_release_event(FakeKey.ctrl_r)    # PTT must not stick on
    hk._on_press_event(FakeKey.ctrl_r)      # the captured press: ignored
    assert events == [True, False]
    hk.set_suspended(False)
    hk._on_release_event(FakeKey.ctrl_r)
    hk._on_press_event(FakeKey.ctrl_r)
    assert events == [True, False, True]


def test_allow_injected_can_change_live(fake_pynput):
    events = []
    hk = _started("ctrl_r", "win32", events)
    hk._on_press_event(FakeKey.ctrl_r, True)
    assert events == []
    hk.set_allow_injected(True)
    hk._on_press_event(FakeKey.ctrl_r, True)
    assert events == [True] and hk.allow_injected


def test_unknown_hotkey_fails_before_a_listener_starts(fake_pynput):
    hk = Hotkey(key_name="hyper", platform="win32")
    with pytest.raises(ValueError):
        hk.start()
    assert hk._listener is None


def test_capture_reports_the_first_key_and_stops(fake_pynput):
    cap = HotkeyCapture(platform="win32")
    cap.start()
    listener = cap._listener
    assert listener.started
    assert listener.on_press(FakeKeyCode(vk=0x6B, char="+", scan=78)) is False
    assert cap.done.is_set() and cap.result == "numpad_plus"
    listener.on_press(FakeKey.esc)  # later presses don't overwrite it
    assert cap.result == "numpad_plus"
    cap.cancel()
    assert listener.stopped



# --- Windows: the hotkey's own key is kept from other apps -----------------------

def test_which_hotkeys_are_suppressed():
    for name in ("numpad_plus", "<97>", "scroll_lock", "pause", "f13", "a", "caps_lock"):
        assert suppresses_hotkey(name, "win32"), name
    for name in ("ctrl_r", "alt_r", "alt_gr", "shift_l", "cmd", "space", "enter", "esc"):
        assert not suppresses_hotkey(name, "win32"), name
    assert not suppresses_hotkey("numpad_plus", "darwin")
    assert not suppresses_hotkey("f13", "linux")


class _Suppressed(Exception):
    pass


class _HookListener(FakeListener):
    def suppress_event(self):
        raise _Suppressed()


class _Raw:
    """A KBDLLHOOKSTRUCT as pynput's win32_event_filter receives it."""

    def __init__(self, vk, injected=False):
        self.vkCode = vk
        self.flags = 0x10 if injected else 0


DOWN, UP = 0x0100, 0x0101


def _filtered(fake_pynput, name="numpad_plus", **kw):
    """A started Windows hotkey and its event filter (driven by hand here)."""
    events = []
    hk = Hotkey(key_name=name, on_active_changed=events.append, platform="win32", **kw)
    hk.start()
    hk._listener = _HookListener()
    hk._suppress_vk = hk._win32_vk()
    return hk, hk._make_win32_filter(), events


def _feed(event_filter, msg, raw) -> bool:
    """True if the event was suppressed."""
    try:
        event_filter(msg, raw)
    except _Suppressed:
        return True
    return False


def test_numpad_plus_is_acted_on_and_swallowed(fake_pynput):
    hk, event_filter, events = _filtered(fake_pynput)
    assert hk._suppress_vk == 0x6B
    assert _feed(event_filter, DOWN, _Raw(0x6B)) is True
    assert _feed(event_filter, DOWN, _Raw(0x6B)) is True, "auto-repeat swallowed too"
    assert _feed(event_filter, UP, _Raw(0x6B)) is True
    assert events == [True, False]
    assert _feed(event_filter, DOWN, _Raw(0xBB)) is False, "other keys pass"


def test_software_triggers_are_swallowed_only_when_allowed(fake_pynput):
    hk, event_filter, events = _filtered(fake_pynput)
    # Not allowed: passes through untouched; the normal path ignores it.
    assert _feed(event_filter, DOWN, _Raw(0x6B, injected=True)) is False
    assert events == []
    hk.set_allow_injected(True)  # VoiceAttack and friends
    assert _feed(event_filter, DOWN, _Raw(0x6B, injected=True)) is True
    assert _feed(event_filter, UP, _Raw(0x6B, injected=True)) is True
    assert events == [True, False]


def test_presses_during_capture_pass_through(fake_pynput):
    hk, event_filter, events = _filtered(fake_pynput)
    hk.set_suspended(True)
    assert _feed(event_filter, DOWN, _Raw(0x6B)) is False, "settings is capturing it"
    assert events == []


def test_modifier_and_editing_hotkeys_get_no_filter(fake_pynput, monkeypatch):
    monkeypatch.setattr(hotkey_mod.sys, "platform", "win32")
    created = []

    class Recording(FakeListener):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            created.append(kwargs)

    monkeypatch.setattr(KB, "Listener", Recording)
    for name in ("ctrl_r", "alt_r"):
        Hotkey(key_name=name, platform="win32").start()
    Hotkey(key_name="scroll_lock", platform="win32").start()
    assert ["win32_event_filter" in kw for kw in created] == [False, False, True]


# --- "Press a key" must not turn dictation on -------------------------------------

def test_a_key_held_through_the_end_of_a_capture_is_not_a_press(fake_pynput):
    """Settings un-suspends ~50 ms after the capture while the key is still
    down; the OS auto-repeat (~500 ms later) must not read as a fresh press —
    in toggle mode it used to leave the mic hot."""
    events = []
    hk = Hotkey(key_name="ctrl_r", mode=HotkeyMode.TOGGLE,
                on_active_changed=events.append, platform="win32")
    hk.start()
    hk.set_suspended(True)
    hk._on_press_event(FakeKey.ctrl_r)    # the captured press
    hk.set_suspended(False)               # capture over, key still held
    hk._on_press_event(FakeKey.ctrl_r)    # auto-repeat
    hk._on_press_event(FakeKey.ctrl_r)
    assert events == [] and hk.active is False
    hk._on_release_event(FakeKey.ctrl_r)
    assert events == []
    hk._on_press_event(FakeKey.ctrl_r)    # a real press afterwards works
    assert events == [True]


# --- listener health ------------------------------------------------------------

class _DeadListener(threading.Thread):
    """A pynput-like listener whose thread dies before it gets ready."""

    _ready = False

    def run(self):
        pass

    def stop(self):
        pass


def test_a_listener_that_dies_on_start_is_an_error(fake_pynput, monkeypatch):
    monkeypatch.setattr(KB, "Listener", lambda **kw: _DeadListener())
    hk = Hotkey(key_name="scroll_lock", platform="linux")
    with pytest.raises(RuntimeError, match="stopped right after starting"):
        hk.start()
    assert hk._listener is None
    with pytest.raises(RuntimeError):
        HotkeyCapture(platform="linux").start()
