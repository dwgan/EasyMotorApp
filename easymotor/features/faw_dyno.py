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

from easymotor.can_units import CanUnits, convert_entry
from easymotor.features.dyno_graph import DynoGraph
from easymotor.i18n import FAW_DYNO_TEXT as LABELS
from easymotor.services.speed_steps import (
    MAX_STEPS, MAX_STEP_TOTAL, SPEED_STEP, SpeedStepError, read_speed_steps,
    validate_speed_steps, write_speed_steps_template,
)
from easymotor.protocols.can_motor import format_frame, split_id
from easymotor.version import __version__
from easymotor.features.performance_panel import PerformancePanel
from easymotor.services.performance import COLUMNS as PERF_FIELDS
from easymotor.services.faw_dyno import (
    DynoSession, DYNO_MOTORS, FAW, FAW_SHORT_LIMIT, HOLD_MODES, MIN_IQ, MODES,
    PLANNED_POSITION, POSITION, SPEED, TORQUE, TRACKING, ROTATING_IQ, TestProfile,
)

from easymotor.services.faw_overload import (
    HIGH_MODES, ID_PEAK, IQ_COMMAND, OVERLOAD, STATUS, TEMPERATURES, OverloadProfile,
    OverloadSession, SpeedOverloadProfile, decode_status,
)

CSV_HEADER = ("elapsed_s", "mode", "target_in_mode_units", "motor_rpm",
              "measured_iq_peak_A", "estimated_output_Nm", "inferred_output_rad",
              "phase_u_rms_A", "phase_v_rms_A", "phase_w_rms_A", "board_ntc_max_C")
PULSE_CSV = ("pulse_elapsed_ms", "pulse_state", "inhibit_bits", "measured_id_peak_A", "command_iq_peak_A",
             "ntc_1_C", "ntc_2_C", "ntc_3_C")
PI_CSV = ("pi_capture_request_s", "pi_sequence", "pi_motor_error_rpm",
          "pi_p_peak_A", "pi_i_peak_A", "pi_ff_peak_A", "pi_command_iq_peak_A",
          "pi_saturated", "pi_integrator_held")


def _now():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def decode_timing(words):
    flags, motion, first, settled, longest, elapsed, peak = words[:7]
    def ms(value):
        return None if value == 0xFFFFFFFF else value
    return dict(stop_code=flags & 255, last_limit=(flags >> 8) & 255,
                resets=(flags >> 16) & 255, motion_ms=ms(motion), first_ms=ms(first),
                settled_ms=ms(settled), longest_ms=longest, elapsed_ms=elapsed,
                overshoot_rad=peak / 1e6)


def format_timing(data, zh, units):
    def label(key):
        return LABELS["diag_" + key][int(not zh)]
    def pick(prefix, code):
        return label(prefix + str(code)) if "diag_" + prefix + str(code) in LABELS else str(code)
    def seconds(key):
        value = data[key]
        return "—" if value is None else f"{value / 1000:.3f} s"
    details = []
    if data["stop_code"]:
        details.append(label("cause") + pick("stop", data["stop_code"]))
    if data["last_limit"]:
        details.append(label("limit") + pick("limit", data["last_limit"]))
    labels = [label(key) for key in ("motion", "first", "ts", "hold", "elapsed")]
    times = [f"{label} {seconds(key)}" for label, key in zip(
        labels, ("motion_ms", "first_ms", "settled_ms", "longest_ms", "elapsed_ms"))]
    peak = units.from_rad(data["overshoot_rad"])
    details.append(label("peak") + f"{peak:.6f} {units.angle}")
    details.append(label("resets") + str(data["resets"]))
    return "   ".join(details) + "\n" + "   ".join(times)


class FawDynoPanel(ttk.Frame):
    def __init__(self, parent, language, transport, ready, stop, changed, operation_log=None):
        super().__init__(parent, padding=12)
        self.language = language
        self.units = CanUnits.ENGINEERING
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
        self._settings = {}
        self.fields = {}
        self.motor = FAW
        self.steps = []
        self.step_error = ""
        self._steps_valid = False
        self._graph_pending = False
        self.step_speed = tk.StringVar(value="0")
        self.step_duration = tk.StringVar(value="1")
        controls = self._make_controls()
        self.motor_label = ttk.Label(controls)
        self.motor_label.grid(row=0, column=2, sticky="w")
        model_actions = ttk.Frame(controls)
        model_actions.grid(row=0, column=3, sticky="w")
        self.motor_combo = ttk.Combobox(model_actions, state="readonly", width=8,
                                       values=[motor.name for motor in DYNO_MOTORS])
        self.motor_combo.pack(side="left")
        self.graph_button = ttk.Button(model_actions, command=self._toggle_graph)
        self.graph_button.pack(side="left", padx=(8, 0))
        self.motor_combo.current(0)
        self.motor_combo.bind("<<ComboboxSelected>>", self._select_motor)
        self.mode_label = ttk.Label(controls)
        self.mode_label.grid(row=0, column=0, sticky="w")
        self.combo = ttk.Combobox(controls, state="readonly", width=25)
        self.combo.grid(row=0, column=1, sticky="ew")
        self.combo.bind("<<ComboboxSelected>>", self._select_mode)
        ttk.Label(controls, textvariable=self.hint, wraplength=640).grid(row=1, column=0, columnspan=4, sticky="w", pady=(6, 8))
        defaults = {"target": "0", "second": "0", "period": "2", "duration": "1",
                    "cap": "1", "acceleration": "300", "kp": "1", "kd": "0",
                    "position_speed": "15", "position_acceleration": "30", "iq_slew": "1"}
        for i, (key, default) in enumerate(defaults.items()):
            row, col = 2 + i // 2, (i % 2) * 2
            self.labels[key] = ttk.Label(controls, wraplength=180)
            self.labels[key].grid(row=row, column=col, padx=(0 if col == 0 else 20, 8), pady=4, sticky="w")
            self.fields[key] = tk.StringVar(value=default)
            self.entries[key] = ttk.Entry(controls, textvariable=self.fields[key], width=18)
            self.entries[key].grid(row=row, column=col+1, sticky="ew")
        self.fields["overload_speed"] = tk.StringVar(value="0")
        self.entries["overload_speed"] = ttk.Entry(controls, textvariable=self.fields["overload_speed"], width=18)
        self.entries["overload_speed"].grid(row=3, column=1, sticky="ew")
        self.labels["overload_speed"] = ttk.Label(controls)
        self.labels["overload_speed"].grid(row=3, column=0, padx=(0, 8), pady=4, sticky="w")
        self.steps_frame = ttk.Frame(controls)
        self.steps_frame.grid(row=7, column=0, columnspan=4, sticky="ew", pady=(2, 2))
        self.steps_frame.columnconfigure(0, weight=1)
        step_form = ttk.Frame(self.steps_frame)
        step_form.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.steps_speed_label = ttk.Label(step_form)
        self.steps_speed_label.grid(row=0, column=0, padx=(0, 6), sticky="w")
        self.steps_speed_entry = ttk.Entry(step_form, textvariable=self.step_speed, width=10)
        self.steps_speed_entry.grid(row=0, column=1, padx=(0, 12), sticky="w")
        self.steps_duration_label = ttk.Label(step_form)
        self.steps_duration_label.grid(row=0, column=2, padx=(0, 6), sticky="w")
        self.steps_duration_entry = ttk.Entry(step_form, textvariable=self.step_duration, width=8)
        self.steps_duration_entry.grid(row=0, column=3, padx=(0, 12), sticky="w")
        self.step_add_button = ttk.Button(step_form, command=self.add_step)
        self.step_add_button.grid(row=0, column=4, sticky="w")
        self.steps_speed_entry.bind("<Return>", lambda _event: self.add_step())
        self.steps_duration_entry.bind("<Return>", lambda _event: self.add_step())
        self.steps_tree = ttk.Treeview(self.steps_frame, columns=("index", "speed", "duration"),
                                       show="headings", height=3, selectmode="extended")
        self.steps_tree.column("index", width=36, minwidth=30, anchor="center", stretch=False)
        self.steps_tree.column("speed", width=110, minwidth=70, anchor="e")
        self.steps_tree.column("duration", width=100, minwidth=70, anchor="e")
        self.steps_tree.grid(row=1, column=0, sticky="ew", pady=(4, 4))
        step_scroll = ttk.Scrollbar(self.steps_frame, orient="vertical", command=self.steps_tree.yview)
        step_scroll.grid(row=1, column=1, sticky="ns", pady=(4, 4))
        self.steps_tree.configure(yscrollcommand=step_scroll.set)
        self.steps_tree.bind("<Delete>", lambda _event: self.remove_steps())
        step_buttons = ttk.Frame(self.steps_frame)
        step_buttons.grid(row=2, column=0, columnspan=2, sticky="w")
        self.step_buttons = {}
        for index, (key, command) in enumerate((
                ("speed_step_remove", self.remove_steps), ("speed_step_clear", self.clear_steps),
                ("speed_step_import", self.import_steps), ("speed_step_template", self.export_step_template))):
            button = ttk.Button(step_buttons, command=command)
            button.grid(row=0, column=index, padx=(0, 8))
            self.step_buttons[key] = button
        self.confirmed = tk.BooleanVar(value=False)
        self.confirm = ttk.Checkbutton(controls, variable=self.confirmed, command=self._enabled_state)
        self.confirm.grid(row=7, column=0, columnspan=4, sticky="w")
        self.preview = ttk.Label(controls, foreground="#996000", wraplength=740)
        self.preview.grid(row=8, column=0, columnspan=4, sticky="w")
        self.apply_speed_button = ttk.Button(controls, command=self.apply_speed)
        self.apply_speed_button.grid(row=2, column=2, columnspan=2, sticky="w", padx=20)
        buttons = self.action_bar = ttk.Frame(controls)
        buttons.grid(row=9, column=0, columnspan=4, sticky="w", pady=8)
        self.buttons = {}
        for i, (key, fn) in enumerate((("start", self.start), ("stop", self.stop_motor),
                                      ("export", self.export), ("diagnostics", self.export_diagnostics),
                                      ("max_cap", self.use_max_cap))):
            self.buttons[key] = ttk.Button(buttons, command=fn)
            self.buttons[key].grid(row=0, column=i, padx=(0, 8))
        self.buttons["load_once"] = ttk.Button(buttons, command=self._load_once)
        self.buttons["load_once"].grid(row=0, column=5, padx=(0, 8))
        self.status_label = ttk.Label(controls, textvariable=self.status, wraplength=660)
        self.status_label.grid(row=10, column=0, columnspan=4, sticky="w")
        self._diag_pending = None
        self.on_sample = None
        self.performance = PerformancePanel(self, language)
        self.last_perf_sequence = None
        actions = ttk.Frame(buttons)
        actions.grid(row=1, column=0, columnspan=6, sticky="w", pady=(4, 0))
        self.performance_button = ttk.Button(actions, command=self.performance.open)
        self.performance_button.pack(side="left", padx=(0, 8))
        self.calibration_button = ttk.Button(actions)
        self.calibration_button.pack(side="left", padx=(0, 8))
        self.review_button = ttk.Button(actions, command=self._confirm_torque)
        self.kt_note = ttk.Label(buttons, wraplength=740, foreground="#805009")
        self.kt_note.grid(row=2, column=0, columnspan=6, sticky="w")
        self.kt_note.grid_remove()
        self.timing = tk.StringVar()
        ttk.Label(controls, textvariable=self.timing, wraplength=780).grid(
            row=15, column=0, columnspan=4, sticky="w")
        self.pi_text = tk.StringVar()
        self.last_pi_row = None
        self.pi_label = ttk.Label(controls, textvariable=self.pi_text, wraplength=780)
        self.pi_label.grid(row=16, column=0, columnspan=4, sticky="w")
        self.quality = tk.StringVar()
        ttk.Label(controls, textvariable=self.quality).grid(row=14, column=0, columnspan=4, sticky="w")
        self.value_label = ttk.Label(controls)
        self.value_label.grid(row=11, column=0, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Label(controls, textvariable=self.values).grid(row=12, column=0, columnspan=4, sticky="w")
        ttk.Label(controls, textvariable=self.rms_text).grid(row=13, column=0, columnspan=4, sticky="w")
        for key, field in self.fields.items():
            field.trace_add("write", self._cap_changed if key == "cap" else self._pulse_preview)
        for child in controls.winfo_children():
            if isinstance(child, ttk.Label):
                child.bind("<MouseWheel>", self._scroll_controls)
        self.graph = DynoGraph(self, self._t, lambda: self.rows, self._graph_sample,
                               lambda: (self.rows[-1][1] if self.rows else self.mode, self.units))
        self.graph_detached = False
        self._dock_command = self.register(self._close_graph)
        self.bind("<Configure>", self._layout_dyno, add="+")
        controls.bind("<Configure>", self._layout_dyno, add="+")
        self.refresh_language()

    def _make_controls(self):
        # Keep the step editor and control buttons reachable on short displays.
        self.rowconfigure(0, weight=1)
        self.columnconfigure(2, weight=1)
        style = ttk.Style(self)
        self.controls_view = tk.Canvas(self, borderwidth=0, highlightthickness=0,
                                       background=style.lookup("TFrame", "background") or "#f4f7fa",
                                       width=1, height=1)
        self.controls_view.grid(row=0, column=0, sticky="nsew")
        self.vscroll = ttk.Scrollbar(self, command=self.controls_view.yview)
        self.hscroll = ttk.Scrollbar(self, orient="horizontal", command=self.controls_view.xview)
        self.controls_view.configure(yscrollcommand=self.vscroll.set, xscrollcommand=self.hscroll.set)
        self.controls = ttk.Frame(self.controls_view)
        self.controls_view.create_window(0, 0, anchor="nw", window=self.controls)
        self.controls_view.bind("<MouseWheel>", self._scroll_controls)
        self.controls.bind("<MouseWheel>", self._scroll_controls)
        return self.controls

    def _scroll_controls(self, event):
        if self.vscroll.winfo_ismapped():
            self.controls_view.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def _layout_dyno(self, event=None):
        width = self.winfo_width() - 24
        height = self.winfo_height() - 24
        if width <= 1 or height <= 1:
            return
        cw, ch = self.controls.winfo_reqwidth(), self.controls.winfo_reqheight()
        if ch > height or (cw > width and ch > height - self.hscroll.winfo_reqheight()):
            self.vscroll.grid(row=0, column=1, sticky="ns")
            width -= self.vscroll.winfo_reqwidth()
        else:
            self.vscroll.grid_remove()
        if cw > width:
            self.hscroll.grid(row=1, column=0, sticky="ew")
        else:
            self.hscroll.grid_remove()
        self.controls_view.configure(width=max(1, min(width, cw)), scrollregion=(0, 0, cw, ch))
        if not self.graph_detached:
            if width - cw >= 480 and height >= 410:
                if not self.graph.winfo_manager():
                    self.graph.grid(row=0, column=2, sticky="nsew", padx=(14, 0))
                    self.graph.refresh()
            elif self.graph.winfo_manager() == "grid":
                self.graph.grid_remove()

    def _toggle_graph(self):
        if self.graph_detached:
            self._close_graph()
        else:
            self._open_graph()

    def _open_graph(self):
        if self.graph_detached:
            self.graph.lift()
            return
        # Reuse the same Tk frame, sample cache, zoom, selections and cursors.
        self.graph.grid_remove()
        self.tk.call("wm", "manage", self.graph)
        self.graph_detached = True
        self.tk.call("wm", "title", self.graph, self._t("graph_title"))
        self.tk.call("wm", "geometry", self.graph, "960x660")
        self.tk.call("wm", "minsize", self.graph, 480, 460)
        self.tk.call("wm", "protocol", self.graph, "WM_DELETE_WINDOW", self._dock_command)
        self.graph_button.configure(text=self._t("graph_dock"))
        self.graph.refresh()

    def _close_graph(self):
        if not self.graph_detached:
            return
        self.tk.call("wm", "forget", self.graph)
        self.graph_detached = False
        self.graph_button.configure(text=self._t("graph_popout"))
        self._layout_dyno()

    def _t(self, key):
        if self.units is CanUnits.SI and key + "_si" in LABELS:
            key += "_si"
        return LABELS[key][0 if self.language().startswith("zh") else 1]

    def set_units(self, units):
        if self.units == units:
            return
        for key in ("position_speed", "position_acceleration", "overload_speed"):
            convert_entry(self.fields[key], self.units.to_rpm, units.from_rpm)
        convert_entry(self.step_speed, self.units.to_rpm, units.from_rpm)
        convert_entry(self.fields["acceleration"], self._speed_ramp, units.from_rpm)
        for key in ("target", "second"):
            if self.mode in SPEED:
                convert_entry(self.fields[key], self.units.to_rpm, units.from_rpm)
            elif self.mode in POSITION or self.mode == PLANNED_POSITION:
                convert_entry(self.fields[key], self.units.to_rad, units.from_rad)
        self.units = units
        self.refresh_language()
        if self.rows:
            self._show_sample(self.rows[-1])

    def _input(self, key):
        value = float(self.fields[key].get())
        if key in ("target", "second"):
            if self.mode in POSITION or self.mode == PLANNED_POSITION:
                return self.units.to_rad(value)
            if self.mode not in SPEED:
                return value
        elif key not in ("acceleration", "position_speed", "position_acceleration", "overload_speed"):
            return value
        return self._speed_ramp(value) if key == "acceleration" else self.units.to_rpm(value)

    def _speed_ramp(self, value):
        rpm = self.units.to_rpm(value)
        if self.units is CanUnits.SI and math.isfinite(rpm):
            if 1 <= rpm <= self.motor.max_acceleration:
                return round(rpm)
        return rpm

    def _target_unit(self, mode):
        if mode in SPEED:
            return self.units.speed
        if mode in TORQUE:
            return "N·m"
        if mode == OVERLOAD:
            return "Arms"
        if mode == ROTATING_IQ:
            return "Apeak"
        return "A" if mode == "locked" else self.units.angle

    def _converted(self, row):
        elapsed, mode, target, velocity, iq, torque, position, *rms = row
        if mode in SPEED:
            target = self.units.from_rpm(target)
        elif mode in POSITION or mode == PLANNED_POSITION:
            target = self.units.from_rad(target)
        if velocity is not None:
            velocity = self.units.from_rpm(velocity)
        if position is not None:
            position = self.units.from_rad(position)
        return elapsed, mode, target, velocity, iq, torque, position, *rms

    def _show_sample(self, row):
        elapsed, mode, *values = self._converted(row)
        suffixes = (self._target_unit(mode), self.units.speed, "A", "N·m", self.units.angle)
        self.values.set(f"{elapsed:.2f} s    " + "  /  ".join(
            "—" if value is None else f"{value:.3f} {suffix}"
            for value, suffix in zip(values, suffixes)))

    def _write_samples(self, writer, rows):
        header = list(CSV_HEADER)
        mode = rows[0][1] if rows else self.mode
        header[2] = "target_" + self._target_unit(mode).replace("°", "deg").replace("/", "_").replace("·", "")
        header[3] = "motor_rpm" if self.units is CanUnits.ENGINEERING else "motor_rad_s"
        header[6] = "output_deg" if self.units is CanUnits.ENGINEERING else "output_rad"
        perf = bool(rows and isinstance(rows[0][-1], dict))
        extra = len(rows[0]) - len(CSV_HEADER) - int(perf) if rows else 0
        if mode == OVERLOAD or extra in (len(PULSE_CSV), len(PULSE_CSV) + len(PI_CSV)) or (
                not rows and (self.report or {}).get("high_current")):
            header.extend(PULSE_CSV)
        speed_data = mode in SPEED and rows and len(rows[0]) - int(perf) == len(header) + len(PI_CSV)
        if speed_data:
            header.extend(PI_CSV)
            if self.units is CanUnits.SI:
                header[header.index("pi_motor_error_rpm")] = "pi_motor_error_rad_s"
        if perf:
            header.extend("perf_" + key for key in PERF_FIELDS)
        writer.writerow(header)
        for row in rows:
            values = list(self._converted(row))
            sample = values.pop() if perf else None
            if speed_data:
                error = len(values) - len(PI_CSV) + PI_CSV.index("pi_motor_error_rpm")
                if values[error] is not None:
                    values[error] = self.units.from_rpm(values[error])
            if perf:
                values.extend(sample.get(key) for key in PERF_FIELDS)
            writer.writerow(values)

    def _status_text(self, key):
        if key in ("setup_mismatch", "retry_idle"):
            details = self._t("setup_details").format(**self.report["setup_events"][-1])
            return self._t(key) + "  " + details
        if key == "final_result":
            position = self.units.from_rad(self.report["final_position_rad"])
            error = self.units.from_rad(self.report["final_error_rad"])
            digits = 6 if self.units is CanUnits.SI else 4
            tolerance = self.units.from_rad(self.report["tolerance_rad"])
            result = self._t(key).format(verdict=self._t(self.report["verdict"]),
                                         tolerance=f"±{tolerance:.{digits}f} {self.units.angle}",
                                         position=f"{position:.{digits}f} {self.units.angle}",
                                         error=f"{error:+.{digits}f} {self.units.angle}")
            stats = self.report["hold_stats"]
            if stats is None:
                return result + "\n" + self._t("precision_missing")
            peak = self.units.from_rad(stats["peak_abs_rad"])
            mean = self.units.from_rad(stats["mean_rad"])
            span = self.units.from_rad(stats["peak_to_peak_rad"])
            return result + "\n" + self._t("precision_stats").format(
                peak=f"{peak:.{digits}f}", mean=f"{mean:+.{digits}f}",
                span=f"{span:.{digits}f}", unit=self.units.angle)
        if key not in LABELS:
            return key
        limit = {"speed_step_limit": MAX_STEPS, "speed_step_total": int(MAX_STEP_TOTAL),
                 "speed_step_acceleration": self.motor.max_acceleration,
                 "speed_step_speed_range": self.motor.max_rpm}.get(key, self._max_cap())
        return self._t(key).format(limit=limit)

    def _report(self, key, kind, detail=""):
        self.status_key = key
        message = self._status_text(key)
        self.status.set(message)
        if self.operation_log is not None:
            self.operation_log(kind, f"{self.motor.name}: {message}{detail}\n")

    def _available_modes(self):
        if self.motor == FAW:
            return (*MODES, OVERLOAD, ROTATING_IQ, SPEED_STEP)
        return tuple(mode for mode in (*MODES, SPEED_STEP) if mode != PLANNED_POSITION)

    def _max_cap(self):
        if self.mode == SPEED_STEP:
            return self.motor.current_limit(SPEED_STEP)
        if self.mode == ROTATING_IQ:
            return self.motor.phase_rms
        return FAW_SHORT_LIMIT if self.motor == FAW else self.motor.current_limit(self.mode)

    def _high_limit(self):
        if self.motor != FAW or self.mode in (OVERLOAD, ROTATING_IQ, SPEED_STEP):
            return False
        try:
            return self.motor.current_limit(self.mode) < float(self.fields["cap"].get()) <= FAW_SHORT_LIMIT
        except ValueError:
            return False

    def _cap_changed(self, *args):
        if self.session is None:
            self.confirmed.set(False)
            self.refresh_language()

    def _pulse_preview(self, *args):
        if self.mode == SPEED_STEP:
            self._render_step_preview()
            return
        high = self._high_limit()
        if self.mode != OVERLOAD and not high:
            return
        if args and self.session is None:
            self.confirmed.set(False)
            self.buttons["start"].configure(state="disabled")
        if high:
            try:
                cap = self._input("cap")
                duration = self._input("duration")
                if not cap <= FAW_SHORT_LIMIT:
                    message = self._t("high_limit_range")
                elif self.mode in HOLD_MODES and not 0.05 <= duration < 4.9995:
                    message = self._t("high_hold_range")
                elif self.mode not in HOLD_MODES and not 1 <= duration <= 5:
                    message = self._t("overload_duration_range")
                elif self.mode == "speed":
                    speed = self._high_speed_target()
                    output = self.units.from_rpm(speed / FAW.ratio)
                    message = self._t("high_speed_preview").format(
                        output=output, unit=self.units.speed, peak=cap * math.sqrt(2))
                elif self.mode == "locked":
                    message = self._t("high_locked_preview").format(peak=cap)
                else:
                    message = self._t("high_preview").format(peak=cap * math.sqrt(2))
            except (ValueError, OverflowError):
                message = "—"
            self.preview.configure(text=message)
            return
        try:
            output = self.units.from_rpm(self._input("overload_speed") / FAW.ratio)
            peak = self._input("target") * math.sqrt(2)
            if not math.isfinite(peak) or not math.isfinite(output):
                raise ValueError
        except ValueError:
            self.preview.configure(text="—")
            return
        self.preview.configure(text=self._t("overload_preview").format(output=output, unit=self.units.speed, peak=peak))

    def _step_error_text(self, error):
        if isinstance(error, SpeedStepError):
            values = dict(error.params)
            if error.key == "speed_step_ramp_time" and "minimum" in values:
                return self._t("speed_step_ramp_detail").format(**values)
            if error.key == "speed_step_speed_range":
                values["limit"] = self.motor.max_rpm
            elif error.key == "speed_step_limit":
                values["limit"] = MAX_STEPS
            elif error.key == "speed_step_total":
                values["limit"] = int(MAX_STEP_TOTAL)
            if error.key in LABELS:
                try:
                    return self._t(error.key).format(**values)
                except (KeyError, ValueError):
                    return self._t(error.key)
        return self._status_text(str(error))

    def _manual_step(self):
        try:
            speed = self.units.to_rpm(float(self.step_speed.get().strip()))
            duration = float(self.step_duration.get().strip())
        except (ValueError, OverflowError):
            raise SpeedStepError("speed_step_format") from None
        if not (math.isfinite(speed) and math.isfinite(duration)):
            raise SpeedStepError("speed_step_format")
        return validate_speed_steps((*self.steps, (speed, duration)), self.motor)[-1]

    def add_step(self):
        if self.session is not None:
            return
        try:
            step = self._manual_step()
        except (SpeedStepError, ValueError, OverflowError) as exc:
            self.step_error = self._step_error_text(exc)
            self._render_step_preview()
            self._enabled_state()
            return
        self.steps.append(step)
        self.step_error = ""
        self._render_steps()
        self._render_step_preview()
        children = self.steps_tree.get_children()
        if children:
            self.steps_tree.selection_set(children[-1])
            self.steps_tree.see(children[-1])
        self._enabled_state()

    def remove_steps(self):
        if self.session is not None:
            return
        selection = self.steps_tree.selection()
        if not selection:
            return
        indices = sorted((self.steps_tree.index(item) for item in selection), reverse=True)
        for index in indices:
            if 0 <= index < len(self.steps):
                self.steps.pop(index)
        self.step_error = ""
        self._render_steps()
        self._render_step_preview()
        self._enabled_state()

    def clear_steps(self):
        if self.session is not None:
            return
        self.steps.clear()
        self.step_error = ""
        self._render_steps()
        self._render_step_preview()
        self._enabled_state()

    def _render_steps(self):
        tree = getattr(self, "steps_tree", None)
        if tree is None:
            return
        tree.delete(*tree.get_children())
        for index, (rpm, duration) in enumerate(getattr(self, "steps", ()), 1):
            tree.insert("", "end", values=(index, f"{self.units.from_rpm(rpm):.6g}", f"{duration:.6g}"))

    def _render_step_preview(self):
        if getattr(self, "preview", None) is None or self.mode != SPEED_STEP:
            return
        self._steps_valid = False
        self.buttons["start"].configure(state="disabled")
        if self.step_error:
            self.preview.configure(text=self._t("speed_step_preview_bad").format(detail=self.step_error))
            return
        if not self.steps:
            self.preview.configure(text=self._t("speed_step_preview_empty"))
            return
        try:
            try:
                acceleration = self._input("acceleration")
            except (ValueError, OverflowError):
                raise SpeedStepError("speed_step_acceleration", limit=self.motor.max_acceleration) from None
            steps = validate_speed_steps(self.steps, self.motor, acceleration)
            try:
                cap = self._input("cap")
            except (ValueError, OverflowError):
                cap = math.nan
            if not MIN_IQ <= cap * math.sqrt(2) or not cap <= self._max_cap():
                raise SpeedStepError("phase_cap_invalid", limit=self._max_cap())
        except (SpeedStepError, ValueError, OverflowError, KeyError) as exc:
            self.preview.configure(text=self._t("speed_step_preview_bad").format(
                detail=self._step_error_text(exc)))
            return
        self._steps_valid = True
        if self.session is None:
            self.buttons["start"].configure(state="normal")
        total = math.fsum(duration for _, duration in steps)
        high = max(rpm for rpm, _ in steps)
        low = min(rpm for rpm, _ in steps)
        shown = lambda rpm: f"{self.units.from_rpm(rpm):.6g} {self.units.speed}"
        self.preview.configure(text=self._t("speed_step_preview").format(
            count=len(steps), total=total, high=shown(high), low=shown(low), cap=cap, limit=self._max_cap()))

    def import_steps(self):
        if self.session is not None:
            return
        path = filedialog.askopenfilename(
            parent=self, title=self._t("speed_step_import"),
            filetypes=[("Excel", "*.xlsx")])
        if not path or self.session is not None:
            return
        try:
            steps = read_speed_steps(path, self.motor)
        except SpeedStepError as exc:
            message = self._step_error_text(exc)
            self.step_error = message
            self._render_step_preview()
            self._enabled_state()
            messagebox.showerror(self._t("speed_step_import"), message, parent=self)
            return
        self.steps = list(steps)
        self.step_error = ""
        self._render_steps()
        self._render_step_preview()
        total = math.fsum(duration for _, duration in steps)
        message = self._t("step_excel_imported").format(count=len(steps), total=total)
        self.status.set(message)
        if self.operation_log is not None:
            self.operation_log("event", f"{self.motor.name}: {message}\n")
        self._enabled_state()

    def export_step_template(self):
        if self.session is not None:
            return
        dest = filedialog.asksaveasfilename(
            parent=self, title=self._t("speed_step_template"),
            defaultextension=".xlsx", initialfile="speed_steps_template.xlsx",
            filetypes=[("Excel", "*.xlsx")])
        if not dest:
            return
        try:
            write_speed_steps_template(dest)
        except OSError as exc:
            messagebox.showerror(self._t("speed_step_template"), str(exc), parent=self)
            return
        message = self._t("step_excel_template_saved")
        if self.operation_log is not None:
            self.operation_log("event", f"{self.motor.name}: {message}\n")
        messagebox.showinfo(self._t("speed_step_template"), message, parent=self)

    def _render_step_progress(self, session, elapsed):
        info = session.profile.step_info(elapsed)
        if info is None:
            return
        self.timing.set(self._t("speed_step_progress").format(
            index=info["index"], count=info["count"],
            target=self.units.from_rpm(info["motor_rpm"]), unit=self.units.speed,
            step_elapsed=info["step_elapsed"], step_duration=info["step_duration"],
            total_elapsed=info["total_elapsed"], total_duration=info["total_duration"]))

    def _graph_sample(self, row):
        elapsed, mode, target, velocity, iq, torque, position, *rest = self._converted(row[:len(CSV_HEADER)])
        rms = rest[:3]
        board = rest[3] if len(rest) > 3 else None
        values = {
            "speed": velocity, "target": target, "iq": iq, "torque": torque,
            "position": position,
            "u": rms[0] if len(rms) > 0 else None,
            "v": rms[1] if len(rms) > 1 else None,
            "w": rms[2] if len(rms) > 2 else None,
            "ntc": board,
        }
        units = {
            "speed": self.units.speed, "target": "Apeak" if mode == "locked" else self._target_unit(mode),
            "iq": "Apeak", "torque": "N·m", "position": self.units.angle,
            "u": "Arms", "v": "Arms", "w": "Arms", "ntc": "°C",
        }
        return elapsed, values, units

    def _load_once(self):
        session = self.session
        if not isinstance(session, OverloadSession):
            return
        self.buttons["load_once"].configure(state="disabled")
        try:
            if session.load_once(time.monotonic()):
                self.report["pulse_requested_at"] = _now()
                self._report("overload_sent", "event")
        except (ValueError, OSError, RuntimeError) as exc:
            self.finish(str(exc))

    def _high_speed_target(self):
        rpm = self._input("target")
        if self.units is CanUnits.SI and 100 <= abs(rpm) <= FAW.max_rpm:
            return round(rpm)
        return rpm

    def _remember_settings(self):
        if self.mode == OVERLOAD or self._high_limit():
            return
        self._settings[self.motor.name, self.mode] = (self.fields["cap"].get(), self.fields["duration"].get())

    def _select_motor(self, event=None):
        self._remember_settings()
        self.motor = DYNO_MOTORS[self.motor_combo.current()]
        self.fields["acceleration"].set(str(self.units.from_rpm(min(300, self.motor.max_acceleration))))
        if self.mode not in self._available_modes():
            self.mode = MODES[0]
        self.refresh_language()
        self._select_mode(restore=True)

    def use_max_cap(self):
        if self.session is None and self.mode not in (OVERLOAD, SPEED_STEP):
            cap = self._max_cap()
            self.fields["cap"].set(f"{cap:g}")

    def _select_mode(self, event=None, restore=False):
        if not restore:
            self._remember_settings()
        self.mode = self._available_modes()[self.combo.current()]
        self.controls_view.yview_moveto(0)
        self.controls_view.xview_moveto(0)
        self.kt_note.grid_remove()
        if self.report and self.mode != self.report["mode"] and OVERLOAD in (self.mode, self.report["mode"]):
            # Do not present the previous mode's data under different units.
            self.rows = []
            self.values.set("—")
            self.rms_text.set("U / V / W RMS    —")
            self.status_key = "empty"
            self.status_label.configure(foreground="")
            self.quality.set("")
        self.confirmed.set(False)
        self.fields["overload_speed"].set("0")
        saved_cap, duration = self._settings.get((self.motor.name, self.mode),
                                                 ("1", "2" if self.mode == PLANNED_POSITION else "30" if self.mode == ROTATING_IQ else "1"))
        self.fields["cap"].set(saved_cap)
        self.fields["duration"].set(duration)
        cap = self.motor.current_limit(self.mode)
        try:
            previous = float(self.fields["cap"].get())
        except ValueError:
            previous = 1.0
        if not math.isfinite(previous) or previous > cap or previous <= 0:
            self.fields["cap"].set(f"{min(1.0, cap):g}")
        # Targets never carry across changes in physical units.
        for key in ("target", "second"):
            self.fields[key].set("0")
        self.refresh_language()

    def refresh_language(self):
        self.performance.refresh_language()
        self.graph_button.configure(text=self._t("graph_dock" if self.graph_detached else "graph_popout"))
        if self.graph_detached:
            self.tk.call("wm", "title", self.graph, self._t("graph_title"))
        self.performance_button.configure(text=self._t("performance"))
        self.calibration_button.configure(text=self._t("calibrate_kt"))
        self.review_button.configure(text=self._t("review_confirm"))
        self.motor_label.configure(text=self._t("dyno_motor"))
        self.mode_label.configure(text=self._t("mode"))
        modes = self._available_modes()
        self.combo.configure(values=[self._t(mode) for mode in modes])
        self.combo.current(modes.index(self.mode))
        mode = self.mode
        axis = ("speed_axis" if mode in SPEED else "torque_axis" if mode in TORQUE
                else "iq_axis" if mode in ("locked", ROTATING_IQ) else "pos_deg_axis" if self.units is CanUnits.ENGINEERING else "pos_axis")
        hint = ("speed_help" if mode in SPEED else "torque_help" if mode in TORQUE
                else "lock_help" if mode == "locked" else "planned_position_help" if mode == PLANNED_POSITION else "pos_help")
        pulse = mode == OVERLOAD
        high = self._high_limit()
        speed_window = high and mode == "speed"
        step = mode == SPEED_STEP
        if step:
            explanation = self._t("speed_step_help").format(limit=self._max_cap())
        elif pulse:
            explanation = self._t("overload_help")
        elif mode == ROTATING_IQ:
            explanation = self._t("iq_help")
        elif speed_window:
            explanation = self._t("high_speed_help")
        elif high:
            explanation = self._t(hint).format(ratio=self.motor.ratio, limit=FAW_SHORT_LIMIT)
            budget_hint = ("high_plan_help" if mode == PLANNED_POSITION else
                           "high_hold_help" if mode == "position" else "high_motion_help")
            explanation += "\n" + self._t(budget_hint)
        else:
            explanation = self._t(hint).format(ratio=self.motor.ratio, limit=self._max_cap())
            explanation += "\n" + self._t("high_available" if self.motor == FAW else "phase_trip_note")
        self.hint.set(explanation)
        self.confirm.configure(text=self._t("high_confirm" if high else "overload_confirm"))
        self.steps_frame.grid() if step else self.steps_frame.grid_remove()
        # Keep Start and Stop above the variable-height list on short displays.
        self.action_bar.grid_configure(row=5 if step else 9, pady=3 if step else 8)
        self.status_label.grid_configure(row=6 if step else 10)
        self.preview.grid_configure(row=3 if step else 8)
        for widget in (self.preview, self.confirm):
            widget.grid() if pulse or high or (step and widget is self.preview) else widget.grid_remove()
        self.buttons["load_once"].grid() if pulse or speed_window else self.buttons["load_once"].grid_remove()
        self.buttons["max_cap"].grid_remove() if pulse or step else self.buttons["max_cap"].grid()
        self.steps_speed_label.configure(text=self._t("speed_step_speed"))
        self.steps_duration_label.configure(text=self._t("speed_step_duration"))
        self.step_add_button.configure(text=self._t("speed_step_add"))
        self.steps_tree.heading("index", text=self._t("speed_step_col_no"))
        self.steps_tree.heading("speed", text=self._t("speed_step_col_speed"))
        self.steps_tree.heading("duration", text=self._t("speed_step_col_duration"))
        for key, button in self.step_buttons.items():
            button.configure(text=self._t(key))
        self._render_steps()
        self._pulse_preview()
        for key, label in self.labels.items():
            visible = not (key == "overload_speed" and not pulse
                           or key == "iq_slew" and mode != ROTATING_IQ
                           or key == "cap" and pulse
                           or step and key not in ("cap", "acceleration")
                           or key in ("second", "period") and mode not in TRACKING
                           or key == "acceleration" and mode not in SPEED
                           or key in ("kp", "kd") and mode not in POSITION
                           or key in ("position_speed", "position_acceleration") and mode != PLANNED_POSITION)
            tag = ("peak_cap" if mode == "locked" else "phase_cap") if key == "cap" else key
            if key == "duration" and mode in ("position", PLANNED_POSITION):
                tag = "hold_time"
            if pulse and key in ("target", "duration"):
                tag = "overload_" + key
            if high and key == "duration":
                tag = "high_hold_time" if mode in HOLD_MODES else "overload_duration"
            title = self._t(tag).format(limit=self._max_cap())
            if not pulse and key in ("target", "second"):
                title += " (" + self._t(axis) + ")"
            label.configure(text=title)
            for widget in (label, self.entries[key]):
                widget.grid() if visible else widget.grid_remove()
        self.apply_speed_button.configure(text=self._t("apply_speed" if mode == "speed" else
                                                       "iq_apply" if mode == ROTATING_IQ else "apply_target"))
        if not high and mode in ("speed", "position", "torque", ROTATING_IQ):
            self.apply_speed_button.grid()
        else:
            self.apply_speed_button.grid_remove()
        for key, button in self.buttons.items():
            tag = key
            if key == "start":
                tag = "overload_enable" if pulse else "high_speed_start" if speed_window else "high_start" if high else key
            elif key == "load_once" and speed_window:
                tag = "high_load"
            button.configure(text=self._t(tag))
        self.value_label.configure(text=self._t("overload_values" if pulse else
                                                "planned_position_values" if mode == PLANNED_POSITION else "values"))
        if self.status_key in LABELS:
            self.status.set(self._status_text(self.status_key))
        self._render_timing()
        self._show_speed_trace(time.monotonic())
        self.graph.refresh_texts()
        self.graph.refresh()
        self._enabled_state()

    def _enabled_state(self):
        busy = self.session is not None
        self.performance_button.configure(state="normal" if self.motor == FAW else "disabled")
        self.calibration_button.configure(state="normal" if self.motor == FAW and not busy else "disabled")
        if busy and self.session.phase == "review":
            self.review_button.pack(side="left")
        else:
            self.review_button.pack_forget()
        pulse = self.mode == OVERLOAD
        self.buttons["max_cap"].configure(state="disabled" if busy or pulse else "normal")
        self.confirm.configure(state="disabled" if busy else "normal")
        can_load = isinstance(self.session, OverloadSession) and self.session.can_load(time.monotonic())
        self.buttons["load_once"].configure(state="normal" if can_load else "disabled")
        self.motor_combo.configure(state="disabled" if busy else "readonly")
        self.combo.configure(state="disabled" if busy else "readonly")
        live_target = (busy and not isinstance(self.session, OverloadSession)
                       and self.mode in ("speed", "position", "torque", ROTATING_IQ) and self.session.phase == "run")
        self.apply_speed_button.configure(state="normal" if live_target else "disabled")
        for key, entry in self.entries.items():
            editable = not busy or (live_target and key == "target")
            entry.configure(state="normal" if editable else "disabled")
        for widget in (self.steps_speed_entry, self.steps_duration_entry, self.step_add_button,
                       *self.step_buttons.values()):
            widget.configure(state="disabled" if busy else "normal")
        blocked = busy or ((pulse or self._high_limit()) and not self.confirmed.get())
        if self.mode == SPEED_STEP and not self._steps_valid:
            blocked = True
        self.buttons["start"].configure(state="disabled" if blocked else "normal")
        self.buttons["export"].configure(state="normal" if self.rows and not busy else "disabled")
        self.buttons["diagnostics"].configure(state="normal" if self.report and not busy else "disabled")

    def _confirm_torque(self):
        if self.session and self.session.phase == "review":
            self.session.reviewed = True
            self.review_button.pack_forget()

    def _display_kt(self, session):
        if self.mode not in TORQUE or not session.kt:
            return
        profile = session.profile
        requests = [session.torque_iq(profile.target)]
        if self.mode in TRACKING:
            requests.append(session.torque_iq(profile.second))
        text = self._t("kt_check").format(source=self._t("kt_cal" if session.calibrated else "kt_profile"),
                pos=session.kt[0], neg=session.kt[1], iq=" / ".join(f"{x:+.3f}" for x in requests),
                cap=profile.peak_cap)
        if any(abs(iq) > profile.peak_cap for iq in requests):
            text += " · " + self._t("kt_clip")
        self.kt_note.configure(text=text)
        self.kt_note.grid()

    def apply_speed(self):
        session = self.session
        if (session is None or isinstance(session, OverloadSession) or session.phase != "run"
                or session.profile.mode not in ("speed", "position", "torque", ROTATING_IQ)):
            return
        try:
            updated = replace(session.profile, target=self._input("target"))
            updated.validate()
            if updated.mode == ROTATING_IQ:
                session.request_iq(time.monotonic(), updated.target)
        except (ValueError, OverflowError) as exc:
            self.hint.set(self._t(str(exc) if str(exc) in LABELS else "invalid_target"))
            return
        previous = session.profile.target
        session.profile = updated
        self._display_kt(session)
        self.refresh_language()
        if self.operation_log is not None and previous != updated.target:
            convert = self.units.from_rpm if self.mode in SPEED else self.units.from_rad if self.mode in POSITION else float
            self.operation_log("event", f"{self.motor.name}: {self.mode} target {convert(previous):g} -> {convert(updated.target):g} {self._target_unit(self.mode)}\n")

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
        keys = ["cap"] if mode == SPEED_STEP else [
            "target", "duration", "overload_speed" if mode == OVERLOAD else "cap"]
        if mode in TRACKING:
            keys.extend(("second", "period"))
        if mode in SPEED:
            keys.append("acceleration")
        if mode == ROTATING_IQ:
            keys.append("iq_slew")
        if mode in POSITION:
            keys.extend(("kp", "kd"))
        if mode == PLANNED_POSITION:
            keys.extend(("position_speed", "position_acceleration"))
        self.report_rows = []
        self.report_log_head.clear()
        self.report_log_tail.clear()
        self.report_log_count = 0
        self.report = {
            "motor": self.motor.name, "gear_ratio": self.motor.ratio, "format_version": 1, "requested_at": _now(), "ended_at": None,
            "run_started_at": None, "run_elapsed_s": None, "reason": None,
            "mode": mode, "entered_settings": {key: self.fields[key].get() for key in keys},
            "target_unit": ("Iq A peak" if mode in ("locked", ROTATING_IQ) else
                            ("motor " if mode in SPEED else "output ") + self._target_unit(mode)),
            "current_limit_unit": "Iq A peak" if mode == "locked" else "phase A RMS equivalent",
            "duration_period_unit": "s",
            "acceleration_unit": "motor " + self.units.acceleration,
            "position_speed_unit": "motor " + self.units.speed if mode == PLANNED_POSITION else None,
            "kp_unit": "Nm/rad", "kd_unit": "Nm s/rad",
            "app_version": __version__, "app_file": Path(
                sys.executable if getattr(sys, "frozen", False) else sys.argv[0]).name,
            "can_node_id": None, "can_host_id": None, "firmware_protocol_0x7040": None,
            "last_rs485_identity_before_start": list(self.firmware_lines.values()),
        }
        if mode == SPEED_STEP:
            self.report.update(
                speed_step_count=len(self.steps),
                speed_step_total_s=math.fsum(duration for _, duration in self.steps),
                speed_steps=[dict(step=index, motor_rpm=rpm, duration_s=duration)
                             for index, (rpm, duration) in enumerate(self.steps, 1)])
        if self._high_limit():
            self.report.update(high_current=True, interlocks_confirmed=self.confirmed.get(),
                               run_mode=0x42 if mode == "speed" else HIGH_MODES[mode],
                               pulse_requested_at=None)
        if mode == OVERLOAD:
            self.report.update(target_unit="signed phase Arms equivalent", overload_speed_unit="motor " + self.units.speed,
                               interlocks_confirmed=self.confirmed.get(), pulse_requested_at=None)
        self.last_feedback_status = None
        for line in self.log_context:
            self._record_line("[before start] " + line)

    def _update_quality(self, session):
        stats = session.poll_stats.values()
        self.quality.set(self._t("can_quality").format(
            sum(item.requests for item in stats), sum(item.responses for item in stats),
            sum(item.retries for item in stats), sum(item.recovered for item in stats),
            max(item.max_wait_ms for item in stats)))

    def _delay_text(self, session, now, expired=False):
        names = {0x7043: "reject_read", 0x701B: "speed_read", 0x7047: "angle_read", 0x7063: "phase_read"}
        names.update({STATUS: "overload", 0x7085: "overload", **{i: "temperature_max" for i in TEMPERATURES}})
        details = []
        for index in session.delayed(now, 0.8 if expired else 0.5):
            name = self._t(names[index]) if index in names else "Iq"
            age = (now - session.last_param.get(index, session.start_time)) * 1000
            retries = max(0, session.poll_stats[index].attempts - 1)
            details.append(f"{name} 0x{index:04X} {age:.0f} ms ({self._t('retry_count')} {retries})")
        if not details:
            return ""
        return self._t("can_expired" if expired else "can_delayed") + "  " + ", ".join(details)

    def _end_report(self, reason):
        if self.report is None or self.report["ended_at"] is not None:
            return
        self.report["ended_at"] = _now()
        self.report["reason"] = reason
        if self.session is not None:
            if self.session.profile.mode == PLANNED_POSITION and reason != "final_result":
                self.report["verdict"] = "precision_incomplete" if reason == "precision_incomplete" else "precision_unverified"
            if isinstance(self.session, OverloadSession):
                self.report.update(pulse=self.session.pulse, inhibit_bits=self.session.inhibit,
                                   trigger_attempted=self.session.load_at is not None, fault_word=self.session.fault_word,
                                   last_ntc_C=[self.session.samples.get(i) for i in TEMPERATURES])
            self.report.update(startup_phase=self.session.phase, setup_events=self.session.setup_events,
                               enable_sent=self.session.enable_at is not None,
                               last_enable_mode=self.session.enable_mode)
        self.report["reason_display"] = self._status_text(reason)
        if isinstance(self.session, OverloadSession) and self.session.start_time is not None:
            temperature = self.session.board_temperature(time.monotonic())
            self.report["last_board_ntc_max_C"] = temperature
            if self.on_sample:
                self.on_sample()
        if self.session is not None and self.session.start_time is not None:
            now = time.monotonic()
            session = self.session
            self.report["run_elapsed_s"] = round(now - session.start_time, 4)
            if session.performance:
                self.report["performance"] = dict(supported=session.performance.supported,
                     snapshots=session.performance.count, discarded=session.performance.discarded,
                     manual_bus_V=session.performance.bus_v, output_kt_Nm_Arms=session.kt,
                     iq_load_at_s=None if session.iq_started is None else session.iq_started - session.start_time)
            if session.speed_trace is not None:
                self.report["speed_pi"] = dict(session.speed_trace.stats, supported=session.speed_trace.supported)
            self.report["can_polls"] = {f"0x{index:04X}": item.summary(now)
                                        for index, item in session.poll_stats.items()}
            self._update_quality(session)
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
        self._diag_pending = None
        self.timing.set("")
        self.quality.set("")
        self.status_label.configure(foreground="")
        if self.mode == SPEED_STEP and self.step_error:
            self._end_report(self.step_error)
            self._report(self.step_error, "error")
            return
        if not self.ready():
            self._end_report("cannot")
            self._report("cannot", "error")
            return
        high = self._high_limit()
        if (high or self.mode == OVERLOAD) and not self.confirmed.get():
            reason = "high_confirm" if high else "overload_confirm"
            self._end_report(reason)
            self._report(reason, "error")
            return
        if self.mode == OVERLOAD:
            try:
                profile = OverloadProfile(self._input("target"), self._input("overload_speed"),
                                          self._input("duration"), self.motor)
                session = OverloadSession(self.transport(), profile, time.monotonic())
            except (ValueError, OverflowError) as exc:
                self._end_report(str(exc))
                self._report(str(exc), "error")
                return
            self.report.update(motor_rpm=profile.motor_rpm, output_rpm=profile.motor_rpm / FAW.ratio,
                               target_iq_peak_A=profile.target * math.sqrt(2))
            self._begin_session(session)
            return
        locked = self.mode == "locked"
        entered_cap = self.fields["cap"].get()
        try:
            cap = float(entered_cap)
        except ValueError:
            cap = math.nan
        peak_cap = cap if locked else cap * math.sqrt(2)
        if not MIN_IQ <= peak_cap or not math.isfinite(cap) or cap > self._max_cap():
            self.entries["cap"].focus_set()
            self.entries["cap"].selection_range(0, tk.END)
            reason = "peak_cap_invalid" if locked else "phase_cap_invalid"
            self._end_report(reason)
            self._report(reason,
                         "error", f" [{entered_cap}]")
            return
        try:
            value = self._input
            if self.mode == SPEED_STEP:
                acceleration = value("acceleration")
                steps = validate_speed_steps(self.steps, self.motor, acceleration)
                total = math.fsum(duration for _, duration in steps)
                profile = TestProfile(SPEED_STEP, 0, 0, 1, total, peak_cap, acceleration, 0, 0,
                                      self.motor, steps=steps)
                session = DynoSession(self.transport(), profile, time.monotonic())
                self._begin_session(session)
                return
            if high and self.mode == "speed":
                profile = SpeedOverloadProfile(self._high_speed_target(), cap, value("duration"),
                                               value("acceleration"), self.motor)
                session = OverloadSession(self.transport(), profile, time.monotonic())
                self.report.update(motor_rpm=profile.motor_rpm, output_rpm=profile.motor_rpm / FAW.ratio,
                                   iq_peak_limit_A=peak_cap, window_ms=session.window_ms)
                self._begin_session(session)
                return
            planned = self.mode == PLANNED_POSITION
            target = value("target")
            if planned:
                if not -10 * math.tau <= target <= 10 * math.tau:
                    raise ValueError(self._t("position_target_range"))
                if not (3 <= value("position_speed") <= self.motor.max_rpm and
                        3 <= value("position_acceleration") <= self.motor.max_acceleration):
                    raise ValueError(self._t("position_rate_range"))
            profile = TestProfile(self.mode, target,
                                  value("second") if self.mode in TRACKING else 0,
                                  value("period") if self.mode in TRACKING else 1, value("duration"),
                                  peak_cap,
                                  value("acceleration") if self.mode in SPEED else 1,
                                  value("kp") if self.mode in POSITION else 0,
                                  value("kd") if self.mode in POSITION else 0, self.motor,
                                  position_speed_rad_s=math.radians(value("position_speed") * 6 / self.motor.ratio) if planned else 0,
                                  position_acceleration_rad_s2=math.radians(value("position_acceleration") * 6 / self.motor.ratio) if planned else 0,
                                  high_current=high,
                                  iq_slew=value("iq_slew") if self.mode == ROTATING_IQ else 1.0)
            if high:
                session = OverloadSession(self.transport(), profile, time.monotonic())
                self.report.update(iq_peak_limit_A=peak_cap, window_ms=session.window_ms)
            else:
                session = DynoSession(self.transport(), profile, time.monotonic())
        except (ValueError, OverflowError) as exc:
            self._end_report(str(exc))
            self._report(str(exc), "error")
            return
        self._begin_session(session)

    def _begin_session(self, session):
        self.last_perf_sequence = None
        self.kt_note.grid_remove()
        session.instrument(self.performance.manual_bus_v())
        if session.performance:
            self.performance.begin()
        self.session = session
        self.report["setup_events"] = session.setup_events
        self.rows = []
        self.report_rows = self.rows
        self.graph.clear()
        self.report["can_node_id"] = self.session.node
        self.report["can_host_id"] = self.session.host
        self.values.set("—")
        self.rms_text.set("U / V / W RMS    —")
        self.last_pi_row = None
        self._show_speed_trace(time.monotonic())
        self.next_sample = 0
        self._enabled_state()
        self.changed()
        self._tick()

    def _pulse_status(self, session, now):
        if session.motion:
            if session.load_at is not None and self.report.get("pulse_requested_at") is None:
                self.report["pulse_requested_at"] = _now()
            return "high_motion_run"
        ready = session.can_load(now)
        self.buttons["load_once"].configure(state="normal" if ready else "disabled")
        if session.load_at is None:
            if session.inhibit and session.inhibit & 8:
                return "overload_block8"
            if session.speed_window:
                return "high_speed_ready" if ready else "high_speed_wait"
            return "overload_ready" if ready else "overload_wait"
        if session.speed_window:
            return {3: "high_speed_up", 4: "high_speed_hold", 5: "high_speed_down"}.get(
                session.pulse["state"], "overload_sent")
        return {3: "overload_up", 4: "overload_hold", 5: "overload_down"}.get(
            session.pulse["state"], "overload_sent")

    def _pulse_sample(self, session, now):
        def shown(value):
            return "—" if value is None else f"{value:.2f}"
        ms = session.pulse["elapsed_ms"]
        direct, command = (session.sample(i, now) for i in (ID_PEAK, IQ_COMMAND))
        temperatures = [session.sample(i, now) for i in TEMPERATURES]
        self.timing.set(self._t("overload_telemetry").format(
            ms=ms, iq=shown(command), id=shown(direct), temp=" / ".join(map(shown, temperatures))))
        return ms, session.pulse["state"], session.inhibit, direct, command, *temperatures

    def _show_speed_trace(self, now):
        trace = self.session.speed_trace if self.session is not None else None
        if trace is None or self.session.start_time is None:
            self.pi_text.set("")
            self.pi_label.grid_remove()
            return
        self.pi_label.grid()
        trace.expire(now)
        sample = trace.latest
        if trace.supported is False:
            self.pi_text.set(self._t("pi_unavailable"))
        elif sample is None or now - self.session.start_time - sample.elapsed >= 2:
            self.pi_text.set(self._t("pi_wait"))
        else:
            self.pi_text.set(self._t("pi_snapshot").format(
                t=sample.elapsed, error=self.units.from_rpm(sample.error_rpm), unit=self.units.speed,
                p=sample.p, i=sample.i, ff=sample.ff, iq=sample.command,
                cap=self._t("pi_yes" if sample.saturated else "pi_no"),
                hold=self._t("pi_yes" if sample.held else "pi_no")))

    def _speed_sample(self, session, now):
        if session.speed_trace is None:
            return ()
        self._show_speed_trace(now)
        sample = session.speed_trace.latest
        # Do not replicate an old snapshot across UI ticks. The timestamp
        # belongs to the first request, not the later telemetry display row.
        if sample is None or sample is self.last_pi_row:
            return (None,) * len(PI_CSV)
        self.last_pi_row = sample
        return sample

    def _performance_sample(self, session, now, rms, torque):
        if not session.performance:
            return ()
        data = session.performance.sample(now, session.start_time)
        rpm = session.velocity
        data.update(motor_rpm=rpm, output_rpm=None if rpm is None else rpm / session.profile.motor.ratio,
                    target_Nm=session.target if self.mode in TORQUE else None, estimate_Nm=torque,
                    phase_u_A=rms[0], phase_v_A=rms[1], phase_w_A=rms[2])
        if session.kt:
            data.update(kt_pos=session.kt[0], kt_neg=session.kt[1],
                        kt_source="calibrated" if session.calibrated else "profile")
            if data.get("iq_A") is not None:
                q = data["iq_A"]
                data["estimate_Nm"] = q * session.kt[int(q < 0)] / math.sqrt(2)
        self.performance.update_sample(data)
        # The UI can refresh faster than a coherent group arrives. Do not
        # weight the same group multiple times when a CSV is used to fit Kt.
        if data.get("snapshot_seq") is not None:
            if self.last_perf_sequence == data["snapshot_seq"]:
                return (dict(status="held", snapshot_seq=self.last_perf_sequence, age_ms=data["age_ms"]),)
            self.last_perf_sequence = data["snapshot_seq"]
        return (data,)

    def _refresh_graph(self):
        self._graph_pending = False
        self.graph.refresh()

    def _tick(self):
        self.timer_id = None
        session = self.session
        if session is None:
            return
        try:
            now = time.monotonic()
            complete = session.tick(now)
            pulse = isinstance(session, OverloadSession)
            final = complete and session.final_position is not None
            if session.profile.mode == SPEED_STEP and session.start_time is not None and (
                    complete or now >= self.next_sample):
                self._render_step_progress(session, now - session.start_time)
            if complete and not final and not pulse:
                self.finish("done")
                return
            if session.phase == "review" and self.status_key != "review":
                self._display_kt(session)
                self._enabled_state()
            self.status_key = session.phase
            if self.mode == ROTATING_IQ and session.phase == "run" and session.iq_started is None:
                self.status_key = "iq_ready" if session.allow_iq(now) else "iq_wait"
            if pulse and session.phase == "run":
                self.status_key = self._pulse_status(session, now)
            if session.phase == "run" and self.mode == "position":
                self.status_key = "position_approach" if session.hold_started is None else "position_hold"
            if session.phase == "run" and self.mode == PLANNED_POSITION:
                self.status_key = "position_hold" if session.position_state == 2 else "position_approach"
                if session.final_read_at is not None:
                    self.status_key = "final_read"
            warning = self._delay_text(session, now) if session.phase == "run" else ""
            self.status_label.configure(foreground="#996000" if warning else "")
            self.status.set(warning or self._status_text(self.status_key))
            if final:
                now = session.last_param[0x7047]
                self.report.update(session.precision_result(), final_sample_elapsed_s=now - session.start_time)
            if session.start_time is not None and session.target is not None and (complete or now >= self.next_sample):
                self._update_quality(session)
                elapsed = now - session.start_time
                torque = session.torque if session.calibrated else None
                if session.kt and session.iq is not None:
                    torque = session.iq * session.kt[int(session.iq < 0)] / math.sqrt(2)
                readings = (session.target, session.velocity, session.iq, torque, session.position)
                rms = session.rms(now)
                board = session.board_temperature(now)
                extra = self._pulse_sample(session, now) if pulse else ()
                self.rows.append((elapsed, self.mode, *readings, *rms, board, *extra,
                                  *self._speed_sample(session, now),
                                  *self._performance_sample(session, now, rms, torque)))
                temperature = "—" if board is None else f"{board:.1f} °C"
                self.rms_text.set("U / V / W RMS    " + "  /  ".join(
                    "—" if v is None else f"{v:.3f} A" for v in rms) +
                    "   ·   " + self._t("temperature_max") + " " + temperature)
                self._show_sample(self.rows[-1])
                # Render outside the command refresh path, coalescing busy UI frames.
                if not self._graph_pending:
                    self._graph_pending = True
                    self.after_idle(self._refresh_graph)
                if self.on_sample:
                    self.on_sample()
                self.next_sample = now + 0.1
            if final:
                self.finish("final_result")
                return
            if complete and pulse:
                self.finish("overload_done")
                return
            monitoring = (session.phase == "run" and session.speed_trace is not None
                          and session.speed_trace.supported is not False)
            sampling = session.phase == "run" and session.performance and session.performance.supported is not False
            self.timer_id = self.after(10 if pulse or monitoring or sampling else 20, self._tick)
        except (ValueError, OSError, RuntimeError) as exc:
            reason = str(exc)
            if reason.startswith("Dynamometer telemetry timed out"):
                reason = self._delay_text(session, now, expired=True) or reason
            self.finish(reason)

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
            checks_before = len(session.setup_events)
            consumed = session.receive(frame, time.monotonic())
            if len(session.setup_events) > checks_before and self.operation_log is not None:
                check = session.setup_events[-1]
                if not check["matched"] or check["retries"] or check["index"] == "0x7005":
                    self.operation_log("event", self._t("setup_details").format(**check) + "\n")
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
            session = self.session
            interrupted = self.report and self.report["ended_at"] is None
            if isinstance(session, OverloadSession) and reason == "stopped":
                reason = "overload_manual_stop"
            self._end_report(reason)
            self.session = None
            if session.performance:
                self.performance.end()
            self._show_speed_trace(time.monotonic())
            if isinstance(session, OverloadSession):
                self.confirmed.set(False)
                self.fields["target"].set("0")
                if session.profile.mode in TRACKING:
                    self.fields["second"].set("0")
                if interrupted and session.start_time is not None and session.profile.mode != PLANNED_POSITION:
                    self._schedule_diag(session)
            if interrupted and session.profile.mode == PLANNED_POSITION and session.start_time is not None:
                self._schedule_diag(session)
            self.status_key = reason if isinstance(session, OverloadSession) else "stopped"
            self.status.set(self._status_text(self.status_key))
            self._enabled_state()

    def _render_timing(self):
        if self.mode == OVERLOAD or (self.mode != PLANNED_POSITION and self.report
                                    and self.report["mode"] == self.mode and self.report.get("high_current")):
            record = (self.report or {}).get("pulse_stop")
            if record and record.get("missing"):
                self.timing.set(self._t("overload_no_diag"))
            elif record:
                cause = record["cause"]
                description = (self._t("overload_cause" + str(cause)) if 1 <= cause <= 7 else
                               self._t("overload_done") if not cause and record["state"] == 6 else f"0x{cause:02X}")
                self.timing.set(f"{self._t('overload_stop')}  {description}  ·  {record['elapsed_ms']} ms")
            elif self.session is None:
                self.timing.set("")
            return
        data = (self.report or {}).get("position_diagnostics")
        if not data or self.mode != PLANNED_POSITION:
            self.timing.set("")
            return
        zh = self.language().startswith("zh")
        if data.get("missing"):
            self.timing.set(self._t("diag_missing"))
            return
        info = format_timing(data, zh, self.units)
        if "clip_ms" in data:
            info += "\n" + self._t("diag_extra").format(**data)
        self.timing.set(info)
        if self.status_key in ("precision_incomplete", "Motor left RUN") and data["stop_code"]:
            self.status.set(self._t("diag_failed") + self._t("diag_stop" + str(data["stop_code"]))
                            if data["stop_code"] in range(1, 7) else self._status_text(self.status_key))

    @staticmethod
    def _pulse_diag(session):
        # Independent position acceptance keeps the detailed 0x706x diagnosis.
        return isinstance(session, OverloadSession) and session.profile.mode != PLANNED_POSITION

    def _schedule_diag(self, session):
        pending = (session, [])
        self._diag_pending = pending
        if not self._pulse_diag(session):
            self.timing.set(self._t("diag_read"))
        self.after(150, lambda: self._read_diag(pending))

    def _read_diag(self, pending):
        if self._diag_pending is not pending:
            return
        session, words = pending
        link = self.transport()
        if (link is not session.transport or link is None or getattr(link, "listen_only", False)
                or link.node_id != session.node or self.session is not None):
            self._diag_pending = None
            return
        count = len(words)
        if (count == 7 and words[0] >> 24 == 0xD1) or count == 11:
            self._diag_pending = None
            data = self.report["position_diagnostics"] = decode_timing(words)
            if count == 11:
                flags = words[10]
                data.update(clip_ms=words[7], slew_ms=words[8], error_urad=(words[9] ^ 0x80000000) - 0x80000000,
                            pos=flags & 255, speed=(flags >> 8) & 255, drift=(flags >> 16) & 255)
            self._render_timing()
            self.report["reason_display"] = self.status.get()
            return
        try:
            session._param(STATUS if self._pulse_diag(session) else 0x7066 + count)
        except (OSError, ValueError, RuntimeError):
            self._diag_timeout(pending, count)
            return
        self.after(250, lambda: self._diag_timeout(pending, count))

    def _diag_timeout(self, pending, count):
        if self._diag_pending is pending and len(pending[1]) == count:
            self._diag_pending = None
            key = "pulse_stop" if self._pulse_diag(pending[0]) else "position_diagnostics"
            self.report[key] = {"missing": True}
            self._render_timing()

    def receive_diag(self, frame):
        pending = self._diag_pending
        session, words = pending
        kind, source, dest = split_id(frame.arbitration_id)
        pulse = self._pulse_diag(session)
        expected = STATUS if pulse else 0x7066 + len(words)
        if (kind != 17 or source & 255 != session.node or dest != session.host
                or len(frame.data) != 8 or int.from_bytes(frame.data[:2], "little") != expected):
            return False
        word = int.from_bytes(frame.data[4:], "little")
        if pulse:
            if source >> 8:
                self._diag_timeout(pending, 0)
            elif (word & 255) in (6, 7):
                # Ignore an in-flight pre-stop RUN sample.
                self._diag_pending = None
                self.report["pulse_stop"] = decode_status(word)
                self._render_timing()
                self.report["pulse_stop_display"] = self.timing.get()
            return True
        if source >> 8 or (not words and word >> 24 not in (0xD1, 0xD2)):
            self._diag_timeout(pending, len(words))
        else:
            self.report.setdefault("diagnostic_words", {})[f"0x{0x7066 + len(words):04X}"] = word
            words.append(word)
            self._read_diag(pending)
        return True

    def finish(self, reason):
        session = self.session
        self._end_report(reason)
        if self.session and self.session.configured:
            self.stop_motor()
        self.cancel()
        passed = reason in ("done", "overload_done")
        if isinstance(session, OverloadSession):
            self.status_label.configure(foreground="#167343" if passed else "#ab2424")
            if not passed and session.start_time is not None and self._pulse_diag(session):
                self._schedule_diag(session)
        if reason == "final_result":
            verdict = self.report["verdict"]
            passed = verdict == "precision_pass"
            colour = {"precision_pass": "#167343", "precision_fail": "#ab2424",
                      "precision_unverified": "#996000"}[verdict]
            self.status_label.configure(foreground=colour)
        if session and session.profile.mode == PLANNED_POSITION and session.start_time is not None:
            if reason != "final_result":
                self.status_label.configure(foreground="#996000")
            self._schedule_diag(session)
        self._report(reason, "event" if passed else "error")
        self.changed()

    def export(self):
        dest = filedialog.asksaveasfilename(parent=self, defaultextension=".csv", filetypes=[("CSV", "*.csv")])
        if not dest:
            return
        try:
            with open(dest, "w", newline="", encoding="utf-8-sig") as output:
                writer = csv.writer(output)
                self._write_samples(writer, self.rows)
        except OSError as exc:
            messagebox.showerror("CSV", str(exc), parent=self)

    def export_diagnostics(self):
        if not self.report or self.session is not None:
            return
        dest = filedialog.asksaveasfilename(
            parent=self, title=self._t("diagnostics"), defaultextension=".zip",
            initialfile=f"{self.report['motor']}_{self.report['mode']}_{self.report['requested_at'][:19].replace(':', '-')}.zip",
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
        self._write_samples(writer, self.report_rows)
        omitted = self.report_log_count - len(self.report_log_head) - len(self.report_log_tail)
        gap = [f"[{omitted} intermediate log entries omitted]\n"] if omitted else []
        events = "".join([*self.report_log_head, *gap, *self.report_log_tail])
        metadata = dict(self.report, sample_count=len(self.report_rows), omitted_log_entries=omitted)
        metadata["sample_units"] = self.units.value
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
