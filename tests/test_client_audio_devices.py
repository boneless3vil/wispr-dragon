"""Microphone listing + name-based selection (client/audio_devices.py), and how
WindowsAudioCapture uses it. No audio hardware: device lists are fakes shaped
like what sounddevice returns (the Windows one mirrors a real laptop)."""

from __future__ import annotations

import asyncio
import time

import numpy as np
import pytest

from wispr_dragon.client import audio_capture as ac
from wispr_dragon.client.audio_devices import (
    DeviceError,
    DeviceNotFoundError,
    DeviceSnapshot,
    canonical_name,
    describe_setting,
    list_input_devices,
    normalize_setting,
    resolve_device,
    setting_for_index,
)
from wispr_dragon.client.win_endpoints import Endpoint, renames, usb_hardware_id

ANTLION = "Microphone (Antlion USB Microphone)"
INTEL = "Microphone Array (Intel\xae Smart Sound Technology for Digital Microphones)"


def _dev(name, api, ins=1):
    return {"name": name, "hostapi": api, "max_input_channels": ins}


WIN_HOSTAPIS = (
    {"name": "MME"}, {"name": "Windows DirectSound"},
    {"name": "Windows WASAPI"}, {"name": "Windows WDM-KS"},
)
WIN_DEVICES = (
    _dev("Microsoft Sound Mapper - Input", 0, 2),            # 0 alias
    _dev(ANTLION[:31], 0),                                    # 1 MME (truncated)
    _dev(INTEL[:31], 0, 2),                                   # 2 MME (truncated)
    _dev("Speakers (Realtek(R) Audio)", 0, 0),                # 3 output only
    _dev("Primary Sound Capture Driver", 1, 2),               # 4 alias
    _dev(ANTLION, 1),                                         # 5 DirectSound
    _dev(INTEL, 1, 2),                                        # 6 DirectSound
    _dev(INTEL, 2, 2),                                        # 7 WASAPI
    _dev(ANTLION, 2),                                         # 8 WASAPI
    _dev("Stereo Mix (Realtek HD Audio Stereo input)", 3, 2), # 9 WDM-KS only
    _dev(ANTLION, 3),                                         # 10 WDM-KS
)
WIN = DeviceSnapshot(WIN_DEVICES, WIN_HOSTAPIS, default_input=1)


# --- listing ---------------------------------------------------------------

def test_windows_list_merges_host_apis_and_uses_full_names():
    devices = list_input_devices(WIN, "win32")
    assert [d.name for d in devices] == [ANTLION, INTEL]
    antlion = devices[0]
    assert antlion.indices == (1, 5, 8), "MME first, WDM-KS left out of the picker"
    assert antlion.hostapis == ("MME", "Windows DirectSound", "Windows WASAPI")
    assert antlion.is_default and not devices[1].is_default


def test_windows_list_hides_aliases_outputs_and_wdm_ks_only_endpoints():
    names = {d.name for d in list_input_devices(WIN, "win32")}
    assert "Microsoft Sound Mapper - Input" not in names
    assert "Primary Sound Capture Driver" not in names
    assert "Speakers (Realtek(R) Audio)" not in names
    assert "Stereo Mix (Realtek HD Audio Stereo input)" not in names


def test_mme_truncation_rule_is_windows_only_and_31_chars():
    short, full = "A" * 31, "A" * 31 + " more"
    mme = ({"name": "MME"}, {"name": "Windows DirectSound"})
    snap = DeviceSnapshot((_dev(short, 0), _dev(full, 1)), mme, None)
    assert [d.name for d in list_input_devices(snap, "win32")] == [full]
    assert [d.name for d in list_input_devices(snap, "linux")] == [short, full]
    snap30 = DeviceSnapshot((_dev("A" * 30, 0), _dev("A" * 30 + " more", 1)), mme, None)
    assert len(list_input_devices(snap30, "win32")) == 2, "a 30-char name isn't truncated"


# Two headsets whose names share MME's 31-character prefix.
PLANTRONICS_5220 = "Headset Microphone (Plantronics Blackwire 5220 Series)"
PLANTRONICS_3220 = "Headset Microphone (Plantronics Blackwire 3220 Series)"
TWO_HEADSETS = DeviceSnapshot(
    devices=(
        _dev(PLANTRONICS_5220[:31], 0),   # 0 MME (ambiguous)
        _dev(PLANTRONICS_3220[:31], 0),   # 1 MME (ambiguous)
        _dev(PLANTRONICS_5220, 1),        # 2 DirectSound
        _dev(PLANTRONICS_3220, 1),        # 3 DirectSound
        _dev(ANTLION[:31], 0),            # 4 MME (unambiguous)
        _dev(ANTLION, 1),                 # 5 DirectSound
    ),
    hostapis=WIN_HOSTAPIS,
    default_input=2,
)


def test_ambiguous_truncated_mme_names_never_pick_the_other_headset():
    assert resolve_device(PLANTRONICS_3220, TWO_HEADSETS, "win32") == 3
    assert resolve_device(PLANTRONICS_5220, TWO_HEADSETS, "win32") == 2
    assert resolve_device(ANTLION, TWO_HEADSETS, "win32") == 4, "unambiguous: MME still first"


def test_ambiguous_truncated_entries_are_not_listed():
    devices = list_input_devices(TWO_HEADSETS, "win32")
    assert [d.name for d in devices] == [ANTLION, PLANTRONICS_5220, PLANTRONICS_3220]
    assert devices[1].indices == (2,) and devices[2].indices == (3,)


def test_legacy_index_of_an_ambiguous_entry_maps_to_no_name():
    """So Save keeps "device": 0 instead of rewriting it to a guessed headset."""
    assert setting_for_index(0, TWO_HEADSETS, "win32") is None
    assert setting_for_index(1, TWO_HEADSETS, "win32") is None
    assert setting_for_index(3, TWO_HEADSETS, "win32") == PLANTRONICS_3220
    assert setting_for_index(4, TWO_HEADSETS, "win32") == ANTLION


def test_a_stored_truncated_name_still_resolves():
    assert resolve_device(ANTLION[:31], WIN, "win32") == 1
    assert canonical_name(ANTLION[:31], WIN, "win32") == ANTLION
    assert canonical_name(PLANTRONICS_5220[:31], TWO_HEADSETS, "win32") == PLANTRONICS_5220[:31]


def test_linux_list_keeps_distinct_names_and_prefers_default_host_api():
    hostapis = ({"name": "ALSA"}, {"name": "JACK Audio Connection Kit"})
    devices = (
        _dev("HDA Intel PCH: ALC3246 Analog (hw:0,0)", 0, 2),
        _dev("pulse", 0, 32),
        _dev("default", 0, 32),
        _dev("system", 1, 2),
    )
    snapshot = DeviceSnapshot(devices, hostapis, default_input=2)
    listed = list_input_devices(snapshot, "linux")
    assert [d.name for d in listed] == [
        "HDA Intel PCH: ALC3246 Analog (hw:0,0)", "pulse", "default", "system",
    ]
    assert listed[2].is_default


def test_empty_snapshot_lists_nothing():
    assert list_input_devices(DeviceSnapshot(), "win32") == []


# --- resolution ------------------------------------------------------------

def test_name_resolves_to_best_host_api():
    assert resolve_device(ANTLION, WIN, "win32") == 1
    assert resolve_device(INTEL, WIN, "win32") == 2


def test_check_skips_entries_that_cannot_record_16k():
    def check(index):
        if index in (1, 5):
            raise RuntimeError("Invalid sample rate")

    assert resolve_device(ANTLION, WIN, "win32", check=check) == 8


def test_a_name_never_resolves_to_a_wdm_ks_entry():
    """It passes the format check but can't be opened with blocking reads."""
    def check(index):
        if index != 10:
            raise RuntimeError("busy")

    with pytest.raises(DeviceError, match="busy"):
        resolve_device(ANTLION, WIN, "win32", check=check)


# --- a USB microphone moved to another port ----------------------------------

ANTLION_MOVED = "Microphone (3- Antlion USB Microphone)"
ANTLION_ID = r"USB\VID_2F96&PID_0200&MI_00"
# As seen on a real laptop: the new port's numbered name everywhere, the old
# name only under WDM-KS.
MOVED_DEVICES = (
    _dev(ANTLION_MOVED[:31], 0), _dev(ANTLION_MOVED, 1), _dev(ANTLION, 3),
)


def _moved(*endpoints):
    return DeviceSnapshot(MOVED_DEVICES, WIN_HOSTAPIS, 0, renames(endpoints))


def test_a_moved_usb_mic_is_found_by_hardware_id():
    snapshot = _moved(Endpoint(ANTLION, ANTLION_ID, False),
                      Endpoint(ANTLION_MOVED, ANTLION_ID, True))
    assert resolve_device(ANTLION, snapshot, "win32") == 0
    assert canonical_name(ANTLION, snapshot, "win32") == ANTLION_MOVED, "what Settings shows"


def test_a_moved_mic_with_unknown_hardware_is_not_connected():
    with pytest.raises(DeviceNotFoundError):
        resolve_device(ANTLION, _moved(), "win32")


@pytest.mark.parametrize("endpoints", [
    # the old name is still in use (a second identical mic)
    [Endpoint(ANTLION, ANTLION_ID, False), Endpoint(ANTLION, ANTLION_ID, True)],
    # two active mics of that model
    [Endpoint(ANTLION, ANTLION_ID, False), Endpoint("a", ANTLION_ID, True),
     Endpoint("b", ANTLION_ID, True)],
    # the name belonged to two products
    [Endpoint(ANTLION, ANTLION_ID, False), Endpoint(ANTLION, "USB\\VID_1", False),
     Endpoint("a", ANTLION_ID, True)],
    # not USB: no usable ID
    [Endpoint(ANTLION, "", False), Endpoint("a", "", True)],
    # not plugged in
    [Endpoint(ANTLION, ANTLION_ID, False)],
])
def test_no_rename_when_the_match_is_not_certain(endpoints):
    assert renames(endpoints) == {}


@pytest.mark.parametrize("parent, expected", [
    (r"{1}.USB\VID_2F96&PID_0200&MI_00\7&2C1B4732&1&0000", ANTLION_ID),
    (r"{1}.usb\vid_2f96&pid_0200&mi_00\7&373bc376&0&0000", ANTLION_ID),
    (r"{1}.BTHENUM\{0000111F-0000}_VID&000100E0_PID&4115\7&15&0&64", ""),
    (r"{1}.INTELAUDIO\CTLR_DEV_7A50&LINKTYPE_02\5&288C53EB&0&0000", ""),
    ("", ""),
])
def test_usb_hardware_id(parent, expected):
    assert usb_hardware_id(parent) == expected


def test_every_candidate_failing_is_a_device_error():
    def check(index):
        raise RuntimeError("Device unavailable")

    with pytest.raises(DeviceError, match="not available.*unplugged.*Device unavailable"):
        resolve_device(ANTLION, WIN, "win32", check=check)


def test_missing_name_is_device_not_found():
    with pytest.raises(DeviceNotFoundError, match="not connected"):
        resolve_device("Headset (Jabra)", WIN, "win32")


def test_name_survives_an_index_shift():
    """The point of storing names: a new USB device renumbers everything."""
    shifted = DeviceSnapshot(
        (_dev("Microphone (New USB Thing)", 0),) + WIN_DEVICES, WIN_HOSTAPIS, default_input=0,
    )
    assert resolve_device(ANTLION, shifted, "win32") == 2


@pytest.mark.parametrize("setting, expected", [
    (None, None), ("", None), ("   ", None), (3, 3), ("3", 3),
])
def test_default_and_legacy_index_settings_pass_through(setting, expected):
    assert resolve_device(setting, DeviceSnapshot(), "win32") == expected


@pytest.mark.parametrize("bad", [True, 1.5, ["mic"], {"name": "mic"}])
def test_invalid_settings_are_rejected(bad):
    with pytest.raises(ValueError):
        normalize_setting(bad)


def test_setting_for_index_maps_legacy_indices_to_names():
    assert setting_for_index(1, WIN, "win32") == ANTLION
    assert setting_for_index(7, WIN, "win32") == INTEL
    assert setting_for_index(10, WIN, "win32") == ANTLION, "a WDM-KS index is found too"
    assert setting_for_index(9, WIN, "win32") == "Stereo Mix (Realtek HD Audio Stereo input)"
    assert setting_for_index(3, WIN, "win32") is None, "an output"
    assert setting_for_index(99, WIN, "win32") is None


def test_describe_setting():
    assert describe_setting(None) == "the system default microphone"
    assert describe_setting(4) == "audio device #4"
    assert describe_setting(ANTLION) == f"'{ANTLION}'"


# --- WindowsAudioCapture + names -------------------------------------------

class FakeStream:
    def start(self):
        pass

    def read(self, n):
        time.sleep(0.003)
        return np.zeros((n, 1), dtype=np.int16), False

    def stop(self):
        pass

    def close(self):
        pass


def _record_streams(monkeypatch):
    opened = []

    def factory(**kwargs):
        opened.append(kwargs["device"])
        return FakeStream()

    monkeypatch.setattr(ac.sd, "InputStream", factory)
    return opened


def _capture(device, check=None, query=lambda: WIN, refresh=None):
    return ac.WindowsAudioCapture(
        device=device, device_query=query, device_check=check, platform="win32",
        device_refresh=refresh,
    )


def test_capture_opens_a_named_device_by_its_current_index(monkeypatch):
    opened = _record_streams(monkeypatch)

    async def scenario():
        cap = _capture(ANTLION)
        task = asyncio.create_task(cap.start(asyncio.Queue()))
        await asyncio.sleep(0.05)
        cap.stop()
        await asyncio.wait_for(task, 2)
        return cap

    cap = asyncio.run(scenario())
    assert opened == [1]
    assert cap.opened and cap.opened_index == 1 and cap.error is None


def test_capture_reports_a_missing_named_device(monkeypatch):
    opened = _record_streams(monkeypatch)
    cap = _capture("Headset (Jabra)")
    asyncio.run(asyncio.wait_for(cap.start(asyncio.Queue()), 2))
    assert opened == []
    assert not cap.opened
    assert "not connected" in cap.error


def test_legacy_index_is_opened_unchanged(monkeypatch):
    opened = _record_streams(monkeypatch)

    def no_query():
        raise AssertionError("an index needs no lookup")

    async def scenario():
        cap = ac.WindowsAudioCapture(device=1, device_query=no_query, device_check=None)
        task = asyncio.create_task(cap.start(asyncio.Queue()))
        await asyncio.sleep(0.05)
        cap.stop()
        await asyncio.wait_for(task, 2)

    asyncio.run(scenario())
    assert opened == [1]


def test_switch_device_restarts_a_running_stream(monkeypatch):
    opened = _record_streams(monkeypatch)

    async def scenario():
        cap = _capture(None)
        queue = asyncio.Queue()
        first = asyncio.create_task(cap.start(queue))
        await asyncio.sleep(0.05)
        assert cap.running
        assert cap.switch_device(INTEL) is True
        await asyncio.wait_for(first, 2)
        restarted = cap.take_restart()
        again = cap.take_restart()
        error = cap.error
        second = asyncio.create_task(cap.start(queue))
        await asyncio.sleep(0.05)
        cap.stop()
        await asyncio.wait_for(second, 2)
        return restarted, again, error

    restarted, again, error = asyncio.run(scenario())
    assert restarted is True and again is False, "consumed once"
    assert error is None, "a requested restart is not a failure"
    assert opened == [None, 2]


def test_switch_device_while_stopped_just_changes_the_device():
    cap = _capture(None)
    assert cap.switch_device(ANTLION) is False
    assert cap.device == ANTLION and cap.take_restart() is False


def test_check_device_resolves_and_checks_the_format():
    checked = []
    cap = _capture(None, check=lambda index, rate: checked.append((index, rate)))
    assert cap.check_device(ANTLION) == 1
    assert cap.check_device(None) is None
    assert (1, 16000) in checked and (None, 16000) in checked

    def reject(index, rate):
        raise RuntimeError("Invalid sample rate")

    with pytest.raises(Exception, match="Invalid sample rate"):
        _capture(None, check=reject).check_device(7)


# --- rescanning for a missing microphone -----------------------------------------

def test_a_failed_open_rescans_devices_before_the_retry(monkeypatch):
    """PortAudio only enumerates on init: without a rescan, a mic that was
    missing (unplugged at startup, or replugged) could never be found."""
    opened = _record_streams(monkeypatch)
    plugged = DeviceSnapshot(
        (_dev("Headset (Jabra)", 0),) + WIN_DEVICES, WIN_HOSTAPIS, default_input=1)
    snapshots = {"now": WIN}
    rescans = []

    def rescan():
        rescans.append(True)
        snapshots["now"] = plugged
        return True

    async def scenario():
        cap = _capture("Headset (Jabra)", query=lambda: snapshots["now"], refresh=rescan)
        queue = asyncio.Queue()
        await asyncio.wait_for(cap.start(queue), 2)   # missing: no rescan yet
        first_error = cap.error
        task = asyncio.create_task(cap.start(queue))  # retry: rescan, then found
        await asyncio.sleep(0.05)
        cap.stop()
        await asyncio.wait_for(task, 2)
        return first_error

    first_error = asyncio.run(scenario())
    assert "not connected" in first_error
    assert rescans == [True]
    assert opened == [0]


def test_no_rescan_for_a_legacy_index(monkeypatch):
    """A rescan renumbers devices: the same number could open another mic."""
    def factory(**kwargs):
        raise RuntimeError("Invalid device")

    monkeypatch.setattr(ac.sd, "InputStream", factory)
    rescans = []
    cap = _capture(1, refresh=lambda: rescans.append(True))
    for _ in range(2):
        asyncio.run(asyncio.wait_for(cap.start(asyncio.Queue()), 2))
    assert rescans == [] and cap.error == "Invalid device"


def test_no_rescan_while_a_stream_is_open():
    cap = _capture(None, refresh=lambda: pytest.fail("would kill the open stream"))
    cap._stream = object()
    cap._rescan()


def test_refresh_reinitialises_portaudio_and_survives_errors(monkeypatch):
    from wispr_dragon.client import audio_devices

    calls = []

    def terminate():
        calls.append("terminate")
        raise RuntimeError("PortAudio not initialized")  # after an earlier failure

    monkeypatch.setattr(ac.sd, "_terminate", terminate)
    monkeypatch.setattr(ac.sd, "_initialize", lambda: calls.append("initialize"))
    assert audio_devices.refresh() is True
    assert calls == ["terminate", "initialize"]

    def broken():
        raise RuntimeError("no audio service")

    monkeypatch.setattr(ac.sd, "_initialize", broken)
    assert audio_devices.refresh() is False
