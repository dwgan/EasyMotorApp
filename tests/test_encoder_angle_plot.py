"""Behaviour of the encoder plot's bounded and wrap-aware data source."""

import math
import tkinter as tk
import unittest

from easymotor.features.encoder_debug.plot import AngleTraceBuffer, EncoderAnglePlot


class AngleTraceBufferTests(unittest.TestCase):
    def test_crossing_zero_splits_only_the_wrapping_channel(self):
        trace = AngleTraceBuffer()
        for stamp, mechanical, electrical in (
            (0.0, 10, 358), (0.1, 11, 359), (0.2, 12, 1), (0.3, 13, 2)
        ):
            trace.append(stamp, mechanical, electrical, None)
        self.assertEqual([len(segment) for segment in trace.segments(0, 0.3)], [4])
        self.assertEqual([len(segment) for segment in trace.segments(1, 0.3)], [2, 2])
        self.assertEqual(trace.segments(2, 0.3), [])

    def test_invalid_values_and_missing_samples_break_lines(self):
        trace = AngleTraceBuffer()
        trace.append(0, 10, 20, 30)
        trace.append(.1, math.nan, None, 31)
        trace.append(.2, 12, 22, 32)
        self.assertEqual([len(s) for s in trace.segments(0, .2)], [1, 1])
        self.assertEqual([len(s) for s in trace.segments(1, .2)], [1, 1])
        self.assertEqual([len(s) for s in trace.segments(2, .2)], [3])

    def test_long_gap_and_window_do_not_connect_stale_samples(self):
        trace = AngleTraceBuffer(window_seconds=3, gap_seconds=1)
        for stamp in (0, .5, 2, 3.2):
            trace.append(stamp, 45, 45, 45)
        self.assertEqual(trace.segments(0, 3.2), [[(.5, 45.0)], [(2.0, 45.0)], [(3.2, 45.0)]])
        self.assertEqual(trace.segments(0, 10), [])

    def test_buffer_is_bounded_and_timestamps_are_monotonic(self):
        trace = AngleTraceBuffer(max_samples=3)
        for stamp in range(5):
            trace.append(stamp, -1, 360, 361)
        self.assertEqual(len(trace.samples), 3)
        self.assertEqual(trace.samples[0], (2.0, 359.0, 0.0, 1.0))
        with self.assertRaises(ValueError):
            trace.append(1, 0, 0, 0)
        trace.clear()
        self.assertEqual(len(trace.samples), 0)


class EncoderAnglePlotTests(unittest.TestCase):
    def test_language_change_preserves_samples(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        root.withdraw()
        try:
            plot = EncoderAnglePlot(root)
            plot.append_sample(1, 23, 45, 67)
            plot.set_language("zh_CN")
            self.assertIn("转子机械角", plot._legend_labels[0].cget("text"))
            self.assertEqual(len(plot.buffer.samples), 1)
            plot.set_language("en")
            self.assertIn("Rotor mechanical", plot._legend_labels[0].cget("text"))
            self.assertEqual(len(plot.buffer.samples), 1)
            plot.destroy()
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
