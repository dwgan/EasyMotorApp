import queue
from pathlib import Path
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from easymotor.protocols.can_motor import AtFrameDecoder, CanFrame, encode_at_frame
from easymotor.services import firmware_image
from easymotor.transports.usb_can import UsbCanMotorTransport
from easymotor_app import EasyMotorApp
from test_firmware_update import BOOT_BIN, FactoryDevice, FakeDevice, TEST_BIN, TEST_POINT


class SerialDevice:
    def __init__(self, motor):
        self.motor = motor
        self.rx = queue.Queue()
        self.hold = False
        self.normal_writes = []

    @property
    def in_waiting(self):
        return self.rx.qsize()

    def read(self, size):
        try:
            data = bytearray([self.rx.get(timeout=0.015)])
        except queue.Empty:
            return b""
        while len(data) < size and not self.rx.empty():
            data.append(self.rx.get_nowait())
        return bytes(data)

    def write(self, raw):
        frame, = AtFrameDecoder().feed(raw)
        if frame.arbitration_id >> 24 == 30 or (frame.arbitration_id >> 24 == 0 and isinstance(self.motor, FactoryDevice)):
            self.motor.send(frame.arbitration_id, frame.data)
            if (frame.arbitration_id >> 16) & 255 == 6:
                self.motor.queue.append((31 << 24 | 6 << 16 | self.motor.node << 8 | 253, bytes(8)))
            while self.motor.queue:
                can_id, reply = self.motor.queue.popleft()
                if not self.hold:
                    for value in encode_at_frame(CanFrame(can_id, reply)):
                        self.rx.put(value)
        else:
            self.normal_writes.append(frame)
        return len(raw)

    def flush(self):
        pass

    def close(self):
        pass

    def reset_input_buffer(self):
        pass


class FirmwarePageTest(unittest.TestCase):
    def setUp(self):
        with patch("easymotor_app.list_ports.comports", return_value=[]):
            try:
                self.app = EasyMotorApp()
            except tk.TclError as exc:
                self.skipTest(str(exc))
        self.app.withdraw()
        self.addCleanup(self.close_app)
        self.motor = FakeDevice()
        self.adapter = SerialDevice(self.motor)
        self.transport = UsbCanMotorTransport(self.app.rx_queue, node_id=self.motor.node,
                                             serial_factory=lambda **kw: self.adapter)
        self.transport.connect("SIMULATED")
        self.app.can_transport = self.transport
        self.app.can_uid = int.from_bytes(self.motor.uid, "little")
        self.app.connected = True
        self.app.active_interface = "can"
        self.app.mci_state = 0
        self.panel = self.app.firmware_panel
        self.app.can_tools.select(self.panel)
        self.app._update_control_state()

    def close_app(self):
        for timer in self.app.tk.splitlist(self.app.tk.call("after", "info")):
            self.app.tk.call("after", "cancel", timer)
        self.app._on_close()

    def wait_worker(self, timeout=3):
        deadline = time.monotonic() + timeout
        while self.panel.busy and time.monotonic() < deadline:
            self.app.update()
            time.sleep(0.002)
        self.assertFalse(self.panel.busy)

    def test_choose_probe_and_upgrade_use_same_transport(self):
        self.assertIn(str(self.panel), self.app.can_tools.tabs())
        self.assertTrue(self.panel.widgets["install"].instate(["disabled"]))
        with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as file:
            file.write(TEST_BIN)
        path = Path(file.name)
        self.addCleanup(path.unlink, missing_ok=True)
        with patch("easymotor.features.firmware_update.filedialog.askopenfilename", return_value=str(path)), \
                patch.object(firmware_image, "RS04_PUBLIC_XY", TEST_POINT):
            self.panel.widgets["browse"].invoke()
        self.panel.widgets["probe"].invoke()
        self.wait_worker()
        self.assertEqual(self.panel.device, (1, 100, self.motor.uid))
        before = [value.cget("text") for _, value in self.panel.fields]
        self.panel.widgets["install"].invoke()
        self.assertEqual(before, [value.cget("text") for _, value in self.panel.fields])
        self.assertTrue(self.panel.busy)
        self.assertFalse(self.app.start_motor())
        with self.assertRaises(RuntimeError):
            self.transport.command_velocity(5)
        self.wait_worker()
        self.assertEqual(self.panel.device, (1, 101, self.motor.uid))
        self.assertEqual(self.panel._status, "verified")
        self.assertEqual(bytes(self.motor.confirmed), TEST_BIN)
        self.assertIsNone(self.app.mci_state)
        self.assertFalse(self.app.start_motor())  # wait for fresh Type 2 from the rebooted node
        self.assertEqual(self.adapter.normal_writes[-1].arbitration_id >> 24, 2)
        self.app._handle_can_frame(CanFrame(2 << 24 | self.motor.node << 8 | 253, bytes(8)))
        self.assertEqual(self.app.mci_state, 0)
        self.assertTrue(self.app._parameter_connection_ready())

    def test_transfer_log_replaces_last_byte_count(self):
        self.panel._report("read")
        for done in (0, 256, 512):
            self.panel._report("transferring", done=done, total=1024)
        lines = self.panel.log.get("1.0", "end").strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("512", lines[-1])

    def test_motion_blocks_probe_and_disconnect_revokes_old_worker(self):
        self.app.mci_state = 6
        self.app._update_control_state()
        self.assertTrue(self.panel.widgets["probe"].instate(["disabled"]))
        self.panel.read_device()
        self.assertFalse(self.panel.busy)
        self.app.mci_state = 0
        self.adapter.hold = True
        self.panel.read_device()
        old_channel = self.panel.channel
        self.assertIsNotNone(old_channel)
        self.app._disconnect_can()
        self.assertFalse(self.panel.busy)
        self.assertEqual(self.panel._status, "interrupted")
        with self.assertRaises(OSError):
            old_channel.receive(set(), 2)
        self.assertTrue(self.panel.widgets["install"].instate(["disabled"]))

    def test_displays_bootloader_and_signed_app_versions(self):
        self.motor.mode = 2
        self.motor.version = 0x80010000
        self.panel.read_device()
        self.wait_worker()
        self.assertEqual(self.panel.fields[1][1].cget("text"), "0x40302010-0x80706050-0x12345678")
        self.assertIn("V1.0.0", self.panel.fields[2][1].cget("text"))
        tagged = bytearray(TEST_BIN)
        tagged[-100:-96] = (0x80020000).to_bytes(4, "little")
        with patch.object(firmware_image, "_verify_signature"):
            self.panel.image = firmware_image.FirmwareImage(tagged)
        self.panel.refresh_language()
        self.assertIn("V2.0.0", self.panel.image_text.get())
        self.panel._report("verified", version=self.panel.image.version)
        self.assertIn("V2.0.0", self.panel.status_text.get())

    def test_config_erase_requires_confirmation_and_only_app_bin(self):
        self.panel.read_device()
        self.wait_worker()
        self.panel.clear_widget.invoke()
        with patch.object(firmware_image, "_verify_signature"):
            self.panel.image = firmware_image.FirmwareImage(TEST_BIN)
        self.panel.refresh_state()
        self.assertFalse(self.panel.widgets["install"].instate(["disabled"]))
        commands = list(self.motor.commands)
        with patch("tkinter.messagebox.askyesno", return_value=False):
            self.panel.start_install()
        self.assertEqual(commands, self.motor.commands)


if __name__ == "__main__":
    unittest.main()
