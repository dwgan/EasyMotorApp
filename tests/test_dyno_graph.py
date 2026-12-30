"""Exercise the dynamometer Graphic widget on generated samples only."""
import math
from types import SimpleNamespace
import tkinter as tk
import unittest

from easymotor.features.dyno_graph import (
    CURSOR_DUAL, CURSOR_SINGLE, LAYOUT_OVERLAY, LAYOUT_SPLIT, DynoGraph,
    axis_scale, format_tick, group_selected_by_unit, padded_range, time_axis_ticks,
)
from easymotor.i18n import FAW_DYNO_TEXT


class GraphScaleTests(unittest.TestCase):
    def test_ticks_and_missing_or_constant_samples(self):
        low, high, step, ticks = axis_scale(-3.2, 7.7)
        self.assertLessEqual(low, -3.2)
        self.assertGreaterEqual(high, 7.7)
        self.assertAlmostEqual(ticks[0], low)
        self.assertAlmostEqual(ticks[-1], high)
        self.assertGreater(step, 0)
        self.assertEqual(format_tick(-0., .5), "0.0")
        self.assertIsNone(padded_range([None, math.inf, math.nan]))
        low, high = padded_range([5., 5.])
        self.assertLess(low, 5.)
        self.assertGreater(high, 5.)
        step, ticks = time_axis_ticks(.23, .37)
        self.assertAlmostEqual(step, .05)
        self.assertEqual([round(t, 3) for t in ticks], [.25, .30, .35])
        for scale in (axis_scale, time_axis_ticks):
            self.assertLessEqual(len(scale(-10., 10., target=1024)[-1]), 13)

    def test_distinguishes_peak_from_phase_rms(self):
        units = dict(speed="rpm", target="rpm", iq="Apeak", u="Arms", v="Arms")
        self.assertEqual(group_selected_by_unit(tuple(units), units), [
            ("rpm", ("speed", "target")), ("Apeak", ("iq",)), ("Arms", ("u", "v"))])


class DynoGraphTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.attributes("-alpha", 0.)
        self.root.geometry("820x640")
        self.addCleanup(self.root.destroy)
        self.language = 1
        self.rows = [(index / 10., 60., index * 10., 1.) for index in range(11)]
        self.target_unit = "rpm"
        self.graph = DynoGraph(self.root, lambda key: FAW_DYNO_TEXT[key][self.language],
                               lambda: self.rows, self.sample, lambda: self.target_unit)
        self.graph.pack(fill="both", expand=True)
        # Windows delivers the first canvas geometry via a window event.
        self.root.update()
        self.graph.refresh()
        self.root.update()

    def sample(self, row):
        elapsed, target, speed, iq = row
        values = dict(speed=speed, target=target, iq=iq, torque=.25, position=.5)
        units = dict(speed="rpm", target=self.target_unit, iq="Apeak", torque="N·m", position="°")
        return elapsed, values, units

    def test_signals_and_overlay_split_views(self):
        g = self.graph
        self.assertEqual(g.title_label.cget("text"), "Graphic")
        self.assertEqual(g.layout, LAYOUT_OVERLAY)
        self.assertEqual(g.selected_signals(), ("speed", "target"))
        self.assertIn("100 ms", g.period_label.cget("text"))
        for key in ("speed", "target"):
            lines = [it for it in g.canvas.find_withtag("series_" + key) if g.canvas.type(it) == "line"]
            self.assertTrue(lines)
            self.assertEqual(bool(g.canvas.itemcget(lines[0], "dash")), key == "target")
        g.toggle_signal("iq", checked=True)
        g.set_layout(LAYOUT_SPLIT)
        for key in ("speed", "target", "iq"):
            self.assertTrue(g.canvas.find_withtag("panel_" + key))
        self.language = 0
        g.refresh_texts()
        self.assertEqual(g.title_label.cget("text"), FAW_DYNO_TEXT["graph_title"][0])
        self.assertEqual(g.layout, LAYOUT_SPLIT)
        self.assertEqual(g.selected_signals(), ("speed", "target", "iq"))

    def test_reference_pair_matches_command_quantity(self):
        g = self.graph
        for unit, feedback in (("rpm", "speed"), ("Apeak", "iq"), ("N·m", "torque"), ("°", "position")):
            with self.subTest(unit=unit):
                self.target_unit = unit
                g.refresh()
                g.show_reference_pair()
                self.assertEqual(set(g.selected_signals()), {feedback, "target"})

    def test_cursor_values_follow_live_samples_until_user_selection(self):
        g = self.graph
        self.assertEqual(g.cursor_mode, CURSOR_SINGLE)
        self.assertEqual(g.cursor_times(), (1.,))
        self.rows.append((1.1, 60., 110., 1.))
        g.refresh()
        self.assertEqual(g.cursor_times(), (1.1,))
        g.set_cursors(.15, .35)
        self.assertEqual(g.cursor_mode, CURSOR_DUAL)
        snap = g.cursor_snapshot()
        self.assertAlmostEqual(snap["delta_t"], .2)
        self.assertAlmostEqual(snap["values"]["speed"]["a"], 15.)
        self.assertAlmostEqual(snap["values"]["speed"]["delta"], 20.)
        self.assertAlmostEqual(snap["values"]["target"]["delta"], 0.)
        self.rows.append((1.2, 60., 120., 1.))
        g.refresh()
        self.assertEqual(g.cursor_times(), (.15, .35))
        g.set_cursor_mode(CURSOR_SINGLE)
        self.assertEqual(g.cursor_times(), (.15,))
        self.rows.clear()
        g.clear()
        self.assertFalse(g.cursor_times())
        self.assertFalse(g.canvas.find_withtag("series_speed"))

    def test_zoom_box_pan_and_toolbar_wrap(self):
        g = self.graph
        g._place_toolbar(320)
        self.assertTrue(g._toolbar_two_rows)
        g._place_toolbar(1400)
        self.assertFalse(g._toolbar_two_rows)
        geom = g._plot_geom
        def point(stamp):
            return SimpleNamespace(x=g._geom_pixel(stamp, geom), y=(geom["top"] + geom["bottom"]) / 2)
        g._on_press(point(.25))
        g._on_motion(point(.75))
        g._on_release(point(.75))
        self.assertTrue(g.is_zoomed())
        self.assertAlmostEqual(g.view_range()[0], .25)
        self.assertAlmostEqual(g.view_range()[1], .75)
        g.pan_by(.5)
        self.assertAlmostEqual(g.view_range()[0], .5)
        self.assertAlmostEqual(g.view_range()[1], 1.)
        g.reset_view()
        self.assertFalse(g.is_zoomed())

    def test_long_trace_keeps_extrema_and_breaks_over_missing_feedback(self):
        g = self.graph
        self.rows.clear()
        g.clear()
        self.rows.extend((i / 10, 10., 10., {42: -12., 450: None, 678: 19.}.get(i, 1.))
                         for i in range(1000))
        g.refresh()
        self.assertIsNone(g.value_at("iq", 45.))
        points = g._points_for("iq", 0., 100., 30)
        self.assertLess(len(points), len(self.rows))
        self.assertIn(-12., [point[1] for point in points])
        self.assertIn(19., [point[1] for point in points])
        self.assertNotEqual(points[0][-1], points[-1][-1])
        del self.rows[10:]
        g.refresh()
        self.assertEqual(len(g._x), 10)
        self.assertEqual(max(g._values["iq"]), 1.)
