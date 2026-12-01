"""End-to-end tests for server + client WebSocket mode.

Drives the real :class:`WebSocketServer` and :class:`WebSocketClient` against
each other over a loopback socket. The transcription pipeline is replaced with
a stub so the tests are fast and deterministic — the pipeline itself is covered
by its own unit tests. What these tests exercise is the *transport*: the
handshake, audio framing, transcript delivery, authentication, and the
reconnect-after-drop path.

Test functions are plain (synchronous) and drive asyncio via ``asyncio.run`` so
no pytest-asyncio / anyio plugin configuration is required.
"""

import asyncio
import logging
import re
import socket
import threading

import numpy as np

from wispr_dragon.client.websocket_client import WebSocketClient
from wispr_dragon.server.auth import SharedKeyAuthenticator
from wispr_dragon.server.websocket_server import WebSocketServer


# --- test doubles ----------------------------------------------------------

class FakeVad:
    """Stand-in for a VoiceActivityDetector; counts resets (a spy)."""

    def __init__(self):
        self.resets = 0

    def reset(self):
        self.resets += 1


def _marker(audio):
    """The constant int16 value a test client streamed, or "mixed".

    Each multi-client test streams a different constant per client, so the
    audio itself shows whose it was and whether two streams got mixed.
    """
    values = np.unique(np.rint(np.asarray(audio) * 32768).astype(np.int32))
    return int(values[0]) if len(values) == 1 else "mixed"


class FakePipeline:
    """Stub PipelineRunner — returns a canned transcript for any audio.

    Counts the two entry points separately so tests can prove which
    segmentation path ran: ``process`` (per-VAD-segment, legacy) versus
    ``process_utterance`` (whole hotkey-delimited utterance, one pass).
    ``calls`` records every engine call in order as
    ``(kind, marker, samples, vad)``.
    """

    def __init__(self, transcript="hello world"):
        self.transcript = transcript
        self.process_calls = 0
        self.utterance_calls = 0
        self.utterance_samples = []
        self.calls = []
        self.vad = FakeVad()  # the shared, trim-only VAD — no session may reset it
        self.stream_vads = []

    def new_stream_vad(self):
        vad = FakeVad()
        self.stream_vads.append(vad)
        return vad

    def process(self, audio, vad=None):
        self.process_calls += 1
        self.calls.append(("process", _marker(audio), len(audio), vad))
        return self.transcript

    def process_utterance(self, audio, trim=True):
        self.utterance_calls += 1
        self.utterance_samples.append(len(audio))
        self.calls.append(("utterance", _marker(audio), len(audio), None))
        return self.transcript


class _ServerCfg:
    def __init__(self, host, port, api_key, max_connections=8):
        self.host = host
        self.port = port
        self.api_key = api_key
        self.tls_cert = ""
        self.tls_key = ""
        self.max_connections = max_connections


class _AudioCfg:
    def __init__(self, max_utterance_seconds=25):
        self.sample_rate = 16000
        self.max_utterance_seconds = max_utterance_seconds


class _EngineCfg:
    language = "en"


class _CorrectionCfg:
    auto_apply_threshold = 3


class FakeConfig:
    """Minimal stand-in for Config — the sections WebSocketServer reads."""

    def __init__(self, port, api_key="", max_utterance_seconds=25, max_connections=8):
        self.server = _ServerCfg("127.0.0.1", port, api_key, max_connections)
        self.audio = _AudioCfg(max_utterance_seconds)
        self.engine = _EngineCfg()
        self.correction = _CorrectionCfg()


# --- helpers ---------------------------------------------------------------

# 30 ms of silence at 16 kHz, int16 PCM — the frame size the client streams.
FRAME = np.zeros(480, dtype=np.int16).tobytes()


def _free_port():
    """Return an unused localhost TCP port."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _start_server(config, pipeline, **kwargs):
    """Start a WebSocketServer as a background task; return (server, task)."""
    server = WebSocketServer(config, pipeline, **kwargs)
    task = asyncio.create_task(server.start())
    await asyncio.sleep(0.3)  # let the listener bind
    return server, task


async def _stop_server(task):
    """Cancel a running server task and wait for it to unwind."""
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def _feed_frames(queue, stop):
    """Continuously supply audio frames to the client until ``stop`` is set."""
    while not stop.is_set():
        try:
            queue.put_nowait(FRAME)
        except asyncio.QueueFull:
            pass
        await asyncio.sleep(0.01)


async def _wait_for(predicate, timeout=10.0):
    """Poll ``predicate`` until truthy or ``timeout`` seconds elapse."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return False


async def _drive_client(client, *, settle=0.0):
    """Run a client with a frame feeder; return (received, control coros).

    The caller awaits transcripts, then calls the returned ``stop()``.
    """
    received = []
    client.on_transcript = received.append
    queue = asyncio.Queue()
    stop = asyncio.Event()
    feeder = asyncio.create_task(_feed_frames(queue, stop))
    client_task = asyncio.create_task(client.run(queue))
    # Ensure run() has actually started before returning, so callers that
    # poll client._running don't observe the pre-start False.
    await _wait_for(lambda: client._running or client_task.done(), timeout=2)

    async def shutdown():
        stop.set()
        client.stop()
        await asyncio.gather(client_task, feeder, return_exceptions=True)

    if settle:
        await asyncio.sleep(settle)
    return received, shutdown


async def _drive_client_manual(client):
    """Run a client whose queue the test fills by hand (no auto frame feeder).

    Lets a test interleave control frames and audio in a precise order, which is
    exactly what utterance framing depends on.
    """
    received = []
    client.on_transcript = received.append
    queue = asyncio.Queue()
    client_task = asyncio.create_task(client.run(queue))
    await _wait_for(lambda: client._running or client_task.done(), timeout=2)

    async def shutdown():
        client.stop()
        await asyncio.gather(client_task, return_exceptions=True)

    return received, queue, shutdown


# --- tests -----------------------------------------------------------------

def test_transcript_roundtrip():
    """Client connects, streams audio, and receives the server's transcript."""

    async def scenario():
        port = _free_port()
        pipeline = FakePipeline("the quick brown fox")
        _, server_task = await _start_server(FakeConfig(port), pipeline)

        client = WebSocketClient(f"ws://127.0.0.1:{port}", api_key="")
        received, shutdown = await _drive_client(client)
        try:
            got = await _wait_for(lambda: len(received) > 0)
        finally:
            await shutdown()
            await _stop_server(server_task)

        assert got, "client never received a transcript"
        assert received[0] == "the quick brown fox"
        assert pipeline.process_calls > 0

    asyncio.run(scenario())


def test_legacy_client_still_uses_vad_segmentation():
    """A client that never sends utterance frames keeps the old behavior.

    This is the backward-compatibility guarantee: utterance mode is opt-in, so
    an older client must still get transcripts via per-segment ``process()``.
    """

    async def scenario():
        port = _free_port()
        pipeline = FakePipeline("legacy path")
        _, server_task = await _start_server(FakeConfig(port), pipeline)

        client = WebSocketClient(f"ws://127.0.0.1:{port}", api_key="")
        received, shutdown = await _drive_client(client)
        try:
            got = await _wait_for(lambda: len(received) > 0)
        finally:
            await shutdown()
            await _stop_server(server_task)

        assert got
        assert pipeline.process_calls > 0, "legacy client should hit process()"
        assert pipeline.utterance_calls == 0, "must not enter utterance mode"

    asyncio.run(scenario())


def test_server_advertises_utterance_feature():
    """The client learns from `ready` that the server understands utterances."""

    async def scenario():
        port = _free_port()
        _, server_task = await _start_server(FakeConfig(port), FakePipeline())

        client = WebSocketClient(f"ws://127.0.0.1:{port}", api_key="")
        _, _, shutdown = await _drive_client_manual(client)
        try:
            advertised = await _wait_for(lambda: client.supports("utterance"), timeout=5)
        finally:
            await shutdown()
            await _stop_server(server_task)

        assert advertised, "server should advertise the 'utterance' feature"

    asyncio.run(scenario())


def test_utterance_yields_exactly_one_transcript():
    """start + N frames + end => ONE transcription of the whole buffer.

    This is the fragmentation fix: the hotkey delimits the utterance, so a
    sentence with pauses must not be split into several transcripts.
    """

    async def scenario():
        port = _free_port()
        pipeline = FakePipeline("one clean sentence")
        _, server_task = await _start_server(FakeConfig(port), pipeline)

        client = WebSocketClient(f"ws://127.0.0.1:{port}", api_key="")
        received, queue, shutdown = await _drive_client_manual(client)
        try:
            assert await _wait_for(lambda: client.supports("utterance"), timeout=5)

            queue.put_nowait({"type": "utterance_start", "id": "u1"})
            for _ in range(20):  # 20 x 480 samples = 9600 samples
                queue.put_nowait(FRAME)
            queue.put_nowait({"type": "utterance_end", "id": "u1"})

            got = await _wait_for(lambda: len(received) > 0, timeout=10)
            # Give any (incorrect) extra transcripts a chance to show up.
            await asyncio.sleep(0.5)
        finally:
            await shutdown()
            await _stop_server(server_task)

        assert got, "no transcript for the utterance"
        assert received == ["one clean sentence"], f"expected one transcript, got {received}"
        assert pipeline.utterance_calls == 1
        assert pipeline.process_calls == 0, "utterance mode must not transcribe per chunk"
        assert pipeline.utterance_samples == [20 * 480], "whole buffer should be transcribed"

    asyncio.run(scenario())


def test_max_utterance_valve_force_finalizes():
    """A held hotkey can't buffer forever — the valve finalizes without an end."""

    async def scenario():
        port = _free_port()
        pipeline = FakePipeline("forced flush")
        # 1 second cap => 16000 samples => ~34 frames of 480.
        cfg = FakeConfig(port, max_utterance_seconds=1)
        _, server_task = await _start_server(cfg, pipeline)

        client = WebSocketClient(f"ws://127.0.0.1:{port}", api_key="")
        received, queue, shutdown = await _drive_client_manual(client)
        try:
            assert await _wait_for(lambda: client.supports("utterance"), timeout=5)

            queue.put_nowait({"type": "utterance_start", "id": "u1"})
            for _ in range(40):  # 19200 samples > 16000 cap
                queue.put_nowait(FRAME)
            # Deliberately never send utterance_end.
            got = await _wait_for(lambda: len(received) > 0, timeout=10)
        finally:
            await shutdown()
            await _stop_server(server_task)

        assert got, "valve should force-finalize a too-long utterance"
        assert pipeline.utterance_calls >= 1

    asyncio.run(scenario())


def test_disconnect_mid_utterance_discards_buffer():
    """Dropping the socket between start and end yields no transcript, no crash."""

    async def scenario():
        port = _free_port()
        pipeline = FakePipeline("should never arrive")
        _, server_task = await _start_server(FakeConfig(port), pipeline)

        client = WebSocketClient(f"ws://127.0.0.1:{port}", api_key="")
        received, queue, shutdown = await _drive_client_manual(client)
        try:
            assert await _wait_for(lambda: client.supports("utterance"), timeout=5)
            queue.put_nowait({"type": "utterance_start", "id": "u1"})
            for _ in range(10):
                queue.put_nowait(FRAME)
            await asyncio.sleep(0.4)  # let the frames land in the server buffer
        finally:
            await shutdown()  # disconnect without utterance_end
            await asyncio.sleep(0.4)
            await _stop_server(server_task)

        assert received == [], "a partial utterance must not be transcribed"
        assert pipeline.utterance_calls == 0

    asyncio.run(scenario())


def test_auth_accepts_correct_key():
    """A client presenting the configured API key is served normally."""

    async def scenario():
        port = _free_port()
        pipeline = FakePipeline()
        _, server_task = await _start_server(
            FakeConfig(port, api_key="s3cret"), pipeline
        )

        client = WebSocketClient(f"ws://127.0.0.1:{port}", api_key="s3cret")
        received, shutdown = await _drive_client(client)
        try:
            got = await _wait_for(lambda: len(received) > 0)
        finally:
            await shutdown()
            await _stop_server(server_task)

        assert got, "correct key should be accepted"

    asyncio.run(scenario())


def test_auth_rejects_wrong_key():
    """A client with the wrong API key is rejected and gets no transcripts."""

    async def scenario():
        port = _free_port()
        pipeline = FakePipeline()
        _, server_task = await _start_server(
            FakeConfig(port, api_key="s3cret"), pipeline
        )

        errors = []
        client = WebSocketClient(
            f"ws://127.0.0.1:{port}", api_key="WRONG", on_error=errors.append
        )
        received, shutdown = await _drive_client(client)
        try:
            # The client should give up rather than reconnect-storm.
            stopped = await _wait_for(lambda: not client._running, timeout=5)
        finally:
            await shutdown()
            await _stop_server(server_task)

        assert received == [], "a rejected client must not receive transcripts"
        assert stopped, "client should stop itself on an auth rejection"

    asyncio.run(scenario())


def test_reconnect_after_server_restart():
    """The client reconnects on its own after the server drops and returns.

    Guards the reconnect fix: a dropped connection must not permanently kill
    the client, and a clean drop must still trigger the reconnect path.
    """

    async def scenario():
        port = _free_port()
        pipeline = FakePipeline()
        _, task1 = await _start_server(FakeConfig(port), pipeline)

        client = WebSocketClient(f"ws://127.0.0.1:{port}", api_key="")
        received, shutdown = await _drive_client(client)
        try:
            assert await _wait_for(lambda: len(received) > 0), "no transcript before drop"
            count_before = len(received)

            # Drop the server, then bring it back on the same port.
            await _stop_server(task1)
            await asyncio.sleep(0.5)
            _, task2 = await _start_server(FakeConfig(port), pipeline)

            try:
                reconnected = await _wait_for(
                    lambda: len(received) > count_before + 2, timeout=20
                )
            finally:
                await _stop_server(task2)
        finally:
            await shutdown()

        assert reconnected, "client did not reconnect after the server restarted"

    asyncio.run(scenario())


# --- ordering: markers take effect where they sat on the wire ----------------

class _SlowPipeline(FakePipeline):
    """Transcription takes a while, so later utterances queue up behind it."""

    def process_utterance(self, audio, trim=True):
        import time
        time.sleep(0.3)
        return super().process_utterance(audio, trim)


def test_rapid_utterances_stay_separate_and_ordered():
    import json

    import websockets

    async def scenario():
        port = _free_port()
        pipeline = _SlowPipeline()
        _, task = await _start_server(FakeConfig(port), pipeline)
        transcripts = []
        try:
            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                assert json.loads(await ws.recv())["type"] == "ready"
                # A is transcribing while B and C are spoken and released.
                for uid, frames in (("A", 10), ("B", 5), ("C", 7)):
                    await ws.send(json.dumps({"type": "utterance_start", "id": uid}))
                    for _ in range(frames):
                        await ws.send(FRAME)
                    await ws.send(json.dumps({"type": "utterance_end", "id": uid}))
                while len(transcripts) < 3:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                    if msg["type"] == "transcript":
                        transcripts.append(msg["id"])
        finally:
            await _stop_server(task)
        return transcripts, pipeline.utterance_samples

    ids, samples = asyncio.run(scenario())
    assert ids == ["A", "B", "C"]
    assert samples == [4800, 2400, 3360]


def test_malformed_control_messages_do_not_drop_the_connection():
    import json

    import websockets

    async def scenario():
        port = _free_port()
        pipeline = FakePipeline()
        _, task = await _start_server(FakeConfig(port), pipeline)
        try:
            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                await ws.recv()  # ready
                await ws.send("[]")
                await ws.send("5")
                await ws.send(json.dumps({"type": "learn_correction", "wrong": 5, "correct": []}))
                await ws.send(b"\x00")  # odd-length audio frame
                await ws.send(json.dumps({"type": "utterance_start", "id": "X"}))
                await ws.send(FRAME)
                await ws.send(json.dumps({"type": "utterance_end", "id": "X"}))
                while True:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                    if msg["type"] == "transcript":
                        return msg["id"]
        finally:
            await _stop_server(task)

    assert asyncio.run(scenario()) == "X"


def test_always_correction_is_stored_at_the_auto_apply_threshold():
    import json

    import websockets

    from wispr_dragon.correction.dictionary import UserDictionary

    class _DictPipeline(FakePipeline):
        def __init__(self, path):
            super().__init__()
            self.dictionary = UserDictionary(path=path)

    async def scenario(tmp):
        port = _free_port()
        pipeline = _DictPipeline(tmp / "d.json")
        _, task = await _start_server(FakeConfig(port), pipeline)
        try:
            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                await ws.recv()  # ready
                await ws.send(json.dumps({"type": "learn_correction", "wrong": "teh",
                                          "correct": "the", "always": True}))
                while json.loads(await asyncio.wait_for(ws.recv(), 5))["type"] \
                        != "correction_learned":
                    pass
        finally:
            await _stop_server(task)
        return pipeline.dictionary.corrections["teh"]["frequency"]

    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        assert asyncio.run(scenario(Path(d))) == FakeConfig(0).correction.auto_apply_threshold


def test_junk_auth_header_is_rejected_not_crashed():
    import websockets

    async def scenario():
        port = _free_port()
        _, task = await _start_server(FakeConfig(port, api_key="secret"), FakePipeline())
        try:
            async with websockets.connect(
                f"ws://127.0.0.1:{port}",
                extra_headers={"Authorization": "Bearer ÿ"},
            ) as ws:
                try:
                    await asyncio.wait_for(ws.recv(), 5)
                except websockets.exceptions.ConnectionClosed as e:
                    return e.code
        finally:
            await _stop_server(task)

    assert asyncio.run(scenario()) == 4001


def test_tls_requires_both_cert_and_key():
    import pytest

    from wispr_dragon.server.websocket_server import WebSocketServer

    cfg = FakeConfig(0)
    cfg.server.tls_cert = "cert.pem"
    with pytest.raises(ValueError):
        WebSocketServer(cfg, FakePipeline())._ssl_context()


# --- multi-client sessions -----------------------------------------------------
#
# Raw-socket clients that each stream a constant PCM value, so the pipeline's
# call log shows whose audio every engine call carried and whether any mixed.
# Ordering is forced with events (a gated engine, ping/pong barriers), not
# sleeps, so these stay deterministic on a loaded machine.

A, B, C = 1000, 2000, 3000
_NAMES = {A: "A", B: "B", C: "C"}


def _frame(value, samples=480):
    return np.full(samples, value, dtype=np.int16).tobytes()


class _EchoPipeline(FakePipeline):
    """The transcript names whose audio it was: "A", "B", "C" or "mixed"."""

    def process(self, audio, vad=None):
        super().process(audio, vad)
        return _NAMES.get(_marker(audio), "mixed")

    def process_utterance(self, audio, trim=True):
        super().process_utterance(audio, trim)
        return _NAMES.get(_marker(audio), "mixed")


class _GatedPipeline(_EchoPipeline):
    """The first utterance holds the engine thread until the test releases it."""

    def __init__(self):
        super().__init__()
        self.engine_held = threading.Event()
        self.release = threading.Event()

    def process_utterance(self, audio, trim=True):
        if not self.engine_held.is_set():
            self.engine_held.set()
            self.release.wait(10)  # bounded: a failing test can't hang the run
        return super().process_utterance(audio, trim)


async def _send_json(ws, **msg):
    import json
    await ws.send(json.dumps(msg))


async def _recv_json(ws, timeout=5):
    import json
    return json.loads(await asyncio.wait_for(ws.recv(), timeout))


async def _connect(port, **kwargs):
    """Open a raw session and consume its `ready`."""
    import websockets
    ws = await websockets.connect(f"ws://127.0.0.1:{port}", **kwargs)
    msg = await _recv_json(ws)
    assert msg["type"] == "ready", msg
    return ws


async def _refusal(port, **kwargs):
    """Try to open a session; return the (code, reason) it was refused with."""
    import websockets
    async with websockets.connect(f"ws://127.0.0.1:{port}", **kwargs) as ws:
        try:
            msg = await _recv_json(ws)
        except websockets.exceptions.ConnectionClosed as e:
            return e.code, e.reason
    return "admitted", msg["type"]


async def _send_utterance(ws, uid, value, frames, end=True):
    await _send_json(ws, type="utterance_start", id=uid)
    for _ in range(frames):
        await ws.send(_frame(value))
    if end:
        await _send_json(ws, type="utterance_end", id=uid)


async def _barrier(ws):
    """Ping and wait for the pong: everything sent before it reached the server."""
    await _send_json(ws, type="ping", ts="barrier")
    while (await _recv_json(ws))["type"] != "pong":
        pass


async def _next_transcripts(ws, n, timeout=5):
    got = []
    while len(got) < n:
        msg = await _recv_json(ws, timeout)
        if msg["type"] == "transcript":
            got.append(msg)
    return got


async def _close_all(*sockets):
    for ws in sockets:
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass


async def _start_spied_server(config, pipeline):
    """Like _start_server, but records every job submitted to the engine."""
    server = WebSocketServer(config, pipeline)
    submitted = []
    real_submit = server._executor.submit

    def spy(fn, *args, **kwargs):
        submitted.append(fn)
        return real_submit(fn, *args, **kwargs)

    server._executor.submit = spy
    task = asyncio.create_task(server.start())
    await asyncio.sleep(0.3)
    return server, task, submitted


def test_two_clients_routed_no_cross_talk():
    """Interleaved utterances from two clients: each gets only its own
    transcripts, and every engine call carries one client's audio, whole."""

    async def scenario():
        port = _free_port()
        pipeline = _EchoPipeline()
        _, task = await _start_server(FakeConfig(port), pipeline)
        a = b = None
        try:
            a, b = await _connect(port), await _connect(port)
            await _send_json(a, type="utterance_start", id="a1")
            await _send_json(b, type="utterance_start", id="b1")
            for i in range(12):
                await a.send(_frame(A))
                if i < 8:
                    await b.send(_frame(B))
            await _send_json(b, type="utterance_end", id="b1")
            await _send_json(b, type="utterance_start", id="b2")
            await _send_json(a, type="utterance_end", id="a1")
            await _send_json(a, type="utterance_start", id="a2")
            for i in range(5):
                await b.send(_frame(B))
                if i < 3:
                    await a.send(_frame(A))
            await _send_json(a, type="utterance_end", id="a2")
            await _send_json(b, type="utterance_end", id="b2")
            got_a = await _next_transcripts(a, 2)
            got_b = await _next_transcripts(b, 2)
        finally:
            await _close_all(a, b)
            await _stop_server(task)
        return got_a, got_b, pipeline.calls

    got_a, got_b, calls = asyncio.run(scenario())
    assert [(m["id"], m["text"]) for m in got_a] == [("a1", "A"), ("a2", "A")]
    assert [(m["id"], m["text"]) for m in got_b] == [("b1", "B"), ("b2", "B")]
    assert sorted((marker, n) for _, marker, n, _ in calls) == sorted(
        [(A, 12 * 480), (A, 3 * 480), (B, 8 * 480), (B, 5 * 480)]
    )


def test_cap_refuses_4000_server_full():
    """At the cap a new session is refused with 4000 / server_full; the open
    sessions keep dictating, and a waiting client gets the slot once it frees."""

    async def scenario():
        port = _free_port()
        _, task = await _start_server(FakeConfig(port, max_connections=2), _EchoPipeline())
        a = b = shutdown = None
        statuses = []
        try:
            a, b = await _connect(port), await _connect(port)
            refused = await _refusal(port)
            await _send_utterance(a, "a1", A, 4)
            await _send_utterance(b, "b1", B, 4)
            texts = [(await _next_transcripts(ws, 1))[0]["text"] for ws in (a, b)]

            client = WebSocketClient(
                f"ws://127.0.0.1:{port}", api_key="", on_status=statuses.append
            )
            _, _, shutdown = await _drive_client_manual(client)
            saw_busy = await _wait_for(lambda: "busy" in statuses, timeout=5)
            await a.close()
            # Busy backoff is capped at 8 s, so the slot is retaken within ~10 s.
            got_in = await _wait_for(lambda: "ready" in statuses, timeout=15)
        finally:
            if shutdown is not None:
                await shutdown()
            await _close_all(a, b)
            await _stop_server(task)
        return refused, texts, saw_busy, got_in

    refused, texts, saw_busy, got_in = asyncio.run(scenario())
    assert refused == (4000, "server_full")
    assert texts == ["A", "B"]
    assert saw_busy, "a client refused for capacity should report busy"
    assert got_in, "the waiting client should get the freed slot"


def test_cap_one_refuses_second_client_like_the_single_slot_server():
    """max_connections: 1 behaves as before, apart from the close reason."""

    async def scenario():
        port = _free_port()
        server, task = await _start_server(
            FakeConfig(port, max_connections=1), _EchoPipeline()
        )
        a = b = None
        try:
            a = await _connect(port)
            refused = await _refusal(port)
            await _send_utterance(a, "a1", A, 4)
            text = (await _next_transcripts(a, 1))[0]["text"]
            await a.close()
            assert await _wait_for(lambda: len(server.registry) == 0)
            b = await _connect(port)  # the freed slot is usable again
        finally:
            await _close_all(a, b)
            await _stop_server(task)
        return refused, text

    assert asyncio.run(scenario()) == ((4000, "server_full"), "A")


def test_full_server_old_client_backs_off():
    """A client refused for capacity reacts exactly as to the old 4000: status
    busy, capped backoff (no reconnect storm), and it keeps retrying."""

    class _CountingAuth(SharedKeyAuthenticator):
        def __init__(self):
            super().__init__("")
            self.attempts = 0

        async def authenticate(self, websocket):
            self.attempts += 1
            return await super().authenticate(websocket)

    async def scenario():
        port = _free_port()
        auth = _CountingAuth()
        _, task = await _start_server(
            FakeConfig(port, max_connections=1), FakePipeline(), authenticator=auth
        )
        holder = shutdown = None
        statuses = []
        try:
            holder = await _connect(port)
            client = WebSocketClient(
                f"ws://127.0.0.1:{port}", api_key="", on_status=statuses.append
            )
            _, _, shutdown = await _drive_client_manual(client)
            await asyncio.sleep(10)
            running = client._running
        finally:
            if shutdown is not None:
                await shutdown()
            await _close_all(holder)
            await _stop_server(task)
        return auth.attempts - 1, statuses, running  # minus the holder

    attempts, statuses, running = asyncio.run(scenario())
    # Backoff 2, 4, 8 s => attempts at ~0, 2, 6 s (and 14 s).
    assert 1 <= attempts <= 4, f"{attempts} attempts in 10 s — reconnect storm?"
    assert "busy" in statuses
    assert "ready" not in statuses
    assert running, "a full server is transient — the client must keep retrying"


def test_legacy_sessions_get_independent_vads():
    """Two legacy (VAD-segmented) clients get one VAD each; an utterance-mode
    client gets none."""

    async def scenario():
        port = _free_port()
        pipeline = _EchoPipeline()
        _, task = await _start_server(FakeConfig(port), pipeline)
        a = b = c = None
        try:
            a, b = await _connect(port), await _connect(port)
            for _ in range(5):
                await a.send(_frame(A))
                await b.send(_frame(B))
            got = [await _next_transcripts(ws, 5) for ws in (a, b)]
            c = await _connect(port)
            await _send_utterance(c, "c1", C, 4)
            got.append(await _next_transcripts(c, 1))
        finally:
            await _close_all(a, b, c)
            await _stop_server(task)
        return got, pipeline

    got, pipeline = asyncio.run(scenario())
    assert [{m["text"] for m in msgs} for msgs in got] == [{"A"}, {"B"}, {"C"}]
    assert len(pipeline.stream_vads) == 2, "one VAD per legacy session, none in utterance mode"
    used = {}
    for kind, marker, _, vad in pipeline.calls:
        if kind == "process":
            used.setdefault(marker, set()).add(id(vad))
    assert set(used) == {A, B}
    assert all(len(ids) == 1 for ids in used.values()), "a session keeps its own VAD"
    assert used[A] != used[B]
    assert used[A] | used[B] == {id(v) for v in pipeline.stream_vads}


def test_legacy_and_utterance_coexist():
    """A legacy client and an utterance-mode client side by side: A only ever
    hits process(), B only process_utterance()."""

    async def scenario():
        port = _free_port()
        pipeline = _EchoPipeline()
        _, task = await _start_server(FakeConfig(port), pipeline)
        a = b = None
        try:
            a, b = await _connect(port), await _connect(port)
            await _send_json(b, type="utterance_start", id="b1")
            for _ in range(10):
                await a.send(_frame(A))
                await b.send(_frame(B))
            await _send_json(b, type="utterance_end", id="b1")
            got_a = await _next_transcripts(a, 10)
            got_b = await _next_transcripts(b, 1)
        finally:
            await _close_all(a, b)
            await _stop_server(task)
        return got_a, got_b, pipeline.calls

    got_a, got_b, calls = asyncio.run(scenario())
    assert [m["text"] for m in got_a] == ["A"] * 10
    assert [(m["id"], m["text"], m["utterance"]) for m in got_b] == [("b1", "B", True)]
    assert {(kind, marker) for kind, marker, _, _ in calls} == {("process", A), ("utterance", B)}
    assert [n for kind, _, n, _ in calls if kind == "utterance"] == [10 * 480]


def test_disconnect_mid_utterance_is_isolated():
    """A drops mid-utterance: its audio is never transcribed, B's utterance
    completes whole, and no other session's VAD (nor the shared one) is reset."""

    async def scenario():
        port = _free_port()
        pipeline = _EchoPipeline()
        server, task = await _start_server(FakeConfig(port), pipeline)
        a = b = legacy = None
        try:
            legacy = await _connect(port)  # a legacy session, so a stream VAD exists
            await legacy.send(_frame(C))
            await _next_transcripts(legacy, 1)

            a, b = await _connect(port), await _connect(port)
            await _send_utterance(a, "a1", A, 10, end=False)
            await _send_utterance(b, "b1", B, 6, end=False)
            await _barrier(a)
            await _barrier(b)
            a.transport.abort()  # a dropped link: no close handshake
            a = None
            assert await _wait_for(lambda: len(server.registry) == 2)

            for _ in range(4):
                await b.send(_frame(B))
            await _send_json(b, type="utterance_end", id="b1")
            got_b = await _next_transcripts(b, 1)
            await legacy.send(_frame(C))
            await _next_transcripts(legacy, 1)  # the legacy session still works
        finally:
            await _close_all(a, b, legacy)
            await _stop_server(task)
        return got_b, pipeline

    got_b, pipeline = asyncio.run(scenario())
    assert [(m["id"], m["text"]) for m in got_b] == [("b1", "B")]
    assert [(m, n) for kind, m, n, _ in pipeline.calls if kind == "utterance"] == [(B, 10 * 480)]
    assert A not in {marker for _, marker, _, _ in pipeline.calls}, "A's audio was transcribed"
    assert pipeline.vad.resets == 0, "a disconnect must not reset the shared VAD"
    assert [v.resets for v in pipeline.stream_vads] == [0], "another session's VAD was reset"


def test_pause_and_valve_are_per_session():
    """A pauses, then holds the hotkey past the max-length valve; B's
    utterances are unaffected by either."""

    async def scenario():
        port = _free_port()
        pipeline = _EchoPipeline()
        # 1 s cap => 16000 samples => the valve fires on A's 34th frame.
        _, task = await _start_server(FakeConfig(port, max_utterance_seconds=1), pipeline)
        a = b = None
        try:
            a, b = await _connect(port), await _connect(port)
            await _send_json(a, type="pause")
            await _send_utterance(a, "a1", A, 10)  # paused: consumed, not transcribed
            await _send_utterance(b, "b1", B, 10)
            got_b = await _next_transcripts(b, 1)

            await _send_json(a, type="resume")
            await _send_utterance(a, "a2", A, 40, end=False)  # held past the valve
            await _send_utterance(b, "b2", B, 20)  # 9600 samples: under the cap
            got_a = await _next_transcripts(a, 1)
            got_b += await _next_transcripts(b, 1)
        finally:
            await _close_all(a, b)
            await _stop_server(task)
        return got_a, got_b, pipeline.calls

    got_a, got_b, calls = asyncio.run(scenario())
    assert [(m["id"], m["continued"]) for m in got_a] == [("a2", True)]
    assert [(m["id"], m["text"], m["continued"]) for m in got_b] == [
        ("b1", "B", False), ("b2", "B", False),
    ]
    assert [n for _, m, n, _ in calls if m == B] == [10 * 480, 20 * 480]
    assert [n for _, m, n, _ in calls if m == A] == [34 * 480], "paused audio was transcribed"


def test_engine_interleaves_sessions():
    """A queues three utterances; B's arrives while A1 runs => A1, B1, A2, A3.

    Each session keeps at most one job queued, so the FIFO engine thread
    serves sessions round-robin. Event-gated: A1 holds the engine until B1
    has been submitted behind it (A2 can't be — A awaits A1 first).
    """

    async def scenario():
        port = _free_port()
        pipeline = _GatedPipeline()
        _, task, submitted = await _start_spied_server(FakeConfig(port), pipeline)
        a = b = None
        try:
            a, b = await _connect(port), await _connect(port)
            for uid, frames in (("a1", 4), ("a2", 5), ("a3", 6)):
                await _send_utterance(a, uid, A, frames)
            assert await _wait_for(pipeline.engine_held.is_set)
            await _send_utterance(b, "b1", B, 3)
            queued_behind = await _wait_for(lambda: len(submitted) >= 2)
            in_flight = len(submitted)
            pipeline.release.set()
            got_a = await _next_transcripts(a, 3)
            got_b = await _next_transcripts(b, 1)
        finally:
            pipeline.release.set()
            await _close_all(a, b)
            await _stop_server(task)
        return queued_behind, in_flight, got_a, got_b, pipeline.calls

    queued_behind, in_flight, got_a, got_b, calls = asyncio.run(scenario())
    assert queued_behind and in_flight == 2, "only A1 and B1 should be on the engine"
    assert [(m, n) for _, m, n, _ in calls] == [
        (A, 4 * 480), (B, 3 * 480), (A, 5 * 480), (A, 6 * 480),
    ]
    assert [m["id"] for m in got_a] == ["a1", "a2", "a3"]
    assert [m["id"] for m in got_b] == ["b1"]


def test_ping_not_blocked_by_other_sessions(tmp_path):
    """While A's utterance holds the engine, B's learn_correction waits its
    turn but B's ping is answered at once; the correction lands after."""
    from wispr_dragon.correction.dictionary import UserDictionary

    async def scenario():
        port = _free_port()
        pipeline = _GatedPipeline()
        pipeline.dictionary = UserDictionary(path=tmp_path / "d.json")
        _, task = await _start_server(FakeConfig(port), pipeline)
        a = b = None
        try:
            a, b = await _connect(port), await _connect(port)
            await _send_utterance(a, "a1", A, 4)
            assert await _wait_for(pipeline.engine_held.is_set)
            await _send_json(b, type="learn_correction", wrong="teh", correct="the")
            await _send_json(b, type="ping", ts=42)
            # The engine stays held until this arrives: a ping stuck behind the
            # engine would time out here instead.
            first = await _recv_json(b)
            pipeline.release.set()
            second = await _recv_json(b)
            await _next_transcripts(a, 1)
        finally:
            pipeline.release.set()
            await _close_all(a, b)
            await _stop_server(task)
        return first, second, pipeline.dictionary

    first, second, dictionary = asyncio.run(scenario())
    assert first == {"type": "pong", "ts": 42}
    assert second == {"type": "correction_learned", "wrong": "teh", "correct": "the"}
    assert "teh" in dictionary.corrections


def _correction_survives_disconnect(tmp_path, *, behind_own_utterance):
    """B sends a correction while A's utterance holds the engine, then leaves
    before the engine frees up. Returns (saved, B's audio transcribed?)."""
    from wispr_dragon.correction.dictionary import UserDictionary

    async def scenario():
        port = _free_port()
        pipeline = _GatedPipeline()
        pipeline.dictionary = UserDictionary(path=tmp_path / "d.json")
        server, task, submitted = await _start_spied_server(FakeConfig(port), pipeline)
        a = b = None
        try:
            a, b = await _connect(port), await _connect(port)
            await _send_utterance(a, "a1", A, 4)
            assert await _wait_for(pipeline.engine_held.is_set)
            if behind_own_utterance:
                # B's transcription queues behind A1, and B's correction waits
                # in B's own event queue behind that transcription.
                await _send_utterance(b, "b1", B, 4)
                assert await _wait_for(lambda: len(submitted) == 2)
                await _send_json(b, type="learn_correction", wrong="teh", correct="the")
                await _barrier(b)
            else:
                # The save itself is already on the engine queue, behind A1.
                await _send_json(b, type="learn_correction", wrong="teh", correct="the")
                assert await _wait_for(lambda: len(submitted) == 2)
            await b.close()  # the lid closes
            assert await _wait_for(lambda: len(server.registry) == 1)
            pipeline.release.set()
            saved = await _wait_for(lambda: "teh" in pipeline.dictionary.corrections)
            await _next_transcripts(a, 1)
        finally:
            pipeline.release.set()
            await _close_all(a, b)
            await _stop_server(task)
        return saved, B in {marker for _, marker, _, _ in pipeline.calls}

    return asyncio.run(scenario())


def test_correction_on_the_engine_queue_survives_disconnect(tmp_path):
    saved, _ = _correction_survives_disconnect(tmp_path, behind_own_utterance=False)
    assert saved, "a correction queued on the engine was lost when its session closed"


def test_correction_still_in_the_session_queue_survives_disconnect(tmp_path):
    saved, b_transcribed = _correction_survives_disconnect(tmp_path, behind_own_utterance=True)
    assert saved, "a correction waiting in the session's queue was lost on disconnect"
    assert not b_transcribed, "the closed session's utterance should not be transcribed"


def test_pipeline_error_closes_only_that_session():
    """An engine failure in one session closes it (1011); the other carries on."""

    class _FailsForA(_EchoPipeline):
        def process_utterance(self, audio, trim=True):
            if _marker(audio) == A:
                raise RuntimeError("engine exploded")
            return super().process_utterance(audio, trim)

    async def scenario():
        import websockets

        port = _free_port()
        _, task = await _start_server(FakeConfig(port), _FailsForA())
        a = b = None
        try:
            a, b = await _connect(port), await _connect(port)
            await _send_utterance(a, "a1", A, 4)
            error = closed = None
            try:
                while True:
                    msg = await _recv_json(a)
                    if msg["type"] == "error":
                        error = msg["code"]
            except websockets.exceptions.ConnectionClosed as e:
                closed = e.code
            await _send_utterance(b, "b1", B, 4)
            got_b = await _next_transcripts(b, 1)
        finally:
            await _close_all(a, b)
            await _stop_server(task)
        return error, closed, got_b

    error, closed, got_b = asyncio.run(scenario())
    assert (error, closed) == ("pipeline_error", 1011)
    assert [m["text"] for m in got_b] == ["B"]


def test_session_logs_carry_sid(caplog, tmp_path):
    """Every per-session line is prefixed [sid peer]; open/close lines carry
    occupancy; dictated text and corrections never reach INFO."""
    from wispr_dragon.correction.dictionary import UserDictionary

    caplog.set_level(logging.DEBUG, logger="wispr_dragon")
    pipeline = FakePipeline("secret words")
    pipeline.dictionary = UserDictionary(path=tmp_path / "d.json")

    async def scenario():
        port = _free_port()
        server, task = await _start_server(FakeConfig(port), pipeline)
        try:
            ws = await _connect(port)
            await _send_utterance(ws, "u1", A, 4)
            await _next_transcripts(ws, 1)
            await _send_json(ws, type="learn_correction", wrong="zorblax", correct="Quuxberg")
            while (await _recv_json(ws))["type"] != "correction_learned":
                pass
            await ws.close()
            assert await _wait_for(lambda: len(server.registry) == 0)
        finally:
            await _stop_server(task)

    asyncio.run(scenario())
    tagged = [r for r in caplog.records if hasattr(r, "sid")]
    opened = [r.getMessage() for r in tagged if "Session opened" in r.getMessage()]
    closed = [r.getMessage() for r in tagged if "Session closed" in r.getMessage()]
    assert len(opened) == 1 and len(closed) == 1
    match = re.fullmatch(r"\[(s\d+) 127\.0\.0\.1:\d+\] Session opened \(1/8\)", opened[0])
    assert match, opened[0]
    sid = match.group(1)
    assert all(r.sid == sid and r.getMessage().startswith(f"[{sid} ") for r in tagged)
    assert re.search(
        r"Session closed after [\d.]+ s \(mode=utterance, transcripts=1, code=1000\) \(0/8\)$",
        closed[0],
    ), closed[0]
    for words in ("secret words", "zorblax", "Quuxberg"):
        assert not any(
            words in r.getMessage() for r in caplog.records if r.levelno >= logging.INFO
        ), f"{words!r} logged above DEBUG: the user's words must stay DEBUG-only"
        assert any(words in r.getMessage() for r in caplog.records), \
            f"{words!r} should still be logged at DEBUG (or this check is vacuous)"
