"""Bounded, wrap-aware plots for the serial encoder diagnostic stream."""

from collections import deque
import math
import time
import tkinter as tk
from tkinter import ttk


class AngleTraceBuffer:
    """Store recent samples in degrees; ``None`` marks an unavailable channel."""

    def __init__(self, max_samples=1200, window_seconds=15.0, gap_seconds=1.0):
        if max_samples < 2 or window_seconds <= 0 or gap_seconds <= 0:
            raise ValueError("invalid angle plot limits")
        self.samples = deque(maxlen=max_samples)
        self.window_seconds = float(window_seconds)
        self.gap_seconds = float(gap_seconds)

    @staticmethod
    def _angle(value):
        if value is None:
            return None
        try:
            result = float(value)
        except (ValueError, TypeError, OverflowError):
            return None
        return result % 360.0 if math.isfinite(result) else None

    def append(self, timestamp, mechanical, virtual_electrical, measured_electrical):
        timestamp = float(timestamp)
        if not math.isfinite(timestamp):
            raise ValueError("sample timestamp must be finite")
        if self.samples and timestamp < self.samples[-1][0]:
            raise ValueError("sample timestamps must be monotonic")
        self.samples.append((timestamp, self._angle(mechanical),
                             self._angle(virtual_electrical), self._angle(measured_electrical)))

    def clear(self):
        self.samples.clear()

    def segments(self, channel, now):
        """Return lines without joining unavailable data, stale gaps or wraps."""
        if channel not in (0, 1, 2):
            raise ValueError("unknown angle channel")
        cutoff = now - self.window_seconds
        lines = []
        line = []
        previous = None
        for sample in self.samples:
            stamp, angle = sample[0], sample[channel + 1]
            if stamp < cutoff or stamp > now:
                continue
            if angle is None:
                if line:
                    lines.append(line)
                line, previous = [], None
                continue
            if previous is not None and (
                stamp - previous[0] > self.gap_seconds
                or abs(angle - previous[1]) > 180.0
            ):
                if line:
                    lines.append(line)
                line = []
            line.append((stamp, angle))
            previous = (stamp, angle)
        if line:
            lines.append(line)
        return lines


class EncoderAnglePlot(ttk.Frame):
    """Responsive three-channel angle plot; all methods run on Tk's UI thread."""

    _CHANNELS = (
        ("Rotor mechanical", "转子机械角", "#2670bd"),
        ("Forced electrical", "虚拟电角", "#e28419"),
        ("Encoder electrical", "编码器电角", "#15845d"),
    )

    def __init__(self, parent, **kwargs):
        super().__init__(parent, **kwargs)
        self.buffer = AngleTraceBuffer()
        self._language = "en"
        self._legend_labels = []
        legend = ttk.Frame(self)
        legend.pack(fill=tk.X, padx=6, pady=(2, 4))
        for english, _, colour in self._CHANNELS:
            label = ttk.Label(legend, text="● " + english, foreground=colour)
            label.pack(side=tk.LEFT, padx=(0, 14))
            self._legend_labels.append(label)
        self.canvas = tk.Canvas(self, background="#ffffff", height=250, highlightthickness=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.bind("<Configure>", self._on_resize)
        self._timer = self.after(200, self._tick)

    def append_sample(self, timestamp, mechanical, virtual_electrical, measured_electrical):
        self.buffer.append(timestamp, mechanical, virtual_electrical, measured_electrical)

    def set_language(self, language):
        self._language = "zh" if language in ("zh", "zh_CN") else "en"
        for widget, (english, chinese, _) in zip(self._legend_labels, self._CHANNELS):
            widget.configure(text="● " + (chinese if self._language == "zh" else english))
        self._draw()

    def clear(self):
        self.buffer.clear()
        self._draw()

    def destroy(self):
        if self._timer is not None:
            self.after_cancel(self._timer)
            self._timer = None
        super().destroy()

    def _on_resize(self, _event):
        self._draw()

    def _tick(self):
        self._draw()
        self._timer = self.after(200, self._tick)

    def _draw(self):
        canvas = self.canvas
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if width < 100 or height < 80:
            return
        canvas.delete("all")
        left, right, top, bottom = 48, width - 16, 12, height - 30
        if right <= left or bottom <= top:
            return
        now = time.monotonic()
        for degree in (0, 90, 180, 270, 360):
            y = bottom - (bottom - top) * degree / 360.0
            canvas.create_line(left, y, right, y, fill="#dce4ec")
            canvas.create_text(left - 6, y, text=str(degree), anchor=tk.E, fill="#4b5563")
        for seconds in (0, 5, 10, 15):
            x = right - (right - left) * seconds / self.buffer.window_seconds
            canvas.create_line(x, top, x, bottom, fill="#edf1f5")
            canvas.create_text(x, bottom + 8, text=f"-{seconds}s" if seconds else (
                "现在" if self._language == "zh" else "now"),
                               anchor=tk.N, fill="#4b5563")
        canvas.create_text(5, top, text="°", anchor=tk.NW, fill="#4b5563")
        for index, (_, _, colour) in enumerate(self._CHANNELS):
            for segment in self.buffer.segments(index, now):
                coords = []
                for stamp, angle in segment:
                    coords.extend((right - (right - left) * (now - stamp) / self.buffer.window_seconds,
                                   bottom - (bottom - top) * angle / 360.0))
                if len(coords) >= 4:
                    canvas.create_line(*coords, fill=colour, width=2)
                elif coords:
                    x, y = coords
                    canvas.create_oval(x - 2, y - 2, x + 2, y + 2, fill=colour, outline=colour)
