"""LNet scope streaming: Stream Control service (0x16) and stream frames (SYN 0x02).

Protocol: X2Cscope_library_make doc/scope_streaming.md, sections 6 (Stream Control) and 7 (stream frames).
"""

import struct
from dataclasses import dataclass
from typing import Optional

from mchplnet.errors import LNetFrameError
from mchplnet.framing import LNET_FILL_BYTE, LNET_RESERVED_VALUES, LNET_SYN_STREAM, lnet_checksum
from mchplnet.lnetframe import LNetFrame

SERVICE_ID_STREAM_CONTROL = 0x16

CMD_STOP = 0x00
CMD_START = 0x01
CMD_SET_PRESCALER = 0x02
CMD_STATUS = 0x03

START_FLAG_AUTO_PRESCALER = 0x01

# Stream frame flags (section 7.2)
FLAG_LOST = 0x01
FLAG_PRESCALER_CHANGED = 0x02
FLAG_STOPPED = 0x04
FLAG_CONFIG_CHANGED = 0x08     # reserved: the scope channels cannot change while streaming
FLAG_HOST_LOST = 0x10

STREAM_FRAME_TYPE_SAMPLES = 0x01
STREAM_HEADER_SIZE = 11
STATUS_DATA_SIZE = 16
MAX_PRESCALER = 0xFFFF
LNET_SIZE_NODE_BYTES = 2
MAX_STREAM_CHANNELS = 8
RING_WHOLE_ARRAY = 0           # start: ring samples 0 = the whole scope array
TIMESTAMP_WRAP = 1 << 32       # the stream frame timestamp is a 32-bit update tick

# Why a stream ended, from the flags of its final frame
STOP_REASON_HOST = "stopped by the host"
STOP_REASON_CONFIG = "scope channels changed"
STOP_REASON_HOST_LOST = "keep-alive timeout or connection lost"


@dataclass
class StreamStatus:
    """State reported by every successful Stream Control response (section 6.2)."""

    running: bool
    channel_count: int
    prescaler: int
    ring_samples: int
    sample_size: int
    ring_bytes: int
    flags: int
    keep_alive: int

    @property
    def auto_prescaler(self) -> bool:
        """True if the device raises the prescaler automatically on lost samples."""
        return bool(self.flags & START_FLAG_AUTO_PRESCALER)


class FrameStreamControl(LNetFrame):
    """Stream Control request (service 0x16): start, stop, set prescaler or read the status."""

    def __init__(self, command: int, payload: bytes = b""):
        """Create a request.

        Args:
            command: CMD_START, CMD_STOP, CMD_SET_PRESCALER or CMD_STATUS.
            payload: The request bytes after the command byte.
        """
        super().__init__()
        self.service_id = SERVICE_ID_STREAM_CONTROL
        self.command = command
        self.payload = bytes(payload)

    @classmethod
    def start(cls, prescaler: int, ring_samples: int = RING_WHOLE_ARRAY, auto_prescaler: bool = False,
              keep_alive: int = 0) -> "FrameStreamControl":
        """Build a start request. The device streams the scope channels of the last Save Parameter.

        Args:
            prescaler: Sample every (prescaler + 1)-th X2Cscope_Update() call (0 to 65535).
            ring_samples: Size of the device's stream ring in samples; 0 (default) = the whole scope array.
            auto_prescaler: Let the device double the prescaler when samples are lost.
            keep_alive: Stop the stream after this many update ticks without a request; 0 = off.

        Raises:
            ValueError: If a value is out of range.
        """
        for name, value, low, high in (("prescaler", prescaler, 0, 0xFFFF),
                                       ("ring_samples", ring_samples, 0, 0xFFFF),
                                       ("keep_alive", keep_alive, 0, 0xFFFFFFFF)):
            if not low <= value <= high:
                raise ValueError(f"Stream Control start: {name} = {value}, expected {low} to {high}")
        flags = START_FLAG_AUTO_PRESCALER if auto_prescaler else 0
        return cls(CMD_START, struct.pack("<HHBI", prescaler, ring_samples, flags, keep_alive))

    @classmethod
    def set_prescaler(cls, prescaler: int) -> "FrameStreamControl":
        """Build a set-prescaler request (0 to 65535)."""
        if not 0 <= prescaler <= MAX_PRESCALER:
            raise ValueError(f"Stream Control: prescaler = {prescaler}, expected 0 to 65535")
        return cls(CMD_SET_PRESCALER, struct.pack("<H", prescaler))

    def _get_data(self):
        self.data.extend([self.service_id, self.command, *self.payload])

    def _deserialize(self) -> StreamStatus:
        data = bytes(self.received[5:])
        if len(data) != STATUS_DATA_SIZE:
            raise LNetFrameError(f"Stream Control response has {len(data)} data bytes, expected {STATUS_DATA_SIZE}")
        running, count, prescaler, ring, size, ring_bytes, flags, keep_alive = struct.unpack("<BBHHBIBI", data)
        return StreamStatus(bool(running), count, prescaler, ring, size, ring_bytes, flags, keep_alive)


@dataclass
class StreamFrame:
    """One stream frame (section 7). Samples are raw bytes; split them with the channel sizes.

    Attributes:
        flags: FLAG_* bits.
        timestamp: Update tick of the first sample (32 bit, wraps).
        prescaler: Prescaler of the samples in this frame.
        lost: Samples lost directly before the first sample of this frame (the gap).
        sample_count: Number of samples (k).
        data: k * sample_size bytes, sample after sample, channels in mask order.
    """

    flags: int
    timestamp: int
    prescaler: int
    lost: int
    sample_count: int
    data: bytes

    @property
    def stopped(self) -> bool:
        """True for the final frame of a stream."""
        return bool(self.flags & FLAG_STOPPED)

    @property
    def stop_reason(self) -> Optional[str]:
        """Why the stream ended (``STOP_REASON_*``) for the final frame, None for other frames."""
        if not self.stopped:
            return None
        if self.flags & FLAG_HOST_LOST:
            return STOP_REASON_HOST_LOST
        if self.flags & FLAG_CONFIG_CHANGED:
            return STOP_REASON_CONFIG
        return STOP_REASON_HOST

    @property
    def sample_size(self) -> int:
        """Bytes per sample (0 for a frame without samples)."""
        return len(self.data) // self.sample_count if self.sample_count else 0


def unwrap_timestamp(timestamp: int, last: Optional[int] = None) -> int:
    """Return a 32-bit stream timestamp as a tick that keeps counting past 2**32.

    Args:
        timestamp: The wrapping 32-bit timestamp of a stream frame.
        last: The previous unwrapped tick of the stream, or None for the first frame.

    Returns:
        The unwrapped tick: in the wrap period of ``last``, or in the next one if that would be more
        than 2**31 ticks before ``last``.
    """
    if last is None:
        return timestamp
    tick = last - (last % TIMESTAMP_WRAP) + timestamp
    if tick < last - TIMESTAMP_WRAP // 2:
        tick += TIMESTAMP_WRAP
    return tick


def parse_stream_frame(raw: bytes) -> StreamFrame:
    """Parse a raw stream frame as returned by LNet.get_stream_frames() (SYN to checksum, with fill bytes).

    Raises:
        LNetFrameError: If the frame is malformed.
    """
    raw = bytes(raw)
    if not raw or raw[0] != LNET_SYN_STREAM:
        raise LNetFrameError("not a stream frame (SYN 0x02 expected)")
    body = bytearray()
    i = 1
    while i < len(raw) - 1:
        body.append(raw[i])
        if raw[i] in LNET_RESERVED_VALUES and i + 1 < len(raw) - 1 and raw[i + 1] == LNET_FILL_BYTE:
            i += 1
        i += 1
    if lnet_checksum(bytes([LNET_SYN_STREAM]) + bytes(body)) != raw[-1]:
        raise LNetFrameError("stream frame checksum error")
    if len(body) < LNET_SIZE_NODE_BYTES or body[0] != len(body) - LNET_SIZE_NODE_BYTES:
        raise LNetFrameError("stream frame SIZE does not match")
    payload = bytes(body[LNET_SIZE_NODE_BYTES:])
    if len(payload) < STREAM_HEADER_SIZE or payload[0] != STREAM_FRAME_TYPE_SAMPLES:
        raise LNetFrameError("unknown stream frame type or short header")
    flags, timestamp, prescaler, lost, count = struct.unpack("<BIHHB", payload[1:STREAM_HEADER_SIZE])
    data = payload[STREAM_HEADER_SIZE:]
    if count and len(data) % count:
        raise LNetFrameError(f"stream frame: {len(data)} data bytes for {count} samples")
    if not count and data:
        raise LNetFrameError("stream frame without samples has data")
    return StreamFrame(flags, timestamp, prescaler, lost, count, data)
