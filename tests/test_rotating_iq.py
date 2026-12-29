"""FAW 1.3.4 integration with a simulated CAN link, never a device."""
import csv
import io
import math
import struct
import tkinter as tk
import unittest
from dataclasses import replace
from unittest.mock import Mock

from easymotor.protocols.can_motor import CanFrame, make_id, split_id
from easymotor.features.faw_dyno import FawDynoPanel
from easymotor.services.faw_dyno import DynoSession, TestProfile, ROTATING_IQ, RS04, KINDS, MAX_IQ
from easymotor.services.performance import CAP, SIGNATURE, FIRST, LAST, PerformanceTrace, decode
from easymotor.services.speed_trace import IQ_PER_CODE


def profile(mode=ROTATING_IQ, **kw):
    return replace(TestProfile(mode, -1, 0, 1, 10, MAX_IQ, 1, 0, 0), **kw)


def reply(index, value, rejected=0):
    return CanFrame(make_id(17, 127 | rejected << 8, 253),
                    struct.pack("<H2x" + KINDS[index], index, value).ljust(8, b"\0"))


def pair(a, b):
    return a & 65535 | ((b & 65535) << 16)


WORDS = [5432, pair(-10, 10), pair(0, -21), pair(-8192, 16384), pair(300, -32768),
         pair(445, 2244), pair(65535, -32768), 5432]


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.io = Mock(node_id=127, host_id=253, listen_only=False)

    def start(self, p, calibrated=False):
        self.s = DynoSession(self.io, p, 0)
        self.s.instrument(48)
        self.now = 0
        self.regs = {0x7043: 7, 0x7032: int(calibrated), 0x7050: 0x30000023,
                     0x7030: .01, 0x7031: .02}
        self.negotiate()

    def negotiate(self):
        s = self.s
        for _ in range(40):
            if s.phase != "setup":
                return
            s.tick(self.now)
            if s.waiting:
                i, expected = s.waiting
                if s.setup_write:
                    self.now += .06
                    s.tick(self.now)
                self.assertTrue(s.receive(reply(i, self.regs.get(i, expected)), self.now + .01))
            self.now += .08
        self.fail("setup did not complete")

    def run_link(self, step, seconds=5, lose_data=False):
        s = self.s
        s.phase = "run"
        s.start_time = self.now
        motion = []
        sequence = 10
        biggest_gap = 0
        for n in range(int(seconds / step)):
            self.now += step
            s.last_feedback = self.now
            self.io.send.reset_mock()
            self.assertFalse(s.tick(self.now))
            if not self.io.send.called:
                continue
            frame = self.io.send.call_args.args[0]
            kind = split_id(frame.arbitration_id)[0]
            i = int.from_bytes(frame.data[:2], "little")
            if kind != 17:
                if motion:
                    biggest_gap = max(biggest_gap, self.now - motion[-1][0])
                motion.append((self.now, i, struct.unpack_from("<f", frame.data, 4)[0]))
                continue
            if i == FIRST:
                sequence += 1
            if lose_data and i == FIRST+2:
                continue
            if FIRST <= i <= LAST:
                value = sequence if i in (FIRST, LAST) else WORDS[i-FIRST]
            else:
                value = {CAP: SIGNATURE, 0x70B1: 0, 0x7050: 0x30000023,
                         0x7090: 0x50490101, 0x7091: pair(500, 200), 0x7096: pair(20, 4 | ((n & 8191) << 3)),
                         0x7043: 7, 0x701B: math.tau, 0x701A: .3}.get(i, 0)
            s.receive(reply(i, value), self.now + step/2)
            if s.profile.mode == ROTATING_IQ and s.allow_iq(self.now) and not s.iq_requested:
                s.request_iq(self.now, s.profile.target)
        self.assertLess(biggest_gap, .15)
        return motion

    def test_rotating_iq_wire_start_at_zero_no_automatic_load(self):
        self.start(profile(iq_slew=1.2))
        writes = [f.args[0].data for f in self.io.send.call_args_list if split_id(f.args[0].arbitration_id)[0] == 18]
        self.assertEqual([int.from_bytes(data[:2], "little") for data in writes], [0x7099, 0x7018, 0x7005])
        self.assertEqual(writes[-1][4], 0x48)
        with self.assertRaises(ValueError):
            self.s.request_iq(self.now, 1)
        motion = self.run_link(.016)
        self.assertTrue(all(i == 0x7098 for _, i, _ in motion))
        self.assertEqual(motion[0][2], 0)
        self.assertEqual(motion[-1][2], -1)
        self.assertGreater(self.s.performance.count, 2)
        self.assertEqual(self.s.kt, (.17, .17))
        self.assertFalse(self.s.allow_iq(self.now + .5))
        self.s.request_iq(self.now, 0)
        self.assertFalse(self.s.iq_requested)

    def test_rejections(self):
        for kw in [dict(iq_slew=.09), dict(iq_slew=51), dict(target=math.nan), dict(target=.02),
                   dict(motor=RS04), dict(peak_cap=MAX_IQ+.01), dict(high_current=True),
                   dict(target=7, peak_cap=3)]:
            with self.assertRaises(ValueError):
                profile(**kw).validate()
        s = DynoSession(self.io, profile(), 0)
        s.waiting = (0x709A, 0)
        s.setup_read_sent = True
        with self.assertRaisesRegex(RuntimeError, "iq_firmware"):
            s.receive(reply(0x709A, 0), 0)
        self.io.enable.assert_not_called()

    def test_review_precedes_enable_and_rechecks_coefficients(self):
        for cal in (False, True):
            self.start(profile("torque"), cal)
            self.assertEqual(self.s.phase, "review")
            self.io.enable.assert_not_called()
            self.assertAlmostEqual(self.s.torque_iq(-1), -IQ_PER_CODE/.02 if cal else -math.sqrt(2)/.17, places=5)
            self.s.reviewed = True
            self.s.tick(self.now)
            self.negotiate()
            self.assertEqual(self.s.phase, "pre_enable")
        self.start(profile("torque"), True)
        self.s.reviewed = True
        self.s.tick(self.now)
        self.regs[0x7030] = .03
        with self.assertRaises(RuntimeError):
            self.negotiate()
        self.io.enable.assert_not_called()

    def test_slow_link_and_missing_snapshot_do_not_disable_required_reads(self):
        self.start(profile())
        self.run_link(.02, lose_data=True)
        self.assertEqual(self.s.performance.count, 0)
        self.assertGreater(self.s.performance.discarded, 1)
        self.s.last_param[0x701A] = self.now - 1
        with self.assertRaisesRegex(RuntimeError, "701A"):
            self.s.tick(self.now)

    def test_speed_profile_has_snapshot_bandwidth(self):
        self.start(profile("speed"))
        self.run_link(.016)
        self.assertGreater(self.s.performance.count, 0)
        self.assertGreater(self.s.speed_trace.stats["samples"], 0)

    def test_20ms_link_includes_all_channels(self):
        self.start(profile())
        self.run_link(.02)
        self.assertGreater(self.s.performance.count, 0)
        self.assertTrue(all(self.s.poll_stats[i].responses for i in self.s.optional_telemetry))

    def test_legacy_firmware_keeps_normal_modes_and_disables_snapshot(self):
        p = PerformanceTrace()
        self.assertEqual(p.due(0), CAP)
        p.sent(CAP, 0)
        self.assertTrue(p.receive(CAP, 0, True, .02))
        self.assertIsNone(p.due(.5))
        self.assertEqual(p.sample(.5, 0), {"status": "old"})


class Samples(unittest.TestCase):
    def test_scaling_and_unavailable_signals(self):
        v = decode(WORDS, 48)
        self.assertAlmostEqual(v["id_A"], -.40134)
        self.assertAlmostEqual(v["iq_ref_A"], -.842814)
        self.assertEqual((v["angle_deg"], v["ud_V"], v["uq_V"]), (45, -12, 24))
        self.assertEqual(v["bus_source"], "manual")
        self.assertIsNone(v["ntc_v_C"])
        self.assertEqual(v["winding_adc"], 2244)
        self.assertIsNone(v["winding_C"])
        self.assertIsNone(decode(WORDS, None)["uq_V"])
        self.assertIsNone(decode([5432, 0, *WORDS[2:]], None)["angle_deg"])

    def test_snapshot_sequence_and_expiry(self):
        p = PerformanceTrace()
        for n, word in enumerate([SIGNATURE, *WORDS[:-1], 8, *WORDS]):
            t = n * .03
            idx = p.due(t)
            p.sent(idx, t)
            self.assertFalse(p.receive(idx+1, word, False, t))
            self.assertTrue(p.receive(idx, word, False, t))
        self.assertEqual((p.discarded, p.count), (1, 1))
        self.assertEqual(p.sample(1, 0)["status"], "valid")
        self.assertEqual(p.sample(3, 0), {"status": "stale"})

    def test_panel_and_csv(self):
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        panel = FawDynoPanel(root, lambda: "zh_CN", Mock(), lambda: True, Mock(), Mock())
        panel.combo.current(panel._available_modes().index(ROTATING_IQ))
        panel._select_mode()
        self.assertEqual(panel._max_cap(), 22)
        self.assertEqual(panel._target_unit(panel.mode), "Apeak")
        self.assertTrue(panel.entries["iq_slew"].grid_info())
        session = DynoSession(Mock(node_id=127, host_id=253), profile(), 0)
        session.instrument(48)
        session.start_time = session.performance.latest_at = 0.
        session.performance.latest = decode(WORDS, 48)
        session.velocity = 900
        panel.performance.begin()
        rows = []
        for t in (.1, .2):
            sample = panel._performance_sample(session, t, (1,2,3), 2.)
            rows.append((t, ROTATING_IQ, -1, 900, -.9, 2., 1., 1, 2, 3, 27, *sample))
        stream = io.StringIO()
        panel._write_samples(csv.writer(stream), rows)
        a, b = csv.DictReader(io.StringIO(stream.getvalue()))
        self.assertEqual(a["target_Apeak"], "-1")
        self.assertEqual(float(a["perf_output_rpm"]), 50)
        self.assertEqual(float(a["perf_uq_V"]), 24)
        self.assertEqual(b["perf_status"], "held")
        self.assertEqual(b["perf_uq_V"], "")
        self.assertNotIn(None, a)
