"""Follow a USB microphone across USB ports by its hardware ID (Windows).

Windows registers a new recording endpoint for every USB port a microphone is
plugged into, and may number it: "Microphone (Antlion USB Microphone)" becomes
"Microphone (3- Antlion USB Microphone)". PortAudio only reports those names.
The registry also keeps each endpoint's USB hardware ID (vendor + product), and
keeps the endpoints of ports used before, so a stored old name leads to the
hardware ID and from there to the name the microphone has now.

The registry reader is Windows-only; :func:`renames` is pure.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Iterable

logger = logging.getLogger(__name__)

_CAPTURE = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Capture"
# Holds the endpoint's display name, including any "3- " prefix.
_ENDPOINT_PNP = r"SYSTEM\CurrentControlSet\Enum\SWD\MMDEVAPI\{0.0.1.00000000}."
# Property: the device behind the endpoint, "{1}.<hardware id>\<instance>".
_PARENT_DEVICE = "{b3f8fa53-0004-438e-9003-51a46e139bfc},2"
_STATE_MASK, _STATE_ACTIVE = 0xF, 0x1


@dataclass(frozen=True)
class Endpoint:
    name: str
    hardware_id: str
    active: bool


def usb_hardware_id(parent_device: str) -> str:
    r"""``{1}.USB\VID_2F96&PID_0200&MI_00\7&2C..`` -> ``USB\VID_2F96&PID_0200&MI_00``.

    "" for anything that isn't USB: other buses don't identify one product
    this way (every Bluetooth headset shares its profile's ID).
    """
    path = parent_device.partition("}.")[2].upper()
    parts = path.split("\\")
    if len(parts) != 3 or parts[0] != "USB" or not parts[1].startswith("VID_"):
        return ""
    return "\\".join(parts[:2])


def renames(endpoints: Iterable[Endpoint]) -> dict[str, str]:
    """Former microphone name -> its current name, matched by hardware ID.

    Leaves out a name still in use, one that belonged to different products,
    and hardware with several active microphones: never guess which to record.
    """
    active_names: set[str] = set()
    active_by_id: dict[str, set[str]] = {}
    former_ids: dict[str, set[str]] = {}
    for endpoint in endpoints:
        if endpoint.active:
            active_names.add(endpoint.name)
            if endpoint.hardware_id:
                active_by_id.setdefault(endpoint.hardware_id, set()).add(endpoint.name)
        else:
            former_ids.setdefault(endpoint.name, set()).add(endpoint.hardware_id)
    result = {}
    for name, ids in former_ids.items():
        if name in active_names or len(ids) != 1:
            continue
        current = active_by_id.get(next(iter(ids)), set())
        if len(current) == 1:
            result[name] = next(iter(current))
    return result


def read_endpoints() -> list[Endpoint]:  # pragma: no cover - needs a Windows registry
    """Every recording endpoint Windows remembers. Never raises."""
    try:
        import winreg
    except ImportError:
        return []
    found = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _CAPTURE) as root:
            guids = [winreg.EnumKey(root, i) for i in range(winreg.QueryInfoKey(root)[0])]
    except OSError as e:
        logger.debug("Cannot list recording endpoints: %s", e)
        return []
    for guid in guids:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"{_CAPTURE}\\{guid}") as key:
                state = winreg.QueryValueEx(key, "DeviceState")[0]
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, f"{_CAPTURE}\\{guid}\\Properties"
            ) as key:
                parent = winreg.QueryValueEx(key, _PARENT_DEVICE)[0]
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _ENDPOINT_PNP + guid) as key:
                name = winreg.QueryValueEx(key, "FriendlyName")[0]
        except OSError:
            continue  # incomplete entry
        found.append(Endpoint(
            str(name), usb_hardware_id(str(parent)), (state & _STATE_MASK) == _STATE_ACTIVE))
    return found
