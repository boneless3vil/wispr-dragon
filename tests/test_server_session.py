"""Unit tests for the multi-client server pieces.

Covers authentication (:mod:`wispr_dragon.server.auth`), the per-connection
:class:`Session` and its hooks, the session registry, the engine queue-wait
log, and admission (auth → capacity → register). The end-to-end routing and
fairness behaviour is in ``test_server_client_e2e.py``.
"""

import asyncio
import dataclasses
import json
import logging
import socket
import threading

import numpy as np
import pytest
import websockets

from wispr_dragon.config import Config
from wispr_dragon.server import session as session_mod
from wispr_dragon.server import websocket_server as server_mod
from wispr_dragon.server.auth import SHARED_IDENTITY, Identity, SharedKeyAuthenticator
from wispr_dragon.server.session import Session, SessionLogAdapter, format_peer
from wispr_dragon.server.websocket_server import SessionRegistry, WebSocketServer


# --- doubles -------------------------------------------------------------------

class _Handshake:
    def __init__(self, headers=None):
        self.request_headers = headers or {}


class _FakeWs:
    """Server-side websocket double: records what the session sends."""

    remote_address = ("10.0.0.5", 51234)

    def __init__(self, closed=False):
        self.sent = []
        self.closed_with = None
        self._closed = closed

    async def send(self, message):
        if self._closed:
            raise websockets.exceptions.ConnectionClosedOK(None, None)
        self.sent.append(json.loads(message))

    async def close(self, code=1000, reason=""):
        self.closed_with = (code, reason)


def _session(sid="s1", identity=SHARED_IDENTITY, ws=None):
    # server=None: anything here that reached for the server (e.g. the engine)
    # would fail loudly.
    return Session(sid, ws or _FakeWs(), identity, server=None)


def _authenticate(api_key, headers=None):
    return asyncio.run(SharedKeyAuthenticator(api_key).authenticate(_Handshake(headers)))


# --- auth ------------------------------------------------------------------------

def test_shared_key_right_key_gets_the_shared_identity():
    assert _authenticate("s3cret", {"Authorization": "Bearer s3cret"}) == SHARED_IDENTITY


@pytest.mark.parametrize("headers", [
    {},
    {"Authorization": "Bearer WRONG"},
    {"Authorization": "s3cret"},
    {"Authorization": "Bearer ÿ"},                 # non-ASCII
    {"Authorization": "Bearer \udcc3\udcbf"},      # how websockets decodes junk bytes
])
def test_shared_key_wrong_or_junk_header_is_refused_without_raising(headers):
    assert _authenticate("s3cret", headers) is None


def test_no_key_configured_accepts_every_connection():
    assert _authenticate("", {}) == SHARED_IDENTITY


def test_identity_is_immutable():
    with pytest.raises(dataclasses.FrozenInstanceError):
        SHARED_IDENTITY.role = "admin"


# --- session hooks (#3 notify, #4 close) ------------------------------------------

def test_notify_sends_a_plain_message():
    s = _session()
    assert asyncio.run(s.notify({"type": "x"})) is True
    assert s.ws.sent == [{"type": "x"}]


def test_notify_skips_a_client_that_did_not_negotiate_the_feature():
    s = _session()
    msg = {"type": "server_status", "state": "reloading"}
    assert asyncio.run(s.notify(msg, requires="server_status")) is False
    assert s.ws.sent == []
    s.client_features = frozenset({"server_status"})
    assert asyncio.run(s.notify(msg, requires="server_status")) is True
    assert s.ws.sent == [msg]


def test_notify_on_a_closed_connection_returns_false():
    assert asyncio.run(_session(ws=_FakeWs(closed=True)).notify({"type": "x"})) is False


def test_close_uses_the_given_code_and_reason():
    s = _session()
    asyncio.run(s.close(4001, "revoked"))
    assert s.ws.closed_with == (4001, "revoked")


# --- registry ------------------------------------------------------------------------

def test_registry_tracks_sessions():
    reg = SessionRegistry()
    a, b = _session("s1"), _session("s2")
    reg.add(a)
    reg.add(b)
    assert len(reg) == 2 and set(reg) == {a, b}
    reg.remove(a)
    reg.remove(a)  # idempotent
    assert list(reg) == [b]


def test_registry_broadcast_reaches_only_negotiated_sessions():
    reg = SessionRegistry()
    old, new = _session("s1"), _session("s2")
    new.client_features = frozenset({"server_status"})
    reg.add(old)
    reg.add(new)
    msg = {"type": "server_status", "state": "reloading"}
    assert asyncio.run(reg.broadcast(msg, requires="server_status")) == 1
    assert old.ws.sent == [] and new.ws.sent == [msg]
    assert asyncio.run(reg.broadcast({"type": "x"})) == 2


def test_registry_close_where_closes_only_matching_sessions():
    laptop = Identity(device_id="laptop", name="Laptop", role="dictate")
    reg = SessionRegistry()
    a, b = _session("s1", identity=laptop), _session("s2")
    reg.add(a)
    reg.add(b)
    closed = asyncio.run(
        reg.close_where(lambda s: s.identity.device_id == "laptop", 4001, "revoked")
    )
    assert closed == 1
    assert a.ws.closed_with == (4001, "revoked") and b.ws.closed_with is None


# --- receive loop ----------------------------------------------------------------------

def test_learn_correction_is_queued_in_wire_order_not_awaited():
    """The receive loop never waits on the engine: a correction goes into the
    ordered queue, and a ping right behind it is answered immediately."""
    s = _session()

    async def receive():
        await s._handle_control_message({
            "type": "learn_correction", "wrong": " teh ", "correct": "the", "always": True,
        })
        await s._handle_control_message({"type": "ping", "ts": 7})

    asyncio.run(receive())
    assert s.events.get_nowait() == ("learn", ("teh", "the", True))
    assert s.ws.sent == [{"type": "pong", "ts": 7}]


@pytest.mark.parametrize("msg", [
    {"wrong": 5, "correct": "x"},
    {"wrong": "  ", "correct": "x"},
    {"wrong": "x" * 201, "correct": "y"},
])
def test_unusable_corrections_are_dropped(msg):
    s = _session()
    asyncio.run(s._handle_control_message({"type": "learn_correction", **msg}))
    assert s.events.empty()


def test_queued_audio_is_scaled_exactly():
    s = _session()
    pcm = np.array([-32768, -1, 0, 1, 16384, 32767], dtype=np.int16)
    s._queue_audio(pcm.tobytes())
    kind, audio = s.events.get_nowait()
    assert kind == "audio" and audio.dtype == np.float32
    assert np.array_equal(audio, pcm.astype(np.float32) / 32768.0)


def test_queue_full_warns_once_per_episode(monkeypatch, caplog):
    monkeypatch.setattr(session_mod, "MAX_QUEUED_FRAMES", 4)
    caplog.set_level(logging.INFO, logger="wispr_dragon.server.session")
    s = _session()
    frame = b"\x00\x00" * 480

    def warnings():
        return [r for r in caplog.records if "queue full" in r.getMessage()]

    for _ in range(10):
        s._queue_audio(frame)
    assert (s.queued_audio, s.frames_dropped) == (4, 6)
    assert len(warnings()) == 1

    for _ in range(3):  # the engine catches up, below half the cap
        s.events.get_nowait()
        s.queued_audio -= 1
    s._queue_audio(frame)
    assert any("recovered" in r.getMessage() for r in caplog.records)

    for _ in range(10):  # a second episode warns again, once
        s._queue_audio(frame)
    assert len(warnings()) == 2


def test_control_events_beyond_the_cap_close_the_session(monkeypatch, caplog):
    """Markers are never dropped (that would corrupt framing), so a client
    that piles up control messages is closed with 1008 instead."""
    monkeypatch.setattr(session_mod, "MAX_QUEUED_CONTROL", 3)
    s = _session()

    async def flood():
        await s._handle_control_message({"type": "pause"})
        await s._handle_control_message({"type": "learn_correction", "wrong": "a", "correct": "b"})
        await s._handle_control_message({"type": "utterance_start", "id": "u"})
        assert s.ws.closed_with is None
        await s._handle_control_message({"type": "utterance_end", "id": "u"})

    asyncio.run(flood())
    assert s.ws.closed_with == (1008, "control_queue_full")
    assert s.events.qsize() == 3 and s.queued_control == 3
    assert sum("Too many control messages" in r.getMessage() for r in caplog.records) == 1


def test_processing_control_events_frees_their_slots():
    s = _session()

    async def run():
        for kind in ("pause", "resume", "pause"):
            await s._handle_control_message({"type": kind})
        assert s.queued_control == 3
        task = asyncio.create_task(s._process_events())
        for _ in range(5):
            await asyncio.sleep(0)
        task.cancel()
        return s.queued_control, s.paused

    assert asyncio.run(run()) == (0, True)


def _session_with_dictionary(tmp_path):
    """A session whose server records fire-and-forget engine jobs."""
    from types import SimpleNamespace

    from wispr_dragon.correction.dictionary import UserDictionary

    dictionary = UserDictionary(path=tmp_path / "d.json")
    jobs = []
    server = SimpleNamespace(
        config=Config(), pipeline_runner=SimpleNamespace(dictionary=dictionary),
        submit_engine=jobs.append,
    )
    return Session("s1", _FakeWs(), SHARED_IDENTITY, server), dictionary, jobs


def test_teardown_hands_queued_corrections_to_the_engine(tmp_path):
    """A correction still waiting in the queue when the client leaves is saved."""
    s, dictionary, jobs = _session_with_dictionary(tmp_path)

    async def run():
        await s._handle_control_message({"type": "utterance_start", "id": "u"})
        await s._handle_control_message(
            {"type": "learn_correction", "wrong": "teh", "correct": "the"})
        await s._handle_control_message({"type": "utterance_end", "id": "u"})
        await s._teardown()

    asyncio.run(run())
    assert len(jobs) == 1, "only the correction goes to the engine"
    assert jobs[0]() is True
    assert dictionary.corrections["teh"]["correct"] == "the"
    assert s.events.empty()


def test_teardown_lets_a_cancellation_of_the_handler_through(tmp_path):
    """Cancelling the handler while it waits for its process task to unwind
    (e.g. server shutdown) must cancel the handler — not be swallowed as the
    process task's own expected cancellation. The rest of teardown still runs."""
    s, _, jobs = _session_with_dictionary(tmp_path)

    async def scenario():
        cleanup = asyncio.Event()

        async def slow_to_unwind():
            try:
                await asyncio.sleep(3600)
            finally:
                await cleanup.wait()

        s.process_task = asyncio.create_task(slow_to_unwind())
        await s._handle_control_message(
            {"type": "learn_correction", "wrong": "teh", "correct": "the"})
        await asyncio.sleep(0)
        teardown = asyncio.create_task(s._teardown())
        for _ in range(3):
            await asyncio.sleep(0)  # teardown is now awaiting the process task
        teardown.cancel()
        cleanup.set()
        try:
            await teardown
        except asyncio.CancelledError:
            return "cancelled"
        return "swallowed"

    assert asyncio.run(scenario()) == "cancelled"
    assert len(jobs) == 1, "corrections are still saved when teardown is cancelled"


def test_broadcast_survives_a_failing_session():
    class _BrokenWs(_FakeWs):
        async def send(self, message):
            raise RuntimeError("transport exploded")

    reg = SessionRegistry()
    good, bad = _session("s1"), _session("s2", ws=_BrokenWs())
    reg.add(good)
    reg.add(bad)
    assert asyncio.run(reg.broadcast({"type": "x"})) == 1
    assert good.ws.sent == [{"type": "x"}]


# --- logging -------------------------------------------------------------------------------

def test_log_adapter_prefixes_and_tags_records(caplog):
    caplog.set_level(logging.INFO, logger="t.session")
    log = SessionLogAdapter(logging.getLogger("t.session"), "s7", "10.0.0.5:1")
    log.info("hello %s", "x", extra={"other": 1})
    record = caplog.records[-1]
    assert record.getMessage() == "[s7 10.0.0.5:1] hello x"
    assert (record.sid, record.peer, record.other) == ("s7", "10.0.0.5:1", 1)


@pytest.mark.parametrize("address, expected", [
    (("10.0.0.5", 51234), "10.0.0.5:51234"),
    (("::1", 8765, 0, 0), "[::1]:8765"),
    (None, "?"),
])
def test_format_peer(address, expected):
    assert format_peer(address) == expected


# --- server: settings read at use time, engine queue-wait log ------------------------------

def test_max_utterance_limit_is_read_at_check_time():
    config = Config()
    server = WebSocketServer(config, pipeline_runner=None)
    config.audio.max_utterance_seconds = 2
    assert server.max_utterance_samples() == 2 * config.audio.sample_rate


def _queued_job_records(caplog, warn_after=None, monkeypatch=None):
    """Run a job that queues ~50 ms behind another; return its log records."""
    if warn_after is not None:
        monkeypatch.setattr(server_mod, "QUEUE_WAIT_WARN_S", warn_after)
    server = WebSocketServer(Config(), pipeline_runner=None)
    log = SessionLogAdapter(logging.getLogger("wispr_dragon.server.session"), "s9", "peer")
    release = threading.Event()

    async def run():
        first = asyncio.ensure_future(server.run_engine(lambda: release.wait(5)))
        second = asyncio.ensure_future(server.run_engine(lambda: "done", log=log))
        await asyncio.sleep(0.05)  # the second job sits in the queue meanwhile
        release.set()
        return await first, await second

    assert asyncio.run(run()) == (True, "done")
    return [r for r in caplog.records if getattr(r, "sid", None) == "s9"]


def test_engine_queue_wait_is_logged_with_the_session_prefix(caplog):
    caplog.set_level(logging.DEBUG, logger="wispr_dragon.server")
    records = _queued_job_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.DEBUG
    assert records[0].getMessage().startswith("[s9 peer] Engine job queued")


def test_long_engine_queue_wait_is_a_warning(caplog, monkeypatch):
    caplog.set_level(logging.DEBUG, logger="wispr_dragon.server")
    records = _queued_job_records(caplog, warn_after=0.02, monkeypatch=monkeypatch)
    assert [r.levelno for r in records] == [logging.WARNING]


def test_engine_errors_propagate():
    server = WebSocketServer(Config(), pipeline_runner=None)
    with pytest.raises(ZeroDivisionError):
        asyncio.run(server.run_engine(lambda: 1 / 0))


# --- admission ------------------------------------------------------------------------------

def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _config(port, cap, api_key=""):
    config = Config()
    config.server.host = "127.0.0.1"
    config.server.port = port
    config.server.max_connections = cap
    config.server.api_key = api_key
    return config


async def _attempt(port, key=None):
    """Connect; return (socket, "ready") or (socket, (close code, reason))."""
    headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
    ws = await websockets.connect(f"ws://127.0.0.1:{port}", extra_headers=headers)
    try:
        return ws, json.loads(await asyncio.wait_for(ws.recv(), 5))["type"]
    except websockets.exceptions.ConnectionClosed as e:
        return ws, (e.code, e.reason)


async def _serve(config, **kwargs):
    server = WebSocketServer(config, pipeline_runner=None, **kwargs)
    task = asyncio.create_task(server.start())
    await asyncio.sleep(0.3)
    return server, task


async def _shutdown(task, attempts):
    for ws, _ in attempts:
        await ws.close()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


class _GateAuthenticator:
    """Parks every connection in authenticate() until the test opens the gate,
    so all of them reach the capacity check in the same loop turn."""

    def __init__(self):
        self.parked = 0
        self.gate = asyncio.Event()

    async def authenticate(self, websocket):
        self.parked += 1
        await self.gate.wait()
        return SHARED_IDENTITY


def test_simultaneous_connections_beyond_the_cap_admit_exactly_the_cap():
    """Check-then-register is atomic on the loop: 5 connections released from
    authentication together against a cap of 3 give exactly 3 sessions."""

    async def scenario():
        port = _free_port()
        auth = _GateAuthenticator()
        server, task = await _serve(_config(port, cap=3), authenticator=auth)
        attempts = []
        try:
            pending = [asyncio.create_task(_attempt(port)) for _ in range(5)]
            parked = await _until(lambda: auth.parked == 5)
            auth.gate.set()
            attempts = await asyncio.gather(*pending)
            occupancy = len(server.registry)
        finally:
            auth.gate.set()
            await _shutdown(task, attempts)
        return parked, sorted(str(outcome) for _, outcome in attempts), occupancy

    parked, outcomes, occupancy = asyncio.run(scenario())
    assert parked, "all five should be waiting in authenticate()"
    assert outcomes == sorted([str((4000, "server_full"))] * 2 + ["ready"] * 3)
    assert occupancy == 3


async def _until(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


def test_api_key_is_never_logged_even_at_debug(caplog):
    """--verbose puts the root logger at DEBUG; the websockets library would
    then log every request header, Authorization included."""
    caplog.set_level(logging.DEBUG)
    key = "k3y-n0t-f0r-l0gs"
    # The test's own client must not log its headers either, or it would
    # trip the check below — that side is the client's business.
    quiet = logging.getLogger("tests.quiet_client")
    quiet.setLevel(logging.WARNING)
    # Importing the client module pins the library's "websockets" loggers at
    # INFO process-wide. A server process doesn't import it, so undo that pin
    # here: the server must keep the key out of the log on its own.
    library = [logging.getLogger(n) for n in ("websockets", "websockets.server")]
    saved = [lg.level for lg in library]
    for lg in library:
        lg.setLevel(logging.NOTSET)

    async def scenario():
        port = _free_port()
        _, task = await _serve(_config(port, cap=2, api_key=key))
        attempts = []
        try:
            for presented in (key, "wrong"):
                ws = await websockets.connect(
                    f"ws://127.0.0.1:{port}", logger=quiet,
                    extra_headers={"Authorization": f"Bearer {presented}"},
                )
                try:
                    outcome = json.loads(await asyncio.wait_for(ws.recv(), 5))["type"]
                except websockets.exceptions.ConnectionClosed as e:
                    outcome = e.code
                attempts.append((ws, outcome))
        finally:
            await _shutdown(task, attempts)
        return [outcome for _, outcome in attempts]

    try:
        outcomes = asyncio.run(scenario())
    finally:
        for lg, level in zip(library, saved):
            lg.setLevel(level)
    assert outcomes == ["ready", 4001]
    assert any(r.levelno == logging.DEBUG and r.name.startswith("wispr_dragon.server")
               for r in caplog.records), "DEBUG capture should be on"
    leaked = [r for r in caplog.records if key in r.getMessage()]
    assert not leaked, [f"{r.name}: {r.getMessage()}" for r in leaked]


def test_engine_executor_is_shut_down_when_the_server_stops(caplog):
    async def scenario():
        server, task = await _serve(_config(_free_port(), cap=1))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        server.submit_engine(lambda: None)  # too late: must not raise

    asyncio.run(scenario())
    assert any("Engine stopped" in r.getMessage() for r in caplog.records)


def test_unauthorized_is_refused_before_capacity_is_considered():
    """On a full server a bad key still gets 4001 (stop), not 4000 (retry) —
    and an unauthenticated peer learns nothing about occupancy."""

    async def scenario():
        port = _free_port()
        _, task = await _serve(_config(port, cap=1, api_key="k"))
        attempts = []
        try:
            attempts.append(await _attempt(port, key="k"))
            attempts.append(await _attempt(port, key="WRONG"))
            attempts.append(await _attempt(port))
            attempts.append(await _attempt(port, key="k"))
        finally:
            await _shutdown(task, attempts)
        return [outcome for _, outcome in attempts]

    assert asyncio.run(scenario()) == [
        "ready", (4001, "unauthorized"), (4001, "unauthorized"), (4000, "server_full"),
    ]
