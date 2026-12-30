"""FAW dynamometer test commands and time-bounded CAN session."""
from collections import deque
from dataclasses import dataclass
import math
import struct

from easymotor.services.speed_trace import PI_READS, SpeedTrace, IQ_PER_CODE
from easymotor.services.speed_steps import SPEED_STEP, normalize_steps, validate_speed_steps
from easymotor.services.performance import PerformanceTrace, READS as PERF_READS

from easymotor.protocols.can_motor import (
    CanFrame, MitCommand, MODE_MOTOR, MODE_RESET, POSITION_MAX_RAD,
    build_mit_control, make_id, parse_feedback, split_id,
)

SPEED = ("speed", "speed_track", SPEED_STEP)
TORQUE = ("torque", "torque_track")
ROTATING_IQ = "rotating_iq"
IQ_CAPABILITY = 0x49510101
TRACKING = ("speed_track", "torque_track", "position_track")
POSITION = ("position", "position_track")
PLANNED_POSITION = "dyno_position"
POSITION_TRAVEL_RAD = 10 * math.tau
MODES = ("speed", PLANNED_POSITION, "position", "torque", "locked", *TRACKING)
POSITION_RUN_MODE = 0x40
POSITION_STATE = 0x7063
POSITION_TOLERANCE = math.radians(0.01)
HOLD_STAT_UNIT = math.radians(0.0001)
FINAL_READ_TIMEOUT = 0.15
RATIO = 18
MOTOR_RPM_PER_RAD_S = RATIO * 60 / math.tau
MIN_IQ = 0.040135
MAX_PHASE_RMS = 22.0  # Phase RMS; firmware rounds the equivalent peak down to 775 counts.
MAX_LOCKED_IQ = 22.0  # A stationary phase can carry the full Iq.
MAX_IQ = MAX_PHASE_RMS * math.sqrt(2)
FAW_SHORT_LIMIT = 50.0
HOLD_MODES = ("position", PLANNED_POSITION)



@dataclass(frozen=True)
class DynoMotor:
    name: str
    protocol_id: int
    ratio: int
    max_rpm: int
    max_acceleration: int
    phase_rms: float
    speed_phase_rms: float
    locked_peak: float

    def current_limit(self, mode):
        if mode == "locked":
            return self.locked_peak
        if self.name == "RS04" and mode in POSITION:
            return 21.22
        return self.speed_phase_rms if mode in SPEED else self.phase_rms


FAW = DynoMotor("FAW", 0x46415701, 18, 3000, 3000, 22, 22, 22)
RS04 = DynoMotor("RS04", 0x52530401, 9, 100, 30, 22, 0.70, 1)
DYNO_MOTORS = (FAW, RS04)

CONTROL_TELEMETRY = (0x7043, 0x701A, 0x701B)
RMS_TELEMETRY = (0x7044, 0x7045, 0x7046)
BOARD_TEMPERATURE = 0x3005
KINDS = {0x7040: "I", 0x7043: "I", 0x7044: "f", 0x7045: "f", 0x7046: "f", 0x7047: "f", 0x7018: "f", 0x7042: "H", 0x7041: "I",
         0x7098: "f", 0x7099: "f", 0x709A: "I", 0x7030: "f", 0x7031: "f", **dict.fromkeys(PERF_READS, "I"),
         0x7005: "B", 0x7029: "B", 0x7050: "I", 0x7032: "B", 0x7033: "B",
         0x700A: "f", 0x7006: "f", 0x701A: "f", 0x701B: "f",
         0x7060: "f", 0x7061: "f", 0x7062: "f", POSITION_STATE: "B", 0x7064: "I", 0x7065: "f",
         BOARD_TEMPERATURE: "h", 0x7080: "I", 0x7081: "f", 0x7082: "I", 0x7083: "f",
         0x7084: "I", 0x7085: "I", 0x7086: "I", 0x7087: "h", 0x7088: "h",
         0x7089: "h", 0x708A: "f", 0x708B: "f", 0x708C: "I", **dict.fromkeys(PI_READS, "I")}


@dataclass
class PollStats:
    requests: int = 0
    responses: int = 0
    retries: int = 0
    recovered: int = 0
    rejected: int = 0
    max_wait_ms: int = 0
    pending_since: float | None = None
    attempts: int = 0

    def sent(self, now):
        self.requests += 1
        if self.pending_since is None:
            self.pending_since = now
        else:
            self.retries += 1
        self.attempts += 1

    def received(self, now, rejected):
        if self.pending_since is None:
            return
        self.responses += 1
        self.rejected += int(rejected)
        self.recovered += int(self.attempts > 1 and not rejected)
        self.max_wait_ms = max(self.max_wait_ms, round((now - self.pending_since) * 1000))
        self.pending_since = None
        self.attempts = 0

    def summary(self, now):
        waiting = int(self.pending_since is not None)
        missed = self.requests - self.responses - waiting
        return dict(requests=self.requests, responses=self.responses, retries=self.retries,
                    recovered=self.recovered, rejected=self.rejected, max_wait_ms=self.max_wait_ms,
                    pending_ms=round((now - self.pending_since) * 1000) if waiting else 0,
                    missed=missed, missed_pct=round(100 * missed / max(1, self.requests), 3))


def param_frame(index, node, host, value=None):
    payload = struct.pack("<H2x", index)
    data = bytes(4) if value is None else struct.pack("<" + KINDS[index], value).ljust(4, b"\0")
    return CanFrame(make_id(17 if value is None else 18, host, node), payload + data)


@dataclass(frozen=True)
class TestProfile:
    mode: str
    target: float
    second: float
    period: float
    duration: float
    peak_cap: float
    acceleration: int
    kp: float
    kd: float
    motor: DynoMotor = FAW
    position_speed_rad_s: float = math.radians(5)
    position_acceleration_rad_s2: float = math.radians(10)
    high_current: bool = False
    iq_slew: float = 1.0
    steps: tuple[tuple[int, float], ...] = ()

    def __post_init__(self):
        if self.mode == SPEED_STEP:
            # Freeze the editor's inputs so later edits cannot change a live run.
            object.__setattr__(self, "steps", tuple(normalize_steps(self.steps)))

    @property
    def window_ms(self):
        # Both position holds must finish *including travel* in the window.
        return 5000 if self.mode in HOLD_MODES else round(self.duration * 1000)

    def validate(self):
        rotating = self.mode == ROTATING_IQ
        if self.mode not in (*MODES, ROTATING_IQ, SPEED_STEP):
            raise ValueError("Unknown test mode")
        def check(value, low, high, label):
            if not math.isfinite(value) or not low <= value <= high:
                raise ValueError(f"{label}: {low:g} … {high:g}")
        locked = self.mode == "locked"
        if rotating:
            if self.motor != FAW or self.high_current:
                raise ValueError("iq_firmware")
            check(self.iq_slew, 0.1, 50, "Iq (Apeak/s)")
            check(self.duration, 1, 3600, "Duration (s)")
            if 0 < abs(self.target) < IQ_PER_CODE:
                raise ValueError("iq_small")
        multiplier = 1 if locked else math.sqrt(2)
        normal_limit = self.motor.current_limit(self.mode) * multiplier
        if self.high_current:
            if self.motor != FAW or self.mode in ("speed", SPEED_STEP):
                raise ValueError("high_firmware")
            if not normal_limit < self.peak_cap <= FAW_SHORT_LIMIT * multiplier:
                raise ValueError("high_limit_range")
            if self.mode in HOLD_MODES:
                if not 0.05 <= self.duration < 5 or round(self.duration * 1000) >= 5000:
                    raise ValueError("high_hold_range")
            elif not 1 <= self.duration <= 5:
                raise ValueError("overload_duration_range")
        else:
            check(self.duration, 0.05, 5 if locked else 3600, "Duration (s)")
            check(self.peak_cap, MIN_IQ, normal_limit, "Iq limit (A peak)")
        bound = (self.motor.max_rpm if self.mode in SPEED else 120 if self.mode in TORQUE
                 else self.peak_cap if locked or rotating else POSITION_MAX_RAD)
        if self.mode == PLANNED_POSITION:
            bound = POSITION_TRAVEL_RAD
        check(self.target, -bound, bound, "Target A")
        if self.mode in TRACKING:
            check(self.second, -bound, bound, "Target B")
            check(self.period, 0.2, 3600, "Cycle (s)")
        if self.mode in SPEED:
            check(self.acceleration, 1, self.motor.max_acceleration, "Motor rpm/s")
            if int(self.acceleration) != self.acceleration:
                raise ValueError("Motor rpm/s must be an integer")
        if self.mode == SPEED_STEP:
            steps = validate_speed_steps(self.steps, self.motor, self.acceleration)
            if abs(math.fsum(seconds for _, seconds in steps) - self.duration) > 1e-6:
                raise ValueError("speed_step_total_mismatch")
        if self.mode == PLANNED_POSITION:
            if self.motor != FAW:
                raise ValueError("FAW position firmware required")
            check(self.position_speed_rad_s, math.radians(1), math.radians(1000), "Output speed (rad/s)")
            check(self.position_acceleration_rad_s2, math.radians(1), math.radians(1000), "Output acceleration (rad/s²)")
        if self.mode in POSITION:
            check(self.kp, 0.0001, 5000, "Kp (Nm/rad)")
            check(self.kd, 0, 100, "Kd (Nm s/rad)")

    def planned_move_ms(self, start_rad):
        # Match the firmware triangular/trapezoidal planner in output-axis SI.
        # CAN parameters and the drive calculations are single precision.
        def f32(value):
            return struct.unpack("<f", struct.pack("<f", value))[0]

        travel = abs(f32(f32(self.target) - start_rad))
        speed = f32(self.position_speed_rad_s)
        acceleration = f32(self.position_acceleration_rad_s2)
        ramp = f32(speed / acceleration)
        distance = f32(speed * ramp)
        cruise = 0.0
        if travel < distance:
            ramp = f32(math.sqrt(f32(travel / acceleration)))
        else:
            cruise = f32(f32(travel - distance) / speed)
        return math.ceil(f32(1000 * f32(2 * ramp + cruise)))

    def step_info(self, elapsed):
        """Use the same RUN-relative clock for speed changes and UI progress."""
        if self.mode != SPEED_STEP or not self.steps:
            return None
        elapsed = min(max(elapsed, 0.0), self.duration)
        start = 0.0
        for index, (rpm, seconds) in enumerate(self.steps, 1):
            end = start + seconds
            if elapsed < end or index == len(self.steps):
                return dict(index=index, count=len(self.steps), motor_rpm=rpm,
                            step_elapsed=min(elapsed, end) - start, step_duration=seconds,
                            total_elapsed=elapsed, total_duration=self.duration)
            start = end

    def setpoint(self, elapsed):
        if self.mode == SPEED_STEP:
            return self.step_info(elapsed)["motor_rpm"]
        if self.mode not in TRACKING:
            return self.target
        phase = (elapsed % self.period) / self.period
        return self.target + (self.second - self.target) * (1 - abs(2 * phase - 1))

    def motion_frame(self, target, node, host):
        if self.mode == ROTATING_IQ:
            return param_frame(0x7098, node, host, target)
        if self.mode in SPEED:
            return param_frame(0x700A, node, host, target * math.tau / (self.motor.ratio * 60))
        if self.mode == "locked":
            return param_frame(0x7006, node, host, target)
        if self.mode == PLANNED_POSITION:
            return param_frame(0x7062, node, host, target)
        command = (MitCommand(torque_nm=target) if self.mode in TORQUE else
                   MitCommand(position_rad=target, kp=self.kp, kd=self.kd))
        return build_mit_control(command, node)


class DynoSession:
    """Called only on the Tk thread. The firmware independently times out live commands."""

    def __init__(self, transport, profile, now):
        profile.validate()
        self.transport = transport
        self.node = transport.node_id
        self.host = transport.host_id
        self.profile = profile
        # Speed control uses velocity feedback. Continuous position is only
        # recorded in these modes, so its loss does not stop the session.
        self.required_telemetry = (*CONTROL_TELEMETRY, 0x7047)
        self.optional_telemetry = RMS_TELEMETRY
        self.position_state = 0
        self.final_read_at = None
        self.final_position = None
        self.hold_stats = None
        if profile.mode == PLANNED_POSITION:
            self.required_telemetry = (*self.required_telemetry, POSITION_STATE)
        if profile.mode in SPEED:
            self.required_telemetry = CONTROL_TELEMETRY
            self.optional_telemetry = (*RMS_TELEMETRY, 0x7047)
        self.optional_telemetry = (*self.optional_telemetry, BOARD_TEMPERATURE)
        self.board_c = None
        self.phase = "setup"
        self.configured = False
        self.start_time = None
        self.approach_started = None
        self.in_band_since = None
        self.hold_started = None
        self.position_sample = None
        self.target = None
        self.velocity = self.iq = self.position = self.torque = None
        self.last_feedback = now
        self.last_send = None
        self.last_param = {}
        self.poll_sent = {}
        self.poll_stats = {index: PollStats() for index in (*self.required_telemetry, *self.optional_telemetry)}
        self.last_tx_was_motion = False
        self.phase_rms = {}
        self.waiting = None
        self.setup_read_at = 0.0
        self.setup_read_sent = False
        self.setup_write = False
        self.write_retries = 0
        self.setup_events = []
        self.idle_at = None
        self.enable_at = None
        self.enable_mode = None
        self.next_probe = 0.0
        self.rejected = None
        self.calibrated = False
        self.performance = None
        self.kt = None
        self.reviewed = False
        self.review_values = {}
        self.iq_requested = False
        self.iq_started = None
        self.checks = deque([(0x7040, profile.motor.protocol_id, False), (0x7043, None, False)])
        self._setup_checks(profile)
        self.speed_trace = SpeedTrace() if profile.motor == FAW and profile.mode in SPEED else None
        if self.speed_trace is not None:
            self.poll_stats.update({i: PollStats() for i in PI_READS})
        self.deadline = now + 1.5

    def instrument(self, bus_v):
        # Extra reads are optional. Only the actual torque mapping is mandatory
        # for a torque command. Never insert them in a live command queue.
        if self.profile.motor == FAW:
            self.performance = PerformanceTrace(bus_v, self.profile.mode not in TORQUE)
            self.poll_stats.update({i: PollStats() for i in PERF_READS})

    def allow_iq(self, now):
        return (self.profile.mode == ROTATING_IQ and self.phase == "run"
                and self.last_send is not None and self.velocity is not None
                and 100 <= abs(self.velocity) <= self.profile.motor.max_rpm
                and now - self.last_param.get(0x701B, -math.inf) < .35
                and now - self.last_param.get(0x7043, -math.inf) < .35
                and now - self.last_feedback < .3)

    def request_iq(self, now, target):
        if target != 0 and not self.allow_iq(now):
            raise ValueError("iq_wait")
        self.iq_requested = target != 0

    def torque_iq(self, target):
        if self.kt is not None:
            return target * math.sqrt(2) / self.kt[int(target < 0)]

    def _setup_checks(self, profile):
        # A direct DynoSession must never send high limits to legacy 0x7018.
        if profile.high_current:
            raise ValueError("high_firmware")
        self._motion_checks(profile)

    def _motion_checks(self, profile, run_mode=None):
        if profile.mode == ROTATING_IQ:
            self.checks.extend(((0x709A, IQ_CAPABILITY, False), (0x7033, 1, False),
                                (0x7099, profile.iq_slew, True)))
        if profile.mode in POSITION or profile.mode == PLANNED_POSITION:
            self.checks.append((0x7029, 1, False))
        if profile.mode == PLANNED_POSITION:
            self.checks.extend((
                (0x7060, profile.position_speed_rad_s, True),
                (0x7061, profile.position_acceleration_rad_s2, True),
                (0x7064, round(profile.duration * 1000), True),
                (0x7047, None, False),
            ))
        self.checks.append((0x7032, 1 if profile.mode in TORQUE and profile.motor != RS04 else None, False))
        if run_mode is None:
            if profile.mode == "locked":
                self.checks.append((0x7033, 1, False))
            self.checks.append((0x7018, profile.peak_cap, True))
        if profile.mode in SPEED:
            self.checks.append((0x7042, int(profile.acceleration), True))
        if profile.mode == "locked":
            self.checks.append((0x7041, round(profile.duration * 1000), True))
        mode = 2 if profile.mode in SPEED else 3 if profile.mode == "locked" else 0
        if profile.mode == PLANNED_POSITION:
            mode = POSITION_RUN_MODE
        if profile.mode == ROTATING_IQ:
            mode = 0x48
        self.checks.append((0x7005, mode if run_mode is None else run_mode, True))

    def board_temperature(self, now):
        if now - self.last_param.get(BOARD_TEMPERATURE, -math.inf) <= 1.0:
            return self.board_c
        return None

    def precision_result(self):
        error = self.final_position - self.profile.target
        verdict = "precision_unverified"
        if abs(error) > POSITION_TOLERANCE:
            verdict = "precision_fail"
        elif self.hold_stats is not None:
            verdict = "precision_pass" if self.hold_stats["peak_abs_rad"] <= POSITION_TOLERANCE else "precision_fail"
        return dict(final_position_rad=self.final_position, final_error_rad=error,
                    tolerance_rad=POSITION_TOLERANCE, hold_stats=self.hold_stats, verdict=verdict)

    def _param(self, index, value=None):
        self.transport.send(param_frame(index, self.node, self.host, value))

    def delayed(self, now, threshold=0.5):
        return [index for index in self.required_telemetry
                if now - self.last_param.get(index, self.start_time) > threshold]

    def _optional_poll(self, now, fallback=None):
        perf = self.performance
        # Even at low adapter throughput a snapshot may not monopolize
        # optional slots or prevent collection of speed PI diagnostics.
        if (perf and fallback is not None and now - self.poll_sent.get(fallback, -math.inf) >= .63
                and (self.speed_trace is None or now - self.speed_trace.last_sent < .5)):
            return fallback
        if (perf is not None and (fallback is None or now - self.poll_sent.get(fallback, -math.inf) < .45
                                  or now - perf.last_sent >= .14)
                and (self.speed_trace is None or self.speed_trace.supported is False
                     or now - self.speed_trace.last_sent < .12 or now - perf.last_sent >= .15)):
            index = perf.due(now)
            if index is not None:
                return index
        # Never displace safety checks. Bound the share of optional reads
        # used for diagnostics even on a slow adapter.
        if self.speed_trace is not None and (fallback is None or
                now - self.poll_sent.get(fallback, -math.inf) < 0.45 or
                now - self.speed_trace.last_sent >= 0.65):
            return self.speed_trace.due(now) or fallback
        return fallback

    def _send_poll(self, index, now):
        self.poll_sent[index] = now
        self.poll_stats[index].sent(now)
        if index in PI_READS:
            self.speed_trace.sent(now)
        if index in PERF_READS:
            self.performance.sent(index, now)
        self._param(index)

    def _next_poll(self, now):
        def age(index):
            return now - self.poll_sent.get(index, -math.inf)

        def due(index):
            attempts = self.poll_stats[index].attempts
            interval = 0.1 if attempts == 1 else 0.2
            return age(index) + 1e-9 >= interval

        urgent = [index for index in self.required_telemetry if due(index) and
                  (self.poll_stats[index].attempts or index not in self.poll_sent or
                   now - self.last_param.get(index, self.start_time) >= 0.35)]
        if urgent:
            return max(urgent, key=age)
        required = max(self.required_telemetry, key=age)
        optional = max(self.optional_telemetry, key=age)
        if age(required) >= 0.22:
            return required
        if age(optional) >= 0.25:
            return self._optional_poll(now, optional)
        if age(required) >= 0.15 and not self.poll_stats[required].attempts:
            return required
        return self._optional_poll(now)

    def _wait_idle(self, now, phase):
        self.phase = phase
        self.idle_at = None
        self.deadline = now + 1.0
        self.next_probe = now
        self.send_after = None

    def _probe_idle(self, now):
        if self.phase == "pre_enable":
            self.transport.set_active_report(True)
        else:
            self.transport.query_status()
        self.next_probe = now + 0.25
        self.send_after = now + 0.04

    def _startup_tick(self, now):
        if self.phase == "review":
            if now >= self.deadline:
                raise RuntimeError("review_timeout")
            if self.reviewed:
                # Another CAN master could have altered settings during review.
                # Verify the exact set we displayed again before arming.
                self.checks.extend((i, v, False) for i, v in self.review_values.items())
                self.phase = "setup"
                self.deadline = now + 1.5
            return
        if self.phase == "enable":
            if now >= self.deadline:
                raise RuntimeError("enable_timeout")
            if now - self.enable_at >= 1.0:
                if self.enable_mode is None or now - self.last_feedback > 0.6:
                    raise RuntimeError("enable_no_feedback")
                if self.enable_mode == MODE_RESET:
                    raise RuntimeError("enable_idle")
            if now >= self.next_probe and now - self.last_feedback >= 0.2:
                self.transport.query_status()
                self.next_probe = now + 0.25
            return
        if self.phase in ("retry_idle", "pre_enable"):
            if now >= self.deadline:
                raise RuntimeError("idle_unconfirmed")
            if self.idle_at is None or now - self.idle_at > 0.25:
                if now >= self.next_probe:
                    self._probe_idle(now)
                return
            if now < self.send_after:
                return
            if self.phase == "retry_idle":
                self.phase = "setup"
                self.deadline = now + 1.5
                self.write_retries += 1
                self._param(*self.waiting)
                self.setup_read_at = now + 0.04
            else:
                self.phase = "enable"
                self.enable_at = now
                self.next_probe = now + 0.2
                self.deadline = now + 12
                self.transport.enable()
            return
        if now >= self.deadline:
            if self.waiting and self.waiting[0] == 0x7040:
                raise RuntimeError("No response to 0x7040")
            index = f" 0x{self.waiting[0]:04X}" if self.waiting else ""
            raise RuntimeError(f"Timed out: {self.phase}{index}")
        if self.waiting is not None:
            if now >= self.setup_read_at:
                self.setup_read_sent = True
                self._param(self.waiting[0])
                self.setup_read_at = now + 0.25
            return
        if not self.checks:
            if self.performance and self.profile.mode in TORQUE and not self.reviewed:
                if not self.kt:
                    raise RuntimeError("invalid_kt")
                self.phase = "review"
                self.deadline = now + 60
                return
            self._wait_idle(now, "pre_enable")
            self._probe_idle(now)
            return
        index, expected, self.setup_write = self.checks.popleft()
        self.waiting = (index, expected)
        self.write_retries = 0
        self.deadline = now + 1.5
        self.setup_read_sent = not self.setup_write
        if self.setup_write:
            self.configured = True
            self._param(index, expected)
            self.setup_read_at = now + 0.04
        else:
            self._param(index)
            self.setup_read_at = now + 0.25

    def tick(self, now):
        if (self.transport.node_id != self.node or self.transport.host_id != self.host
                or getattr(self.transport, "listen_only", False) is True):
            raise RuntimeError("CAN node changed")
        if self.phase != "run":
            self._startup_tick(now)
            return False
        elapsed = now - self.start_time
        if self.profile.mode == ROTATING_IQ:
            if self.iq_started is None and elapsed >= 120:
                raise RuntimeError("overload_wait_timeout")
            elapsed = 0 if self.iq_started is None else now - self.iq_started
        if self.profile.high_current:
            # The first real motion frame, not entry into RUN, starts the drive timer.
            elapsed = now - self.load_at if self.load_at is not None else 0
        if now - self.last_feedback > 0.30:
            raise RuntimeError("Type 2 motor feedback timed out")
        if self.last_send is not None and now - self.last_send > 0.18:
            raise RuntimeError("Motion command refresh timed out")
        if self.profile.mode in SPEED and now - self.last_param.get(0x7047, self.start_time) > 0.8:
            self.position = None
        stale = self.delayed(now, 0.8)
        if stale:
            indices = ", ".join(f"0x{index:04X}" for index in stale)
            raise RuntimeError(f"Dynamometer telemetry timed out ({indices})")
        if self.profile.mode == PLANNED_POSITION:
            complete = self.final_position is not None
        elif self.profile.mode == "position":
            if self.target != self.profile.target or self.approach_started is None:
                self.approach_started = now
                self.in_band_since = self.hold_started = None
                self.position_sample = None
            if now - self.approach_started >= 30 + self.profile.duration:
                raise RuntimeError("position_timeout")
            stamps = tuple(self.last_param.get(i, -math.inf) for i in (0x7047, 0x701B))
            if min(stamps) >= self.approach_started and stamps != self.position_sample:
                self.position_sample = stamps
                in_band = (abs(self.position - self.profile.target) <= math.radians(1)
                           and abs(self.velocity) <= self.profile.motor.ratio / 6)
                if not in_band:
                    self.in_band_since = self.hold_started = None
                elif self.in_band_since is None:
                    self.in_band_since = now
                elif self.hold_started is None and min(stamps) - self.in_band_since >= 0.3:
                    self.hold_started = now
            complete = self.hold_started is not None and min(stamps) - self.hold_started >= self.profile.duration
        else:
            # A short motion window ends only on the drive's DONE response.
            # RUN may precede the first motion frame by one or more UI ticks.
            complete = not self.profile.high_current and elapsed >= self.profile.duration
        if complete:
            # A delayed GUI tick can skip a short trial entirely. A matching
            # post-command reject-counter response confirms that the node
            # processed our motion frame before the end of the interval.
            if self.last_send is None or 0x7043 not in self.last_param:
                raise RuntimeError("Duration elapsed before motion could be confirmed")
            return True
        if self.profile.mode == PLANNED_POSITION and self.position_state == 3:
            if self.final_read_at is None:
                if self.last_send is None or 0x7043 not in self.last_param:
                    raise RuntimeError("Duration elapsed before motion could be confirmed")
                pending = self.poll_stats[0x7047].pending_since
                if pending is None or now - pending >= 0.1:
                    self._param(0x7047)
                    self.final_read_at = now
                    self.poll_sent[0x7047] = now
                    self.poll_stats[0x7047].sent(now)
                    self.last_tx_was_motion = False
                    return False
            elif now - self.final_read_at >= FINAL_READ_TIMEOUT:
                raise RuntimeError("final_unconfirmed")
            poll = None
        else:
            poll = self._next_poll(now)
        # Space downlink frames across Tk callbacks. Alternate motion and
        # telemetry, prioritizing motion if servicing the UI took longer.
        motion_age = math.inf if self.last_send is None else now - self.last_send
        # When a slow UI has skipped one optional slot, a pending snapshot
        # can use this tick. Never defer a command by more than one tick.
        min_interval = .045 if (poll in PERF_READS and not self.profile.high_current) else .035
        if motion_age >= min_interval and (motion_age >= 0.10 or poll is None or poll in PI_READS or poll in PERF_READS
                                     or not self.last_tx_was_motion):
            self.target = self.profile.setpoint(elapsed)
            if self.profile.mode == ROTATING_IQ:
                if not self.iq_requested:
                    self.target = 0.0
                elif self.iq_started is None:
                    if not self.allow_iq(now):
                        raise RuntimeError("iq_wait")
                    self.iq_started = now
            self.transport.send(self.profile.motion_frame(
                self.target, self.node, self.host))
            self.last_send = now
            self.last_tx_was_motion = True
        elif poll is not None:
            self.last_tx_was_motion = False
            self._send_poll(poll, now)
        return False

    def _requires_standstill(self):
        return self.profile.mode == SPEED_STEP or (
            self.profile.motor == FAW and self.profile.mode in (*TORQUE, ROTATING_IQ))

    def rms(self, now):
        return tuple(self.phase_rms.get(i) if now - self.last_param.get(i, -1e9) <= 0.75 else None
                     for i in RMS_TELEMETRY)

    def receive(self, frame, now):
        kind, data2, dest = split_id(frame.arbitration_id)
        if (data2 & 255) != self.node or dest != self.host or len(frame.data) != 8:
            return False
        if kind == 2:
            feedback = parse_feedback(frame, self.host)
            self.last_feedback = now
            if feedback.faults:
                raise RuntimeError(f"Motor fault 0x{feedback.faults:02X}")
            if self.phase in ("setup", "review", "retry_idle", "pre_enable") and feedback.mode != MODE_RESET:
                raise RuntimeError("Motor left IDLE during setup")
            if self.phase in ("retry_idle", "pre_enable") and self.send_after is not None:
                if (self.phase == "pre_enable" and self._requires_standstill()
                        and abs(feedback.velocity_rad_s) > 0.05):
                    raise RuntimeError("speed_step_moving" if self.profile.mode == SPEED_STEP else "shaft_moving")
                self.idle_at = now
            if self.phase == "enable":
                self.enable_mode = feedback.mode
            if self.phase == "enable" and feedback.mode == MODE_MOTOR:
                self.phase = "run"
                self.start_time = now
                self.transport.set_active_report(False)
            if self.phase == "run" and feedback.mode != MODE_MOTOR:
                raise RuntimeError("Motor left RUN")
            self.torque = feedback.torque_nm
            return False
        if kind != 17:
            return False
        index = int.from_bytes(frame.data[:2], "little")
        if self.phase == "run" and index in self.poll_stats:
            if index in PERF_READS:
                accepted = self.performance.receive(index, int.from_bytes(frame.data[4:], "little"),
                                                    data2 >> 8 or frame.data[2:4] != bytes(2), now)
                if accepted:
                    self.poll_stats[index].received(now, bool(data2 >> 8))
                    if self.performance.kt is not None:
                        self.kt = self.performance.kt
                        self.calibrated = self.performance.calibrated
                return True
            if index in PI_READS:
                accepted = self.speed_trace.receive(index, frame.data, data2 >> 8, now, self.start_time)
                if accepted:
                    self.poll_stats[index].received(now, bool(data2 >> 8))
                return accepted
            self.poll_stats[index].received(now, bool(data2 >> 8))
        if index == 0x7047 and self.final_read_at is not None:
            if self.final_position is not None:
                return True
            if data2 >> 8 or now - self.final_read_at >= FINAL_READ_TIMEOUT:
                raise RuntimeError("final_unconfirmed")
        if self.phase == "run" and index == BOARD_TEMPERATURE:
            raw = struct.unpack_from("<h", frame.data, 4)[0]
            self.board_c = None if data2 >> 8 or raw == -32768 else raw / 10
            self.last_param[index] = now
            return True
        if self.phase == "run" and index in RMS_TELEMETRY:
            if data2 >> 8:
                self.phase_rms.pop(index, None)
            else:
                value = struct.unpack_from("<f", frame.data, 4)[0]
                self.phase_rms[index] = value if math.isfinite(value) and value >= 0 else None
                self.last_param[index] = now
            return True
        if self.phase == "run" and index == 0x7047 and self.profile.mode in SPEED:
            value = struct.unpack_from("<f", frame.data, 4)[0]
            self.position = value if not (data2 >> 8) and math.isfinite(value) else None
            if self.position is not None:
                self.last_param[index] = now
            return True
        waiting = self.setup_read_sent and self.waiting and self.waiting[0] == index
        if not waiting and not (self.phase == "run" and index in self.required_telemetry):
            return False
        if (data2 >> 8) != 0:
            if waiting and index == 0x709A:
                raise RuntimeError("iq_firmware")
            if waiting and index == 0x7040:
                raise RuntimeError("Matching dynamometer firmware required (0x7040)")
            if waiting and index == 0x7065:
                raise RuntimeError("position_firmware")
            if waiting and index == 0x7060:
                raise RuntimeError("FAW position firmware required")
            raise RuntimeError(f"Read rejected: 0x{index:04X}")
        value = struct.unpack_from("<" + KINDS[index], frame.data, 4)[0]
        if not math.isfinite(value):
            if index == 0x7047 and self.final_read_at is not None:
                raise RuntimeError("final_unconfirmed")
            raise RuntimeError(f"Invalid feedback: 0x{index:04X}")
        if waiting:
            expected = self.waiting[1]
            if index == 0x709A and value != IQ_CAPABILITY:
                raise RuntimeError("iq_firmware")
            if self.performance and self.profile.mode in TORQUE and index in (
                    0x7032, 0x7030, 0x7031, 0x7050, 0x7018, 0x7005, 0x7082, 0x7083, 0x7085):
                if self.reviewed:
                    if self.review_values.get(index) != value:
                        raise RuntimeError("review_changed")
                    self.waiting = None
                    return True
                self.review_values[index] = value
            if index == 0x7032:
                self.calibrated = value == 1
                if self.performance and self.profile.mode in TORQUE:
                    if value not in (0, 1):
                        raise RuntimeError("invalid_kt")
                    if self.calibrated:
                        self.checks.extendleft(((0x7031, None, False), (0x7030, None, False)))
                if expected == 1 and not self.calibrated:
                    self.checks.appendleft((0x7050, None, False))
                    expected = value
                if expected is None:
                    expected = value
            if index == 0x7050:
                if value >> 27 != 6 or not ((value >> 1) & 4095):
                    raise RuntimeError("请在总览填写 FAW 输出轴 Kt、保存后重启，或完成实测转矩标定")
                self.kt = (((value >> 1) & 4095) * .01,) * 2
                expected = value
            if index in (0x7030, 0x7031):
                if not 0.001 <= value <= 0.10000001:
                    raise RuntimeError("invalid_kt")
                kt = value * math.sqrt(2) / IQ_PER_CODE
                if index == 0x7030:
                    self.kt_positive = kt
                else:
                    self.kt = (self.kt_positive, kt)
                expected = value
            if index == 0x7043:
                self.rejected = value
                expected = value
            if index == 0x7047 and self.profile.mode == PLANNED_POSITION:
                travel = abs(self.profile.target - value)
                if travel > POSITION_TRAVEL_RAD:
                    raise RuntimeError("position_travel_limit")
                if self.profile.high_current:
                    move_ms = self.profile.planned_move_ms(value)
                    hold_ms = round(self.profile.duration * 1000)
                    if move_ms + 500 + hold_ms >= self.profile.window_ms:
                        raise RuntimeError("high_plan_time")
                if travel > math.pi / 2:
                    self.checks.appendleft((0x7065, POSITION_TRAVEL_RAD, False))
                expected = value
            # The drive may quantize the configured cap down to a whole ADC count.
            matches = (expected - 0.04014 <= value <= expected + 0.00001 and value > 0
                       if index == 0x7018 else value == expected)
            if index in (0x7081, 0x7083, 0x7099):
                matches = value == struct.unpack("<f", struct.pack("<f", expected))[0]
            if index in (0x7060, 0x7061, 0x7065):
                matches = math.isclose(value, expected, rel_tol=1e-6)
                if not matches and index == 0x7065:
                    raise RuntimeError("position_firmware")
            if self.setup_write:
                self.setup_events.append(dict(index=f"0x{index:04X}", expected=expected, actual=value,
                                              retries=self.write_retries, matched=matches))
                if not matches and self.write_retries < 3:
                    self.setup_read_sent = False
                    self._wait_idle(now, "retry_idle")
                    return True
                if not matches:
                    raise RuntimeError("setup_mismatch")
                self.setup_write = False
            if not matches:
                detail = {0x7040: "Matching dynamometer firmware required", 0x7033: "Align rotor before locking",
                          0x7029: "Set output zero in MIT Maintenance", 0x7032: "Calibrate torque first"}.get(index, "Readback mismatch")
                raise RuntimeError(f"{detail} (0x{index:04X})")
            self.waiting = None
        else:
            self.last_param[index] = now
            if index == 0x7043:
                if value != self.rejected:
                    raise RuntimeError("Firmware rejected a motion command")
            elif index == 0x7047:
                self.position = value
                if self.final_read_at is not None:
                    self.final_position = value
            elif index == POSITION_STATE:
                if not 0 <= value <= 3:
                    raise RuntimeError("precision_incomplete")
                if self.final_read_at is not None and value != 3:
                    raise RuntimeError("final_unconfirmed")
                self.position_state = value
                if value == 3:
                    peak_code, mean_code, span = frame.data[5:8]
                    peak = peak_code - 1
                    mean = mean_code - 101
                    self.hold_stats = None
                    if 0 <= peak <= 100 and abs(mean) <= peak and span <= 2 * peak + 1:
                        self.hold_stats = dict(peak_abs_rad=peak * HOLD_STAT_UNIT,
                                               mean_rad=mean * HOLD_STAT_UNIT,
                                               peak_to_peak_rad=span * HOLD_STAT_UNIT)
            elif index == 0x701B:
                self.velocity = value * self.profile.motor.ratio * 60 / math.tau
            else:
                self.iq = value
        return True
