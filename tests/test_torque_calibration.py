"""FAW torque fitting and mocked CAN sequences. No motor or serial access."""
import math
import struct
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from easymotor.features.torque_calibration import (
    ACTIVE, SAVED, ENABLED, WORD, CAP, SIGNATURE, POS, NEG, MOTOR, REGISTERS, SEQUENCE, ARMS_PER_COUNT,
    CalibrationTransaction, TorqueCalibration, fit_samples, output_preview, unpack_kt, active_kt,
)
from easymotor.protocols.can_motor import CanFrame, make_id, split_id


NODE = 127
HOST = 253
PROFILE = 0x30000001 | 1000 << 13 | 17 << 1
FIT = 1000 | 2000 << 16
SAMPLES = "1.414214\t1.2\n2.828427,2.2\n-1.414214 -1.8\n-2.828427，-3.8"


def state(word=0, sequence=0):
    pos, neg = unpack_kt(word)
    return {MOTOR: 0x46415701, CAP: SIGNATURE, ACTIVE: PROFILE, SAVED: PROFILE,
            ENABLED: int(bool(word)), POS: pos * ARMS_PER_COUNT or 0.01,
            NEG: neg * ARMS_PER_COUNT or 0.01, WORD: word, SEQUENCE: sequence}


def reply(index, values, status=0, node=NODE, host=HOST):
    fmt = "<H2xf" if index in (POS, NEG) else "<H2xI"
    return CanFrame(make_id(17, node | status << 8, host), struct.pack(fmt, index, values[index]))


class TorqueFitTests(unittest.TestCase):
    def test_same_values_without_flash_commit_are_not_confirmed(self):
        read = CalibrationTransaction(NODE, HOST)
        for i in REGISTERS:
            read.accept(reply(i, state(FIT)))
        original = read.values  # exactly the float32 values previously read over CAN
        tx = CalibrationTransaction(NODE, HOST, original, FIT)
        for i in REGISTERS:
            tx.accept(reply(i, original))
        with self.assertRaisesRegex(ValueError, "mismatch"):
            for i in REGISTERS:
                tx.accept(reply(i, original))

    def test_fit_signs_tare_and_units(self):
        result = fit_samples(SAMPLES, "0.2")
        self.assertEqual(result.word, FIT)
        self.assertEqual(result.counts, (2, 2))
        self.assertLess(result.max_error, 1e-6)
        self.assertEqual(active_kt(state()), (.17, .17))
        self.assertEqual(active_kt(state(FIT)), (1, 2))
        self.assertAlmostEqual(output_preview("0.17", "80"), 2.448)
        self.assertGreater(fit_samples(SAMPLES.replace("1.2", "1.6"), 0.2).relative_error, 0.1)

    def test_invalid_tare_samples_sign_and_units(self):
        for text, baseline in ((SAMPLES, ""), (SAMPLES, "nan"), (SAMPLES, "2"),
                               (SAMPLES + "\n1 1 1", "0.2"), (SAMPLES + "\n-1 1", "0.2"),
                               (SAMPLES + "\n1 1e999", "0.2"), ("1 1\n1 1\n-2 -2\n-3 -3", 0),
                               ("1 10\n2 20\n-1 -2\n-2 -3", 0), ("0 0", "0")):
            with self.subTest(text=text, baseline=baseline), self.assertRaises(ValueError):
                fit_samples(text, baseline)
        for value in ("", "inf", "0", "-5", "101"):
            with self.assertRaises(ValueError):
                output_preview(".17", value)

    def test_firmware_float32_roundtrip_for_all_kt_codes(self):
        def f32(x):
            return struct.unpack("<f", struct.pack("<f", x))[0]
        per_lsb = f32(0.040134)
        factor = f32(per_lsb * f32(0.0007071067812))
        inverse = f32(f32(1414.21356237) / per_lsb)
        for code in range(36, 3524):
            slope = f32(code * factor)
            self.assertTrue(0.001 <= slope <= 0.1)
            self.assertEqual(int(f32(f32(slope * inverse) + 0.5)), code)
            self.assertAlmostEqual(slope / ARMS_PER_COUNT, code / 1000, delta=1e-5)

    def test_reject_partial_or_inconsistent_readbacks(self):
        for new in ({CAP: 0}, {MOTOR: 0x52530401}, {POS: math.nan},
                    {NEG: 0.01}, {ENABLED: 0}, {WORD: FIT - 2}):
            tx = CalibrationTransaction(NODE, HOST)
            with self.subTest(new=new), self.assertRaises(ValueError):
                for i in REGISTERS:
                    tx.accept(reply(i, state(FIT) | new))
        with self.assertRaisesRegex(ValueError, "pending"):
            CalibrationTransaction(NODE, HOST, state() | {SAVED: PROFILE+2}, FIT)
        with self.assertRaisesRegex(ValueError, "no_nominal"):
            profile = PROFILE - 34
            CalibrationTransaction(NODE, HOST, state(FIT) | {SAVED: profile, ACTIVE: profile}, 0)
        for word in (1, FIT & 65535, 35 | 3000 << 16, 36 | 3524 << 16):
            with self.assertRaisesRegex(ValueError, "range"):
                CalibrationTransaction(NODE, HOST, state(), word)


class TorqueWindowTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.io = Mock()
        self.device = self.io, 123, NODE, HOST
        self.ready = True
        self.lang = "zh"
        self.panel = TorqueCalibration(self.root, lambda: self.lang, lambda: self.device,
                                       lambda: self.ready, Mock())
        self.panel.open()
        self.addCleanup(self.panel.close)

    def read_sequence(self, values):
        for index in REGISTERS:
            frame = self.io.send.call_args.args[0]
            self.assertEqual(split_id(frame.arbitration_id), (17, HOST, NODE))
            self.assertEqual(frame.data, struct.pack("<H6x", index))
            self.panel.receive(reply(index, values))

    def fit(self):
        self.panel.samples.insert("1.0", SAMPLES)
        self.panel.zero.insert(0, ".2")
        self.panel.fit()
        self.assertEqual(self.panel.result.word, FIT)

    def test_motor_preview_is_reactive_and_never_sends(self):
        p = self.panel
        p.kt.insert(0, ".17")
        p.eff.insert(0, "80")
        self.assertIn("2.448", p.estimate.cget("text"))
        p.eff.delete(0, "end")
        self.assertNotIn("2.448", p.estimate.cget("text"))
        self.assertTrue(p.save.instate(["disabled"]))
        self.io.send.assert_not_called()

    def test_cancel_confirmation_save_and_restore(self):
        p = self.panel
        self.fit()
        self.io.send.assert_not_called()
        p.read_button.invoke()
        self.read_sequence(state())
        self.assertFalse(p.busy)
        with patch("tkinter.messagebox.askyesno", return_value=False):
            p.save.invoke()
            self.assertFalse(p.busy)
        for seq, (before, dest) in enumerate(((0, FIT), (FIT, 0))):
            with patch("tkinter.messagebox.askyesno", return_value=True):
                (p.save if dest else p.restore).invoke()
            self.read_sequence(state(before, seq))
            write = self.io.send.call_args.args[0]
            self.assertEqual(split_id(write.arbitration_id), (18, HOST, NODE))
            self.assertEqual(write.data, struct.pack("<H2xI", WORD, dest))
            self.assertTrue(p.receive(reply(MOTOR, state(before))))
            self.assertFalse(p.awaiting)
            p._cancel_timer()
            p._read()
            self.read_sequence(state(dest, seq + 1))
            self.assertEqual(p.status, "saved")
            self.assertFalse(p.busy)
        self.lang = "en"
        p.refresh_language()
        self.assertIn("Overview", p.active.cget("text"))
        self.assertEqual(len([c for c in self.io.send.call_args_list
                              if split_id(c.args[0].arbitration_id)[0] == 18]), 2)

    def test_busy_disconnect_foreign_nodes_and_motion(self):
        p = self.panel
        self.ready = False
        p.begin()
        self.io.send.assert_not_called()
        self.ready = True
        p.begin()
        for other in (reply(MOTOR, state(), node=1), reply(MOTOR, state(), host=1),
                      reply(CAP, state())):
            self.assertFalse(p.receive(other))
        self.assertTrue(p.busy)
        self.assertFalse(p.receive(CanFrame(make_id(2, NODE | (2 << 14), HOST), bytes(8))))
        self.assertFalse(p.busy)
        p.begin()
        self.device = self.io, 124, NODE, HOST
        p.receive(reply(MOTOR, state()))
        self.assertFalse(p.busy)
        self.assertIsNone(p.timer)

    def test_draft_and_device_changes_block_write(self):
        p = self.panel
        p.begin()
        self.read_sequence(state())
        self.fit()
        p.zero.insert(4, "5")
        with patch("tkinter.messagebox.askyesno") as confirm:
            p.confirm()
            confirm.assert_not_called()
        p.begin(FIT)
        self.read_sequence(state(2000 | 1000 << 16))
        self.assertEqual(p.status, "changed")
        self.assertFalse(p.busy)
        self.assertEqual(self.io.send.call_count, 2*len(REGISTERS))

    def test_unconfirmed_write_never_repeated(self):
        p = self.panel
        p.begin()
        self.read_sequence(state())
        p.begin(FIT)
        self.read_sequence(state())
        for attempt in range(1, 5):
            p._cancel_timer()
            p._read(attempt)
        self.assertEqual(p.status, "unknown")
        self.assertFalse(p.busy)
        self.assertEqual(sum(split_id(c.args[0].arbitration_id)[0] == 18
                             for c in self.io.send.call_args_list), 1)


class TorqueApplicationTests(unittest.TestCase):
    def setUp(self):
        from easymotor_app import EasyMotorApp
        with patch("easymotor_app.list_ports.comports", return_value=[]):
            try:
                app = self.app = EasyMotorApp()
            except tk.TclError as exc:
                self.skipTest(str(exc))
        self.addCleanup(self.close)
        app.withdraw()
        app.connected, app.active_interface = True, "can"
        app.can_transport = Mock(node_id=NODE, host_id=HOST, listen_only=False)
        app.can_uid, app.mci_state = 42, 0
        app._update_control_state()
        self.p = app.torque_calibration
        app.faw_dyno.calibration_button.invoke()
        self.assertIsNotNone(self.p.window)

    def close(self):
        for timer in self.app.tk.splitlist(self.app.tk.call("after", "info")):
            self.app.tk.call("after", "cancel", timer)
        self.app._on_close()

    def test_verified_handoff_blocks_conflicting_activity(self):
        app, p = self.app, self.p
        p.read_button.invoke()
        self.assertTrue(p.busy)
        self.assertFalse(app._parameter_connection_ready())
        self.assertFalse(app.start_motor())
        self.assertFalse(app._firmware_operation_idle())
        self.assertFalse(app.faw_dyno.ready())
        app.speed_pi.begin("read")
        self.assertFalse(app.speed_pi.busy)
        for index in REGISTERS:
            app._handle_can_frame(reply(index, state()))
        self.assertFalse(p.busy)
        self.assertTrue(app._parameter_connection_ready())
        self.assertEqual(p.status, "read")
        p.samples.insert("1.0", SAMPLES)
        p.zero.insert(0, ".2")
        p.fit()
        with patch("tkinter.messagebox.askyesno", return_value=True):
            p.save.invoke()
        for index in REGISTERS:
            app._handle_can_frame(reply(index, state()))
        self.assertEqual(app.can_transport.send.call_args.args[0].data, struct.pack("<H2xI", WORD, FIT))
        p._cancel_timer()
        p._read()
        with patch.object(app.mit_bench_panel, "set_calibrated", wraps=app.mit_bench_panel.set_calibrated) as notify:
            for index in REGISTERS:
                app._handle_can_frame(reply(index, state(FIT, 1)))
            notify.assert_called_with(True)
            self.assertIn("Kt", app.profile_kt_source.cget("text"))
        self.assertEqual(p.status, "saved")
        app.speed_pi.begin("read")
        p.begin()
        self.assertFalse(p.busy)
        app.speed_pi.reset()
        p.begin()
        app._disconnect_can()
        self.assertFalse(p.busy)
        self.assertIsNone(p.timer)

    def test_listen_only_no_sends_and_idle_required(self):
        app, p = self.app, self.p
        app.can_transport.listen_only = True
        app._update_control_state()
        self.assertFalse(app._parameter_connection_ready())
        p.begin()
        app._temperature_poll_tick()
        app.can_transport.send.assert_not_called()
        app.can_transport.listen_only = False
        for field, value in (("can_fault_latched", True), ("mci_state", 6), ("profile_queue", [0x7050]),
                             ("profile_request", PROFILE), ("stop_pending", True)):
            with patch.object(app, field, value):
                p.begin()
                self.assertFalse(p.busy)
        app.can_transport.send.assert_not_called()
        p.begin()
        self.assertTrue(p.busy)
        app.stop_motor()
        self.assertFalse(p.busy)
