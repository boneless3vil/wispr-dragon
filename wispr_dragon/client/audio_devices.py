"""Microphone listing and name-based device selection (Linux / macOS / Windows).

PortAudio lists one physical microphone once per *host API* — on Windows as
MME, DirectSound, WASAPI and WDM-KS entries at different indices — and those
indices shift whenever a USB device comes or goes. So the client stores the
microphone by **name** and resolves it to an index every time the stream
opens. Legacy configs holding an integer index keep working unchanged.
On Windows a USB microphone that was renamed by moving it to another port is
found again by its hardware ID (see client/win_endpoints.py).

MME cuts names to 31 characters. A cut MME entry counts as a device only when
exactly one full-length name extends it: two "Headset Microphone (Plantronics
Blackwire 5220 Series)" / "... 3220 Series" headsets both appear in MME as
"Headset Microphone (Plantronics", and guessing between them would silently
record from the wrong one.

Everything except :func:`query`, :func:`refresh` and :func:`check_input` is
pure over the lists sounddevice returns, so it tests without audio hardware.
"""

from __future__ import annotations

import logging
import sys
import threading
from dataclasses import dataclass, field
from typing import Callable, Optional, Union

logger = logging.getLogger(__name__)

# MME truncates device names to 31 characters (MAXPNAMELEN - 1), so
# "Microphone (Antlion USB Microph" (MME) is "Microphone (Antlion USB
# Microphone)" everywhere else.
MME_NAME_LIMIT = 31

# Entries that stand for "whatever the default is", not a device. The
# "System default" choice covers them.
_ALIAS_NAMES = frozenset({"Microsoft Sound Mapper - Input", "Primary Sound Capture Driver"})

# Windows host APIs, best first, for a 16 kHz mono stream. MME (what the client
# has always opened by default) and DirectSound resample in the OS; WASAPI
# shared mode rejects any rate but the device's own (PaErrorCode -9997); WDM-KS
# is exclusive kernel streaming, which PortAudio can't read the way we do
# ("Blocking API not supported yet").
_WINDOWS_HOSTAPI_RANK = ("MME", "Windows DirectSound", "Windows WASAPI", "Windows WDM-KS")

# Host APIs left out of the picker. WDM-KS exposes raw endpoints ("Stereo Mix",
# "PC Speaker", "Input ()") and mics Windows itself has disabled; anything real
# shows up under MME / DirectSound too. Names never resolve to one either: it
# passes the format check, then fails to open.
_HIDDEN_HOSTAPIS = {"win32": frozenset({"Windows WDM-KS"})}

# Serialises PortAudio re-initialisation against other PortAudio calls made
# through this module.
_PA_LOCK = threading.RLock()

DeviceSetting = Union[None, int, str]


class DeviceError(Exception):
    """The configured microphone can't be used. ``str()`` is user-facing."""


class DeviceNotFoundError(DeviceError, LookupError):
    """No input device has the configured name (unplugged / renamed)."""


@dataclass(frozen=True)
class InputDevice:
    """One microphone, merged across host APIs."""

    name: str                   # full name; what config.json stores
    indices: tuple[int, ...]    # PortAudio indices, best host API first
    hostapis: tuple[str, ...]   # host API of each index
    is_default: bool = False    # the system default input


@dataclass(frozen=True)
class DeviceSnapshot:
    """What PortAudio reports, captured once (see :func:`query`)."""

    devices: tuple = ()
    hostapis: tuple = ()
    default_input: Optional[int] = None
    # Former name -> current name of a USB mic that changed ports (Windows).
    renames: dict = field(default_factory=dict)


def query() -> DeviceSnapshot:
    """Read PortAudio's device list. Never raises (empty snapshot instead).

    PortAudio enumerates devices when it is initialised; a microphone plugged
    in later is only listed after :func:`refresh`.
    """
    try:
        import sounddevice as sd

        with _PA_LOCK:
            devices = tuple(dict(d) for d in sd.query_devices())
            hostapis = tuple(dict(h) for h in sd.query_hostapis())
            default_input = sd.default.device[0]
    except Exception as e:  # no PortAudio, no devices, ...
        logger.warning("Could not list audio devices: %s", e)
        return DeviceSnapshot()
    if not isinstance(default_input, int) or default_input < 0:
        default_input = None
    renames = {}
    if sys.platform == "win32":
        from wispr_dragon.client import win_endpoints

        renames = win_endpoints.renames(win_endpoints.read_endpoints())
    return DeviceSnapshot(devices, hostapis, default_input, renames)


def refresh() -> bool:
    """Re-enumerate PortAudio devices so plugged / unplugged mics show up.

    PortAudio only enumerates in Pa_Initialize, so this terminates and
    re-initialises it (sounddevice's private ``_terminate`` / ``_initialize``,
    its documented way to rescan). Pa_Terminate closes every open stream:
    call this ONLY while this process has no stream open. Returns True if
    PortAudio came back up.
    """
    try:
        import sounddevice as sd
    except Exception as e:  # pragma: no cover - no PortAudio at all
        logger.warning("Cannot rescan audio devices: %s", e)
        return False
    terminate = getattr(sd, "_terminate", None)
    initialize = getattr(sd, "_initialize", None)
    if terminate is None or initialize is None:  # pragma: no cover - API moved
        logger.warning("This sounddevice version can't rescan audio devices")
        return False
    with _PA_LOCK:
        try:
            terminate()
        except Exception as e:  # e.g. not initialised after an earlier failure
            logger.debug("PortAudio terminate before rescan: %s", e)
        try:
            initialize()
        except Exception as e:
            logger.error("Could not re-initialise PortAudio: %s", e)
            return False
    logger.info("Rescanned audio devices")
    return True


def check_input(index: Optional[int], sample_rate: int = 16000) -> None:
    """Raise if ``index`` can't open as a mono int16 input at ``sample_rate``.

    Cheap (no stream is opened): PortAudio's Pa_IsFormatSupported.
    """
    import sounddevice as sd

    with _PA_LOCK:
        sd.check_input_settings(
            device=index, channels=1, dtype="int16", samplerate=sample_rate
        )


# --- pure helpers -----------------------------------------------------------

@dataclass(frozen=True)
class _Entry:
    index: int
    name: str                 # as PortAudio reports it (maybe MME-truncated)
    api: str
    canonical: Optional[str]  # the device's full name; None if ambiguous
    hidden: bool              # left out of the picker


def _hostapi_name(snapshot: DeviceSnapshot, device: dict) -> str:
    try:
        return str(snapshot.hostapis[device["hostapi"]]["name"])
    except (KeyError, IndexError, TypeError):
        return ""


def _is_truncated(name: str, api: str, platform: str) -> bool:
    return platform == "win32" and api == "MME" and len(name) == MME_NAME_LIMIT


def _entries(snapshot: DeviceSnapshot, platform: str) -> list[_Entry]:
    """Every input device, each with its canonical (full) name."""
    raw = []
    for index, device in enumerate(snapshot.devices):
        try:
            if int(device.get("max_input_channels", 0)) <= 0:
                continue
            name = str(device["name"])
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if name in _ALIAS_NAMES:
            continue
        raw.append((index, name, _hostapi_name(snapshot, device)))

    full_names = {name for _, name, api in raw if not _is_truncated(name, api, platform)}
    hidden = _HIDDEN_HOSTAPIS.get(platform, frozenset())
    entries = []
    for index, name, api in raw:
        canonical: Optional[str] = name
        if _is_truncated(name, api, platform):
            extensions = {n for n in full_names if n != name and n.startswith(name)}
            if len(extensions) == 1:
                canonical = extensions.pop()
            elif extensions:
                canonical = None  # two devices share this prefix: can't tell
        entries.append(_Entry(index, name, api, canonical, api in hidden))
    return entries


def _rank_fn(snapshot: DeviceSnapshot, platform: str) -> Callable[[int, str], tuple]:
    """Sort key for (index, hostapi name): best host API first, then index."""
    if platform == "win32":
        def rank(index: int, api: str) -> tuple:
            pos = (_WINDOWS_HOSTAPI_RANK.index(api) if api in _WINDOWS_HOSTAPI_RANK
                   else len(_WINDOWS_HOSTAPI_RANK))
            return (pos, index)
        return rank

    default_api = ""
    if snapshot.default_input is not None and snapshot.default_input < len(snapshot.devices):
        default_api = _hostapi_name(snapshot, snapshot.devices[snapshot.default_input])

    def rank(index: int, api: str) -> tuple:
        return (0 if api == default_api else 1, index)
    return rank


def list_input_devices(snapshot: DeviceSnapshot, platform: str) -> list[InputDevice]:
    """Microphones for the picker: one entry per device, not per host API."""
    rank = _rank_fn(snapshot, platform)
    groups: dict[str, list] = {}
    for entry in _entries(snapshot, platform):
        if entry.hidden or entry.canonical is None:
            continue
        groups.setdefault(entry.canonical, []).append(
            (rank(entry.index, entry.api), entry.index, entry.api))
    result = []
    for name, members in groups.items():
        members.sort()
        indices = tuple(i for _, i, _ in members)
        result.append(InputDevice(
            name=name,
            indices=indices,
            hostapis=tuple(a for _, _, a in members),
            is_default=snapshot.default_input in indices,
        ))
    result.sort(key=lambda d: rank(d.indices[0], d.hostapis[0]))
    return result


def normalize_setting(setting) -> DeviceSetting:
    """Config value -> None (system default), int (legacy index) or str (name).

    Raises ValueError for values of any other type.
    """
    if setting is None:
        return None
    if isinstance(setting, bool):
        raise ValueError(f"invalid microphone setting {setting!r}")
    if isinstance(setting, int):
        return setting
    if isinstance(setting, str):
        text = setting.strip()
        if not text:
            return None
        if text.isdigit():  # a hand-edited "1"
            return int(text)
        return text
    raise ValueError(f"invalid microphone setting {setting!r}")


def canonical_name(name: str, snapshot: DeviceSnapshot, platform: str) -> str:
    """The picker's name for a stored name (a stored MME-truncated name maps
    to its full name when that is unambiguous, and the former name of a USB
    microphone that changed ports to its current one)."""
    name = snapshot.renames.get(name, name)
    for entry in _entries(snapshot, platform):
        if entry.name == name and entry.canonical is not None:
            return entry.canonical
    return name


def resolve_device(
    setting,
    snapshot: DeviceSnapshot,
    platform: str,
    check: Optional[Callable[[int], None]] = None,
) -> Optional[int]:
    """The PortAudio index to open for a config value (None = system default).

    * None / "" -> None; an int (legacy config) -> that index, unchecked.
    * A name -> the entries that are that device (by full name; an exact raw
      name too, for a stored truncated name), best host API first; a former
      name of a USB mic that changed ports counts as its current one. With
      ``check``, the first one ``check`` accepts (so WASAPI is skipped when it
      can't do 16 kHz).

    Raises DeviceNotFoundError if no input has that name, DeviceError if every
    candidate fails ``check``.
    """
    value = normalize_setting(setting)
    if value is None or isinstance(value, int):
        return value
    value = snapshot.renames.get(value, value)
    rank = _rank_fn(snapshot, platform)
    candidates = sorted(
        (rank(entry.index, entry.api), entry.index)
        for entry in _entries(snapshot, platform)
        if not entry.hidden and value in (entry.canonical, entry.name)
    )
    if not candidates:
        raise DeviceNotFoundError(f"Microphone {value!r} is not connected")
    indices = [index for _, index in candidates]
    if check is None:
        return indices[0]
    first_error = None
    for index in indices:
        try:
            check(index)
            return index
        except Exception as e:
            first_error = first_error or e
    raise DeviceError(
        f"Microphone {value!r} is not available — it may be unplugged or in use "
        f"by another program ({first_error})"
    )


def setting_for_index(index: int, snapshot: DeviceSnapshot, platform: str) -> Optional[str]:
    """Device name for a legacy PortAudio ``index``, or None when the index is
    no input device or names one of several devices (an ambiguous truncated
    MME entry) — then the index must stay as it is."""
    for entry in _entries(snapshot, platform):
        if entry.index == index:
            return entry.canonical
    return None


def device_name_at(index: int, snapshot: DeviceSnapshot) -> Optional[str]:
    """PortAudio's own name for ``index`` (for labels), or None."""
    try:
        return str(snapshot.devices[index]["name"])
    except (IndexError, KeyError, TypeError):
        return None


def describe_setting(setting) -> str:
    """Short human label for a config value, for messages."""
    try:
        value = normalize_setting(setting)
    except ValueError:
        return repr(setting)
    if value is None:
        return "the system default microphone"
    if isinstance(value, int):
        return f"audio device #{value}"
    return f"'{value}'"
