"""FAW output-shaft Kt fitting and verified, IDLE-only CAN calibration."""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
import struct
import tkinter as tk
from tkinter import messagebox, ttk

from easymotor.i18n import TORQUE_CALIBRATION_TEXT as _TEXT
from easymotor.protocols.can_motor import CanFrame, MODE_RESET, make_id, parse_feedback, split_id
from easymotor.services.speed_trace import IQ_PER_CODE
from easymotor.theme import BACKGROUND, MUTED_TEXT, PRIMARY, WARNING_TEXT

CAP, WORD, SEQUENCE = 0x70B0, 0x70B1, 0x70B2
POS, NEG, ENABLED = 0x7030, 0x7031, 0x7032
MOTOR, ACTIVE, SAVED = 0x7040, 0x7050, 0x7051
REGISTERS = (MOTOR, CAP, ACTIVE, SAVED, ENABLED, POS, NEG, WORD, SEQUENCE)
SIGNATURE = 0x4B540101
# Firmware normalizes its current counts to the FAW build's 1 mOhm base.
ARMS_PER_COUNT = IQ_PER_CODE / math.sqrt(2.0)
UNIT = "N·m/Arms"


def _number(text):
    try:
        n = float(text)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("number") from None
    if not math.isfinite(n):
        raise ValueError("number")
    return n


def output_preview(motor_kt, percent):
    kt, efficiency = _number(motor_kt), _number(percent)
    estimate = kt * 18 * efficiency / 100
    if not 0 < efficiency <= 100 or not 0 < estimate < math.inf:
        raise ValueError("motor")
    return estimate


@dataclass(frozen=True)
class Fit:
    word: int
    max_error: float
    relative_error: float
    counts: tuple[int, int]


def fit_samples(samples: str, baseline) -> Fit:
    """Fit signed torque vs. equivalent phase RMS through the measured tare.

    The offset only corrects the bench readings. The firmware never applies
    a current offset at zero demand. Report residuals after quantization.
    """
    zero = _number(baseline)
    groups = ([], [])
    for line in samples.splitlines():
        if not line.strip():
            continue
        cells = re.split(r"\s*[,，;]\s*|\s+", line.strip())
        if len(cells) != 2:
            raise ValueError("number")
        peak, torque = map(_number, cells)
        net = torque - zero
        if not 0 < abs(peak) <= 50 * math.sqrt(2) or not math.isfinite(net):
            raise ValueError("peak")
        if peak * net <= 0:
            raise ValueError("sign")
        groups[int(peak < 0)].append((peak / math.sqrt(2), net))

    word = 0
    max_error = relative_error = 0.0
    for i, points in enumerate(groups):
        if len({round(x, 6) for x, _ in points}) < 2:
            raise ValueError("count")
        slope = sum(x*y for x, y in points) / sum(x*x for x, _ in points)
        if not 0.036 - 1e-10 <= slope <= 3.523 + 1e-10:
            raise ValueError("range")
        code = round(slope * 1000)
        word |= code << (16*i)
        for x, y in points:
            error = abs(y - x * code / 1000)
            max_error = max(max_error, error)
            relative_error = max(relative_error, error / abs(y))
    return Fit(word, max_error, relative_error, (len(groups[0]), len(groups[1])))


def unpack_kt(word):
    return (word & 0xffff) / 1000, (word >> 16) / 1000


def active_kt(values):
    if values[ENABLED]:
        return tuple(values[k] / ARMS_PER_COUNT for k in (POS, NEG))
    return (((values[ACTIVE] >> 1) & 4095) * 0.01,) * 2


def _validate(values):
    if values[ACTIVE] >> 27 != 6 or values[ENABLED] not in (0, 1):
        raise ValueError("unsupported")
    if values[ENABLED]:
        if not all(0.001 - 1e-8 <= values[k] <= 0.1 + 1e-8 for k in (POS, NEG)):
            raise ValueError("mismatch")
        if any(abs(a-b) > 0.00051 for a, b in zip(active_kt(values), unpack_kt(values[WORD]))):
            raise ValueError("mismatch")
    elif values[WORD]:
        raise ValueError("mismatch")


class CalibrationTransaction:
    """A write is emitted once, after a fresh device and settings check."""

    def __init__(self, node, host, original=None, request=None):
        if request is not None:
            if not original or set(original) != set(REGISTERS):
                raise ValueError("first")
            if original[SAVED] != original[ACTIVE]:
                raise ValueError("pending")
            if request == 0:
                if not (original[ACTIVE] >> 1) & 4095:
                    raise ValueError("no_nominal")
            elif not 0 < request < 2**32 or not all(0.036 <= x <= 3.523 for x in unpack_kt(request)):
                raise ValueError("range")
        self.node, self.host = node, host
        self.original, self.request = original, request
        self.pending = list(REGISTERS)
        self.values = {}
        self.written = False

    def read(self):
        return CanFrame(make_id(17, self.host, self.node), struct.pack("<H6x", self.pending[0]))

    def accept(self, frame):
        index, reserved, raw = struct.unpack("<HHI", frame.data)
        if reserved or split_id(frame.arbitration_id)[1] >> 8:
            raise ValueError("unsupported" if index in (CAP, MOTOR) else "io")
        if (index == MOTOR and raw != 0x46415701) or (index == CAP and raw != SIGNATURE):
            raise ValueError("unsupported")
        self.values[index] = struct.unpack_from("<f", frame.data, 4)[0] if index in (POS, NEG) else raw
        self.pending.pop(0)
        if self.pending:
            return None
        _validate(self.values)
        if self.request is None:
            return None
        if self.written:
            # Equal RAM values alone do not prove that a Flash commit occurred.
            if (self.values[SEQUENCE] != (self.original[SEQUENCE] + 1) % (1 << 32)
                    or self.values[WORD] != self.request or self.values[ENABLED] != int(bool(self.request))
                    or any(self.values[k] != self.original[k] for k in (ACTIVE, SAVED))):
                raise ValueError("mismatch")
            if self.request and any(abs(a-b) > 1e-5 for a, b in
                                    zip(active_kt(self.values), unpack_kt(self.request))):
                raise ValueError("mismatch")
            return None
        if self.values != self.original:
            raise ValueError("changed")
        self.written = True
        self.pending = list(REGISTERS)
        self.values = {}
        return CanFrame(make_id(18, self.host, self.node), struct.pack("<H2xI", WORD, self.request))


class TorqueCalibration:
    """Non-modal, no enable or motion requests. Transport identifies the node and UID."""

    def __init__(self, parent, language, transport, ready, changed):
        self.parent, self.language = parent, language
        self.target, self.ready, self.changed = transport, ready, changed
        self.window = self.timer = self.device = self.tx = None
        self.values = {}
        self.awaiting = False
        self.status = "first"
        self.result = self.source = None

    @property
    def busy(self):
        return self.tx is not None

    def _t(self, key):
        return _TEXT[key][self.language() == "en"]

    def open(self):
        if self.window is not None:
            self.window.deiconify()
            self.window.lift()
            self.refresh_language()
            return
        self.window = tk.Toplevel(self.parent, background=BACKGROUND)
        self.window.transient(self.parent.winfo_toplevel())
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.labels = []

        def text(widget, key):
            self.labels.append((widget, key))
            return widget

        def label(frame, key):
            return text(ttk.Label(frame), key)

        def button(frame, key, command):
            return text(ttk.Button(frame, command=command), key)

        def row(frame):
            group = ttk.Frame(frame)
            group.pack(fill="x", pady=3)
            return group

        box = ttk.Frame(self.window, padding=14)
        box.pack(fill="both", expand=True)
        current = row(box)
        self.read_button = button(current, "read_settings", self.begin)
        self.read_button.pack(side="right")
        self.active = ttk.Label(current, foreground=PRIMARY, wraplength=585)
        self.active.pack(side="left")
        self.message = ttk.Label(box, wraplength=735)
        self.message.pack(fill="x", pady=(0, 6))

        estimate = text(ttk.LabelFrame(box, padding=8), "preview")
        estimate.pack(fill="x", pady=(0, 8))
        line = row(estimate)
        label(line, "motor_kt").pack(side="left")
        self.motor_kt = tk.StringVar(self.window)
        self.efficiency = tk.StringVar(self.window)
        self.kt = ttk.Entry(line, textvariable=self.motor_kt, width=8)
        self.kt.pack(side="left", padx=6)
        label(line, "efficiency").pack(side="left")
        self.eff = ttk.Entry(line, textvariable=self.efficiency, width=6)
        self.eff.pack(side="left", padx=6)
        self.estimate = ttk.Label(line)
        self.estimate.pack(side="left")
        for variable in (self.motor_kt, self.efficiency):
            variable.trace_add("write", self._preview)
        self._preview()

        measured = text(ttk.LabelFrame(box, padding=8), "measured")
        measured.pack(fill="both", expand=True)
        hint = label(measured,
            "hint")
        hint.configure(wraplength=725, foreground=MUTED_TEXT)
        hint.pack(anchor="w")
        line = row(measured)
        label(line, "tare").pack(side="left")
        self.zero = ttk.Entry(line, width=10)
        self.zero.pack(side="left", padx=6)
        self.zero.bind("<KeyRelease>", self._invalidate)
        button(line, "fit", self.fit).pack(side="right")
        label(measured, "columns").pack(anchor="w")
        line = ttk.Frame(measured)
        line.pack(fill="both", expand=True, pady=5)
        self.samples = tk.Text(line, height=6, width=70, wrap="none", undo=True)
        bar = ttk.Scrollbar(line, command=self.samples.yview)
        bar.pack(side="right", fill="y")
        self.samples.configure(yscrollcommand=bar.set)
        self.samples.pack(side="left", fill="both", expand=True)
        self.samples.bind("<<Modified>>", self._invalidate)
        self.result_text = ttk.Label(measured, wraplength=725)
        self.result_text.pack(fill="x")
        actions = row(box)
        self.restore = button(actions, "restore", lambda: self.confirm(True))
        self.restore.pack(side="left")
        self.save = button(actions, "save", self.confirm)
        self.save.pack(side="right")
        self.refresh_language()

    def close(self):
        self.window.destroy()
        self.window = self.result = self.source = None
        self.cancel()

    def _preview(self, *_):
        if not self.motor_kt.get().strip() or not self.efficiency.get().strip():
            self.estimate.configure(text="=  —")
            return
        try:
            estimate = output_preview(self.motor_kt.get(), self.efficiency.get())
            self.estimate.configure(text=f"=  {estimate:.4g} {UNIT}", foreground=PRIMARY)
        except ValueError:
            self.estimate.configure(text=self._t("invalid"), foreground=WARNING_TEXT)

    def _inputs(self):
        return self.samples.get("1.0", "end-1c"), self.zero.get()

    def _invalidate(self, event=None):
        if self.samples.edit_modified():
            self.samples.edit_modified(False)
        if self.result and self.source != self._inputs():
            self.result = None
            self._show_fit()
            self.refresh_state()

    def fit(self):
        self.result = None
        self.source = self._inputs()
        try:
            self.result = fit_samples(*self.source)
        except ValueError as exc:
            self.result_text.configure(text=self._t(str(exc)), foreground=WARNING_TEXT)
        else:
            self._show_fit()
        self.refresh_state()

    def _show_fit(self):
        if self.result is None:
            self.result_text.configure(text=self._t("awaiting"), foreground=MUTED_TEXT)
            return
        fit = self.result
        summary = self._format_pair(*unpack_kt(fit.word))
        summary += self._t("max_residual") + f"{fit.max_error:.4g} N·m"
        summary += self._t("max_relative") + f"{fit.relative_error:.1%}"
        warn = fit.relative_error > 0.10
        if warn:
            summary += self._t("high_error")
        self.result_text.configure(text=summary, foreground=WARNING_TEXT if warn else PRIMARY)

    def _format_pair(self, pos, neg):
        return self._t("pair").format(pos=pos, neg=neg) + "  " + UNIT

    def refresh_language(self):
        if self.window is None:
            return
        self.window.title(self._t("title"))
        for widget, key in self.labels:
            widget.configure(text=self._t(key))
        self._preview()
        self._show_fit()
        self.refresh_state()

    def refresh_state(self):
        if self.window is None:
            return
        if self.device is not None and self.device != self.target():
            self.cancel("io")
            return
        available = not self.busy and self.ready()
        self.read_button.configure(state="normal" if available else "disabled")
        can_write = available and self.values and self.values[ACTIVE] == self.values[SAVED]
        self.restore.configure(state="normal" if can_write and self.values[ENABLED] else "disabled")
        self.save.configure(state="normal" if can_write and self.result else "disabled")
        if self.values:
            src = self._t("calibrated") if self.values[ENABLED] else self._t("overview")
            summary = f"CAN {self.device[2]}   {src}   " + self._format_pair(*active_kt(self.values))
        else:
            summary = self._t("empty")
        self.active.configure(text=summary)
        self.message.configure(text=self._t(self.status),
                               foreground=MUTED_TEXT if self.status in ("first", "read", "saved", "busy") else WARNING_TEXT)

    def confirm(self, restore=False):
        self.refresh_state()
        if not self.values or self.busy or not self.ready():
            return
        if restore:
            request = 0
            overview = ((self.values[ACTIVE] >> 1) & 4095) / 100
            if not overview:
                self.status = "no_nominal"
                self.refresh_state()
                return
            note = self._t("disable") + f" {overview:.2f} {UNIT}"
        else:
            if not self.result or self.source != self._inputs():
                self._invalidate()
                self.status = "refit"
                self.refresh_state()
                return
            request = self.result.word
            note = self.result_text.cget("text")
        note += self._t("confirm")
        note = (self._t("current") + self._format_pair(*active_kt(self.values))
                + "\n" + self._t("proposed") + note)
        device = self.device
        if (messagebox.askyesno(f"FAW CAN {device[2]}", note, parent=self.window, default="no")
                and self.device == device):
            self.begin(request)

    def begin(self, request=None):
        if self.busy or not self.ready() or self.target() is None:
            return
        if request is not None and self.target() != self.device:
            self.cancel("io")
            return
        self.device = self.target()
        _, _, node, host = self.device
        try:
            self.tx = CalibrationTransaction(node, host, self.values, request)
        except ValueError as exc:
            self.status = str(exc)
            self.refresh_state()
            return
        self.status = "busy"
        self.refresh_state()
        self.changed()
        self._read()

    def _cancel_timer(self):
        self.awaiting = False
        if self.timer is not None:
            self.parent.after_cancel(self.timer)
            self.timer = None

    def cancel(self, reason="first"):
        was_busy = self.busy
        if self.tx and self.tx.written and reason != "mismatch":
            reason = "unknown"
        self._cancel_timer()
        self.tx = self.device = None
        self.values = {}
        self.status = reason
        self.refresh_state()
        if was_busy:
            self.changed()

    def _send(self, frame):
        if not self.tx or self.device != self.target():
            self.cancel("io")
            return
        try:
            self.device[0].send(frame)
        except (OSError, RuntimeError, ValueError):
            self.cancel("io")

    def _read(self, attempt=1):
        self.timer = None
        if not self.tx:
            return
        if attempt > 3:
            self.cancel("timeout")
            return
        self.awaiting = True
        self.timer = self.parent.after(350, self._read, attempt + 1)
        self._send(self.tx.read())

    def receive(self, frame):
        tx = self.tx
        if tx is None:
            return False
        kind, source, dest = split_id(frame.arbitration_id)
        if dest != tx.host or source & 255 != tx.node:
            return False
        if kind in (2, 21):
            feedback = parse_feedback(frame, tx.host)
            if kind == 21 or not feedback or feedback.mode != MODE_RESET or feedback.faults:
                self.cancel("io")
            return False
        if kind != 17 or len(frame.data) != 8 or int.from_bytes(frame.data[:2], "little") != tx.pending[0]:
            return False
        if not self.awaiting:
            return True
        if self.target() != self.device:
            self.cancel("io")
            return True
        self._cancel_timer()
        try:
            write = tx.accept(frame)
        except ValueError as exc:
            self.cancel(str(exc))
            return True
        if write:
            self.timer = self.parent.after(100, self._read)
            self._send(write)
        elif tx.pending:
            self._read()
        else:
            self.values = tx.values
            self.status = "saved" if tx.written else "read"
            if self.values[ACTIVE] != self.values[SAVED]:
                self.status = "pending"
            self.tx = None
            self.refresh_state()
            self.changed()
        return True
