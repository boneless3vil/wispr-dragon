"""Client settings: what the Settings window edits, and its validation.

Pure (no Qt, no I/O) so it tests without a display. The window
(``settings_dialog.py``) is the view; ``WisprDragonClient.apply_settings``
applies a saved result to the running client.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Optional

from wispr_dragon.client.audio_devices import normalize_setting
from wispr_dragon.client.hotkey import validate_hotkey
from wispr_dragon.client.tls_pin import normalize_fingerprint

# The config.json keys the Settings window edits. Anything else in the file
# (sample_rate, keys from newer versions, hand-added ones) is carried through
# a save untouched.
EDITABLE_KEYS = (
    "server_url", "api_key", "tls_fingerprint", "device", "hotkey", "mode",
    "allow_injected_hotkey", "inject_method", "paste_settle_ms",
    "stay_in_window", "fit_to_cursor",
)

MODES = ("ptt", "toggle")
INJECT_METHODS = ("paste", "sendinput")
# Mirrors windows_injector (DEFAULT_PASTE_SETTLE_MS / _MAX_PASTE_SETTLE_MS).
DEFAULT_PASTE_SETTLE_MS = 1500
MAX_PASTE_SETTLE_MS = 2000


def validate_setup(server_url: str, api_key: str) -> tuple[bool, str]:
    """Validate the server URL + API key. Returns (ok, error_message).

    Accepts only ``ws://``/``wss://`` URLs with a host; rejects blank keys.
    ``error_message`` is "" when ok.
    """
    from urllib.parse import urlparse

    url = (server_url or "").strip()
    key = (api_key or "").strip()
    if not key:
        return False, "API key is required."
    if not url:
        return False, "Server URL is required."
    parsed = urlparse(url)
    if parsed.scheme not in ("ws", "wss"):
        return False, "Server URL must start with ws:// or wss://"
    if not parsed.netloc:
        return False, "Server URL must include a host, e.g. ws://192.168.1.10:8765"
    return True, ""


def normalize_settings(config: dict, platform: Optional[str] = None) -> dict:
    """``config`` with the text-output keys cleaned up the way the runtime
    reads them, instead of rejected.

    On Windows: ``inject_method`` is lower-cased, anything unknown becoming
    ``paste`` (what WindowsTextInjector falls back to); ``paste_settle_ms`` is
    clamped to 0-2000, and an unreadable value dropped (the runtime then uses
    its default). Elsewhere those keys mean nothing and the window has no
    controls for them — e.g. a Windows config read on Linux via the legacy
    path — so they are carried through untouched.
    """
    cfg = dict(config)
    if (platform or sys.platform) != "win32":
        return cfg
    if "inject_method" in cfg:
        method = str(cfg["inject_method"] or "").strip().lower()
        cfg["inject_method"] = method if method in INJECT_METHODS else "paste"
    if "paste_settle_ms" in cfg and cfg["paste_settle_ms"] is not None:
        settle = cfg["paste_settle_ms"]
        try:
            ms = None if isinstance(settle, bool) else float(settle)
        except (TypeError, ValueError):
            ms = None
        if ms is None or ms != ms:  # unreadable or NaN
            del cfg["paste_settle_ms"]
        else:
            cfg["paste_settle_ms"] = int(round(min(max(ms, 0.0), MAX_PASTE_SETTLE_MS)))
    return cfg


def validate_settings(config: dict, platform: Optional[str] = None) -> list[str]:
    """Every problem with the editable settings in ``config`` ([] when valid).

    Static checks only — whether the microphone opens or the hotkey can be
    registered is found out when the settings are applied. Text-output keys
    aren't checked: :func:`normalize_settings` cleans them up instead.
    """
    platform = platform or sys.platform
    errors = []
    ok, msg = validate_setup(config.get("server_url", ""), config.get("api_key", ""))
    if not ok:
        errors.append(msg)
    try:
        normalize_fingerprint(config.get("tls_fingerprint", ""))
    except ValueError:
        errors.append("Server fingerprint: paste the whole SHA256:… line from --print-key.")
    try:
        normalize_setting(config.get("device"))
    except ValueError:
        errors.append(f"Microphone: invalid setting {config.get('device')!r}.")
    ok, msg = validate_hotkey(config.get("hotkey", "ctrl_r"), platform)
    if not ok:
        errors.append(f"Hotkey: {msg}")
    if config.get("mode", "ptt") not in MODES:
        errors.append(f"Hotkey mode must be one of {', '.join(MODES)}.")
    if not isinstance(config.get("allow_injected_hotkey", False), bool):
        errors.append("allow_injected_hotkey must be true or false.")
    return errors


@dataclass
class ApplyResult:
    """What applying a saved Settings window did.

    ``config`` is the configuration now in effect: a setting that failed to
    apply keeps its previous value there, and ``errors`` says why.
    """

    config: dict
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors
