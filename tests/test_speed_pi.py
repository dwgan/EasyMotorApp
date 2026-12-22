"""Offline speed PI panel and CAN transaction tests."""
import struct
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from easymotor.protocols.can_motor import CanFrame, make_id, split_id
from easymotor.services.speed_pi import (
    ACTIVE, CAPABILITY, DEFAULT, SAVED, SIGNATURE, SpeedPITransaction, encode, format_gains,
)
from easymotor_app import EasyMotorApp

INITIAL = 571 | (314 << 16)
DEFAULTS = 714 | (470 << 16)
NODE, HOST = 3, 253


def reply(index, value, node=NODE, host=HOST, status=0):
    return CanFrame(make_id(17, node | (status << 8), host), struct.pack("<H2xI", index, value))


class SpeedPIProtocolTests(unittest.TestCase):
    def test_bounds_and_precision(self):
        for kp, ki, raw in (("0.03", ".01", 300 | (100 << 16)), (".12", ".1", 1200 | (1000 << 16))):
            self.assertEqual(encode(kp, ki), raw)
            self.assertEqual(encode(*format_gains(raw)), raw)
        for kp, ki in (("0.0299", ".04"), ("0.1201", ".04"), ("0.09", ".0099"), (".05", ".1001"),
                       ("", ".1"), (".12", "NaN"), ("1e-1", ".1"), (".12", "0.02001"), ("0.1", "-.1")):
            with self.assertRaises(ValueError):
                encode(kp, ki)

    def test_rejects_mismatches_unrelated_responses_and_old_firmware(self):
        for unsupported in (reply(CAPABILITY, 0), reply(CAPABILITY, SIGNATURE, status=1)):
            tx = SpeedPITransaction(NODE, HOST, "read", {}, None)
            for stale in (reply(ACTIVE, INITIAL), reply(CAPABILITY, SIGNATURE, host=1),
                          reply(CAPABILITY, SIGNATURE, node=1), CanFrame(make_id(17, NODE, HOST), bytes(2))):
                self.assertIsNone(tx.receive(stale))
                self.assertEqual(tx.pending[0], CAPABILITY)
            with self.assertRaisesRegex(ValueError, "unsupported"):
                tx.receive(unsupported)
        with self.assertRaisesRegex(ValueError, "read_first"):
            SpeedPITransaction(NODE, HOST, "save", {}, INITIAL)


class SpeedPIOverviewTests(unittest.TestCase):
    def setUp(self):
        with patch("easymotor_app.list_ports.comports", return_value=[]):
            try:
                self.app = EasyMotorApp()
            except tk.TclError as exc:
                self.skipTest(str(exc))
        self.addCleanup(self.close)
        self.app.withdraw()
        self.app.connected = True
        self.app.active_interface = "can"
        self.app.can_uid = 123
        self.app.mci_state = 0
        self.app.can_transport = Mock(node_id=NODE, host_id=HOST, listen_only=False)
        self.sent = []
        self.app.can_transport.send.side_effect = self.sent.append
        self.panel = self.app.speed_pi
        self.app._update_control_state()
        self.values = {CAPABILITY: SIGNATURE, ACTIVE: INITIAL, SAVED: INITIAL, DEFAULT: DEFAULTS}

    def close(self):
        for timer in self.app.tk.splitlist(self.app.tk.call("after", "info")):
            self.app.tk.call("after", "cancel", timer)
        self.app._on_close()

    def respond(self, index):
        frame = self.sent.pop(0)
        self.assertEqual(split_id(frame.arbitration_id), (17, HOST, NODE))
        self.assertEqual(frame.data, struct.pack("<H6x", index))
        self.app._handle_can_frame(reply(index, self.values[index]))

    def action(self, action):
        self.panel.buttons[action].invoke()
        self.assertTrue(self.panel.busy)
        self.assertFalse(self.app.start_motor())
        self.assertFalse(self.app._firmware_operation_idle())
        self.assertFalse(self.app._parameter_connection_ready())
        for index in self.values:
            self.respond(index)

    def write(self, action, index, word, accept=True):
        self.action(action)
        self.assertEqual(len(self.sent), 1)
        frame = self.sent.pop()
        self.assertEqual(split_id(frame.arbitration_id), (18, HOST, NODE))
        self.assertEqual(frame.data, struct.pack("<H2xI", index, word))
        if accept:
            self.values[ACTIVE] = self.values[index] = word
        self.panel._cancel_timeout()
        self.panel._read()
        self.respond(ACTIVE)
        self.respond(SAVED)
        self.assertFalse(self.panel.busy)
        self.assertFalse(self.sent)

    def test_ram_reset_and_verified_flash_write(self):
        self.assertTrue(self.panel.buttons["save"].instate(["disabled"]))
        self.action("read")
        self.assertEqual(self.panel.kp.get(), "0.0571")
        self.assertEqual(self.panel.ki.get(), "0.0314")
        self.panel.kp.set(".06")
        self.panel.ki.set(".03")
        self.write("write", ACTIVE, 600 | (300 << 16))
        self.assertEqual(self.panel.values[SAVED], INITIAL)
        self.write("reset", ACTIVE, DEFAULTS)
        self.assertEqual(self.panel.values[SAVED], INITIAL)
        self.assertEqual(self.panel.status, "ok_ram")
        self.write("save", SAVED, DEFAULTS)
        self.assertEqual(self.panel.status, "ok_save")
        self.assertEqual(self.panel.values[SAVED], DEFAULTS)
        for lang, label in (("en", "Save to Flash"), ("zh", "保存到 Flash")):
            self.app.language_var.set(lang)
            self.app._translate_engineer_widgets()
            self.assertEqual(self.panel.buttons["save"].cget("text"), label)

    def test_stale_or_failed_writes_require_fresh_read(self):
        self.action("read")
        self.values[ACTIVE] = DEFAULTS
        self.action("save")
        self.assertFalse(self.sent)
        self.assertEqual(self.panel.status, "changed")
        self.action("read")
        self.write("save", SAVED, DEFAULTS, accept=False)
        self.assertEqual(self.panel.status, "mismatch")
        self.assertFalse(self.panel.values)

    def test_motion_listen_only_disconnect_and_node_change(self):
        self.action("read")
        self.app.mci_state = 6
        self.panel.begin("write")
        self.assertFalse(self.sent)
        self.app.mci_state = 0
        self.panel.begin("save")
        self.app.can_uid += 1
        self.respond(CAPABILITY)
        self.assertFalse(self.sent)
        self.assertFalse(self.panel.values)
        self.app.can_transport.listen_only = True
        self.panel.begin("read")
        self.assertFalse(self.sent)
        self.app.can_transport.listen_only = False
        self.panel.begin("read")
        self.app._disconnect_can()
        self.assertFalse(self.panel.busy)
        self.assertIsNone(self.panel.timer)
        self.assertFalse(self.panel.kp.get())

    def test_timeout_retries_only_reads(self):
        self.action("read")
        self.action("save")
        self.app._handle_can_frame(reply(ACTIVE, INITIAL))
        self.assertEqual(self.panel.transaction.pending, [ACTIVE, SAVED])
        for attempt in (1, 2, 3, 4):
            self.panel._cancel_timeout()
            self.panel._read(attempt)
        self.assertEqual(self.panel.status, "timeout")
        self.assertEqual([split_id(frame.arbitration_id)[0] for frame in self.sent], [18, 17, 17, 17])
        self.assertFalse(self.panel.busy)

    def test_busy_or_fault_transitions_abort_even_if_idle_returns(self):
        for attr, blocked in (("start_waiting", True), ("stop_pending", True), ("can_fault_latched", True),
                              ("mci_state", 2), ("mci_state", None), ("mci_state", 10),
                              ("can_detection_active", True), ("can_node_change_pending", (3, 5))):
            with self.subTest(attr=attr, blocked=blocked):
                self.action("read")
                self.panel.begin("save")
                previous = getattr(self.app, attr)
                setattr(self.app, attr, blocked)
                self.panel.refresh_state()
                setattr(self.app, attr, previous)
                self.panel.refresh_state()
                self.assertFalse(self.panel.busy)
                self.assertFalse(self.panel.values)
                self.assertEqual([split_id(frame.arbitration_id)[0] for frame in self.sent], [17])
                self.sent.clear()

    def test_rejected_capability_and_bus_error(self):
        self.panel.begin("read")
        self.app._handle_can_frame(reply(CAPABILITY, 0, status=1))
        self.assertEqual(self.panel.status, "unsupported")
        self.assertFalse(self.panel.busy)
        self.assertTrue(self.panel.buttons["save"].instate(["disabled"]))
        self.app.can_transport.send.side_effect = OSError("disconnected")
        self.panel.begin("read")
        self.assertEqual(self.panel.status, "io")
        self.assertIsNone(self.panel.timer)
        self.assertFalse(self.panel.busy)
