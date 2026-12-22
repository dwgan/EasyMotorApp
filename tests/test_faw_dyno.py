import math
import struct
import tkinter as tk
import unittest
from unittest.mock import Mock

from easymotor.features.faw_dyno import FawDynoPanel
from easymotor.protocols.can_motor import CanFrame, make_id, split_id
from easymotor.services.faw_dyno import DynoSession, KINDS, MAX_IQ, MODES, PLANNED_POSITION, POSITION_STATE, TestProfile, MOTOR_RPM_PER_RAD_S


def profile(mode="speed", **changes):
    values = dict(target=1, second=2, period=1, duration=2, peak_cap=22 if mode == "locked" else MAX_IQ,
                  acceleration=300, kp=1, kd=0)
    return TestProfile(mode=mode, **(values | changes))


class DynoTests(unittest.TestCase):
    def setUp(self):
        self.io = Mock(node_id=21, host_id=253)

    def reply(self, index, value, node=21, status=0):
        data = struct.pack("<H2x" + KINDS[index], index, value).ljust(8, b"\x00")
        return CanFrame(make_id(17, node + status * 256, 253), data)

    def feedback(self, mode=2):
        return CanFrame(make_id(2, 21 + (mode << 14), 253), bytes.fromhex("8000800080000000"))

    def test_faw_torque_rejects_moving_start_only(self):
        for raw in (0xad38, 0x52c7):
            session = DynoSession(self.io, profile("torque"), 0)
            session.phase = "pre_enable"
            session.send_after = 0.04
            data = struct.pack(">HHHH", 0x8000, raw, 0x8000, 0)
            with self.assertRaisesRegex(RuntimeError, "shaft_moving"):
                session.receive(CanFrame(make_id(2, 21, 253), data), 0.02)
            self.assertIsNone(session.enable_at)
            session.phase = "run"
            session.receive(CanFrame(make_id(2, 21 + (2 << 14), 253), data), 1)

    def begin(self, mode):
        now = -1.4
        session = DynoSession(self.io, profile(mode), now)
        for index, value, write in list(session.checks):
            session.tick(now)
            if write:
                self.assertFalse(session.receive(self.reply(index, value), now + .01))
                session.tick(now + .05)
            self.assertEqual(session.waiting, (index, value))
            response = value if value is not None else (0 if index == 0x7047 else 7)
            self.assertTrue(session.receive(self.reply(index, response), now + .06))
            now += .08
        self.io.enable.assert_not_called()
        session.tick(-0.02)
        self.io.enable.assert_not_called()
        session.receive(self.feedback(mode=0), 0.01)
        session.tick(0.03)
        self.io.enable.assert_called()
        self.assertIsNone(session.target)
        session.receive(self.feedback(), 0.04)
        session.tick(0.05)
        return session

    def test_lost_setup_read_retries_without_rewriting_or_enabling(self):
        session = DynoSession(self.io, profile(), 0)
        session.checks.clear()
        session.checks.append((0x7018, 10, True))
        for now in (0, .02, .05, .15, .31):
            session.tick(now)
        kinds = [split_id(c.args[0].arbitration_id)[0] for c in self.io.send.call_args_list]
        self.assertEqual(kinds, [18, 17, 17])
        self.io.enable.assert_not_called()
        self.assertTrue(session.receive(self.reply(0x7018, 10), .32))
        session.tick(.33)
        self.io.enable.assert_not_called()
        session.receive(self.feedback(mode=0), .35)
        session.tick(.38)
        self.io.enable.assert_called_once()

    def test_mode_write_retry_and_single_enable(self):
        session = DynoSession(self.io, profile(PLANNED_POSITION), 0)
        session.checks.clear()
        session.checks.append((0x7005, 0x40, True))
        session.tick(0)
        session.tick(.05)
        session.receive(self.reply(0x7005, 0), .06)
        session.tick(.08)
        self.io.query_status.assert_called_once()
        session.receive(self.feedback(mode=0), .09)
        session.tick(.13)
        self.assertEqual(self.io.send.call_args.args[0].data[4], 0x40)
        session.tick(.18)
        session.receive(self.reply(0x7005, 0x40), .19)
        session.tick(.21)
        self.io.set_active_report.assert_called_once_with(True)
        self.io.enable.assert_not_called()
        session.receive(self.feedback(mode=0), .22)
        session.tick(.23)
        self.io.enable.assert_not_called()
        session.tick(.26)
        session.tick(.50)
        session.receive(self.feedback(mode=0), 1.24)
        with self.assertRaisesRegex(RuntimeError, "enable_idle"):
            session.tick(1.27)
        self.io.enable.assert_called_once()
        self.assertEqual(session.setup_events[-1]["retries"], 1)

    def test_retry_limit_and_missing_idle_block_enable(self):
        session = DynoSession(self.io, profile(), 0)
        session.checks.clear()
        session.checks.append((0x7005, 2, True))
        session.tick(0)
        for attempt in range(3):
            now = attempt * .2
            session.tick(now + .05)
            session.receive(self.reply(0x7005, 0), now + .06)
            session.tick(now + .08)
            session.receive(self.feedback(mode=0), now + .09)
            session.tick(now + .14)
        session.tick(.61)
        with self.assertRaisesRegex(RuntimeError, "setup_mismatch"):
            session.receive(self.reply(0x7005, 0), .62)
        self.assertEqual(session.write_retries, 3)
        session = DynoSession(self.io, profile(), 0)
        session.checks.clear()
        session.tick(0)
        with self.assertRaisesRegex(RuntimeError, "idle_unconfirmed"):
            session.tick(1.01)
        self.io.enable.assert_not_called()

    def test_enable_without_reply_only_polls_status(self):
        session = DynoSession(self.io, profile(), 0)
        session.checks.clear()
        session.tick(0)
        session.receive(self.feedback(mode=0), .01)
        session.tick(.05)
        session.tick(.3)
        self.io.query_status.assert_called_once()
        with self.assertRaisesRegex(RuntimeError, "enable_no_feedback"):
            session.tick(1.06)
        self.io.enable.assert_called_once()

    def test_non_idle_before_enable_cancels_handshake(self):
        session = DynoSession(self.io, profile(), 0)
        session.checks.clear()
        session.tick(0)
        with self.assertRaisesRegex(RuntimeError, "left IDLE"):
            session.receive(self.feedback(), .01)
        self.io.enable.assert_not_called()

    def test_missing_reject_counter_preempts_optional_reads(self):
        session = self.begin("speed")
        now = 1.0
        for index in (0x7043, 0x701A, 0x701B, 0x7047):
            session.last_param[index] = now
            session.poll_sent[index] = now - .2
        session.last_param[0x7043] = now - .55
        self.assertEqual(session._next_poll(now), 0x7043)

    def test_expired_short_trial_requires_a_confirmed_command(self):
        for sent in (None, .04):
            session = DynoSession(self.io, profile(duration=.05), 0)
            session.phase = "run"
            session.start_time = session.last_feedback = 0
            session.last_send = sent
            with self.assertRaisesRegex(RuntimeError, "before motion could be confirmed"):
                session.tick(.06)
            self.io.send.assert_not_called()

    def test_iq_retries_before_watchdog_and_late_response_recovers(self):
        session = self.begin("speed")
        now = session.start_time
        for index in session.required_telemetry:
            session.poll_sent[index] = now
            session.last_param[index] = now
        stats = session.poll_stats[0x701A]
        stats.sent(now)
        for elapsed in (0.1, 0.3):
            self.assertEqual(session._next_poll(now + elapsed), 0x701A)
            stats.sent(now + elapsed)
            session.poll_sent[0x701A] = now + elapsed
        self.assertIn(0x701A, session.delayed(now + 0.51))
        session.receive(self.reply(0x701A, 0.6), now + 0.52)
        self.assertNotIn(0x701A, session.delayed(now + 0.53))
        self.assertEqual((stats.retries, stats.recovered, stats.max_wait_ms), (2, 1, 520))

    def test_paced_run_survives_lost_reads_without_hiding_required_timeouts(self):
        for lost_position in (False, True):
            with self.subTest(lost_position=lost_position):
                self.io.reset_mock()
                session = self.begin("speed")
                session.profile = profile(duration=10)
                self.io.send.reset_mock()
                motion_times = [session.last_send]
                reads = []
                missing_first_velocity = True
                # A narrow adapter accepts one outgoing frame per GUI tick.
                # Drop one required reply, and every optional W RMS reply.
                for n in range(1, 505):
                    now = 0.05 + n * .02
                    if session.tick(now):
                        self.assertGreaterEqual(now - session.start_time, 10)
                        break
                    self.assertLessEqual(self.io.send.call_count, 1)
                    if self.io.send.called:
                        frame = self.io.send.call_args.args[0]
                        kind = split_id(frame.arbitration_id)[0]
                        index = int.from_bytes(frame.data[:2], "little")
                        if kind == 18:
                            self.assertEqual(index, 0x700A)
                            self.assertLess(now - motion_times[-1], 0.18)
                            motion_times.append(now)
                            session.receive(self.feedback(), now)
                        else:
                            self.assertEqual(kind, 17)
                            reads.append(index)
                            if index == 0x701B and missing_first_velocity:
                                missing_first_velocity = False
                            elif index != 0x7046 and not (lost_position and index == 0x7047):
                                session.receive(self.reply(index, 7 if index == 0x7043 else 1), now)
                        self.io.send.reset_mock()
                else:
                    self.fail("Session did not finish or report the missing register")
                self.assertEqual(reads[0], 0x7043)
                self.assertGreater(len(motion_times), 4)
                self.assertIn(0x7046, reads)
                self.assertGreater(reads.count(0x7047), 1)
                if lost_position:
                    self.assertIsNone(session.position)

    def test_position_timeout_and_other_required_feedback_remain_strict(self):
        for mode, missing_indices in (
            ("speed", (0x7043, 0x701A, 0x701B)),
            ("speed_track", (0x701B,)),
            ("position", (0x7047,)),
            ("position_track", (0x7047,)),
        ):
            for missing in missing_indices:
                with self.subTest(mode=mode, missing=missing):
                    self.io.reset_mock()
                    session = self.begin(mode)
                    now = session.start_time + 0.81
                    session.last_feedback = session.last_send = now
                    session.last_param.update((index, now) for index in session.required_telemetry if index != missing)
                    with self.assertRaisesRegex(RuntimeError, f"timed out .*0x{missing:04X}"):
                        session.tick(now)

    def test_speed_position_can_expire_be_rejected_and_recover(self):
        session = self.begin("speed_track")
        session.receive(self.reply(0x7047, 20), 0.1)
        self.assertEqual(session.position, 20)
        now = 0.91
        session.last_feedback = session.last_send = now
        session.last_param.update((index, now) for index in session.required_telemetry)
        self.assertFalse(session.tick(now))
        self.assertIsNone(session.position)
        for reply in (self.reply(0x7047, 0, status=1), self.reply(0x7047, math.nan)):
            self.assertTrue(session.receive(reply, now))
            self.assertIsNone(session.position)
        self.assertTrue(session.receive(self.reply(0x7047, 21), now))
        self.assertEqual(session.position, 21)

    def test_incompatible_firmware_and_wrong_node_cannot_arm(self):
        session = DynoSession(self.io, profile(), 1)
        session.tick(1)
        self.assertEqual(split_id(self.io.send.call_args.args[0].arbitration_id), (17, 253, 21))
        self.assertFalse(session.receive(self.reply(0x7040, 0x46415701, node=22), 1))
        with self.assertRaisesRegex(RuntimeError, "Matching dynamometer firmware"):
            session.receive(self.reply(0x7040, 0), 1)
        self.io.enable.assert_not_called()
        self.assertEqual(self.io.send.call_count, 1)

    def test_all_modes_negotiate_before_motion(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                self.io.reset_mock()
                session = self.begin(mode)
                frames = [c.args[0] for c in self.io.send.call_args_list]
                types = [split_id(f.arbitration_id)[0] for f in frames]
                self.assertNotIn(6, types)
                writes = {int.from_bytes(f.data[:2], "little") for f in frames if split_id(f.arbitration_id)[0] == 18}
                reads = {int.from_bytes(f.data[:2], "little") for f in frames if split_id(f.arbitration_id)[0] == 17}
                self.assertIn(0x7018, writes)
                if mode == "locked":
                    self.assertTrue({0x7041, 0x7006} <= writes)
                    self.assertIn(0x7033, reads)
                elif mode.startswith("speed"):
                    self.assertTrue({0x7042, 0x700A} <= writes)
                elif mode == PLANNED_POSITION:
                    self.assertTrue({0x7060, 0x7061, 0x7062, 0x7064} <= writes)
                    self.assertIn(0x7029, reads)
                    self.assertNotIn(1, types)
                    session.receive(self.reply(POSITION_STATE, 2), 2.0)
                else:
                    self.assertIn(1, types)
                    self.assertIn(0x7029 if mode in ("position", "position_track") else 0x7032, reads)
                for index, value in ((0x7043, 7), (0x701A, 0.0), (0x701B, 0.0), (0x7047, 0.0)):
                    session.receive(self.reply(index, value), 2.0)
                session.last_send = session.last_feedback = 2.0
                self.assertEqual(session.tick(2.05), mode not in ("position", PLANNED_POSITION))

    def test_signed_calibrated_torque_and_uncalibrated_rejection(self):
        session = self.begin("torque_track")
        for target in (-5.0, 5.0):
            session.profile = profile("torque", target=target)
            session.tick(session.last_send + 0.11)
            frames = [call.args[0] for call in self.io.send.call_args_list]
            frame = [frame for frame in frames if split_id(frame.arbitration_id)[0] == 1][-1]
            torque = split_id(frame.arbitration_id)[1] * 240 / 65535 - 120
            self.assertAlmostEqual(torque, target, places=2)
        self.io.reset_mock()
        session = DynoSession(self.io, profile("torque"), 0)
        for index, expected, _ in list(session.checks):
            session.tick(0)
            if index == 0x7032:
                session.receive(self.reply(index, 0), 0)
                session.tick(0)
                with self.assertRaisesRegex(RuntimeError, "Kt"):
                    session.receive(self.reply(0x7050, 0), 0)
                break
            session.receive(self.reply(index, expected or 0), 0)
        self.io.enable.assert_not_called()
        self.assertTrue(all(split_id(c.args[0].arbitration_id)[0] == 17
                            for c in self.io.send.call_args_list))

    def test_planned_position_finishes_from_firmware_and_keeps_position_watchdog(self):
        session = self.begin(PLANNED_POSITION)
        for index, value in ((0x7043, 7), (0x701A, 0), (0x701B, 0), (0x7047, 1), (POSITION_STATE, 2)):
            session.receive(self.reply(index, value), 4.0)
        session.last_feedback = session.last_send = 4.0
        self.assertFalse(session.tick(4.01))
        session.receive(self.reply(POSITION_STATE, 3), 4.02)
        self.assertFalse(session.tick(4.03))
        frame = self.io.send.call_args.args[0]
        self.assertEqual(split_id(frame.arbitration_id)[0], 17)
        self.assertEqual(int.from_bytes(frame.data[:2], "little"), 0x7047)
        self.assertIsNone(session.final_position)
        session.receive(self.reply(0x7047, 1.001), 4.035)
        self.assertTrue(session.tick(4.04))
        self.assertAlmostEqual(session.final_position, 1.001, places=6)

        session.last_param[0x7047] = 3.0
        with self.assertRaisesRegex(RuntimeError, "0x7047"):
            session.tick(4.04)

    def test_precision_verdict_requires_hold_statistics_and_final_read(self):
        session = self.begin(PLANNED_POSITION)
        session.receive(self.reply(POSITION_STATE, 3), .1)
        session.final_position = session.profile.target + math.radians(.004)
        self.assertEqual(session.precision_result()["verdict"], "precision_unverified")
        session.final_position = session.profile.target + math.radians(.2551)
        self.assertEqual(session.precision_result()["verdict"], "precision_fail")
        session.hold_stats = {"peak_abs_rad": math.radians(.009)}
        self.assertEqual(session.precision_result()["verdict"], "precision_fail")

    def test_final_read_timeout_cannot_use_the_last_poll(self):
        session = self.begin(PLANNED_POSITION)
        for index, value in ((0x7043, 7), (0x7047, 1), (POSITION_STATE, 3)):
            session.receive(self.reply(index, value), 0.06)
        self.assertFalse(session.tick(0.07))
        self.assertFalse(session.tick(0.13))
        with self.assertRaisesRegex(RuntimeError, "final_unconfirmed"):
            session.tick(0.23)
        self.assertIsNone(session.final_position)

    def test_planned_position_rejects_unmatched_firmware_and_excess_travel(self):
        session = DynoSession(self.io, profile(PLANNED_POSITION), 0)
        session.waiting = (0x7060, 0.1)
        session.setup_read_sent = True
        with self.assertRaisesRegex(RuntimeError, "position firmware required"):
            session.receive(self.reply(0x7060, 0, status=1), 0.1)
        session.waiting = (0x7047, None)
        with self.assertRaisesRegex(RuntimeError, "position_travel_limit"):
            session.receive(self.reply(0x7047, -63), 0.1)
        session.receive(self.reply(0x7047, -1), 0.1)
        self.assertEqual(session.checks[0], (0x7065, 10 * math.tau, False))
        session.waiting = (0x7065, 10 * math.tau)
        with self.assertRaisesRegex(RuntimeError, "position_firmware"):
            session.receive(self.reply(0x7065, 0, status=1), 0.2)
        self.io.enable.assert_not_called()

    def test_fixed_position_uses_joint_zero_and_mit_gains(self):
        p = profile("position", target=-1.25, kp=2, kd=0.5)
        p.validate()
        self.assertEqual(p.setpoint(1.25), -1.25)
        from easymotor.protocols.can_motor import MitCommand, build_mit_control
        self.assertEqual(p.motion_frame(p.target, 21, 253),
                         build_mit_control(MitCommand(position_rad=-1.25, kp=2, kd=0.5), 21))
        with self.assertRaises(ValueError):
            profile("position", kp=0).validate()

    def test_feedback_full_speed_rms_stale_and_reject(self):
        session = self.begin("speed")
        session.receive(self.reply(0x701B, 3000 / MOTOR_RPM_PER_RAD_S), 0.1)
        self.assertAlmostEqual(session.velocity, 3000, places=3)
        # Type 2 wraps outside ±4π; keep the continuous position readback.
        session.receive(self.reply(0x7047, 20), 0.1)
        session.receive(self.feedback(), 0.12)
        self.assertEqual(session.position, 20)
        self.assertEqual(session.rms(0.1), (None, None, None))
        session.receive(self.reply(0x7044, 15), 0.1)
        session.receive(self.reply(0x7045, 0, status=1), 0.1)
        self.assertEqual(session.rms(0.1), (15, None, None))
        self.assertEqual(session.rms(1), (None, None, None))
        with self.assertRaisesRegex(RuntimeError, "rejected"):
            session.receive(self.reply(0x7043, 8), 0.2)
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            session.tick(0.5)

    def test_missing_parameter_and_state_or_cap_mismatch(self):
        session = DynoSession(self.io, profile(), 0)
        session.tick(0.0)
        with self.assertRaisesRegex(RuntimeError, "7040"):
            session.tick(2)
        with self.assertRaisesRegex(RuntimeError, "left IDLE"):
            session.receive(self.feedback(), 0)
        session.waiting = (0x7018, 10)
        with self.assertRaisesRegex(RuntimeError, "Readback mismatch"):
            session.receive(self.reply(0x7018, 11), 0)

    def test_hold_requires_continuous_settled_feedback(self):
        session = self.begin("position")
        for now, angle, finished in ((1, 0, False), (2, 1, False), (2.4, 1, False),
                                     (3, 0, False), (4, 1, False), (4.4, 1, False),
                                     (6.3, 1, False), (6.5, 1, True)):
            for index, value in ((0x7043, 7), (0x701A, 0), (0x701B, 0), (0x7047, angle)):
                session.receive(self.reply(index, value), now)
            session.last_send = session.last_feedback = now
            self.assertEqual(session.tick(now), finished)

    def test_rs04_identity_speed_units_and_limits(self):
        from easymotor.services.faw_dyno import RS04
        p = profile("speed", motor=RS04, target=90, peak_cap=0.9, acceleration=10)
        session = DynoSession(self.io, p, 0)
        session.tick(0)
        with self.assertRaisesRegex(RuntimeError, "firmware required"):
            session.receive(self.reply(0x7040, 0x46415701), 0.01)
        self.io.enable.assert_not_called()
        session.receive(self.reply(0x7040, RS04.protocol_id), 0.02)
        frame = p.motion_frame(90, 21, 253)
        output_speed = struct.unpack_from("<f", frame.data, 4)[0]
        self.assertAlmostEqual(output_speed, math.tau / 6, places=6)
        session.phase = "run"
        session.receive(self.reply(0x701B, output_speed), 1)
        self.assertAlmostEqual(session.velocity, 90, places=4)
        with self.assertRaises(ValueError):
            profile("speed", motor=RS04, target=101, peak_cap=0.9, acceleration=10).validate()

    def test_axis_scaling_trajectory_and_validation(self):
        p = profile("speed_track", target=0, second=3000, period=2)
        p.validate()
        for t, value in [(0, 0), (0.5, 1500), (1, 3000), (2, 0)]:
            self.assertEqual(p.setpoint(t), value)
        frame = p.motion_frame(3000, 21, 253)
        self.assertAlmostEqual(struct.unpack_from("<f", frame.data, 4)[0], 3000 / MOTOR_RPM_PER_RAD_S, places=5)
        profile("locked", peak_cap=22, target=-22).validate()
        for invalid in (profile("locked", peak_cap=22.01), profile("locked", target=22.01),
                        profile("locked", duration=5.01), profile(target=3001),
                        profile("position_track", second=13), profile(target=math.nan),
                        profile("locked", peak_cap=2, target=2.1), profile("torque", peak_cap=MAX_IQ + 0.01)):
            with self.assertRaises(ValueError):
                invalid.validate()

    def test_panel_no_motion_without_idle_and_mode_units(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        self.addCleanup(root.destroy)
        panel = FawDynoPanel(root, lambda: "en", lambda: self.io, lambda: False, Mock(), Mock())
        panel.combo.current(MODES.index("locked"))
        panel._select_mode()
        self.assertIn("peak", panel.labels["cap"].cget("text"))
        panel.start()
        self.assertIsNone(panel.session)
        self.io.send.assert_not_called()
