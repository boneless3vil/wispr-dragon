"""Applying the Settings window to a running client (WisprDragonClient
.apply_settings), first-run setup, and "Test connection".

No Qt and no audio hardware: the hotkey, audio capture, injector, websocket
client and tray are small fakes. The connection probe is exercised against a
real websockets server on loopback.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import sys

import pytest
import websockets

import wispr_dragon.client.app as app_mod
from wispr_dragon.client.app import WisprDragonClient
from wispr_dragon.client.hotkey import HotkeyMode
from wispr_dragon.client.websocket_client import ProbeResult, probe_server_async

ANTLION = "Microphone (Antlion USB Microphone)"

INITIAL = {
    "server_url": "ws://h:1", "api_key": "k", "sample_rate": 16000, "device": 1,
    "mode": "toggle", "hotkey": "ctrl_r", "allow_injected_hotkey": True,
    "inject_method": "paste", "future_option": {"x": [1, 2]},
}


# --- fakes ------------------------------------------------------------------

class FakeInjector:
    available = True

    def __init__(self):
        self.method = "paste"
        self.paste_settle_s = 0.25

    def set_method(self, method):
        self.method = method
        return method

    def inject(self, text):
        return True


class FakeHotkey:
    """Stands in for client.hotkey.Hotkey; keys in ``fail_keys`` can't register."""

    instances: list = []
    fail_keys: set = set()

    def __init__(self, key_name="ctrl_r", mode=HotkeyMode.PTT, on_active_changed=None,
                 allow_injected=False, platform=None):
        self.key_name = key_name
        self.mode = mode
        self.allow_injected = allow_injected
        self.active = False
        self.started = self.stopped = self.suspended = False
        self.mode_calls = []
        self.on_active_changed = on_active_changed
        FakeHotkey.instances.append(self)

    def start(self):
        if self.key_name in FakeHotkey.fail_keys:
            raise ValueError(f"Unknown hotkey: {self.key_name!r}")
        self.started = True

    def stop(self):
        self.stopped = True

    def set_mode(self, mode):
        self.mode = mode
        self.mode_calls.append(mode)

    def set_allow_injected(self, allow):
        self.allow_injected = allow

    def set_suspended(self, suspended):
        self.suspended = suspended


class FakeCapture:
    """Audio capture: devices in ``bad_devices`` fail to open, those in
    ``unusable`` fail the up-front format check; ``index_of`` maps a device
    setting to the index it resolves to (default: itself)."""

    def __init__(self, device=None, bad_devices=(), unusable=(), index_of=None,
                 flaky_devices=()):
        self.device = device
        self.flaky_devices = set(flaky_devices)  # open, then die after ~50 ms
        self.bad_devices = set(bad_devices)
        self.unusable = set(unusable)
        self.index_of = index_of or {}
        self.error = None
        self.opened = False
        self.opened_index = None
        self.opened_devices = []
        self.paused = True
        self._running = False
        self._restart = False

    @property
    def running(self):
        return self._running

    async def start(self, queue):
        self._restart = False
        self.opened, self.opened_index = False, None
        if self.device in self.bad_devices:
            self.error = f"cannot open {self.device}"
            return
        self.error = None
        self.opened, self.opened_index = True, self.index_of.get(self.device, self.device)
        self.opened_devices.append(self.device)
        self._running = True
        if self.device in self.flaky_devices:
            await asyncio.sleep(0.05)
            self._running = False
            self.error = "the stream stopped delivering audio"
            return
        while self._running:
            await asyncio.sleep(0.01)

    def stop(self):
        self._running = False

    def set_paused(self, paused):
        self.paused = paused

    def check_device(self, device):
        if device in self.unusable:
            raise RuntimeError("Invalid sample rate")
        return self.index_of.get(device, device)

    def switch_device(self, device):
        self.device = device
        if not self._running:
            return False
        self._restart = True
        self._running = False
        return True

    def take_restart(self):
        requested, self._restart = self._restart, False
        return requested


class FakeWS:
    def __init__(self, url="ws://h:1", key="k", busy_reason=None):
        self.server_url, self.api_key = url, key
        self.busy_reason = busy_reason
        self.is_connected = False
        self.server_version = None
        self.reconnects = self.closed = 0

    def reconnect_now(self):
        self.reconnects += 1

    async def _close_socket(self):
        self.closed += 1

    def stop(self):
        pass

    async def disconnect(self):
        pass


class FakeTray:
    def __init__(self):
        self.notes, self.modes, self.status = [], [], None

    def notify(self, title, message):
        self.notes.append(title)

    def set_status(self, status):
        self.status = status

    def update_recording_state(self, active):
        pass

    def sync_mode(self, mode):
        self.modes.append(mode)

    def stop(self):
        pass


@pytest.fixture
def hotkeys(monkeypatch):
    FakeHotkey.instances = []
    FakeHotkey.fail_keys = set()
    monkeypatch.setattr(app_mod, "Hotkey", FakeHotkey)
    return FakeHotkey


@pytest.fixture
def client(tmp_path, hotkeys):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(INITIAL), encoding="utf-8")
    c = WisprDragonClient(config_path=path, no_tray=True)
    c.injector = FakeInjector()
    return c


def _start(c, capture=None):
    """What run() builds before the session: the hotkey and audio capture."""
    c._start_hotkey()
    c.audio_capture = capture or FakeCapture(device=c.config.get("device"))
    c._components_started = True


def _new(c, **changes):
    """What the Settings window hands to apply_settings: the config + edits."""
    return {**c._settings_view(c.config), **changes}


def _on_disk(c):
    return json.loads(c.config_path.read_text(encoding="utf-8"))


async def _wait_until(predicate, timeout=2.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


# --- config round trip --------------------------------------------------------

def test_save_keeps_unknown_keys_and_stores_the_mic_by_name(client):
    _start(client, FakeCapture(device=1, index_of={ANTLION: 1}))
    result = client.apply_settings(_new(client, device=ANTLION))
    assert result.ok, result.errors
    on_disk = _on_disk(client)
    assert on_disk["device"] == ANTLION
    assert on_disk["future_option"] == {"x": [1, 2]} and on_disk["sample_rate"] == 16000
    reloaded = WisprDragonClient(config_path=client.config_path, no_tray=True)
    assert reloaded.config == on_disk


def test_legacy_integer_device_still_reaches_the_capture(client, monkeypatch):
    made = {}

    class RecordingCapture(FakeCapture):
        def __init__(self, **kwargs):
            super().__init__(device=kwargs.get("device"))
            made.update(kwargs)

    async def no_session():
        pass

    monkeypatch.setattr(app_mod, "WindowsAudioCapture", RecordingCapture)
    client._run_session = no_session
    asyncio.run(client.run())
    assert made["device"] == 1


def test_invalid_settings_change_nothing(client):
    _start(client)
    before, text = dict(client.config), client.config_path.read_text(encoding="utf-8")
    result = client.apply_settings(_new(client, hotkey="hyper", inject_method="sendinput"))
    assert not result.ok and result.errors[0].startswith("Hotkey")
    assert client.config == before and client.injector.method == "paste"
    assert client.config_path.read_text(encoding="utf-8") == text


def test_save_failure_is_reported_but_settings_stay_in_effect(client, monkeypatch):
    def fail():
        raise OSError("disk full")

    monkeypatch.setattr(client, "_save_config", fail)
    result = client.apply_settings(_new(client, inject_method="sendinput"))
    assert len(result.errors) == 1 and "could not be saved" in result.errors[0]
    assert client.injector.method == "sendinput" and client.config["inject_method"] == "sendinput"


# --- text output ----------------------------------------------------------------

def test_text_output_applies_live(client):
    _start(client)
    result = client.apply_settings(_new(client, inject_method="sendinput", paste_settle_ms=600))
    assert result.ok
    assert client.injector.method == "sendinput"
    assert client.injector.paste_settle_s == pytest.approx(0.6)


# --- hotkey -------------------------------------------------------------------

def test_new_hotkey_is_registered_before_the_old_one_is_released(client, hotkeys):
    _start(client)
    old = client.hotkey
    result = client.apply_settings(_new(client, hotkey="f13"))
    assert result.ok
    new = client.hotkey
    assert new is not old and new.started and new.key_name == "f13"
    assert old.stopped
    assert new.mode == HotkeyMode.TOGGLE and new.allow_injected is True
    assert _on_disk(client)["hotkey"] == "f13"


def test_hotkey_that_cannot_register_keeps_the_old_one(client, hotkeys):
    _start(client)
    old = client.hotkey
    hotkeys.fail_keys = {"<5000>"}
    result = client.apply_settings(
        _new(client, hotkey="<5000>", mode="ptt", allow_injected_hotkey=False))
    assert len(result.errors) == 1
    assert "Key code 5000" in result.errors[0] and "Still using Right Ctrl" in result.errors[0]
    assert client.hotkey is old and not old.stopped
    # The rest of the save still applied to the working hotkey.
    assert old.mode == HotkeyMode.PTT and old.allow_injected is False
    assert client.config["hotkey"] == "ctrl_r" and result.config["hotkey"] == "ctrl_r"
    assert _on_disk(client)["hotkey"] == "ctrl_r" and _on_disk(client)["mode"] == "ptt"


def test_mode_and_software_trigger_changes_keep_the_listener(client, hotkeys):
    _start(client)
    client.tray = FakeTray()
    count = len(hotkeys.instances)
    result = client.apply_settings(_new(client, mode="ptt", allow_injected_hotkey=False))
    assert result.ok
    assert len(hotkeys.instances) == count, "no re-registration for mode/trigger changes"
    assert client.hotkey.mode_calls == [HotkeyMode.PTT]
    assert client.hotkey.allow_injected is False
    assert client.tray.modes[-1] == HotkeyMode.PTT, "tray Toggle item follows"


def test_a_hotkey_that_failed_at_startup_can_be_fixed_in_settings(client, hotkeys):
    hotkeys.fail_keys = {"ctrl_r"}
    client._start_hotkey()
    assert client.hotkey is None and client.hotkey_error
    client.audio_capture = FakeCapture(device=1)
    client._components_started = True
    result = client.apply_settings(_new(client, hotkey="f13"))
    assert result.ok and client.hotkey.key_name == "f13" and client.hotkey_error is None


def test_replacing_the_hotkey_while_recording_closes_the_mic_gate(client, monkeypatch):
    _start(client)
    client.hotkey.active = True
    calls = []
    monkeypatch.setattr(client, "_apply_active", calls.append)
    client.apply_settings(_new(client, hotkey="f13"))
    assert calls == [False]


def test_a_press_queued_by_the_replaced_listener_cannot_reopen_the_mic(client, monkeypatch):
    calls = []
    monkeypatch.setattr(client, "_apply_active", calls.append)

    async def scenario():
        client._loop = asyncio.get_running_loop()
        _start(client)
        old = client.hotkey
        old.on_active_changed(True)       # raced the swap: queued, not yet run
        assert client.apply_settings(_new(client, hotkey="f13")).ok
        await asyncio.sleep(0.05)
        assert calls == [], "the stale press is dropped"
        old.on_active_changed(True)       # the old listener after stop()
        client.hotkey.on_active_changed(True)  # the new hotkey works
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert calls == [True]


def test_an_open_mic_gate_is_closed_when_the_hotkey_is_replaced(client, monkeypatch):
    _start(client)
    client.audio_capture.paused = False   # opened by the old listener
    calls = []
    monkeypatch.setattr(client, "_apply_active", calls.append)
    client.apply_settings(_new(client, hotkey="f13"))
    assert calls == [False]


def test_cli_mode_override_is_shown_and_kept_until_changed(tmp_path, hotkeys):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(INITIAL), encoding="utf-8")
    c = WisprDragonClient(config_path=path, no_tray=True, mode="ptt")
    c.injector = FakeInjector()
    _start(c)
    view = c._settings_view(c.config)
    assert view["mode"] == "ptt", "Settings shows the mode in effect"
    assert c.apply_settings(dict(view)).ok
    assert c.config["mode"] == "toggle" and c._mode_override == "ptt", "unchanged: kept"
    assert c.apply_settings({**view, "mode": "toggle"}).ok
    assert c._mode_override is None and c.config["mode"] == "toggle"
    assert c.hotkey.mode == HotkeyMode.TOGGLE


# --- microphone ------------------------------------------------------------------

def _run_audio_scenario(client, capture, change):
    async def scenario():
        seen = []
        client._notify = lambda title, message: seen.append(title)
        _start(client, capture)
        client._running = True
        client.audio_queue = asyncio.Queue()
        audio = asyncio.create_task(client._run_audio())
        assert await _wait_until(lambda: capture.running)
        result = client.apply_settings(_new(client, **change))
        await asyncio.sleep(0.15)
        await _wait_until(lambda: capture.running)
        client.stop()
        await asyncio.wait_for(audio, 2)
        return result, seen

    return asyncio.run(scenario())


def test_mic_change_reopens_the_stream_on_the_new_device(client):
    capture = FakeCapture(device=1)
    result, seen = _run_audio_scenario(client, capture, {"device": ANTLION})
    assert result.ok
    assert capture.opened_devices == [1, ANTLION]
    assert seen == [], "a switch is not a microphone failure"
    assert client.config["device"] == ANTLION


def test_mic_that_fails_to_open_falls_back_to_the_previous_one(client):
    capture = FakeCapture(device=1, bad_devices={"Broken mic"})
    result, seen = _run_audio_scenario(client, capture, {"device": "Broken mic"})
    assert result.ok, "the up-front check passed; the failure comes on open"
    assert capture.opened_devices == [1, 1]
    assert seen == ["Microphone not changed"]
    assert client.config["device"] == 1 and _on_disk(client)["device"] == 1


def test_mic_that_dies_right_after_opening_falls_back_too(client):
    """E.g. a Bluetooth hands-free endpoint: it opens, then never delivers."""
    capture = FakeCapture(device=1, flaky_devices={"BT headset"})
    result, seen = _run_audio_scenario(client, capture, {"device": "BT headset"})
    assert result.ok
    assert capture.opened_devices == [1, "BT headset", 1]
    assert seen == ["Microphone not changed"]
    assert client.config["device"] == 1


def test_a_failure_long_after_a_switch_is_an_ordinary_mic_failure(client, monkeypatch):
    monkeypatch.setattr(app_mod, "_AUDIO_HEALTHY_S", 0.01)  # the switch counts as done
    capture = FakeCapture(device=1, flaky_devices={"USB mic"})
    result, seen = _run_audio_scenario(client, capture, {"device": "USB mic"})
    assert result.ok and seen == ["Microphone unavailable"]
    assert client.config["device"] == "USB mic", "kept, and retried"


def test_mic_that_fails_the_format_check_is_refused_up_front(client):
    capture = FakeCapture(device=1, unusable={"WASAPI-only mic"})
    result, seen = _run_audio_scenario(client, capture, {"device": "WASAPI-only mic"})
    assert len(result.errors) == 1
    assert "Invalid sample rate" in result.errors[0] and "audio device #1" in result.errors[0]
    assert capture.opened_devices == [1] and capture.device == 1
    assert client.config["device"] == 1 and result.config["device"] == 1


def test_same_physical_mic_by_name_does_not_reopen(client):
    capture = FakeCapture(device=1, index_of={ANTLION: 1})
    result, seen = _run_audio_scenario(client, capture, {"device": ANTLION})
    assert result.ok and capture.opened_devices == [1]
    assert capture.device == ANTLION and client.config["device"] == ANTLION


def test_mic_change_while_retrying_a_failed_mic_retries_now(client):
    _start(client, FakeCapture(device=1))
    client.apply_settings(_new(client, device=ANTLION))  # capture not running
    assert client.audio_capture.device == ANTLION
    assert client._take_audio_kick() is True and client._take_audio_kick() is False


# --- connection -----------------------------------------------------------------

def test_server_change_reconnects(client):
    async def scenario():
        client._loop = asyncio.get_running_loop()
        ws = client.ws_client = FakeWS()
        assert client.apply_settings(_new(client, mode="ptt")).ok
        assert ws.reconnects == 0, "unchanged URL/key: no reconnect"
        assert client.apply_settings(_new(client, server_url="ws://new:1", api_key="k2")).ok
        await asyncio.sleep(0.05)
        return ws

    ws = asyncio.run(scenario())
    assert (ws.server_url, ws.api_key) == ("ws://new:1", "k2")
    assert ws.reconnects == 1 and ws.closed == 1


def test_odd_text_output_values_are_normalised_on_windows_only(client):
    _start(client)
    result = client.apply_settings(_new(client, inject_method="Paste", paste_settle_ms=3000))
    assert result.ok
    if sys.platform == "win32":
        assert client.config["inject_method"] == "paste"
        assert client.config["paste_settle_ms"] == 2000
    else:  # no controls for them here: carried through untouched
        assert client.config["inject_method"] == "Paste"
        assert client.config["paste_settle_ms"] == 3000


@pytest.mark.parametrize("reason, title, tray_text", [
    ("server_full", "Server full", "server full - connection limit reached"),
    ("already_connected", "Server busy", "server busy - another client is connected"),
    (None, "Server busy", "server busy - another client is connected"),  # old server
])
def test_busy_wording_follows_the_close_reason(client, reason, title, tray_text):
    client.tray = FakeTray()
    client.ws_client = FakeWS(busy_reason=reason)
    client._on_status("busy")
    client._on_status("reconnecting (1)")
    assert client.tray.notes == [title]
    assert client.tray.status.startswith(tray_text)


def test_settings_while_unconfigured_start_connecting(client):
    client.unconfigured = True  # e.g. the server rejected the key
    assert client.apply_settings(_new(client)).ok
    assert client.unconfigured is False


def test_check_connection_reports_the_live_link_without_a_second_handshake(client, monkeypatch):
    monkeypatch.setattr(app_mod, "probe_server",
                        lambda *a: pytest.fail("must not open a second connection"))
    ws = client.ws_client = FakeWS()
    ws.is_connected, ws.server_version = True, "1.2.3"
    client._on_status("ready")
    result = client.check_connection(" ws://h:1 ", "k")
    assert result.ok and "online" in result.message and "1.2.3" in result.message


def test_check_connection_probes_other_settings_or_a_dead_link(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_mod, "probe_server",
                        lambda url, key: calls.append((url, key)) or ProbeResult(False, "no"))
    ws = client.ws_client = FakeWS()
    ws.is_connected = True
    client._on_status("ready")
    assert client.check_connection("ws://h:1", "other").ok is False
    client._on_status("disconnected")
    client.check_connection("ws://h:1", "k")
    assert calls == [("ws://h:1", "other"), ("ws://h:1", "k")]


# --- first run --------------------------------------------------------------------

def _first_run_client(tmp_path, monkeypatch):
    c = WisprDragonClient(config_path=tmp_path / "config.json", no_tray=False)
    c.injector = FakeInjector()
    monkeypatch.setattr(app_mod, "WindowsAudioCapture",
                        lambda **kw: FakeCapture(device=kw.get("device")))
    c._start_tray = lambda: setattr(c, "tray", FakeTray())
    sessions = []

    async def fake_session():
        sessions.append(c.ws_client)

    c._run_session = fake_session
    return c, sessions


def test_first_run_cancel_idles_unconfigured_in_the_tray(tmp_path, monkeypatch, hotkeys):
    c, sessions = _first_run_client(tmp_path, monkeypatch)
    idled = []
    c._prompt_setup = lambda: False  # Cancel

    async def idle():
        idled.append(c.unconfigured)

    c._idle_until_configured = idle
    asyncio.run(c.run())
    assert idled == [True] and c.unconfigured and c.ws_client is None
    assert sessions == [] and not c.config_path.exists()
    assert hotkeys.instances and hotkeys.instances[0].started, "hotkey + tray stay up"


def test_first_run_save_applies_then_connects(tmp_path, monkeypatch, hotkeys):
    c, sessions = _first_run_client(tmp_path, monkeypatch)

    def setup():
        result = c.apply_settings({
            **c.config, "server_url": "ws://srv:8765", "api_key": "key",
            "hotkey": "f13", "mode": "toggle", "device": ANTLION,
        })
        assert result.ok and not hotkeys.instances, "nothing is live before run() builds it"
        return True

    c._prompt_setup = setup
    asyncio.run(c.run())
    assert not c.unconfigured and len(sessions) == 1 and sessions[0] is not None
    hotkey = hotkeys.instances[0]
    assert hotkey.key_name == "f13" and hotkey.mode == HotkeyMode.TOGGLE
    assert c.audio_capture.device == ANTLION
    assert _on_disk(c)["api_key"] == "key"


# --- probe_server (loopback websockets server) ---------------------------------------

async def _serve(behaviour):
    async def handler(ws):
        if ws.request_headers.get("Authorization") != "Bearer good":
            await ws.close(code=4001, reason="unauthorized")
            return
        if behaviour == "busy":
            await ws.close(code=4000, reason="already_connected")
            return
        if behaviour == "full":
            await ws.close(code=4000, reason="server_full")
            return
        if behaviour == "ready":
            await ws.send(json.dumps({"type": "ready", "server_version": "9.9", "features": []}))
        await ws.wait_closed()

    return await websockets.serve(handler, "127.0.0.1", 0)


@pytest.mark.parametrize("behaviour, key, ok, fragment", [
    ("ready", "good", True, "9.9"),
    ("busy", "good", True, "Another client is connected"),  # auth before capacity
    ("full", "good", True, "the server is full"),
    ("ready", "bad", False, "rejected"),
    ("silent", "good", True, "accepted"),
])
def test_probe_server_interprets_the_handshake(behaviour, key, ok, fragment):
    async def scenario():
        server = await _serve(behaviour)
        port = server.sockets[0].getsockname()[1]
        try:
            return await probe_server_async(f"ws://127.0.0.1:{port}", key, timeout=1.0)
        finally:
            server.close()
            await server.wait_closed()

    result = asyncio.run(scenario())
    assert result.ok is ok and fragment in result.message


def test_probe_server_reports_unreachable_and_malformed_urls():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    result = asyncio.run(probe_server_async(f"ws://127.0.0.1:{port}", "k", timeout=1.0))
    # Linux refuses at once; Windows retries a refused loopback SYN for ~2 s.
    assert not result.ok
    assert "Could not reach" in result.message or "No answer" in result.message
    result = asyncio.run(probe_server_async("not a url", "k", timeout=1.0))
    assert not result.ok and "not a valid" in result.message



# --- log privacy -------------------------------------------------------------------

def test_the_api_key_never_reaches_a_debug_log(caplog):
    """websockets logs raw handshake headers — "Authorization: Bearer <key>" —
    at DEBUG. With the root logger at DEBUG, none of that may be recorded."""
    secret = "sekrit-api-key-0123456789"
    caplog.set_level(logging.DEBUG)  # the root, e.g. a future --verbose
    logging.getLogger("websockets").setLevel(logging.NOTSET)  # reset by someone
    try:
        async def scenario():
            server = await _serve("ready")
            port = server.sockets[0].getsockname()[1]
            try:
                return await probe_server_async(f"ws://127.0.0.1:{port}", secret, timeout=1.0)
            finally:
                server.close()
                await server.wait_closed()

        result = asyncio.run(scenario())
        logging.getLogger("websockets.client").debug("> Authorization: Bearer %s", secret)
    finally:
        logging.getLogger("websockets").setLevel(logging.INFO)
    assert result.ok is False, "wrong key for this server: rejected, but logged nothing"
    assert secret not in caplog.text
    assert not [r for r in caplog.records
                if r.name.startswith("websockets") and r.levelno < logging.INFO]
