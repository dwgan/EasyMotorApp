"""Exercise the FAW elevated current window with a simulated CAN peer only."""
import math
import struct
import tkinter as tk
import unittest
from dataclasses import replace
from unittest.mock import Mock

from easymotor.can_units import CanUnits
from easymotor.features.faw_dyno import FawDynoPanel
from easymotor.services.faw_dyno import (
    DynoSession, MODES, MOTOR_RPM_PER_RAD_S, PLANNED_POSITION, RS04, TestProfile,
)
from easymotor.services.faw_overload import (
    HEARTBEAT, INHIBIT, STATUS, TEMPERATURES, TRIGGER, OverloadSession, SpeedOverloadProfile,
)
from tests.test_faw_overload import feedback, response, tx


RUN_MODES = {"speed": 0x42, "speed_track": 0x43, "torque": 0x44, "torque_track": 0x44,
             "position": 0x44, "position_track": 0x44, PLANNED_POSITION: 0x45, "locked": 0x46}


def high_profile(mode, cap=50.0, duration=2):
    if mode == "speed":
        return SpeedOverloadProfile(900, cap, duration, 300)
    return TestProfile(mode, target=1, second=2, period=1, duration=duration,
                       peak_cap=cap if mode == "locked" else cap * math.sqrt(2),
                       acceleration=300, kp=1, kd=0, high_current=True,
                       position_speed_rad_s=1.0, position_acceleration_rad_s2=2.0)


class HighLimitTests(unittest.TestCase):
    def setUp(self):
        self.io = Mock(node_id=127, host_id=253, listen_only=False)

    def test_timing_and_current_bounds_are_separate_from_continuous_limits(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                p = high_profile(mode)
                p.validate()
                high_profile(mode, 22.1, 1).validate()
                for cap in (50.01, math.inf, math.nan):
                    with self.assertRaises(ValueError):
                        high_profile(mode, cap).validate()
                for duration in (5.01, 3600, math.nan):
                    with self.assertRaises(ValueError):
                        high_profile(mode, duration=duration).validate()
                if mode in ("position", PLANNED_POSITION):
                    with self.assertRaises(ValueError):
                        high_profile(mode, duration=5).validate()
                else:
                    high_profile(mode, duration=5).validate()
                    with self.assertRaises(ValueError):
                        high_profile(mode, duration=.99).validate()
                with self.assertRaises(ValueError):
                    replace(p, motor=RS04).validate()
                if mode != "speed":
                    with self.assertRaises(ValueError):
                        replace(p, high_current=False).validate()
                    with self.assertRaises(ValueError):
                        DynoSession(self.io, p, 0)
        self.io.send.assert_not_called()
        self.io.enable.assert_not_called()

    def test_speed_profile_requires_signed_integer_motor_rpm_and_positive_limit(self):
        for rpm in (-3000, -100, 100, 3000):
            SpeedOverloadProfile(rpm, 50, 5, 3000).validate()
        for rpm, cap, accel in ((99, 50, 300), (3001, 50, 300), (100.5, 50, 300),
                                (900, -50, 300), (900, 22, 300), (900, 50, 3001),
                                (900, 50, 0), (900, 50, 1.5), (3000, 50, 1)):
            with self.assertRaises(ValueError):
                SpeedOverloadProfile(rpm, cap, 2, accel).validate()

    def negotiate(self, profile, stop_at=None, ordinary=False):
        self.io.reset_mock()
        session_type = DynoSession if ordinary else OverloadSession
        self.session = s = session_type(self.io, profile, 0)
        self.now = 0
        for index, expected, write in list(s.checks):
            s.tick(self.now)
            if write:
                self.assertEqual(tx(self.io.send.call_args.args[0])[:2], (18, index))
                s.tick(self.now + .05)
            self.assertEqual(tx(self.io.send.call_args.args[0])[:2], (17, index))
            self.now += .08
            if stop_at == index:
                return
            self.assertTrue(s.receive(response(index, expected or 0), self.now))
        self.io.enable.assert_not_called()
        s.tick(self.now)
        s.receive(feedback(0), self.now + .01)
        self.now += .06
        s.tick(self.now)
        self.io.enable.assert_called_once()
        s.receive(feedback(2), self.now)

    def test_wire_values_and_mode_selection(self):
        for mode, run_mode in RUN_MODES.items():
            with self.subTest(mode=mode):
                p = high_profile(mode)
                if mode == "speed":
                    p = replace(p, motor_rpm=-900)
                s = OverloadSession(self.io, p, 0)
                self.assertIn((0x708C, 0x46530101, False), s.checks)
                self.assertIn((0x7033, 1, False), s.checks)
                self.assertIn((INHIBIT, 0, False), s.checks)
                self.negotiate(p)
                writes = [(i, value) for c in self.io.send.call_args_list
                          for kind, i, value in [tx(c.args[0])] if kind == 18]
                config = dict(writes)
                self.assertNotIn(0x7018, config)
                self.assertEqual(writes[-1], (0x7005, run_mode))
                self.assertEqual(config[0x7082], 5000 if mode in ("position", PLANNED_POSITION) else 2000)
                # 0x7083 uses RMS (locked uses DC). Do not send the transformed Iq peak.
                self.assertEqual(config[0x7083].to_bytes(4, "little"), struct.pack("<f", 50))
                if mode in ("speed", "speed_track"):
                    self.assertEqual(config[0x7042], 300)
                if mode == "speed":
                    self.assertEqual(list(config), [0x7081, 0x7082, 0x7083, 0x7042, 0x7005])
                    self.assertEqual(config[0x7081].to_bytes(4, "little"), struct.pack("<f", -900))
                else:
                    self.assertNotIn(0x7081, config)
                if mode == PLANNED_POSITION:
                    self.assertEqual(config[0x7064], 2000)
                if mode == "locked":
                    self.assertEqual(config[0x7041], 2000)

    def test_old_firmware_or_unsafe_board_fails_before_parameter_writes(self):
        for mode in RUN_MODES:
            for index, value, status in ((0x708C, 0, 1), (0x708C, 0x464F0101, 0),
                                         (0x7033, 0, 0), (INHIBIT, 16, 0)):
                with self.subTest(mode=mode, index=index, status=status):
                    self.negotiate(high_profile(mode), stop_at=index)
                    with self.assertRaises(RuntimeError):
                        self.session.receive(response(index, value, status), self.now)
                    self.assertTrue(all(tx(c.args[0])[0] == 17 for c in self.io.send.call_args_list))
                    self.io.enable.assert_not_called()

    def test_high_current_cannot_start_on_a_moving_shaft(self):
        for mode in RUN_MODES:
            with self.subTest(mode=mode):
                self.negotiate(high_profile(mode), stop_at=0x7005)
                s = self.session
                s.receive(response(0x7005, RUN_MODES[mode]), self.now)
                s.tick(self.now)
                s.receive(response(INHIBIT, 0), self.now + .01)
                s.tick(self.now + .02)
                with self.assertRaisesRegex(RuntimeError, "shaft_moving"):
                    s.receive(feedback(0, 0x5000), self.now + .03)
                self.io.enable.assert_not_called()

    def test_legacy_board_ignoring_the_capability_read_cannot_start(self):
        for mode in ("speed", "torque", PLANNED_POSITION, "locked"):
            with self.subTest(mode=mode):
                self.negotiate(high_profile(mode), stop_at=0x708C)
                with self.assertRaisesRegex(RuntimeError, "high_firmware"):
                    self.session.tick(self.now + 2)
                self.io.enable.assert_not_called()
                self.assertTrue(all(tx(c.args[0])[0] == 17 for c in self.io.send.call_args_list))

    def step(self, *, settled=False, idle_state=2):
        """Drive one GUI callback and one immediate mock adapter response."""
        s = self.session
        before = self.io.send.call_count
        self.now += .016
        if s.tick(self.now):
            return True
        if self.io.send.call_count == before:
            return False
        kind, index, value = tx(self.io.send.call_args.args[0])
        elapsed = 0 if s.load_at is None else round((self.now - s.load_at) * 1000)
        if kind == 17:
            state = idle_state if s.load_at is None else 4 if elapsed < s.window_ms else 6
            values = {STATUS: state | min(elapsed, s.window_ms) << 16,
                      0x701B: 0 if settled else 900 / MOTOR_RPM_PER_RAD_S,
                      0x7047: 1 if settled else 0,
                      0x7063: 3 if settled and elapsed > 2500 else 1,
                      **dict.fromkeys(TEMPERATURES, 360)}
            s.receive(response(index, values.get(index, 0)), self.now)
        else:
            if s.profile.mode == "speed":
                self.assertEqual((kind, index, value), (18, HEARTBEAT, 0))
            else:
                self.assertLess(self.now - s.load_at, s.window_ms / 1000)
                run_mode = RUN_MODES[s.profile.mode]
                if run_mode == 0x44:
                    self.assertEqual(kind, 1)
                else:
                    index_by_mode = {0x43: 0x700A, 0x45: 0x7062, 0x46: 0x7006}
                    self.assertEqual((kind, index), (18, index_by_mode[run_mode]))
                if s.profile.mode == "locked":
                    self.assertEqual(value.to_bytes(4, "little"), struct.pack("<f", s.profile.target))
            s.receive(feedback(2), self.now)
        return False

    def test_full_one_and_five_second_windows_finish_on_drive_ack(self):
        for mode in ("speed", "speed_track", "torque", "torque_track", "position_track", "locked"):
            for duration in (1, 5):
                with self.subTest(mode=mode, duration=duration):
                    self.negotiate(high_profile(mode, duration=duration))
                    s = self.session
                    for _ in range(400):
                        if self.step():
                            break
                        if mode == "speed" and s.can_load(self.now):
                            self.assertTrue(s.load_once(self.now))
                    else:
                        self.fail("Missing end of window")
                    self.assertEqual(s.pulse["state"], 6)
                    self.assertEqual(s.pulse["elapsed_ms"], duration * 1000)
                    self.assertGreaterEqual(self.now - s.load_at, duration)
                    self.assertFalse(s.load_once(self.now))

    def test_motion_deadline_starts_with_first_command_and_waits_for_drive_done(self):
        self.negotiate(high_profile("torque", duration=1))
        s = self.session
        self.now += .047
        self.assertFalse(self.step())
        self.assertGreater(s.load_at - s.start_time, .06)
        while self.now - s.start_time < 1.02:
            self.assertFalse(self.step())
        self.assertLess(self.now - s.load_at, 1.0)
        self.assertNotEqual(s.pulse["state"], 6)
        for _ in range(25):
            if self.step():
                break
        else:
            self.fail("Drive DONE was not recognized")
        self.assertEqual(s.pulse["state"], 6)

    def test_position_budget_uses_idle_feedback_including_stabilization(self):
        p = high_profile(PLANNED_POSITION)
        self.assertEqual(p.planned_move_ms(.875), 500)  # Triangular move.
        self.assertEqual(p.planned_move_ms(-.5), 2000)  # 1.5 rad trapezoid.
        for hold_ms, accepted in ((2499, True), (2500, False), (2501, False)):
            self.negotiate(replace(p, duration=hold_ms / 1000), stop_at=0x7047)
            if accepted:
                self.assertTrue(self.session.receive(response(0x7047, -.5), self.now))
            else:
                with self.assertRaisesRegex(RuntimeError, "high_plan_time"):
                    self.session.receive(response(0x7047, -.5), self.now)
            self.io.enable.assert_not_called()
            self.assertNotIn((18, 0x7005), [tx(c.args[0])[:2] for c in self.io.send.call_args_list])
        self.negotiate(replace(p, high_current=False, peak_cap=1, duration=20), stop_at=0x7047,
                       ordinary=True)
        self.assertTrue(self.session.receive(response(0x7047, -.5), self.now))

    def test_hold_requires_position_completion_before_five_second_deadline(self):
        for mode in ("position", PLANNED_POSITION):
            with self.subTest(mode=mode):
                self.negotiate(high_profile(mode))
                for _ in range(260):
                    if self.step(settled=True):
                        break
                else:
                    self.fail("Expected normal hold completion")
                if mode == PLANNED_POSITION:
                    self.assertAlmostEqual(self.session.final_position, 1)
                self.negotiate(high_profile(mode))
                with self.assertRaisesRegex(RuntimeError, "high_position_timeout"):
                    for _ in range(330):
                        self.assertFalse(self.step())

    def test_stale_done_after_manual_trigger_cannot_close_a_new_speed_window(self):
        self.negotiate(high_profile("speed"))
        for _ in range(60):
            self.assertFalse(self.step())
        self.assertTrue(self.session.load_once(self.now))
        with self.assertRaises(RuntimeError):
            self.session.receive(response(STATUS, 6 | 2000 << 16), self.now + .01)
            self.session.tick(self.now + .02)

    def test_non_speed_modes_use_motion_as_heartbeat_and_stop_on_hot_ntc(self):
        for mode in RUN_MODES:
            if mode == "speed":
                continue
            with self.subTest(mode=mode):
                profile = high_profile(mode)
                if mode == "locked":
                    profile = replace(profile, target=-50)
                self.negotiate(profile)
                s = self.session
                self.assertFalse(s.can_load(self.now))
                self.io.send.reset_mock()
                for _ in range(60):
                    self.assertFalse(self.step())
                motions = [c for c in self.io.send.call_args_list if tx(c.args[0])[0] != 17]
                self.assertGreater(len(motions), 1)
                self.assertIsNotNone(s.load_at)
                self.assertFalse(s.load_once(self.now))
                with self.assertRaises(RuntimeError):
                    s.receive(response(0x7087, 1000), self.now)

    def test_speed_waits_for_manual_trigger_and_never_sends_motion_frames(self):
        self.negotiate(high_profile("speed"))
        s = self.session
        self.assertFalse(s.load_once(self.now))
        for state in (1, 2):
            for _ in range(64):
                self.assertFalse(self.step(idle_state=state))
            self.assertEqual(s.can_load(self.now), state == 2)
        self.assertTrue(s.load_once(self.now))
        self.assertFalse(s.load_once(self.now))
        self.assertEqual(tx(self.io.send.call_args.args[0]), (18, HEARTBEAT, TRIGGER))
        with self.assertRaises(RuntimeError):
            s.receive(response(0x7089, 1000), self.now)


class HighLimitPanelTests(unittest.TestCase):
    def setUp(self):
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        self.io = Mock(node_id=127, host_id=253, listen_only=False)
        self.panel = FawDynoPanel(root, lambda: "en", lambda: self.io, lambda: True, Mock(), Mock())
        self.addCleanup(self.panel.cancel)

    def test_max_button_confirmation_and_no_live_edits(self):
        panel = self.panel
        for mode in MODES:
            with self.subTest(mode=mode):
                self.io.reset_mock()
                panel.combo.current(MODES.index(mode))
                panel._select_mode()
                panel.fields["target"].set("900" if mode == "speed" else "1")
                panel.fields["duration"].set("2")
                panel.use_max_cap()
                self.assertEqual(float(panel.fields["cap"].get()), 50)
                self.assertFalse(panel.confirmed.get())
                panel.start()
                self.io.send.assert_not_called()
                panel.confirm.invoke()
                panel.fields["duration"].set("1.5")
                self.assertFalse(panel.confirmed.get())
                panel.confirm.invoke()
                panel.start()
                session = panel.session
                self.assertIsInstance(session, OverloadSession, panel.status.get())
                session.phase = "run"
                panel._enabled_state()
                self.assertTrue(panel.entries["target"].instate(["disabled"]))
                self.assertTrue(panel.apply_speed_button.instate(["disabled"]))
                panel.cancel()

    def test_invalid_cap_or_old_duration_cannot_enable_a_high_current_window(self):
        panel = self.panel
        panel.fields["target"].set("900")
        for cap, duration in (("50", "3600"), ("50.01", "1"), ("nan", "1")):
            panel.fields["cap"].set(cap)
            panel.fields["duration"].set(duration)
            panel.confirmed.set(True)
            panel.start()
            self.assertIsNone(panel.session)
            self.io.send.assert_not_called()
            self.io.enable.assert_not_called()

    def test_speed_si_round_trip_and_ordinary_speed_operation(self):
        panel = self.panel
        panel.fields["target"].set("-900")
        panel.fields["cap"].set("50")
        panel.fields["duration"].set("2")
        panel.fields["acceleration"].set("300")
        panel.set_units(CanUnits.SI)
        panel.confirm.invoke()
        panel.start()
        profile = panel.session.profile
        self.assertIsInstance(profile, SpeedOverloadProfile)
        self.assertEqual((profile.motor_rpm, profile.acceleration, profile.limit_arms), (-900, 300, 50))
        panel.cancel()
        panel.set_units(CanUnits.ENGINEERING)
        panel.fields["target"].set("900")
        panel.fields["cap"].set("22")
        panel.fields["duration"].set("3600")
        panel.start()
        self.assertNotIsInstance(panel.session, OverloadSession)
        self.assertIn((0x7005, 2, True), panel.session.checks)
        peak, = [value for index, value, _ in panel.session.checks if index == 0x7018]
        self.assertAlmostEqual(peak, 22 * math.sqrt(2))
        panel.cancel()
        panel.motor_combo.current(1)
        panel._select_motor()
        panel.use_max_cap()
        self.assertEqual(float(panel.fields["cap"].get()), RS04.speed_phase_rms)
