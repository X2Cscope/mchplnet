"""Tests for scope streaming: Stream Control (0x16), stream frame parsing and draining the link.

The fake device follows X2Cscope_library_make doc/scope_streaming.md (sections 6 and 7) and pushes
stream frames before and between responses, as the firmware does.
"""

import struct
import threading
import time
import unittest
from collections import deque

from mchplnet import lnet as lnet_module
from mchplnet.errors import LNetDeviceError, LNetFrameError
from mchplnet.framing import LNetFrameAssembler, lnet_checksum
from mchplnet.interfaces.abstract_interface import Interface
from mchplnet.lnet import LNet
from mchplnet.services.frame_stream_control import (
    FLAG_CONFIG_CHANGED,
    FLAG_HOST_LOST,
    FLAG_LOST,
    FLAG_STOPPED,
    STOP_REASON_CONFIG,
    STOP_REASON_HOST,
    STOP_REASON_HOST_LOST,
    TIMESTAMP_WRAP,
    FrameStreamControl,
    parse_stream_frame,
    unwrap_timestamp,
)
from mchplnet.services.scope import ScopeChannel, ScopeSetup

SAVE_PARAMETER = 0x12

RESERVED = (0x55, 0x02)
SID = 0x16
SAMPLE_SIZE = 3
MAX_RING = 300           # the fake device answers 0x15 above this; ring 0 is this size
START_REQUEST_SIZE = 11  # service ID, command, prescaler, ring, flags, keep-alive
CMD_START, CMD_STOP, CMD_PRESCALER = 0x01, 0x00, 0x02


def build(syn: int, data: bytes) -> bytes:
    """Build a raw LNet frame (fill bytes, checksum) with the given SYN."""
    body = bytes([len(data), 0x01]) + bytes(data)
    raw = bytearray([syn])
    for byte in body:
        raw.append(byte)
        if byte in RESERVED:
            raw.append(0x00)
    raw.append(lnet_checksum(bytes([syn]) + body))
    return bytes(raw)


def stream_frame(timestamp: int, samples: list, prescaler: int = 0, lost: int = 0, flags: int = 0) -> bytes:
    """Build a stream frame with 3-byte samples."""
    header = struct.pack("<BBIHHB", 0x01, flags | (FLAG_LOST if lost else 0), timestamp, prescaler, lost,
                         len(samples))
    return build(0x02, header + b"".join(samples))


def unfill(raw: bytes) -> bytes:
    """Return SIZE, NODE, data of a raw frame (no SYN, fill bytes or checksum)."""
    out = bytearray()
    i = 1
    while i < len(raw) - 1:
        out.append(raw[i])
        i += 2 if raw[i] in RESERVED else 1
    return bytes(out)


class StreamingDevice(Interface):
    """Device that answers Stream Control and pushes stream frames from a byte stream."""

    def __init__(self):
        """Create the device; pushed frames go into self.pending, then into the read buffer."""
        super().__init__()
        self._assembler = LNetFrameAssembler()
        self.initialised = True
        self.requests = []
        self.before_response = []   # stream frames sent right before the next response
        self.answer = True
        self.status = dict(running=0, mask=0, prescaler=0, ring=0, size=0, offline=1000, flags=0, keep=0)
        self._rx = deque()          # bytes "on the wire", thread-safe like an OS receive buffer

    def push(self, raw: bytes):
        """Device sends bytes (e.g. a stream frame) without a request."""
        self._rx.append(bytes(raw))

    def _feed_buffered(self):
        while True:
            try:
                self._assembler.feed(self._rx.popleft())
            except IndexError:
                return

    def _status_response(self) -> bytes:
        s = self.status
        return build(0x55, bytes([SID, 0x00]) + struct.pack("<BBHHBIBI", s["running"], s["mask"], s["prescaler"],
                                                              s["ring"], s["size"], s["offline"], s["flags"],
                                                              s["keep"]))

    def write(self, data):
        """Process a request."""
        asm = LNetFrameAssembler()
        asm.feed(bytes(data))
        req = unfill(asm.pop_frame())[2:]
        self.requests.append(req)
        for f in self.before_response:
            self.push(f)
        self.before_response = []
        if not self.answer:
            return
        if req[0] != SID:
            self.push(build(0x55, bytes([req[0], 0x00, 0x12, 0x34])))
            return
        cmd = req[1]
        if cmd == CMD_START:
            if len(req) != START_REQUEST_SIZE:
                self.push(build(0x55, bytes([SID, 0x14])))
                return
            p, ring, flags, keep = struct.unpack("<HHBI", req[2:11])
            ring = ring or MAX_RING          # 0: the whole scope array
            if ring > MAX_RING:
                self.push(build(0x55, bytes([SID, 0x15])))
                return
            self.status.update(running=1, mask=2, prescaler=p, ring=ring, size=SAMPLE_SIZE,
                               offline=ring * SAMPLE_SIZE, flags=flags, keep=keep)
        elif cmd == CMD_STOP:
            was = self.status["running"]
            self.status["running"] = 0
            if was:
                self.push(stream_frame(999, [], flags=FLAG_STOPPED))
        elif cmd == CMD_PRESCALER:
            self.status["prescaler"] = struct.unpack("<H", req[2:4])[0]
        self.push(self._status_response())

    def read(self):
        """Return the next frame, or raise TimeoutError if none is buffered."""
        self._feed_buffered()
        frame = self._assembler.pop_frame()
        if frame is None:
            raise TimeoutError("no frame")
        return frame

    def start(self):
        """Nothing to start."""
        return True

    def stop(self):
        """Nothing to stop."""

    def is_open(self):
        """Always open."""
        return True


def samples(first: int, count: int) -> list:
    """3-byte samples whose value is the sample index (includes SYN-like bytes 0x02 and 0x55)."""
    return [struct.pack("<I", i)[:3] for i in range(first, first + count)]


class TestStreamControlFrames(unittest.TestCase):
    """Request encoding and response decoding."""

    def test_start_request_layout(self):
        """The start request matches spec 6.1: prescaler, ring, flags, keep-alive; no channel list."""
        frame = FrameStreamControl.start(0x0102, 64, auto_prescaler=True, keep_alive=100000)
        data = unfill(frame.serialize())[2:]
        self.assertEqual(data, bytes([SID, 0x01, 0x02, 0x01, 64, 0, 0x01]) + struct.pack("<I", 100000))

    def test_start_whole_array_by_default(self):
        """Without a ring size the device uses the whole scope array (ring samples 0)."""
        frame = FrameStreamControl.start(0)
        self.assertEqual(unfill(frame.serialize())[2:][4:6], bytes([0, 0]))

    def test_spec_example_frame(self):
        """The start request of spec 12.1 (whole array, checksum 0xB9)."""
        frame = FrameStreamControl.start(100, 0, auto_prescaler=True, keep_alive=40000)
        raw = frame.serialize()
        self.assertEqual((raw[1], raw[-1]), (11, 0xB9))

    def test_start_range_checks(self):
        """Out-of-range start values are rejected before sending."""
        for kwargs in (dict(prescaler=-1), dict(prescaler=0x10000), dict(ring_samples=-1),
                       dict(ring_samples=70000), dict(keep_alive=-1)):
            args = dict(prescaler=0, ring_samples=8, keep_alive=0)
            args.update(kwargs)
            with self.subTest(kwargs), self.assertRaises(ValueError):
                FrameStreamControl.start(**args)

    def test_status_response(self):
        """All status fields are decoded."""
        device = StreamingDevice()
        lnet = LNet(device, handshake=False)
        status = lnet.start_stream(9, 32, auto_prescaler=True, keep_alive=4000)
        self.assertTrue(status.running)
        self.assertEqual((status.channel_count, status.prescaler, status.ring_samples, status.sample_size,
                          status.ring_bytes, status.keep_alive), (2, 9, 32, SAMPLE_SIZE, 32 * SAMPLE_SIZE, 4000))
        self.assertTrue(status.auto_prescaler)

    def test_start_with_scope_setup(self):
        """With scope_setup: stop a running stream, save the channels with scope state 0, then start."""
        device = StreamingDevice()
        lnet = LNet(device, handshake=False)
        lnet.start_stream(0)
        setup = ScopeSetup()
        setup.add_channel(ScopeChannel(name="a", source_location=0x1000, data_type_size=2))
        setup.set_scope_state(2)
        device.requests.clear()
        lnet.start_stream(4, scope_setup=setup)
        services = [(r[0], r[1]) for r in device.requests]
        self.assertEqual(services, [(SID, CMD_STOP), (SAVE_PARAMETER, 0x01), (SID, CMD_START)])
        self.assertEqual(device.requests[1][3], 0, "scope state of the saved channels is idle")
        self.assertEqual(setup.scope_state, 2, "the caller's setup is not changed")

    def test_device_error(self):
        """A device error is raised with its error ID."""
        lnet = LNet(StreamingDevice(), handshake=False)
        with self.assertRaises(LNetDeviceError) as cm:
            lnet.start_stream(0, 400)
        self.assertEqual(cm.exception.error_id, 0x15)


class TestStreamFrameParsing(unittest.TestCase):
    """parse_stream_frame()."""

    def test_spec_example(self):
        """Spec 12.2 reference frame."""
        raw = stream_frame(0x00001000, [b"\x01\x55\x02", b"\x03\x04\x05"], prescaler=1)
        f = parse_stream_frame(raw)
        self.assertEqual((f.timestamp, f.prescaler, f.lost, f.sample_count, f.sample_size),
                         (0x1000, 1, 0, 2, 3))
        self.assertEqual(f.data, b"\x01\x55\x02\x03\x04\x05")

    def test_final_frame(self):
        """The final frame has no samples and the stopped flag."""
        f = parse_stream_frame(stream_frame(5, [], flags=FLAG_STOPPED))
        self.assertTrue(f.stopped)
        self.assertEqual((f.sample_count, f.data), (0, b""))

    def test_stop_reason(self):
        """The final frame's flags give the stop reason; other frames have none."""
        self.assertIsNone(parse_stream_frame(stream_frame(5, samples(0, 1))).stop_reason)
        for flags, reason in ((0, STOP_REASON_HOST), (FLAG_CONFIG_CHANGED, STOP_REASON_CONFIG),
                              (FLAG_HOST_LOST, STOP_REASON_HOST_LOST)):
            with self.subTest(reason):
                f = parse_stream_frame(stream_frame(5, [], flags=FLAG_STOPPED | flags))
                self.assertEqual(f.stop_reason, reason)

    def test_unwrap_timestamp(self):
        """The 32-bit timestamp keeps counting past the wrap, also over several wraps; no wrap on a step back."""
        self.assertEqual(unwrap_timestamp(7), 7)
        self.assertEqual(unwrap_timestamp(5, 10), 5)
        self.assertEqual(unwrap_timestamp(1, TIMESTAMP_WRAP - 2), TIMESTAMP_WRAP + 1)
        self.assertEqual(unwrap_timestamp(3, 2 * TIMESTAMP_WRAP + 1), 2 * TIMESTAMP_WRAP + 3)

    def test_malformed(self):
        """Bad checksum, wrong SYN and inconsistent counts raise LNetFrameError."""
        good = bytearray(stream_frame(1, samples(0, 2)))
        bad_sum = bytes(good[:-1]) + bytes([good[-1] ^ 0xFF])
        not_stream = build(0x55, b"\x16\x00")
        bad_count = build(0x02, struct.pack("<BBIHHB", 1, 0, 0, 0, 0, 2) + b"\x00" * 5)
        for name, raw in (("checksum", bad_sum), ("syn", not_stream), ("count", bad_count)):
            with self.subTest(name), self.assertRaises(LNetFrameError):
                parse_stream_frame(raw)


class TestStreamingLink(unittest.TestCase):
    """Stream frames interleaved with responses, draining and timeouts."""

    def test_frames_before_response_are_queued(self):
        """Stream frames sent before a response are queued in order; the response is returned."""
        device = StreamingDevice()
        lnet = LNet(device, handshake=False)
        lnet.start_stream(0, 8)
        device.before_response = [stream_frame(i * 4, samples(i * 4, 4)) for i in range(5)]
        lnet.get_stream_status()
        frames = [parse_stream_frame(r) for r in lnet.get_stream_frames()]
        self.assertEqual([f.timestamp for f in frames], [0, 4, 8, 12, 16])

    def test_poll_stream_drains_without_request(self):
        """poll_stream() reads frames pushed while idle, without sending anything."""
        device = StreamingDevice()
        lnet = LNet(device, handshake=False)
        lnet.start_stream(0, 8)
        requests = len(device.requests)
        for i in range(50):
            device.push(stream_frame(i, samples(i, 1)))
        self.assertEqual(lnet.poll_stream(), 50)
        self.assertEqual(len(device.requests), requests)
        self.assertEqual(len(lnet.get_stream_frames()), 50)
        self.assertEqual(lnet.poll_stream(), 0)  # nothing buffered: returns at once

    def test_stop_returns_status_and_final_frame(self):
        """stop_stream(): status says stopped, the final frame is queued."""
        device = StreamingDevice()
        lnet = LNet(device, handshake=False)
        lnet.start_stream(0, 8)
        status = lnet.stop_stream()
        self.assertFalse(status.running)
        frames = [parse_stream_frame(r) for r in lnet.get_stream_frames()]
        self.assertTrue(frames and frames[-1].stopped)

    def test_response_timeout_while_streaming(self):
        """A missing response times out even if stream frames keep arriving."""

        class Flood(StreamingDevice):
            def read(self):
                return bytearray(stream_frame(0, samples(0, 1)))

        device = Flood()
        device.answer = False
        lnet = LNet(device, handshake=False)
        original = lnet_module.RESPONSE_TIMEOUT_S
        lnet_module.RESPONSE_TIMEOUT_S = 0.2
        try:
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                lnet._read_response()
            self.assertLess(time.monotonic() - t0, 1.0)
        finally:
            lnet_module.RESPONSE_TIMEOUT_S = original

    def test_poll_never_blocks(self):
        """poll_stream() does not call read() when nothing is buffered (serial reads block for 1 s)."""

        class Blocking(StreamingDevice):
            def read(self):
                raise AssertionError("read() called without a buffered frame")

        lnet = LNet(Blocking(), handshake=False)
        t0 = time.monotonic()
        self.assertEqual(lnet.poll_stream(), 0)
        self.assertLess(time.monotonic() - t0, 0.05)

    def test_poll_limits_frames_per_call(self):
        """One call reads at most max_frames, the rest is left for the next call."""
        device = StreamingDevice()
        lnet = LNet(device, handshake=False)
        for i in range(10):
            device.push(stream_frame(i, samples(i, 1)))
        self.assertEqual(lnet.poll_stream(max_frames=4), 4)
        self.assertEqual(lnet.poll_stream(), 6)

    def test_slow_response_while_streaming_does_not_reconnect(self):
        """While streaming, read timeouts are tolerated until the response deadline (no interface restart)."""

        class Slow(StreamingDevice):
            delay_reads = 0

            def read(self):
                if self.delay_reads:
                    self.delay_reads -= 1
                    raise TimeoutError("no frame yet")
                return super().read()

        device = Slow()
        lnet = LNet(device, handshake=False)
        lnet.start_stream(0, 8)
        device.delay_reads = 5                 # five interface timeouts before the response is read
        self.assertTrue(lnet.get_stream_status().running)
        self.assertEqual(lnet.interface_restarts, 0)
        lnet.stop_stream()
        self.assertFalse(lnet.stream_active)
        device.delay_reads = 1                 # without a stream one timeout fails the request
        with self.assertRaises(TimeoutError):
            lnet._read_response()

    def test_late_response_discarded_by_poll(self):
        """A response without pending request (late answer) is dropped by poll_stream()."""
        device = StreamingDevice()
        lnet = LNet(device, handshake=False)
        device.push(build(0x55, bytes([0x09, 0x00, 1, 2])))
        device.push(stream_frame(0, samples(0, 1)))
        lnet.poll_stream()
        self.assertEqual(len(lnet.get_stream_frames()), 1)

    def test_poll_and_requests_from_threads(self):
        """A reader thread polling and a thread sending requests never mix up frames."""
        device = StreamingDevice()
        lnet = LNet(device, handshake=False)
        lnet.start_stream(0, 8)
        stop = threading.Event()
        received = deque()
        errors = []

        def producer():
            n = 0
            while not stop.is_set():
                device.push(stream_frame(n, samples(n, 2)))
                n += 2
                time.sleep(0.0005)

        def reader():
            while not stop.is_set():
                lnet.poll_stream()
                received.extend(parse_stream_frame(r) for r in lnet.get_stream_frames())

        def requester():
            try:
                end = time.monotonic() + 1.0
                while time.monotonic() < end:
                    lnet.get_stream_status()
                    time.sleep(0.001)
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=f) for f in (producer, reader, requester)]
        for t in threads:
            t.start()
        threads[2].join(timeout=30)
        stop.set()
        for t in threads[:2]:
            t.join(timeout=5)
        lnet.poll_stream()
        received.extend(parse_stream_frame(r) for r in lnet.get_stream_frames())
        self.assertEqual(errors, [])
        stamps = [f.timestamp for f in received]
        self.assertGreater(len(stamps), 10)
        self.assertEqual(stamps, list(range(0, 2 * len(stamps), 2)), "frames lost or reordered")


if __name__ == "__main__":
    unittest.main()
