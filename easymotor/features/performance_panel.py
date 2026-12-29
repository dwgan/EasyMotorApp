"""Non-modal FAW monitor. It renders snapshots and never sends drive commands."""

from __future__ import annotations

import math
import tkinter as tk
from tkinter import ttk

from easymotor.i18n import PERFORMANCE_TEXT as _TEXT
from easymotor.theme import BACKGROUND, MUTED_TEXT, PRIMARY, SURFACE, WARNING_TEXT


# The service supplies all conversions. Keep units fixed even when the CAN
# motion page switches between engineering and SI command entry.
_SECTIONS = (
    ("currents", (
        ("id_ref_A", "Apeak", 3),
        ("id_A", "Apeak", 3),
        ("iq_ref_A", "Apeak", 3),
        ("iq_A", "Apeak", 3),
        ("angle_deg", "°", 2),
        ("phase_u_A", "Arms", 3),
        ("phase_v_A", "Arms", 3),
        ("phase_w_A", "Arms", 3),
    )),
    ("voltage", (
        ("ud_pu", "p.u.", 5),
        ("uq_pu", "p.u.", 5),
        ("ud_V", "V", 3),
        ("uq_V", "V", 3),
        ("u_mag_V", "V", 3),
        ("svpwm_pct", "%", 2),
        ("bus_V", "V", 2),
        ("bus_source", "", None),
    )),
    ("speed", (
        ("motor_rpm", "rpm", 2),
        ("output_rpm", "rpm", 2),
        ("target_Nm", "N·m", 3),
        ("estimate_Nm", "N·m", 3),
        ("kt_pos", "N·m/Arms", 4),
        ("kt_neg", "N·m/Arms", 4),
        ("kt_source", "", None),
    )),
    ("thermal", (
        ("ntc_u_C", "°C", 1),
        ("ntc_v_C", "°C", 1),
        ("ntc_w_C", "°C", 1),
        ("winding_adc", "ADC", 0),
        ("winding_C", "°C", 1),
        ("snapshot_seq", "", 0),
        ("snapshot_s", "s", 3),
        ("age_ms", "ms", 0),
    )),
)


def _display(value, digits, lang):
    if digits is None:
        return _TEXT[value][lang] if value in ("manual", "adc", "profile", "calibrated") else "—"
    if value is None or not math.isfinite(value):
        return "—"
    return f"{value:.{digits}f}"


class PerformancePanel:
    def __init__(self, parent, language):
        self.parent = parent
        self.language = language
        self.window = None
        self._bus = None
        self._active = False
        self._finished = False
        self._sample = {}
        self._error = False

    def manual_bus_v(self):
        """Only an explicitly applied reference can affect reported volts."""
        return self._bus

    def _exists(self):
        return self.window is not None and self.window.winfo_exists()

    def open(self):
        if self._exists():
            self.window.deiconify()
            self.window.lift()
            return
        # Keep STOP accessible on the main window, even when editing Udc.
        self.window = window = tk.Toplevel(self.parent, background=BACKGROUND)
        window.protocol("WM_DELETE_WINDOW", self._close)
        window.bind("<Escape>", self._close)
        self._labels = []
        self._cells = {}
        self._error = False
        body = ttk.Frame(window, padding=(12, 8))
        body.pack(fill="both", expand=True)
        body.columnconfigure((0, 1), weight=1, uniform="metrics")

        header = ttk.Frame(body)
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 5))
        self.state = ttk.Label(header, foreground=PRIMARY, font=("Microsoft YaHei UI", 11, "bold"))
        self.state.pack(side="left")
        self.status = ttk.Label(header)
        self.status.pack(side="right")
        for i, (group, rows) in enumerate(_SECTIONS):
            row, col = divmod(i, 2)
            frame = ttk.LabelFrame(body, padding=(9, 4))
            frame.grid(row=row + 1, column=col, sticky="nsew", pady=4,
                       padx=(0, 5) if not col else (5, 0))
            body.rowconfigure(row + 1, weight=1)
            frame.columnconfigure(0, weight=1)
            self._labels.append((frame, group))
            for j, (key, unit, digits) in enumerate(rows):
                frame.rowconfigure(j, weight=1)
                label = ttk.Label(frame, background=SURFACE)
                label.grid(row=j, column=0, sticky="w", padx=(0, 6))
                self._labels.append((label, key))
                cell = ttk.Label(frame, background=SURFACE, foreground=PRIMARY, anchor="e",
                                 width=12, font=("Consolas", 11, "bold") if digits is not None
                                 else ("Microsoft YaHei UI", 9))
                cell.grid(row=j, column=1, sticky="e")
                self._cells[key] = (cell, digits)
                ttk.Label(frame, text=unit, background=SURFACE, foreground=MUTED_TEXT).grid(
                    row=j, column=2, sticky="w", padx=(6, 0))

        controls = ttk.Frame(body)
        controls.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 4))
        bus_label = ttk.Label(controls)
        bus_label.pack(side="left")
        self.bus_text = tk.StringVar(master=window)
        self.entry = ttk.Entry(controls, textvariable=self.bus_text, width=9)
        self.entry.pack(side="left", padx=6)
        self.entry.bind("<Return>", self._apply)
        self.apply = ttk.Button(controls, command=self._apply, width=7)
        self.apply.pack(side="left")
        self.bus_hint = ttk.Label(controls)
        self.bus_hint.pack(side="left", padx=(9, 0))
        self._labels.extend(((bus_label, "bus_label"), (self.apply, "apply")))
        self.bus_text.trace_add("write", self._edited)
        for i, key in enumerate(("voltage_note", "export_note")):
            note = ttk.Label(body, foreground=MUTED_TEXT, wraplength=690)
            note.grid(row=4 + i, column=0, columnspan=2, sticky="w")
            self._labels.append((note, key))
        self._sync_input()
        self.refresh_language()

    def _close(self, event=None):
        self.window.destroy()
        self.window = None
        self._cells.clear()
        self._labels.clear()

    def _lang(self):
        return int(not self.language().startswith("zh"))

    def refresh_language(self):
        if not self._exists():
            return
        lang = self._lang()
        self.window.title(_TEXT["title"][lang])
        for widget, key in self._labels:
            widget.configure(text=_TEXT[key][lang])
        self._bus_hint()
        self._render()

    def _edited(self, *_):
        self._error = False
        self._bus_hint()

    def _bus_hint(self):
        if self._error:
            text = _TEXT["bad_voltage"]
        elif self._active:
            text = _TEXT["locked"]
        else:
            text = _TEXT["clear"]
        applied = "—" if self._bus is None else f"{self._bus:g} V"
        current = _TEXT["applied"][self._lang()]
        self.bus_hint.configure(text=f"{current} {applied}   ·   {text[self._lang()]}",
                                foreground=WARNING_TEXT if self._error else MUTED_TEXT)

    def _apply(self, event=None):
        if self._active:
            return
        raw = self.bus_text.get().strip()
        try:
            value = float(raw) if raw else None
            if value is not None and (not math.isfinite(value) or value <= 0):
                raise ValueError
        except (ValueError, OverflowError):
            self._error = True
            self._bus_hint()
            return
        self._bus = value
        self._sync_input()

    def _sync_input(self):
        self.bus_text.set("" if self._bus is None else str(self._bus))
        state = "disabled" if self._active else "normal"
        self.entry.configure(state=state)
        self.apply.configure(state=state)

    def begin(self):
        self._active = True
        self._finished = False
        self._sample = {}
        if self._exists():
            self._sync_input()
            self._render()

    def end(self):
        self._active = False
        self._finished = True
        if self._exists():
            self._sync_input()
            self._render()

    def update_sample(self, values: dict):
        if not self._active:
            return
        self._sample = values.copy()
        if self._exists():
            self._render()

    def _render(self):
        lang = self._lang()
        if self._active:
            state = _TEXT["running"]
        elif self._finished:
            state = _TEXT["finished"]
        else:
            state = _TEXT["ready"]
        self.state.configure(text=state[lang])
        status = self._sample.get("status", "pending")
        info = _TEXT[status if status in ("old", "stale", "valid") else "pending"][lang]
        if status == "pending" and self._finished:
            info = _TEXT["empty"][lang]
        self.status.configure(text=info, foreground=PRIMARY if status == "valid" else WARNING_TEXT)
        for key, (cell, digits) in self._cells.items():
            text = _display(self._sample.get(key), digits, lang)
            if cell.cget("text") != text:
                cell.configure(text=text)
