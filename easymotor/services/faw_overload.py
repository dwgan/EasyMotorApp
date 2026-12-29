"""Supervised FAW current, constant-speed and high-limit motion sessions."""
from dataclasses import dataclass
from itertools import cycle
import math
import struct

from easymotor.protocols.can_motor import parse_fault_report, split_id
from easymotor.services.speed_trace import PI_READS
from easymotor.services.performance import READS as PERF_READS
from easymotor.services.faw_dyno import (
    BOARD_TEMPERATURE, CONTROL_TELEMETRY, FAW, FAW_SHORT_LIMIT, HOLD_MODES, KINDS,
    PLANNED_POSITION, RMS_TELEMETRY, DynoMotor, DynoSession, PollStats, TestProfile,
)

OVERLOAD = "overload"
CAPABILITY = 0x464F0101
HIGH_CAPABILITY = 0x46530101
HIGH_MODES = {"speed_track": 0x43, "torque": 0x44, "torque_track": 0x44,
              "position": 0x44, "position_track": 0x44, PLANNED_POSITION: 0x45, "locked": 0x46}
TRIGGER = 0x4C4F4144
STATUS = 0x7086
INHIBIT = 0x7085
TEMPERATURES = (0x7087, 0x7088, 0x7089)
ID_PEAK = 0x708A
IQ_COMMAND = 0x708B
HEARTBEAT = 0x7084

# One TX per callback. Give heartbeats first priority, then bound the interval
# between status requests independently of the slow sensor round robin.
STATE_INTERVAL = 0.085
HEARTBEAT_INTERVAL = 0.048
MAX_HEARTBEAT_AGE = 0.1


@dataclass(frozen=True)
class OverloadProfile:
    target: float  # Signed phase RMS equivalent in A. Not a peak or bus current.
    motor_rpm: float
    duration: float
    motor: DynoMotor = FAW
    mode = OVERLOAD

    def validate(self):
        if self.motor != FAW:
            raise ValueError("overload_firmware")
        if not 1 <= abs(self.target) <= FAW_SHORT_LIMIT:
            raise ValueError("overload_current_range")
        if not 100 <= abs(self.motor_rpm) <= 3000:
            raise ValueError("overload_speed_range")
        if not 1 <= self.duration <= 5:
            raise ValueError("overload_duration_range")


@dataclass(frozen=True)
class SpeedOverloadProfile:
    """The drive controls speed. Only the current ceiling changes after LOAD."""
    motor_rpm: float
    limit_arms: float
    duration: float
    acceleration: int
    motor: DynoMotor = FAW
    mode = "speed"

    def validate(self):
        if self.motor != FAW:
            raise ValueError("high_firmware")
        if not self.motor.current_limit(self.mode) < self.limit_arms <= FAW_SHORT_LIMIT:
            raise ValueError("high_limit_range")
        if not 100 <= abs(self.motor_rpm) <= self.motor.max_rpm or int(self.motor_rpm) != self.motor_rpm:
            raise ValueError("high_rpm_range")
        if not 1 <= self.acceleration <= self.motor.max_acceleration or int(self.acceleration) != self.acceleration:
            raise ValueError("high_ramp_range")
        if abs(self.motor_rpm) / self.acceleration + 0.5 >= 120:
            raise ValueError("high_ramp_timeout")
        if not 1 <= self.duration <= 5:
            raise ValueError("overload_duration_range")


def decode_status(value):
    return dict(state=value & 255, cause=(value >> 8) & 255, elapsed_ms=value >> 16)


def inhibit_reason(flags):
    for bit in (1, 2, 4, 32, 8, 16):
        if flags & bit:
            return f"overload_block{bit}"
    return "overload_firmware"


class OverloadSession(DynoSession):
    """Shared interlocks with separate manual and motion-triggered heartbeats."""

    def _setup_checks(self, profile):
        self.motion = isinstance(profile, TestProfile)
        self.speed_window = isinstance(profile, SpeedOverloadProfile)
        self.manual = not self.motion
        self.motion_ack = False
        if self.motion and (not profile.high_current or profile.mode not in HIGH_MODES):
            raise ValueError("high_firmware")
        self.window_ms = profile.window_ms if self.motion else round(profile.duration * 1000)
        if self.manual:
            self.checks.append((0x7080, CAPABILITY, False))
        if self.motion or self.speed_window:
            self.checks.append((0x708C, HIGH_CAPABILITY, False))
        self.checks.extend(((INHIBIT, 0, False), (0x7033, 1, False)))
        if self.manual:
            self.checks.append((0x7081, profile.motor_rpm, True))
            limit = profile.limit_arms if self.speed_window else profile.target
        else:
            limit = profile.peak_cap if profile.mode == "locked" else profile.peak_cap / math.sqrt(2)
        self.checks.extend(((0x7082, self.window_ms, True), (0x7083, limit, True)))
        if self.motion:
            self._motion_checks(profile, HIGH_MODES[profile.mode])
            self.required_telemetry = (STATUS, INHIBIT, *TEMPERATURES, *self.required_telemetry)
            optional = tuple(i for i in self.optional_telemetry if i != BOARD_TEMPERATURE)
            self.optional_telemetry = (*optional, ID_PEAK, IQ_COMMAND)
        else:
            if self.speed_window:
                self.checks.append((0x7042, int(profile.acceleration), True))
            self.checks.append((0x7005, 0x42 if self.speed_window else 0x41, True))
            self.required_telemetry = (STATUS, INHIBIT, *TEMPERATURES, *CONTROL_TELEMETRY)
            self.optional_telemetry = (*RMS_TELEMETRY, ID_PEAK, IQ_COMMAND, 0x7047)
        self.checks.append((INHIBIT, 0, False))
        self.poll_stats = {i: PollStats() for i in (*self.required_telemetry, *self.optional_telemetry)}
        # Keep the exact safety/temperature slot cadence. Only the remaining
        # slots (None) may be shared between diagnostics and other readings.
        self.slow_slots = cycle([i for i in self.required_telemetry if i != STATUS]
                                + [None] * len(self.optional_telemetry))
        self.pulse = decode_status(0)
        self.inhibit = None
        self.samples = {}
        self.load_at = None
        self.fault_word = None

    def _requires_standstill(self):
        return True

    def _startup_tick(self, now):
        if self.waiting and self.waiting[0] in (0x7080, 0x708C) and now >= self.deadline:
            raise RuntimeError("high_firmware" if self.motion or self.speed_window else "overload_firmware")
        super()._startup_tick(now)

    def sample(self, index, now):
        return self.samples.get(index) if now - self.last_param.get(index, -math.inf) <= 0.75 else None

    def board_temperature(self, now):
        readings = [self.sample(i, now) for i in TEMPERATURES]
        return max(readings) if None not in readings else None

    def can_load(self, now):
        return (
            self.manual and self.phase == "run" and self.load_at is None and self.pulse["state"] == 2
            and getattr(self.transport, "listen_only", False) is not True
            and self.transport.node_id == self.node and self.transport.host_id == self.host
            and self.inhibit == 0 and self.last_send is not None
            and now - self.last_send < MAX_HEARTBEAT_AGE and now - self.last_feedback <= 0.2
            and now - self.last_param.get(STATUS, -math.inf) <= 0.2
            and all(now - self.last_param.get(i, -math.inf) <= 0.6 for i in self.required_telemetry)
            and self.board_temperature(now) is not None and self.board_temperature(now) < 60
            and self.velocity is not None
            and abs(self.velocity - self.profile.motor_rpm) <= 0.05 * abs(self.profile.motor_rpm)
        )

    def load_once(self, now):
        if not self.can_load(now):
            return False
        # Consume first, including a failed/ambiguous serial write. No retry.
        self.load_at = self.last_send = now
        self._param(HEARTBEAT, TRIGGER)
        return True

    def _next_poll(self, now):
        if now - self.poll_sent.get(STATUS, -math.inf) >= STATE_INTERVAL:
            return STATUS
        return super()._next_poll(now)

    def _motion_tick(self, now):
        """Refresh native commands only until the one-shot drive deadline."""
        hold = self.profile.mode in HOLD_MODES
        elapsed = now - self.load_at if self.load_at is not None else 0
        if elapsed > 0.35 and not self.motion_ack:
            raise RuntimeError("overload_unconfirmed")
        if self.pulse["state"] == 6:
            if hold:
                raise RuntimeError("high_position_timeout")
            if not (self.motion_ack and self.window_ms - 1 <= self.pulse["elapsed_ms"] <= self.window_ms
                    and elapsed >= self.window_ms / 1000 - 0.05 and 0x7043 in self.last_param):
                raise RuntimeError("overload_unexpected")
            return True
        if elapsed >= self.window_ms / 1000:
            if hold:
                raise RuntimeError("high_position_timeout")
            if elapsed >= self.window_ms / 1000 + 0.35:
                raise RuntimeError("overload_status_timeout")
            # The drive stays at zero for 400 ms for the final acknowledgement.
            # No motion frame (or LOAD heartbeat) is valid in that interval.
            if now - self.poll_sent.get(STATUS, -math.inf) >= 0.035:
                self._param(STATUS)
                self.poll_sent[STATUS] = now
                self.poll_stats[STATUS].sent(now)
            return False
        if now - (self.last_send if self.last_send is not None else self.start_time) >= MAX_HEARTBEAT_AGE:
            raise RuntimeError("overload_heartbeat")
        complete = super().tick(now)
        if self.load_at is None and self.last_send is not None:
            self.load_at = self.last_send
        if complete and not (hold and self.motion_ack):
            raise RuntimeError("overload_unconfirmed")
        return complete

    def tick(self, now):
        if getattr(self.transport, "listen_only", False) is True:
            raise RuntimeError("overload_feedback")
        if self.transport.node_id != self.node or self.transport.host_id != self.host:
            raise RuntimeError("CAN node changed")
        if self.phase != "run":
            self._startup_tick(now)
            return False
        if now - self.last_feedback > 0.30:
            raise RuntimeError("Type 2 motor feedback timed out")
        if self.delayed(now, 0.8):
            raise RuntimeError("Dynamometer telemetry timed out")
        if now - self.last_param.get(STATUS, self.start_time) > 0.35:
            raise RuntimeError("overload_status_timeout")
        if self.motion:
            return self._motion_tick(now)
        if now - (self.last_send if self.last_send is not None else self.start_time) >= MAX_HEARTBEAT_AGE:
            raise RuntimeError("overload_heartbeat")
        if self.load_at is None and now - self.start_time >= 120:
            raise RuntimeError("overload_wait_timeout")
        if self.load_at is not None:
            if now - self.load_at > 0.35 and self.pulse["state"] < 3:
                raise RuntimeError("overload_unconfirmed")
            if now - self.load_at > self.profile.duration + 0.35:
                raise RuntimeError("overload_status_timeout")
        if self.pulse["state"] == 6:
            # A delayed DONE from an earlier test cannot certify a new pulse.
            expected_ms = round(self.profile.duration * 1000)
            if (not self.motion_ack or self.load_at is None or now - self.load_at < self.profile.duration - 0.05
                    or not expected_ms - 1 <= self.pulse["elapsed_ms"] <= expected_ms):
                raise RuntimeError("overload_unexpected")
            return True
        if now - self.last_param.get(0x7047, -math.inf) > 0.8:
            self.position = None
        self.target = (self.profile.motor_rpm if self.speed_window else
                       self.profile.target if self.load_at is not None else 0.0)
        if self.last_send is None or now - self.last_send >= HEARTBEAT_INTERVAL:
            self._param(HEARTBEAT, 0)
            self.last_send = now
        else:
            index = STATUS
            if now - self.poll_sent.get(STATUS, -math.inf) < STATE_INTERVAL:
                index = next(self.slow_slots)
                if index is None:
                    index = min(self.optional_telemetry, key=lambda i: self.poll_sent.get(i, -math.inf))
                    index = self._optional_poll(now, index)
            self._send_poll(index, now)
        return False

    def receive(self, frame, now):
        kind, source, dest = split_id(frame.arbitration_id)
        if source & 255 != self.node or dest != self.host or len(frame.data) != 8:
            return False
        if kind == 21:
            fault = parse_fault_report(frame, self.host)
            if fault.fault:
                self.fault_word = fault.fault
                raise RuntimeError("overload_trip")
        if kind != 17:
            return super().receive(frame, now)
        index = int.from_bytes(frame.data[:2], "little")
        if self.phase != "run":
            if self.setup_read_sent and self.waiting and self.waiting[0] == index:
                raw = int.from_bytes(frame.data[4:], "little")
                if index == 0x7080 and (source >> 8 or raw != CAPABILITY):
                    raise RuntimeError("high_firmware" if self.speed_window else "overload_firmware")
                if index == 0x708C and (source >> 8 or raw != HIGH_CAPABILITY):
                    raise RuntimeError("high_firmware")
                if index == INHIBIT:
                    if source >> 8:
                        raise RuntimeError("overload_firmware")
                    self.inhibit = raw
                    if raw:
                        raise RuntimeError(inhibit_reason(raw))
                if index == 0x7033 and (source >> 8 or frame.data[4] != 1):
                    raise RuntimeError("overload_alignment")
            return super().receive(frame, now)
        if index not in self.poll_stats or index not in self.poll_sent:
            return False
        if self.motion and index not in (STATUS, INHIBIT, *TEMPERATURES, ID_PEAK, IQ_COMMAND):
            return super().receive(frame, now)
        if index in CONTROL_TELEMETRY or index in RMS_TELEMETRY or index in PI_READS or index in PERF_READS:
            return super().receive(frame, now)
        self.poll_stats[index].received(now, bool(source >> 8))
        value = struct.unpack_from("<" + KINDS[index], frame.data, 4)[0]
        if source >> 8 or not math.isfinite(value):
            if index in self.required_telemetry:
                raise RuntimeError("overload_feedback")
            self.samples.pop(index, None)
            if index == 0x7047:
                self.position = None
            return True
        self.last_param[index] = now
        if index == STATUS:
            self.pulse = decode_status(value)
            state, cause = self.pulse["state"], self.pulse["cause"]
            if cause or state == 7:
                raise RuntimeError(f"overload_cause{cause}" if 1 <= cause <= 7 else "overload_trip")
            if state not in range(1, 7) or (state >= 3 and self.load_at is None):
                raise RuntimeError("overload_unexpected")
            if self.motion_ack and state < 3:
                raise RuntimeError("overload_unexpected")
            if state in (3, 4, 5):
                self.motion_ack = True
        elif index == INHIBIT:
            self.inhibit = value
            # Bits 3 and 4 prevent a subsequent start, not this active pulse.
            if value & ~(8 | 16):
                raise RuntimeError("overload_trip" if value & 32 else inhibit_reason(value))
        elif index in TEMPERATURES:
            if value == -32768:
                self.samples.pop(index, None)
                raise RuntimeError("overload_block2")
            self.samples[index] = value / 10
            if value >= 1000:
                raise RuntimeError("overload_block1")
        elif index == 0x7047:
            self.position = value
        else:
            self.samples[index] = value
        return True
