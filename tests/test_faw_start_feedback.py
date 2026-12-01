import struct
import tkinter as tk
import unittest
from unittest.mock import Mock

from easymotor.features.faw_dyno import FawDynoPanel
from easymotor.protocols.can_motor import CanFrame, make_id
from easymotor.services.faw_dyno import MAX_IQ, MAX_LOCKED_IQ


class FawStartFeedbackTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.io = Mock(node_id=127, host_id=253)
        self.log = Mock()
        self.language = "en"
        self.panel = FawDynoPanel(self.root, lambda: self.language, lambda: self.io,
                                  lambda: True, Mock(), Mock(), self.log)
        self.addCleanup(self.panel.cancel)

    def test_current_error_uses_entry_units_logs_and_selects_input(self):
        for language, prefix, peak in (("en", "Test not started", "peak"),
                                       ("zh_CN", "试验未启动", "峰值")):
            self.language = language
            for mode, unit in (("speed", "RMS"), ("locked", peak)):
                with self.subTest(language=language, mode=mode):
                    self.panel.mode = mode
                    self.panel.refresh_language()
                    self.assertIn("15 A", self.panel.labels["cap"].cget("text"))
                    self.panel.fields["cap"].set("20")
                    self.panel.start()
                    message = self.panel.status.get()
                    self.assertIn(prefix, message)
                    self.assertIn(f"15 A {unit}", message)
                    self.assertTrue(self.panel.entries["cap"].selection_present())
                    self.assertIn(message, self.log.call_args.args[1])
                    self.assertIn("20", self.log.call_args.args[1])
                    self.assertIsNone(self.panel.session)
                    self.io.send.assert_not_called()
                    self.io.enable.assert_not_called()

    def test_apply_speed_updates_next_motion_without_rearming(self):
        panel = self.panel
        panel.fields["target"].set("500")
        panel.start()
        session = panel.session
        self.assertTrue(panel.apply_speed_button.instate(["disabled"]))
        session.phase = "run"
        session.start_time = session.last_feedback = 10
        panel._enabled_state()
        self.assertTrue(panel.apply_speed_button.instate(["!disabled"]))
        self.assertTrue(panel.entries["cap"].instate(["disabled"]))
        for value in ("", "nan", "3001", "inf"):
            panel.fields["target"].set(value)
            panel.apply_speed_button.invoke()
            self.assertEqual(session.profile.target, 500)
        panel.fields["target"].set("1000")
        self.assertEqual(session.profile.target, 500)
        previous_profile = session.profile
        panel.apply_speed_button.invoke()
        session.tick(10.02)
        frame = self.io.send.call_args.args[0]
        self.assertEqual(frame.data[:2], bytes.fromhex("0A 70"))
        self.assertAlmostEqual(struct.unpack_from("<f", frame.data, 4)[0], 1000 * 2 * 3.14159265 / 1080, places=5)
        self.assertEqual(session.profile.acceleration, previous_profile.acceleration)
        self.assertEqual(session.profile.duration, previous_profile.duration)
        self.assertEqual(session.start_time, 10)
        self.assertEqual(session.target, 1000)
        self.assertEqual(panel.report["entered_settings"]["target"], "500")
        self.io.enable.assert_not_called()
        self.io.stop.assert_not_called()

    def test_valid_cap_starts_read_only_probe_and_shows_firmware_mismatch(self):
        for mode, cap in (("speed", MAX_IQ), ("locked", MAX_LOCKED_IQ)):
            self.panel.mode = mode
            self.panel.fields["cap"].set("15")
            self.panel.start()
            self.assertAlmostEqual(self.panel.session.profile.peak_cap, cap)
            self.io.enable.assert_not_called()
            self.assertEqual(self.io.send.call_args.args[0].data[:2], b"\x40\x70")
            self.language = "zh_CN" if mode == "speed" else "en"
            status = 1 if mode == "speed" else 0
            response = CanFrame(make_id(17, 127 | (status << 8), 253),
                                struct.pack("<H2xI", 0x7040, 0))
            self.panel.receive(response)
            message = self.panel.status.get()
            self.assertIn("Joint1kW_FAW_Dyno_20kHz_1mR", message)
            self.assertIn("烧录" if mode == "speed" else "Flash", message)
            self.assertIn(message, self.log.call_args.args[1])
            self.assertIsNone(self.panel.session)
            self.io.enable.assert_not_called()
