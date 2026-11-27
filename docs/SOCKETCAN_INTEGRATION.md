# Adding SocketCAN support to EasyMotorApp

Use this guide if your USB-CAN adapter appears as a CAN network interface such as `can0` on the Linux machine running EasyMotorApp from source. The current application opens a serial port and wraps each motor command in the adapter's AT format. To support SocketCAN, add a transport that sends and receives native CAN frames. The existing motor protocol already supplies the 29-bit arbitration ID and payload for each command.

## Files to change

| File | Change |
| --- | --- |
| `requirements.txt` | Add `python-can>=4.6,<5; sys_platform == "linux"`. Keep `pyserial` for the existing serial adapter and debug port. |
| `easymotor/transports/socketcan.py` (new) | Implement `SocketCanMotorTransport` with the same public interface as `UsbCanMotorTransport`. Open the selected CAN interface, send native frames, read replies on a worker thread, and shut down the bus on disconnect. |
| `easymotor/transports/usb_can.py` | Share the command methods, such as `enumerate()`, `command_mit()`, and `stop()`, between the two transports. They already build a `CanFrame` and call `self.send(frame)`. Share the receive-side feedback update as well. Keep the serial AT encoder and decoder in the serial path. |
| `easymotor_app.py` | In `_connect_can()`, select the transport by backend and preserve the existing `connect(port)` and `enumerate()` sequence. Update the `can_transport` type annotation. In `refresh_ports()` and the demo view rebuild, allow selection of SocketCAN interfaces for motor control. Keep the debug selector on serial ports. Show the selected interface in the connection status and log. |

Import the new backend inside the SocketCAN branch so the existing Windows app can start without the Linux-only dependency. Reuse `CanFrame`, the command builders, and the response parsers in `easymotor/protocols/can_motor.py`.

## Sending and receiving a frame

Open the interface with `can.Bus(interface="socketcan", channel=port)`, where `port` is the selected name, for example `can0`. The following excerpts show the frame mapping inside the new transport.

```python
# Inside send(self, frame), using the bus opened by connect().
message = can.Message(
    arbitration_id=frame.arbitration_id,
    is_extended_id=True,
    data=frame.data,
)
with self._write_lock:
    self._bus.send(message, timeout=0.2)
self.event_queue.put(("can_tx", frame))

# Inside the reader thread's receive loop.
message = self._bus.recv(timeout=0.05)
if message is None or not message.is_extended_id:
    continue
if message.is_error_frame or message.is_remote_frame or message.is_fd:
    continue
frame = CanFrame(message.arbitration_id, bytes(message.data))
feedback = parse_feedback(frame, self.host_id)
if feedback is not None:
    self._last_feedback_time = time.monotonic()
    self._last_feedback_mode = feedback.mode
self.event_queue.put(("can_frame", frame))
```

Pass the arbitration ID through unchanged, even when its numeric value fits in 11 bits. EasyMotor uses extended Classic CAN data frames with up to eight payload bytes. The ID shift in `encode_at_frame()`, the AT header, and the AT trailer belong exclusively to the serial adapter.

For open or send failures, convert `can.CanError` to `RuntimeError` so the existing UI handlers display the failure. For a receive failure, post `("can_error", str(exc))` and exit the reader. On disconnect, signal the reader to stop, let the bounded receive return, join the thread, and call `bus.shutdown()`.

## Checking the integration

Install the updated dependencies with `python -m pip install -r requirements.txt`. For a physical adapter, check `ip -details link show can0`. The interface must be up and its CAN bitrate must match the motor bus. The existing `USB_CAN_BAUD = 921600` configures the original adapter's UART link. See the [python-can SocketCAN setup guide](https://python-can.readthedocs.io/en/stable/interfaces/socketcan.html).

For a hardware-free check, install Linux `can-utils` and use a virtual interface. In one terminal, run the following commands (skip interface creation if `vcan0` already exists).

```sh
sudo modprobe vcan
sudo ip link add dev vcan0 type vcan
sudo ip link set vcan0 up
candump vcan0
```

Launch `python easymotor_app.py`, select SocketCAN and `vcan0`, and click **Connect**. With the default host ID `0xFD` and node ID `0x7F`, the first discovery request should appear in `candump` as extended ID `0000FD7F` with eight zero bytes. To exercise the receive path, send a simulated discovery reply from another terminal while discovery is active.

```sh
cansend vcan0 00007FFD#0102030405060708
```

The application should identify node `127 (0x7F)`. This checks interface selection, extended-frame transmission, reception, and discovery parsing without operating a motor.
