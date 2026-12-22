import tkinter as tk
from tkinter import ttk


from .i18n import FAULT_TABLES as TABLES, FAW_DYNO_TEXT


def decode(source, value, english=False):
    if not value:
        return "OK" if english else "无故障"
    table = TABLES[source]
    parts = [label[english] for bit, label in table.items() if value & bit]
    unknown = value & ~sum(table)
    if unknown:
        parts.append(("Unknown" if english else "未知位") + f" 0x{unknown:X}")
    return " / ".join(parts)


def show_codes(parent, english, source="CAN Type 2", value=0):
    window = tk.Toplevel(parent)
    window.title("Fault lookup" if english else "故障码查询")
    panel = ttk.Frame(window, padding=14)
    panel.pack(fill="both", expand=True)
    channel = tk.StringVar(window, source)
    code = tk.StringVar(window, f"0x{value:02X}")
    ttk.Combobox(panel, textvariable=channel, values=list(TABLES), state="readonly",
                 width=18).grid(row=0, column=0)
    ttk.Entry(panel, textvariable=code, width=16).grid(row=0, column=1)
    ttk.Label(panel, text="17 / 0x11").grid(row=0, column=2)
    result = ttk.Label(panel, foreground="#b04020", wraplength=490)
    result.grid(row=1, column=0, columnspan=3, sticky="w", pady=10)
    rows = ttk.Treeview(panel, columns=("hex", "dec", "name"), show="headings", height=11)
    for key, title, width in zip(rows["columns"], ("HEX", "DEC", "Meaning" if english else "含义"), (110, 80, 320)):
        rows.heading(key, text=title)
        rows.column(key, width=width)
    rows.grid(row=2, column=0, columnspan=3)
    note = ("FAW position hold trips when tracking error exceeds 5° for 250 ms. "
            "Check load and deceleration. Export diagnostics before reset." if english else
            "FAW 定位保持时，实际角度超前或落后规划角度超过 5° 并持续 250 ms 会停机。请核对负载及减速轨迹，复位前导出诊断包。")
    advice = ttk.Label(panel, wraplength=490)
    advice.grid(row=3, column=0, columnspan=3, pady=10)

    def refresh(*args):
        raw = code.get().strip().lower()
        try:
            mask = int(raw, 16 if raw.startswith("0x") else 10)
            if not 0 <= mask <= 0xFFFFFFFF:
                raise ValueError
            result.configure(text=decode(channel.get(), mask, english))
        except ValueError:
            result.configure(text="Invalid code" if english else "请输入十进制或 0x 开头的十六进制值")
            mask = 0
        warning = ""
        if channel.get() == "CAN Type 21":
            if mask & 0x10000:
                warning = FAW_DYNO_TEXT["overcurrent_advice"][int(english)]
            elif mask & 0x4000:
                warning = note
        advice.configure(text=warning)
        rows.delete(*rows.get_children())
        for bit, label in TABLES[channel.get()].items():
            item = rows.insert("", "end", values=(f"0x{bit:02X}", bit, label[english]))
            if mask & bit:
                rows.selection_add(item)

    channel.trace_add("write", refresh)
    code.trace_add("write", refresh)
    refresh()
    return window
