"""One client connection to the recognition server.

A :class:`Session` owns everything that belongs to a single connection: its
ordered event queue, utterance buffer, pause flag and — for legacy clients that
let the server VAD-segment a continuous stream — its own VAD. The
:class:`~wispr_dragon.server.websocket_server.WebSocketServer` owns what is
shared: listeners, admission, the session registry, the pipeline and the
single engine thread.

Threading rule: session state is touched only on the event loop; shared
pipeline state only on the engine thread (via ``server.run_engine``). A session
never has more than one engine job in flight — its process task awaits each
one — so the engine's FIFO queue serves sessions round-robin. No locks.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import time
from collections.abc import Callable, Mapping, MutableMapping
from typing import TYPE_CHECKING, Any, TypeVar

import numpy as np
import numpy.typing as npt
import websockets

from wispr_dragon import __version__
from wispr_dragon.server.auth import Identity

if TYPE_CHECKING:
    from websockets.server import WebSocketServerProtocol

    from wispr_dragon.audio.vad import VoiceActivityDetector
    from wispr_dragon.server.websocket_server import WebSocketServer

    _AdapterBase = logging.LoggerAdapter[logging.Logger]
else:
    _AdapterBase = logging.LoggerAdapter

logger = logging.getLogger(__name__)

T = TypeVar("T")
Audio = npt.NDArray[np.float32]

# Advertised in the `ready` payload so a client can tell whether this server
# understands utterance framing, and fall back to the silence-flush hack if not.
SERVER_FEATURES = ["utterance"]

# Incoming message limits. Clients stream 30 ms int16 frames (960 bytes); the
# caps leave generous headroom while keeping one connection from ballooning
# server memory with oversized frames or an unread backlog.
MAX_MESSAGE_BYTES = 256 * 1024
MAX_QUEUED_FRAMES = 2000  # audio frames awaiting the engine: ~60 s at 30 ms
# Control events (utterance markers, pause/resume, corrections) awaiting the
# engine. Never dropped — losing a marker would corrupt utterance framing — so
# a client past this cap is misbehaving and the session is closed instead. A
# real client sends a few per utterance; this is far above any honest backlog.
MAX_QUEUED_CONTROL = 256
CLOSE_POLICY_VIOLATION = 1008
MAX_CORRECTION_CHARS = 200

_INT16_SCALE = np.float32(1 / 32768)  # a power of two: scaling is exact


def format_peer(address: object) -> str:
    """``host:port`` for a socket address (``[host]:port`` for IPv6)."""
    if isinstance(address, tuple) and len(address) >= 2:
        host, port = str(address[0]), address[1]
        return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return "?" if address is None else str(address)


class SessionLogAdapter(_AdapterBase):
    """Prefixes every line with ``[sid peer]`` and tags the record with them.

    The ``sid`` / ``peer`` record attributes let a handler or test filter one
    session's lines without parsing the message.
    """

    def __init__(self, base: logging.Logger, sid: str, peer: str) -> None:
        super().__init__(base, {"sid": sid, "peer": peer})
        self._prefix = f"[{sid} {peer}] "

    def process(
        self, msg: Any, kwargs: MutableMapping[str, Any]
    ) -> tuple[Any, MutableMapping[str, Any]]:
        kwargs["extra"] = {**(kwargs.get("extra") or {}), **(self.extra or {})}
        return self._prefix + str(msg), kwargs


class Session:
    """State and behaviour of one authenticated client connection.

    Everything the client sends — audio frames, utterance markers, pause /
    resume and learned corrections — goes through ONE ordered queue consumed by
    :meth:`_process_events`, so each takes effect exactly where it sat on the
    wire. Only ``ping`` is answered straight from the receive loop, so a
    keepalive never waits behind the engine.
    """

    def __init__(
        self,
        sid: str,
        ws: WebSocketServerProtocol,
        identity: Identity,
        server: WebSocketServer,
    ) -> None:
        self.sid = sid
        self.ws = ws
        self.identity = identity
        self.server = server
        self.peer = format_peer(getattr(ws, "remote_address", None))
        self.log = SessionLogAdapter(logger, sid, self.peer)
        self.opened_at = time.monotonic()
        # Features this client negotiated (protocol P2 `hello`). Empty until
        # negotiation exists, so notify(requires=...) sends nothing yet.
        self.client_features: frozenset[str] = frozenset()

        # Unbounded so putting never blocks the receive loop; audio and control
        # events are capped separately (queued_audio / queued_control).
        self.events: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self.queued_audio = 0
        self.queued_control = 0
        self.frames_dropped = 0
        self._dropping = False  # inside a queue-full episode (warned once)
        self.paused = False

        # A connection stays in legacy VAD-segmentation mode until the client
        # sends its first `utterance_start`; then it latches into utterance mode
        # for the rest of its life. That keeps older clients working untouched.
        self.utterance_mode = False
        self.utterance_buf: list[Audio] = []
        self.utterance_samples = 0
        self.utterance_id: Any = None

        # Legacy mode only: this stream's own VAD, created on its first frame.
        self.legacy_vad: VoiceActivityDetector | None = None
        self._legacy_started = False

        self.process_task: asyncio.Task[None] | None = None
        self.transcripts = 0

    @property
    def mode(self) -> str:
        """``utterance``, ``legacy`` or ``idle`` (no audio processed yet)."""
        if self.utterance_mode:
            return "utterance"
        return "legacy" if self._legacy_started else "idle"

    # --- lifecycle ------------------------------------------------------------

    async def run(self) -> None:
        """Send ``ready``, then serve the connection until it closes."""
        ws = self.ws
        try:
            await ws.send(json.dumps({
                "type": "ready",
                "server_version": __version__,
                "features": SERVER_FEATURES,
            }))
            self.process_task = asyncio.create_task(self._process_events())

            async for message in ws:
                if isinstance(message, bytes):
                    self._queue_audio(message)
                    continue
                try:
                    data = json.loads(message)
                except json.JSONDecodeError:
                    # The content may be the user's words: DEBUG only.
                    self.log.warning("Invalid JSON from client (%d chars)", len(message))
                    self.log.debug("Invalid JSON was: %s", message[:100])
                    continue
                if not isinstance(data, dict):
                    self.log.warning("Ignoring non-object control message")
                    continue
                await self._handle_control_message(data)

        except websockets.exceptions.ConnectionClosed:
            self.log.debug("Connection closed by client")
        except Exception:
            self.log.exception("Error in connection handler")
            try:
                await ws.close(code=1011, reason="internal_error")
            except Exception:
                pass
        finally:
            await self._teardown()

    async def _teardown(self) -> None:
        try:
            await self._stop_processing()
        finally:
            # Corrections the user already made must survive the disconnect;
            # transcriptions have nowhere to go and are dropped.
            self._save_queued_corrections()
            if self.utterance_buf:
                self.log.info("Discarding partial utterance on disconnect")
            self._reset_utterance()
            # This stream's VAD dies with it; no other session's VAD is
            # touched. (An engine job still running holds its own reference.)
            self.legacy_vad = None

    async def _stop_processing(self) -> None:
        """Cancel the process task. A queued (not started) transcription job
        is cancelled with it; a correction being saved is shielded."""
        task = self.process_task
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            # Expected: that is the task we just cancelled. But if the handler
            # itself is being cancelled (server shutdown), let that through.
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise

    def _save_queued_corrections(self) -> None:
        """Hand corrections still waiting in the event queue to the engine.

        Fire-and-forget, in wire order: the session is gone, so nobody awaits
        them and no ``correction_learned`` is sent.
        """
        pending = []
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except asyncio.QueueEmpty:
                break
            if kind == "learn":
                pending.append(payload)
        if not pending:
            return
        self.log.info("Saving %d correction(s) still queued at disconnect", len(pending))
        for wrong, correct, always in pending:
            self.server.submit_engine(self._correction_job(wrong, correct, always))

    async def notify(self, msg: Mapping[str, Any], *, requires: str | None = None) -> bool:
        """Send a server-initiated message; False if it wasn't sent.

        ``requires`` names a client feature negotiated at session start; a
        client that didn't ask for it never sees the message (old clients
        would only log an unknown type, but there is no reason to send it).
        """
        if requires is not None and requires not in self.client_features:
            return False
        try:
            await self.ws.send(json.dumps(msg))
        except websockets.exceptions.ConnectionClosed:
            return False
        return True

    async def close(self, code: int, reason: str) -> None:
        """End the session from the server side (e.g. a revoked device).

        The receive loop then sees the close, and the server deregisters the
        session as usual.
        """
        self.log.info("Closing session (%d %s)", code, reason)
        await self.ws.close(code=code, reason=reason)

    # --- receive loop -----------------------------------------------------------

    def _queue_audio(self, frame: bytes) -> None:
        """Decode one int16 PCM frame and queue it behind earlier events."""
        if len(frame) % 2 or len(frame) > MAX_MESSAGE_BYTES:
            self.log.warning("Dropping malformed audio frame (%d bytes)", len(frame))
            return
        if self.queued_audio >= MAX_QUEUED_FRAMES:
            self.frames_dropped += 1
            if not self._dropping:
                # Once per episode: per frame this was ~33 lines a second.
                self._dropping = True
                self.log.warning(
                    "Audio queue full (%d frames) — dropping audio until the engine catches up",
                    MAX_QUEUED_FRAMES,
                )
            return
        if self._dropping and self.queued_audio < MAX_QUEUED_FRAMES // 2:
            self._dropping = False
            self.log.info("Audio queue recovered (%d frame(s) dropped so far)",
                          self.frames_dropped)
        audio = np.frombuffer(frame, dtype=np.int16).astype(np.float32)
        audio *= _INT16_SCALE  # in place: one allocation per frame, not two
        self.queued_audio += 1
        self.events.put_nowait(("audio", audio))

    async def _handle_control_message(self, data: dict[str, Any]) -> None:
        """Handle one JSON control message from the client."""
        msg_type = data.get("type")

        if msg_type in ("pause", "resume"):
            # In wire order, like the utterance markers: frames sent before a
            # pause are still transcribed.
            if await self._queue_control(msg_type, None):
                self.log.debug("Client %sd recording", msg_type)
        elif msg_type == "ping":
            ts = data.get("ts", 0)
            await self.ws.send(json.dumps({"type": "pong", "ts": ts}))
        elif msg_type == "learn_correction":
            correction = self._parse_correction(data)
            if correction is not None:
                # Through the ordered queue, never awaited here: the receive
                # loop (ping, audio intake) must not wait on the engine.
                await self._queue_control("learn", correction)
        elif msg_type == "utterance_start":
            utterance_id = data.get("id")
            # Markers wait behind any audio already queued (never dropped).
            if not await self._queue_control("start", utterance_id):
                return
            try:
                await self.ws.send(json.dumps({"type": "utterance_ack", "id": utterance_id}))
            except Exception:
                pass
        elif msg_type == "utterance_end":
            if await self._queue_control("end", data.get("id")):
                self.log.debug("Utterance end requested: %s", data.get("id"))
        else:
            self.log.warning("Unknown message type: %s", msg_type)

    async def _queue_control(self, kind: str, payload: Any) -> bool:
        """Queue a control event behind earlier events; False if over the cap.

        Over the cap the session is closed (1008), not trimmed: dropping a
        marker or a pause would silently corrupt the stream's framing.
        """
        if self.queued_control >= MAX_QUEUED_CONTROL:
            self.log.warning(
                "Too many control messages waiting (%d) — closing the session",
                MAX_QUEUED_CONTROL,
            )
            await self.ws.close(code=CLOSE_POLICY_VIOLATION, reason="control_queue_full")
            return False
        self.queued_control += 1
        self.events.put_nowait((kind, payload))
        return True

    def _parse_correction(self, data: dict[str, Any]) -> tuple[str, str, bool] | None:
        """Validate a ``learn_correction`` message; None if it's unusable."""
        wrong, correct = data.get("wrong"), data.get("correct")
        if not isinstance(wrong, str) or not isinstance(correct, str):
            self.log.warning("learn_correction ignored: fields must be strings")
            return None
        wrong, correct = wrong.strip(), correct.strip()
        if not wrong or not correct:
            return None
        if len(wrong) > MAX_CORRECTION_CHARS or len(correct) > MAX_CORRECTION_CHARS:
            self.log.warning("learn_correction ignored: longer than %d chars",
                             MAX_CORRECTION_CHARS)
            return None
        return wrong, correct, bool(data.get("always"))

    # --- event processing (one task per session) ---------------------------------

    async def _process_events(self) -> None:
        """Consume this session's events in wire order."""
        events = self.events
        try:
            while True:
                kind, payload = await events.get()

                if kind == "audio":
                    self.queued_audio -= 1
                else:
                    self.queued_control -= 1
                if kind == "start":
                    self._begin_utterance(payload)
                elif kind == "end":
                    await self._finalize_utterance()
                elif kind in ("pause", "resume"):
                    self.paused = kind == "pause"
                elif kind == "learn":
                    await self._learn_correction(*payload)
                elif self.paused:
                    continue  # audio while paused is consumed, not transcribed
                elif self.utterance_mode:
                    # Accumulate; the hotkey (not the VAD) delimits the utterance.
                    self.utterance_buf.append(payload)
                    self.utterance_samples += payload.shape[0]
                    # Read at check time so a live settings change applies.
                    if self.utterance_samples >= self.server.max_utterance_samples():
                        self.log.info("Utterance hit max length — force-finalizing")
                        await self._finalize_utterance(continued=True)
                else:
                    await self._process_legacy_frame(payload)

        except asyncio.CancelledError:
            raise
        except websockets.exceptions.ConnectionClosed:
            self.log.info("Connection closed while sending transcript")
        except Exception as e:
            # Don't leave the client streaming into a queue nobody reads: report
            # and close, so it reconnects to a fresh session. Other sessions
            # are unaffected.
            self.log.exception("Error in audio processing loop")
            try:
                await self.ws.send(json.dumps({
                    "type": "error", "code": "pipeline_error", "message": str(e),
                }))
                await self.ws.close(code=1011, reason="pipeline_error")
            except Exception:
                pass

    async def _engine(self, fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
        """Run blocking pipeline work on the shared engine thread."""
        return await self.server.run_engine(functools.partial(fn, *args, **kwargs), log=self.log)

    def _begin_utterance(self, utterance_id: Any) -> None:
        """Start buffering a hotkey-delimited utterance.

        The first such marker latches this connection into utterance mode. A
        fresh start while a buffer is in flight (rapid re-press / barge-in)
        discards the old audio rather than emitting a stale transcript.
        """
        if not self.utterance_mode:
            self.log.info("Client uses utterance framing — VAD will trim, not split")
            self.utterance_mode = True
            self.legacy_vad = None  # never used again
        if self.utterance_buf:
            self.log.debug("Discarding in-flight utterance buffer on new start")
        self._reset_utterance()
        self.utterance_id = utterance_id

    def _reset_utterance(self) -> None:
        """Drop any buffered utterance audio (also used on disconnect)."""
        self.utterance_buf = []
        self.utterance_samples = 0
        self.utterance_id = None

    async def _finalize_utterance(self, continued: bool = False) -> None:
        """Transcribe the buffered utterance in one pass and send the result.

        ``continued=True`` means the max-length valve fired mid-utterance rather
        than the user releasing the hotkey; the id is kept so the client can tell
        the pieces belong together, and buffering resumes for the remainder.
        """
        if not self.utterance_buf:
            self.utterance_samples = 0
            return

        audio = np.concatenate(self.utterance_buf)
        utterance_id = self.utterance_id
        self.utterance_buf = []
        self.utterance_samples = 0
        if not continued:
            self.utterance_id = None

        result = await self._engine(self.server.pipeline_runner.process_utterance, audio)
        if not result:
            return
        try:
            await self.ws.send(json.dumps({
                "type": "transcript",
                "text": result,
                "final": True,
                "language": self.server.config.engine.language,
                "duration": audio.shape[0] / self.server.sample_rate,
                "id": utterance_id,
                "utterance": True,
                "continued": continued,
            }))
            self.transcripts += 1
            self.log.debug("Sent utterance transcript: %s", result)
        except websockets.exceptions.ConnectionClosed:
            self.log.info("Connection closed while sending utterance transcript")

    async def _process_legacy_frame(self, audio: Audio) -> None:
        """Legacy clients: a VAD splits the continuous stream into segments."""
        pipeline = self.server.pipeline_runner
        if not self._legacy_started:
            # This stream gets its own VAD (speech buffer + Silero RNN state),
            # created on the engine thread like every other VAD call, so
            # concurrent legacy sessions never mix audio or reset each other.
            self._legacy_started = True
            self.legacy_vad = await self._engine(pipeline.new_stream_vad)
            self.log.info("Client streams without utterance framing — VAD segments it")
        result = await self._engine(pipeline.process, audio, vad=self.legacy_vad)
        if result:
            await self.ws.send(json.dumps({
                "type": "transcript",
                "text": result,
                "final": True,
                "language": self.server.config.engine.language,
                "duration": audio.shape[0] / self.server.sample_rate,
            }))
            self.transcripts += 1
            self.log.debug("Sent transcript: %s", result)

    async def _learn_correction(self, wrong: str, correct: str, always: bool) -> None:
        """Persist a learned correction so it auto-applies to future transcripts.

        "always" records it at the auto-apply threshold so the fix applies
        without confirmation next time; otherwise it is one observation.
        """
        # On the engine thread, so it never mutates the dictionary mid-transcript.
        # Shielded: if the session closes while this waits behind another
        # session's transcription, the correction is still saved.
        saved = await self.server.run_engine(
            self._correction_job(wrong, correct, always), log=self.log, shield=True
        )
        if not saved:
            return
        # The user's own words: DEBUG only.
        self.log.debug("Learned correction: '%s' -> '%s' (always=%s)", wrong, correct, always)
        try:
            await self.ws.send(json.dumps({
                "type": "correction_learned", "wrong": wrong, "correct": correct,
            }))
        except Exception:
            pass

    def _correction_job(self, wrong: str, correct: str, always: bool) -> Callable[[], bool]:
        threshold = self.server.config.correction.auto_apply_threshold
        count = max(threshold, 1) if always else 1
        return functools.partial(
            _save_correction, self.server.pipeline_runner, wrong, correct, count, self.log
        )


def _save_correction(
    pipeline: Any, wrong: str, correct: str, count: int, log: SessionLogAdapter
) -> bool:
    """Engine thread: record a correction; False if it wasn't saved.

    Never raises: it may run after its session is gone (shielded, or queued at
    disconnect), where nobody would see the exception — so it logs instead.
    """
    dictionary = getattr(pipeline, "dictionary", None)
    if dictionary is None:
        log.warning("learn_correction received but no dictionary loaded")
        return False
    try:
        dictionary.add_correction(wrong, correct, count=count)
    except Exception:
        log.exception("Could not save a learned correction")
        return False
    return True
