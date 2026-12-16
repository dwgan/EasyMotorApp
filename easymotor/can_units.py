import math
import os
from enum import Enum
from pathlib import Path
from tempfile import NamedTemporaryFile


def preference_path():
    base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    return Path(base) / "EasyMotor" / "can-units.txt"


class CanUnits(Enum):
    ENGINEERING = "engineering"
    SI = "si"

    @classmethod
    def load(cls):
        try:
            return cls(preference_path().read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return cls.ENGINEERING

    def save(self):
        path = preference_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            temp.write(self.value.encode("ascii"))
        try:
            Path(temp.name).replace(path)
        finally:
            Path(temp.name).unlink(missing_ok=True)

    @property
    def angle(self):
        return "rad" if self is CanUnits.SI else "°"

    @property
    def speed(self):
        return "rad/s" if self is CanUnits.SI else "rpm"

    @property
    def acceleration(self):
        return "rad/s²" if self is CanUnits.SI else "rpm/s"

    def from_rad(self, value):
        return value if self is CanUnits.SI else math.degrees(value)

    def to_rad(self, value):
        return value if self is CanUnits.SI else math.radians(value)

    def from_rpm(self, value):
        return value * math.tau / 60 if self is CanUnits.SI else value

    def to_rpm(self, value):
        if self is CanUnits.ENGINEERING or not math.isfinite(value):
            return value
        rpm = value * 60 / math.tau
        if math.isfinite(rpm) and abs(rpm - round(rpm)) < 1e-9:
            return round(rpm)
        return rpm

    def from_rad_s(self, value):
        return value if self is CanUnits.SI else value * 60 / math.tau

    def to_rad_s(self, value):
        return value if self is CanUnits.SI else value * math.tau / 60

    def feedback(self, feedback):
        return (f"pos={self.from_rad(feedback.position_rad):.4f} {self.angle} "
                f"vel={self.from_rad_s(feedback.velocity_rad_s):.4f} {self.speed}")

    def parameter(self, index, value):
        if index in (0x7016, 0x7019, 0x702B):
            return self.from_rad(value), self.angle
        if index in (0x700A, 0x7017, 0x701B, 0x7024):
            return self.from_rad_s(value), self.speed
        if index in (0x7022, 0x7025, 0x702E):
            return self.from_rad_s(value), self.acceleration
        return value, ""


def convert_entry(variable, to_base, from_base):
    try:
        converted = from_base(to_base(float(variable.get())))
    except ValueError:
        variable.set("")
        return
    variable.set(str(converted) if math.isfinite(converted) else "")
