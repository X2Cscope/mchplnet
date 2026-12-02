Protocol Details
================

LNet Frame Structure
--------------------

LNet frames consist of the following components:

* **SYN**: Frame synchronization byte, 0x55 for requests and responses, 0x02 for stream frames
* **SIZE**: Number of data bytes in the frame
* **NODE**: Target slave node identifier
* **DATA**: Service ID, error status, and payload
* **CRC**: Checksum for error detection

Reserved Bytes
--------------

The protocol handles reserved byte values (0x55 and 0x02) by inserting fill bytes (0x00)
to prevent confusion with control characters.

Supported Services
------------------

* **Service 0**: Device Information - Retrieve firmware version, processor type, and device state
* **Service 9**: Get RAM - Read data from microcontroller memory
* **Service 10**: Put RAM - Write data to microcontroller memory
* **Service 17 (0x11)**: Load Parameter - Retrieve scope configuration and data status
* **Service 18 (0x12)**: Save Parameter - Configure scope channels and trigger settings
* **Service 22 (0x16)**: Stream Control - Start, stop and configure scope streaming
* **Service 25**: Reboot - Reset the microcontroller

Scope Sampling
--------------

In ``mchplnet``, the scope uses the internal LNet sampling pre-scaler directly.

The ``sample_time_factor`` is 0-based:

* ``0``: store every sample
* ``1``: store every 2nd sample
* ``2``: store every 3rd sample

Higher values extend the total capture window, but reduce time resolution because fewer samples are stored.

This is the raw LNet representation. Higher-level tools such as ``pyx2cscope`` may expose a different,
more user-oriented convention on top of it.

Scope Streaming
---------------

Devices with scope version 3 (``LNet.supports_streaming``) push the scope channels continuously as
stream frames (SYN 0x02), without a request, interleaved with the normal responses. The protocol is
specified in ``doc/scope_streaming.md`` of the X2Cscope firmware library.

.. code-block:: python

    from mchplnet.services.frame_stream_control import parse_stream_frame

    # (address, size) of every variable; independent of the scope channels (offline capture idle)
    lnet.start_stream(channels=[(0x4400, 4), (0x4404, 2)], prescaler=9, ring_samples=32, auto_prescaler=True)
    while running:
        lnet.poll_stream()                     # read frames that arrived without a request
        for raw in lnet.get_stream_frames():
            frame = parse_stream_frame(raw)    # timestamp, prescaler, lost, sample_count, data
    lnet.stop_stream()                         # a final frame with frame.stopped == True follows

* Stream frames are read whenever the link is read: during every request and in ``poll_stream()``.
  Call ``poll_stream()`` regularly (e.g. from a reader thread); it is thread-safe with the requests.
* ``frame.lost`` is the number of samples lost directly before the frame (the gap). Every gap satisfies
  ``timestamp = previous timestamp + previous sample_count * (prescaler + 1) + lost * (prescaler + 1)``.
* Any request restarts the device's keep-alive timeout (``keep_alive`` in update ticks, 0 = off).
* While stream frames keep arriving, a request that gets no response raises ``TimeoutError`` after
  ``mchplnet.lnet.RESPONSE_TIMEOUT_S``.
