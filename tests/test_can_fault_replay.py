"""Replay normal MIT and faulted CAN sequences with an in-memory transport."""

from queue import Queue
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, call, patch

from easymotor.protocols.can_motor import (
    CanFrame,
    MitCommand,
    build_active_report,
    build_demo_run_mode,
    build_enable,
    build_mit_control,
    encode_at_frame,
)
from easymotor.transports.usb_can import UsbCanMotorTransport
from easymotor_app import DemoPhase, EasyMotorApp


PAYLOAD = bytes.fromhex("80 00 80 00 80 00 00 FA")
IDLE = CanFrame(0x02007FFD, PAYLOAD)
ALIGNING = CanFrame(0x02407FFD, PAYLOAD)
MOTOR = CanFrame(0x02807FFD, PAYLOAD)
TYPE2_FAULT = CanFrame(0x02027FFD, PAYLOAD)
TYPE21_FAULT = CanFrame(0x15007FFD, bytes.fromhex("02 00 00 00 00 00 00 00"))
TYPE21_CLEAR = CanFrame(0x15007FFD, bytes(8))
TYPE21_WARNING = CanFrame(0x15007FFD, bytes.fromhex("00 00 00 00 02 00 00 00"))


def replay_app():
    app = object.__new__(EasyMotorApp)
    app.connected = True
    app.active_interface = "can"
    app.can_uid = 123
    app.can_transport = UsbCanMotorTransport(Queue(), node_id=127, serial_factory=Mock())
    app.can_transport.send = Mock()
    app.can_parameter_panel = Mock(busy=False)
    app.can_parameter_panel.handle_frame.return_value = False
    app.can_detection_active = False
    app.can_node_change_pending = None
    app.mci_state = 0
    app.can_fault_latched = app.can_active_report_enabled = False
    app.can_last_feedback_time = app.can_last_feedback_log_time = 0.0
    app._last_can_feedback = app.motor_temperature_c = None
    app.start_waiting = app.stop_pending = False
    app.motion_command_active = app.pulse_active = app.continuous_active = False
    app.pending_mit_single_command = app.pending_interactive_demo = app.interactive_demo = None
    app.demo_service = Mock(phase=DemoPhase.IDLE)
    app.demo_service.motor_ready.return_value = None
    app.language_var = Mock()
    app.language_var.get.return_value = "en"
    app.mit_bench_panel = Mock()
    app.can_command_refresher = Mock()
    app.mit_command_refresher = Mock()
    app.command_refresh_var = Mock()
    app.state_var = Mock()
    app.stop_motor = Mock()
    app._render_temperature_text = Mock()
    app._render_can_feedback = Mock()
    app._update_control_state = Mock()
    app._append_log = Mock()
    app._operation_log = Mock()
    return app


class CanFaultReplayTests(TestCase):
    def test_other_node_cannot_refresh_or_trip_mit_feedback_watchdog(self):
        transport = replay_app().can_transport

        def feed(frame, at):
            # Run the real AT decoder synchronously for one chunk, without opening a port.
            raw = encode_at_frame(frame)
            serial = Mock(in_waiting=len(raw))
            stop = Event()

            def read(length):
                if serial.read.call_count == 1:
                    return raw
                stop.set()
                return b""

            serial.read.side_effect = read
            with patch("easymotor.transports.usb_can.time.monotonic", return_value=at):
                transport._read_frames(serial, stop)
            self.assertEqual(transport.event_queue.get_nowait(), ("can_frame", frame))

        feed(CanFrame(0x02807EFD, PAYLOAD), 1.0)
        self.assertIsNone(transport.last_feedback_mode)
        self.assertEqual(transport.last_feedback_time, 0.0)
        feed(MOTOR, 2.0)
        feed(CanFrame(0x02007EFD, PAYLOAD), 3.0)
        self.assertEqual(transport.last_feedback_mode, 2)
        self.assertEqual(transport.last_feedback_time, 2.0)
        self.assertEqual(transport.node_feedback_received_at, 2.0)

    def test_only_target_can_finish_alignment_or_trigger_fault_stop(self):
        for frame in (
            CanFrame(0x02807EFD, PAYLOAD),
            CanFrame(0x02007EFD, PAYLOAD),
            CanFrame(0x02827EFD, PAYLOAD),
            CanFrame(0x15007EFD, TYPE21_FAULT.data),
            CanFrame(0x15007EFD, TYPE21_CLEAR.data),
        ):
            with self.subTest(frame=frame):
                app = replay_app()
                self.assertTrue(app.start_motor())
                app._handle_can_frame(ALIGNING)
                last = app._last_can_feedback
                received_at = app.can_last_feedback_time
                app.can_transport.send.reset_mock()
                app.mit_bench_panel.update_feedback.reset_mock()
                app.report_fault_code = Mock()
                app._handle_can_frame(frame)
                self.assertIs(app._last_can_feedback, last)
                self.assertEqual(app.can_last_feedback_time, received_at)
                self.assertEqual(app.mci_state, 2)
                self.assertTrue(app.start_waiting)
                self.assertTrue(app.can_active_report_enabled)
                self.assertFalse(app.can_fault_latched)
                app.stop_motor.assert_not_called()
                app.can_transport.send.assert_not_called()
                app.mit_bench_panel.update_feedback.assert_not_called()
                app.report_fault_code.assert_not_called()

    def test_clean_motor_feedback_finishes_alignment_and_permits_hold(self):
        app = replay_app()
        self.assertTrue(app.start_motor())
        app._handle_can_frame(ALIGNING)
        app._handle_can_frame(MOTOR)
        app._poll_start_sequence()
        self.assertEqual(app.mci_state, 6)
        self.assertFalse(app.start_waiting)
        self.assertFalse(app.can_active_report_enabled)
        self.assertEqual(app.can_transport.send.call_args_list, [
            call(build_active_report(True)), call(build_enable()), call(build_active_report(False)),
        ])
        app.can_transport.send.reset_mock()
        command = MitCommand()
        app._mit_start_hold(command)
        self.assertEqual(app.can_transport.send.call_args_list, [
            call(build_demo_run_mode(0)), call(build_mit_control(command, 127)),
        ])
        app.mit_command_refresher.start_mit.assert_called_once_with(app.can_transport, command)

    def test_warning_alone_does_not_latch_or_stop_a_running_motor(self):
        app = replay_app()
        app._handle_can_frame(MOTOR)
        app._handle_can_frame(TYPE21_WARNING)
        self.assertFalse(app.can_fault_latched)
        self.assertEqual(app.mci_state, 6)
        app.stop_motor.assert_not_called()

    def test_healthy_feedback_does_not_erase_a_previous_fault(self):
        for fault in (TYPE2_FAULT, TYPE21_FAULT):
            with self.subTest(fault=fault):
                app = replay_app()
                app._handle_can_frame(fault)
                for frame in (TYPE21_CLEAR, IDLE, ALIGNING, MOTOR):
                    app._handle_can_frame(frame)
                    self.assertTrue(app.can_fault_latched)
                    self.assertEqual(app.mci_state, 10)

    @patch("easymotor_app.messagebox")
    def test_latched_fault_blocks_enable_mode_and_motion(self, _dialogs):
        app = replay_app()
        with self.assertRaises(RuntimeError) as idle_error:
            app._mit_start_hold(MitCommand())
        app._handle_can_frame(TYPE21_FAULT)
        app._handle_can_frame(IDLE)
        app.can_transport.send.reset_mock()
        self.assertFalse(app.start_motor())
        self.assertFalse(app.start_waiting)
        for action in (app._mit_start_hold, app._mit_send_once):
            with self.subTest(action=action.__name__):
                with self.assertRaises(RuntimeError) as error:
                    action(MitCommand())
                self.assertTrue(str(error.exception).strip())
                self.assertNotEqual(str(error.exception), str(idle_error.exception))
        app.can_transport.send.assert_not_called()
        app.mit_command_refresher.start_mit.assert_not_called()
        self.assertIsNone(app.pending_mit_single_command)
