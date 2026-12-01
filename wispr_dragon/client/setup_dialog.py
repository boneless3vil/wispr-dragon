"""Compatibility name for the client's Settings window.

The first-run "Setup" dialog grew into the full Settings window in
``settings_dialog.py``. This module stays because the PyInstaller spec names it
as a hidden import (which, through the import below, also bundles the new
module) and older code imports ``SetupDialog`` from here.
"""

from __future__ import annotations

from wispr_dragon.client.settings_dialog import SettingsDialog


class SetupDialog(SettingsDialog):
    """The Settings window titled for first-run setup (opens on Connection)."""

    def __init__(self, config: dict, parent=None, **kwargs):
        kwargs.setdefault("first_run", True)
        super().__init__(config, parent, **kwargs)


__all__ = ["SetupDialog", "SettingsDialog"]
