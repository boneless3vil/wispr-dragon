"""The client's Settings window (tray "Settings…" and first-run setup).

Tabs: Connection, Microphone, Hotkey, Text output, About. On Save the window
validates, then hands the new configuration to an ``apply`` callback
(``WisprDragonClient.apply_settings``), which applies it to the running
client — reconnecting, reopening the microphone, re-registering the hotkey —
and persists it. If part of it can't be applied, the window stays open,
shows why, and shows the setting actually in effect.

Imported only on the Qt/tray path, so PyQt6 stays optional for headless runs.
Validation lives in the pure ``settings`` module; this is just the view.
"""

from __future__ import annotations

import concurrent.futures
import logging
import sys
import threading
import time
from typing import Callable, Optional

from PyQt6.QtCore import QEvent, QObject, Qt, QTimer
from PyQt6.QtGui import QPalette
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from wispr_dragon import __version__
from wispr_dragon.client import audio_devices
from wispr_dragon.client.hotkey import (
    HotkeyCapture,
    hotkey_label,
    hotkey_presets,
    is_character_hotkey,
    is_modifier_hotkey,
    normalize_hotkey_name,
    suppresses_hotkey,
    validate_hotkey,
)
from wispr_dragon.client.settings import (
    DEFAULT_PASTE_SETTLE_MS,
    MAX_PASTE_SETTLE_MS,
    ApplyResult,
    validate_settings,
    validate_setup,
)

logger = logging.getLogger(__name__)

# Message colours by kind, for light and dark window themes (the window
# follows the OS theme; the light-theme colours are unreadable on dark).
# "ok" is the app's sage-green accent, lightened for dark backgrounds.
_COLORS = {
    False: {"error": "#c0392b", "warn": "#b45309", "ok": "#436547", "note": "#6b7280"},
    True: {"error": "#f87171", "warn": "#f59e0b", "ok": "#8fbf94", "note": "#9ca3af"},
}

GITHUB_URL = "https://github.com/boneless3vil/wispr-dragon"

_CAPTURE_TIMEOUT_S = 15.0
_POLL_MS = 50


class _KeySwallower(QObject):
    """App-wide filter that eats key events while a hotkey is being captured,
    so the captured key can't also press Save (Enter) or Cancel (Esc)."""

    _TYPES = (QEvent.Type.KeyPress, QEvent.Type.KeyRelease, QEvent.Type.ShortcutOverride)

    def eventFilter(self, obj, event):  # noqa: N802 - Qt override
        return event.type() in self._TYPES


class SettingsDialog(QDialog):
    """Modal settings window over a copy of the client config.

    Args:
        config: the client config (copied; unknown keys survive a save).
        platform: ``sys.platform`` value to lay out for (tests).
        devices: PortAudio snapshot for the microphone list (None: query).
        apply: ``apply(new_config) -> ApplyResult``; None just records the
            result (see :meth:`result_config`).
        test_connection: ``test_connection(url, key)``, plus the fingerprint
            as a third argument when there is one -> object with ``ok``
            and ``message`` (or an ``(ok, message)`` tuple). Runs on a worker
            thread. None hides the button.
        on_capture_active: called with True/False around "Press a key", so the
            client can stop its own hotkey from reacting to that press.
        capture_factory: ``factory(platform)`` -> HotkeyCapture-like (tests).
        first_run: title + intro for first-run setup.
    """

    TAB_CONNECTION, TAB_MICROPHONE, TAB_HOTKEY, TAB_OUTPUT, TAB_ABOUT = range(5)

    def __init__(
        self,
        config: dict,
        parent=None,
        *,
        platform: Optional[str] = None,
        devices: Optional[audio_devices.DeviceSnapshot] = None,
        apply: Optional[Callable[[dict], ApplyResult]] = None,
        test_connection: Optional[Callable[[str, str], object]] = None,
        on_capture_active: Optional[Callable[[bool], None]] = None,
        capture_factory: Optional[Callable[[str], object]] = None,
        first_run: bool = False,
    ):
        super().__init__(parent)
        self._config = dict(config)  # work on a copy; commit only on Save
        self._result: Optional[dict] = None
        self._platform = platform or sys.platform
        self._apply = apply
        self._tester = test_connection
        self._on_capture_active = on_capture_active
        self._capture_factory = capture_factory or HotkeyCapture
        self._snapshot = devices if devices is not None else audio_devices.query()
        self._devices = audio_devices.list_input_devices(self._snapshot, self._platform)
        # True once Save applied settings (even if part of them failed).
        self.applied = False

        self._device_values: list = []
        self._hotkey_values: list[str] = []
        self._test_future: Optional[concurrent.futures.Future] = None
        self._capture = None
        self._capture_deadline = 0.0
        self._swallower: Optional[_KeySwallower] = None
        # Follow the OS light/dark theme for message colours.
        window = self.palette().color(QPalette.ColorRole.Window)
        self._colors = _COLORS[window.lightness() < 128]

        self.setWindowTitle("Wispr Dragon — Setup" if first_run else "Wispr Dragon — Settings")
        self.setModal(True)
        self.setMinimumWidth(540)

        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_connection_tab(), "Connection")
        self.tabs.addTab(self._build_microphone_tab(), "Microphone")
        self.tabs.addTab(self._build_hotkey_tab(), "Hotkey")
        self.tabs.addTab(self._build_output_tab(), "Text output")
        self.tabs.addTab(self._build_about_tab(), "About")
        layout.addWidget(self.tabs)

        layout.addWidget(self._note("Changes take effect as soon as you click Save — "
                               "no restart needed."))

        self.error_label = QLabel("")
        self.error_label.setStyleSheet(self._css("error"))
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.accepted.connect(self._on_save)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

        self._test_timer = QTimer(self)
        self._test_timer.setInterval(_POLL_MS)
        self._test_timer.timeout.connect(self._poll_test)
        self._capture_timer = QTimer(self)
        self._capture_timer.setInterval(_POLL_MS)
        self._capture_timer.timeout.connect(self._poll_capture)

        self._load(self._config)
        self.tabs.setCurrentIndex(self.TAB_CONNECTION)

        # Live validation gates the Save button.
        self.url_input.textChanged.connect(self._revalidate)
        self.key_input.textChanged.connect(self._revalidate)
        self.fingerprint_input.textChanged.connect(self._revalidate)
        self.device_combo.currentIndexChanged.connect(self._revalidate)
        self.hotkey_combo.currentIndexChanged.connect(self._revalidate)
        self._revalidate()

    # --- public -----------------------------------------------------------

    def result_config(self) -> Optional[dict]:
        """The saved config (as in effect after applying), or None."""
        return self._result

    # --- styling ----------------------------------------------------------

    def _css(self, kind: str) -> str:
        return f"color: {self._colors[kind]};"

    def _note(self, text: str, kind: str = "note") -> QLabel:
        """A word-wrapped explanatory line; hidden while it has no text."""
        label = QLabel(text)
        label.setWordWrap(True)
        label.setStyleSheet(self._css(kind))
        if not text:
            # Only ever *hide* here: showing a widget before the layout gives
            # it a parent would pop it up as its own top-level window.
            label.hide()
        return label

    # --- tabs -------------------------------------------------------------

    def _build_connection_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        intro = QLabel(
            "Connect to your Wispr Dragon server. Run <code>--print-key</code> "
            "on the server to get these values."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText("ws://192.168.1.10:8765")
        form.addRow("Server URL:", self.url_input)
        self.key_input = QLineEdit()
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_input.setPlaceholderText("paste the API key")
        form.addRow("API key:", self.key_input)
        self.fingerprint_input = QLineEdit()
        self.fingerprint_input.setPlaceholderText("SHA256:…  (only for wss:// addresses)")
        form.addRow("Server fingerprint:", self.fingerprint_input)
        layout.addLayout(form)

        self.show_key = QCheckBox("Show key")
        self.show_key.toggled.connect(self._on_show_key_toggled)
        layout.addWidget(self.show_key)

        row = QHBoxLayout()
        self.encryption_note = self._note("")
        layout.insertWidget(layout.count() - 1, self.encryption_note)
        self.url_input.textChanged.connect(self._update_encryption_note)
        self.test_button = QPushButton("Test connection")
        self.test_button.clicked.connect(self._start_test)
        self.test_button.setVisible(self._tester is not None)
        row.addWidget(self.test_button)
        row.addStretch(1)
        layout.addLayout(row)
        self.test_status = self._note("")
        layout.addWidget(self.test_status)
        layout.addStretch(1)
        return tab

    def _update_encryption_note(self, *_args) -> None:
        from urllib.parse import urlparse

        try:
            parsed = urlparse(self.url_input.text().strip())
            host = parsed.hostname
        except ValueError:
            return
        plain = bool(parsed.scheme == "ws" and host
                     and host not in ("localhost", "127.0.0.1", "::1"))
        self.encryption_note.setStyleSheet(self._css("warn"))
        self.encryption_note.setText(
            "This connection is not encrypted: others on the network could read your "
            "dictation and API key. Run --enable-tls on the server, then use the "
            "wss:// address and fingerprint it prints." if plain else "")
        self.encryption_note.setVisible(plain)

    def _build_microphone_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.addWidget(QLabel("Microphone:"))
        self.device_combo = QComboBox()
        # Device names run to 70+ characters: take the tab's width rather
        # than demanding room for the longest one.
        self.device_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.device_combo.setMinimumContentsLength(30)
        layout.addWidget(self.device_combo)
        layout.addWidget(self._note(
            "The microphone is remembered by name, so it is found again when "
            "device numbers change (e.g. after plugging in USB audio). If it is "
            "unplugged, Wispr Dragon keeps looking for it and carries on once it "
            "is back. Microphones connected after Wispr Dragon started may only "
            "be listed here after a restart."
        ))
        if self._platform == "darwin":
            layout.addWidget(self._note("macOS asks for microphone permission the first "
                                   "time Wispr Dragon records."))
        layout.addStretch(1)
        return tab

    def _build_hotkey_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        form = QFormLayout()
        row = QHBoxLayout()
        self.hotkey_combo = QComboBox()
        self.hotkey_combo.currentIndexChanged.connect(self._update_hotkey_hint)
        row.addWidget(self.hotkey_combo, 1)
        self.capture_button = QPushButton("Press a key…")
        self.capture_button.setToolTip("Click, then press the key you want to use.")
        self.capture_button.clicked.connect(self._start_capture)
        row.addWidget(self.capture_button)
        form.addRow("Dictation hotkey:", row)
        layout.addLayout(form)
        self.hotkey_hint = self._note("")
        layout.addWidget(self.hotkey_hint)

        self.ptt_radio = QRadioButton("Push-to-talk — hold the key while you speak; "
                                      "release it to finish.")
        self.toggle_radio = QRadioButton("Toggle — press once to start dictating, "
                                         "press again to stop.")
        self._mode_group = QButtonGroup(tab)
        self._mode_group.addButton(self.ptt_radio)
        self._mode_group.addButton(self.toggle_radio)
        layout.addWidget(self.ptt_radio)
        layout.addWidget(self.toggle_radio)

        self.allow_injected_check = QCheckBox(
            "Let other software (e.g. VoiceAttack) trigger the hotkey"
        )
        layout.addWidget(self.allow_injected_check)
        layout.addWidget(self._note(
            "Off by default, so Wispr Dragon's own paste keystroke can never "
            "trigger it. Turn on if a voice-command tool, Stream Deck, "
            "AutoHotkey or foot-pedal software presses the hotkey for you."
        ))
        if self._platform == "darwin":
            layout.addWidget(self._note("macOS: the hotkey needs Accessibility (Input "
                                   "Monitoring) permission for Wispr Dragon."))
        elif self._platform not in ("win32",):
            layout.addWidget(self._note("Linux: global hotkeys work in X11 sessions; "
                                   "Wayland blocks them for most apps."))
        layout.addStretch(1)
        return tab

    def _build_output_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        self.paste_radio = self.sendinput_radio = None
        self.settle_spin = self.sendinput_warning = None
        self.fit_check = self.stay_check = None
        if self._platform != "win32":
            layout.addWidget(self._note(
                "Typing into other apps is only available on Windows for now. "
                "On this platform transcripts are printed to the terminal and "
                "the log.", "warn"))
            layout.addStretch(1)
            return tab

        layout.addWidget(QLabel("How dictated text gets into the focused app:"))
        self.paste_radio = QRadioButton("Paste (recommended) — put the text on the "
                                        "clipboard and press Ctrl+V")
        self.sendinput_radio = QRadioButton("Type each character")
        group = QButtonGroup(tab)
        group.addButton(self.paste_radio)
        group.addButton(self.sendinput_radio)
        layout.addWidget(self.paste_radio)
        layout.addWidget(self._note("Your clipboard is put back afterwards, and dictation "
                               "is kept out of clipboard history."))
        layout.addWidget(self.sendinput_radio)
        self.sendinput_warning = self._note(
            "Warning: on some PCs another program's keyboard hook garbles typed "
            "keystrokes (repeated or missing letters). Use this only for an app "
            "that refuses pastes.", "warn")
        layout.addWidget(self.sendinput_warning)
        self.sendinput_radio.toggled.connect(self._update_output_hint)

        form = QFormLayout()
        self.settle_spin = QSpinBox()
        self.settle_spin.setRange(0, MAX_PASTE_SETTLE_MS)
        self.settle_spin.setSingleStep(50)
        self.settle_spin.setSuffix(" ms")
        form.addRow("Restore clipboard after:", self.settle_spin)
        layout.addLayout(form)
        layout.addWidget(self._note("Raise this if a slow app (Word, Teams, VS Code) pastes "
                               "your old clipboard instead of the dictation."))

        self.fit_check = QCheckBox("Fit text to the cursor (spaces, capitals, full stop)")
        layout.addWidget(self.fit_check)
        layout.addWidget(self._note("Looks at a few characters around the cursor, on this PC "
                               "only. Apps that don't share their text get a plain paste."))
        self.stay_check = QCheckBox("Only paste into the window where I started speaking")
        layout.addWidget(self.stay_check)
        layout.addWidget(self._note("If you switch windows, the text waits until you go back. "
                               "You can also copy it from the tray menu."))
        layout.addStretch(1)
        return tab

    def _build_about_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.addWidget(QLabel("<b>Wispr Dragon</b>"))
        self.version_label = QLabel(f"Client version {__version__}")
        self.version_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.version_label)
        self.github_link = QLabel(f'<a href="{GITHUB_URL}">{GITHUB_URL}</a>')
        self.github_link.setOpenExternalLinks(True)
        self.github_link.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextBrowserInteraction)
        layout.addWidget(self.github_link)
        layout.addStretch(1)
        return tab

    # --- load / collect -----------------------------------------------------

    def _load(self, config: dict) -> None:
        """Show ``config`` in every widget."""
        self.url_input.setText(str(config.get("server_url", "ws://localhost:8765") or ""))
        self.key_input.setText(str(config.get("api_key", "") or ""))
        self.fingerprint_input.setText(str(config.get("tls_fingerprint", "") or ""))
        self._update_encryption_note()
        self._load_devices(config.get("device"))
        self._load_hotkeys(config.get("hotkey", "ctrl_r"))
        mode = config.get("mode", "ptt")
        (self.toggle_radio if mode == "toggle" else self.ptt_radio).setChecked(True)
        self.allow_injected_check.setChecked(bool(config.get("allow_injected_hotkey", False)))
        if self.paste_radio is not None:
            method = config.get("inject_method", "paste")
            (self.sendinput_radio if method == "sendinput" else self.paste_radio).setChecked(True)
            settle = config.get("paste_settle_ms", DEFAULT_PASTE_SETTLE_MS)
            try:
                settle = int(settle)
            except (TypeError, ValueError):
                settle = DEFAULT_PASTE_SETTLE_MS
            self.settle_spin.setValue(max(0, min(settle, MAX_PASTE_SETTLE_MS)))
            self.fit_check.setChecked(bool(config.get("fit_to_cursor", True)))
            self.stay_check.setChecked(bool(config.get("stay_in_window", True)))
            self._update_output_hint()
        self._update_hotkey_hint()

    def _load_devices(self, setting) -> None:
        combo = self.device_combo
        combo.blockSignals(True)
        combo.clear()
        self._device_values = []

        default = next((d for d in self._devices if d.is_default), None)
        label = "System default"
        if default is not None:
            label += f" (currently {default.name})"
        combo.addItem(label)
        self._device_values.append(None)
        for device in self._devices:
            combo.addItem(device.name)
            self._device_values.append(device.name)

        try:
            value = audio_devices.normalize_setting(setting)
        except ValueError:
            value = None
        selected = 0
        if isinstance(value, int):
            # Legacy index: show (and on Save, store) the device's name — but
            # only when the index names exactly one device. An index into an
            # ambiguous truncated MME entry stays an index; rewriting it to a
            # guessed name could switch to another microphone.
            name = audio_devices.setting_for_index(value, self._snapshot, self._platform)
            if name is not None and name in self._device_values:
                selected = self._device_values.index(name)
            elif name is not None:  # e.g. a mic only WDM-KS lists
                combo.addItem(name)
                self._device_values.append(name)
                selected = len(self._device_values) - 1
            else:
                raw = audio_devices.device_name_at(value, self._snapshot)
                label = (f"Audio device #{value}: {raw}" if raw
                         else f"Audio device #{value} (not found)")
                combo.addItem(label)
                self._device_values.append(value)
                selected = len(self._device_values) - 1
        elif isinstance(value, str):
            value = audio_devices.canonical_name(value, self._snapshot, self._platform)
            if value not in self._device_values:
                combo.addItem(f"{value} (not connected)")
                self._device_values.append(value)
            selected = self._device_values.index(value)
        combo.setCurrentIndex(selected)
        combo.blockSignals(False)

    def _load_hotkeys(self, current) -> None:
        combo = self.hotkey_combo
        combo.blockSignals(True)
        combo.clear()
        self._hotkey_values = []
        for name, label in hotkey_presets(self._platform):
            combo.addItem(label)
            self._hotkey_values.append(name)
        combo.blockSignals(False)
        self._select_hotkey(current)

    def _select_hotkey(self, name) -> None:
        """Select ``name``, adding it to the list if it isn't a preset."""
        name = normalize_hotkey_name(name) or "ctrl_r"
        if name not in self._hotkey_values:
            self.hotkey_combo.addItem(f"{hotkey_label(name, self._platform)} (custom)")
            self._hotkey_values.append(name)
        self.hotkey_combo.setCurrentIndex(self._hotkey_values.index(name))

    def _current_hotkey(self) -> str:
        i = self.hotkey_combo.currentIndex()
        return self._hotkey_values[i] if 0 <= i < len(self._hotkey_values) else ""

    def _collect(self) -> dict:
        """The window's settings merged over the original config."""
        cfg = dict(self._config)
        cfg["server_url"] = self.url_input.text().strip()
        cfg["api_key"] = self.key_input.text().strip()
        fingerprint = self.fingerprint_input.text().strip()
        if fingerprint or "tls_fingerprint" in cfg:
            cfg["tls_fingerprint"] = fingerprint
        i = self.device_combo.currentIndex()
        cfg["device"] = self._device_values[i] if 0 <= i < len(self._device_values) else None
        cfg["hotkey"] = self._current_hotkey()
        cfg["mode"] = "toggle" if self.toggle_radio.isChecked() else "ptt"
        cfg["allow_injected_hotkey"] = self.allow_injected_check.isChecked()
        if self.paste_radio is not None:
            cfg["inject_method"] = "sendinput" if self.sendinput_radio.isChecked() else "paste"
            settle = self.settle_spin.value()
            if "paste_settle_ms" in self._config or settle != DEFAULT_PASTE_SETTLE_MS:
                cfg["paste_settle_ms"] = settle
            for name, check in (("fit_to_cursor", self.fit_check),
                                ("stay_in_window", self.stay_check)):
                if name in cfg or not check.isChecked():  # on is the default
                    cfg[name] = check.isChecked()
        return cfg

    # --- validation + save --------------------------------------------------

    def _save_button(self):
        return self.buttons.button(QDialogButtonBox.StandardButton.Save)

    def _revalidate(self, *_args) -> None:
        errors = validate_settings(self._collect(), self._platform)
        self.error_label.setText(errors[0] if errors else "")
        btn = self._save_button()
        if btn is not None:
            btn.setEnabled(not errors)

    def _on_save(self) -> None:
        cfg = self._collect()
        errors = validate_settings(cfg, self._platform)
        if errors:
            self.error_label.setText("\n".join(errors))
            return
        if self._apply is None:
            self._result = cfg
            self.applied = True
            logger.info("Settings saved")
            self.accept()
            return
        try:
            result = self._apply(cfg)
        except Exception as e:  # a bug must not lose the window (or the client)
            logger.exception("Applying settings failed")
            self.error_label.setText(f"Could not apply the settings: {e}")
            return
        self.applied = True
        self._result = dict(result.config)
        if result.errors:
            # Show what is actually in effect (failed parts kept their old
            # values) and why; stay open so the user can try something else.
            self._config = dict(result.config)
            self._load(result.config)
            self._revalidate()
            self.error_label.setText("\n".join(result.errors))
            cancel = self.buttons.button(QDialogButtonBox.StandardButton.Cancel)
            if cancel is not None:
                cancel.setText("Close")
            return
        logger.info("Settings saved and applied")
        self.accept()

    # --- connection test ----------------------------------------------------

    def _on_show_key_toggled(self, checked: bool) -> None:
        self.key_input.setEchoMode(
            QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        )

    def _start_test(self) -> None:
        if self._tester is None or self._test_future is not None:
            return
        url, key = self.url_input.text().strip(), self.key_input.text().strip()
        ok, msg = validate_setup(url, key)
        if not ok:
            self._show_test_result(False, msg)
            return
        future: concurrent.futures.Future = concurrent.futures.Future()
        tester = self._tester
        fingerprint = self.fingerprint_input.text().strip()

        def work() -> None:
            try:
                future.set_result(tester(url, key, fingerprint) if fingerprint
                                  else tester(url, key))
            except BaseException as e:
                future.set_exception(e)

        self._test_future = future
        self.test_button.setEnabled(False)
        self.test_status.setStyleSheet(self._css("note"))
        self.test_status.setText("Testing…")
        self.test_status.setVisible(True)
        # A daemon thread, not the client's event loop: the probe has its own
        # loop, and a hung network can't delay Quit.
        threading.Thread(target=work, name="wispr-settings-test", daemon=True).start()
        self._test_timer.start()

    def _poll_test(self) -> None:
        future = self._test_future
        if future is None or not future.done():
            return
        self._test_timer.stop()
        self._test_future = None
        self.test_button.setEnabled(True)
        try:
            result = future.result()
        except Exception as e:
            self._show_test_result(False, f"Connection test failed: {e}")
            return
        if isinstance(result, tuple):
            ok, message = result
        else:
            ok, message = bool(getattr(result, "ok", False)), str(getattr(result, "message", ""))
        self._show_test_result(ok, message)

    def _show_test_result(self, ok: bool, message: str) -> None:
        self.test_status.setStyleSheet(self._css("ok" if ok else "error"))
        self.test_status.setText(message)
        self.test_status.setVisible(bool(message))

    # --- hotkey capture -----------------------------------------------------

    def _start_capture(self) -> None:
        if self._capture is not None:
            return
        try:
            capture = self._capture_factory(self._platform)
            capture.start()
        except Exception as e:
            logger.warning("Hotkey capture unavailable: %s", e)
            self._set_hotkey_hint(f"Key capture isn't available here ({e}). Pick a "
                                  "key from the list instead.", "warn")
            return
        self._capture = capture
        self._capture_deadline = time.monotonic() + _CAPTURE_TIMEOUT_S
        app = QApplication.instance()
        if app is not None:
            self._swallower = _KeySwallower(self)
            app.installEventFilter(self._swallower)
        self._notify_capture(True)
        self.capture_button.setText("Press the key now… (Esc cancels)")
        self.capture_button.setEnabled(False)
        self._capture_timer.start()

    def _poll_capture(self) -> None:
        capture = self._capture
        if capture is None:
            self._capture_timer.stop()
            return
        if capture.done.is_set():
            self._finish_capture(capture.result, timed_out=False)
        elif time.monotonic() >= self._capture_deadline:
            self._finish_capture(None, timed_out=True)

    def _finish_capture(self, name: Optional[str], timed_out: bool) -> None:
        self._end_capture()
        if timed_out:
            self._set_hotkey_hint("No key press arrived. On macOS, allow Wispr "
                                  "Dragon under Accessibility; on Linux, use an "
                                  "X11 session.", "warn")
            return
        if name == "esc":
            self._update_hotkey_hint()
            return
        if name is None:
            self._set_hotkey_hint("That key can't be used as the hotkey; try "
                                  "another.", "warn")
            return
        ok, msg = validate_hotkey(name, self._platform)
        if not ok:
            self._set_hotkey_hint(msg, "warn")
            return
        self._select_hotkey(name)
        self._revalidate()

    def _end_capture(self) -> None:
        """Stop a capture in progress (also when the window closes)."""
        self._capture_timer.stop()
        capture, self._capture = self._capture, None
        if capture is None:
            return
        try:
            capture.cancel()
        except Exception as e:  # pragma: no cover - platform quirks
            logger.debug("Ignoring capture cancel error: %s", e)
        app = QApplication.instance()
        if app is not None and self._swallower is not None:
            app.removeEventFilter(self._swallower)
        self._swallower = None
        self._notify_capture(False)
        self.capture_button.setText("Press a key…")
        self.capture_button.setEnabled(True)

    def _notify_capture(self, active: bool) -> None:
        if self._on_capture_active is None:
            return
        try:
            self._on_capture_active(active)
        except Exception as e:
            logger.warning("on_capture_active(%s) failed: %s", active, e)

    # --- hints --------------------------------------------------------------

    def _set_hotkey_hint(self, text: str, style: str = "note") -> None:
        self.hotkey_hint.setStyleSheet(self._css(style))
        self.hotkey_hint.setText(text)
        self.hotkey_hint.setVisible(bool(text))

    def _update_hotkey_hint(self, *_args) -> None:
        name = self._current_hotkey()
        label = hotkey_label(name, self._platform)
        suppressed = suppresses_hotkey(name, self._platform)
        if is_character_hotkey(name):
            if suppressed:
                text = (f"{label} is then reserved for dictation: it won't type "
                        "that character in any app.")
            else:
                text = (f"{label} also types text: every press types that "
                        "character in the app you're dictating into.")
            self._set_hotkey_hint(text, "warn")
        elif normalize_hotkey_name(name) in ("alt", "alt_l", "alt_r", "alt_gr") \
                and self._platform != "darwin":
            better = "Right Ctrl or Numpad +" if self._platform == "win32" else "Right Ctrl or F13"
            self._set_hotkey_hint(
                "Tapping Alt on its own opens the menu bar (or Office's KeyTips) in "
                f"many apps, so dictated text can land in a menu. {better} avoid that.",
                "warn")
        elif name and not is_modifier_hotkey(name) and not suppressed:
            if self._platform == "win32":  # an editing key: never swallowed
                text = (f"{label} keeps its normal job in the app you're dictating "
                        "into, so every press also does that. Right Ctrl, Numpad + "
                        "or F13 make better dictation keys.")
            else:
                text = (f"On this system {label} still reaches the app you're "
                        "dictating into, so it keeps doing whatever it does there "
                        "(Numpad + types \"+\"; held for push-to-talk it repeats). "
                        "Right Ctrl, or a key your apps ignore such as F13, avoids that.")
            self._set_hotkey_hint(text, "warn")
        elif name == "numpad_plus":
            self._set_hotkey_hint("Dragon NaturallySpeaking's default dictation key. "
                                  "Wispr Dragon keeps it from typing \"+\".")
        elif suppressed:
            self._set_hotkey_hint(f"Wispr Dragon keeps {label} from reaching other apps.")
        else:
            self._set_hotkey_hint("")

    def _update_output_hint(self, *_args) -> None:
        if self.sendinput_warning is not None:
            self.sendinput_warning.setVisible(self.sendinput_radio.isChecked())

    # --- window -------------------------------------------------------------

    def showEvent(self, event):  # noqa: N802 - Qt override
        super().showEvent(event)
        # Opened from the tray: Windows' foreground lock can leave a new
        # window behind the active app. Ask for the front once it's mapped.
        QTimer.singleShot(0, self._bring_to_front)

    def _bring_to_front(self) -> None:
        try:
            self.raise_()
            self.activateWindow()
        except RuntimeError:  # already deleted
            pass

    def done(self, result: int) -> None:  # Qt override: every close path
        self._end_capture()
        self._test_timer.stop()
        super().done(result)
