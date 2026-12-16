import csv
import io
import math
import tempfile
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from easymotor.can_units import CanUnits
from easymotor.features.faw_dyno import FawDynoPanel
from easymotor.services.faw_dyno import MODES, PLANNED_POSITION


class CanUnitTests(unittest.TestCase):
    def test_feedback_and_saved_choice(self):
        feedback = SimpleNamespace(position_rad=math.pi / 2, velocity_rad_s=math.tau)
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", LOCALAPPDATA=folder):
            self.assertIs(CanUnits.load(), CanUnits.ENGINEERING)
            self.assertEqual(CanUnits.load().feedback(feedback), "pos=90.0000 ° vel=60.0000 rpm")
            CanUnits.SI.save()
            self.assertEqual(CanUnits.load().feedback(feedback), "pos=1.5708 rad vel=6.2832 rad/s")

    def test_position_session_and_export(self):
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        transport = Mock(node_id=21, host_id=253)
        panel = FawDynoPanel(root, lambda: "en", lambda: transport, lambda: True, Mock(), Mock())
        panel.combo.current(MODES.index(PLANNED_POSITION))
        panel._select_mode()
        panel.fields["target"].set("90")
        panel.fields["position_speed"].set("3000")
        panel.start()
        self.addCleanup(panel.cancel)
        session = panel.session
        session.phase = "run"
        profile = session.profile
        self.assertAlmostEqual(profile.target, math.pi / 2)
        self.assertAlmostEqual(profile.position_speed_rad_s, math.radians(1000))
        panel.rows.append((1, PLANNED_POSITION, math.pi/2, 60, None, None, math.pi, None, None, None))
        transport.reset_mock()
        panel.set_units(CanUnits.SI)
        self.assertAlmostEqual(float(panel.fields["position_speed"].get()), 100 * math.pi)
        self.assertAlmostEqual(float(panel.fields["target"].get()), math.pi / 2)
        self.assertIn("6.283 rad/s", panel.values.get())
        output = io.StringIO()
        panel._write_samples(csv.writer(output), panel.rows)
        self.assertAlmostEqual(float(next(csv.DictReader(io.StringIO(output.getvalue())))["motor_rad_s"]), math.tau)
        panel.set_units(CanUnits.ENGINEERING)
        self.assertIn("180.000 °", panel.values.get())
        self.assertIs(session.profile, profile)
        transport.send.assert_not_called()
