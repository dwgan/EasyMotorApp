import queue
import threading
import unittest

from easymotor.protocols.can_motor import AtFrameDecoder
from easymotor.transports.usb_can import USB_CAN_BAUD, UsbCanMotorTransport


class FakeSerial:
    def __init__(self, **settings):
        self.settings = settings
        self.writes = []
        self.closed = False

    @property
    def in_waiting(self):
        return 0

    def reset_input_buffer(self):
        pass

    def read(self, _size):
        return b""

    def write(self, raw):
        self.writes.append(raw)
        return len(raw)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class UsbCanTransportTests(unittest.TestCase):
    def test_listen_only_blocks_writes_including_stop_and_discovery(self):
        port = FakeSerial()
        transport = UsbCanMotorTransport(queue.Queue(), serial_factory=lambda **kw: port, listen_only=True)
        transport.connect("COM10")
        try:
            for action in (transport.enumerate, transport.stop, transport.enable, transport.acquire_firmware_channel):
                with self.assertRaises(RuntimeError):
                    action()
        finally:
            transport.close()
        self.assertEqual(port.writes, [])

    def test_disconnect_cancels_read_before_closing_windows_handle(self):
        active = threading.Event()
        wake = threading.Event()
        order = []

        class BlockingSerial(FakeSerial):
            def read(self, _size):
                active.set()
                wake.wait(2)
                order.append("read returned")
                return b""

            def cancel_read(self):
                order.append("cancel")
                wake.set()

            def close(self):
                order.append("close")
                super().close()

        transport = UsbCanMotorTransport(queue.Queue(), serial_factory=BlockingSerial)
        transport.connect("SIMULATED")
        channel = transport.acquire_firmware_channel()
        self.assertTrue(active.wait(1))
        transport.close()
        self.assertEqual(order, ["cancel", "read returned", "close"])
        self.assertTrue(channel.closed.is_set())
        self.assertFalse(transport.connected)

    def test_slow_disconnected_reader_releases_only_its_own_handle(self):
        active = threading.Event()
        wake = threading.Event()
        closed = threading.Event()

        class StalledSerial(FakeSerial):
            def read(self, _size):
                active.set()
                wake.wait(3)
                return b""

            def cancel_read(self):
                raise OSError("adapter unplugged")

            def close(self):
                closed.set()
                super().close()

        devices = [StalledSerial(), FakeSerial()]
        transport = UsbCanMotorTransport(queue.Queue(), serial_factory=lambda **kw: devices.pop(0))
        transport.connect("FIRST")
        self.assertTrue(active.wait(1))
        try:
            transport.close()
            self.assertFalse(closed.is_set())
            transport.connect("SECOND")
            wake.set()
            self.assertTrue(closed.wait(1))
            self.assertTrue(transport.connected)
            transport.enumerate()
        finally:
            wake.set()
            transport.close()

    def test_enumeration_probe_does_not_change_motion_target(self):
        events = queue.Queue()
        instances = []

        def factory(**settings):
            instance = FakeSerial(**settings)
            instances.append(instance)
            return instance

        transport = UsbCanMotorTransport(
            events, node_id=2, serial_factory=factory
        )
        transport.connect("COM_TEST")
        transport.enumerate(0x7F)
        transport.set_node_id(3)
        transport.enable()
        transport.close()

        frames = [AtFrameDecoder().feed(raw)[0] for raw in instances[0].writes]
        self.assertEqual(frames[0].arbitration_id & 0xFF, 0x7F)
        self.assertEqual(frames[1].arbitration_id & 0xFF, 2)
        self.assertEqual(frames[2].arbitration_id & 0xFF, 2)
        self.assertEqual(transport.node_id, 2)

    def test_transport_uses_vendor_baud_and_only_validated_demo_frames(self):
        events = queue.Queue()
        instances = []

        def factory(**settings):
            instance = FakeSerial(**settings)
            instances.append(instance)
            return instance

        transport = UsbCanMotorTransport(events, serial_factory=factory)
        transport.connect("COM_TEST")
        transport.set_active_report(True)
        transport.enumerate()
        transport.select_speed_mode()
        transport.enable()
        transport.command_velocity(5)
        transport.stop()
        transport.select_mit_mode()
        transport.close()

        adapter = instances[0]
        self.assertEqual(adapter.settings["port"], "COM_TEST")
        self.assertEqual(adapter.settings["baudrate"], USB_CAN_BAUD)
        self.assertTrue(adapter.closed)
        frames = [AtFrameDecoder().feed(raw)[0] for raw in adapter.writes]
        self.assertEqual(
            [frame.arbitration_id >> 24 for frame in frames],
            [24, 0, 18, 3, 18, 4, 18],
        )
        self.assertEqual(frames[2].data, bytes.fromhex("05 70 00 00 02 00 00 00"))
        self.assertEqual(frames[4].data[:4], bytes.fromhex("0A 70 00 00"))
        self.assertEqual(frames[6].data, bytes.fromhex("05 70 00 00 00 00 00 00"))


if __name__ == "__main__":
    unittest.main()
