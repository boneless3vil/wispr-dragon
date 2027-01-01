"""Asyncio WebSocket server for Wispr Dragon speech-to-text service."""

import asyncio
import itertools
import logging
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Callable, Iterator, Optional, TypeVar, Union

import websockets
from websockets.server import WebSocketServerProtocol

from wispr_dragon.config import Config
from wispr_dragon.server.auth import Authenticator, Identity, SharedKeyAuthenticator
from wispr_dragon.server.session import MAX_MESSAGE_BYTES, Session, format_peer

if TYPE_CHECKING:
    from wispr_dragon.server.pipeline_runner import PipelineRunner

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Close codes for a refused connection. Clients key their reaction off the
# code alone (4000 → "busy", retry with a short backoff; 4001 → stop for good);
# the reason only refines the message shown to the user.
CLOSE_SERVER_FULL = 4000
CLOSE_REASON_SERVER_FULL = "server_full"
CLOSE_UNAUTHORIZED = 4001

# A session's engine job that waited longer than this behind other sessions'
# work is logged as a WARNING (shorter waits that actually queued: DEBUG).
QUEUE_WAIT_WARN_S = 2.0
_QUEUE_WAIT_LOG_S = 0.01  # an idle engine starts a job well inside this

# Session ids are unique for the life of the process: s1, s2, ...
_SESSION_IDS = itertools.count(1)

# The websockets library logs every request header — the API key included —
# and every frame (dictated text) at DEBUG. Its server gets a logger of its own,
# pinned at INFO, so --verbose (root at DEBUG) can never put those in the log.
_WEBSOCKETS_LOG = logging.getLogger("wispr_dragon.server.websockets")
_WEBSOCKETS_LOG.setLevel(logging.INFO)


class SessionRegistry:
    """The open sessions, across every listener. Event-loop only."""

    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}

    def __len__(self) -> int:
        return len(self._sessions)

    def __iter__(self) -> Iterator[Session]:
        return iter(list(self._sessions.values()))  # a snapshot: safe across awaits

    def add(self, session: Session) -> None:
        self._sessions[session.sid] = session

    def remove(self, session: Session) -> None:
        self._sessions.pop(session.sid, None)

    async def broadcast(self, msg: dict, *, requires: Optional[str] = None) -> int:
        """Send ``msg`` to every session (that negotiated ``requires``).

        Returns how many sessions it was sent to.
        """
        sent = await asyncio.gather(
            *(s.notify(msg, requires=requires) for s in self), return_exceptions=True
        )
        return sum(1 for ok in sent if ok is True)

    async def close_where(
        self, predicate: Callable[[Session], bool], code: int, reason: str
    ) -> int:
        """Close every session matching ``predicate``; returns how many.

        E.g. revoking a device: ``close_where(lambda s: s.identity.device_id
        == d, 4001, "revoked")`` (4001 already stops a client retrying).
        """
        doomed = [s for s in self if predicate(s)]
        await asyncio.gather(*(s.close(code, reason) for s in doomed), return_exceptions=True)
        return len(doomed)


class WebSocketServer:
    """Accepts client connections and runs one :class:`Session` per client.

    The server owns what is shared: the listener(s), authentication, admission
    (``server.max_connections``), the session registry, the pipeline and the
    single engine thread. Everything per-connection lives in the session.

    Engine work from all sessions runs on ONE worker thread, in submission
    order. Each session awaits its engine job before taking its next event, so
    it has at most one job queued and the FIFO serves sessions round-robin.
    """

    def __init__(
        self,
        config: Config,
        pipeline_runner: "PipelineRunner",
        authenticator: Optional[Authenticator] = None,
    ):
        """Initialize WebSocket server.

        Args:
            config: Config object with server settings
            pipeline_runner: PipelineRunner instance to process audio
            authenticator: decides who may connect; default: the shared API key
        """
        self.config = config
        self.pipeline_runner = pipeline_runner
        self.host = config.server.host
        self.port = config.server.port
        self.sample_rate = config.audio.sample_rate
        self.authenticator: Authenticator = (
            authenticator or SharedKeyAuthenticator(config.server.api_key)
        )
        self.registry = SessionRegistry()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wispr-engine")

    # --- settings read at use time (so a live settings swap applies) ---------

    @property
    def max_connections(self) -> int:
        return self.config.server.max_connections

    def max_utterance_samples(self) -> int:
        """Utterance-mode safety valve, in samples."""
        return int(self.sample_rate * self.config.audio.max_utterance_seconds)

    # --- engine ----------------------------------------------------------------

    async def run_engine(
        self,
        job: Callable[[], T],
        *,
        log: Union[logging.Logger, logging.LoggerAdapter, None] = None,
        shield: bool = False,
    ) -> T:
        """Run blocking pipeline work on the single engine thread.

        Cancelling the caller cancels a job that hasn't started yet (a
        transcription for a session that just closed) — unless ``shield``,
        which runs it regardless (saving a correction the user already made).
        Logs how long the job queued behind other sessions' work (DEBUG when
        it queued at all, WARNING past ``QUEUE_WAIT_WARN_S``).
        """
        loop = asyncio.get_running_loop()
        submitted = time.monotonic()
        started = finished = submitted

        def timed() -> T:
            nonlocal started, finished
            started = time.monotonic()
            try:
                return job()
            finally:
                finished = time.monotonic()

        future = loop.run_in_executor(self._executor, timed)
        result = await (asyncio.shield(future) if shield else future)
        waited = started - submitted
        if waited >= _QUEUE_WAIT_LOG_S:
            (log or logger).log(
                logging.WARNING if waited > QUEUE_WAIT_WARN_S else logging.DEBUG,
                "Engine job queued %.2f s behind other work (ran %.2f s)",
                waited, finished - started,
            )
        return result

    def submit_engine(self, job: Callable[[], object]) -> None:
        """Queue engine work that nobody awaits (e.g. a closed session's
        pending corrections). ``job`` must handle its own errors."""
        try:
            self._executor.submit(job)
        except RuntimeError:  # executor already shut down: the server stopped
            logger.warning("Engine stopped — queued work dropped")

    # --- connections -------------------------------------------------------------

    def _has_capacity(self, identity: Identity) -> bool:
        """Room for one more session? (``identity`` lets per-device keys
        reserve a slot for an admin role later.)"""
        return len(self.registry) < self.max_connections

    async def handler(self, websocket: WebSocketServerProtocol, path: str = "") -> None:
        """Admit one connection and serve it as a session.

        Order: authenticate → capacity check → register. Authenticating first
        means an unauthenticated peer can't probe occupancy and 4001 wins over
        4000. The check and the registration have no ``await`` between them,
        so they are atomic on the event loop.

        Args:
            websocket: WebSocket connection
            path: Connection path (unused)
        """
        peer = format_peer(websocket.remote_address)
        logger.debug("New connection from %s", peer)

        identity = await self.authenticator.authenticate(websocket)
        if identity is None:
            logger.warning("Rejecting connection from %s: unauthorized", peer)
            await websocket.close(code=CLOSE_UNAUTHORIZED, reason="unauthorized")
            return

        if not self._has_capacity(identity):
            logger.warning(
                "Rejecting connection from %s: server full (%d/%d sessions)",
                peer, len(self.registry), self.max_connections,
            )
            await websocket.close(code=CLOSE_SERVER_FULL, reason=CLOSE_REASON_SERVER_FULL)
            return

        session = Session(f"s{next(_SESSION_IDS)}", websocket, identity, self)
        self.registry.add(session)
        try:
            session.log.info("Session opened (%d/%d)", len(self.registry), self.max_connections)
            await session.run()
        finally:
            self.registry.remove(session)
            extra = f", {session.frames_dropped} frame(s) dropped" if session.frames_dropped else ""
            session.log.info(
                "Session closed after %.1f s (mode=%s, transcripts=%d, code=%s%s) (%d/%d)",
                time.monotonic() - session.opened_at, session.mode, session.transcripts,
                getattr(websocket, "close_code", None), extra,
                len(self.registry), self.max_connections,
            )

    async def broadcast(self, msg: dict, *, requires: Optional[str] = None) -> int:
        """Send a server-initiated message to every open session (see registry)."""
        return await self.registry.broadcast(msg, requires=requires)

    async def close_where(
        self, predicate: Callable[[Session], bool], code: int, reason: str
    ) -> int:
        """Close the open sessions matching ``predicate`` (see registry)."""
        return await self.registry.close_where(predicate, code, reason)

    def _ssl_context(self) -> Optional[ssl.SSLContext]:
        """TLS context from server.tls_cert/tls_key, or None for plain ws://."""
        cert, key = self.config.server.tls_cert, self.config.server.tls_key
        if not cert and not key:
            return None
        if not (cert and key):
            raise ValueError("server.tls_cert and server.tls_key must be set together")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        return context

    async def start(self) -> None:
        """Start the WebSocket server (blocks until stopped)."""
        ssl_context = self._ssl_context()
        scheme = "wss" if ssl_context else "ws"
        logger.info("Starting WebSocket server on %s://%s:%d", scheme, self.host, self.port)
        if ssl_context is None and self.host not in ("127.0.0.1", "::1", "localhost"):
            logger.warning(
                "Connections are not encrypted: dictation and the API key can be read on "
                "the network. Run with --server --enable-tls to encrypt them."
            )
        if not self.config.server.api_key:
            logger.warning(
                "No api_key configured — server accepts unauthenticated connections. "
                "Run with --print-key to generate one."
            )
        if self.max_connections == 1:
            logger.info("max_connections=1: a second device will be refused (4000)")
        else:
            logger.info("Accepting up to %d concurrent sessions", self.max_connections)

        try:
            async with websockets.serve(
                self.handler, self.host, self.port,
                ssl=ssl_context, max_size=MAX_MESSAGE_BYTES, logger=_WEBSOCKETS_LOG,
            ):
                logger.info("WebSocket server listening")
                # KeyboardInterrupt surfaces at the asyncio.run() boundary in
                # _handle_server_mode, not here — just wait forever.
                await asyncio.Future()
        finally:
            # Every session has been torn down by now (serve() waits for the
            # handlers), and each cancelled its unstarted transcriptions, so
            # whatever is still queued is correction saves: let those finish
            # (cancel_futures=False) without blocking the shutdown on them.
            self._executor.shutdown(wait=False, cancel_futures=False)
