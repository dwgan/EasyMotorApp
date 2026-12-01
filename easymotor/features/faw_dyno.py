"""Engineering-mode FAW dynamometer panel."""
from collections import deque
import csv
from dataclasses import replace
from datetime import datetime
import io
import json
import math
import os
from pathlib import Path
import sys
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from uuid import uuid4
import zipfile

from easymotor.i18n import FAW_DYNO_TEXT as LABELS
from easymotor.protocols.can_motor import format_frame, split_id
from easymotor.version import __version__
from easymotor.services.faw_dyno import (
    DynoSession, MAX_IQ, MAX_LOCKED_IQ, MIN_IQ, MODES, SPEED, TORQUE, TRACKING, TestProfile,
)

CSV_HEADER = ("elapsed_s", "mode", "target_in_mode_units", "motor_rpm",
              "measured_iq_peak_A", "estimated_output_Nm", "inferred_output_rad",
              "phase_u_rms_A", "phase_v_rms_A", "phase_w_rms_A")


def _now():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


class FawDynoPanel(ttk.Frame):
    def __init__(self, parent, language, transport, ready, stop, changed, operation_log=None):
        super().__init__(parent, padding=12)
        self.language = language
        self.transport = transport
        self.ready = ready
        self.stop_motor = stop
        self.changed = changed
        self.operation_log = operation_log
        self.session = None
        self.timer_id = None
        self.mode = MODES[0]
        self.rows = []
        self.report = None
        self.report_rows = []
        self.log_context = deque(maxlen=25)
        self.firmware_lines = {}
        self.report_log_head = []
        self.report_log_tail = deque(maxlen=5000)
        self.report_log_count = 0
        self.log_until = 0
        self.next_sample = 0
        self.status_key = "empty"
        self.status = tk.StringVar()
        self.values = tk.StringVar(value="—")
        self.hint = tk.StringVar()
        self.rms_text = tk.StringVar(value="U / V / W RMS    —")
        self.labels = {}
        self.entries = {}
        self.fields = {}
        self.mode_label = ttk.Label(self)
        self.mode_label.grid(row=0, column=0, sticky="w")
        self.combo = ttk.Combobox(self, state="readonly", width=25)
        self.combo.grid(row=0, column=1, sticky="ew")
        self.combo.bind("<<ComboboxSelected>>", self._select_mode)
        ttk.Label(self, textvariable=self.hint, wraplength=640).grid(row=1, column=0, columnspan=4, sticky="w", pady=(6, 8))
        defaults = {"target": "0", "second": "0", "period": "2", "duration": "1",
                    "cap": "1", "acceleration": "300", "kp": "1", "kd": "0"}
        for i, (key, default) in enumerate(defaults.items()):
            row, col = 2 + i // 2, (i % 2) * 2
            self.labels[key] = ttk.Label(self)
            self.labels[key].grid(row=row, column=col, padx=(0 if col == 0 else 20, 8), pady=4, sticky="w")
            self.fields[key] = tk.StringVar(value=default)
            self.entries[key] = ttk.Entry(self, textvariable=self.fields[key], width=18)
            self.entries[key].grid(row=row, column=col+1, sticky="ew")
        self.apply_speed_button = ttk.Button(self, command=self.apply_speed)
        self.apply_speed_button.grid(row=2, column=2, columnspan=2, sticky="w", padx=20)
        buttons = ttk.Frame(self)
        buttons.grid(row=6, column=0, columnspan=4, sticky="w", pady=8)
        self.buttons = {}
        for i, (key, fn) in enumerate((("start", self.start), ("stop", self.stop_motor),
                                      ("export", self.export), ("diagnostics", self.export_diagnostics))):
            self.buttons[key] = ttk.Button(buttons, command=fn)
            self.buttons[key].grid(row=0, column=i, padx=(0, 8))
        ttk.Label(self, textvariable=self.status, wraplength=660).grid(row=7, column=0, columnspan=4, sticky="w")
        self.value_label = ttk.Label(self)
        self.value_label.grid(row=8, column=0, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Label(self, textvariable=self.values).grid(row=9, column=0, columnspan=4, sticky="w")
        ttk.Label(self, textvariable=self.rms_text).grid(row=10, column=0, columnspan=4, sticky="w")
        self.refresh_language()

    def _t(self, key):
        return LABELS[key][0 if self.language().startswith("zh") else 1]

    def _report(self, key, kind, detail=""):
        self.status_key = key
        message = self._t(key) if key in LABELS else key
        self.status.set(message)
        if self.operation_log is not None:
            self.operation_log(kind, f"FAW: {message}{detail}\n")

    def _select_mode(self, event=None):
        self.mode = MODES[self.combo.current()]
        # Targets never carry across changes in physical units.
        for key in ("target", "second"):
            self.fields[key].set("0")
        self.refresh_language()

    def refresh_language(self):
        self.mode_label.configure(text=self._t("mode"))
        self.combo.configure(values=[self._t(mode) for mode in MODES])
        self.combo.current(MODES.index(self.mode))
        mode = self.mode
        axis = ("speed_axis" if mode in SPEED else "torque_axis" if mode in TORQUE
                else "iq_axis" if mode == "locked" else "pos_axis")
        hint = ("speed_help" if mode in SPEED else "torque_help" if mode in TORQUE
                else "lock_help" if mode == "locked" else "pos_help")
        self.hint.set(self._t(hint) + "\n" + self._t("phase_trip_note"))
        for key, label in self.labels.items():
            visible = not (key in ("second", "period") and mode not in TRACKING
                           or key == "acceleration" and mode not in SPEED
                           or key in ("kp", "kd") and mode != "position_track")
            tag = ("peak_cap" if mode == "locked" else "phase_cap") if key == "cap" else key
            title = self._t(tag)
            if key in ("target", "second"):
                title += " (" + self._t(axis) + ")"
            label.configure(text=title)
            for widget in (label, self.entries[key]):
                widget.grid() if visible else widget.grid_remove()
        self.apply_speed_button.configure(text=self._t("apply_speed"))
        if mode == "speed":
            self.apply_speed_button.grid()
        else:
            self.apply_speed_button.grid_remove()
        for key, button in self.buttons.items():
            button.configure(text=self._t(key))
        self.value_label.configure(text=self._t("values"))
        if self.status_key in LABELS:
            self.status.set(self._t(self.status_key))
        self._enabled_state()

    def _enabled_state(self):
        busy = self.session is not None
        self.combo.configure(state="disabled" if busy else "readonly")
        live_speed = busy and self.mode == "speed" and self.session.phase == "run"
        self.apply_speed_button.configure(state="normal" if live_speed else "disabled")
        for key, entry in self.entries.items():
            editable = not busy or (live_speed and key == "target")
            entry.configure(state="normal" if editable else "disabled")
        self.buttons["start"].configure(state="disabled" if busy else "normal")
        self.buttons["export"].configure(state="normal" if self.rows and not busy else "disabled")
        self.buttons["diagnostics"].configure(state="normal" if self.report and not busy else "disabled")

    def apply_speed(self):
        session = self.session
        if session is None or session.phase != "run" or session.profile.mode != "speed":
            return
        try:
            updated = replace(session.profile, target=float(self.fields["target"].get()))
            updated.validate()
        except (ValueError, OverflowError):
            self.hint.set(self._t("invalid_live_speed"))
            return
        previous = session.profile.target
        session.profile = updated
        self.hint.set(self._t("speed_help") + "\n" + self._t("phase_trip_note"))
        if self.operation_log is not None and previous != updated.target:
            self.operation_log("event", f"FAW: Speed target {previous:g} -> {updated.target:g} motor rpm\n")

    def observe_log(self, channel, tag, timestamp, text):
        line = f"[{timestamp}] [{channel.upper()}] [{tag}] {text.rstrip()}\n"
        self.log_context.append(line)
        if channel == "rs485":
            for marker in ("ENGINEERING CONFIG:", "ENGINEERING source="):
                if marker in text:
                    self.firmware_lines[marker] = line.strip()
        if self.report and (self.report["ended_at"] is None or time.monotonic() <= self.log_until):
            self._record_line(line)

    def _record_line(self, line):
        self.report_log_count += 1
        if len(self.report_log_head) < 100:
            self.report_log_head.append(line)
        else:
            self.report_log_tail.append(line)

    def _begin_report(self):
        mode = self.mode
        keys = ["target", "duration", "cap"]
        if mode in TRACKING:
            keys.extend(("second", "period"))
        if mode in SPEED:
            keys.append("acceleration")
        if mode == "position_track":
            keys.extend(("kp", "kd"))
        self.report_rows = []
        self.report_log_head.clear()
        self.report_log_tail.clear()
        self.report_log_count = 0
        self.report = {
            "format_version": 1, "requested_at": _now(), "ended_at": None,
            "run_started_at": None, "run_elapsed_s": None, "reason": None,
            "mode": mode, "entered_settings": {key: self.fields[key].get() for key in keys},
            "target_unit": ("motor rpm" if mode in SPEED else "output Nm" if mode in TORQUE
                            else "Iq A peak" if mode == "locked" else "output rad"),
            "current_limit_unit": "Iq A peak" if mode == "locked" else "phase A RMS equivalent",
            "duration_period_unit": "s", "acceleration_unit": "motor rpm/s",
            "kp_unit": "Nm/rad", "kd_unit": "Nm s/rad",
            "app_version": __version__, "app_file": Path(
                sys.executable if getattr(sys, "frozen", False) else sys.argv[0]).name,
            "can_node_id": None, "can_host_id": None, "firmware_protocol_0x7040": None,
            "last_rs485_identity_before_start": list(self.firmware_lines.values()),
        }
        self.last_feedback_status = None
        for line in self.log_context:
            self._record_line("[before start] " + line)

    def _end_report(self, reason):
        if self.report is None or self.report["ended_at"] is not None:
            return
        self.report["ended_at"] = _now()
        self.report["reason"] = reason
        self.report["reason_display"] = self._t(reason) if reason in LABELS else reason
        if self.session is not None and self.session.start_time is not None:
            now = time.monotonic()
            session = self.session
            self.report["run_elapsed_s"] = round(now - session.start_time, 4)
            reader_time = getattr(session.transport, "node_feedback_received_at", None)
            self.report["last_type2_reader_age_ms"] = (
                round((now - reader_time) * 1000, 1)
                if isinstance(reader_time, (float, int)) and reader_time >= session.start_time else None)
            self.report["last_type2_ui_age_ms"] = round((now - session.last_feedback) * 1000, 1)
            self.report["last_motion_refresh_age_ms"] = (
                round((now - session.last_send) * 1000, 1) if session.last_send is not None else None)
        self.log_until = time.monotonic() + 3.0
        self._enabled_state()

    def start(self):
        if self.session:
            return
        self.refresh_language()
        self._begin_report()
        if not self.ready():
            self._end_report("cannot")
            self._report("cannot", "error")
            return
        locked = self.mode == "locked"
        entered_cap = self.fields["cap"].get()
        try:
            cap = float(entered_cap)
        except ValueError:
            cap = math.nan
        peak_cap = cap if locked else cap * math.sqrt(2)
        if not MIN_IQ <= peak_cap <= (MAX_LOCKED_IQ if locked else MAX_IQ):
            self.entries["cap"].focus_set()
            self.entries["cap"].selection_range(0, tk.END)
            reason = "peak_cap_invalid" if locked else "phase_cap_invalid"
            self._end_report(reason)
            self._report(reason,
                         "error", f" [{entered_cap}]")
            return
        try:
            value = lambda key: float(self.fields[key].get())
            profile = TestProfile(self.mode, value("target"),
                                  value("second") if self.mode in TRACKING else 0,
                                  value("period") if self.mode in TRACKING else 1, value("duration"),
                                  peak_cap,
                                  value("acceleration") if self.mode in SPEED else 1,
                                  value("kp") if self.mode == "position_track" else 0,
                                  value("kd") if self.mode == "position_track" else 0)
            self.session = DynoSession(self.transport(), profile, time.monotonic())
        except (ValueError, OverflowError) as exc:
            self._end_report(str(exc))
            self._report(str(exc), "error")
            return
        self.rows = []
        self.report_rows = self.rows
        self.report["can_node_id"] = self.session.node
        self.report["can_host_id"] = self.session.host
        self.values.set("—")
        self.rms_text.set("U / V / W RMS    —")
        self.next_sample = 0
        self._enabled_state()
        self.changed()
        self._tick()

    def _tick(self):
        self.timer_id = None
        session = self.session
        if session is None:
            return
        try:
            now = time.monotonic()
            if session.tick(now):
                self.finish("done")
                return
            self.status_key = session.phase
            self.status.set(self._t(session.phase))
            if session.start_time is not None and session.target is not None and now >= self.next_sample:
                elapsed = now - session.start_time
                torque = session.torque if session.calibrated else None
                readings = (session.target, session.velocity, session.iq, torque, session.position)
                rms = session.rms(now)
                self.rows.append((elapsed, self.mode, *readings, *rms))
                self.rms_text.set("U / V / W RMS    " + "  /  ".join(
                    "—" if v is None else f"{v:.3f} A" for v in rms))
                unit = ("rpm" if self.mode in SPEED else "N·m" if self.mode in TORQUE else
                        "A" if self.mode == "locked" else "rad")
                def fmt(number, suffix):
                    return "—" if number is None else f"{number:.3f} {suffix}"
                self.values.set(f"{elapsed:.2f} s    " + "  /  ".join(
                    fmt(number, suffix) for number, suffix in zip(readings, (unit, "rpm", "A", "N·m", "rad"))))
                self.next_sample = now + 0.1
            self.timer_id = self.after(20, self._tick)
        except (ValueError, OSError, RuntimeError) as exc:
            self.finish(str(exc))

    def receive(self, frame):
        if self.session is None:
            return False
        try:
            session = self.session
            kind, source, dest = split_id(frame.arbitration_id)
            if (source & 255) == session.node and dest == session.host and len(frame.data) == 8:
                if kind == 17:
                    self._record_line(f"[{_now()}] [CAN] {session.phase} RX {format_frame(frame)}\n")
                    if session.phase == "setup" and frame.data[:2] == b"\x40\x70" and source >> 8 == 0:
                        self.report["firmware_protocol_0x7040"] = f"0x{int.from_bytes(frame.data[4:8], 'little'):08X}"
                elif kind == 2 and source != self.last_feedback_status:
                    self.last_feedback_status = source
                    self._record_line(f"[{_now()}] [CAN] status RX {format_frame(frame)}\n")
            was_running = session.start_time is not None
            consumed = session.receive(frame, time.monotonic())
            if not was_running and session.start_time is not None:
                self.report["run_started_at"] = _now()
                self._enabled_state()
            return consumed
        except (ValueError, OSError, RuntimeError) as exc:
            self.finish(str(exc))
            return False

    def cancel(self, reason="stopped"):
        if self.timer_id is not None:
            self.after_cancel(self.timer_id)
            self.timer_id = None
        if self.session is not None:
            self._end_report(reason)
            self.session = None
            self.status_key = "stopped"
            self.status.set(self._t("stopped"))
            self._enabled_state()

    def finish(self, reason):
        self._end_report(reason)
        if self.session and self.session.configured:
            self.stop_motor()
        self.cancel()
        self._report(reason, "event" if reason == "done" else "error")
        self.changed()

    def export(self):
        dest = filedialog.asksaveasfilename(parent=self, defaultextension=".csv", filetypes=[("CSV", "*.csv")])
        if not dest:
            return
        try:
            with open(dest, "w", newline="", encoding="utf-8-sig") as output:
                writer = csv.writer(output)
                writer.writerow(CSV_HEADER)
                writer.writerows(self.rows)
        except OSError as exc:
            messagebox.showerror("CSV", str(exc), parent=self)

    def export_diagnostics(self):
        if not self.report or self.session is not None:
            return
        dest = filedialog.asksaveasfilename(
            parent=self, title=self._t("diagnostics"), defaultextension=".zip",
            initialfile=f"FAW_{self.report['mode']}_{self.report['requested_at'][:19].replace(':', '-')}.zip",
            filetypes=[("ZIP", "*.zip")])
        if not dest:
            return
        try:
            self._write_diagnostics(Path(dest))
        except OSError as exc:
            messagebox.showerror(self._t("diagnostics"), str(exc), parent=self)

    def _write_diagnostics(self, dest):
        samples = io.StringIO(newline="")
        writer = csv.writer(samples)
        writer.writerow(CSV_HEADER)
        writer.writerows(self.report_rows)
        omitted = self.report_log_count - len(self.report_log_head) - len(self.report_log_tail)
        gap = [f"[{omitted} intermediate log entries omitted]\n"] if omitted else []
        events = "".join([*self.report_log_head, *gap, *self.report_log_tail])
        metadata = dict(self.report, sample_count=len(self.report_rows), omitted_log_entries=omitted)
        # A write error must leave any previously exported file intact.
        path = dest.parent / f".faw-export-{uuid4().hex}.tmp"
        temporary = path.open("xb")
        try:
            with temporary, zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("run.json", json.dumps(metadata, ensure_ascii=False, indent=2))
                archive.writestr("samples.csv", samples.getvalue().encode("utf-8-sig"))
                archive.writestr("events.log", events)
            os.replace(path, dest)
        finally:
            path.unlink(missing_ok=True)
