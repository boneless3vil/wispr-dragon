"""Which window has the user's attention (Windows; None elsewhere)."""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from dataclasses import dataclass
from typing import Optional

_GA_ROOTOWNER = 3
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_MODIFIER_KEYS = (0x10, 0x11, 0x12, 0x5B, 0x5C)  # Shift, Ctrl, Alt, both Win keys

_TERMINAL_EXES = frozenset((
    "windowsterminal.exe", "openconsole.exe", "conhost.exe", "cmd.exe", "powershell.exe",
    "pwsh.exe", "mintty.exe", "putty.exe", "kitty.exe", "alacritty.exe", "wezterm-gui.exe",
    "hyper.exe", "tabby.exe", "conemu.exe", "conemu64.exe", "mobaxterm.exe", "warp.exe",
    "securecrt.exe", "xshell.exe", "wsl.exe",
))
_TERMINAL_CLASSES = frozenset((
    "consolewindowclass", "cascadia_hosting_window_class", "mintty", "putty",
))


@dataclass(frozen=True)
class Window:
    """A top-level window. Two are the same window when the handles match."""

    hwnd: int
    exe: str = ""
    cls: str = ""

    @property
    def is_terminal(self) -> bool:
        """A command window, where a pasted line break can run a command.

        Terminals inside another app (VS Code) are recognised by text_context.
        """
        return self.exe.lower() in _TERMINAL_EXES or self.cls.lower() in _TERMINAL_CLASSES

    @property
    def label(self) -> str:
        return os.path.splitext(self.exe)[0] or "the other window"


def _user32():  # pragma: no cover - Windows only
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.GetForegroundWindow.restype = wintypes.HWND
    u32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
    u32.GetAncestor.restype = wintypes.HWND
    u32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    u32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    u32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
    u32.GetAsyncKeyState.restype = ctypes.c_short
    return u32


def _exe_name(pid: int) -> str:  # pragma: no cover - Windows only
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buffer))
        if not k32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return ""
        return os.path.basename(buffer.value)
    finally:
        k32.CloseHandle(handle)


def foreground() -> Optional[Window]:
    """The window that receives typing now. None if there is none, it is one
    of our own, or this isn't Windows.

    A dialog or popup counts as the window that owns it.
    """
    if sys.platform != "win32":
        return None
    u32 = _user32()  # pragma: no cover - Windows only
    hwnd = u32.GetForegroundWindow()  # pragma: no cover
    if not hwnd:  # pragma: no cover
        return None
    hwnd = u32.GetAncestor(hwnd, _GA_ROOTOWNER) or hwnd  # pragma: no cover
    pid = wintypes.DWORD()  # pragma: no cover
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))  # pragma: no cover
    if pid.value == os.getpid():  # pragma: no cover
        return None
    cls = ctypes.create_unicode_buffer(256)  # pragma: no cover
    u32.GetClassNameW(hwnd, cls, len(cls))  # pragma: no cover
    return Window(int(hwnd), _exe_name(pid.value), cls.value)  # pragma: no cover


def modifiers_down() -> bool:
    """A Shift / Ctrl / Alt / Win key is held (e.g. mid Alt+Tab)."""
    if sys.platform != "win32":
        return False
    u32 = _user32()  # pragma: no cover - Windows only
    return any(u32.GetAsyncKeyState(key) & 0x8000 for key in _MODIFIER_KEYS)  # pragma: no cover
