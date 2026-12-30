"""Threaded adapter for the vendor USB-CAN serial module."""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable

import serial

from easymotor.protocols.can_motor import (
    AtFrameDecoder,
    CanFrame,
    build_active_report,
    build_device_id_request,
    build_demo_run_mode,
    build_enable,
    build_mit_control,
    build_save,
    build_set_node_id,
    build_set_zero,
    build_status_query,
    build_stop,
    build_velocity_control,
    encode_at_frame,
    parse_feedback,
    MitCommand,
)


USB_CAN_BAUD = 921_600


class FirmwareChannel:
    """Exclusive upgrade requests and replies on an already connected transport."""

    def __init__(self, transport: UsbCanMotorTransport):
        self.transport = transport
        self.node = transport.node_id
        self.host = transport.host_id
        self.replies: queue.Queue[CanFrame | None] = queue.Queue()
        self.closed = threading.Event()

    def send(self, can_id: int, data: bytes) -> None:
        opcode = (can_id >> 16) & 0xff
        target = can_id & 0xff
        selected = can_id >> 24 == 30 and target == self.node
        # Full erase returns the device to 127. Allow read-only identity checks there
        # without redirecting any erase, data, or motion commands to another node.
        identity = (can_id >> 16 == 0 or (can_id >> 24 == 30 and opcode in (1, 2, 16))) and data == bytes(8)
        if (len(data) != 8 or (can_id >> 8) & 0xff != self.host
                or not (selected or (identity and target in (self.node, 0x7f)))):
            raise ValueError("Invalid firmware request for the selected node")
        self.transport._write_frame(CanFrame(can_id, data), self)

    def receive(self, can_ids, timeout):
        deadline = time.monotonic() + timeout
        while not self.closed.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("No firmware response")
            try:
                frame = self.replies.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError("No firmware response") from None
            if frame is None:
                break
            if frame.arbitration_id in can_ids and len(frame.data) == 8:
                return frame.arbitration_id, frame.data
        raise OSError("Firmware channel closed")

    def close(self) -> None:
        self.transport._release_firmware_channel(self)

    def _invalidate(self) -> None:
        self.closed.set()
        self.replies.put(None)


class UsbCanMotorTransport:
    """Own one USB-CAN COM port and publish decoded frames to a UI queue."""

    def __init__(
        self,
        event_queue: queue.Queue[tuple[str, object]],
        *,
        node_id: int = 0x7F,
        host_id: int = 0xFD,
        listen_only: bool = False,
        serial_factory: Callable[..., serial.Serial] = serial.Serial,
    ) -> None:
        self.listen_only = listen_only
        self.event_queue = event_queue
        self.node_id = node_id
        self.host_id = host_id
        self._serial_factory = serial_factory
        self._connection: serial.Serial | None = None
        self._write_lock = threading.Lock()
        self._firmware_channel: FirmwareChannel | None = None
        self._reader_stop = threading.Event()
        self._reader_thread: threading.Thread | None = None
        self._last_feedback_time = 0.0
        self._last_feedback_mode: int | None = None
        self.node_feedback_received_at = 0.0

    @property
    def connected(self) -> bool:
        return self._connection is not None

    @property
    def last_feedback_time(self) -> float:
        """Monotonic receive time updated before the UI queue is serviced."""
        return self._last_feedback_time

    @property
    def last_feedback_mode(self) -> int | None:
        return self._last_feedback_mode

    def connect(self, port: str) -> None:
        with self._write_lock:
            if self.connected:
                raise RuntimeError("USB-CAN transport is already connected")
            connection = self._serial_factory(
                port=port,
                baudrate=USB_CAN_BAUD,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=0.05,
                write_timeout=0.2,
            )
            try:
                connection.reset_input_buffer()
                self._connection = connection
                self._last_feedback_time = 0.0
                self._last_feedback_mode = None
                self.node_feedback_received_at = 0.0
                self._reader_stop = threading.Event()
                self._reader_thread = threading.Thread(
                    target=self._reader_loop, args=(connection, self._reader_stop),
                    name="easymotor-usb-can", daemon=True,
                )
                self._reader_thread.start()
            except Exception:
                self._connection = self._reader_thread = None
                connection.close()
                raise

    def close(self) -> None:
        with self._write_lock:
            connection = self._connection
            if connection is None:
                return
            self._reader_stop.set()
            reader_thread = self._reader_thread
            self._connection = None
            self._reader_thread = None
            if self._firmware_channel is not None:
                self._firmware_channel._invalidate()
                self._firmware_channel = None
            # Wake an overlapped Windows read while the serial handle is still live.
            cancel = getattr(connection, "cancel_read", None)
            try:
                if cancel is not None:
                    cancel()
            except (OSError, NotImplementedError):
                pass
        if reader_thread is not threading.current_thread():
            reader_thread.join(timeout=0.5)

    def enumerate(self, node_id: int | None = None) -> None:
        """Probe one node without changing the active motion target."""
        target_id = self.node_id if node_id is None else node_id
        self.send(build_device_id_request(target_id, self.host_id))

    def query_status(self) -> None:
        """Ask for one Type-2 snapshot without enabling the motor."""
        self.send(build_status_query(self.node_id, self.host_id))

    def set_active_report(self, enabled: bool) -> None:
        self.send(build_active_report(enabled, self.node_id, self.host_id))

    def enable(self) -> None:
        self.send(build_enable(self.node_id, self.host_id))

    def select_speed_mode(self) -> None:
        self.send(build_demo_run_mode(2, self.node_id, self.host_id))

    def select_mit_mode(self) -> None:
        self.send(build_demo_run_mode(0, self.node_id, self.host_id))

    def command_velocity(self, motor_rpm: int) -> None:
        self.send(
            build_velocity_control(
                motor_rpm, self.node_id, host_id=self.host_id
            )
        )

    def command_mit(self, command: MitCommand) -> None:
        self.send(build_mit_control(command, self.node_id))

    def set_zero(self) -> None:
        self.send(build_set_zero(self.node_id, self.host_id))

    def set_node_id(self, new_node_id: int) -> None:
        self.send(build_set_node_id(new_node_id, self.node_id, self.host_id))

    def save_configuration(self) -> None:
        self.send(build_save(self.node_id, self.host_id))

    def stop(self) -> None:
        self.send(build_stop(self.node_id, self.host_id))

    def send(self, frame: CanFrame) -> None:
        self._write_frame(frame, None)

    def acquire_firmware_channel(self) -> FirmwareChannel:
        with self._write_lock:
            if self.listen_only or self._connection is None or self._firmware_channel is not None:
                raise RuntimeError("USB-CAN connection is unavailable")
            self._firmware_channel = FirmwareChannel(self)
            return self._firmware_channel

    def _release_firmware_channel(self, channel: FirmwareChannel) -> None:
        with self._write_lock:
            if self._firmware_channel is channel:
                channel._invalidate()
                self._firmware_channel = None

    def _write_frame(self, frame: CanFrame, channel: FirmwareChannel | None) -> None:
        if self.listen_only:
            raise RuntimeError("CAN listen-only mode")
        raw = encode_at_frame(frame)
        with self._write_lock:
            if self._connection is None:
                raise OSError("USB-CAN transport is not connected")
            if self._firmware_channel is not channel:
                raise RuntimeError("USB-CAN channel ownership changed")
            if self._connection.write(raw) != len(raw):
                raise OSError("Incomplete USB-CAN write")
            if channel is None:
                self._connection.flush()
        if channel is None:
            self.event_queue.put(("can_tx", frame))

    def _reader_loop(self, connection, stop) -> None:
        try:
            self._read_frames(connection, stop)
        except (serial.SerialException, OSError) as exc:
            if not stop.is_set():
                self.event_queue.put(("can_error", str(exc)))
        finally:
            # Only the reader closes its handle, after read() has returned. Even a
            # slow device can finish closing without racing a subsequent connection.
            with self._write_lock:
                if self._connection is connection:
                    self._connection = self._reader_thread = None
                    if self._firmware_channel is not None:
                        self._firmware_channel._invalidate()
                        self._firmware_channel = None
            try:
                connection.close()
            except (serial.SerialException, OSError):
                pass

    def _read_frames(self, connection, stop) -> None:
        decoder = AtFrameDecoder()
        while not stop.is_set():
            chunk = connection.read(max(connection.in_waiting, 1))
            if not chunk or stop.is_set():
                continue
            for frame in decoder.feed(chunk):
                channel = self._firmware_channel
                if channel is not None:
                    cid = frame.arbitration_id
                    source, target = (cid >> 8) & 0xff, cid & 0xff
                    if (source in (channel.node, 0x7f) and
                            ((cid >> 24 == 31 and target == channel.host)
                             or (cid >> 16 == 0 and target in (channel.host, 0xfe)))):
                        channel.replies.put(frame)
                    continue
                received_at = time.monotonic()
                feedback = parse_feedback(frame, self.host_id)
                if feedback is not None and feedback.node_id == self.node_id:
                    self._last_feedback_mode = feedback.mode
                    self._last_feedback_time = self.node_feedback_received_at = received_at
                self.event_queue.put(("can_frame", CanFrame(frame.arbitration_id, frame.data, received_at)))
