import csv
import io
import json
from pathlib import Path
import struct
import tempfile
import tkinter as tk
import unittest
from unittest.mock import Mock, patch
import zipfile

from easymotor.features.faw_dyno import FawDynoPanel
from easymotor.protocols.can_motor import CanFrame, make_id


class FawDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        io_mock = Mock(node_id=127, host_id=253)
        self.panel = FawDynoPanel(self.root, lambda: "zh_CN", lambda: io_mock,
                                  lambda: True, lambda: self.panel.cancel(), Mock())
        self.addCleanup(self.panel.cancel)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dest = Path(temp.name) / "incident.zip"

    def read_zip(self):
        with patch("tkinter.filedialog.asksaveasfilename", return_value=str(self.dest)):
            self.panel.buttons["diagnostics"].invoke()
        with zipfile.ZipFile(self.dest) as archive:
            self.assertEqual(set(archive.namelist()), {"run.json", "samples.csv", "events.log"})
            metadata = json.loads(archive.read("run.json"))
            samples = list(csv.DictReader(io.StringIO(archive.read("samples.csv").decode("utf-8-sig"))))
            events = archive.read("events.log").decode()
        return metadata, samples, events

    def test_setup_rejection_has_no_sample_but_preserves_version_and_reason(self):
        panel = self.panel
        panel.observe_log("rs485", "rx", "12:34:56.789", "RX  ENGINEERING source=abcd")
        panel.start()
        self.assertTrue(panel.buttons["diagnostics"].instate(["disabled"]))
        response = CanFrame(make_id(17, 127 | 256, 253), struct.pack("<H2xI", 0x7040, 0))
        panel.receive(response)
        meta, samples, events = self.read_zip()
        self.assertEqual(meta["reason"], "Matching dynamometer firmware required (0x7040)")
        self.assertEqual(meta["sample_count"], 0)
        self.assertEqual(samples, [])
        self.assertEqual(meta["can_node_id"], 127)
        self.assertTrue(meta["app_file"])
        self.assertTrue(meta["app_version"])
        self.assertIn("ENGINEERING source=abcd", meta["last_rs485_identity_before_start"][0])
        self.assertIn("setup RX", events)

    def test_prepare_run_complete_then_invalid_input_keeps_incidents_separate(self):
        panel = self.panel
        panel.fields["target"].set("1000")
        panel.start()
        panel.receive(CanFrame(make_id(17, 127, 253), struct.pack("<H2xI", 0x7040, 0x46415701)))
        panel.rows.append((0.2, "speed", 1000, 998.5, None, None, None, None, None, None))
        panel.session.configured = True
        # The central Stop handler calls panel.cancel() during finish().
        panel.finish("done")
        panel.fields["target"].set("3000")
        meta, samples, events = self.read_zip()
        self.assertEqual(meta["entered_settings"]["target"], "1000")
        self.assertEqual(meta["firmware_protocol_0x7040"], "0x46415701")
        self.assertEqual(meta["reason"], "done")
        self.assertEqual(samples[0]["motor_rpm"], "998.5")
        panel.fields["cap"].set("99")
        panel.start()
        meta, samples, events = self.read_zip()
        self.assertEqual(meta["entered_settings"]["target"], "3000")
        self.assertEqual(meta["reason"], "phase_cap_invalid")
        self.assertEqual(meta["sample_count"], 0)
        self.assertFalse(samples)
        self.assertNotIn("setup RX", events)

    def test_capture_run_feedback_and_late_stop_but_exclude_later_connections(self):
        panel = self.panel
        panel.start()
        panel.session.phase = "run"
        panel.receive(CanFrame(make_id(17, 127, 253), struct.pack("<H2xf", 0x701B, 1.0)))
        panel.cancel("CAN disconnected")
        panel.observe_log("can", "event", "12:35:00", "stop acknowledgement")
        with patch("easymotor.features.faw_dyno.time.monotonic", return_value=panel.log_until + 1):
            panel.observe_log("can", "event", "12:45:00", "later connection")
        meta, _, events = self.read_zip()
        self.assertEqual(meta["reason"], "CAN disconnected")
        self.assertIn("run RX", events)
        self.assertIn("1B 70", events)
        self.assertIn("stop acknowledgement", events)
        self.assertNotIn("later connection", events)

    def test_export_denied_once_leaves_existing_archive_intact(self):
        self.panel.start()
        self.panel.cancel()
        self.panel._write_diagnostics(self.dest)
        original = self.dest.read_bytes()
        with patch.object(Path, "open", side_effect=PermissionError("access denied")) as create:
            with patch.object(Path, "unlink") as cleanup:
                with self.assertRaises(PermissionError):
                    self.panel._write_diagnostics(self.dest)
        create.assert_called_once_with("xb")
        cleanup.assert_not_called()
        self.assertEqual(self.dest.read_bytes(), original)
