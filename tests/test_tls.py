"""Encrypted connections: the certificate, and trusting only that one."""

import asyncio
import ssl
import sys

import pytest
import websockets

from wispr_dragon.client import tls_pin
from wispr_dragon.client.websocket_client import WebSocketClient, probe_server_async
from wispr_dragon.server.tls import cert_fingerprint, generate_cert

pytest.importorskip("cryptography")


@pytest.fixture
def cert(tmp_path):
    return generate_cert(tmp_path / "tls", ["192.168.1.10"])


class Server:
    """A TLS WebSocket server that records the API keys it is sent."""

    def __init__(self, cert):
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(*cert)
        self.keys = []

    async def _handle(self, ws):
        self.keys.append(ws.request_headers.get("Authorization"))
        await ws.send('{"type": "ready", "server_version": "9"}')
        await ws.wait_closed()

    async def __aenter__(self):
        self.server = await websockets.serve(self._handle, "127.0.0.1", 0, ssl=self.context)
        self.url = f"wss://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()


def test_setup_again_keeps_the_certificate(cert, tmp_path):
    before = cert_fingerprint(cert[0])
    assert generate_cert(tmp_path / "tls", ["other"]) == cert
    assert cert_fingerprint(cert[0]) == before


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_private_key_is_owner_only(cert):
    assert cert[1].stat().st_mode & 0o077 == 0


def test_connects_with_the_right_fingerprint(cert):
    async def scenario():
        async with Server(cert) as server:
            result = await probe_server_async(
                server.url, "secret", tls_fingerprint=cert_fingerprint(cert[0]))
            assert result.ok, result.message
            assert server.keys == ["Bearer secret"]
    asyncio.run(scenario())


def test_wrong_certificate_never_sees_the_api_key(cert):
    statuses = []

    async def scenario():
        async with Server(cert) as server:
            client = WebSocketClient(server.url, "secret", on_status=statuses.append,
                                     tls_fingerprint="ab" * 32)
            assert await client.connect() is False
            result = await probe_server_async(server.url, "secret", tls_fingerprint="ab" * 32)
            assert not result.ok and "fingerprint" in result.message
            assert server.keys == []
    asyncio.run(scenario())
    assert statuses == ["untrusted"]


def test_without_a_fingerprint_a_self_signed_server_is_refused(cert):
    async def scenario():
        async with Server(cert) as server:
            result = await probe_server_async(server.url, "secret")
            assert not result.ok and "--print-key" in result.message
            assert server.keys == []
    asyncio.run(scenario())


def test_fingerprint_formats():
    plain = "ab" * 32
    printed = "SHA256:" + ":".join(["AB"] * 32)
    assert tls_pin.normalize_fingerprint(printed) == plain
    assert tls_pin.normalize_fingerprint(f" {plain.upper()} ") == plain
    assert tls_pin.normalize_fingerprint("") == ""
    with pytest.raises(ValueError):
        tls_pin.normalize_fingerprint("SHA256:AB:CD")
