"""FAW speed PI transactions. Each CAN write contains both gains."""
from __future__ import annotations

import re
import struct

from easymotor.protocols.can_motor import CanFrame, make_id, split_id

CAPABILITY = 0x7090
SIGNATURE = 0x50490101
ACTIVE, SAVED, DEFAULT = 0x7091, 0x7092, 0x7093
REGISTERS = (CAPABILITY, ACTIVE, SAVED, DEFAULT)


def check_word(word: int) -> None:
    if not 300 <= (word & 0xffff) <= 1200 or not 100 <= (word >> 16) <= 1000:
        raise ValueError("range")


def encode(kp: str, ki: str) -> int:
    def fixed(text):
        match = re.fullmatch(r"0?\.([0-9]{1,4})", text.strip())
        if not match:
            raise ValueError("range")
        return int(match[1].ljust(4, "0"))

    word = fixed(kp) | fixed(ki) << 16
    check_word(word)
    return word


def format_gains(word: int) -> tuple[str, str]:
    return f"{(word & 0xffff) / 10000:.4f}", f"{(word >> 16) / 10000:.4f}"


class SpeedPITransaction:
    """Read the selected node again before writing. Never repeat a write."""

    def __init__(self, node: int, host: int, action: str, values: dict[int, int], draft: int | None):
        if action not in ("read", "write", "reset", "save"):
            raise ValueError("read_first")
        self.node, self.host = node, host
        self.action = action
        self.original = values
        self.values = {}
        self.pending = list(REGISTERS)
        self.write_sent = False
        if action != "read":
            if values.get(CAPABILITY) != SIGNATURE or not all(i in values for i in REGISTERS):
                raise ValueError("read_first")
            self.request = values[DEFAULT] if action == "reset" else draft
            if self.request is None:
                raise ValueError("range")
            check_word(self.request)

    def read(self) -> CanFrame:
        return CanFrame(make_id(17, self.host, self.node), struct.pack("<H6x", self.pending[0]))

    def receive(self, frame: CanFrame) -> CanFrame | None:
        """Return a single write when preflight passes, otherwise advance pending reads."""
        kind, source, target = split_id(frame.arbitration_id)
        if kind != 17 or (source & 255) != self.node or target != self.host or len(frame.data) != 8:
            return None
        index, reserved, value = struct.unpack("<HHI", frame.data)
        if index != self.pending[0]:
            return None
        if reserved or source >> 8:
            raise ValueError("unsupported" if index == CAPABILITY else "rejected")
        if index == CAPABILITY:
            if value != SIGNATURE:
                raise ValueError("unsupported")
        else:
            check_word(value)
        self.values[index] = value
        self.pending.pop(0)
        if self.pending or self.action == "read":
            return None
        if self.write_sent:
            expected = self.request if self.action == "save" else self.original[SAVED]
            if self.values[ACTIVE] != self.request or self.values[SAVED] != expected:
                raise ValueError("mismatch")
            return None
        if self.original != self.values:
            raise ValueError("changed")
        dest = SAVED if self.action == "save" else ACTIVE
        self.write_sent = True
        self.pending = [ACTIVE, SAVED]
        return CanFrame(make_id(18, self.host, self.node), struct.pack("<H2xI", dest, self.request))
