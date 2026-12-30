"""Operator acknowledgement of a host fault. Only status polls go on the bus."""

from __future__ import annotations

from dataclasses import dataclass
import time
from tkinter import messagebox

from easymotor.i18n import FAULT_RECOVERY_TEXT
from easymotor.protocols.can_motor import MODE_RESET, parse_fault_report, parse_feedback
from easymotor.theme import MUTED_TEXT, WARNING_TEXT


@dataclass
class _Check:
    target: tuple
    deadline: float
    requested_at: float | None = None
    samples: int = 0


class FaultRecovery:
    """Keep live reports separate from faults awaiting manual acknowledgement."""

    def __init__(self, app):
        self.app = app
        self.type21 = None
        self.serial_mci = None
        self.last = None
        self.unacknowledged = {}
        self.discovery_faults = {}
        self.check = None
        self.revision = 0
        self.result = ""

    def text(self, key, **fields):
        language = vars(self.app).get("language_var")
        english = language is not None and language.get() == "en"
        return FAULT_RECOVERY_TEXT[key][english].format(**fields)

    def record(self, source, code):
        if self.check:
            self.result = "new_fault"
            self.app._append_log("error", self.text(self.result) + "\n", "can")
        elif not vars(self.app).get("can_fault_latched"):
            self.result = ""
        self.cancel()
        self.app.can_fault_latched = True
        self.last = (source, code)
        uid = vars(self.app).get("can_uid")
        if uid is not None:
            self.unacknowledged[uid] = self.last

    def cancel(self):
        # Also invalidate a confirmation dialog running a nested Tk event loop.
        self.revision += 1
        self.check = None

    def reset_session(self):
        self.cancel()
        self.type21 = None
        self.discovery_faults.clear()
        self.last = None
        self.result = ""
        self.app.can_fault_latched = False
        self.app.fault_announced = False
        self.app._last_can_feedback = None
        self.app.mci_state = None

    def observe_discovery(self, frame):
        # A drive may report a fault only once, before its identity reply.
        feedback = parse_feedback(frame)
        report = parse_fault_report(frame)
        if feedback and feedback.faults:
            self.discovery_faults.setdefault(feedback.node_id, {})["CAN Type 2"] = feedback.faults
        if report:
            reports = self.discovery_faults.setdefault(report.node_id, {})
            if report.fault:
                reports["CAN Type 21"] = report.fault
            reports["live"] = report.fault

    def select(self, uid, node):
        if uid in self.unacknowledged:
            self.last = self.unacknowledged[uid]
            self.app.can_fault_latched = True
        reports = self.discovery_faults.get(node, {})
        self.type21 = reports.pop("live", None)
        for source, code in reports.items():
            self.record(source, code)
            self.app.report_fault_code(source, code, False)
        self.discovery_faults.clear()
        if self.app.can_fault_latched:
            self.app.mci_state = 10
        if self.serial_mci in (10, 11):
            self.record("RS485 MCI", self.serial_mci)
            self.app.mci_state = self.serial_mci

    def _target(self):
        app = self.app
        if (not app.can_fault_latched or not app._parameter_connection_ready()
                or app._motor_activity_active() or app.can_parameter_panel.busy
                or app.can_detection_active or app.can_node_change_pending is not None):
            return None
        return app.can_transport, app.can_transport.node_id, app.can_uid

    def render(self):
        app = self.app
        if self.check:
            status = self.text("checking")
        elif app.can_fault_latched:
            status = self.text("locked")
            if self.last:
                source, code = self.last
                status += f" · {source} 0x{code:02X}"
            if self.type21 is not None:
                status += f" · {self.text('live')} T21 0x{self.type21:02X}"
            if self.result:
                status += " · " + self.text(self.result)
        elif self.last:
            source, code = self.last
            status = f"{self.text('history')} · {source} 0x{code:02X}"
        else:
            status = ""
        app.fault_status.configure(text=status, foreground=WARNING_TEXT if app.can_fault_latched else MUTED_TEXT)
        app.clear_fault_button.configure(text=self.text("button"),
                                         state="normal" if not self.check and self._target() else "disabled")

    def request(self):
        if self.check:
            return
        target = self._target()
        title = self.text("button")
        if not target:
            messagebox.showwarning(title, self.text("busy"), parent=self.app)
            return
        if self.type21 or self.serial_mci not in (None, 0):
            reason = self.text("type21", word=self.type21) if self.type21 else self.text("serial")
            messagebox.showwarning(title, reason, parent=self.app)
            return
        revision = self.revision
        if not messagebox.askyesno(title, self.text("confirm", node=target[1]),
                                   parent=self.app, default="no"):
            return
        if revision != self.revision or self._target() != target or self.serial_mci not in (None, 0):
            messagebox.showwarning(title, self.text("changed"), parent=self.app)
            return
        check = self.check = _Check(target, time.monotonic() + 2.0)
        self.result = ""
        self.app._update_control_state()
        self.app.after(2000, lambda: self._fail(check, "timeout"))
        self._poll(check)

    def _valid(self, check):
        if self.check is not check:
            return False
        if time.monotonic() >= check.deadline:
            self._fail(check, "timeout")
            return False
        if self._target() != check.target or self.type21 or self.serial_mci not in (None, 0):
            self._fail(check, "changed")
            return False
        return True

    def _poll(self, check):
        if not self._valid(check):
            return
        try:
            check.requested_at = time.monotonic()
            self.app.can_transport.query_status()
        except (ValueError, RuntimeError, OSError) as exc:
            self._fail(check, "failed", str(exc))

    def _fail(self, check, reason, detail=""):
        if self.check is not check:
            return
        self.cancel()
        self.result = reason
        self.app._append_log("error", f"{self.text(reason)} {detail}\n", "can")
        self.app._update_control_state()

    def receive(self, feedback, received_at):
        check = self.check
        if check is None or not self._valid(check):
            return
        if feedback.node_id != check.target[1]:
            return
        if feedback.mode != MODE_RESET or feedback.faults or abs(feedback.velocity_rad_s) > 0.05:
            self._fail(check, "unsafe")
            return
        if (check.requested_at is None or received_at is None
                or not check.requested_at <= received_at <= time.monotonic()
                or time.monotonic() - received_at > 0.5):
            return
        check.samples += 1
        if check.samples == 1:
            # Ignore duplicate reports until a second, spaced-out poll has been sent.
            check.requested_at = None
            self.app.after(300, lambda: self._poll(check))
            return
        self.cancel()
        self.unacknowledged.pop(check.target[2], None)
        self.app.can_fault_latched = False
        self.app.fault_announced = False
        self.app._append_log("event", self.text("done") + "\n", "can")
        self.app._operation_log("event", f"CAN ID {check.target[1]} · {self.text('done')}\n")
