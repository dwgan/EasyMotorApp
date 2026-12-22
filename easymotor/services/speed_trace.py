"""Optional, ordered FAW speed-loop snapshots. No write or control traffic."""
import math
import struct
from typing import NamedTuple

from easymotor.services.speed_pi import ACTIVE, CAPABILITY, SIGNATURE, check_word

PI_PAIR, PI_OUTPUT, PI_STATUS = 0x7094, 0x7095, 0x7096
PI_READS = (CAPABILITY, ACTIVE, PI_PAIR, PI_OUTPUT, PI_STATUS)
IQ_PER_CODE = 0.040134


class SpeedSample(NamedTuple):
    elapsed: float
    sequence: int
    error_rpm: float
    p: float
    i: float
    ff: float
    command: float
    saturated: int
    held: int


class SpeedTrace:
    """0x7094 latches a frame for 2 s. Debounce losses by discarding the whole group."""

    def __init__(self):
        self.supported = None
        self.next_index = CAPABILITY
        self.pending = False
        self.last_sent = -math.inf
        self.capture_at = None
        self.parts = []
        self.latest = None
        self.last_sequence = None
        self.stats = dict(samples=0, discarded=0, saturated=0, integrator_held=0,
                          max_abs_error_rpm=None, error_min_rpm=None, error_max_rpm=None,
                          peak_to_peak_error_rpm=None)

    def _discard(self):
        self.pending = False
        self.parts.clear()
        self.latest = self.capture_at = None
        self.stats["discarded"] += 1
        if self.next_index == CAPABILITY:
            self.supported = False
        else:
            self.next_index = PI_PAIR

    def expire(self, now):
        if ((self.pending and now - self.last_sent >= 0.35) or
                (self.capture_at is not None and now - self.capture_at >= 1.9)):
            self._discard()

    def due(self, now):
        self.expire(now)
        if self.supported is not False and not self.pending and now - self.last_sent >= 0.09:
            return self.next_index
        return None

    def sent(self, now):
        self.pending = True
        self.last_sent = now
        if self.next_index == PI_PAIR:
            self.capture_at = now

    def receive(self, index, data, rejected, now, start_time):
        self.expire(now)
        if not self.pending or index != self.next_index:
            return False
        self.pending = False
        raw = int.from_bytes(data[4:], "little")
        if rejected or data[2:4] != b"\0\0":
            self._discard()
        elif index == CAPABILITY:
            self.supported = raw == SIGNATURE
            self.next_index = ACTIVE
        elif index == ACTIVE:
            try:
                check_word(raw)
            except ValueError:
                self._discard()
            else:
                self.stats.update(kp_Apeak_per_rpm=(raw & 65535) / 10000,
                                  ki_Apeak_per_rpm_s=(raw >> 16) / 10000)
                self.next_index = PI_PAIR
        elif index in (PI_PAIR, PI_OUTPUT):
            self.parts.extend(round(v * IQ_PER_CODE, 6) for v in struct.unpack_from("<hh", data, 4))
            self.next_index = PI_OUTPUT if index == PI_PAIR else PI_STATUS
        else:
            error, flags = struct.unpack_from("<hH", data, 4)
            seq = flags >> 3
            if not flags & 4 or seq == self.last_sequence:
                self._discard()
                return True
            self.latest = SpeedSample(round(self.capture_at - start_time, 5), seq, error / 10,
                                      *self.parts, flags & 1, (flags >> 1) & 1)
            self.stats["samples"] += 1
            self.stats["saturated"] += self.latest.saturated
            self.stats["integrator_held"] += self.latest.held
            rpm = self.latest.error_rpm
            lo = rpm if self.stats["samples"] == 1 else min(self.stats["error_min_rpm"], rpm)
            hi = rpm if self.stats["samples"] == 1 else max(self.stats["error_max_rpm"], rpm)
            self.stats.update(max_abs_error_rpm=max(abs(lo), abs(hi)), error_min_rpm=lo,
                              error_max_rpm=hi, peak_to_peak_error_rpm=round(hi - lo, 1))
            self.parts.clear()
            self.last_sequence = seq
            self.capture_at = None
            self.next_index = PI_PAIR
        return True
