"""Exercise the same live Graphic widget as a pane and a floating window."""
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock

from easymotor.can_units import CanUnits
from easymotor.features.faw_dyno import FawDynoPanel
from easymotor.services.speed_steps import SPEED_STEP
from easymotor.theme import configure_theme


class GraphicWindowTests(unittest.TestCase):
    def setUp(self):
        root = self.root = tk.Tk()
        root.attributes("-alpha", 0)
        self.addCleanup(root.destroy)
        configure_theme(root)
        self.language = "zh"
        tabs = ttk.Notebook(root)
        tabs.pack(fill="both", expand=True)
        self.transport = Mock()
        p = self.panel = FawDynoPanel(tabs, lambda: self.language, self.transport,
                                      lambda: False, Mock(), Mock())
        tabs.add(p, text="Dyno")
        p.combo.current(p._available_modes().index(SPEED_STEP))
        p._select_mode()
        p.rows.extend((i / 10, SPEED_STEP, 60., i * 6., .4, .8, .1, .2, .2, .2, 33.)
                      for i in range(11))
        p.graph.refresh()

    def settle(self, geometry=None):
        if geometry:
            self.root.geometry(geometry)
        self.root.update_idletasks()
        self.root.update()

    def pop_out(self):
        p = self.panel
        p.graph_button.invoke()
        self.assertTrue(p.graph_detached)
        p.tk.call("wm", "attributes", p.graph, "-alpha", 0.)
        self.settle()
        self.assertEqual(p.graph.winfo_manager(), "wm")
        self.assertTrue(p.graph.winfo_ismapped())
        self.assertTrue(p.graph.canvas.find_withtag("series_speed"))

    def test_pop_out_and_restore_with_data_without_restarting_control(self):
        self.settle("1720x740")
        p = self.panel
        self.assertTrue(p.graph_button.winfo_ismapped())
        self.assertTrue(p.graph.winfo_ismapped())
        p.graph.set_cursors(.2, .5)
        self.pop_out()
        self.assertEqual(p.graph.cursor_times(), (.2, .5))
        p.rows.append((1.1, SPEED_STEP, 120., 70., .5, .9, .2, .3, .3, .3, 35.))
        p.graph.refresh()
        self.assertEqual(p.graph._values["speed"][-1], 70.)
        close = p.tk.call("wm", "protocol", p.graph, "WM_DELETE_WINDOW")
        p.tk.call(close)
        self.settle()
        self.assertFalse(p.graph_detached)
        self.assertEqual(p.graph.winfo_manager(), "grid")
        self.assertEqual(p.graph.cursor_times(), (.2, .5))
        self.assertEqual(len(p.graph._x), 12)
        self.transport.assert_not_called()

    def test_small_window_units_and_reopen(self):
        p = self.panel
        self.settle("940x340")
        self.assertTrue(p.graph_button.winfo_ismapped())
        self.assertFalse(p.graph.winfo_ismapped())
        self.assertTrue(p.vscroll.winfo_ismapped())
        for key in ("start", "stop"):
            button = p.buttons[key]
            self.assertLessEqual(button.winfo_rooty() - p.controls_view.winfo_rooty() + button.winfo_height(),
                                 p.controls_view.winfo_height())
        self.assertLess(p.graph_button.winfo_rootx() - p.winfo_rootx() + p.graph_button.winfo_width(),
                        p.winfo_width())
        self.pop_out()
        self.language = "en"
        p.set_units(CanUnits.SI)
        self.settle()
        self.assertEqual(p.tk.call("wm", "title", p.graph), "Graphic")
        self.assertEqual(p.graph._units["speed"], "rad/s")
        p.graph_button.invoke()
        self.settle()
        self.assertFalse(p.graph_detached)
        self.pop_out()
        p._close_graph()
        self.settle("1720x740")
        self.assertTrue(p.graph.winfo_ismapped())
        self.transport.assert_not_called()
