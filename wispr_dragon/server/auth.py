"""Connection authentication for the recognition server.

An :class:`Authenticator` turns an incoming WebSocket handshake into an
:class:`Identity` (or ``None`` to refuse it with close 4001). The identity is
attached to the session for its whole life, so later features — per-device
keys and revocation, an admin role, per-user vocabulary — key off it without
touching the admission path.

Today there is one shared API key (:class:`SharedKeyAuthenticator`); every
client that presents it is the same :data:`SHARED_IDENTITY`.
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Identity:
    """Who a session belongs to. Immutable once the session exists."""

    device_id: str
    name: str
    role: str  # "dictate" today; an admin role can come with per-device keys


# Everyone holding the shared key (or every client, when no key is configured).
SHARED_IDENTITY = Identity(device_id="shared", name="shared key", role="dictate")


class Handshake(Protocol):
    """The part of a server-side websocket an authenticator may read."""

    @property
    def request_headers(self) -> Mapping[str, str]: ...


class Authenticator(Protocol):
    """Decides whether a connection may open a session, and as whom.

    Must never raise for bad client input (a junk header is a refusal, not a
    crash), and must not block the event loop: slow checks (e.g. bcrypt) belong
    in a small dedicated thread pool, not on the loop or the engine thread.
    """

    async def authenticate(self, websocket: Handshake) -> Identity | None: ...


class SharedKeyAuthenticator:
    """Today's scheme: one bearer token shared by all of the user's devices.

    An empty key accepts every connection (the server warns about this at
    startup).
    """

    def __init__(self, api_key: str) -> None:
        # Copied once: fine while keys are restart-only. If live settings (#3)
        # ever make the key live, rebuild the authenticator on change.
        self._expected = f"Bearer {api_key}".encode("utf-8", "surrogateescape")
        self._open = not api_key

    async def authenticate(self, websocket: Handshake) -> Identity | None:
        if self._open:
            return SHARED_IDENTITY
        provided = websocket.request_headers.get("Authorization", "")
        # websockets decodes headers as ASCII + surrogateescape; round-trip the
        # same way so a junk header is a plain mismatch, not an exception.
        if hmac.compare_digest(provided.encode("utf-8", "surrogateescape"), self._expected):
            return SHARED_IDENTITY
        return None
