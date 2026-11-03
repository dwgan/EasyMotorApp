import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from easymotor_app import EasyMotorApp


class Value:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class EncoderDebugTests(unittest.TestCase):
    def app(self):
        app = object.__new__(EasyMotorApp)
        app.serial_port = object()
        app.streaming = False
        app.encoder_debug_active = False
        app.encoder_debug_faulted = False
        app.encoder_debug_printing = False
        app.encoder_debug_stopping = False
        app.encoder_debug_awaiting_start = False
        app.encoder_debug_owned = False
        app.encoder_debug_supported = True
        app.encoder_debug_sync_mode = None
        app.encoder_debug_query_generation = 0
        app.encoder_debug_query_token = 100
        app.encoder_debug_expected_token = 0
        app.encoder_debug_keepalive_generation = 0
        app.encoder_debug_start_generation = 0
        app.encoder_debug_print_generation = 0
        app.encoder_debug_last_angle_time = 0.0
        app.encoder_debug_speed_var = Value("1.0")
        app.encoder_debug_print_var = Value(False)
        app.encoder_debug_state_var = Value("")
        app.encoder_debug_angle_var = Value("转子机械角度: --")
        app.encoder_debug_virtual_var = Value("虚拟电角度: --")
        app.encoder_debug_electrical_var = Value("编码器电角度: --")
        app.encoder_debug_plot = None
        app.can_parameter_panel = SimpleNamespace(busy=False)
        app._motor_activity_active = Mock(return_value=False)
        app._update_control_state = Mock()
        app._append_log = Mock()
        app.send_command = Mock(return_value=True)
        app.after = Mock()
        return app

    def test_start_confirmation_and_stop_suspend_keepalive(self):
        app = self.app()
        app._start_encoder_debug()
        app.send_command.assert_called_with("encdbg start 10")
        self.assertTrue(app.encoder_debug_active)
        start_generation = app.encoder_debug_start_generation
        app._parse_encoder_debug_line("ENCDBG state=IDLE")
        self.assertTrue(app.encoder_debug_active)
        self.assertEqual(app.encoder_debug_start_generation, start_generation)
        app._parse_encoder_debug_line("ENCDBG state=STARTING")
        app._encoder_debug_start_timeout(start_generation)
        app.send_command.assert_called_once_with("encdbg start 10")

        app.encoder_debug_printing = True
        app._stop_encoder_debug()
        app.send_command.assert_called_with("encdbg stop")
        stop_generation = app.encoder_debug_start_generation
        app._parse_encoder_debug_line("ENCDBG state=RUNNING")
        self.assertEqual(app.encoder_debug_start_generation, stop_generation)
        app.send_command.reset_mock()
        app._encoder_debug_keepalive_tick(app.encoder_debug_keepalive_generation)
        app.send_command.assert_not_called()
        self.assertTrue(app.encoder_debug_active)
        app._parse_encoder_debug_line("ENCDBG state=IDLE")
        self.assertTrue(app.encoder_debug_active)
        app._encoder_debug_query_tick(app.encoder_debug_query_generation)
        token = app.encoder_debug_expected_token
        app._parse_encoder_debug_line(f"ENCDBG_STATUS token={token - 1} state=IDLE")
        self.assertTrue(app.encoder_debug_active)
        app._parse_encoder_debug_line(f"ENCDBG_STATUS token={token} state=IDLE")
        self.assertFalse(app.encoder_debug_active)
        self.assertFalse(app.encoder_debug_stopping)

    def test_unconfirmed_start_requests_stop_and_never_sustains_motion(self):
        app = self.app()
        app._start_encoder_debug()
        generation = app.encoder_debug_start_generation
        app._encoder_debug_start_timeout(generation)
        app.send_command.assert_called_with("encdbg stop")
        self.assertTrue(app.encoder_debug_stopping)
        app.send_command.reset_mock()
        app._encoder_debug_keepalive_tick(app.encoder_debug_keepalive_generation)
        app.send_command.assert_not_called()
        app._encoder_debug_sync_timeout(app.encoder_debug_query_generation)
        self.assertTrue(app.encoder_debug_active)
        self.assertIn("未确认", app.encoder_debug_state_var.get())
        app._parse_encoder_debug_line("ENCDBG state=IDLE")
        self.assertTrue(app.encoder_debug_active)
        self.assertTrue(app.encoder_debug_stopping)

    def test_print_only_receives_keepalive_and_disconnect_stops_it(self):
        app = self.app()
        app.encoder_debug_print_var.set(True)
        app._toggle_encoder_debug_print()
        app.send_command.reset_mock()
        generation = app.encoder_debug_keepalive_generation
        app._encoder_debug_keepalive_tick(generation)
        app.send_command.assert_called_once_with("encdbg keepalive", quiet=True, strict_quiet=True)
        app.send_command.reset_mock()
        app.serial_port = None
        app._encoder_debug_keepalive_tick(generation)
        app.send_command.assert_not_called()

    def test_speed_bounds_and_concurrent_motion_are_rejected(self):
        for speed in ("0", "2.9", "1.01", "nan", "inf"):
            app = self.app()
            app.encoder_debug_speed_var.set(speed)
            with self.subTest(speed=speed), patch("easymotor_app.messagebox.showwarning"):
                app._start_encoder_debug()
                app.send_command.assert_not_called()
        app = self.app()
        app._motor_activity_active.return_value = True
        with patch("easymotor_app.messagebox.showwarning"):
            app._start_encoder_debug()
        app.send_command.assert_not_called()

        app = self.app()
        app.streaming = True
        with patch("easymotor_app.messagebox.showwarning"):
            app._start_encoder_debug()
        app.send_command.assert_not_called()
        app.encoder_debug_print_var.set(True)
        app._toggle_encoder_debug_print()
        self.assertFalse(app.encoder_debug_print_var.get())
        app.send_command.assert_not_called()

    def test_angle_print_is_opt_in_and_formats_validity(self):
        app = self.app()
        line = "ENCDBG_ANGLE raw=4096 cpr=16384 valid=1"
        app._parse_encoder_debug_line(line)
        self.assertEqual(app.encoder_debug_angle_var.get(), "转子机械角度: --")
        app.encoder_debug_print_var.set(True)
        app._toggle_encoder_debug_print()
        app.send_command.assert_called_with("encdbg print 1")
        app._parse_encoder_debug_line(line)
        self.assertIn("90.00°", app.encoder_debug_angle_var.get())
        app._parse_encoder_debug_line("ENCDBG_ANGLE raw=4096 cpr=16384 valid=0")
        self.assertIn("无效", app.encoder_debug_angle_var.get())
        app.encoder_debug_print_var.set(False)
        app._toggle_encoder_debug_print()
        app.send_command.assert_called_with("encdbg print 0")
        self.assertEqual(app.encoder_debug_angle_var.get(), "转子机械角度: --")

    def test_firmware_print_timeout_turns_off_checkbox(self):
        app = self.app()
        app.encoder_debug_print_var.set(True)
        app._toggle_encoder_debug_print()
        app._parse_encoder_debug_line("ENCDBG_PRINT enabled=0 reason=timeout")
        self.assertFalse(app.encoder_debug_printing)
        self.assertFalse(app.encoder_debug_print_var.get())
        self.assertIn("timeout", app.encoder_debug_state_var.get())

    def test_angle_stream_plots_validity_and_identifies_uncalibrated_angles(self):
        app = self.app()
        app.encoder_debug_printing = True
        app.encoder_debug_plot = Mock()
        app._parse_encoder_debug_line(
            "ENCDBG_ANGLE raw=4096 cpr=16384 valid=1 "
            "virtual=16384 virtual_valid=1 electrical=32768 electrical_valid=1 calibrated=0"
        )
        self.assertIn("90.00°", app.encoder_debug_virtual_var.get())
        self.assertIn("180.00°", app.encoder_debug_electrical_var.get())
        self.assertIn("未对齐", app.encoder_debug_electrical_var.get())
        args = app.encoder_debug_plot.append_sample.call_args.args
        self.assertEqual(args[1:], (90.0, 90.0, 180.0))
        app._parse_encoder_debug_line(
            "ENCDBG_ANGLE raw=1 cpr=16384 valid=0 "
            "virtual=65536 virtual_valid=1 electrical=1 electrical_valid=0 calibrated=0"
        )
        self.assertEqual(app.encoder_debug_plot.append_sample.call_args.args[1:], (None, None, None))

    def test_old_angle_message_preserves_mechanical_and_marks_electrical_missing(self):
        app = self.app()
        app.encoder_debug_printing = True
        app.encoder_debug_plot = Mock()
        app._parse_encoder_debug_line("ENCDBG_ANGLE raw=8192 cpr=16384 valid=1")
        self.assertIn("180.00°", app.encoder_debug_angle_var.get())
        self.assertEqual(app.encoder_debug_plot.append_sample.call_args.args[1:], (180.0, None, None))
        self.assertEqual(app.encoder_debug_electrical_var.get(), "编码器电角度: --")

    def test_closing_popup_does_not_stop_or_change_session(self):
        app = self.app()
        app.encoder_debug_active = True
        app.encoder_debug_printing = True
        win = Mock()
        app.encoder_debug_popup = win
        app.encoder_debug_plot = Mock()
        app._close_encoder_debug_popup()
        self.assertTrue(app.encoder_debug_active)
        self.assertTrue(app.encoder_debug_printing)
        self.assertIsNone(app.encoder_debug_popup)
        self.assertIsNone(app.encoder_debug_plot)
        app.send_command.assert_not_called()
        win.destroy.assert_called_once_with()

    def test_can_motion_is_blocked_while_encoder_debug_is_active(self):
        app = self.app()
        app.encoder_debug_active = True
        app.can_transport = Mock()
        self.assertFalse(app.start_motor())
        self.assertFalse(app.send_speed(5))
        app.can_transport.enable.assert_not_called()
        app.can_transport.command_velocity.assert_not_called()

    def test_fault_requires_explicit_diagnostic_stop_before_restart(self):
        app = self.app()
        app._parse_encoder_debug_line("ENCDBG state=FAULT")
        self.assertTrue(app.encoder_debug_faulted)
        self.assertFalse(app.encoder_debug_active)
        app._stop_encoder_debug()
        app.send_command.assert_called_with("encdbg stop")
        self.assertTrue(app.encoder_debug_faulted)
        app._encoder_debug_query_tick(app.encoder_debug_query_generation)
        app._parse_encoder_debug_line(f"ENCDBG_STATUS token={app.encoder_debug_expected_token} state=IDLE")
        self.assertFalse(app.encoder_debug_faulted)
        self.assertFalse(app.encoder_debug_active)

    def test_serial_command_allowlist_is_limited(self):
        app = self.app()
        app.send_command = EasyMotorApp.send_command.__get__(app)
        port = SimpleNamespace(in_waiting=0, write=Mock(), flush=Mock())
        app.serial_port = port
        app.serial_lock = threading.Lock()
        app.last_rx_time = 0
        for command in ("encdbg start 0", "encdbg start 29", "encdbg start -1", "encdbg print 2", "encdbg start 1 extra", "encdbg status 0", "encdbg status 2147483648"):
            self.assertFalse(app.send_command(command, quiet=True), command)
        for command in ("encdbg start 1", "encdbg start 28", "encdbg stop", "encdbg keepalive", "encdbg print 0", "encdbg status 2147483647"):
            self.assertTrue(app.send_command(command, quiet=True), command)
        self.assertEqual(port.write.call_count, 6)

    def test_reconnect_queries_fault_without_adopting_active_motion(self):
        app = self.app()
        app.encoder_debug_supported = None
        app._begin_encoder_debug_sync("connect")
        app._encoder_debug_query_tick(app.encoder_debug_query_generation)
        token = app.encoder_debug_expected_token
        app._parse_encoder_debug_line(f"ENCDBG_STATUS token={token} state=RUNNING")
        self.assertTrue(app.encoder_debug_supported)
        self.assertTrue(app.encoder_debug_active)
        self.assertFalse(app.encoder_debug_owned)
        app.send_command.reset_mock()
        app._encoder_debug_keepalive_tick(app.encoder_debug_keepalive_generation)
        app.send_command.assert_not_called()
        app.encoder_debug_print_var.set(True)
        app._toggle_encoder_debug_print()
        self.assertFalse(app.encoder_debug_print_var.get())
        app.send_command.assert_not_called()

    def test_connection_sync_timeout_leaves_old_firmware_can_usable(self):
        app = self.app()
        app.encoder_debug_supported = None
        app._begin_encoder_debug_sync("connect")
        app._encoder_debug_query_tick(app.encoder_debug_query_generation)
        old_token = app.encoder_debug_expected_token
        app._encoder_debug_sync_timeout(app.encoder_debug_query_generation)
        self.assertFalse(app.encoder_debug_supported)
        self.assertIsNone(app.encoder_debug_sync_mode)
        self.assertFalse(app.encoder_debug_active)
        app._parse_encoder_debug_line(f"ENCDBG_STATUS token={old_token} state=RUNNING")
        self.assertFalse(app.encoder_debug_active)

    def test_stop_query_running_and_delayed_idle_do_not_restart_keepalive(self):
        app = self.app()
        app.encoder_debug_active = True
        app.encoder_debug_owned = True
        app.encoder_debug_printing = True
        app._stop_encoder_debug()
        app._encoder_debug_query_tick(app.encoder_debug_query_generation)
        stale = app.encoder_debug_expected_token
        app._encoder_debug_query_tick(app.encoder_debug_query_generation)
        current = app.encoder_debug_expected_token
        app._parse_encoder_debug_line(f"ENCDBG_STATUS token={stale} state=IDLE")
        app._parse_encoder_debug_line(f"ENCDBG_STATUS token={current} state=RUNNING")
        app._parse_encoder_debug_line("ENCDBG state=IDLE")
        self.assertTrue(app.encoder_debug_stopping)
        app.send_command.reset_mock()
        app._encoder_debug_keepalive_tick(app.encoder_debug_keepalive_generation)
        app.send_command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
