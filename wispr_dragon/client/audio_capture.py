"""Microphone capture using sounddevice (PortAudio) — all three platforms.

The class keeps its historical Windows name; nothing in it is Windows-only.
"""

import asyncio
import logging
import sys
import numpy as np
import sounddevice as sd
from typing import Callable, Optional, Union

from wispr_dragon.client import audio_devices

logger = logging.getLogger(__name__)

# Slots kept free in a bounded queue for control frames (utterance_start/end):
# audio is dropped first, so a burst of frames can never crowd out — or force
# the eviction of — the frames that delimit an utterance.
CONTROL_HEADROOM = 4

_CURRENT = object()  # resolve_index(): "the configured device"


class WindowsAudioCapture:
    """Captures audio from Windows microphone and feeds to asyncio queue."""

    def __init__(
        self,
        sample_rate: int = 16000,
        device: Union[None, int, str] = None,
        gate: Optional[Callable[[], bool]] = None,
        device_query: Callable[[], audio_devices.DeviceSnapshot] = audio_devices.query,
        device_check: Optional[Callable[[Optional[int], int], None]] = audio_devices.check_input,
        platform: Optional[str] = None,
        device_refresh: Optional[Callable[[], bool]] = audio_devices.refresh,
    ):
        """Initialize audio capture.

        Args:
            sample_rate: Sample rate in Hz (default 16000 for Whisper)
            device: None for the system default, a microphone *name* (resolved
                to an index each time the stream opens, so it survives index
                shifts), or a legacy PortAudio index.
            gate: Optional predicate; frames are only queued while it returns
                True. The client passes "is the server link up?" so audio is
                never buffered during an outage (it would be stale on reconnect).
            device_query / device_check / platform / device_refresh:
                device-lookup hooks (tests; the defaults describe this machine).
        """
        self._platform = platform or sys.platform
        self.sample_rate = sample_rate
        self.device = device
        self.channels = 1
        self.blocksize = 480  # 30ms at 16kHz
        self._stream = None
        self._running = False
        self._paused = False
        self._queue = None
        self._gate = gate
        self._device_query = device_query
        self._device_check = device_check
        self._device_refresh = device_refresh
        # The last start() failed: rescan PortAudio's device list before the
        # next one, so an unplugged-and-replugged (or newly plugged) mic is
        # found — PortAudio only enumerates devices when it initialises.
        self._rescan_before_open = False
        # Why the last start() ended, if it was an error (device unplugged,
        # in use, missing). None after a clean stop(). The client reads it to
        # decide whether to retry opening the stream.
        self.error: Optional[str] = None
        # Whether the last start() got a stream open, and on which index.
        self.opened = False
        self.opened_index: Optional[int] = None
        # Set by switch_device(): start() returned only to reopen on a new
        # device (not a failure). The caller consumes it via take_restart().
        self._restart_requested = False
        self._dropped = 0

    @property
    def running(self) -> bool:
        """True while start() is capturing (between open and stop/failure)."""
        return self._running

    @property
    def stream_open(self) -> bool:
        """True while a PortAudio stream exists (rescanning would kill it)."""
        return self._stream is not None

    def resolve_index(self, device=_CURRENT) -> Optional[int]:
        """PortAudio index for ``device`` (default: ``self.device``) right now;
        None = the system default.

        Raises audio_devices.DeviceError if a named microphone is missing.
        """
        if device is _CURRENT:
            device = self.device
        device = audio_devices.normalize_setting(device)
        if device is None or isinstance(device, int):
            return device
        check = None
        if self._device_check is not None:
            def check(index: int) -> None:
                self._device_check(index, self.sample_rate)
        return audio_devices.resolve_device(
            device, self._device_query(), self._platform, check=check
        )

    def check_device(self, device) -> Optional[int]:
        """Resolve ``device`` and check it can record our format, without
        opening it. Returns its index; raises with a user-facing message."""
        index = self.resolve_index(device)
        named = isinstance(audio_devices.normalize_setting(device), str)
        if self._device_check is not None and not named:
            # (A name was already checked while resolving it.)
            self._device_check(index, self.sample_rate)
        return index

    def switch_device(self, device: Union[None, int, str]) -> bool:
        """Use ``device`` from now on. If a stream is open, it is closed so the
        caller's loop reopens it on the new device (start() returns early with
        take_restart() True). Returns True if a restart was requested."""
        self.device = device
        if not self._running:
            return False
        self._restart_requested = True
        self._running = False
        return True

    def take_restart(self) -> bool:
        """True (once) if the last start() ended because of switch_device()."""
        requested, self._restart_requested = self._restart_requested, False
        return requested

    async def start(self, queue: asyncio.Queue) -> None:
        """Start capturing audio and queueing to the provided asyncio queue.

        Returns when stop() is called or the stream fails; in the latter case
        ``self.error`` describes the failure.

        Args:
            queue: asyncio.Queue to put audio chunks into
        """
        self._queue = queue
        self._running = True
        self._restart_requested = False
        self.error = None
        self.opened = False
        self.opened_index = None

        try:
            if self._rescan_before_open:
                self._rescan_before_open = False
                self._rescan()
            index = self.resolve_index()
            self._stream = sd.InputStream(
                samplerate=self.sample_rate,
                channels=self.channels,
                device=index,
                blocksize=self.blocksize,
                dtype=np.int16,
                latency="low",
            )
            self._stream.start()
            self.opened, self.opened_index = True, index
            logger.info(
                "Audio capture started (device=%s -> index %s, rate=%d Hz)",
                self.device, index, self.sample_rate,
            )

            while self._running:
                # stream.read() blocks ~30ms waiting for samples — run it in a
                # worker thread so the asyncio event loop (and the websocket
                # send/listen tasks) keep running.
                data, overflow = await asyncio.to_thread(
                    self._stream.read, self.blocksize
                )
                if overflow:
                    logger.warning("Audio buffer overflow")

                # While paused, drain the stream but don't send anything —
                # the hotkey controls when audio reaches the server.
                if self._paused or (self._gate is not None and not self._gate()):
                    continue

                self._enqueue(data.tobytes())

        except Exception as e:
            logger.error("Audio capture error: %s", e)
            self.error = str(e) or type(e).__name__
            self._running = False
            self._rescan_before_open = True
        finally:
            stream, self._stream = self._stream, None
            if stream is not None:
                # A failed device can make stop()/close() raise too; that must
                # not mask the original error or escape to the caller.
                for op in (stream.stop, stream.close):
                    try:
                        op()
                    except Exception as e:
                        logger.debug("Ignoring audio stream cleanup error: %s", e)
                logger.info("Audio capture stopped")

    def _rescan(self) -> None:
        """Re-enumerate devices before retrying a failed open. Not for a legacy
        index: a rescan renumbers devices, so the same number could then open a
        different microphone. Never while a stream is open (Pa_Terminate would
        kill it) — start() only calls this before opening one."""
        if self._device_refresh is None or self._stream is not None:
            return
        try:
            setting = audio_devices.normalize_setting(self.device)
        except ValueError:
            return
        if isinstance(setting, int):
            return
        try:
            self._device_refresh()
        except Exception as e:  # pragma: no cover - refresh() never raises
            logger.warning("Audio device rescan failed: %s", e)

    def _enqueue(self, frame: bytes) -> None:
        """Queue one frame; on a full queue drop it, warning once per burst.

        A bounded queue counts as full ``CONTROL_HEADROOM`` slots early, which
        are left for control frames.
        """
        queue = self._queue
        try:
            if queue.maxsize and queue.qsize() >= max(1, queue.maxsize - CONTROL_HEADROOM):
                raise asyncio.QueueFull
            queue.put_nowait(frame)
        except asyncio.QueueFull:
            if self._dropped == 0:
                logger.warning("Audio queue full, dropping frames")
            self._dropped += 1
            return
        if self._dropped:
            logger.warning("Audio queue drained; %d frame(s) were dropped", self._dropped)
            self._dropped = 0

    def stop(self) -> None:
        """Stop audio capture."""
        self._running = False

    def set_paused(self, paused: bool) -> None:
        """Pause/resume enqueuing audio frames. The stream stays open so the
        device isn't re-initialized on every toggle — only the put_nowait is
        gated by this flag.
        """
        self._paused = paused

    @property
    def paused(self) -> bool:
        return self._paused

    @staticmethod
    def list_devices() -> None:
        """Print available audio devices."""
        print("\nMicrophones (as listed in Settings; stored by name):")
        snapshot = audio_devices.query()
        for device in audio_devices.list_input_devices(snapshot, sys.platform):
            default = "  [system default]" if device.is_default else ""
            print(f"  {device.name}{default}")
        print("\nAll PortAudio input devices (index: name [host API]):")
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
        for i, device in enumerate(devices):
            if device["max_input_channels"] > 0:
                api = hostapis[device["hostapi"]]["name"]
                print(f"  {i}: {device['name']} [{api}] ({device['max_input_channels']} in, "
                      f"{device['default_samplerate']} Hz)")
        print()
