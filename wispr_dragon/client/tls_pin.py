"""Trusting the server's self-signed certificate by its fingerprint.

The certificate is fetched and compared *before* the WebSocket handshake, so
the API key is never sent to a server whose certificate doesn't match.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import socket
import ssl
from typing import Optional
from urllib.parse import urlparse

_TIMEOUT_S = 5.0


class ServerNotTrusted(Exception):
    """The server's certificate isn't the one this client was set up with."""


def normalize_fingerprint(value: str) -> str:
    """The 64 lower-case hex digits of a SHA-256 fingerprint; "" when blank.

    Accepts what ``--print-key`` prints (``SHA256:AB:CD:…``) as well as plain
    hex. Raises ValueError for anything else.
    """
    text = re.sub(r"^sha-?256[:=]", "", (value or "").strip(), flags=re.IGNORECASE)
    text = re.sub(r"[\s:]", "", text).lower()
    if text and not re.fullmatch(r"[0-9a-f]{64}", text):
        raise ValueError("not a SHA-256 fingerprint")
    return text


def _fetch_cert(host: str, port: int) -> bytes:
    """The server's certificate (DER). Sends nothing but a TLS handshake."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=_TIMEOUT_S) as raw:
        with context.wrap_socket(raw, server_hostname=host) as tls:
            return tls.getpeercert(binary_form=True) or b""


def _pinned_context(url: str, fingerprint: str) -> ssl.SSLContext:
    parsed = urlparse(url)
    der = _fetch_cert(parsed.hostname or "", parsed.port or 443)
    if not hmac.compare_digest(hashlib.sha256(der).hexdigest(), fingerprint):
        raise ServerNotTrusted(
            "the server's certificate does not match the saved fingerprint. If you "
            "didn't change the server, something may be intercepting the connection."
        )
    # This exact certificate is the only one the real connection accepts.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = False  # identity is the certificate, not its name
    context.verify_mode = ssl.CERT_REQUIRED
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    context.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(der))
    return context


async def ssl_for(url: str, fingerprint: str) -> Optional[ssl.SSLContext]:
    """The ``ssl=`` argument for connecting to ``url``.

    None for ``ws://``. ``wss://`` without a fingerprint uses the normal
    certificate authorities.
    """
    if urlparse(url).scheme != "wss":
        return None
    pin = normalize_fingerprint(fingerprint)
    if not pin:
        return ssl.create_default_context()
    return await asyncio.get_running_loop().run_in_executor(None, _pinned_context, url, pin)
