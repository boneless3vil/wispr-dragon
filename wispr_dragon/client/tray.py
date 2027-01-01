"""System tray icon for the client.

Tiny PyQt6 wrapper that exposes the hotkey mode as a checkable menu item,
Settings… (the full Settings window) and a Quit action. Driven by the
client — call :meth:`update_recording_state`
whenever the hotkey active state flips so the icon and label stay in sync.

This module is imported only when the tray UI is enabled (no ``--no-tray``),
so PyQt6 stays optional for headless runs.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import QApplication, QMenu, QStyle, QSystemTrayIcon

from wispr_dragon.client.hotkey import HotkeyMode

if TYPE_CHECKING:
    from wispr_dragon.client.app import WisprDragonClient

logger = logging.getLogger(__name__)


class TrayApp:
    """A system-tray icon + menu bound to a :class:`WisprDragonClient`.

    The client owns the hotkey and the audio capture; the tray is a thin view
    over them — it doesn't hold its own state.
    """

    def __init__(self, client: "WisprDragonClient"):
        self.client = client
        self.tray: QSystemTrayIcon | None = None
        self.menu: QMenu | None = None
        self.state_action: QAction | None = None
        self.toggle_action: QAction | None = None
        self.settings_action: QAction | None = None
        self.quit_action: QAction | None = None
        # Remembered so a theme change can re-tint the icon for the *current*
        # recording state, not just reset it to idle.
        self._active = False
        # Connection/problem note appended to the tooltip ("" when healthy).
        self._status = ""

    def start(self) -> None:
        """Build the tray icon + menu. Requires a QApplication to exist."""
        app = QApplication.instance()
        if app is None:
            raise RuntimeError("QApplication must be constructed before TrayApp.start()")

        self.tray = QSystemTrayIcon(app)
        self.tray.setToolTip("Wispr Dragon — idle")
        self._refresh_icon(active=False)

        self.menu = QMenu()

        self.state_action = QAction("Recording: OFF")
        self.state_action.setEnabled(False)  # informational only
        self.menu.addAction(self.state_action)

        self.menu.addSeparator()

        self.toggle_action = QAction("Toggle mode  (press to start / stop)")
        self.toggle_action.setCheckable(True)
        self.toggle_action.setChecked(self._current_mode() == HotkeyMode.TOGGLE)
        self.toggle_action.toggled.connect(self._on_toggle_mode)
        self.menu.addAction(self.toggle_action)

        # Dictation held back because its window lost focus (see client app).
        self.copy_held_action = QAction("Copy waiting dictation", self.menu)
        self.copy_held_action.setVisible(False)
        self.copy_held_action.triggered.connect(self._on_copy_held)
        self.menu.addAction(self.copy_held_action)

        # Settings — same parented+referenced pattern as Quit (see below).
        self.settings_action = QAction("Settings…", self.menu)
        self.settings_action.triggered.connect(self._on_settings)
        self.menu.addAction(self.settings_action)

        self.menu.addSeparator()

        # Parent the action to the menu AND keep a Python reference. Without an
        # owner, the QAction is garbage-collected when start() returns and the
        # underlying C++ object is destroyed — silently dropping "Quit" (and its
        # separator) from the menu. The two actions above survived only because
        # they're held as instance attributes.
        self.quit_action = QAction("Quit", self.menu)
        self.quit_action.triggered.connect(self._on_quit)
        self.menu.addAction(self.quit_action)

        self.tray.setContextMenu(self.menu)
        self.tray.show()

        # Re-tint the icon when the OS switches light/dark, so a black mic never
        # sits invisibly on a dark taskbar (or white on light). Without this the
        # icon is computed once and goes stale on a theme change. Qt 6.5+ only.
        hints = app.styleHints()
        if hasattr(hints, "colorSchemeChanged"):
            hints.colorSchemeChanged.connect(self._on_color_scheme_changed)

        logger.info("System tray icon ready")

    def _on_color_scheme_changed(self, *_args) -> None:
        """OS light/dark toggled — repaint the icon for the current state."""
        self._refresh_icon(self._active)

    def update_recording_state(self, active: bool) -> None:
        """Reflect a hotkey state change in the tray label, tooltip, and icon."""
        self._active = active
        if self.state_action is not None:
            self.state_action.setText("Recording: ON  ●" if active else "Recording: OFF")
        self._refresh_tooltip()
        self._refresh_icon(active)

    def sync_mode(self, mode: HotkeyMode) -> None:
        """Reflect a mode changed elsewhere (Settings) in the Toggle item,
        without re-triggering set_mode()."""
        if self.toggle_action is None:
            return
        self.toggle_action.blockSignals(True)
        try:
            self.toggle_action.setChecked(mode == HotkeyMode.TOGGLE)
        finally:
            self.toggle_action.blockSignals(False)

    def set_held(self, waiting: bool) -> None:
        """Offer "Copy waiting dictation" while there is some."""
        action = getattr(self, "copy_held_action", None)
        if action is not None:
            action.setVisible(waiting)

    def _on_copy_held(self) -> None:
        text = self.client.take_held()
        app = QApplication.instance()
        if text and app is not None:
            app.clipboard().setText(text)

    def set_status(self, status: str) -> None:
        """Show a connection/problem note in the tooltip ("" clears it)."""
        self._status = status or ""
        self._refresh_tooltip()

    def notify(self, title: str, message: str, warning: bool = True) -> None:
        """Pop a tray balloon/toast — the only visible channel in the
        console-less build, so failures that would otherwise be silent
        (bad hotkey, auth rejected, mic missing) are surfaced here."""
        if self.tray is None:
            return
        icon = (
            QSystemTrayIcon.MessageIcon.Warning if warning
            else QSystemTrayIcon.MessageIcon.Information
        )
        try:
            self.tray.showMessage(title, message, icon, 10000)
        except Exception as e:  # pragma: no cover - platform tray quirks
            logger.warning("Could not show tray message: %s", e)

    def stop(self) -> None:
        """Hide and release the tray icon."""
        if self.tray is not None:
            self.tray.hide()
            self.tray = None

    # --- internals --------------------------------------------------------

    def _current_mode(self) -> HotkeyMode:
        """The hotkey mode to show. The hotkey may be None when its listener
        failed to start (e.g. an unknown key name) — fall back to the
        configured mode instead of crashing the whole tray."""
        hotkey = getattr(self.client, "hotkey", None)
        if hotkey is not None:
            return hotkey.mode
        try:
            return HotkeyMode(self.client.config.get("mode", "ptt"))
        except Exception:
            return HotkeyMode.PTT

    def _refresh_tooltip(self) -> None:
        if self.tray is None:
            return
        tip = "Wispr Dragon — recording" if self._active else "Wispr Dragon — idle"
        if self._status:
            tip += f" ({self._status})"
        self.tray.setToolTip(tip)

    def _refresh_icon(self, active: bool) -> None:
        """Show the mic artwork for the current state (red = recording).

        Falls back to Qt's built-in play/pause pixmaps if the bundled icons
        can't be loaded, so the tray never ends up icon-less.
        """
        app = QApplication.instance()
        if app is None or self.tray is None:
            return

        # Package-root module: importing wispr_dragon.ui here would pull the
        # desktop UI stack (and rapidfuzz) into the lean client venv.
        from wispr_dragon.icons import mic_off_icon, mic_on_icon

        icon = mic_on_icon() if active else mic_off_icon()
        if icon is None:
            which = (
                QStyle.StandardPixmap.SP_MediaPlay if active
                else QStyle.StandardPixmap.SP_MediaPause
            )
            icon = app.style().standardIcon(which)
        self.tray.setIcon(icon)

    def _on_toggle_mode(self, checked: bool) -> None:
        mode = HotkeyMode.TOGGLE if checked else HotkeyMode.PTT
        self.client.set_mode(mode)

    def _on_settings(self) -> None:
        logger.info("Settings requested from system tray")
        self.client.open_settings()

    def _on_quit(self) -> None:
        logger.info("Quit requested from system tray")
        # Hide the icon immediately so the menu feels snappy, then let asyncio
        # finish naturally. Calling app.quit() here stops the Qt loop while
        # client.run() is still winding down, which qasync raises as
        # "RuntimeError: Event loop stopped before Future completed."
        if self.tray is not None:
            self.tray.hide()
        self.client.stop()
