"""Keeps the API key unreadable on disk (Windows: DPAPI).

Windows encrypts it for the signed-in user, so a copy of config.json is useless
to another account or on another PC. Elsewhere there is no equivalent without
an extra dependency, and the key stays in the owner-only config file.
"""

from __future__ import annotations

import base64
import ctypes
import logging
import sys
from ctypes import wintypes
from typing import Optional

logger = logging.getLogger(__name__)

_CRYPTPROTECT_UI_FORBIDDEN = 0x01


class _Blob(ctypes.Structure):
    _fields_ = (("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char)))


def _crypt(name: str, data: bytes) -> bytes:  # pragma: no cover - Windows only
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    function = getattr(crypt32, name)
    function.argtypes = (
        ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob),
    )
    function.restype = wintypes.BOOL
    buffer = ctypes.create_string_buffer(data, len(data))
    source = _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    result = _Blob()
    if not function(ctypes.byref(source), None, None, None, None,
                    _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel32.LocalFree(result.data)


def protect(secret: str) -> Optional[str]:
    """``secret`` encrypted for storage, or None where that isn't available."""
    if sys.platform != "win32" or not secret:
        return None
    try:
        return base64.b64encode(_crypt("CryptProtectData", secret.encode("utf-8"))).decode()
    except Exception as e:  # pragma: no cover - Windows only
        logger.warning("Could not encrypt the API key (%s); saving it as plain text", e)
        return None


def unprotect(stored: str) -> Optional[str]:
    """The secret behind :func:`protect`'s result, or None if unreadable."""
    if sys.platform != "win32":
        return None
    try:
        return _crypt("CryptUnprotectData", base64.b64decode(stored)).decode("utf-8")
    except Exception as e:
        logger.error("Could not read the saved API key (%s). Enter it again in Settings.", e)
        return None
