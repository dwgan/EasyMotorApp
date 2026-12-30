"""Exercise manual fault recovery without a physical motor or serial adapter."""

from dataclasses import replace
import time
from unittest import TestCase
from unittest.mock import Mock, call, patch

from easymotor.protocols.can_motor import CanFrame, MitCommand, build_status_query, build_stop
from easymotor_app import EasyMotorApp
from test_can_fault_replay import (
    ALIGNING, IDLE, MOTOR, TYPE2_FAULT, TYPE21_CLEAR, TYPE21_FAULT, replay_app,
)


class FaultRecoveryTests(TestCase):
    def setUp(self):
        self.now = 10.0
        timer = patch("easymotor.features.fault_recovery.time.monotonic", side_effect=lambda: self.now)
        timer.start()
        self.addCleanup(timer.stop)
        dialogs = patch("easymotor.features.fault_recovery.messagebox")
        self.dialogs = dialogs.start()
        self.addCleanup(dialogs.stop)
        self.dialogs.askyesno.return_value = True
        self.app = a = replay_app()
        a.after = Mock()
        a.telemetry_model = Mock()
        a.telemetry_model.parse_line.return_value = False
        a.rs485_state_var = Mock()
        a.eangle_pending = False
        a._handle_can_frame(TYPE2_FAULT)
        self.recovery = a.fault_recovery
        self.send = a.can_transport.send

    def receive(self, frame=IDLE, age=0):
        self.app._handle_can_frame(replace(frame, received_at=self.now - age))

    def advance(self, ms):
        self.now += ms / 1000
        task = next(c for c in reversed(self.app.after.call_args_list) if c.args[0] == ms)
        task.args[1]()

    def test_manual_clear_needs_two_fresh_polls_then_separate_enable(self):
        a = self.app
        self.receive()
        self.recovery.request()
        self.receive(age=1)
        self.receive(replace(IDLE, arbitration_id=0x02007EFD))
        self.assertEqual(self.recovery.check.samples, 0)
        self.receive()
        self.receive()
        self.assertEqual(self.recovery.check.samples, 1)
        self.assertFalse(a.start_motor())
        self.advance(300)
        self.receive(age=0.1)
        self.assertTrue(a.can_fault_latched)
        self.receive()
        self.assertFalse(a.can_fault_latched)
        self.assertEqual(a.mci_state, 0)
        self.assertEqual(self.recovery.last, ("CAN Type 2", 2))
        self.assertNotIn(a.can_uid, self.recovery.unacknowledged)
        self.assertEqual(self.send.call_args_list, [call(build_status_query())] * 2)
        a.mit_command_refresher.start_mit.assert_not_called()
        self.assertTrue(a.start_motor())
        self.receive(MOTOR)
        a._poll_start_sequence()
        a._mit_start_hold(MitCommand())
        self.assertEqual(a.mci_state, 6)
        a.mit_command_refresher.start_mit.assert_called_once()

    def test_type21_cannot_be_overridden_by_type2_or_a_different_motor(self):
        self.receive(TYPE21_FAULT)
        self.receive()
        self.receive(replace(TYPE21_CLEAR, arbitration_id=0x15007EFD))
        self.recovery.request()
        self.dialogs.showwarning.assert_called_once()
        self.send.assert_not_called()
        self.receive(TYPE21_CLEAR)
        self.assertTrue(self.app.can_fault_latched)
        self.recovery.request()
        self.receive()
        self.advance(300)
        self.receive()
        self.assertFalse(self.app.can_fault_latched)
        self.assertEqual(self.recovery.last, ("CAN Type 21", 2))

    def test_new_fault_nonzero_speed_or_mode_aborts_even_between_polls(self):
        moving = replace(IDLE, data=bytes.fromhex("8000 8800 8000 00fa"))
        for frame in (TYPE2_FAULT, TYPE21_FAULT, moving, MOTOR, ALIGNING):
            with self.subTest(frame=frame):
                self.receive(TYPE21_CLEAR)
                self.recovery.request()
                self.receive()
                self.assertEqual(self.recovery.check.samples, 1)
                self.receive(frame)
                self.advance(300)
                self.receive()
                self.assertTrue(self.app.can_fault_latched)
                self.assertIsNone(self.recovery.check)
                self.assertFalse(self.app.start_motor())

    def test_timeout_and_failed_write_keep_latch(self):
        self.recovery.request()
        self.advance(2000)
        self.receive()
        self.assertIsNone(self.recovery.check)
        self.assertEqual(self.recovery.result, "timeout")
        self.send.side_effect = OSError("port closed")
        self.recovery.request()
        self.assertEqual(self.recovery.result, "failed")
        self.assertIsNone(self.recovery.check)
        self.assertTrue(self.app.can_fault_latched)

    def test_cancel_from_dialog_or_fault_while_asking(self):
        self.dialogs.askyesno.return_value = False
        self.recovery.request()
        self.dialogs.askyesno.side_effect = lambda *args, **kwargs: self.receive(TYPE2_FAULT) or True
        self.recovery.request()
        self.send.assert_not_called()
        self.assertTrue(self.app.can_fault_latched)

    def test_late_callback_cannot_clear_a_different_session(self):
        self.recovery.request()
        self.receive()
        self.app.can_uid += 1
        self.advance(300)
        self.receive()
        self.assertIsNone(self.recovery.check)
        self.assertTrue(self.app.can_fault_latched)
        self.send.assert_called_once_with(build_status_query())

    def test_stop_invalidates_verification_and_cancels_motion(self):
        a = self.app
        a.demo_view = Mock()
        a.pending_mit_single_command = MitCommand()
        self.recovery.request()
        self.receive()
        EasyMotorApp.stop_motor(a)
        self.advance(300)
        self.receive()
        self.assertIsNone(self.recovery.check)
        self.assertTrue(a.can_fault_latched)
        self.assertIsNone(a.pending_mit_single_command)
        self.assertEqual(self.send.call_args_list, [call(build_status_query()), call(build_stop())])

    def test_reenumeration_preserves_lock_by_uid_and_resyncs_after_board_reset(self):
        a = self.app
        self.receive(TYPE21_FAULT)
        self.recovery.reset_session()
        self.recovery.select(9876, 126)
        self.assertFalse(a.can_fault_latched)
        self.recovery.reset_session()
        self.recovery.select(a.can_uid, 127)
        self.assertTrue(a.can_fault_latched)
        self.assertEqual(self.recovery.last, ("CAN Type 21", 2))
        self.receive()
        self.assertTrue(a.can_fault_latched)
        self.recovery.request()
        self.receive()
        self.advance(300)
        self.receive()
        self.assertFalse(a.can_fault_latched)
        self.assertEqual(self.send.call_args_list, [call(build_status_query())] * 2)

    def test_fault_received_during_discovery_is_recorded_for_its_node_only(self):
        a = self.app
        self.recovery.reset_session()
        a.can_uid = None
        self.receive(TYPE21_FAULT)
        self.receive(replace(TYPE2_FAULT, arbitration_id=0x02027EFD))
        a.can_uid = 456
        self.recovery.select(a.can_uid, 127)
        self.assertTrue(a.can_fault_latched)
        self.assertEqual(self.recovery.last, ("CAN Type 21", 2))
        self.recovery.request()
        self.send.assert_not_called()

    def test_boot_and_serial_status_do_not_release_can_lock(self):
        a = self.app
        a._parse_status_line("STM32G564REZ3 boot")
        self.send.assert_called_once_with(build_status_query())
        self.receive()
        self.assertTrue(a.can_fault_latched)
        a._parse_status_line("FAULT_ALIVE mci=10")
        self.recovery.request()
        self.assertIsNone(self.recovery.check)
        a._parse_status_line("RT mci=0")
        self.recovery.request()
        self.assertIsNotNone(self.recovery.check)
        a._parse_status_line("RT mci=6")
        self.assertIsNone(self.recovery.check)
        self.assertTrue(a.can_fault_latched)

    def test_busy_or_listen_only_link_cannot_clear(self):
        a = self.app
        for field in ("start_waiting", "stop_pending", "can_detection_active", "continuous_active"):
            setattr(a, field, True)
            self.recovery.request()
            setattr(a, field, False)
        a.can_transport.listen_only = True
        self.recovery.request()
        self.send.assert_not_called()
        self.dialogs.askyesno.assert_not_called()
        self.assertTrue(a.can_fault_latched)

    def test_repeated_type2_stop_does_not_replace_an_active_serial_fault(self):
        a = self.app
        a.continuous_active = True
        a._parse_status_line("FAULT_ALIVE mci=10")
        a.stop_motor.assert_called_once()
        a.continuous_active = False
        self.receive()
        self.recovery.request()
        self.assertIsNone(self.recovery.check)
        self.assertTrue(a.can_fault_latched)

    def test_rediscovery_blocks_enable_until_identity_is_known(self):
        self.recovery.reset_session()
        self.app.can_uid = None
        self.app.can_detection_active = True
        self.assertFalse(self.app.start_motor())
        self.send.assert_not_called()


class RecoveryWindowTests(TestCase):
    def test_button_callbacks_in_both_languages_and_reenable_after_clear(self):
        with patch("easymotor_app.list_ports.comports", return_value=[]):
            app = EasyMotorApp()
        self.addCleanup(self.close_window, app)
        app.withdraw()
        app.connected = True
        app.active_interface = "can"
        app.can_transport = Mock(node_id=127, host_id=253, listen_only=False)
        app.can_uid = 123
        app.language_var.set("zh_CN")
        app.on_language_changed()
        app._handle_can_frame(TYPE21_FAULT)
        app._handle_can_frame(IDLE)
        actions = app.mit_bench_panel.buttons
        self.assertIn("锁存", app.fault_status.cget("text"))
        self.assertEqual(app.clear_fault_button.cget("text"), "清除故障")
        for action in ("enable", "send", "hold"):
            self.assertTrue(actions[action].instate(["disabled"]))
        for action in ("disable", "query"):
            self.assertTrue(actions[action].instate(["!disabled"]))
        app._handle_can_frame(TYPE21_CLEAR)
        app.language_var.set("en")
        app.on_language_changed()
        self.assertEqual(app.clear_fault_button.cget("text"), "Clear fault")
        self.assertIn("Latched", app.fault_status.cget("text"))
        self.assertIn("0x02", app.fault_status.cget("text"))
        self.assertIn("0x00", app.fault_status.cget("text"))
        link = app.can_transport
        link.query_status.side_effect = lambda: app.rx_queue.put(
            ("can_frame", replace(IDLE, received_at=time.monotonic())))
        with patch("easymotor.features.fault_recovery.messagebox.askyesno", return_value=True):
            app.clear_fault_button.invoke()
        self.assertTrue(app.clear_fault_button.instate(["disabled"]))
        deadline = time.monotonic() + 2.5
        while app.can_fault_latched and time.monotonic() < deadline:
            app.update()
            time.sleep(0.005)
        self.assertFalse(app.can_fault_latched)
        self.assertIn("Last fault", app.fault_status.cget("text"))
        self.assertEqual(app.last_fault_code, ("CAN Type 21", 2))
        self.assertEqual(link.query_status.call_count, 2)
        link.enable.assert_not_called()
        link.command_mit.assert_not_called()
        self.assertTrue(actions["enable"].instate(["!disabled"]))
        actions["enable"].invoke()
        link.enable.assert_called_once()
        app._handle_can_frame(MOTOR)
        app._poll_start_sequence()
        self.assertEqual(app.mci_state, 6)
        link.set_active_report.assert_called_with(False)

    @staticmethod
    def close_window(app):
        for timer in app.tk.splitlist(app.tk.call("after", "info")):
            app.tk.call("after", "cancel", timer)
        app._on_close()
