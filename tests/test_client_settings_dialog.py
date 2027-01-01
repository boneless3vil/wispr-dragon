"""Offscreen Qt tests for the client Settings window (client/settings_dialog.py).

Real widgets, headless via QT_QPA_PLATFORM=offscreen; skipped without PyQt6.
Devices, the connection tester, the apply callback and key capture are fakes,
so nothing touches PortAudio, pynput or the network.
"""

from __future__ import annotations

import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtCore import QEvent, Qt  # noqa: E402
from PyQt6.QtGui import QKeyEvent  # noqa: E402
from PyQt6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QLineEdit  # noqa: E402

from wispr_dragon.client.audio_devices import DeviceSnapshot  # noqa: E402
from wispr_dragon.client.settings import ApplyResult  # noqa: E402
from wispr_dragon.client.settings_dialog import SettingsDialog  # noqa: E402
from wispr_dragon.client.setup_dialog import SetupDialog  # noqa: E402

ANTLION = "Microphone (Antlion USB Microphone)"
INTEL = "Microphone Array (Intel\xae Smart Sound Technology for Digital Microphones)"
WIN = DeviceSnapshot(
    devices=(
        {"name": "Microsoft Sound Mapper - Input", "hostapi": 0, "max_input_channels": 2},
        {"name": ANTLION[:31], "hostapi": 0, "max_input_channels": 1},
        {"name": INTEL[:31], "hostapi": 0, "max_input_channels": 2},
        {"name": ANTLION, "hostapi": 1, "max_input_channels": 1},
        {"name": INTEL, "hostapi": 1, "max_input_channels": 2},
    ),
    hostapis=({"name": "MME"}, {"name": "Windows DirectSound"}),
    default_input=1,
)
BASE = {"server_url": "ws://192.168.1.10:8765", "api_key": "secret", "device": 1,
        "mode": "toggle", "hotkey": "ctrl_r", "allow_injected_hotkey": True,
        "inject_method": "paste", "sample_rate": 16000, "future_option": [1, 2]}


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def make(qapp):
    made = []

    def _make(config=None, **kwargs):
        kwargs.setdefault("platform", "win32")
        kwargs.setdefault("devices", WIN)
        dlg = SettingsDialog({**BASE, **(config or {})}, **kwargs)
        made.append(dlg)
        return dlg

    yield _make
    for dlg in made:
        dlg.deleteLater()
    qapp.processEvents()


def _pump(qapp, predicate, timeout=3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _save_btn(dlg):
    return dlg.buttons.button(QDialogButtonBox.StandardButton.Save)


# --- layout + loading -----------------------------------------------------------

def test_opens_on_connection_with_all_sections(make):
    dlg = make()
    assert [dlg.tabs.tabText(i) for i in range(dlg.tabs.count())] == [
        "Connection", "Microphone", "Hotkey", "Text output", "About"]
    assert dlg.tabs.currentIndex() == SettingsDialog.TAB_CONNECTION
    assert "Settings" in dlg.windowTitle()
    assert dlg.key_input.echoMode() == QLineEdit.EchoMode.Password


def test_about_shows_the_version_and_github_link(make):
    from wispr_dragon import __version__

    dlg = make()
    assert dlg.tabs.tabText(SettingsDialog.TAB_ABOUT) == "About"
    assert __version__ in dlg.version_label.text()
    assert 'href="https://github.com/boneless3vil/wispr-dragon"' in dlg.github_link.text()
    assert dlg.github_link.openExternalLinks()


def test_first_run_is_titled_setup(make, qapp):
    assert "Setup" in make(first_run=True).windowTitle()
    shim = SetupDialog(BASE, devices=WIN, platform="win32")
    try:
        assert "Setup" in shim.windowTitle()
        assert shim.tabs.currentIndex() == SettingsDialog.TAB_CONNECTION
    finally:
        shim.deleteLater()


def test_devices_are_listed_once_by_full_name(make):
    dlg = make()
    items = [dlg.device_combo.itemText(i) for i in range(dlg.device_combo.count())]
    assert items[1:] == [ANTLION, INTEL]
    assert items[0].startswith("System default") and ANTLION in items[0]


def test_legacy_index_is_shown_and_saved_by_name(make):
    dlg = make({"device": 1})
    assert dlg.device_combo.currentText() == ANTLION
    assert dlg._collect()["device"] == ANTLION


def test_unknown_microphones_are_kept_not_dropped(make):
    dlg = make({"device": "Headset (Jabra)"})
    assert dlg.device_combo.currentText() == "Headset (Jabra) (not connected)"
    assert dlg._collect()["device"] == "Headset (Jabra)"
    dlg = make({"device": 42})
    assert dlg.device_combo.currentText() == "Audio device #42 (not found)"
    assert dlg._collect()["device"] == 42


PLANTRONICS_5220 = "Headset Microphone (Plantronics Blackwire 5220 Series)"
PLANTRONICS_3220 = "Headset Microphone (Plantronics Blackwire 3220 Series)"
TWO_HEADSETS = DeviceSnapshot(
    devices=(
        {"name": PLANTRONICS_5220[:31], "hostapi": 0, "max_input_channels": 1},
        {"name": PLANTRONICS_3220[:31], "hostapi": 0, "max_input_channels": 1},
        {"name": PLANTRONICS_5220, "hostapi": 1, "max_input_channels": 1},
        {"name": PLANTRONICS_3220, "hostapi": 1, "max_input_channels": 1},
        {"name": "Stereo Mix (Realtek)", "hostapi": 2, "max_input_channels": 2},
    ),
    hostapis=({"name": "MME"}, {"name": "Windows DirectSound"}, {"name": "Windows WDM-KS"}),
    default_input=2,
)


def test_ambiguous_legacy_index_is_kept_not_guessed(make):
    """Two headsets share MME's truncated name: Save must not rewrite
    "device": 1 to whichever full name happens to come first."""
    dlg = make({"device": 1}, devices=TWO_HEADSETS)
    assert dlg.device_combo.currentText() == f"Audio device #1: {PLANTRONICS_3220[:31]}"
    assert dlg._collect()["device"] == 1
    items = [dlg.device_combo.itemText(i) for i in range(dlg.device_combo.count())]
    assert PLANTRONICS_5220 in items and PLANTRONICS_3220 in items


def test_legacy_index_on_a_hidden_host_api_is_found(make):
    dlg = make({"device": 4}, devices=TWO_HEADSETS)
    assert dlg.device_combo.currentText() == "Stereo Mix (Realtek)"
    assert dlg._collect()["device"] == "Stereo Mix (Realtek)"


def test_stored_truncated_name_selects_the_full_name(make):
    dlg = make({"device": ANTLION[:31]})
    assert dlg.device_combo.currentText() == ANTLION
    assert dlg._collect()["device"] == ANTLION


def test_system_default_is_stored_as_none(make):
    dlg = make({"device": None})
    assert dlg.device_combo.currentIndex() == 0
    assert dlg._collect()["device"] is None


def test_collect_preserves_unknown_keys_and_omits_untouched_defaults(make):
    cfg = make()._collect()
    assert cfg["future_option"] == [1, 2] and cfg["sample_rate"] == 16000
    assert "paste_settle_ms" not in cfg, "not written unless set"
    assert make({"paste_settle_ms": 600})._collect()["paste_settle_ms"] == 600
    assert cfg["mode"] == "toggle" and cfg["allow_injected_hotkey"] is True


def test_linux_hides_windows_only_output_and_keys(make):
    dlg = make({"inject_method": "sendinput"}, platform="linux")
    assert dlg.paste_radio is None and dlg.settle_spin is None
    assert dlg._collect()["inject_method"] == "sendinput", "kept as configured"
    names = dlg._hotkey_values
    assert "numpad_plus" not in names and "f24" not in names and "scroll_lock" in names


def test_custom_hotkey_from_config_is_listed(make):
    dlg = make({"hotkey": "<97>"})
    assert dlg.hotkey_combo.currentText() == "Numpad 1 (custom)"
    assert dlg._collect()["hotkey"] == "<97>"


def test_character_hotkey_warns(make):
    assert "reserved for dictation" in make({"hotkey": "a"}).hotkey_hint.text()
    assert "also types text" in make({"hotkey": "a"}, platform="linux").hotkey_hint.text()


def test_hotkey_hints_explain_suppression_and_its_absence(make):
    win = make({"hotkey": "numpad_plus"})
    assert 'keeps it from typing "+"' in win.hotkey_hint.text()
    mac = make({"hotkey": "numpad_plus"}, platform="darwin")
    assert "still reaches the app" in mac.hotkey_hint.text()
    assert "still reaches the app" in make({"hotkey": "f13"}, platform="linux").hotkey_hint.text()
    assert make({"hotkey": "ctrl_r"}).hotkey_hint.isHidden()


def test_right_alt_is_capture_only_and_warned_about(make):
    dlg = make({"hotkey": "alt_r"})
    assert "alt_r" not in dlg._hotkey_values[:-1], "not a preset"
    assert dlg.hotkey_combo.currentText() == "Right Alt (custom)"
    assert "menu bar" in dlg.hotkey_hint.text()


def test_odd_windows_values_do_not_block_save_on_linux(make):
    dlg = make({"inject_method": "Paste", "paste_settle_ms": 3000}, platform="linux")
    assert _save_btn(dlg).isEnabled() is True
    cfg = dlg._collect()
    assert cfg["inject_method"] == "Paste" and cfg["paste_settle_ms"] == 3000, "untouched"


def test_windows_controls_clean_up_odd_values(make):
    cfg = make({"inject_method": "Paste", "paste_settle_ms": 3000})._collect()
    assert cfg["inject_method"] == "paste" and cfg["paste_settle_ms"] == 2000


def test_type_option_shows_its_warning(make):
    dlg = make()
    assert dlg.sendinput_warning.isHidden()
    dlg.sendinput_radio.setChecked(True)
    assert not dlg.sendinput_warning.isHidden()
    assert dlg._collect()["inject_method"] == "sendinput"


# --- validation + save ------------------------------------------------------------

def test_save_gated_by_validation(make):
    dlg = make({"api_key": ""})
    assert _save_btn(dlg).isEnabled() is False
    dlg.key_input.setText("k")
    assert _save_btn(dlg).isEnabled() is True
    dlg.url_input.setText("http://nope")
    assert _save_btn(dlg).isEnabled() is False and "ws://" in dlg.error_label.text()


def test_save_applies_and_closes(make):
    applied = []

    def apply(cfg):
        applied.append(cfg)
        return ApplyResult(config=cfg)

    dlg = make(apply=apply)
    accepted = []
    dlg.accepted.connect(lambda: accepted.append(True))
    dlg.toggle_radio.setChecked(False)
    dlg.ptt_radio.setChecked(True)
    dlg._on_save()
    assert accepted == [True] and dlg.applied
    assert applied[0]["mode"] == "ptt" and applied[0]["device"] == ANTLION
    assert dlg.result_config()["mode"] == "ptt"


def test_partial_failure_keeps_the_window_open_showing_what_is_in_effect(make):
    def apply(cfg):
        return ApplyResult(config={**cfg, "hotkey": "ctrl_r"},
                           errors=["Could not register the hotkey F13 (boom). "
                                   "Still using Right Ctrl."])

    dlg = make(apply=apply)
    accepted = []
    dlg.accepted.connect(lambda: accepted.append(True))
    dlg._select_hotkey("f13")
    dlg._on_save()
    assert accepted == [] and dlg.applied
    assert "Could not register" in dlg.error_label.text()
    assert dlg._current_hotkey() == "ctrl_r"
    assert dlg.buttons.button(QDialogButtonBox.StandardButton.Cancel).text() == "Close"


def test_an_apply_crash_is_shown_not_raised(make):
    def apply(cfg):
        raise RuntimeError("bug")

    dlg = make(apply=apply)
    dlg._on_save()
    assert "Could not apply" in dlg.error_label.text() and not dlg.applied


# --- test connection -----------------------------------------------------------------

def test_connection_test_runs_off_the_gui_thread(make, qapp):
    threads = []

    def tester(url, key):
        threads.append(threading.current_thread())
        return (True, f"ok {url} {key}")

    dlg = make(test_connection=tester)
    assert not dlg.test_button.isHidden()
    dlg.test_button.click()
    assert not dlg.test_button.isEnabled()
    assert _pump(qapp, lambda: dlg.test_status.text().startswith("ok"))
    assert dlg.test_status.text() == "ok ws://192.168.1.10:8765 secret"
    assert threads[0] is not threading.main_thread()
    assert dlg.test_button.isEnabled()


def test_connection_test_validates_first_and_reports_failures(make, qapp):
    calls = []
    dlg = make({"api_key": ""}, test_connection=lambda u, k: calls.append(1))
    dlg.test_button.click()
    assert calls == [] and dlg.test_status.text() == "API key is required."

    def broken(url, key):
        raise OSError("network down")

    dlg = make(test_connection=broken)
    dlg.test_button.click()
    assert _pump(qapp, lambda: "network down" in dlg.test_status.text())


def test_no_tester_no_button(make):
    assert make().test_button.isHidden()


# --- hotkey capture ---------------------------------------------------------------------

class FakeCapture:
    def __init__(self, platform):
        self.platform = platform
        self.done = threading.Event()
        self.result = None
        self.cancelled = False

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


def _capturing(make, **kwargs):
    made, states = [], []

    def factory(platform):
        made.append(FakeCapture(platform))
        return made[-1]

    dlg = make(capture_factory=factory, on_capture_active=states.append, **kwargs)
    return dlg, made, states


def test_capture_selects_the_pressed_key(make, qapp):
    dlg, made, states = _capturing(make)
    dlg.capture_button.click()
    assert states == [True] and not dlg.capture_button.isEnabled()
    made[0].result = "numpad_plus"
    made[0].done.set()
    assert _pump(qapp, lambda: states == [True, False])
    assert dlg._current_hotkey() == "numpad_plus"
    assert made[0].cancelled and dlg.capture_button.isEnabled()
    assert "Dragon" in dlg.hotkey_hint.text()


def test_capture_escape_keeps_the_current_key(make, qapp):
    dlg, made, states = _capturing(make)
    dlg.capture_button.click()
    made[0].result = "esc"
    made[0].done.set()
    assert _pump(qapp, lambda: states == [True, False])
    assert dlg._current_hotkey() == "ctrl_r"


def test_capture_unavailable_is_explained(make):
    class Broken(FakeCapture):
        def start(self):
            raise RuntimeError("no X display")

    states = []
    dlg = make(capture_factory=Broken, on_capture_active=states.append)
    dlg.capture_button.click()
    assert "isn't available" in dlg.hotkey_hint.text() and "no X display" in dlg.hotkey_hint.text()
    assert states == []


def test_closing_the_window_ends_a_capture(make):
    dlg, made, states = _capturing(make)
    dlg.capture_button.click()
    dlg.reject()
    assert states == [True, False] and made[0].cancelled


def test_keys_cannot_close_the_window_while_capturing(make, qapp):
    dlg, made, states = _capturing(make)
    rejected = []
    dlg.rejected.connect(lambda: rejected.append(True))
    escape = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
    dlg.capture_button.click()
    QApplication.sendEvent(dlg, escape)
    assert rejected == [], "Esc for the capture must not also cancel Settings"
    made[0].result = "esc"
    made[0].done.set()
    assert _pump(qapp, lambda: states == [True, False])
    QApplication.sendEvent(dlg, escape)
    assert rejected == [True], "keys work normally again afterwards"
    assert dlg.result() == QDialog.DialogCode.Rejected
