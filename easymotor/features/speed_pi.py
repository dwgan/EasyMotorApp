"""FAW speed tuning in Advanced > Overview. Never send motion commands."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from easymotor.i18n import SPEED_PI_TEXT as _TEXT
from easymotor.protocols.can_motor import split_id
from easymotor.services.speed_pi import (
    ACTIVE, SAVED, DEFAULT, REGISTERS, SpeedPITransaction, encode, format_gains,
)
from easymotor.theme import MUTED_TEXT, WARNING_TEXT


class SpeedPIPanel(ttk.LabelFrame):
    def __init__(self, parent, language, target, ready, changed, log):
        super().__init__(parent, padding=(8, 4))
        self.language, self.target, self.ready = language, target, ready
        self.changed, self.log = changed, log
        self.device = self.timer = self.transaction = None
        self.awaiting_reply = False
        self.values = {}
        self.status = "read_first"
        self.kp, self.ki = tk.StringVar(self), tk.StringVar(self)
        row = ttk.Frame(self)
        row.pack(anchor="w")
        self.entries = []
        for label, var in (("Kp (Apeak/rpm)", self.kp), ("Ki (Apeak/(rpm·s))", self.ki)):
            ttk.Label(row, text=label).pack(side="left")
            box = ttk.Entry(row, textvariable=var, width=8)
            box.pack(side="left", padx=(4, 10))
            self.entries.append(box)
        self.buttons = {}
        for action in ("read", "write", "reset", "save"):
            button = ttk.Button(row, width=-7, command=lambda a=action: self.begin(a))
            button.pack(side="left", padx=3)
            self.buttons[action] = button
        self.summary = ttk.Label(self)
        self.summary.pack(anchor="w")
        self.message = ttk.Label(self)
        self.message.pack(anchor="w")
        self.refresh_language()

    @property
    def busy(self):
        return self.transaction is not None

    def refresh_language(self):
        en = self.language() == "en"
        self.configure(text=_TEXT["title"][en])
        for action, button in self.buttons.items():
            button.configure(text=_TEXT[action][en])
        labels = ("RAM", "Flash", _TEXT["default"][en])
        pairs = [" / ".join(format_gains(self.values[i])) if i in self.values else "—"
                 for i in (ACTIVE, SAVED, DEFAULT)]
        self.summary.configure(text="Kp / Ki     " + "       ".join(
            f"{name}  {pair}" for name, pair in zip(labels, pairs)))
        self.message.configure(text=_TEXT[self.status][en], foreground=(
            MUTED_TEXT if self.status in ("read_first", "busy") or self.status.startswith("ok_")
            else WARNING_TEXT))

    def reset(self, status="read_first"):
        self._cancel_timeout()
        self.device = self.transaction = None
        self.values = {}
        self.kp.set("")
        self.ki.set("")
        self.status = status
        self.refresh_language()

    def refresh_state(self):
        available = self.ready()
        if self.busy and not available:
            self.reset("io")
        elif self.device is not None and self.target() != self.device:
            self.reset()
        enabled = not self.busy and available
        editable = enabled and bool(self.values)
        for entry in self.entries:
            entry.configure(state="normal" if editable else "disabled")
        for key, button in self.buttons.items():
            button.configure(state="normal" if editable or (enabled and key == "read") else "disabled")

    def begin(self, action):
        self.refresh_state()
        if self.busy or not self.ready():
            return
        self.device = self.target()
        _, _, node, host = self.device
        try:
            draft = encode(self.kp.get(), self.ki.get()) if action in ("write", "save") else None
            self.transaction = SpeedPITransaction(node, host, action, self.values, draft)
        except ValueError as exc:
            self.status = str(exc)
            self.refresh_language()
            return
        self.status = "busy"
        self.refresh_language()
        self.changed()
        self._read()

    def _cancel_timeout(self):
        self.awaiting_reply = False
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = None

    def _fail(self, reason):
        self.log("error", f"FAW PI: {reason}\n")
        self.reset(reason)
        self.changed()

    def _send(self, frame):
        if not self.busy or self.target() != self.device or not self.ready():
            self._fail("io")
            return False
        try:
            self.device[0].send(frame)
            return True
        except (OSError, RuntimeError, ValueError):
            self._fail("io")
            return False

    def _read(self, attempt=1):
        self.timer = None
        if not self.busy:
            return
        if attempt > 3:
            self._fail("timeout")
            return
        self.awaiting_reply = True
        self.timer = self.after(300, self._read, attempt + 1)
        self._send(self.transaction.read())

    def receive(self, frame):
        tx = self.transaction
        if tx is None or split_id(frame.arbitration_id)[0] != 17 or len(frame.data) != 8:
            return False
        index = int.from_bytes(frame.data[:2], "little")
        if index not in REGISTERS:
            return False
        if not self.awaiting_reply:
            return True  # The post-write readback request has not been sent yet.
        if self.target() != self.device or not self.ready():
            self._fail("io")
            return True
        before = tx.pending[0]
        try:
            write = tx.receive(frame)
        except ValueError as exc:
            self._fail(str(exc))
            return True
        if tx.pending and tx.pending[0] == before:
            return True  # Ignore stale indexes or another node without extending the timeout.
        self._cancel_timeout()
        if write is not None:
            if self._send(write):
                self.timer = self.after(70 if tx.action == "save" else 5, self._read)
        elif tx.pending:
            self._read()
        else:
            self.values = tx.values
            kp, ki = format_gains(self.values[ACTIVE])
            self.kp.set(kp)
            self.ki.set(ki)
            self.transaction = None
            self.status = {"read": "ok_read", "save": "ok_save"}.get(tx.action, "ok_ram")
            self.log("event", f"FAW PI {tx.action} verified  Kp={kp}  Ki={ki}\n")
            self.refresh_language()
            self.changed()
        return True
