"""Global hotkey listener for the client (pynput: Linux X11, macOS, Windows).

Two modes:

* ``HotkeyMode.PTT`` (push-to-talk) — active only while the hotkey is held.
* ``HotkeyMode.TOGGLE`` — pressing flips active on/off; release does nothing.

Keyboard hook uses pynput, which is imported lazily inside :meth:`Hotkey.start`
so this module is importable on systems without pynput (the state machine is
useful by itself for tests).

Hotkey names (the ``"hotkey"`` config value):

* a ``pynput.keyboard.Key`` name — ``ctrl_r``, ``scroll_lock``, ``f13`` ...
* a numpad operator — ``numpad_plus`` / ``numpad_minus`` / ``numpad_multiply``
  / ``numpad_divide`` (Windows, macOS). Matched by virtual-key code, so the
  main keyboard's "+" doesn't trigger it.
* ``<N>`` — a raw virtual-key code, as produced by "Press a key" capture for
  keys pynput has no name for.
* a single character (``a``) — works, but that key then can't be typed.
"""

from __future__ import annotations

import enum
import logging
import re
import sys
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# pynput.keyboard.Key names per platform (pynput 1.8), so the settings UI can
# validate and offer keys without importing pynput — whose Linux backend
# connects to the X server at import time.
_COMMON_KEYS = (
    "alt", "alt_l", "alt_r", "alt_gr", "backspace", "caps_lock", "cmd", "cmd_l",
    "cmd_r", "ctrl", "ctrl_l", "ctrl_r", "delete", "down", "end", "enter", "esc",
    *(f"f{i}" for i in range(1, 21)),
    "home", "left", "page_down", "page_up", "right", "shift", "shift_l", "shift_r",
    "space", "tab", "up", "media_play_pause", "media_volume_mute",
    "media_volume_down", "media_volume_up", "media_previous", "media_next",
)
_PC_EXTRA_KEYS = ("insert", "menu", "num_lock", "pause", "print_screen", "scroll_lock")
KEY_NAMES = {
    "win32": frozenset(
        _COMMON_KEYS + _PC_EXTRA_KEYS + tuple(f"f{i}" for i in range(21, 25))
        + ("media_stop",)
    ),
    "linux": frozenset(_COMMON_KEYS + _PC_EXTRA_KEYS),
    "darwin": frozenset(_COMMON_KEYS + ("media_eject",)),
}

# Numpad operators by virtual-key code. pynput reports numpad "+" as a KeyCode
# carrying both vk and char '+'; matching the char would also fire on Shift+=.
# Linux X11 is absent on purpose: pynput maps KP_Add to a bare '+' with no key
# code, so the numpad and main keyboard can't be told apart there.
NUMPAD_VKS = {
    "win32": {"numpad_plus": 0x6B, "numpad_minus": 0x6D,
              "numpad_multiply": 0x6A, "numpad_divide": 0x6F},
    "darwin": {"numpad_plus": 69, "numpad_minus": 78,
               "numpad_multiply": 67, "numpad_divide": 75},
}

# Keys that are one physical key under two pynput names. On Windows the hook
# reports Right Alt as ``alt_gr`` (both are VK_RMENU), so a config of
# ``alt_r`` never fired.
_KEY_ALIASES = {"win32": {"alt_r": ("alt_gr",), "alt_gr": ("alt_r",)}}

_VK_RE = re.compile(r"^<(\d{1,8})>$")

_LABELS = {
    "ctrl_r": "Right Ctrl", "ctrl_l": "Left Ctrl", "ctrl": "Ctrl",
    "alt_r": "Right Alt", "alt_l": "Left Alt", "alt_gr": "AltGr", "alt": "Alt",
    "shift_r": "Right Shift", "shift_l": "Left Shift", "shift": "Shift",
    "cmd_r": "Right Command / Win", "cmd_l": "Left Command / Win", "cmd": "Command / Win",
    "scroll_lock": "Scroll Lock", "pause": "Pause / Break", "caps_lock": "Caps Lock",
    "num_lock": "Num Lock", "print_screen": "Print Screen", "page_up": "Page Up",
    "page_down": "Page Down", "esc": "Esc", "menu": "Menu",
    "numpad_plus": "Numpad +", "numpad_minus": "Numpad -",
    "numpad_multiply": "Numpad *", "numpad_divide": "Numpad /",
}

# Offered in the settings dropdown, in this order (filtered per platform).
# Numpad + is the Dragon NaturallySpeaking default many users have muscle
# memory for; F13-F24 exist on macro pads and as remap targets. Right Alt is
# deliberately absent (still available through "Press a key"): tapped alone on
# a US layout it activates the menu bar / Office KeyTips, so the paste that
# follows can land in a menu.
_PRESETS = (
    "ctrl_r", "scroll_lock", "pause", "numpad_plus",
    *(f"f{i}" for i in range(13, 25)),
)

# Modifier keys. A modifier hotkey is never suppressed: Right Ctrl must keep
# working in Ctrl+C and friends.
MODIFIER_KEYS = frozenset({
    "alt", "alt_l", "alt_r", "alt_gr", "ctrl", "ctrl_l", "ctrl_r",
    "shift", "shift_l", "shift_r", "cmd", "cmd_l", "cmd_r",
})
# Editing / navigation keys, also never suppressed: a hotkey on one of these
# must not take the key away from typing.
_NEVER_SUPPRESS = frozenset({
    "space", "enter", "tab", "backspace", "delete", "esc",
    "up", "down", "left", "right", "home", "end", "page_up", "page_down",
})


def _platform(platform: Optional[str]) -> str:
    platform = platform or sys.platform
    return platform if platform in ("win32", "darwin") else "linux"


def normalize_hotkey_name(name) -> str:
    """Config spelling of a hotkey name: trimmed and lowercased (as the
    listener has always read it)."""
    return str(name or "").strip().lower()


def hotkey_label(name: str, platform: Optional[str] = None) -> str:
    """Human label for a hotkey name ("ctrl_r" -> "Right Ctrl")."""
    name = normalize_hotkey_name(name)
    if not name:
        return "(none)"
    if name in _LABELS:
        return _LABELS[name]
    m = _VK_RE.match(name)
    if m:
        vk = int(m.group(1))
        if _platform(platform) == "win32" and 0x60 <= vk <= 0x69:
            return f"Numpad {vk - 0x60}"  # VK_NUMPAD0..9
        return f"Key code {vk}"
    if re.fullmatch(r"f\d{1,2}", name):
        return name.upper()
    if len(name) == 1:
        return f"'{name}'"
    return name.replace("_", " ").title()


def hotkey_presets(platform: Optional[str] = None) -> list[tuple[str, str]]:
    """(name, label) choices for the settings dropdown on ``platform``."""
    plat = _platform(platform)
    keys = KEY_NAMES[plat]
    numpad = NUMPAD_VKS.get(plat, {})
    return [(n, hotkey_label(n, plat)) for n in _PRESETS if n in keys or n in numpad]


def is_character_hotkey(name: str) -> bool:
    """True for a plain character key — it would stop typing that character."""
    return len(normalize_hotkey_name(name)) == 1


def is_modifier_hotkey(name: str) -> bool:
    return normalize_hotkey_name(name) in MODIFIER_KEYS


def suppresses_hotkey(name: str, platform: Optional[str] = None) -> bool:
    """True if the hotkey's own key presses are kept from other apps.

    Windows only (a low-level hook can swallow single keys; the Linux and macOS
    listeners can't practically), and never for modifiers or editing keys. So
    on Windows Numpad + toggles dictation without typing "+".
    """
    name = normalize_hotkey_name(name)
    return (_platform(platform) == "win32" and bool(name)
            and name not in MODIFIER_KEYS and name not in _NEVER_SUPPRESS)


def validate_hotkey(name, platform: Optional[str] = None) -> tuple[bool, str]:
    """Check a hotkey name without pynput. Returns (ok, error_message)."""
    plat = _platform(platform)
    name = normalize_hotkey_name(name)
    if not name:
        return False, "Choose a hotkey."
    if name in KEY_NAMES[plat] or name in NUMPAD_VKS.get(plat, {}):
        return True, ""
    if name.startswith("numpad_") and any(name in t for t in NUMPAD_VKS.values()):
        return False, ("Numpad keys can't be told apart from the main keyboard on "
                       "this platform; choose another key.")
    m = _VK_RE.match(name)
    if m and 0 < int(m.group(1)) <= 0xFFFFFF:
        return True, ""
    if len(name) == 1 and name.isprintable():
        return True, ""
    return False, f"Unknown hotkey {name!r}."


# Low-level keyboard hook details (pynput's win32_event_filter sees raw events).
_WM_KEYDOWNS = (0x0100, 0x0104)    # WM_KEYDOWN, WM_SYSKEYDOWN
_WM_KEYUPS = (0x0101, 0x0105)      # WM_KEYUP, WM_SYSKEYUP
_LLKHF_ANY_INJECTED = 0x10 | 0x02  # LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED

_LISTENER_READY_TIMEOUT_S = 1.0
_LISTENER_GRACE_S = 0.05


def _await_listener(listener) -> None:
    """Raise if a just-started pynput listener died instead of listening.

    Its thread can fail after start() returns (hook not installed, display
    gone); without this, "register the new hotkey before releasing the old
    one" would release the old one for a dead hotkey. pynput's own wait()
    blocks forever if the thread dies before getting ready, so poll with a
    bound instead. On Windows "ready" comes just before the hook is
    installed, hence the short grace period.
    """
    is_alive = getattr(listener, "is_alive", None)
    if is_alive is None:  # not a thread (test fakes)
        return
    deadline = time.monotonic() + _LISTENER_READY_TIMEOUT_S
    while not getattr(listener, "_ready", True) and is_alive():
        if time.monotonic() >= deadline:
            break
        time.sleep(0.005)
    listener.join(_LISTENER_GRACE_S)
    if not is_alive():
        raise RuntimeError("the keyboard listener stopped right after starting")


class HotkeyMode(str, enum.Enum):
    PTT = "ptt"
    TOGGLE = "toggle"


class HotkeyStateMachine:
    """Pure state — no I/O, no pynput. Feed it press/release events.

    Each event method returns the resulting ``active`` value. Autorepeat is
    filtered: holding the key produces one "press" transition, regardless of
    how many on_press events the OS delivers.
    """

    def __init__(self, mode: HotkeyMode = HotkeyMode.PTT):
        self._mode = mode
        self._active = False
        self._key_down = False

    @property
    def active(self) -> bool:
        return self._active

    @property
    def mode(self) -> HotkeyMode:
        return self._mode

    @property
    def key_down(self) -> bool:
        return self._key_down

    def set_mode(self, mode: HotkeyMode) -> bool:
        """Switch modes. If switching to PTT while not holding the key,
        reset active to False so the mic doesn't get stuck on."""
        if mode == HotkeyMode.PTT and self._active and not self._key_down:
            self._active = False
        self._mode = mode
        return self._active

    def on_press(self) -> bool:
        # Drop OS-level autorepeat: only the first press of a hold counts.
        if self._key_down:
            return self._active
        self._key_down = True
        if self._mode == HotkeyMode.PTT:
            self._active = True
        else:  # TOGGLE
            self._active = not self._active
        return self._active

    def on_release(self) -> bool:
        if not self._key_down:
            return self._active
        self._key_down = False
        if self._mode == HotkeyMode.PTT:
            self._active = False
        return self._active


def _vk_for(name: str, platform: Optional[str] = None) -> Optional[int]:
    """Virtual-key code a name is matched by (numpad / ``<N>``), else None."""
    name = normalize_hotkey_name(name)
    numpad = NUMPAD_VKS.get(_platform(platform), {})
    if name in numpad:
        return numpad[name]
    m = _VK_RE.match(name)
    return int(m.group(1)) if m else None


def _resolve_key(kb_module, name: str, platform: Optional[str] = None):
    """Translate a config string into a pynput Key or KeyCode.

    ``name`` may be a ``pynput.keyboard.Key`` attribute (``'ctrl_r'``,
    ``'f8'``, ``'scroll_lock'``), a numpad name or ``<N>`` (a KeyCode for that
    virtual-key code), or a single character (``'a'``).
    """
    name = normalize_hotkey_name(name)
    vk = _vk_for(name, platform)
    if vk is not None:
        return kb_module.KeyCode.from_vk(vk)
    member = getattr(kb_module.Key, name, None)
    if isinstance(member, kb_module.Key):
        return member
    if len(name) == 1:
        return kb_module.KeyCode.from_char(name)
    raise ValueError(f"Unknown hotkey: {name!r}")


# Keypad virtual-key codes. Captured keypad keys are stored by code so the
# main keyboard's digit / operator doesn't also fire the hotkey.
_KEYPAD_VK_RANGES = {
    "win32": frozenset(range(0x60, 0x70)),
    "darwin": frozenset({65, 67, 69, 71, 75, 76, 78, *range(81, 90), 91, 92}),
}


def key_to_name(key, kb_module, platform: Optional[str] = None) -> Optional[str]:
    """Config name for a key pynput's listener reported (None if unusable).

    The inverse of what :class:`Hotkey` matches, so a captured key always
    resolves back to the same key.
    """
    plat = _platform(platform)
    if key is None:
        return None
    if isinstance(key, kb_module.Key):
        if plat == "win32" and key.name == "alt_gr":
            return "alt_r"  # one physical key on Windows (see _KEY_ALIASES)
        return key.name
    vk = getattr(key, "vk", None)
    for name, code in NUMPAD_VKS.get(plat, {}).items():
        if vk == code:
            return name
    if vk is not None and vk in _KEYPAD_VK_RANGES.get(plat, ()):
        return f"<{vk}>"
    char = getattr(key, "char", None)
    if isinstance(char, str) and len(char) == 1 and char.isprintable() and not char.isspace():
        return char.lower()
    if vk is not None:
        return f"<{vk}>"
    return None


class Hotkey:
    """Global keyboard hotkey wrapping :class:`HotkeyStateMachine`.

    Callbacks fire on pynput's listener thread — bridge back to your event
    loop yourself if you need to touch thread-bound state.
    """

    def __init__(
        self,
        key_name: str = "ctrl_r",
        mode: HotkeyMode = HotkeyMode.PTT,
        on_active_changed: Optional[Callable[[bool], None]] = None,
        allow_injected: bool = False,
        platform: Optional[str] = None,
    ):
        """Args:
            allow_injected: Accept synthesized (software-injected) hotkey
                events. Off by default so the client's own paste chord can't
                drive the hotkey; turn on for software triggers such as
                VoiceAttack, AutoHotkey, Stream Deck or foot-pedal drivers.
            platform: ``sys.platform`` value whose key codes apply (tests).
        """
        self._platform = _platform(platform)
        self._key_name = key_name
        self._state = HotkeyStateMachine(mode)
        self._on_active_changed = on_active_changed
        self._allow_injected = allow_injected
        self._reported_injected = False
        self._listener = None
        self._key = None
        # Other pynput keys that are the same physical key (_KEY_ALIASES), and
        # the virtual-key code for numpad / <N> hotkeys (matched by code alone).
        self._aliases: tuple = ()
        self._vk: Optional[int] = None
        # While suspended (settings' "press a key" capture), presses are ignored.
        # A press that began while suspended stays ignored — auto-repeat
        # included — until its release, even if the suspension ends first.
        self._suspended = False
        self._held_while_suspended = False
        # Windows: virtual-key code whose events the listener swallows (see
        # suppresses_hotkey), or None.
        self._suppress_vk: Optional[int] = None
        self._lock = threading.Lock()

    @property
    def active(self) -> bool:
        return self._state.active

    @property
    def mode(self) -> HotkeyMode:
        return self._state.mode

    @property
    def key_name(self) -> str:
        return self._key_name

    @property
    def allow_injected(self) -> bool:
        return self._allow_injected

    def start(self) -> None:
        """Start the global keyboard listener. Imports pynput on demand."""
        from pynput import keyboard  # lazy: keep this module importable on CI
        self._key = _resolve_key(keyboard, self._key_name, self._platform)
        self._vk = _vk_for(self._key_name, self._platform)
        self._aliases = tuple(
            getattr(keyboard.Key, alias)
            for alias in _KEY_ALIASES.get(self._platform, {}).get(
                normalize_hotkey_name(self._key_name), ())
            if isinstance(getattr(keyboard.Key, alias, None), keyboard.Key)
        )
        options = {}
        self._suppress_vk = None
        if sys.platform == "win32" and suppresses_hotkey(self._key_name, self._platform):
            self._suppress_vk = self._win32_vk()
            if self._suppress_vk is not None:
                options["win32_event_filter"] = self._make_win32_filter()
        listener = keyboard.Listener(
            on_press=self._on_press_event,
            on_release=self._on_release_event,
            **options,
        )
        self._listener = listener
        listener.start()
        try:
            _await_listener(listener)
        except Exception:
            self._listener = None
            try:
                listener.stop()
            except Exception:
                pass
            raise
        logger.info(
            "Hotkey listener started (key=%s mode=%s%s)",
            self._key_name, self._state.mode.value,
            ", kept from other apps" if self._suppress_vk is not None else "",
        )

    # --- Windows: keep the hotkey's own key out of other apps ---------------

    def _win32_vk(self) -> Optional[int]:
        """The virtual-key code the hotkey arrives as on Windows, or None."""
        if self._vk is not None:
            return self._vk
        value = getattr(self._key, "value", None)  # a pynput Key member
        vk = getattr(value, "vk", None)
        if vk is not None:
            return int(vk)
        char = getattr(self._key, "char", None)
        if isinstance(char, str) and len(char) == 1:
            try:  # the key that types this character on the current layout
                import ctypes
                from ctypes import wintypes

                # A private handle: pynput sets its own argtypes on the shared
                # windll.user32.VkKeyScanW.
                vk_key_scan = ctypes.WinDLL("user32").VkKeyScanW
                vk_key_scan.argtypes = (wintypes.WCHAR,)
                vk_key_scan.restype = ctypes.c_short
                res = vk_key_scan(char)
            except Exception:
                return None
            if res == -1 or (res & 0xFF) == 0xFF:
                return None
            if (res >> 8) & 0xFF:
                # Needs Shift/Ctrl/Alt ("+" is Shift+= on US layouts): that key
                # also types something else, so don't swallow it.
                return None
            return res & 0xFF
        return None

    def _make_win32_filter(self):
        """pynput ``win32_event_filter`` that acts on the hotkey's key and then
        suppresses it system-wide, so e.g. a held Numpad + (push-to-talk)
        doesn't auto-repeat "+++" into the document.

        A suppressed event never reaches on_press/on_release, so the hotkey
        logic runs here, on the hook thread. Events we don't act on — other
        keys, presses during "Press a key" capture, software-injected presses
        when those aren't allowed — pass through untouched.
        """
        suppress_vk = self._suppress_vk

        def event_filter(msg, data):
            if data.vkCode != suppress_vk:
                return True
            injected = bool(data.flags & _LLKHF_ANY_INJECTED)
            if self._suspended or (injected and not self._allow_injected):
                return True  # the normal path handles (or ignores) it
            if msg in _WM_KEYDOWNS:
                self._press()
            elif msg in _WM_KEYUPS:
                self._release()
            else:
                return True
            listener = self._listener
            if listener is not None:
                listener.suppress_event()  # raises: the event goes no further
            return True

        return event_filter

    def stop(self) -> None:
        if self._listener is not None:
            self._listener.stop()
            self._listener = None

    def set_mode(self, mode: HotkeyMode) -> None:
        with self._lock:
            prev = self._state.active
            self._state.set_mode(mode)
            if self._state.active != prev:
                self._notify(self._state.active)
        logger.info("Hotkey mode -> %s", mode.value)

    def set_allow_injected(self, allow: bool) -> None:
        """Accept (or ignore) software-injected hotkey events from now on."""
        self._allow_injected = bool(allow)
        self._reported_injected = False
        logger.info("Software-triggered hotkey: %s", "accepted" if allow else "ignored")

    def set_suspended(self, suspended: bool) -> None:
        """Ignore hotkey *presses* while suspended (releases still count, so a
        held push-to-talk key can't get stuck on). A press that starts while
        suspended is ignored until its release, so un-suspending while the
        key is still held can't turn the OS auto-repeat into a fresh press."""
        self._suspended = bool(suspended)

    def _matches(self, key) -> bool:
        if key is None:
            return False
        if key == self._key or key in self._aliases:
            return True
        # Numpad / <N> hotkeys: the event KeyCode also carries a char and scan
        # code, so plain equality with KeyCode.from_vk() fails — compare codes.
        return self._vk is not None and getattr(key, "vk", None) == self._vk

    # ``injected`` is passed by pynput >= 1.8 (True for synthesized input).
    # Ignore those by default: the client's own paste chord (Ctrl+V via
    # SendInput) arrives as a Ctrl event and must not toggle or release the
    # dictation hotkey. The default keeps the handlers compatible with
    # pynput < 1.8, which passes only ``key``.
    def _drop_injected(self, injected: bool) -> bool:
        if not injected or self._allow_injected:
            return False
        if not self._reported_injected:
            self._reported_injected = True
            logger.info(
                "Ignoring a software-injected %s hotkey event (VoiceAttack, "
                "AutoHotkey, Stream Deck, foot pedals and the like send these). "
                'Enable "Let other software trigger the hotkey" in Settings '
                '("allow_injected_hotkey") to accept them.',
                self._key_name,
            )
        return True

    def _on_press_event(self, key, injected: bool = False) -> None:
        if not self._matches(key) or self._drop_injected(injected):
            return
        self._press()

    def _on_release_event(self, key, injected: bool = False) -> None:
        if not self._matches(key) or self._drop_injected(injected):
            return
        self._release()

    def _press(self) -> None:
        with self._lock:
            if self._suspended or self._held_while_suspended:
                if self._suspended and not self._state.key_down:
                    self._held_while_suspended = True  # captured, not dictation
                return
            prev = self._state.active
            now = self._state.on_press()
        if now != prev:
            self._notify(now)

    def _release(self) -> None:
        with self._lock:
            self._held_while_suspended = False
            prev = self._state.active
            now = self._state.on_release()
        if now != prev:
            self._notify(now)

    def _notify(self, active: bool) -> None:
        if self._on_active_changed is None:
            return
        try:
            self._on_active_changed(active)
        except Exception as e:
            logger.error("Hotkey callback raised: %s", e)


class HotkeyCapture:
    """Report the next key pressed anywhere, as a hotkey config name.

    Uses the same pynput listener as :class:`Hotkey`, so the captured name is
    exactly what the hotkey will match — Qt can't reliably tell left from right
    modifiers. One-shot: the listener stops after the first press. The press
    is reported on pynput's thread; GUI callers poll :attr:`done` /
    :attr:`result` from their own thread.
    """

    def __init__(self, platform: Optional[str] = None):
        self._platform = platform
        self._listener = None
        self._kb = None
        self.done = threading.Event()
        # The captured name; "esc" for Escape; None for a key with no usable name.
        self.result: Optional[str] = None

    def start(self) -> None:
        """Start listening. Raises if pynput can't hook the keyboard here."""
        from pynput import keyboard  # lazy, as in Hotkey.start()

        self._kb = keyboard
        self._listener = keyboard.Listener(on_press=self._on_press)
        self._listener.start()
        try:
            _await_listener(self._listener)
        except Exception:
            self.cancel()
            raise

    def _on_press(self, key, injected: bool = False):
        if self.done.is_set():
            return False
        try:
            self.result = key_to_name(key, self._kb, self._platform)
        except Exception as e:  # never let a quirky key kill pynput's thread
            logger.warning("Could not name captured key %r: %s", key, e)
            self.result = None
        self.done.set()
        return False  # stops the listener

    def cancel(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            try:
                listener.stop()
            except Exception as e:  # pragma: no cover - platform quirks
                logger.debug("Ignoring hotkey-capture stop error: %s", e)
