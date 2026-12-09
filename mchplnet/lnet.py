"""LNet protocol handler for microcontroller communication."""

import copy
import logging
import threading
import time
from collections import deque
from typing import Optional

from mchplnet.errors import NO_ERROR, LNetDeviceError, ServiceResult
from mchplnet.framing import LNET_SYN_STREAM
from mchplnet.interfaces.abstract_interface import Interface
from mchplnet.services.frame_device_info import DeviceInfo, FrameDeviceInfo
from mchplnet.services.frame_getram import FrameGetRam
from mchplnet.services.frame_load_parameter import FrameLoadParameter, LoadScopeData
from mchplnet.services.frame_putram import FramePutRam
from mchplnet.services.frame_reboot import FrameReboot
from mchplnet.services.frame_save_parameter import FrameSaveParameter
from mchplnet.services.frame_stream_control import (
    CMD_STATUS,
    CMD_STOP,
    RING_WHOLE_ARRAY,
    FrameStreamControl,
    StreamStatus,
)
from mchplnet.services.scope import ScopeSetup

SCOPE_STATE_IDLE = 0

# Maximum number of stream frames kept until get_stream_frames() is called; older frames are discarded.
STREAM_QUEUE_MAX_FRAMES = 10000
# Longest wait for a response while the device keeps sending stream frames
RESPONSE_TIMEOUT_S = 2.0
# Frames read by one poll_stream() call at most, so other threads' requests are not held back
POLL_MAX_FRAMES = 256

# LNet v5 maximum frame size (SIZE is one byte); used if the device does not report one
LNET_DEFAULT_MAX_FRAME_SIZE = 255
# Data types accepted by Get/Put RAM Block (X2Cscope profile 5.3); 64-bit values use type 4
RAM_ACCESS_TYPES = (4, 2, 1)


class LNet:
    """LNet is a class that handles communication with a microcontroller.

    This class facilitates interface handshake, retrieving device information, saving and loading scope parameters,
    and reading/writing data to the microcontroller's RAM.

    When initialized with an interface that supports auto-detection (e.g., LNetSerial with port="AUTO"),
    the class automatically sets up connection validation using get_device_info() and the interface
    will find and connect to the first available device that responds correctly to LNet protocol.

    Example:
        >>> # Auto-detection
        >>> interface = LNetSerial(port="AUTO")
        >>> lnet = LNet(interface)
        >>> print(f"Connected to {interface.com_port}")

        >>> # Manual port
        >>> interface = LNetSerial(port="COM3")
        >>> lnet = LNet(interface)
    """

    def __init__(self, interface: Interface, handshake: bool = True):
        """Initialize the LNet instance.

        Args:
            interface (Interface): The interface for communication with the microcontroller.
            handshake (bool, optional): If True, performs an interface handshake upon initialization. Defaults to True.
        """
        self.scope_data = None
        self.interface = interface
        self.device_info = None
        self.scope_setup = ScopeSetup()
        # Serializes every request/response on the interface, so threads (GUI poller, scripts, the
        # Flask-SocketIO handlers in async_mode="threading") never interleave frames. Under eventlet or
        # gevent, their monkey patching turns this into a cooperative lock.
        # True between a successful start_stream() and stop_stream() (or an interface restart)
        self.stream_active = False
        # Interface restarts after a timeout or lost connection; a stream does not survive them
        self.interface_restarts = 0
        self._lock = threading.Lock()
        # Stream frames (SYN 0x02) pushed by the device; see get_stream_frames()
        self._stream_frames = deque(maxlen=STREAM_QUEUE_MAX_FRAMES)
        self.discarded_stream_frames = 0
        if handshake:
            # Set the test connection callback for auto-detection
            self.interface.set_test_connection(self.get_device_info)
            if self.interface.start():
                self.load_parameters()

    def get_device_info(self) -> DeviceInfo:
        """Retrieve and return the device information.

        Returns:
            DeviceInfo: The device information retrieved from the microcontroller.
        """
        if not self.device_info:
            device_info_frame = FrameDeviceInfo()
            device_info_frame.received = self._xchg_data(device_info_frame.serialize())
            self.device_info = device_info_frame.deserialize()
        return self.device_info

    def reset_device(self) -> ServiceResult:
        """Reset the device (LNet service 0x19 Reboot).

        If the device executes the reset it does not answer (LNet v5, 4.13). It answers only with an
        error, e.g. 0x21 (Service not available: the firmware does not support the reset) or 0x22 (Invalid DSP
        state: the firmware cannot reset the device now).

        The request is sent once, without the automatic reconnect-and-resend of the other services, so the
        device is never reset twice. After a reset, a TCP/IP connection is lost; the next request
        reconnects automatically.

        Returns:
            ServiceResult: (code, text). Code NO_ERROR (0): the device is resetting. Otherwise the reset was
            not executed; code is the error ID the device answered with and text its description
            (see mchplnet.errors.error_description()).

        Raises:
            LNetFrameError: If the answer is not a valid response to the Reboot request.
        """
        reset_frame = FrameReboot()
        with self._lock:
            self.interface.write(reset_frame.serialize())
            try:
                reset_frame.received = self._read_response()
            except (TimeoutError, ConnectionError):
                # No answer (or the connection dropped): the device is resetting.
                logging.info("LNet: reset requested, the device did not answer (resetting)")
                return ServiceResult.from_code(NO_ERROR)
        # An answer means the reset was not executed, unless the device answers "no error" before it resets.
        try:
            reset_frame.deserialize()
        except LNetDeviceError as e:
            logging.info(f"LNet: reset not executed: {e}")
            return ServiceResult.from_code(e.error_id)
        return ServiceResult.from_code(NO_ERROR)

    def save_parameter(self):
        """Save the current scope configuration parameters to the microcontroller.

        Returns:
            The response from the microcontroller.

        Raises:
            RuntimeError: If device information is not retrieved before saving parameters.
            LNetDeviceError: 0x24 Scope busy while a stream runs (stop it first).
        """
        return self.save_scope_setup(self.scope_setup)

    def load_parameters(self) -> LoadScopeData:
        """Load and return the scope parameters from the microcontroller.

        Returns:
            LoadScopeData: The loaded scope parameters.

        Raises:
            RuntimeError: If device information is not retrieved before loading parameters.
        """
        frame_load_param = FrameLoadParameter()
        frame_load_param.received = self._xchg_data(frame_load_param.serialize())
        self.scope_data = frame_load_param.deserialize()
        return self.scope_data

    @property
    def max_frame_size(self) -> int:
        """Return the maximum frame size (SIZE) reported by the device, 255 if not known."""
        size = getattr(self.device_info, "max_frame_size", 0) if self.device_info else 0
        if isinstance(size, int) and 0 < size <= LNET_DEFAULT_MAX_FRAME_SIZE:
            return size
        return LNET_DEFAULT_MAX_FRAME_SIZE

    @property
    def max_read_size(self) -> int:
        """Return the maximum number of bytes one Get RAM Block request can read.

        Response: Service ID, Error ID and the data must fit into one frame (253 for 255-byte frames).
        """
        return self.max_frame_size - 2

    @property
    def max_write_size(self) -> int:
        """Return the maximum number of bytes one Put RAM Block request can write.

        Request: Service ID, address (uc_width bytes), data type and the data must fit into one frame
        (249 on 32-bit, 251 on 16-bit devices for 255-byte frames).
        """
        return self.max_frame_size - 2 - self.device_info.uc_width

    @staticmethod
    def _access_type(size: int, data_type: int = 4) -> int:
        """Return the largest data type accepted by the device (4, 2, 1) that divides size and is <= data_type.

        64-bit values (data_type 8) are accessed as two 32-bit words in one request, because Get/Put RAM
        Block only accept the data types 1, 2 and 4.
        """
        for access_type in RAM_ACCESS_TYPES:
            if access_type <= data_type and size % access_type == 0:
                return access_type
        return 1

    def _get_ram_block(self, address: int, size: int, access_type: int) -> bytearray:
        """Send one Get RAM Block request (size <= max_read_size, multiple of access_type)."""
        get_ram_frame = FrameGetRam(address, size, access_type, self.device_info.uc_width)
        get_ram_frame.received = self._xchg_data(get_ram_frame.serialize())
        return get_ram_frame.deserialize()

    def get_ram_array(self, address: int, bytes_to_read: int, data_type: int):
        """Read an array of data from the microcontroller's RAM.

        Reads of any length are split into requests of at most max_read_size bytes; every request reads a
        multiple of the data type, so values are never split between two requests.

        Args:
            address (int): The starting address in RAM to read data from.
            bytes_to_read (int): The number of bytes to read.
            data_type (int): The data type to read (1, 2, 4; 8 is read as two 32-bit words).

        Returns:
            bytearray: The data read from RAM.

        Raises:
            RuntimeError: If device information is not retrieved before reading RAM.
        """
        access_type = self._access_type(bytes_to_read, data_type)
        chunk_size = self.max_read_size - self.max_read_size % access_type
        if bytes_to_read <= chunk_size:
            return self._get_ram_block(address, bytes_to_read, access_type)
        data = bytearray()
        offset = 0
        while offset < bytes_to_read:
            size = min(chunk_size, bytes_to_read - offset)
            data.extend(self._get_ram_block(address + offset, size, access_type))
            offset += size
        return data

    def get_ram(self, address: int, data_type: int) -> bytearray:
        """Read data from the microcontroller's RAM.

        Args:
            address (int): The address to read data from in the microcontroller's RAM.
            data_type (int): The data type (number of bytes) to read: 1, 2, 4 or 8.

        Returns:
            bytearray: The data read from the RAM.

        Raises:
            RuntimeError: If device information is not retrieved before reading RAM.
        """
        return self._get_ram_block(address, data_type, self._access_type(data_type, data_type))

    def put_ram(self, address: int, size: int, value: bytearray):
        """Write data to the microcontroller's RAM.

        Writes of any length are split into requests of at most max_write_size bytes. Values of 1, 2 and 4
        bytes are written with their own data type, 8-byte values as two 32-bit words in one request.

        Args:
            address (int): The address in the microcontroller's RAM to write data to.
            size (int): The size (number of bytes) of the data to write.
            value (bytearray): The data to be written to RAM.

        Returns:
            The response from the microcontroller (of the last request).

        Raises:
            RuntimeError: If device information is not retrieved before writing to RAM.
            ValueError: If value does not contain size bytes.
        """
        value = bytearray(value)
        if len(value) != size:
            raise ValueError(f"put_ram: value has {len(value)} bytes, size is {size}")
        access_type = self._access_type(size)
        chunk_size = self.max_write_size - self.max_write_size % access_type
        result = None
        offset = 0
        while offset < size or offset == 0:
            chunk = value[offset:offset + chunk_size]
            put_ram_frame = FramePutRam(address + offset, access_type, self.device_info.uc_width, chunk)
            put_ram_frame.received = self._xchg_data(put_ram_frame.serialize())
            result = put_ram_frame.deserialize()
            offset += max(len(chunk), 1)
        return result

    def _xchg_data(self, frame):
        """Send a frame to the microcontroller and read the response.

        This method is thread-safe and ensures that only one thread can access the interface at a time.

        Args:
            frame: The frame data to be sent.

        Returns:
            The response from the microcontroller.

        On a timeout or a lost connection (e.g. the device answers with a TCP RST, raised as
        ConnectionResetError), the interface is restarted once and the frame is sent again. Some
        lwIP-based devices reset the first TCP connection after their own reset while they still
        resolve the host's MAC address; the second connection works.
        """
        with self._lock:
            try:
                self.interface.write(frame)
                return self._read_response()
            except (TimeoutError, ConnectionError) as error:
                if not self.interface.initialised:
                    if isinstance(error, TimeoutError):
                        raise TimeoutError("Interface not initialized, check connection parameters.") from error
                    raise
                logging.warning("LNet: %s, restarting interface and retrying once", type(error).__name__)
                self.interface.stop()
                self.interface.start()
                # a TCP device stops a running stream when the connection closes (its final frame is lost)
                self.interface_restarts += 1
                self.stream_active = False
                self.interface.write(frame)
                return self._read_response()

    def _read_response(self):
        """Read frames until the response to the pending request arrives.

        Stream frames (SYN 0x02) pushed by the device while waiting are queued for get_stream_frames().
        While a stream runs, every read returns a frame, so the interface timeout alone would never end
        the wait: a response that does not arrive within RESPONSE_TIMEOUT_S raises TimeoutError.

        Returns:
            The response frame.

        Raises:
            TimeoutError: If no response arrives in time.
        """
        deadline = time.monotonic() + RESPONSE_TIMEOUT_S
        while True:
            try:
                frame = self.interface.read()
            except TimeoutError:
                # While streaming, the response can wait behind stream frames and TCP recovery (a lost
                # segment is repeated after the retransmission timeout, about 1 s): wait up to the deadline
                # instead of failing after one interface read timeout.
                if self.stream_active and time.monotonic() < deadline:
                    continue
                raise
            if frame and frame[0] == LNET_SYN_STREAM:
                self._queue_stream_frame(frame)
                if time.monotonic() > deadline:
                    raise TimeoutError("LNet: no response within %.1f s (stream frames only)" % RESPONSE_TIMEOUT_S)
                continue
            return frame

    def poll_stream(self, max_frames: int = POLL_MAX_FRAMES) -> int:
        """Read stream frames that arrived while no request was pending.

        Stream frames are otherwise read only while a request is exchanged. A host that streams calls
        this regularly (e.g. from a reader thread) so the link is drained and samples arrive with low
        latency. It never waits: only frames that are already complete are read (at most max_frames,
        so requests of other threads are not held back). A response that arrives here (a late answer to
        a request that timed out) is discarded.

        Args:
            max_frames: Maximum number of frames read in one call.

        Returns:
            int: Number of stream frames queued.
        """
        queued = 0
        with self._lock:
            for _ in range(max_frames):
                if not self.interface.pending_frames():
                    break
                frame = self.interface.read()
                if frame and frame[0] == LNET_SYN_STREAM:
                    self._queue_stream_frame(frame)
                    queued += 1
                else:
                    logging.debug("LNet: response without request discarded")
        return queued

    @property
    def supports_streaming(self) -> bool:
        """True if the device supports scope streaming (scope version 3, Stream Control service 0x16)."""
        return bool(self.scope_data is not None and self.scope_data.supports_streaming)

    def _stream_control(self, frame: FrameStreamControl) -> StreamStatus:
        frame.received = self._xchg_data(frame.serialize())
        return frame.deserialize()

    def start_stream(self, prescaler: int, ring_samples: int = RING_WHOLE_ARRAY,  # noqa: PLR0913
                     auto_prescaler: bool = False, keep_alive: int = 0,
                     scope_setup: Optional[ScopeSetup] = None) -> StreamStatus:
        """Start (or restart) streaming the scope channels (Stream Control, start).

        The device streams the scope channels of the last Save Parameter; capture and stream are
        exclusive. With ``scope_setup``, a running stream is stopped first and these channels are saved
        with scope state 0 (idle) before the start. While streaming, Save Parameter is refused with
        0x24 Scope busy; stop the stream to capture. Stream frames are queued; read them with
        get_stream_frames() and parse them with mchplnet.services.frame_stream_control.parse_stream_frame().

        Args:
            prescaler: Sample every (prescaler + 1)-th X2Cscope_Update() call.
            ring_samples: Ring size in samples; 0 (default) = the whole scope array.
            auto_prescaler: Let the device double the prescaler when samples are lost.
            keep_alive: Device stops after this many update ticks without a request; 0 = off.
            scope_setup: The channels to stream (saved before the start); None = the channels already saved.

        Raises:
            LNetDeviceError: 0x14 no scope channel, 0x15 ring too large, 0x21 not supported, 0x24 scope busy.
        """
        if scope_setup is not None:
            if self.stream_active:
                self.stop_stream()
            self.save_scope_setup(scope_setup, scope_state=SCOPE_STATE_IDLE)
        status = self._stream_control(FrameStreamControl.start(prescaler, ring_samples, auto_prescaler, keep_alive))
        self.stream_active = status.running
        return status

    def save_scope_setup(self, scope_setup: ScopeSetup, scope_state: Optional[int] = None):
        """Save a scope configuration (Save Parameter) without changing :attr:`scope_setup`.

        Args:
            scope_setup: The channels, trigger and sample time factor.
            scope_state: Overrides the scope state of ``scope_setup`` for this request (e.g. 0 = idle).

        Returns:
            The response of the device.
        """
        frame_save_param = FrameSaveParameter()
        if scope_state is not None and scope_state != scope_setup.scope_state:
            scope_setup = copy.copy(scope_setup)
            scope_setup.scope_state = scope_state
        frame_save_param.set_scope_setup(scope_setup)
        frame_save_param.received = self._xchg_data(frame_save_param.serialize())
        return frame_save_param.deserialize()

    def stop_stream(self) -> StreamStatus:
        """Stop streaming. The device sends a final stream frame with the "stopped" flag."""
        status = self._stream_control(FrameStreamControl(CMD_STOP))
        self.stream_active = False
        return status

    def set_stream_prescaler(self, prescaler: int) -> StreamStatus:
        """Change the prescaler of the running stream; the change is flagged in the stream frames."""
        return self._stream_control(FrameStreamControl.set_prescaler(prescaler))

    def get_stream_status(self) -> StreamStatus:
        """Read the stream state. Also restarts the device's keep-alive timeout."""
        return self._stream_control(FrameStreamControl(CMD_STATUS))

    def _queue_stream_frame(self, frame):
        """Store a received stream frame, discarding the oldest one if the queue is full."""
        if len(self._stream_frames) == self._stream_frames.maxlen:
            self.discarded_stream_frames += 1
            logging.debug("LNet: stream queue full, oldest stream frame discarded")
        self._stream_frames.append(bytearray(frame))

    def get_stream_frames(self) -> list:
        """Return and remove all stream frames received so far.

        Stream frames (SYN 0x02) are pushed by the device without a request. They are separated from
        the responses while requests are exchanged.

        Returns:
            list[bytearray]: Raw stream frames (SYN … checksum, including fill bytes), oldest first.
        """
        frames = []
        while True:
            try:
                frames.append(self._stream_frames.popleft())
            except IndexError:
                return frames


    def get_scope_setup(self) -> ScopeSetup:
        """Get the current scope setup.

        Returns:
            ScopeSetup: The current scope setup instance.
        """
        return self.scope_setup
