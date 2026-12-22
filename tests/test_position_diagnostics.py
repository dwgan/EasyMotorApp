import unittest
from types import SimpleNamespace
from easymotor.can_units import CanUnits
from easymotor.features.faw_dyno import FawDynoPanel, decode_timing, format_timing
from easymotor.services.faw_dyno import CanFrame, make_id


class PositionDiagnostics(unittest.TestCase):
    def test_timeout_does_not_infer_ts(self):
        result = decode_timing([0xD1040305, 24, 600, 0xFFFFFFFF, 305, 7720, 100])
        self.assertIsNone(result["settled_ms"])
        self.assertEqual(result["resets"], 4)
        text = format_timing(result, False, CanUnits.SI)
        for item in ("Settling timeout", "Drift", "Ts —", "7.720 s", "0.000100 rad"):
            self.assertIn(item, text)

    def test_extended_diagnostics(self):
        link = SimpleNamespace(node_id=127)
        session = SimpleNamespace(transport=link, node=127, host=253, _param=lambda index: None)
        panel = object.__new__(FawDynoPanel)
        panel.session = None
        panel.report = {}
        panel.transport = lambda: link
        panel.after = lambda *args: None
        panel.status = SimpleNamespace(get=lambda: "timeout")
        panel._render_timing = lambda: None
        pending = panel._diag_pending = (session, [])
        panel._read_diag(pending)
        for index, word in enumerate([0xD2000005, 10, 800, 0xffffffff, 200, 7000, 40,
                                      819, 2, 0xfffffffe, 0x030201], 0x7066):
            data = index.to_bytes(4, "little") + word.to_bytes(4, "little")
            self.assertTrue(panel.receive_diag(CanFrame(make_id(17, 127, 253), data)))
        result = panel.report["position_diagnostics"]
        self.assertEqual((result["clip_ms"], result["error_urad"], result["drift"]), (819, -2, 3))

    def test_read_after_stop(self):
        sent = []
        link = SimpleNamespace(node_id=127)
        session = SimpleNamespace(transport=link, node=127, host=253, _param=sent.append)
        panel = object.__new__(FawDynoPanel)
        panel.session = None
        panel.report = {}
        panel.transport = lambda: link
        panel.after = lambda *args: None
        panel.status = SimpleNamespace(get=lambda: "done")
        panel._render_timing = lambda: None
        pending = panel._diag_pending = (session, [])
        panel._read_diag(pending)
        for index, word in enumerate([0xD1000000, 10, 800, 810, 2000, 3310, 40], 0x7066):
            self.assertEqual(sent[-1], index)
            data = index.to_bytes(4, "little") + word.to_bytes(4, "little")
            self.assertFalse(panel.receive_diag(CanFrame(make_id(17, 126, 253), data)))
            self.assertTrue(panel.receive_diag(CanFrame(make_id(17, 127, 253), data)))
        self.assertIsNone(panel._diag_pending)
        panel._diag_timeout(pending, 0)
        self.assertEqual(panel.report["position_diagnostics"]["settled_ms"], 810)
