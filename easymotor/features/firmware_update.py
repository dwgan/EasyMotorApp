"""Local RS04 firmware updates on the engineering CAN connection."""

from pathlib import Path
import queue
import threading
from tkinter import filedialog, messagebox, ttk
import tkinter as tk

from easymotor.i18n import FIRMWARE_UPDATE_TEXT
from easymotor.services.firmware_update import (
    APP, BOOT, RAM, details, format_version, inspect_firmware, install, probe,
)



class FirmwareUpdatePanel(ttk.Frame):
    def __init__(self, master, *, language, target, idle, changed, refresh_motor, adopt_factory_node):
        super().__init__(master, padding=12)
        self.language = language
        self.target = target  # (connected transport, node ID, UID bytes), or None
        self.idle = idle
        self.changed = changed
        self.refresh_motor = refresh_motor
        self.adopt_factory_node = adopt_factory_node
        self.identified_target = None
        self.device = None
        self.image = None
        self.filename = ""
        self.clear_config = tk.BooleanVar(value=False)
        self.extra = (None, 0)
        self.channel = None
        self._after = None
        self._status = None
        self._status_args = {}
        self.widgets = {}
        self.device_text = tk.StringVar()
        self.image_text = tk.StringVar()
        self.boot_text = tk.StringVar()
        self.status_text = tk.StringVar()

        self.fields = []
        for row in range(4):
            title = ttk.Label(self)
            value = ttk.Label(self, text="—", anchor="w")
            title.grid(row=row*2, column=0, sticky="w", pady=(6,0))
            value.grid(row=row*2+1, column=0, sticky="w")
            self.fields.append((title,value))
        for row, (key, handler) in enumerate((("probe", self.read_device), ("browse", self.choose_image), ("install", self.start_install))):
            self.widgets[key] = ttk.Button(self, command=handler)
            self.widgets[key].grid(row=row*2, rowspan=2, column=1, sticky="ew", padx=8)
        self.clear_widget = ttk.Checkbutton(self, variable=self.clear_config)
        self.clear_widget.grid(row=6, rowspan=2, column=1, sticky="w")
        ttk.Label(self,textvariable=self.image_text).grid(row=8,column=0,columnspan=2,sticky="w")
        self.progress = ttk.Progressbar(self, mode="determinate")
        self.progress.grid(row=9,column=0,columnspan=2,sticky="ew",pady=6)
        from tkinter.scrolledtext import ScrolledText
        self.log = ScrolledText(self, height=6, wrap="word", state="disabled")
        self.log.grid(row=10,column=0,columnspan=2,sticky="nsew")
        self.columnconfigure(0,weight=1)
        self.rowconfigure(10,weight=1)
        self.refresh_language()

    @property
    def busy(self):
        return self.channel is not None

    def text(self, key, **values):
        if "version" in values:
            values["version"] = format_version(values["version"])
        return FIRMWARE_UPDATE_TEXT[key][int(self.language() == "en")].format(**values)

    def refresh_language(self):
        for key, widget in self.widgets.items():
            widget.configure(text=self.text(key))
        self.image_text.set(self.text("selected", name=self.filename, version=self.image.version)
                            if self.image else self.text("empty"))
        for (title,_), key in zip(self.fields, ("chip_label","uid_label","boot_label","app_label")):
            title.configure(text=self.text(key))
        self.clear_widget.configure(text=self.text("clear_config"))
        self.status_text.set(self.text(self._status, **self._status_args) if self._status else "")

    def _report(self, key, **values):
        if key != self._status or values != self._status_args:
            self.log.configure(state="normal")
            if key == self._status == "transferring":
                self.log.delete("end-2l linestart", "end-1c")
            self.log.insert("end", self.text(key, **values) + "\n")
            self.log.see("end")
            self.log.configure(state="disabled")
        self._status, self._status_args = key, values
        self.status_text.set(self.text(key, **values))

    def refresh_state(self):
        target = self.target()
        if self.identified_target is not None and target != self.identified_target:
            self.device = self.identified_target = None
            self._status = None
            self.status_text.set("")
            self.progress.configure(value=0)
        values = ["—"] * 4
        if self.device and target:
            mode, version, uid = self.device
            third, other = self.extra
            words = [int.from_bytes(uid[i:i+4],"little") for i in (0,4)]
            values[0] = "STM32G564RE"
            values[1] = "-".join(f"0x{word:08X}" for word in words) + ("-—" if third is None else f"-0x{third:08X}")
            versions = (other, version) if mode == APP else (version, other)
            values[2:] = [format_version(v) if v else "—" for v in versions]
        for (_, label), value in zip(self.fields, values):
            label.configure(text=value)
        available = bool(target and not self.busy and self.idle())
        self.widgets["probe"].configure(state="normal" if available else "disabled")
        self.widgets["browse"].configure(state="disabled" if self.busy else "normal")
        self.clear_widget.configure(state="disabled" if self.busy else "normal")
        self.widgets["install"].configure(state="normal" if available and self.device and self.device[0] in (APP,BOOT) and self.image else "disabled")

    def choose_image(self):
        if self.busy: return
        path = filedialog.askopenfilename(parent=self, title=self.text("browse"), filetypes=[("RS04 App BIN","*.bin")])
        if not path: return
        self.image = None
        try:
            self.image = inspect_firmware(Path(path))
            self.filename = Path(path).name
        except (OSError, ValueError, RuntimeError) as exc:
            self._report("failed",detail=str(exc))
        self.refresh_language()
        self.refresh_state()

    def read_device(self):
        self._start(False)

    def start_install(self):
        self._start(True)

    def _start(self, writing):
        target = self.target()
        if self.busy or not target or not self.idle():
            return
        if writing and (self.image is None or self.identified_target != target or not self.device):
            return
        transport, node, uid = target
        full = writing and self.clear_config.get()
        if full and not messagebox.askyesno(self.clear_widget.cget("text"),
                self.text("confirm_clear"),
                parent=self, default="no"): return
        try:
            channel = transport.acquire_firmware_channel()
        except (OSError, RuntimeError) as exc:
            self._report("failed", detail=str(exc))
            return
        self.channel = channel
        if not writing:
            self.device = self.identified_target = None
        self.progress.configure(maximum=100, value=0)
        self._report("matching" if writing else "read")
        self.changed()
        events = queue.Queue()
        image = self.image

        def progress(stage, confirmed, total):
            events.put(("progress", (stage, confirmed, total)))

        def run():
            try:
                result = install(channel,node,uid,image,progress,clear_config=full) if writing else probe(channel,node)
                extra = details(channel,127 if full else node)
                events.put(("done", (result,extra)))
            except Exception as exc:
                events.put(("error", exc))

        threading.Thread(target=run, name="easymotor-firmware", daemon=True).start()
        self._after = self.after(40, self._poll, events, channel, target, writing, full)

    def _poll(self, events, channel, target, writing, full):
        self._after = None
        if self.channel is not channel:
            return
        while not events.empty():
            event, data = events.get_nowait()
            if event == "progress":
                stage, done, total = data
                if stage != "verified":
                    self._report(stage, done=done, total=total)
                if stage in ("transferring", "staging_app", "staging_boot", "restoring"):
                    self.progress.configure(maximum=total, value=done)
                continue
            channel.close()
            self.channel = None
            if event == "done":
                data,self.extra = data
            if event == "error":
                if isinstance(data, TimeoutError):
                    self._report("no_reply")
                else:
                    self._report("failed", detail=str(data))
            elif self.target() != target or data[2] != target[2]:
                self._report("mismatch")
            else:
                if full:
                    self.adopt_factory_node(target)
                    target = self.target()
                    self.clear_config.set(False)
                self.identified_target, self.device = target, data
                self._report("verified" if writing else "ready", version=data[1])
            if writing or (self.device and self.device[0] in (BOOT, RAM)):
                self.refresh_motor(target)
            self.changed()
            return
        self._after = self.after(40, self._poll, events, channel, target, writing, full)

    def on_disconnect(self):
        if self._after is not None:
            self.after_cancel(self._after)
            self._after = None
        if self.channel is not None:
            self.channel.close()
            self.channel = None
            self._report("interrupted")
        else:
            self._status = None
            self.status_text.set("")
            self.progress.configure(value=0)
        self.device = self.identified_target = None
