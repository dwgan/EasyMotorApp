"""Compact CANape-style live graph for dynamometer samples."""
import bisect
import math
import tkinter as tk
import tkinter.font as tkfont

SAMPLE_PERIOD_S = 0.1
MIN_VIEW_SPAN_S = SAMPLE_PERIOD_S
GAP_S = max(SAMPLE_PERIOD_S * 4.5, 0.3)
# Limit redraw cost during hour-long tests. Raw data remains available to cursors.
BLOCK_SIZES = (8, 32, 128, 512)
SIGNAL_ORDER = ("speed", "target", "iq", "torque", "position", "u", "v", "w", "ntc")
DEFAULT_SIGNALS = ("speed", "target")
LAYOUT_OVERLAY = "overlay"
LAYOUT_SPLIT = "split"
CURSOR_SINGLE = "single"
CURSOR_DUAL = "dual"
CURSOR_MODES = (CURSOR_SINGLE, CURSOR_DUAL)
SIGNAL_LABELS = {
    "speed": "graph_speed", "target": "graph_target", "iq": "graph_iq",
    "torque": "graph_torque", "position": "graph_position",
    "u": "graph_u", "v": "graph_v", "w": "graph_w", "ntc": "graph_ntc",
}
SIGNAL_COLORS = {
    "speed": "#34c7f4", "target": "#ffb454", "iq": "#ffe066",
    "torque": "#d98cff", "position": "#63e6a8",
    "u": "#ff7b72", "v": "#ff9e64", "w": "#c3e88d", "ntc": "#ff5c8a",
}
SIGNAL_DASHES = {"target": (6, 4)}
CURSOR_COLORS = {"a": "#f8fafc", "b": "#ff5cae"}
CURSOR_DELTA_COLOR = "#e6eff8"
BACKGROUND = "#0b1118"
HEADER_BG = "#121b25"
TOOLBAR_BG = "#0f1720"
SIDE_BG = "#0f1720"
GRID = "#223142"
AXIS = "#9bb0c4"
TEXT = "#e6eff8"


def nice_step(span, target=5):
    if not math.isfinite(span) or span <= 0:
        return 1.0
    raw = span / max(1, target)
    exponent = math.floor(math.log10(raw))
    base = 10.0 ** exponent
    fraction = raw / base
    if fraction <= 1:
        multiple = 1
    elif fraction <= 2:
        multiple = 2
    elif fraction <= 2.5:
        multiple = 2.5
    elif fraction <= 5:
        multiple = 5
    else:
        multiple = 10
    return multiple * base


def axis_scale(low, high, target=5):
    """Return snapped bounds, tick step and tick values for an auto-scaled axis."""
    low, high = float(low), float(high)
    if not (math.isfinite(low) and math.isfinite(high)):
        low, high = 0.0, 1.0
    if high < low:
        low, high = high, low
    if high - low < 1e-12:
        pad = max(abs(low) * 0.05, 0.5)
        low, high = low - pad, high + pad
    # Rounding both ends outwards adds up to two intervals.
    step = nice_step(high - low, min(10, max(1, target)))
    lo = math.floor(low / step + 1e-9) * step
    hi = math.ceil(high / step - 1e-9) * step
    if hi <= lo:
        hi = lo + step
    count = max(1, int(round((hi - lo) / step)))
    ticks = [lo + index * step for index in range(count + 1)]
    ticks = [0.0 if abs(value) < step * 1e-9 else value for value in ticks]
    return lo, hi, step, ticks


def time_axis_ticks(low, high, target=5):
    """Return tick step and ticks inside an exact time view window."""
    low, high = float(low), float(high)
    if not (math.isfinite(low) and math.isfinite(high)):
        low, high = 0.0, 1.0
    if high < low:
        low, high = high, low
    if high - low < 1e-12:
        high = low + 1.0
    # Rounding both ends outwards adds up to two intervals.
    step = nice_step(high - low, min(10, max(1, target)))
    start = math.ceil(low / step - 1e-9)
    end = math.floor(high / step + 1e-9)
    ticks = [index * step for index in range(start, end + 1)]
    ticks = [0.0 if abs(value) < step * 1e-9 else value for value in ticks]
    if len(ticks) < 2:
        ticks = [low, high]
    return step, ticks


def _tick_digits(step):
    for digits in range(7):
        if abs(step * (10 ** digits) - round(step * (10 ** digits))) < 1e-6:
            return digits
    return 6


def format_tick(value, step):
    digits = _tick_digits(step)
    text = f"{value:.{digits}f}"
    if text.startswith("-") and float(text) == 0:
        text = text[1:]
    return text


def _format_value(value):
    if value is None:
        return "—"
    magnitude = abs(value)
    if magnitude >= 100:
        return f"{value:.1f}"
    if magnitude >= 10:
        return f"{value:.2f}"
    if magnitude >= 0.01:
        return f"{value:.3f}"
    return f"{value:.4f}"


def _format_signed_value(value):
    if value is None:
        return "—"
    if abs(value) < 1e-12:
        return _format_value(0.0)
    if value > 0:
        return "+" + _format_value(value)
    return _format_value(value)


def _format_time(value):
    return "—" if value is None else f"{value:.3f} s"


def _format_signed_time(value):
    return "—" if value is None else f"{value:+.3f} s"


def _finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def padded_range(values, pad_ratio=0.08):
    """Return a padded (low, high) range for finite values, or None when empty."""
    numbers = [float(value) for value in values if _finite_number(value)]
    if not numbers:
        return None
    low, high = min(numbers), max(numbers)
    if high - low < 1e-12:
        pad = max(abs(high) * 0.05, 1e-3)
    else:
        pad = (high - low) * pad_ratio
    return low - pad, high + pad


def group_selected_by_unit(keys, units):
    """Group selected signals that share one physical unit for a unified y-axis."""
    groups = []
    for key in keys:
        if key not in SIGNAL_ORDER:
            continue
        unit = units.get(key, "")
        for seen_unit, group_keys in groups:
            if seen_unit == unit:
                group_keys.append(key)
                break
        else:
            groups.append((unit, [key]))
    return [(unit, tuple(group_keys)) for unit, group_keys in groups]


class DynoGraph(tk.Frame):
    """Dark multi-signal plot with overlay/split layouts, zoom and cursors."""

    def __init__(self, parent, text, rows_getter, sample_getter, key_getter):
        super().__init__(parent, background=BACKGROUND, highlightthickness=1,
                         highlightbackground="#2a3b4d")
        self._text = text
        self._rows_getter = rows_getter
        self._sample_getter = sample_getter
        self._key_getter = key_getter
        self._small_font = tkfont.Font(root=self, family="Segoe UI", size=8)
        self._selected = "speed"
        self._selected_keys = [key for key in SIGNAL_ORDER if key in DEFAULT_SIGNALS]
        self.layout = LAYOUT_OVERLAY
        self.cursor_mode = CURSOR_SINGLE
        self._cursor_a = None
        self._cursor_b = None
        self._cursor_a_manual = False
        self._cursor_b_manual = False
        self._active_cursor = "a"
        self._view = None
        self._drag = None
        self._plot_geom = None
        self._key = None
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)

        top = tk.Frame(self, background=HEADER_BG)
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(0, weight=1)
        self.title_label = tk.Label(top, background=HEADER_BG, foreground=TEXT,
                                    font=("Segoe UI", 10, "bold"), anchor="w")
        self.title_label.grid(row=0, column=0, sticky="w", padx=(8, 4), pady=(6, 5))
        self.period_label = tk.Label(top, background=HEADER_BG, foreground=AXIS,
                                     font=("Consolas", 9), anchor="e")
        self.period_label.grid(row=0, column=1, sticky="e", padx=(4, 8), pady=(6, 5))

        toolbar = tk.Frame(self, background=TOOLBAR_BG)
        toolbar.grid(row=1, column=0, sticky="ew")
        self._toolbar = toolbar
        navigation = tk.Frame(toolbar, background=TOOLBAR_BG)
        navigation.grid(row=0, column=0, sticky="w")
        interaction = tk.Frame(toolbar, background=TOOLBAR_BG)
        interaction.grid(row=0, column=1, sticky="w")
        self._toolbar_groups = (navigation, interaction)
        self._toolbar_two_rows = False
        self.layout_buttons = {}
        for layout, key in ((LAYOUT_OVERLAY, "graph_layout_overlay"),
                            (LAYOUT_SPLIT, "graph_layout_split")):
            button = tk.Button(navigation, text=self._text(key),
                               command=lambda value=layout: self.set_layout(value))
            button.pack(side=tk.LEFT, padx=(6 if layout == LAYOUT_OVERLAY else 2, 2), pady=3)
            self.layout_buttons[layout] = button
        self._toolbar_separator(navigation, first_padx=6)
        self.preset_button = tk.Button(navigation, text=self._text("graph_preset_ref"),
                                       command=self.show_reference_pair)
        self.preset_button.pack(side=tk.LEFT, padx=2, pady=3)
        self._toolbar_separator(interaction, first_padx=6)
        self.zoom_buttons = {}
        for action, key, command in (
                ("in", "graph_zoom_in", self.zoom_in),
                ("out", "graph_zoom_out", self.zoom_out),
                ("fit", "graph_zoom_fit", self.reset_view)):
            button = tk.Button(interaction, text=self._text(key), command=command)
            button.pack(side=tk.LEFT, padx=(2, 2), pady=3)
            self.zoom_buttons[action] = button
        self._toolbar_separator(interaction, first_padx=6)
        self.cursor_buttons = {}
        for mode, key in ((CURSOR_SINGLE, "graph_cursor_single"),
                          (CURSOR_DUAL, "graph_cursor_dual")):
            button = tk.Button(interaction, text=self._text(key),
                               command=lambda value=mode: self.set_cursor_mode(value))
            button.pack(side=tk.LEFT, padx=(2, 2), pady=3)
            self.cursor_buttons[mode] = button
        toolbar.bind("<Configure>", self._on_toolbar_configure)
        self._reset_cache()

        body = tk.Frame(self, background=BACKGROUND)
        body.grid(row=2, column=0, sticky="nsew")
        body.rowconfigure(0, weight=1)
        body.columnconfigure(1, weight=1)
        side = tk.Frame(body, background=SIDE_BG)
        side.grid(row=0, column=0, sticky="ns")
        self.signal_side = side
        self.signal_vars = {}
        self.signal_checks = {}
        for key in SIGNAL_ORDER:
            row = tk.Frame(side, background=SIDE_BG)
            row.pack(fill=tk.X, padx=4, pady=1)
            swatch = tk.Canvas(row, width=4, height=13, background=SIGNAL_COLORS[key],
                               highlightthickness=0, borderwidth=0)
            swatch.pack(side=tk.LEFT, padx=(0, 3))
            variable = tk.BooleanVar(master=self, value=key in self._selected_keys)
            check = tk.Checkbutton(
                row, text=self._text(SIGNAL_LABELS[key]), variable=variable,
                command=lambda value=key: self._toggle_event(value),
                background=SIDE_BG, foreground="#d7e5f2", activebackground=SIDE_BG,
                activeforeground="#ffffff", selectcolor="#1e5f8c", highlightthickness=0,
                borderwidth=0, padx=0, pady=0, anchor="w", justify="left",
                font=("Segoe UI", 9),
            )
            check.pack(side=tk.LEFT, fill=tk.X, expand=True)
            self.signal_vars[key] = variable
            self.signal_checks[key] = check
        self.canvas = tk.Canvas(body, background=BACKGROUND, highlightthickness=0,
                                width=240, height=300, takefocus=1)
        self.canvas.grid(row=0, column=1, sticky="nsew")
        self.canvas.bind("<Configure>", lambda _event: self.redraw())
        self.canvas.bind("<Map>", lambda _event: self.redraw())
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_motion)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        for button in (2, 3):
            self.canvas.bind(f"<ButtonPress-{button}>", self._on_pan_press)
            self.canvas.bind(f"<B{button}-Motion>", self._on_motion)
            self.canvas.bind(f"<ButtonRelease-{button}>", self._on_release)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Button-4>", lambda event: self._on_linux_wheel(event, 1))
        self.canvas.bind("<Button-5>", lambda event: self._on_linux_wheel(event, -1))
        self.canvas.bind("<KeyPress-plus>", lambda _event: self.zoom_in())
        self.canvas.bind("<KeyPress-equal>", lambda _event: self.zoom_in())
        self.canvas.bind("<KeyPress-minus>", lambda _event: self.zoom_out())
        self.canvas.bind("<KeyPress-KP_Add>", lambda _event: self.zoom_in())
        self.canvas.bind("<KeyPress-KP_Subtract>", lambda _event: self.zoom_out())
        self.canvas.bind("<KeyPress-Home>", lambda _event: self.reset_view())
        self.canvas.bind("<KeyPress-0>", lambda _event: self.reset_view())
        self.canvas.bind("<KeyPress-Left>", lambda _event: self._pan_step(-0.15))
        self.canvas.bind("<KeyPress-Right>", lambda _event: self._pan_step(0.15))
        self.canvas.bind("<KeyPress-1>", lambda _event: self.set_cursor_mode(CURSOR_SINGLE))
        self.canvas.bind("<KeyPress-2>", lambda _event: self.set_cursor_mode(CURSOR_DUAL))

        # Keep the chart visible with nine signals and two cursor readouts on a
        # small display. Only the readouts scroll when they exceed spare height.
        footer_box = tk.Frame(self, background=HEADER_BG)
        footer_box.grid(row=3, column=0, sticky="ew")
        footer_box.columnconfigure(0, weight=1)
        self._footer_view = tk.Canvas(footer_box, background=HEADER_BG, width=1,
                                      height=110, highlightthickness=0, borderwidth=0)
        self._footer_view.grid(row=0, column=0, sticky="ew")
        self._footer_bar = tk.Scrollbar(footer_box, command=self._footer_view.yview)
        self._footer_view.configure(yscrollcommand=self._footer_bar.set)
        footer = self._footer = tk.Frame(self._footer_view, background=HEADER_BG)
        self._footer_id = self._footer_view.create_window(0, 0, anchor="nw", window=footer)
        self._footer_view.bind("<Configure>", self._on_readout_resize)
        self.bind("<Configure>", self._fit_readout, add="+")
        footer.columnconfigure(0, weight=1)
        self.cursor_label = tk.Label(footer, background=HEADER_BG, foreground="#f1f5f9",
                                     font=("Consolas", 8), anchor="w", justify="left",
                                     width=1, wraplength=290)
        self.cursor_label.grid(row=0, column=0, sticky="ew", padx=8, pady=(4, 0))
        self.stats_label = tk.Label(footer, background=HEADER_BG, foreground="#b9cadb",
                                    font=("Consolas", 9), anchor="w", justify="left",
                                    width=1, wraplength=290)
        self.stats_label.grid(row=1, column=0, sticky="ew", padx=8, pady=(2, 0))
        self.hint_label = tk.Label(footer, background=HEADER_BG, foreground="#6f879d",
                                   font=("Segoe UI", 8), anchor="w", justify="left",
                                   width=1, wraplength=290)
        self.hint_label.grid(row=2, column=0, sticky="ew", padx=8, pady=(2, 5))
        footer.bind("<Configure>", self._on_footer_configure)
        for item in (footer, self.cursor_label, self.stats_label, self.hint_label):
            item.bind("<MouseWheel>", self._scroll_readout)
        self.refresh_texts()

    @staticmethod
    def _toolbar_separator(toolbar, first_padx=6):
        separator = tk.Frame(toolbar, background="#26384a", width=1, height=14)
        separator.pack(side=tk.LEFT, padx=(first_padx, 4))

    def _style_button(self, button, active=False):
        button.configure(
            relief=tk.FLAT, borderwidth=0, highlightthickness=0, padx=7, pady=2,
            font=("Segoe UI", 8), cursor="hand2",
            background="#1e5f8c" if active else "#152230",
            foreground="#ffffff" if active else "#9bb0c4",
            activebackground="#1e5f8c", activeforeground="#ffffff",
        )

    def _style_toolbar(self):
        for layout, button in self.layout_buttons.items():
            self._style_button(button, layout == self.layout)
        self._style_button(self.preset_button)
        for action, button in self.zoom_buttons.items():
            self._style_button(button, action == "fit" and self._view is not None)
        for mode, button in self.cursor_buttons.items():
            self._style_button(button, mode == self.cursor_mode)

    def _on_toolbar_configure(self, event):
        self._place_toolbar(event.width)

    def _place_toolbar(self, width):
        if width <= 1:
            return
        navigation, interaction = self._toolbar_groups
        needed = navigation.winfo_reqwidth() + interaction.winfo_reqwidth() + 4
        two_rows = width < needed
        if two_rows == self._toolbar_two_rows:
            return
        self._toolbar_two_rows = two_rows
        interaction.grid_configure(row=1 if two_rows else 0, column=0 if two_rows else 1, sticky="w")

    def _on_footer_configure(self, event):
        try:
            wrap = max(120, event.width - 16)
            for label in (self.cursor_label, self.stats_label, self.hint_label):
                label.configure(wraplength=wrap)
            self.stats_label.configure(font=("Consolas", 9 if event.width >= 400 else 8))
            self._fit_readout()
        except tk.TclError:
            pass

    def _on_readout_resize(self, event):
        self._footer_view.itemconfigure(self._footer_id, width=event.width)

    def _fit_readout(self, event=None):
        available = self.winfo_height() - self._toolbar.winfo_y() - self._toolbar.winfo_height()
        content = self._footer.winfo_reqheight()
        visible = min(content, max(48, available - 260))
        self._footer_view.configure(height=visible, scrollregion=(0, 0, 1, content))
        if visible < content:
            self._footer_bar.grid(row=0, column=1, sticky="ns")
        else:
            self._footer_bar.grid_remove()
            self._footer_view.yview_moveto(0)

    def _scroll_readout(self, event):
        if self._footer_bar.winfo_ismapped():
            self._footer_view.yview_scroll(-1 if event.delta > 0 else 1, "units")
            return "break"

    def _reset_cache(self):
        self._source_len = 0
        self._x = []
        self._runs = {key: [] for key in SIGNAL_ORDER}
        self._envelopes = {key: {} for key in SIGNAL_ORDER}
        self._values = {key: [] for key in SIGNAL_ORDER}
        self._stats = {key: None for key in SIGNAL_ORDER}
        self._units = {}
        self._view = None
        self._drag = None
        self._plot_geom = None
        self._cursor_a = None
        self._cursor_b = None
        self._cursor_a_manual = False
        self._cursor_b_manual = False
        self._active_cursor = "a"
        self._style_toolbar()

    def _sync(self):
        rows = self._rows_getter()
        key = self._key_getter()
        if key != self._key or len(rows) < self._source_len:
            self._key = key
            self._reset_cache()
        if len(rows) > self._source_len:
            for row in rows[self._source_len:]:
                elapsed, values, units = self._sample_getter(row)
                if not _finite_number(elapsed) or (self._x and elapsed < self._x[-1]):
                    continue
                gap = bool(self._x and elapsed - self._x[-1] > GAP_S)
                self._x.append(elapsed)
                for signal in SIGNAL_ORDER:
                    value = values.get(signal)
                    valid = _finite_number(value)
                    numeric = float(value) if valid else None
                    history = self._values[signal]
                    runs = self._runs[signal]
                    # A missing reading or time gap must break the plotted line,
                    # even when a whole block is compressed to a few pixels.
                    runs.append(len(runs) if gap or not history or history[-1] is None else runs[-1])
                    history.append(numeric)
                    if numeric is not None:
                        stat = self._stats[signal]
                        if stat is None:
                            self._stats[signal] = [numeric, numeric, numeric]
                        else:
                            if numeric < stat[0]:
                                stat[0] = numeric
                            if numeric > stat[1]:
                                stat[1] = numeric
                            stat[2] = numeric
                    elif self._stats[signal] is not None:
                        self._stats[signal][2] = None
                if units:
                    self._units.update(units)
            self._source_len = len(rows)
        self._ensure_cursors()

    def clear(self):
        self._key = None
        self._reset_cache()
        self._update_header()
        self._update_stats()
        self._update_cursor_readout()
        self._update_hint()
        self.redraw()

    def refresh(self):
        # Keep ingesting when docked out of view. Reopening the graph should not
        # process an entire test in one UI tick and delay regular CAN polling.
        self._sync()
        self._update_header()
        self._update_stats()
        self._update_cursor_readout()
        if self.winfo_ismapped():
            self.redraw()

    def refresh_texts(self):
        self.title_label.configure(text=self._text("graph_title"))
        for key, check in self.signal_checks.items():
            check.configure(text=self._text(SIGNAL_LABELS[key]))
        self.layout_buttons[LAYOUT_OVERLAY].configure(text=self._text("graph_layout_overlay"))
        self.layout_buttons[LAYOUT_SPLIT].configure(text=self._text("graph_layout_split"))
        self.preset_button.configure(text=self._text("graph_preset_ref"))
        self.zoom_buttons["in"].configure(text=self._text("graph_zoom_in"))
        self.zoom_buttons["out"].configure(text=self._text("graph_zoom_out"))
        self.zoom_buttons["fit"].configure(text=self._text("graph_zoom_fit"))
        self.cursor_buttons[CURSOR_SINGLE].configure(text=self._text("graph_cursor_single"))
        self.cursor_buttons[CURSOR_DUAL].configure(text=self._text("graph_cursor_dual"))
        self._place_toolbar(self._toolbar.winfo_width())
        self._style_toolbar()
        self._update_header()
        self._update_stats()
        self._update_cursor_readout()
        self._update_hint()
        self.redraw()

    def selected_signals(self):
        return tuple(self._selected_keys)

    def _sync_vars(self):
        for key, variable in self.signal_vars.items():
            variable.set(key in self._selected_keys)

    def select_signal(self, key):
        if key not in SIGNAL_ORDER:
            return
        self._selected_keys = [key]
        self._selected = key
        self._sync_vars()
        self._update_stats()
        self._update_cursor_readout()
        self.redraw()

    def set_selected_signals(self, keys):
        valid = []
        for key in keys:
            if key in SIGNAL_ORDER and key not in valid:
                valid.append(key)
        valid.sort(key=SIGNAL_ORDER.index)
        self._selected_keys = valid
        if self._selected not in valid:
            self._selected = valid[0] if valid else None
        self._sync_vars()
        self._update_stats()
        self._update_cursor_readout()
        self.redraw()

    def toggle_signal(self, key, checked=None):
        if key not in SIGNAL_ORDER:
            return
        if checked is None:
            checked = key not in self._selected_keys
        checked = bool(checked)
        if checked:
            if key not in self._selected_keys:
                self._selected_keys.append(key)
                self._selected_keys.sort(key=SIGNAL_ORDER.index)
            self._selected = key
        else:
            if key in self._selected_keys:
                self._selected_keys.remove(key)
            if self._selected == key:
                self._selected = self._selected_keys[0] if self._selected_keys else None
        self._sync_vars()
        self._update_stats()
        self._update_cursor_readout()
        self.redraw()

    def _toggle_event(self, key):
        self.toggle_signal(key, checked=bool(self.signal_vars[key].get()))

    def show_reference_pair(self):
        unit = self._units.get("target")
        self._selected = next((key for key in ("speed", "torque", "position", "iq")
                               if unit and self._units.get(key) == unit), "speed")
        self.set_selected_signals((self._selected, "target"))

    def set_layout(self, layout):
        if layout not in (LAYOUT_OVERLAY, LAYOUT_SPLIT):
            return
        self.layout = layout
        self._style_toolbar()
        self.redraw()

    def _measured_period(self):
        recent = self._x[-51:]
        diffs = sorted(b - a for a, b in zip(recent, recent[1:]) if b > a)
        if not diffs:
            return None
        middle = len(diffs) // 2
        return diffs[middle] if len(diffs) % 2 else (diffs[middle - 1] + diffs[middle]) / 2

    @staticmethod
    def _format_ms(seconds):
        milliseconds = seconds * 1000.0
        if milliseconds >= 10:
            return f"{milliseconds:.0f} ms"
        return f"{milliseconds:.1f} ms"

    def _update_header(self):
        configured = f"{round(SAMPLE_PERIOD_S * 1000)} ms"
        if not self._x:
            text = self._text("graph_period_idle").format(configured=configured)
        else:
            measured = self._measured_period()
            text = self._text("graph_period").format(
                configured=configured,
                measured="—" if measured is None else self._format_ms(measured),
                points=len(self._x))
        self.period_label.configure(text=text)

    def _update_stats(self):
        if not self._selected_keys:
            self.stats_label.configure(text=self._text("graph_stats_none"))
            return
        lines = []
        for key in self._selected_keys:
            label = self._text(SIGNAL_LABELS[key])
            stat = self._stats.get(key)
            if stat is None:
                lines.append(self._text("graph_stats_empty").format(label=label))
                continue
            unit = self._units.get(key, "")
            lines.append(self._text("graph_stats").format(
                label=label, unit=unit, current=_format_value(stat[2]),
                minimum=_format_value(stat[0]), maximum=_format_value(stat[1])))
        self.stats_label.configure(text="\n".join(lines))

    def _data_bounds(self):
        if not self._x:
            return None
        low, high = self._x[0], self._x[-1]
        if not (_finite_number(low) and _finite_number(high)):
            finite = [value for value in self._x if _finite_number(value)]
            if not finite:
                return None
            low, high = min(finite), max(finite)
        if low > 0:
            low = 0.0
        if high - low < 1e-6:
            high = low + 1.0
        return float(low), float(high)

    def _sample_bounds(self):
        if not self._x:
            return None
        low, high = self._x[0], self._x[-1]
        if not (_finite_number(low) and _finite_number(high)):
            finite = [value for value in self._x if _finite_number(value)]
            if not finite:
                return None
            low, high = min(finite), max(finite)
        return float(low), float(high)

    def _current_view(self):
        bounds = self._data_bounds()
        if bounds is None:
            return None
        data_low, data_high = bounds
        full_span = data_high - data_low
        if self._view is None:
            return data_low, data_high
        low, high = self._view
        if not (_finite_number(low) and _finite_number(high)) or high <= low:
            self._view = None
            return data_low, data_high
        min_span = min(MIN_VIEW_SPAN_S, full_span)
        span = max(min_span, min(high - low, full_span))
        low = max(data_low, min(low, data_high - span))
        high = low + span
        if span >= full_span * (1 - 1e-9):
            self._view = None
            return data_low, data_high
        self._view = (low, high)
        return low, high

    def view_range(self):
        return self._current_view()

    def is_zoomed(self):
        view = self._current_view()
        return view is not None and self._view is not None

    def _apply_view(self, low, high, redraw=True):
        bounds = self._data_bounds()
        if bounds is None:
            return False
        if not (_finite_number(low) and _finite_number(high)):
            return False
        data_low, data_high = bounds
        full_span = data_high - data_low
        low, high = float(low), float(high)
        if high < low:
            low, high = high, low
        span = high - low
        if span <= 1e-12:
            return False
        min_span = min(MIN_VIEW_SPAN_S, full_span)
        if span < min_span:
            center = (low + high) / 2
            low, high = center - min_span / 2, center + min_span / 2
            span = min_span
        if span >= full_span * (1 - 1e-9):
            self._view = None
        else:
            low = max(data_low, min(low, data_high - span))
            high = low + span
            if low <= data_low + full_span * 1e-9 and high >= data_high - full_span * 1e-9:
                self._view = None
            else:
                self._view = (low, high)
        self._style_toolbar()
        if redraw:
            self._update_hint()
            self.redraw()
        return True

    def zoom_at(self, timestamp, factor):
        bounds = self._data_bounds()
        if bounds is None or not _finite_number(timestamp) or not _finite_number(factor) or factor <= 0:
            return False
        view = self._current_view()
        if view is None:
            return False
        data_low, data_high = bounds
        full_span = data_high - data_low
        low, high = view
        span = high - low
        min_span = min(MIN_VIEW_SPAN_S, full_span)
        new_span = max(min_span, min(span * float(factor), full_span))
        if low <= timestamp <= high:
            ratio = (timestamp - low) / span
        else:
            ratio = 0.5
        new_low = float(timestamp) - ratio * new_span
        new_low = max(data_low, min(new_low, data_high - new_span))
        return self._apply_view(new_low, new_low + new_span)

    def zoom_in(self):
        view = self._current_view()
        if view is None:
            return False
        return self.zoom_at((view[0] + view[1]) / 2, 0.5)

    def zoom_out(self):
        view = self._current_view()
        if view is None:
            return False
        return self.zoom_at((view[0] + view[1]) / 2, 2.0)

    def zoom_range(self, low, high):
        if not (_finite_number(low) and _finite_number(high)):
            return False
        low, high = float(low), float(high)
        if high < low:
            low, high = high, low
        if high - low < 1e-9:
            return False
        bounds = self._data_bounds()
        if bounds is None:
            return False
        data_low, data_high = bounds
        low = max(data_low, min(low, data_high))
        high = max(data_low, min(high, data_high))
        if high - low < 1e-9:
            return False
        return self._apply_view(low, high)

    def pan_by(self, seconds):
        if not _finite_number(seconds) or not seconds:
            return False
        view = self._current_view()
        if view is None:
            return False
        low, high = view
        span = high - low
        return self._apply_view(low + float(seconds), low + float(seconds) + span)

    def _pan_step(self, fraction):
        view = self._current_view()
        if view is None:
            return False
        return self.pan_by((view[1] - view[0]) * fraction)

    def reset_view(self):
        self._drag = None
        self._view = None
        self._style_toolbar()
        self._update_hint()
        self.redraw()

    def _ensure_cursors(self):
        bounds = self._sample_bounds()
        if bounds is None:
            return
        first, last = bounds
        if self.cursor_mode == CURSOR_SINGLE:
            if self._cursor_a is None or not self._cursor_a_manual:
                self._cursor_a = last
            else:
                self._cursor_a = min(max(self._cursor_a, first), last)
            return
        if self._cursor_a is None or not self._cursor_a_manual:
            self._cursor_a = first
        else:
            self._cursor_a = min(max(self._cursor_a, first), last)
        if self._cursor_b is None or not self._cursor_b_manual:
            self._cursor_b = last
        else:
            self._cursor_b = min(max(self._cursor_b, first), last)

    def _clamp_cursor(self, value):
        if not _finite_number(value):
            return None
        bounds = self._sample_bounds()
        value = float(value)
        if bounds is None:
            return value
        return min(max(value, bounds[0]), bounds[1])

    def _place_cursor(self, which, value, redraw=True, update=True):
        if which not in ("a", "b"):
            return False
        if which == "b" and self.cursor_mode != CURSOR_DUAL:
            self.cursor_mode = CURSOR_DUAL
        clamped = self._clamp_cursor(value)
        if clamped is None:
            return False
        if which == "a":
            self._cursor_a = clamped
            self._cursor_a_manual = True
        else:
            self._cursor_b = clamped
            self._cursor_b_manual = True
        self._active_cursor = which
        self._style_toolbar()
        if update:
            self._update_cursor_readout()
        if redraw:
            self._update_hint()
            self.redraw()
        return True

    def set_cursor_mode(self, mode):
        if mode not in CURSOR_MODES:
            return
        self.cursor_mode = mode
        if mode == CURSOR_SINGLE:
            if not self._cursor_a_manual:
                bounds = self._sample_bounds()
                self._cursor_a = None if bounds is None else bounds[1]
        else:
            bounds = self._sample_bounds()
            if bounds is not None:
                if self._cursor_a is None or not self._cursor_a_manual:
                    self._cursor_a = bounds[0]
                if self._cursor_b is None or not self._cursor_b_manual:
                    self._cursor_b = bounds[1]
        self._ensure_cursors()
        self._active_cursor = "a"
        self._style_toolbar()
        self._update_cursor_readout()
        self.redraw()

    def set_cursors(self, a, b=None):
        if b is None:
            if self._clamp_cursor(a) is None:
                return
            if self.cursor_mode == CURSOR_DUAL and self._cursor_b is None:
                bounds = self._sample_bounds()
                if bounds is not None:
                    self._cursor_b = bounds[1]
            self._place_cursor("a", a, redraw=False, update=False)
        else:
            if self._clamp_cursor(a) is None or self._clamp_cursor(b) is None:
                return
            self.cursor_mode = CURSOR_DUAL
            self._place_cursor("a", a, redraw=False, update=False)
            self._place_cursor("b", b, redraw=False, update=False)
            self._active_cursor = "a"
        self._style_toolbar()
        self._update_cursor_readout()
        self.redraw()

    def cursor_times(self):
        if self.cursor_mode == CURSOR_SINGLE:
            return () if self._cursor_a is None else (self._cursor_a,)
        times = [value for value in (self._cursor_a, self._cursor_b) if value is not None]
        return tuple(times)

    def value_at(self, key, timestamp):
        if key not in SIGNAL_ORDER or timestamp is None or not _finite_number(timestamp):
            return None
        xs = self._x
        values = self._values.get(key, ())
        if not xs or not values:
            return None
        if len(xs) == 1:
            value = values[0]
            return float(value) if _finite_number(value) else None
        stamp = float(timestamp)
        if stamp <= xs[0]:
            value = values[0]
            return float(value) if _finite_number(value) else None
        if stamp >= xs[-1]:
            value = values[-1]
            return float(value) if _finite_number(value) else None
        index = bisect.bisect_left(xs, stamp)
        if index < len(xs) and abs(xs[index] - stamp) <= 1e-9:
            value = values[index] if index < len(values) else None
            return float(value) if _finite_number(value) else None
        left, right = index - 1, index
        if right >= len(values) or left < 0:
            return None
        left_gap = stamp - xs[left]
        right_gap = xs[right] - stamp
        nearest = left if left_gap <= right_gap else right
        value = values[nearest]
        if xs[right] - xs[left] > GAP_S:
            return float(value) if _finite_number(value) else None
        left_value, right_value = values[left], values[right]
        if (_finite_number(left_value) and _finite_number(right_value)
                and xs[right] > xs[left]):
            ratio = (stamp - xs[left]) / (xs[right] - xs[left])
            return float(left_value) + (float(right_value) - float(left_value)) * ratio
        return float(value) if _finite_number(value) else None

    def cursor_snapshot(self):
        a = self._cursor_a
        b = self._cursor_b if self.cursor_mode == CURSOR_DUAL else None
        result = {
            "mode": self.cursor_mode,
            "a": a,
            "b": b,
            "delta_t": b - a if a is not None and b is not None else None,
            "values": {},
        }
        for key in self._selected_keys:
            value_a = self.value_at(key, a)
            value_b = self.value_at(key, b) if b is not None else None
            delta = (value_b - value_a
                     if value_a is not None and value_b is not None else None)
            result["values"][key] = {"a": value_a, "b": value_b, "delta": delta}
        return result

    def _update_cursor_readout(self):
        if not self._selected_keys:
            self.cursor_label.configure(text=self._text("graph_stats_none"))
            return
        if not self._x:
            self.cursor_label.configure(text=self._text("graph_cursor_no_data"))
            return
        snapshot = self.cursor_snapshot()
        if self.cursor_mode == CURSOR_SINGLE:
            lines = [self._text("graph_cursor_single_header").format(
                a=_format_time(snapshot["a"]))]
            for key in self._selected_keys:
                unit = self._units.get(key, "")
                lines.append(self._text("graph_cursor_single_line").format(
                    label=self._text(SIGNAL_LABELS[key]), unit=unit,
                    a=_format_value(snapshot["values"][key]["a"])))
        else:
            lines = [self._text("graph_cursor_dual_header").format(
                a=_format_time(snapshot["a"]), b=_format_time(snapshot["b"]),
                dt=_format_signed_time(snapshot["delta_t"]))]
            for key in self._selected_keys:
                unit = self._units.get(key, "")
                values = snapshot["values"][key]
                lines.append(self._text("graph_cursor_dual_line").format(
                    label=self._text(SIGNAL_LABELS[key]), unit=unit,
                    a=_format_value(values["a"]), b=_format_value(values["b"]),
                    delta=_format_signed_value(values["delta"])))
        self.cursor_label.configure(text="\n".join(lines))

    def _update_hint(self):
        if not hasattr(self, "hint_label"):
            return
        if self._view is not None:
            view = self._current_view()
            if view is not None:
                text = self._text("graph_controls_hint_zoom").format(
                    start=f"{view[0]:.2f}", end=f"{view[1]:.2f}")
            else:
                text = self._text("graph_controls_hint")
        else:
            text = self._text("graph_controls_hint")
        self.hint_label.configure(text=text)

    def _points_for(self, key, x_low, x_high, width):
        """Cache complete blocks, keeping exact extrema and gaps when zoomed out."""
        xs, values, runs = self._x, self._values[key], self._runs[key]
        start = bisect.bisect_left(xs, x_low)
        end = bisect.bisect_right(xs, x_high)
        count = end - start
        if count <= 3 * width:
            return [(xs[i], values[i], runs[i]) for i in range(start, end) if values[i] is not None]

        size = next((n for n in BLOCK_SIZES if count <= width * n), BLOCK_SIZES[-1])
        blocks = self._envelopes[key].setdefault(size, {})
        points = []
        index = start
        while index < end:
            stop = min(end, (index // size + 1) * size)
            selected = blocks.get(index) if stop - index == size else None
            if selected is None:
                indices = [i for i in range(index, stop) if values[i] is not None]
                if stop - index == size:
                    if len(indices) > 4:
                        indices = sorted({indices[0], indices[-1],
                                          min(indices, key=values.__getitem__),
                                          max(indices, key=values.__getitem__)})
                    blocks[index] = indices
                selected = indices
            points.extend((xs[i], values[i], runs[i]) for i in selected)
            index = stop
        return points

    def _draw_message(self, canvas, width, height, message):
        canvas.create_text(width / 2, height / 2, text=message, fill="#7f95aa",
                           font=("Segoe UI", 9), width=max(80, width - 30),
                           justify="center")

    @staticmethod
    def _line_kwargs(dash):
        return {"dash": dash} if dash else {}

    def _draw_series(self, canvas, key, points, map_x, map_y, tags):
        colour = SIGNAL_COLORS[key]
        dash = SIGNAL_DASHES.get(key)

        def draw_run(coords):
            if len(coords) >= 4:
                canvas.create_line(*coords, fill=colour, width=2, capstyle=tk.ROUND,
                                   joinstyle=tk.ROUND, tags=tags, **self._line_kwargs(dash))
            elif coords:
                px, py = coords
                canvas.create_oval(px - 2, py - 2, px + 2, py + 2, fill=colour,
                                   outline=colour, tags=tags)

        previous = None
        coords = []
        for stamp, value, run in points:
            if run != previous and coords:
                draw_run(coords)
                coords = []
            coords.extend((map_x(stamp), map_y(value)))
            previous = run
        draw_run(coords)
        if points and points[-1][0] == self._x[-1] and self._values[key][-1] is not None:
            px, py = coords[-2:]
            canvas.create_oval(px - 3, py - 3, px + 3, py + 3, fill=colour,
                               outline=BACKGROUND, width=1, tags=tags)

    def redraw(self):
        self._sync()
        canvas = self.canvas
        try:
            width, height = canvas.winfo_width(), canvas.winfo_height()
        except tk.TclError:
            return
        if width < 80 or height < 60:
            self._plot_geom = None
            return
        canvas.delete("all")
        selected = list(self._selected_keys)
        if not selected:
            self._plot_geom = None
            self._draw_message(canvas, width, height, self._text("graph_empty_selection"))
            self._update_hint()
            return
        bounds = self._data_bounds()
        if bounds is None:
            self._plot_geom = None
            self._draw_message(canvas, width, height, self._text("graph_empty"))
            self._update_hint()
            return
        x_low, x_high = self._current_view()
        plot_width = max(1, width - 66)
        point_map = {key: self._points_for(key, x_low, x_high, plot_width) for key in selected}
        if not any(point_map.values()):
            self._plot_geom = None
            if any(self._stats[key] is not None for key in selected):
                message = self._text("graph_no_points_in_view")
            else:
                message = self._text("graph_empty")
            self._draw_message(canvas, width, height, message)
            self._update_hint()
            return
        if self.layout == LAYOUT_SPLIT:
            geom = self._draw_split(canvas, width, height, selected, point_map, x_low, x_high)
        else:
            geom = self._draw_overlay(canvas, width, height, selected, point_map, x_low, x_high)
        self._plot_geom = geom
        if geom is not None:
            self._draw_cursors(canvas, geom)
            self._draw_drag_box(canvas, geom)
        self._update_hint()

    def _draw_overlay(self, canvas, width, height, selected, point_map, x_low, x_high):
        groups = group_selected_by_unit(selected, self._units)
        scales = []
        for unit, keys in groups:
            value_list = [point[1] for key in keys for point in point_map[key]]
            bounds = padded_range(value_list) or (0.0, 1.0)
            target = max(2, min(6, int(max(80, height - 80) / 55)))
            lo, hi, step, ticks = axis_scale(bounds[0], bounds[1], target=target)
            scales.append({"unit": unit, "keys": keys, "lo": lo, "hi": hi,
                           "step": step, "ticks": ticks})
        key_group = {}
        for index, scale in enumerate(scales):
            for key in scale["keys"]:
                key_group[key] = index
        legend_items = []
        for key in selected:
            label = self._text(SIGNAL_LABELS[key])
            stat = self._stats.get(key)
            unit = self._units.get(key, "")
            current = "—" if stat is None else f"{_format_value(stat[2])} {unit}".strip()
            text = f"{label}  {current}"
            group_index = key_group.get(key, 0)
            if group_index >= 2:
                group_scale = scales[group_index]
                text += "  [{}..{}]".format(
                    format_tick(group_scale["lo"], group_scale["step"]),
                    format_tick(group_scale["hi"], group_scale["step"]))
            legend_items.append((key, text))

        left = 54
        right = width - (54 if len(scales) >= 2 else 12)
        if right - left < 30:
            return None
        legend_left = left
        legend_right = width - 8
        legend_top = 5
        row_height = 15
        rows = 1
        cursor = legend_left
        for _key, text in legend_items:
            item_width = 23 + self._small_font.measure(text) + 12
            if cursor + item_width > legend_right and cursor > legend_left:
                rows += 1
                cursor = legend_left
            cursor += item_width
        top = legend_top + rows * row_height + 12
        bottom = height - 30
        if bottom - top < 24:
            return None
        cursor = legend_left
        legend_y = legend_top + row_height / 2
        for key, text in legend_items:
            item_width = 23 + self._small_font.measure(text) + 12
            if cursor + item_width > legend_right and cursor > legend_left:
                cursor = legend_left
                legend_y += row_height
            colour = SIGNAL_COLORS[key]
            dash = SIGNAL_DASHES.get(key)
            canvas.create_line(cursor, legend_y, cursor + 18, legend_y, fill=colour,
                               width=2, tags=("legend", f"legend_{key}"),
                               **self._line_kwargs(dash))
            canvas.create_text(cursor + 23, legend_y, text=text, anchor="w",
                               fill=colour, font=("Segoe UI", 8),
                               tags=("legend", f"legend_{key}"))
            cursor += item_width

        x_target = max(2, min(8, int((right - left) / 80)))
        x_step, x_ticks = time_axis_ticks(x_low, x_high, target=x_target)

        def map_x(value):
            px = left + (value - x_low) / (x_high - x_low) * (right - left)
            return max(left, min(right, px))

        for tick in x_ticks:
            px = map_x(tick)
            canvas.create_line(px, top, px, bottom, fill=GRID, tags=("grid", "x_grid"))
            canvas.create_text(px, bottom + 5, text=format_tick(tick, x_step),
                               anchor="n", fill=AXIS, font=("Consolas", 8),
                               tags=("axis", "x_tick"))
        canvas.create_text((left + right) / 2, height - 5, text=self._text("graph_time"),
                           anchor="s", fill=AXIS, font=("Segoe UI", 8), tags=("axis",))

        primary = scales[0]

        def map_y(scale, value):
            py = bottom - (value - scale["lo"]) / (scale["hi"] - scale["lo"]) * (bottom - top)
            return max(top, min(bottom, py))

        for tick in primary["ticks"]:
            py = map_y(primary, tick)
            canvas.create_line(left, py, right, py, fill=GRID, tags=("grid", "y_grid"))
            canvas.create_text(left - 6, py, text=format_tick(tick, primary["step"]),
                               anchor="e", fill=AXIS, font=("Consolas", 8),
                               tags=("axis", "y_tick_left"))
        if primary["unit"]:
            canvas.create_text(left, top - 4, text=primary["unit"], anchor="sw",
                               fill=AXIS, font=("Consolas", 8), tags=("axis",))
        if len(scales) >= 2:
            secondary = scales[1]
            for tick in secondary["ticks"]:
                py = map_y(secondary, tick)
                canvas.create_line(right, py, right + 3, py, fill=AXIS,
                                   tags=("axis", "y_tick_right"))
                canvas.create_text(right + 6, py,
                                   text=format_tick(tick, secondary["step"]),
                                   anchor="w", fill=AXIS, font=("Consolas", 8),
                                   tags=("axis", "y_tick_right"))
            if secondary["unit"]:
                canvas.create_text(right, top - 4, text=secondary["unit"], anchor="se",
                                   fill=AXIS, font=("Consolas", 8), tags=("axis",))
        canvas.create_rectangle(left, top, right, bottom, outline="#31465a",
                                tags=("plot",))

        for key in selected:
            scale = scales[key_group.get(key, 0)]
            self._draw_series(
                canvas, key, point_map[key], map_x, lambda value, active=scale: map_y(active, value),
                ("series", f"series_{key}"),
            )
        return {"left": left, "right": right, "top": top, "bottom": bottom,
                "panels": [(top, bottom)], "x_lo": x_low, "x_hi": x_high}

    def _draw_split(self, canvas, width, height, selected, point_map, x_low, x_high):
        left, right = 54, width - 12
        if right - left < 30:
            return None
        top, bottom_margin, gap = 6, 32, 8
        count = len(selected)
        usable = height - top - bottom_margin - gap * (count - 1)
        if usable < count * 16:
            return None
        panel_height = usable / count
        x_target = max(2, min(8, int((right - left) / 80)))
        x_step, x_ticks = time_axis_ticks(x_low, x_high, target=x_target)

        def map_x(value):
            px = left + (value - x_low) / (x_high - x_low) * (right - left)
            return max(left, min(right, px))

        panels = []
        for index, key in enumerate(selected):
            y0 = top + index * (panel_height + gap)
            y1 = y0 + panel_height
            title_height = 14 if panel_height >= 40 else 0
            plot_top = y0 + title_height
            plot_bottom = y1
            plot_height = plot_bottom - plot_top
            if plot_height < 8:
                continue
            bounds = padded_range(point[1] for point in point_map[key]) or (0.0, 1.0)
            target = max(2, min(5, int(plot_height / 30)))
            lo, hi, step, ticks = axis_scale(bounds[0], bounds[1], target=target)

            def map_y(value, low=lo, high=hi, top_edge=plot_top, bottom_edge=plot_bottom):
                py = bottom_edge - (value - low) / (high - low) * (bottom_edge - top_edge)
                return max(top_edge, min(bottom_edge, py))

            label = self._text(SIGNAL_LABELS[key])
            unit = self._units.get(key, "")
            colour = SIGNAL_COLORS[key]
            title = f"{label} [{unit}]" if unit else label
            stat = self._stats.get(key)
            current = "—" if stat is None else f"{_format_value(stat[2])} {unit}".strip()
            if title_height:
                canvas.create_text(left + 2, y0 + 1, text=title, anchor="nw", fill=colour,
                                   font=("Segoe UI", 8), tags=("panel_title", f"panel_{key}"))
                canvas.create_text(right - 2, y0 + 1, text=current, anchor="ne", fill=colour,
                                   font=("Consolas", 8), tags=("panel_title", f"panel_{key}"))
            else:
                canvas.create_text(left + 3, plot_top + 2, text=title, anchor="nw",
                                   fill=colour, font=("Segoe UI", 8),
                                   tags=("panel_title", f"panel_{key}"))
            for tick in x_ticks:
                px = map_x(tick)
                canvas.create_line(px, plot_top, px, plot_bottom, fill=GRID,
                                   tags=("grid", "x_grid", f"panel_{key}"))
            for tick in ticks:
                py = map_y(tick)
                canvas.create_line(left, py, right, py, fill=GRID,
                                   tags=("grid", "y_grid", f"panel_{key}"))
                if plot_height >= 24:
                    canvas.create_text(left - 5, py, text=format_tick(tick, step),
                                       anchor="e", fill=AXIS, font=("Consolas", 8),
                                       tags=("axis", f"panel_{key}"))
            canvas.create_rectangle(left, plot_top, right, plot_bottom, outline="#31465a",
                                    tags=("panel", f"panel_{key}"))
            if point_map[key]:
                self._draw_series(
                    canvas, key, point_map[key], map_x, map_y,
                    ("series", f"series_{key}", f"panel_{key}"),
                )
            else:
                canvas.create_text((left + right) / 2, (plot_top + plot_bottom) / 2,
                                   text="—", fill="#7f95aa", font=("Segoe UI", 8),
                                   tags=("panel", f"panel_{key}"))
            panels.append((plot_top, plot_bottom))
            if index == count - 1:
                for tick in x_ticks:
                    px = map_x(tick)
                    canvas.create_text(px, plot_bottom + 5, text=format_tick(tick, x_step),
                                       anchor="n", fill=AXIS, font=("Consolas", 8),
                                       tags=("axis", "x_tick"))
                canvas.create_text((left + right) / 2, height - 5,
                                   text=self._text("graph_time"), anchor="s", fill=AXIS,
                                   font=("Segoe UI", 8), tags=("axis",))
        if not panels:
            return None
        return {"left": left, "right": right, "top": panels[0][0], "bottom": panels[-1][1],
                "panels": panels, "x_lo": x_low, "x_hi": x_high}

    def _geom_pixel(self, timestamp, geom):
        width = geom["right"] - geom["left"]
        if width <= 0:
            return geom["left"]
        ratio = (timestamp - geom["x_lo"]) / (geom["x_hi"] - geom["x_lo"])
        px = geom["left"] + max(0.0, min(1.0, ratio)) * width
        return max(geom["left"], min(geom["right"], px))

    def _geom_time(self, pixel, geom):
        width = geom["right"] - geom["left"]
        if width <= 0:
            return geom["x_lo"]
        ratio = (pixel - geom["left"]) / width
        ratio = max(0.0, min(1.0, ratio))
        return geom["x_lo"] + ratio * (geom["x_hi"] - geom["x_lo"])

    def _event_in_plot(self, event):
        geom = self._plot_geom
        if geom is None:
            return None
        try:
            x, y = float(event.x), float(event.y)
        except (AttributeError, TypeError, ValueError):
            return None
        if not (geom["left"] <= x <= geom["right"]
                and geom["top"] <= y <= geom["bottom"]):
            return None
        return geom

    def _cursor_in_geom(self, which, geom):
        timestamp = self._cursor_a if which == "a" else self._cursor_b
        if timestamp is None or which == "b" and self.cursor_mode != CURSOR_DUAL:
            return None
        if timestamp < geom["x_lo"] - 1e-9 or timestamp > geom["x_hi"] + 1e-9:
            return None
        return self._geom_pixel(timestamp, geom)

    def _near_cursor(self, pixel, geom):
        best = None
        for which in ("a", "b"):
            px = self._cursor_in_geom(which, geom)
            if px is None:
                continue
            distance = abs(pixel - px)
            if distance <= 8 and (best is None or distance < best[0]):
                best = (distance, which, px)
        return None if best is None else (best[1], best[2])

    def _choose_cursor_for_click(self, pixel, geom):
        if self.cursor_mode != CURSOR_DUAL:
            return "a"
        px_a = self._cursor_in_geom("a", geom)
        px_b = self._cursor_in_geom("b", geom)
        if px_a is None and px_b is None:
            return "a"
        if px_a is None:
            return "b"
        if px_b is None:
            return "a"
        distance_a, distance_b = abs(pixel - px_a), abs(pixel - px_b)
        if abs(distance_a - distance_b) <= 1e-9:
            return self._active_cursor
        return "a" if distance_a < distance_b else "b"

    def _on_press(self, event):
        self.canvas.focus_set()
        geom = self._event_in_plot(event)
        if geom is None:
            return
        near = self._near_cursor(float(event.x), geom)
        if near is not None:
            which, px = near
            self._active_cursor = which
            self._drag = {"kind": "cursor", "which": which, "geom": geom,
                          "offset": float(event.x) - px, "start_x": float(event.x)}
            self.redraw()
            return
        self._drag = {"kind": "select", "geom": geom, "start_x": float(event.x),
                      "start_y": float(event.y)}

    def _on_motion(self, event):
        drag = self._drag
        if drag is None:
            return
        try:
            x, y = float(event.x), float(event.y)
        except (AttributeError, TypeError, ValueError):
            return
        kind = drag["kind"]
        geom = drag["geom"]
        if kind == "cursor":
            pixel = max(geom["left"], min(geom["right"], x - drag["offset"]))
            self._place_cursor(drag["which"], self._geom_time(pixel, geom),
                               redraw=False, update=False)
            self._update_cursor_readout()
            self.redraw()
        elif kind == "select":
            if abs(x - drag["start_x"]) >= 6:
                drag["kind"] = "box"
                drag["x0"] = max(geom["left"], min(geom["right"], drag["start_x"]))
                drag["x1"] = max(geom["left"], min(geom["right"], x))
                self.redraw()
        elif kind == "box":
            drag["x1"] = max(geom["left"], min(geom["right"], x))
            self.redraw()
        elif kind == "pan":
            width = geom["right"] - geom["left"]
            if width <= 0:
                return
            view_low, view_high = drag["view0"]
            span = view_high - view_low
            shift = -(x - drag["start_x"]) * span / width
            self._apply_view(view_low + shift, view_low + shift + span, redraw=False)
            self._update_hint()
            self.redraw()

    def _on_release(self, event):
        drag = self._drag
        self._drag = None
        if drag is None:
            return
        try:
            x = float(event.x)
        except (AttributeError, TypeError, ValueError):
            x = drag.get("start_x", 0.0)
        kind = drag["kind"]
        geom = drag["geom"]
        if kind == "select":
            pixel = max(geom["left"], min(geom["right"], x))
            timestamp = self._geom_time(pixel, geom)
            which = self._choose_cursor_for_click(pixel, geom)
            self._place_cursor(which, timestamp, redraw=False, update=False)
            self._update_cursor_readout()
            self.redraw()
        elif kind == "box":
            x0 = min(drag["x0"], max(geom["left"], min(geom["right"], x)))
            x1 = max(drag["x0"], max(geom["left"], min(geom["right"], x)))
            if x1 - x0 >= 6:
                self.zoom_range(self._geom_time(x0, geom), self._geom_time(x1, geom))
            else:
                self.redraw()
        elif kind == "pan":
            self._style_toolbar()
            self._update_hint()
            self.redraw()
        else:
            self._update_cursor_readout()
            self.redraw()

    def _on_pan_press(self, event):
        self.canvas.focus_set()
        geom = self._event_in_plot(event)
        if geom is None:
            return "break"
        view = self._current_view()
        if view is None:
            return "break"
        self._drag = {"kind": "pan", "geom": geom, "start_x": float(event.x),
                      "view0": view}
        return "break"

    def _on_wheel(self, event):
        geom = self._event_in_plot(event)
        if geom is None:
            return "break"
        try:
            delta = float(event.delta)
        except (AttributeError, TypeError, ValueError):
            return "break"
        if not delta:
            return "break"
        factor = 0.8 ** (delta / 120.0)
        self.zoom_at(self._geom_time(float(event.x), geom), factor)
        return "break"

    def _on_linux_wheel(self, event, direction):
        geom = self._event_in_plot(event)
        if geom is None:
            return "break"
        factor = 0.8 if direction > 0 else 1.25
        self.zoom_at(self._geom_time(float(event.x), geom), factor)
        return "break"

    def _draw_cursors(self, canvas, geom):
        positions = {}
        items = [("a", self._cursor_a)]
        if self.cursor_mode == CURSOR_DUAL:
            items.append(("b", self._cursor_b))
        for which, timestamp in items:
            px = self._cursor_in_geom(which, geom)
            if px is None:
                continue
            positions[which] = (px, timestamp)
            colour = CURSOR_COLORS[which]
            cursor_width = 2 if which == self._active_cursor else 1
            for top, bottom in geom["panels"]:
                canvas.create_line(px, top, px, bottom, fill=colour, width=cursor_width,
                                   dash=(5, 3), tags=("cursor", f"cursor_{which}"))
        top = geom["top"]
        right, left = geom["right"], geom["left"]
        for which in ("a", "b"):
            if which not in positions:
                continue
            px, timestamp = positions[which]
            text = f"{which.upper()} {_format_time(timestamp)}"
            width = self._small_font.measure(text) + 6
            if which == "a":
                anchor = "nw" if px + 4 + width <= right else "ne"
                lx = px + 4 if anchor == "nw" else px - 4
            else:
                anchor = "ne" if px - 4 - width >= left else "nw"
                lx = px - 4 if anchor == "ne" else px + 4
            item = canvas.create_text(lx, top + 2, text=text, anchor=anchor,
                                      fill=CURSOR_COLORS[which], font=("Consolas", 8),
                                      tags=("cursor", "cursor_label", f"cursor_label_{which}"))
            bbox = canvas.bbox(item)
            if bbox:
                rect = canvas.create_rectangle(bbox[0] - 2, bbox[1] - 1,
                                               bbox[2] + 2, bbox[3] + 1,
                                               fill=BACKGROUND, outline="",
                                               tags=("cursor_bg",))
                canvas.tag_lower(rect, item)
        if (self.cursor_mode == CURSOR_DUAL
                and "a" in positions and "b" in positions):
            px_a, time_a = positions["a"]
            px_b, time_b = positions["b"]
            if abs(px_b - px_a) >= 1:
                arrow_y = top + 19
                canvas.create_line(px_a, arrow_y, px_b, arrow_y, fill=CURSOR_DELTA_COLOR,
                                   width=1, arrow=tk.BOTH, arrowshape=(5, 6, 3),
                                   tags=("cursor", "cursor_delta"))
                item = canvas.create_text((px_a + px_b) / 2, arrow_y + 2,
                                          text=f"Δt {_format_signed_time(time_b - time_a)}",
                                          anchor="n", fill=CURSOR_DELTA_COLOR,
                                          font=("Consolas", 8),
                                          tags=("cursor", "cursor_delta", "cursor_delta_label"))
                bbox = canvas.bbox(item)
                if bbox:
                    rect = canvas.create_rectangle(bbox[0] - 2, bbox[1] - 1,
                                                   bbox[2] + 2, bbox[3] + 1,
                                                   fill=BACKGROUND, outline="",
                                                   tags=("cursor_bg",))
                    canvas.tag_lower(rect, item)

    def _draw_drag_box(self, canvas, geom):
        drag = self._drag
        if not drag or drag.get("kind") != "box":
            return
        x0 = max(geom["left"], min(geom["right"], drag.get("x0", geom["left"])))
        x1 = max(geom["left"], min(geom["right"], drag.get("x1", x0)))
        if x1 - x0 < 1:
            return
        canvas.create_rectangle(x0, geom["top"], x1, geom["bottom"],
                                outline="#7cc4ff", fill="#1e5f8c", stipple="gray25",
                                width=1, tags=("zoom_box",))
