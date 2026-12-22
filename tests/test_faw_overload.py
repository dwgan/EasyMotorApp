"""Offline FAW pulse protocol and UI tests. No serial ports are opened."""
import csv
import io
import math
import struct
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from easymotor.can_units import CanUnits
from easymotor.features.faw_dyno import FawDynoPanel
from easymotor.protocols.can_motor import CanFrame, make_id, split_id
from easymotor.services.faw_dyno import (
    BOARD_TEMPERATURE, DynoSession, FAW, KINDS, MOTOR_RPM_PER_RAD_S, RS04, TestProfile,
)
from easymotor.services.faw_overload import (
    CAPABILITY, HEARTBEAT, INHIBIT, OVERLOAD, STATUS, TEMPERATURES, TRIGGER, OverloadProfile, OverloadSession,
)


def response(index, value, status=0, node=127):
    data = struct.pack("<H2x" + KINDS[index], index, value).ljust(8, b"\0")
    return CanFrame(make_id(17, node | status << 8, 253), data)


def feedback(mode, raw_speed=0x8000):
    return CanFrame(make_id(2, 127 | mode << 14, 253), struct.pack(">HHHH", 0x8000, raw_speed, 0x8000, 0))


def tx(frame):
    return (split_id(frame.arbitration_id)[0], int.from_bytes(frame.data[:2], "little"),
            int.from_bytes(frame.data[4:], "little"))


class PulseTests(unittest.TestCase):
    def setUp(self):
        self.io = Mock(node_id=127, host_id=253)
        self.profile = OverloadProfile(-50, 900, 5)
        self.session = OverloadSession(self.io, self.profile, 0)
        self.now = 0

    def negotiate(self, until=None):
        session = self.session
        for index, value, write in list(session.checks):
            session.tick(self.now)
            if write:
                self.assertFalse(session.receive(response(index, value), self.now + .01))
                session.tick(self.now + .05)
            self.now += .08
            if index == until:
                return
            self.assertTrue(session.receive(response(index, value or 0), self.now))
        session.tick(self.now)
        self.now += .01

    def begin(self):
        self.negotiate()
        self.session.receive(feedback(0), self.now)
        self.now += .05
        self.session.tick(self.now)
        self.io.enable.assert_called_once()
        self.session.receive(feedback(2), self.now)
        self.io.send.reset_mock()

    def poll(self, state=2, ms=0, dt=.016, missing=None):
        self.now += dt
        session = self.session
        count = self.io.send.call_count
        if session.tick(self.now):
            return True
        self.assertEqual(self.io.send.call_count, count + 1)
        kind, index, data = tx(self.io.send.call_args.args[0])
        if kind == 18:
            self.assertEqual((index, data), (HEARTBEAT, 0))
            session.receive(feedback(2), self.now)
        else:
            self.assertEqual(kind, 17)
            if index != missing:
                value = {STATUS: state | ms << 16, 0x701B: 900 / MOTOR_RPM_PER_RAD_S,
                         **dict(zip(TEMPERATURES, (305, 361, 313)))}.get(index, 0)
                self.assertTrue(session.receive(response(index, value), self.now))
        return False

    def ready(self):
        self.begin()
        for _ in range(65):
            self.poll()
        self.assertTrue(self.session.can_load(self.now))

    def test_signed_limits_and_separation_from_normal_modes(self):
        for current, rpm, seconds in ((-50, 3000, 1), (1, -100, 5), (50, -3000, 5)):
            OverloadProfile(current, rpm, seconds).validate()
        for values in ((-50.1, 100, 1), (0, 100, 1), (math.nan, 100, 1), (1, 99, 1), (1, 3001, 1),
                       (1, -math.inf, 1), (1, 100, 5.001), (1, 100, .999), (1, 100, math.nan)):
            with self.assertRaises(ValueError):
                OverloadProfile(*values).validate()
        with self.assertRaises(ValueError):
            OverloadSession(self.io, OverloadProfile(1, 100, 1, RS04), 0)
        for mode in (OVERLOAD, "locked", "speed", "torque"):
            with self.assertRaises(ValueError):
                TestProfile(mode, 1, 1, 1, 1, 50, 100, 1, 0).validate()

    def test_unsupported_firmware_or_unsafe_precheck_never_writes(self):
        for index, value, status, reason in (
                (0x7080, CAPABILITY, 1, "firmware"), (0x7080, 123, 0, "firmware"),
                (0x7033, 0, 0, "alignment"),
                *((INHIBIT, bit, 0, f"block{bit}") for bit in (1, 2, 4, 8, 16, 32))):
            with self.subTest(index=index, value=value):
                self.setUp()
                self.negotiate(until=index)
                self.assertFalse(self.session.receive(response(index, value, node=126), self.now))
                with self.assertRaisesRegex(RuntimeError, reason):
                    self.session.receive(response(index, value, status), self.now)
                self.assertTrue(all(tx(call.args[0])[0] == 17 for call in self.io.send.call_args_list))
                self.io.enable.assert_not_called()

    def test_missing_capability_and_moving_enable_blocked(self):
        self.negotiate(until=0x7080)
        with self.assertRaisesRegex(RuntimeError, "firmware"):
            self.session.tick(self.now + 2)
        self.io.enable.assert_not_called()
        self.setUp()
        self.negotiate()
        writes = [tx(c.args[0]) for c in self.io.send.call_args_list if tx(c.args[0])[0] == 18]
        self.assertEqual([item[1] for item in writes], [0x7081, 0x7082, 0x7083, 0x7005])
        self.assertEqual(writes[-1][2], 0x41)
        self.assertEqual(writes[1][2], 5000)
        self.assertEqual(struct.unpack("<f", writes[2][2].to_bytes(4, "little"))[0], -50)
        with self.assertRaisesRegex(RuntimeError, "shaft_moving"):
            self.session.receive(feedback(0, 0x5000), self.now)
        self.io.enable.assert_not_called()

    def test_no_automatic_load_and_only_one_trigger(self):
        self.begin()
        session = self.session
        self.assertFalse(session.load_once(self.now))
        for _ in range(75):
            self.poll(state=1)
        self.assertFalse(session.load_once(self.now))
        for _ in range(100):
            self.poll(state=2)
        self.assertAlmostEqual(session.board_temperature(self.now), 36.1)
        self.assertFalse(session.load_once(self.now + .25))
        self.assertTrue(session.load_once(self.now))
        self.assertFalse(session.load_once(self.now))
        self.assertFalse(session.load_once(self.now + .01))
        for i in range(310):
            self.poll(state=3 if i < 16 else 4 if i < 295 else 5, ms=16*i)
        for _ in range(20):
            if self.poll(state=6, ms=4999):
                break
        else:
            self.fail("No firmware completion")
        self.assertEqual(session.pulse["elapsed_ms"], 4999)
        triggers = [tx(c.args[0]) for c in self.io.send.call_args_list if tx(c.args[0])[2] == TRIGGER]
        self.assertEqual(triggers, [(18, HEARTBEAT, TRIGGER)])

    def test_ambiguous_serial_write_and_lost_ack_cannot_retrigger(self):
        self.ready()
        self.io.send.side_effect = OSError("USB write failed")
        with self.assertRaises(OSError):
            self.session.load_once(self.now)
        self.io.send.side_effect = None
        self.assertFalse(self.session.load_once(self.now))
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            for _ in range(30):
                self.poll()
        self.assertEqual(sum(tx(c.args[0])[2] == TRIGGER for c in self.io.send.call_args_list), 1)

    def test_abort_and_invalid_temperature(self):
        for index, value, reason in ((STATUS, 7 | 3 << 8, "cause3"), (STATUS, 4, "unexpected"),
                                     (0x7087, 1000, "block1"), (0x7088, -32768, "block2"),
                                     (INHIBIT, 4, "block4"), (0x7043, 1, "rejected")):
            with self.subTest(index=index, value=value):
                self.setUp()
                self.ready()
                with self.assertRaisesRegex(RuntimeError, reason):
                    self.session.receive(response(index, value), self.now)

    def test_heartbeat_status_and_sensor_timeouts(self):
        self.ready()
        with self.assertRaisesRegex(RuntimeError, "heartbeat"):
            self.session.tick(self.now + .11)
        for index, reason in ((STATUS, "status_timeout"), (0x7089, "telemetry timed out")):
            self.setUp()
            self.ready()
            with self.assertRaisesRegex(RuntimeError, reason):
                for _ in range(70):
                    self.poll(missing=index)

    def test_other_modes_temperature_is_optional_and_expires(self):
        s = DynoSession(self.io, TestProfile("speed", 100, 0, 1, 1, 2, 100, 0, 0), 0)
        s.phase = "run"
        self.assertIn(BOARD_TEMPERATURE, s.optional_telemetry)
        s.receive(response(BOARD_TEMPERATURE, 439), .1)
        self.assertEqual(s.board_temperature(.2), 43.9)
        self.assertIsNone(s.board_temperature(1.2))
        s.receive(response(BOARD_TEMPERATURE, 439, 1), 1.3)
        self.assertIsNone(s.board_temperature(1.3))


class PulsePanelTests(unittest.TestCase):
    def setUp(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        self.addCleanup(root.destroy)
        self.io = Mock(node_id=127, host_id=253, listen_only=False)
        self.stop = Mock()
        self.panel = FawDynoPanel(root, lambda: "zh_CN", lambda: self.io, lambda: True, self.stop, Mock())
        self.addCleanup(self.panel.cancel)
        self.panel.combo.current(self.panel._available_modes().index(OVERLOAD))
        self.panel._select_mode()
        self.panel.fields["target"].set("-50")
        self.panel.fields["overload_speed"].set("900")

    def test_faw_only_no_maximum_no_recall_and_interlock(self):
        panel = self.panel
        self.assertNotIn("36.1", panel.hint.get())
        self.assertIn("+50.00 rpm", panel.preview.cget("text"))
        self.assertIn("-70.71 A", panel.preview.cget("text"))
        self.assertTrue(panel.buttons["start"].instate(["disabled"]))
        self.assertTrue(panel.buttons["max_cap"].instate(["disabled"]))
        panel.start()
        self.io.send.assert_not_called()
        panel.confirm.invoke()
        self.assertTrue(panel.buttons["start"].instate(["!disabled"]))
        panel.fields["duration"].set("2")
        self.assertFalse(panel.confirmed.get())
        panel.set_units(CanUnits.SI)
        self.assertEqual(panel._input("overload_speed"), 900)
        panel.confirm.invoke()
        panel.start()
        self.assertIsInstance(panel.session, OverloadSession)
        panel._load_once()
        self.assertIsNone(panel.session.load_at)
        panel.cancel()
        self.assertEqual(panel.fields["target"].get(), "0")
        self.assertFalse(panel.confirmed.get())
        panel.motor_combo.current(1)
        panel._select_motor()
        self.assertNotIn(OVERLOAD, panel._available_modes())
        self.assertEqual(panel.motor, RS04)
        self.assertNotIn((FAW.name, OVERLOAD), panel._settings)

    def test_pulse_csv_and_stop_diagnostics(self):
        panel = self.panel
        panel.confirm.invoke()
        panel.start()
        s = panel.session
        panel.after_cancel(panel.timer_id)
        s.configured = True
        s.phase = "run"
        s.start_time = s.last_feedback = 20
        s.samples.update(dict(zip(TEMPERATURES, (30, 40, 35))))
        s.last_param.update({i: 20 for i in TEMPERATURES})
        with patch("easymotor.features.faw_dyno.time.monotonic", return_value=20.01):
            panel._tick()
        out = io.StringIO()
        panel._write_samples(csv.writer(out), panel.rows)
        row = next(csv.DictReader(io.StringIO(out.getvalue())))
        self.assertEqual(float(row["target_Arms"]), 0)
        self.assertEqual(float(row["board_ntc_max_C"]), 40)
        self.assertEqual(float(row["ntc_3_C"]), 35)
        with patch.object(panel, "after"):
            panel.finish("Motor left RUN")
            panel.receive_diag(response(STATUS, 7 | 5 << 8 | 538 << 16))
        self.stop.assert_called_once()
        self.assertIn("过流", panel.timing.get())
        self.assertEqual(panel.report["pulse_stop"]["elapsed_ms"], 538)
        self.assertFalse(panel.report["trigger_attempted"])

    def test_full_panel_enable_wait_click_and_completion_only(self):
        panel = self.panel
        panel.confirm.invoke()
        now = 0.0
        with patch("easymotor.features.faw_dyno.time.monotonic", side_effect=lambda: now):
            panel.start()
            session = panel.session
            before = 0
            for _ in range(300):
                if panel.session is None:
                    break
                if self.io.send.call_count != before:
                    kind, index, value = tx(self.io.send.call_args.args[0])
                    before = self.io.send.call_count
                    if kind == 17:
                        if session.waiting:
                            raw = session.waiting[1] or 0
                        else:
                            elapsed = 0 if session.load_at is None else round((now - session.load_at) * 1000)
                            state = 2 if session.load_at is None else 4 if elapsed < 1000 else 6
                            values = {STATUS: state | min(1000, elapsed) << 16,
                                      0x701B: 900 / MOTOR_RPM_PER_RAD_S, 0x701A: -70.1, 0x7044: 49.5,
                                      0x7045: 49.7, 0x7046: 49.9, 0x7087: 330, 0x7088: 440, 0x7089: 370}
                            raw = values.get(index, 0)
                        panel.receive(response(index, raw))
                    elif kind == 18:
                        panel.receive(feedback(2 if index == HEARTBEAT else 0))
                if session.phase == "pre_enable":
                    panel.receive(feedback(0))
                elif session.phase == "enable":
                    panel.receive(feedback(2))
                if session.start_time and now - session.start_time > 1 and session.load_at is None:
                    self.assertTrue(panel.buttons["load_once"].instate(["!disabled"]))
                    panel.buttons["load_once"].invoke()
                    panel.buttons["load_once"].invoke()
                now += .016
                panel.after_cancel(panel.timer_id)
                panel._tick()
        self.assertIsNone(panel.session)
        self.io.enable.assert_called_once()
        self.stop.assert_called_once()
        self.assertEqual(panel.report["reason"], "overload_done")
        self.assertTrue(panel.report["trigger_attempted"])
        self.assertEqual(panel.report["pulse"]["elapsed_ms"], 1000)
        self.assertIn("49.500", panel.rms_text.get())
        self.assertIn("44.0", panel.rms_text.get())
        self.assertEqual(sum(tx(c.args[0])[2] == TRIGGER for c in self.io.send.call_args_list), 1)
        self.assertEqual(panel.fields["target"].get(), "0")
