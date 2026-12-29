"""Performance window only. No CAN adapter or motor is opened."""
import math
import tkinter as tk
import unittest

from easymotor.features.performance_panel import PerformancePanel
from easymotor.theme import configure_theme


class PerformancePanelTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        configure_theme(self.root)
        self.language = "zh_CN"
        self.panel = PerformancePanel(self.root, lambda: self.language)

    def cell(self, key):
        return self.panel._cells[key][0].cget("text")

    def test_live_snapshot_and_language_change(self):
        panel = self.panel
        panel.refresh_language()
        panel.begin()
        sample = dict(status="valid", snapshot_seq=4000000001, id_ref_A=0, iq_ref_A=-1.25,
                      iq_A=-1.24, ud_pu=0.25, uq_pu=-0.125, ud_V=12, uq_V=-6, bus_V=48,
                      bus_source="manual", angle_deg=-178, winding_adc=1717, winding_C=None,
                      ntc_u_C=21, kt_source="calibrated", kt_neg=0.173, estimate_Nm=math.nan)
        panel.update_sample(sample)
        sample["iq_A"] = 0
        panel.open()
        first = panel.window
        panel.open()
        self.assertIs(panel.window, first)
        self.assertIsNone(self.root.grab_current())
        self.assertEqual(panel.window.title(), "电机性能测试")
        self.assertEqual(self.cell("iq_A"), "-1.240")
        self.assertEqual(self.cell("id_ref_A"), "0.000")
        self.assertEqual(self.cell("snapshot_seq"), "4000000001")
        self.assertEqual(self.cell("ud_pu"), "0.25000")
        self.assertEqual(self.cell("winding_adc"), "1717")
        self.assertEqual(self.cell("winding_C"), "—")
        self.assertEqual(self.cell("estimate_Nm"), "—")
        self.assertEqual(self.cell("kt_source"), "实测标定")
        self.language = "en"
        panel.refresh_language()
        self.assertEqual(panel.window.title(), "Motor performance")
        self.assertEqual(self.cell("bus_source"), "Manual")
        self.assertEqual(self.cell("kt_source"), "Calibrated")
        panel.update_sample(dict(status="stale", age_ms=2210))
        self.assertIn("expired", panel.status.cget("text"))
        self.assertEqual(self.cell("iq_A"), "—")
        panel.update_sample(dict(status="old", iq_A=1.0, kt_source="profile"))
        self.assertIn("Firmware", panel.status.cget("text"))
        self.assertEqual(self.cell("kt_source"), "Profile")

    def test_apply_input_validation_and_lock_across_reopening(self):
        panel = self.panel
        panel.open()
        self.assertIsNone(panel.manual_bus_v())
        panel.bus_text.set("48.125")
        self.assertIsNone(panel.manual_bus_v())
        panel.apply.invoke()
        for invalid in ("0", "-2", "nan", "1e999", "-inf", "12 V"):
            panel.bus_text.set(invalid)
            panel.apply.invoke()
            self.assertIn("原值未变", panel.bus_hint.cget("text"))
            self.assertEqual(panel.manual_bus_v(), 48.125)
        panel.begin()
        self.assertTrue(panel.entry.instate(["disabled"]))
        self.assertTrue(panel.apply.instate(["disabled"]))
        panel.bus_text.set("22")
        panel._apply()
        self.assertEqual(panel.manual_bus_v(), 48.125)
        panel._close()
        panel.update_sample(dict(status="valid", snapshot_seq=4, output_rpm=-1, bus_source="adc"))
        panel.open()
        self.assertTrue(panel.entry.instate(["disabled"]))
        self.assertEqual(panel.bus_text.get(), "48.125")
        self.assertEqual(self.cell("output_rpm"), "-1.00")
        self.assertEqual(self.cell("bus_source"), "板载采样")
        panel.end()
        panel.update_sample(dict(status="valid", snapshot_seq=5))
        self.assertTrue(panel.entry.instate(["!disabled"]))
        self.assertIn("已冻结", panel.state.cget("text"))
        self.assertEqual(self.cell("snapshot_seq"), "4")
        panel.bus_text.set(" ")
        panel.apply.invoke()
        self.assertIsNone(panel.manual_bus_v())
        panel.begin()
        self.assertEqual(self.cell("snapshot_seq"), "—")
        panel._close()
        panel.end()
        panel.open()
        self.assertTrue(panel.apply.instate(["!disabled"]))


if __name__ == "__main__":
    unittest.main()
