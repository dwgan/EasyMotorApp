import csv
import io
import math
import struct
import tkinter as tk
import unittest
from unittest.mock import Mock

from easymotor.can_units import CanUnits
from easymotor.features.faw_dyno import FawDynoPanel, CSV_HEADER, PULSE_CSV
from easymotor.protocols.can_motor import CanFrame, make_id, split_id
from easymotor.services.faw_dyno import DynoSession, KINDS, RS04, TestProfile
from easymotor.services.faw_overload import (
    HEARTBEAT, STATUS, TEMPERATURES, OverloadSession, SpeedOverloadProfile,
)
from easymotor.services.speed_pi import CAPABILITY, SIGNATURE, ACTIVE
from easymotor.services.speed_trace import PI_PAIR, PI_OUTPUT, PI_STATUS, PI_READS, SpeedTrace


def pair(lo, hi):
    return (lo & 65535) | ((hi & 65535) << 16)


def response(index, value, status=0):
    data = struct.pack("<H2x" + KINDS[index], index, value).ljust(8, b"\0")
    return CanFrame(make_id(17, 127 | (status << 8), 253), data)


def readings(sequence):
    return {CAPABILITY: SIGNATURE, ACTIVE: pair(714, 470), PI_PAIR: pair(-27, 12),
            PI_OUTPUT: pair(-25, -32), PI_STATUS: pair(-137, sequence << 3 | 7)}


class SpeedTraceTests(unittest.TestCase):
    def setUp(self):
        self.transport = Mock(node_id=127, host_id=253, listen_only=False)
        self.session = DynoSession(self.transport, TestProfile("speed", 100, 0, 1, 25, 10, 300, 0, 0), 0)
        self.session.phase = "run"
        self.session.start_time = 0
        self.trace = self.session.speed_trace

    def poll(self, index, now, seq=1, reject=0):
        self.assertEqual(self.trace.due(now), index)
        self.session._send_poll(index, now)
        self.assertTrue(self.session.receive(response(index, readings(seq)[index], reject), now + .01))

    def test_signed_terms_sequence_and_timeout(self):
        for i, index in enumerate(PI_READS):
            self.poll(index, i / 10, 8191)
        sample = self.trace.latest
        self.assertEqual((sample.sequence, sample.elapsed, sample.error_rpm), (8191, .2, -13.7))
        self.assertEqual((sample.p, sample.i, sample.ff, sample.command),
                         (-1.083618, .481608, -1.00335, -1.284288))
        self.assertEqual((sample.held, sample.saturated), (1, 1))
        self.assertEqual(self.trace.stats["kp_Apeak_per_rpm"], .0714)
        self.assertEqual(self.trace.stats["ki_Apeak_per_rpm_s"], .047)
        self.assertEqual(self.trace.stats["error_min_rpm"], -13.7)
        self.assertEqual(self.trace.stats["error_max_rpm"], -13.7)
        self.assertEqual(self.trace.stats["peak_to_peak_error_rpm"], 0.0)
        self.poll(PI_PAIR, .5)
        self.session._send_poll(PI_OUTPUT, .6)
        self.assertFalse(self.session.receive(response(PI_STATUS, readings(0)[PI_STATUS]), .65))
        self.assertFalse(self.session.receive(response(PI_OUTPUT, 0), 1.0))
        self.assertIsNone(self.trace.latest)
        self.poll(PI_PAIR, 1.1)
        self.poll(PI_OUTPUT, 1.2, reject=1)
        self.assertEqual(self.trace.due(1.4), PI_PAIR)
        self.poll(PI_PAIR, 1.5)
        self.assertEqual(self.trace.due(3.5), PI_PAIR)
        self.assertIsNone(self.trace.latest)
        for n, seq in enumerate((8191, 0)):
            for i, index in enumerate((PI_PAIR, PI_OUTPUT, PI_STATUS)):
                self.poll(index, 4 + n + i / 10, seq)
            self.assertEqual(self.trace.latest is None, seq == 8191)
        self.assertEqual(self.trace.stats["samples"], 2)

    def test_old_firmware_and_other_profiles(self):
        for status, value in ((1, SIGNATURE), (0, 0), (0, None)):
            trace = SpeedTrace()
            trace.sent(0)
            if value is not None:
                trace.receive(CAPABILITY, response(CAPABILITY, value).data, status, .01, 0)
            self.assertIsNone(trace.due(1))
            self.assertFalse(trace.supported)
        for profile in (TestProfile("speed", 5, 0, 1, 1, .5, 10, 0, 0, RS04),
                        TestProfile("torque", 1, 0, 1, 1, 2, 300, 0, 0)):
            session = DynoSession(self.transport, profile, 0)
            self.assertIsNone(session.speed_trace)
            self.assertFalse(set(session.poll_stats).intersection(PI_READS))

    def test_diagnostics_use_only_available_read_slots(self):
        for mode, dt in (("speed", .016), ("speed_track", .031), ("supervised", .016), ("short_track", .016)):
            with self.subTest(mode=mode):
                if mode == "supervised":
                    session = OverloadSession(self.transport, SpeedOverloadProfile(100, 25, 5, 300), 0)
                elif mode == "short_track":
                    profile = TestProfile("speed_track", 100, 200, 1, 5, 40, 300, 0, 0, high_current=True)
                    session = OverloadSession(self.transport, profile, 0)
                else:
                    session = DynoSession(self.transport, TestProfile(mode, 100, 200, 1, 20, 10, 300, 0, 0), 0)
                session.phase = "run"
                session.start_time = session.rejected = 0
                last_motion = 0
                duration = 4.95 if mode == "short_track" else 12
                for n in range(1, int(duration / dt)):
                    now = n * dt
                    self.transport.send.reset_mock()
                    session.last_feedback = now
                    session.tick(now)
                    self.assertLessEqual(self.transport.send.call_count, 1)
                    self.assertFalse(session.delayed(now, 0.55 if mode == "supervised" else 0.35))
                    if not self.transport.send.called:
                        continue
                    frame = self.transport.send.call_args.args[0]
                    kind = split_id(frame.arbitration_id)[0]
                    index = int.from_bytes(frame.data[:2], "little")
                    if kind == 18:
                        self.assertEqual(index, HEARTBEAT if mode == "supervised" else 0x700A)
                        self.assertLess(now - last_motion, .1)
                        last_motion = now
                    else:
                        self.assertEqual(kind, 17)
                        values = {**readings(n), **dict.fromkeys(TEMPERATURES, 380),
                                  STATUS: 2 if mode == "supervised" else 4 | round(now * 1000) << 16}
                        session.receive(response(index, values.get(index, 0)), now)
                self.assertGreater(session.speed_trace.stats["samples"], 0)
                self.assertTrue(all(i in session.poll_sent for i in session.optional_telemetry))

    def test_ui_and_csv_do_not_replay_a_snapshot(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        self.addCleanup(root.destroy)
        panel = FawDynoPanel(root, lambda: "zh_CN", Mock(), Mock(), Mock(), Mock())
        panel.session = self.session
        for i, index in enumerate(PI_READS):
            self.poll(index, i / 10)
        sample = panel._speed_sample(self.session, .5)
        self.assertIn("积分冻结 是", panel.pi_text.get())
        empty = panel._speed_sample(self.session, .6)
        self.assertTrue(all(v is None for v in empty))
        panel.units = CanUnits.SI
        for pulse in ((), (1,) * len(PULSE_CSV)):
            base = (1.0, "speed", 100) + (None,) * (len(CSV_HEADER) - 3) + pulse
            out = io.StringIO()
            panel._write_samples(csv.writer(out), [(*base, *sample), (*base, *empty)])
            row, second = csv.DictReader(io.StringIO(out.getvalue()))
            self.assertEqual("pulse_state" in row, bool(pulse))
            self.assertEqual(row["pi_capture_request_s"], "0.2")
            self.assertAlmostEqual(float(row["pi_motor_error_rad_s"]), -13.7 * math.tau / 60)
            self.assertEqual(row["pi_command_iq_peak_A"], "-1.284288")
            self.assertEqual(second["pi_command_iq_peak_A"], "")
        panel.cancel()
        self.assertEqual(panel.pi_text.get(), "")
