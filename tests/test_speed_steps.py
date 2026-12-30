"""Offline speed-step regressions. The transport is always a mock."""
import csv
from dataclasses import replace
import io
import math
from pathlib import Path
import struct
import tempfile
import tkinter as tk
import unittest
from unittest.mock import Mock, patch
import zipfile

from easymotor.can_units import CanUnits
from easymotor.features.faw_dyno import FawDynoPanel, PI_CSV
from easymotor.protocols.can_motor import CanFrame, make_id
from easymotor.services.faw_dyno import (
    DynoSession, FAW, RS04, SPEED, SPEED_STEP, TestProfile,
)
from easymotor.services.faw_overload import HIGH_MODES
from easymotor.services.speed_steps import (
    MAX_STEPS, MAX_STEP_TOTAL, MIN_STEP_DWELL, TEMPLATE_STEPS, SpeedStepError,
    read_speed_steps, validate_speed_steps, write_speed_steps_template,
)


def profile(motor=FAW):
    steps = ((60, 3.), (-30, 4.), (0, 2.))
    return TestProfile(SPEED_STEP, 0, 0, 1, 9., motor.current_limit(SPEED_STEP) * math.sqrt(2),
                       min(motor.max_acceleration, 300), 0, 0, motor, steps=steps)


class SpeedStepTests(unittest.TestCase):
    def setUp(self):
        self.peer = Mock(node_id=21, host_id=253, listen_only=False)

    def test_limits_and_ramp_from_previous_signed_speed(self):
        self.assertEqual(validate_speed_steps([("60", "2.5")], RS04, 30), ((60, 2.5),))
        validate_speed_steps([(3000, 10 + MIN_STEP_DWELL), (-3000, 20 + MIN_STEP_DWELL)], FAW, 300)
        for steps, motor, error in (
                ([], FAW, "speed_step_empty"),
                ([(60.5, 1)], FAW, "speed_step_integer"),
                ([(True, 1)], FAW, "speed_step_format"),
                ([(math.nan, 1)], FAW, "speed_step_integer"),
                ([(0, math.inf)], FAW, "speed_step_duration_range"),
                ([(-101, 4)], RS04, "speed_step_speed_range"),
                ([(3001, 20)], FAW, "speed_step_speed_range"),
                ([(60, 0.09)], FAW, "speed_step_duration_range"),
                ([(0, 1)] * (MAX_STEPS + 1), FAW, "speed_step_limit"),
                ([(0, MAX_STEP_TOTAL), (0, 1)], FAW, "speed_step_total"),
                ([(3000, 10)], FAW, "speed_step_ramp_time"),
                ([(300, 2), (-300, 2)], FAW, "speed_step_ramp_time")):
            with self.subTest(error=error), self.assertRaisesRegex(SpeedStepError, error):
                validate_speed_steps(steps, motor, min(motor.max_acceleration, 300))

    def test_normal_limits_only_and_no_sends_on_invalid_profiles(self):
        self.assertIn(SPEED_STEP, SPEED)
        self.assertNotIn(SPEED_STEP, HIGH_MODES)
        for motor, cap in ((FAW, 22), (RS04, 0.70)):
            self.assertEqual(motor.current_limit(SPEED_STEP), cap)
            p = profile(motor)
            p.validate()
            for change in (dict(high_current=True, peak_cap=50 * math.sqrt(2)),
                           dict(peak_cap=(cap + .01) * math.sqrt(2)), dict(acceleration=0),
                           dict(duration=8.), dict(steps=())):
                with self.subTest(motor=motor.name, change=change), self.assertRaises(ValueError):
                    DynoSession(self.peer, replace(p, **change), 0)
        self.peer.send.assert_not_called()
        self.peer.enable.assert_not_called()

    def test_speed_mode_on_wire_and_standstill_before_enable(self):
        for motor in (FAW, RS04):
            p = profile(motor)
            session = DynoSession(self.peer, p, 0)
            self.assertIn((0x7042, p.acceleration, True), session.checks)
            self.assertIn((0x7005, 2, True), session.checks)
            self.assertIn((0x7018, p.peak_cap, True), session.checks)
            frame = p.motion_frame(-30, 21, 253)
            self.assertEqual(int.from_bytes(frame.data[:2], "little"), 0x700A)
            self.assertAlmostEqual(struct.unpack_from("<f", frame.data, 4)[0],
                                   -30 * math.tau / (motor.ratio * 60))
            session.phase = "pre_enable"
            session.send_after = .04
            moving = CanFrame(make_id(2, 21, 253), struct.pack(">HHHH", 0x8000, 0xad38, 0x8000, 0))
            with self.assertRaisesRegex(RuntimeError, "speed_step_moving"):
                session.receive(moving, .02)
            self.assertIsNone(session.enable_at)
            self.peer.enable.assert_not_called()

    def test_progress_and_can_target_match_and_stop_at_total_duration(self):
        p = profile()
        self.assertEqual(p.step_info(3.), dict(index=2, count=3, motor_rpm=-30, step_elapsed=0.,
                                              step_duration=4., total_elapsed=3., total_duration=9.))
        self.assertEqual(p.step_info(100)["total_elapsed"], 9.)
        self.assertEqual(p.step_info(100)["step_elapsed"], 2.)
        session = DynoSession(self.peer, p, 0)
        self.assertIsNotNone(session.speed_trace)
        session.phase = "run"
        session.start_time = 100.
        for elapsed, target in ((0., 60), (2.999, 60), (3., -30), (6.999, -30), (7., 0), (8.99, 0), (9., None)):
            now = session.start_time + elapsed
            session.last_feedback = now
            session.last_param = {index: now for index in (0x7043, 0x701A, 0x701B)}
            session.last_send = now - .12
            self.peer.send.reset_mock()
            if target is None:
                self.assertTrue(session.tick(now))
                self.peer.send.assert_not_called()
            else:
                self.assertFalse(session.tick(now))
                self.assertEqual(p.step_info(elapsed)["motor_rpm"], target)
                self.peer.send.assert_called_once_with(p.motion_frame(target, 21, 253))

    def test_stale_required_telemetry_stops_sequence(self):
        for index in (0x7043, 0x701A, 0x701B):
            session = DynoSession(self.peer, profile(), 0)
            session.phase = "run"
            session.start_time = 0.
            session.last_send = 1.9
            session.last_feedback = 2.
            session.last_param = {i: 2. for i in (0x7043, 0x701A, 0x701B)}
            session.last_param[index] = .5
            with self.assertRaisesRegex(RuntimeError, f"0x{index:04X}"):
                session.tick(2.)
        self.peer.send.assert_not_called()

    def test_template_and_import_limits(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "steps.xlsx"
            write_speed_steps_template(path)
            self.assertTrue(zipfile.is_zipfile(path))
            for motor in (FAW, RS04):
                steps = read_speed_steps(path, motor)
                self.assertEqual(steps, TEMPLATE_STEPS)
                validate_speed_steps(steps, motor, min(300, motor.max_acceleration))
            write_speed_steps_template(path, ((-120, 4.5),))
            self.assertEqual(read_speed_steps(path, FAW), ((-120, 4.5),))
            with self.assertRaises(SpeedStepError):
                read_speed_steps(path, RS04)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_reordered_headers_and_malformed_or_cached_formula_data(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "steps.xlsx"

            def workbook(data):
                header = ('<row r="1"><c r="A1" t="inlineStr"><is><t>保持时间(s)</t></is></c>'
                          '<c r="B1" t="inlineStr"><is><t>目标转速(rpm)</t></is></c></row>')
                with zipfile.ZipFile(path, "w") as output:
                    output.writestr("xl/worksheets/sheet1.xml", (
                        f'<worksheet><sheetData>{header}<row r="2"><c r="A2"><v>3</v></c>'
                        f'{data}</row></sheetData></worksheet>'))

            workbook('<c r="B2"><v>-120</v></c>')
            self.assertEqual(read_speed_steps(path, FAW), ((-120, 3.),))
            for cell in ("", '<c r="B2"><f>1000+100</f><v>60</v></c>',
                         '<c r="B2"><v>60.5</v></c>', '<c r="B2"><v>NaN</v></c>',
                         '<c r="B2"><v>60</v></c><c r="B2"><v>90</v></c>'):
                workbook(cell)
                with self.subTest(cell=cell), self.assertRaises(SpeedStepError):
                    read_speed_steps(path, FAW)


class SpeedStepPanelTests(unittest.TestCase):
    def setUp(self):
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        self.peer = Mock(node_id=21, host_id=253, listen_only=False)
        panel = self.panel = FawDynoPanel(root, lambda: "en", lambda: self.peer,
                                         lambda: True, Mock(), Mock(), Mock())
        self.addCleanup(lambda: panel.cancel() if panel.session is not None else None)
        panel.combo.current(panel._available_modes().index(SPEED_STEP))
        panel._select_mode()

    def add(self, rpm, seconds=3):
        self.panel.step_speed.set(str(rpm))
        self.panel.step_duration.set(str(seconds))
        self.panel.add_step()

    def assert_start_blocked(self):
        self.assertTrue(self.panel.buttons["start"].instate(["disabled"]))
        self.panel.start()
        self.assertIsNone(self.panel.session)
        self.peer.send.assert_not_called()
        self.peer.enable.assert_not_called()

    def test_editor_and_invalid_add_blocks_previous_sequence(self):
        p = self.panel
        self.assertTrue(p.steps_frame.grid_info())
        self.assertFalse(p.confirm.grid_info())
        self.assertFalse(p.labels["target"].grid_info())
        self.assertTrue(p.labels["cap"].grid_info())
        self.assertTrue(p.labels["acceleration"].grid_info())
        self.assertEqual(p._max_cap(), 22)
        self.assertFalse(p._high_limit())
        self.assertTrue(p.buttons["start"].instate(["disabled"]))
        self.add(60)
        self.assertTrue(p.buttons["start"].instate(["!disabled"]))
        self.add(60.5)
        self.assertEqual(p.steps, [(60, 3.)])
        self.assert_start_blocked()
        self.add(90)
        self.assertEqual(p.steps, [(60, 3.), (90, 3.)])
        self.assertTrue(p.buttons["start"].instate(["!disabled"]))
        p.steps_tree.selection_set(p.steps_tree.get_children()[0])
        p.remove_steps()
        self.assertEqual(p.steps, [(90, 3.)])
        p.clear_steps()
        self.assertFalse(p.steps)
        self.assertTrue(p.buttons["start"].instate(["disabled"]))

    def test_bad_import_blocks_start_until_valid_list_is_loaded(self):
        p = self.panel
        self.add(60)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "steps.xlsx"
            with patch("easymotor.features.faw_dyno.filedialog.asksaveasfilename", return_value=str(path)), \
                    patch("easymotor.features.faw_dyno.messagebox.showinfo"):
                p.export_step_template()
            good = path.read_bytes()
            path.write_bytes(b"invalid workbook")
            with patch("easymotor.features.faw_dyno.filedialog.askopenfilename", return_value=str(path)), \
                    patch("easymotor.features.faw_dyno.messagebox.showerror") as error:
                p.import_steps()
                error.assert_called_once()
                self.assert_start_blocked()
                path.write_bytes(good)
                p.import_steps()
                self.assertEqual(p.steps, list(TEMPLATE_STEPS))
                self.assertTrue(p.buttons["start"].instate(["!disabled"]))

    def test_cap_and_ramp_rejected_then_report_and_editor_lock(self):
        p = self.panel
        self.add(60, 1)
        self.add(90, 2)
        for cap, ramp in (("40", "300"), ("1", "30")):
            p.fields["cap"].set(cap)
            p.fields["acceleration"].set(ramp)
            p.start()
            self.assertIsNone(p.session)
            self.peer.send.assert_not_called()
        p.fields["acceleration"].set("300")
        p.start()
        self.assertIsInstance(p.session, DynoSession)
        self.assertEqual(p.session.profile.steps, ((60, 1.), (90, 2.)))
        self.assertFalse(p.session.profile.high_current)
        self.assertAlmostEqual(p.session.profile.peak_cap, math.sqrt(2))
        self.assertEqual(p.report["speed_step_count"], 2)
        self.assertEqual(p.report["speed_step_total_s"], 3.)
        self.assertEqual(p.report["speed_steps"][1], dict(step=2, motor_rpm=90, duration_s=2.))
        self.assertTrue(p.steps_speed_entry.instate(["disabled"]))
        self.assertTrue(p.step_add_button.instate(["disabled"]))
        p.clear_steps()
        self.assertEqual(p.steps, [(60, 1.), (90, 2.)])
        p._render_step_progress(p.session, 1.5)
        self.assertIn("2/2", p.timing.get())
        self.assertIn("0.50/2.00 s", p.timing.get())
        self.assertIn("1.50/3.00 s", p.timing.get())
        p.cancel()
        self.assertTrue(p.steps_speed_entry.instate(["!disabled"]))

    def test_rs04_uses_its_own_normal_current_and_speed_limits(self):
        p = self.panel
        p.motor_combo.current(1)
        p._select_motor()
        p.combo.current(p._available_modes().index(SPEED_STEP))
        p._select_mode()
        self.assertEqual(p.motor, RS04)
        self.assertAlmostEqual(p._max_cap(), .70)
        self.assertFalse(p._high_limit())
        self.add(120)
        self.assertFalse(p.steps)
        self.add(60)
        p.fields["cap"].set("1")
        p.start()
        self.assertIsNone(p.session)
        self.peer.send.assert_not_called()
        p.fields["cap"].set("0.5")
        p.start()
        self.assertIsInstance(p.session, DynoSession)
        self.assertEqual(p.session.profile.motor, RS04)

    def test_step_run_updates_graph_and_disables_once_on_completion(self):
        p = self.panel
        self.add(60, 1)
        self.add(-60, 1)
        p.start()
        session = p.session
        self.assertIsNotNone(session)
        session.phase, session.start_time, session.configured = "run", 10., True
        # The control timer ticks at 10–20 ms, separately from the 100 ms plot.
        for i in range(101):
            now = 10 + i / 50
            self.assertIsNotNone(p.timer_id, p.status.get())
            p.after_cancel(p.timer_id)
            session.last_feedback = now
            session.velocity = 58 if i < 50 else -59
            session.last_param = {idx: now for idx in (0x7043, 0x701A, 0x701B)}
            with patch("easymotor.features.faw_dyno.time.monotonic", return_value=now):
                p._tick()
            p.update_idletasks()
        self.assertEqual(p.report["reason"], "done")
        self.assertIsNone(p.session)
        self.assertIsNone(p.timer_id)
        p.stop_motor.assert_called_once_with()
        self.assertEqual(set(p.graph._values["target"]), {60, -60})
        self.assertEqual(p.graph._values["speed"][-1], -59)
        self.assertEqual(len(p.rows), len(p.graph._x))
        self.assertTrue(all(row[1] == SPEED_STEP for row in p.rows))

    def test_si_conversion_and_extended_pi_performance_sample(self):
        p = self.panel
        self.add(60)
        p.set_units(CanUnits.SI)
        self.assertAlmostEqual(float(p.step_speed.get()), math.tau)
        self.add(-math.tau)
        self.assertEqual(p.steps, [(60, 3.), (-60, 3.)])
        pi = tuple(30. if column == "pi_motor_error_rpm" else None for column in PI_CSV)
        row = (.5, SPEED_STEP, 60, 30, -2., .3, .2, 1., 2., 3., 35.6, *pi, dict(status="valid", id_A=.25))
        _, values, units = p._graph_sample(row)
        self.assertAlmostEqual(values["target"], math.tau)
        self.assertAlmostEqual(values["speed"], math.pi)
        self.assertEqual(units["speed"], "rad/s")
        self.assertEqual(units["iq"], "Apeak")
        self.assertEqual(units["u"], "Arms")
        self.assertEqual(values["ntc"], 35.6)
        self.assertEqual(values["iq"], -2.)
        stream = io.StringIO()
        p._write_samples(csv.writer(stream), [row])
        sample, = csv.DictReader(io.StringIO(stream.getvalue()))
        self.assertNotIn(None, sample)
        self.assertAlmostEqual(float(sample["target_rad_s"]), math.tau)
        self.assertAlmostEqual(float(sample["pi_motor_error_rad_s"]), math.pi)
        self.assertEqual(sample["perf_status"], "valid")
        self.assertEqual(sample["perf_id_A"], "0.25")
        p.set_units(CanUnits.ENGINEERING)
        _, values, units = p._graph_sample(row)
        self.assertEqual(values["speed"], 30.)
        self.assertEqual(units["target"], "rpm")
        self.assertEqual(p.steps_tree.item(p.steps_tree.get_children()[0], "values")[1], "60")
