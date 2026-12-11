"""FAW dynamometer test commands and time-bounded CAN session."""
from collections import deque
from dataclasses import dataclass
import math
import struct

from easymotor.protocols.can_motor import (
    CanFrame, MitCommand, MODE_MOTOR, MODE_RESET, POSITION_MAX_RAD,
    build_mit_control, make_id, parse_feedback, split_id,
)

SPEED = ("speed", "speed_track")
TORQUE = ("torque", "torque_track")
TRACKING = ("speed_track", "torque_track", "position_track")
POSITION = ("position", "position_track")
PLANNED_POSITION = "dyno_position"
MODES = ("speed", PLANNED_POSITION, "position", "torque", "locked", *TRACKING)
POSITION_RUN_MODE = 0x40
POSITION_STATE = 0x7063
RATIO = 18
MOTOR_RPM_PER_RAD_S = RATIO * 60 / math.tau
MIN_IQ = 0.040135
MAX_PHASE_RMS = 22.0  # Phase RMS; firmware rounds the equivalent peak down to 775 counts.
MAX_LOCKED_IQ = 22.0  # A stationary phase can carry the full Iq.
MAX_IQ = MAX_PHASE_RMS * math.sqrt(2)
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
KINDS = {0x7040: "I", 0x7043: "I", 0x7044: "f", 0x7045: "f", 0x7046: "f", 0x7047: "f", 0x7018: "f", 0x7042: "H", 0x7041: "I",
         0x7005: "B", 0x7029: "B", 0x7050: "I", 0x7032: "B", 0x7033: "B",
         0x700A: "f", 0x7006: "f", 0x701A: "f", 0x701B: "f",
         0x7060: "f", 0x7061: "f", 0x7062: "f", POSITION_STATE: "B", 0x7064: "I"}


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

    def validate(self):
        if self.mode not in MODES:
            raise ValueError("Unknown test mode")
        def check(value, low, high, label):
            if not math.isfinite(value) or not low <= value <= high:
                raise ValueError(f"{label}: {low:g} … {high:g}")
        locked = self.mode == "locked"
        check(self.duration, 0.05, 5 if locked else 3600, "Duration (s)")
        check(self.peak_cap, MIN_IQ, self.motor.current_limit(self.mode) * (1 if locked else math.sqrt(2)), "Iq limit (A peak)")
        bound = (self.motor.max_rpm if self.mode in SPEED else 120 if self.mode in TORQUE
                 else self.peak_cap if locked else POSITION_MAX_RAD)
        check(self.target, -bound, bound, "Target A")
        if self.mode in TRACKING:
            check(self.second, -bound, bound, "Target B")
            check(self.period, 0.2, 3600, "Cycle (s)")
        if self.mode in SPEED:
            check(self.acceleration, 1, self.motor.max_acceleration, "Motor rpm/s")
            if int(self.acceleration) != self.acceleration:
                raise ValueError("Motor rpm/s must be an integer")
        if self.mode == PLANNED_POSITION:
            if self.motor != FAW:
                raise ValueError("FAW position firmware required")
            check(self.position_speed_rad_s, math.radians(1), math.radians(40), "Output speed (1–40 °/s)")
            check(self.position_acceleration_rad_s2, math.radians(1), math.radians(100), "Output acceleration (1–100 °/s²)")
        if self.mode in POSITION:
            check(self.kp, 0.0001, 5000, "Kp (Nm/rad)")
            check(self.kd, 0, 100, "Kd (Nm s/rad)")

    def setpoint(self, elapsed):
        if self.mode not in TRACKING:
            return self.target
        phase = (elapsed % self.period) / self.period
        return self.target + (self.second - self.target) * (1 - abs(2 * phase - 1))

    def motion_frame(self, target, node, host):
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
        if profile.mode == PLANNED_POSITION:
            self.required_telemetry = (*self.required_telemetry, POSITION_STATE)
        if profile.mode in SPEED:
            self.required_telemetry = CONTROL_TELEMETRY
            self.optional_telemetry = (*RMS_TELEMETRY, 0x7047)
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
        self.pending_poll = None
        self.last_tx_was_motion = False
        self.phase_rms = {}
        self.waiting = None
        self.setup_read_at = 0.0
        self.setup_read_sent = False
        self.rejected = None
        self.calibrated = False
        self.checks = deque([(0x7040, profile.motor.protocol_id, False), (0x7043, None, False)])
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
        self.checks.append((0x7005, mode, True))
        self.deadline = now + 1.5

    def _param(self, index, value=None):
        self.transport.send(param_frame(index, self.node, self.host, value))

    def _next_poll(self, now):
        # One outstanding telemetry request. If a reply was lost, let other
        # registers take their turn and revisit it on the next polling round.
        if self.pending_poll is not None and now - self.poll_sent[self.pending_poll] < 0.08:
            return None
        def age(index):
            return now - self.poll_sent.get(index, -math.inf)
        required = max(self.required_telemetry, key=age)
        optional = max(self.optional_telemetry, key=age)
        # Give each mandatory register another opportunity halfway through
        # its 800 ms watchdog. Optional reads can use the remaining slots.
        # Prioritize missing feedback before the watchdog deadline. Rate-limit
        # retries so a silent register still leaves slots for healthy ones.
        overdue = [i for i in self.required_telemetry
                   if now - self.last_param.get(i, self.start_time) >= 0.4 and age(i) >= 0.14]
        if overdue:
            return max(overdue, key=age)
        if age(required) >= 0.4:
            return required
        if age(optional) >= 0.25:
            return optional
        if age(required) >= 0.15:
            return required
        return None

    def tick(self, now):
        if self.transport.node_id != self.node:
            raise RuntimeError("CAN node changed")
        if self.phase != "run":
            if now >= self.deadline:
                if self.waiting and self.waiting[0] == 0x7040:
                    raise RuntimeError("No response to 0x7040")
                index = f" 0x{self.waiting[0]:04X}" if self.waiting else ""
                raise RuntimeError(f"Timed out: {self.phase}{index}")
            if self.phase == "setup" and self.waiting is None:
                if self.checks:
                    index, expected, write = self.checks.popleft()
                    self.waiting = (index, expected)
                    self.deadline = now + 1.5
                    self.setup_read_sent = not write
                    if write:
                        self.configured = True
                        self._param(index, expected)
                        self.setup_read_at = now + 0.04
                    else:
                        self._param(index)
                        self.setup_read_at = now + 0.25
                else:
                    self.phase = "enable"
                    self.deadline = now + 12
                    self.transport.set_active_report(True)
                    self.transport.enable()
            elif self.phase == "setup" and self.waiting and now >= self.setup_read_at:
                self.setup_read_sent = True
                self._param(self.waiting[0])
                self.setup_read_at = now + 0.25
            return False
        elapsed = now - self.start_time
        if now - self.last_feedback > 0.30:
            raise RuntimeError("Type 2 motor feedback timed out")
        if self.last_send is not None and now - self.last_send > 0.18:
            raise RuntimeError("Motion command refresh timed out")
        if self.profile.mode in SPEED and now - self.last_param.get(0x7047, self.start_time) > 0.8:
            self.position = None
        stale = [index for index in self.required_telemetry
                 if now - self.last_param.get(index, self.start_time) > 0.8]
        if stale:
            indices = ", ".join(f"0x{index:04X}" for index in stale)
            raise RuntimeError(f"Dynamometer telemetry timed out ({indices})")
        if self.profile.mode == PLANNED_POSITION:
            complete = self.position_state == 3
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
            complete = elapsed >= self.profile.duration
        if complete:
            # A delayed GUI tick can skip a short trial entirely. A matching
            # post-command reject-counter response confirms that the node
            # processed our motion frame before the end of the interval.
            if self.last_send is None or 0x7043 not in self.last_param:
                raise RuntimeError("Duration elapsed before motion could be confirmed")
            return True
        poll = self._next_poll(now)
        # Space downlink frames across Tk callbacks. Alternate motion and
        # telemetry, prioritizing motion if servicing the UI took longer.
        motion_age = math.inf if self.last_send is None else now - self.last_send
        if motion_age >= 0.035 and (motion_age >= 0.10 or poll is None or not self.last_tx_was_motion):
            self.target = self.profile.setpoint(elapsed)
            self.transport.send(self.profile.motion_frame(
                self.target, self.node, self.host))
            self.last_send = now
            self.last_tx_was_motion = True
        elif poll is not None:
            self.pending_poll = poll
            self.poll_sent[poll] = now
            self.last_tx_was_motion = False
            self._param(poll)
        return False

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
            if self.phase == "setup" and feedback.mode != MODE_RESET:
                raise RuntimeError("Motor left IDLE during setup")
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
        if self.phase == "run" and index == self.pending_poll:
            self.pending_poll = None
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
            if waiting and index == 0x7040:
                raise RuntimeError("Matching dynamometer firmware required (0x7040)")
            if waiting and index == 0x7060:
                raise RuntimeError("FAW position firmware required")
            raise RuntimeError(f"Read rejected: 0x{index:04X}")
        value = struct.unpack_from("<" + KINDS[index], frame.data, 4)[0]
        if not math.isfinite(value):
            raise RuntimeError(f"Invalid feedback: 0x{index:04X}")
        if waiting:
            expected = self.waiting[1]
            if index == 0x7032:
                self.calibrated = value == 1
                if expected == 1 and not self.calibrated:
                    self.checks.appendleft((0x7050, None, False))
                    expected = value
                if expected is None:
                    expected = value
            if index == 0x7050:
                if value >> 27 != 6 or not ((value >> 1) & 4095):
                    raise RuntimeError("请在总览填写 FAW 输出轴 Kt、保存后重启，或完成实测转矩标定")
                expected = value
            if index == 0x7043:
                self.rejected = value
                expected = value
            if index == 0x7047 and self.profile.mode == PLANNED_POSITION:
                if abs(self.profile.target - value) > math.pi / 2:
                    raise RuntimeError("position_travel_limit")
                expected = value
            # The drive may quantize the configured cap down to a whole ADC count.
            matches = (expected - 0.04014 <= value <= expected + 0.00001 and value > 0
                       if index == 0x7018 else value == expected)
            if index in (0x7060, 0x7061):
                matches = math.isclose(value, expected, rel_tol=1e-6)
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
            elif index == POSITION_STATE:
                if not 0 <= value <= 3:
                    raise RuntimeError("position_timeout")
                self.position_state = value
            elif index == 0x701B:
                self.velocity = value * self.profile.motor.ratio * 60 / math.tau
            else:
                self.iq = value
        return True
