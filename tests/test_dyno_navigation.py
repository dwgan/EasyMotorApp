import struct
import time
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from easymotor.protocols.can_motor import CanFrame, make_id, split_id
from easymotor.services.faw_dyno import KINDS
from easymotor_app import EasyMotorApp


class DynoNavigationTests(unittest.TestCase):
    def setUp(self):
        with patch("easymotor_app.list_ports.comports", return_value=[]):
            try:
                self.app = EasyMotorApp()
            except tk.TclError as exc:
                self.skipTest(str(exc))
        self.addCleanup(self.close_app)
        self.app.withdraw()
        self.app.connected = True
        self.app.active_interface = "can"
        self.app.can_uid = bytes(8)
        self.app.mci_state = 0
        self.io = Mock(node_id=127, host_id=253)
        self.app.can_transport = self.io
        with patch("easymotor_app.messagebox.askokcancel", return_value=True):
            self.app.show_engineer_mode()
        self.app.engineer_notebook.select(self.app.engineer_can_tab)
        self.panel = self.app.faw_dyno
        self.app.can_tools.select(self.panel)
        self.app.update()
        self.panel.fields["duration"].set("0.25")
        self.panel.start()
        self.assertIsNotNone(self.panel.session)

    def close_app(self):
        # Several tests create Tk roots in one process. Retire this root's
        # queued Tcl callbacks before the next test starts its event loop.
        for timer in self.app.tk.splitlist(self.app.tk.call("after", "info")):
            self.app.tk.call("after", "cancel", timer)
        self.app._on_close()

    def test_navigation_preserves_session_and_global_stop_works(self):
        app = self.app
        session = self.panel.session
        for page in (app.engineer_log_tab, app.engineer_overview_tab, app.engineer_rs485_tab,
                     app.engineer_can_tab):
            app.engineer_notebook.select(page)
            app.update()
            self.assertIs(self.panel.session, session)
        app.can_tools.select(app.can_standard)
        app.update()
        self.assertIs(self.panel.session, session)
        self.assertTrue(app.mit_bench_panel.buttons["enable"].instate(["disabled"]))
        self.assertTrue(app.can_parameter_panel.write_button.instate(["disabled"]))
        app.show_demo_mode()
        self.assertIs(self.panel.session, session)
        self.assertTrue(app.demo_view.forward_button.instate(["disabled"]))
        self.assertEqual(app.dyno_stop_button.winfo_manager(), "pack")
        with patch("easymotor_app.messagebox.askokcancel") as confirm:
            app.show_engineer_mode()
            confirm.assert_not_called()
        self.assertEqual(app.can_tools.select(), str(self.panel))
        app.engineer_notebook.select(app.engineer_log_tab)
        app.update()
        self.io.stop.assert_not_called()
        app.dyno_stop_button.invoke()
        self.assertIsNone(self.panel.session)
        self.io.stop.assert_called_once()
        self.assertTrue(app.stop_pending)

    def test_hidden_run_reaches_duration_and_keeps_samples(self):
        app = self.app
        app.engineer_notebook.select(app.engineer_log_tab)
        panel = self.panel
        session = panel.session
        commands = []

        def feedback(mode=2):
            frame = CanFrame(make_id(2, 127 | (mode << 14), 253), bytes.fromhex("8000800080000000"))
            app.after_idle(lambda: app._handle_can_frame(frame))

        def reply(request):
            kind = split_id(request.arbitration_id)[0]
            index = int.from_bytes(request.data[:2], "little")
            if kind == 17:
                expected = session.waiting[1] if session.waiting else 0
                data = struct.pack("<H2x" + KINDS[index], index, expected or 0).ljust(8, b"\x00")
                frame = CanFrame(make_id(17, 127, 253), data)
                app.after_idle(lambda: app._handle_can_frame(frame))
            elif kind == 18 and index == 0x700A:
                commands.append(request)
                feedback()

        first_request = self.io.send.call_args.args[0]
        self.io.send.side_effect = reply
        self.io.enable.side_effect = feedback
        self.io.set_active_report.side_effect = lambda active: feedback(0) if active else None
        reply(first_request)
        deadline = time.monotonic() + 4
        while panel.session is not None and time.monotonic() < deadline:
            app.update()
            time.sleep(0.002)
        self.assertEqual(panel.status_key, "done")
        self.assertGreaterEqual(len(commands), 2)
        self.assertGreaterEqual(len(panel.rows), 2)
        self.assertTrue(panel.buttons["export"].instate(["!disabled"]))
        self.io.stop.assert_called_once()

    def test_hidden_panel_timeout_stops_configured_drive(self):
        app = self.app
        app.engineer_notebook.select(app.engineer_log_tab)
        # Expire the real setup watchdog while the panel is hidden.
        self.panel.session.configured = True
        self.panel.session.deadline = -1
        self.panel.after_cancel(self.panel.timer_id)
        app.after_idle(self.panel._tick)
        app.update()
        self.assertIsNone(self.panel.session)
        self.assertTrue(app.stop_pending)
        self.io.stop.assert_called_once()
