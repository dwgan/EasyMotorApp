"""Coherent, read-only FAW snapshots. Keep missing samples distinct from zero."""
import math
import struct

from easymotor.services.speed_trace import IQ_PER_CODE

FIRST, LAST, CAP = 0x70A0, 0x70A7, 0x70A8
KT_WORD, PROFILE = 0x70B1, 0x7050
READS = (*range(FIRST, CAP + 1), KT_WORD, PROFILE)
SIGNATURE = 0x50460101
COLUMNS = (
    "status", "snapshot_seq", "snapshot_s", "age_ms", "id_ref_A", "iq_ref_A",
    "id_A", "iq_A", "angle_deg", "ud_pu", "uq_pu", "ud_V", "uq_V",
    "u_mag_V", "svpwm_pct", "bus_V", "bus_source", "ntc_u_C", "ntc_v_C",
    "ntc_w_C", "winding_adc", "winding_C", "motor_rpm", "output_rpm", "target_Nm",
    "estimate_Nm", "phase_u_A", "phase_v_A", "phase_w_A", "kt_pos", "kt_neg", "kt_source",
)


def decode(words, bus_v):
    if len(words) != 8 or words[0] != words[-1] or not words[0]:
        raise ValueError("incomplete snapshot")
    def pair(index, fmt="<hh"):
        return struct.unpack(fmt, words[index].to_bytes(4, "little"))

    def temperature(raw):
        return None if raw == -32768 else raw / 10

    d, q = (n * IQ_PER_CODE for n in pair(1))
    dr, qr = (n * IQ_PER_CODE for n in pair(2))
    ud, uq = (n / 32768 for n in pair(3))
    u, v = pair(4)
    w, adc = pair(5, "<hH")
    mv, winding = pair(6, "<Hh")
    source = "manual" if bus_v is not None else None
    if mv not in (0, 65535):
        bus_v, source = mv / 1000, "adc"
    mag = math.hypot(ud, uq)
    return dict(snapshot_seq=words[0], id_ref_A=dr, iq_ref_A=qr, id_A=d, iq_A=q,
                angle_deg=math.degrees(math.atan2(-d, q)) if d or q else None,
                ud_pu=ud, uq_pu=uq, svpwm_pct=100 * math.sqrt(3) * mag,
                ud_V=ud * bus_v if bus_v else None, uq_V=uq * bus_v if bus_v else None,
                u_mag_V=mag * bus_v if bus_v else None, bus_V=bus_v, bus_source=source,
                ntc_u_C=temperature(u), ntc_v_C=temperature(v), ntc_w_C=temperature(w),
                winding_adc=None if adc == 65535 else adc, winding_C=temperature(winding))


class PerformanceTrace:
    """Use optional slots only. Never accept a partial, reordered or expired group."""
    def __init__(self, bus_v=None, read_kt=False):
        if bus_v is not None and (not math.isfinite(bus_v) or bus_v <= 0):
            raise ValueError("Udc")
        self.bus_v = bus_v
        self.supported = None
        self.pending = None
        self.last_sent = -math.inf
        self.capture = self.latest_at = self.latest = None
        self.words = []
        self.discarded = self.count = 0
        self.probes = 0
        self.kt_read = KT_WORD if read_kt else None
        self.kt = None
        self.calibrated = False

    def _discard(self):
        self.discarded += 1
        self.words.clear()
        self.pending = self.capture = None

    def due(self, now):
        if self.pending is not None and now - self.last_sent > .35:
            if self.pending in (KT_WORD, PROFILE):
                self.kt_read = None
            self._discard()
            if self.supported is None and self.probes >= 2:
                self.supported = False
        if self.capture is not None and now - self.capture > 1.8:
            self._discard()
        if self.supported is False or self.pending is not None or now - self.last_sent < .018:
            return None
        return CAP if self.supported is None else self.kt_read or FIRST + len(self.words)

    def sent(self, index, now):
        self.pending, self.last_sent = index, now
        if index == CAP:
            self.probes += 1
        elif index == FIRST:
            self.capture = now

    def receive(self, index, word, rejected, now):
        if index != self.pending:
            return False
        self.pending = None
        if index == CAP:
            self.supported = not rejected and word == SIGNATURE
        elif index in (KT_WORD, PROFILE):
            self.kt_read = None
            if not rejected and index == KT_WORD:
                if not word:
                    self.kt_read = PROFILE
                elif all(35 <= code <= 3524 for code in (word & 65535, word >> 16)):
                    self.kt = ((word & 65535) / 1000, (word >> 16) / 1000)
                    self.calibrated = True
            elif not rejected and word >> 27 == 6 and ((word >> 1) & 4095):
                self.kt = (((word >> 1) & 4095) * .01,) * 2
        elif (rejected or now - self.last_sent > .35 or self.capture is None
              or now - self.capture > 1.9 or (index == FIRST and not word)
              or (index == LAST and word != self.words[0])):
            self._discard()
        else:
            self.words.append(word)
            if index == LAST:
                self.latest = decode(self.words, self.bus_v)
                self.latest_at, self.capture = self.capture, None
                self.count += 1
                self.words.clear()
        return True

    def sample(self, now, start):
        if self.supported is False:
            return dict(status="old")
        if self.latest is None:
            return dict(status="stale" if self.discarded else "pending")
        age = now - self.latest_at
        if age > 2:
            return dict(status="stale")
        return dict(self.latest, status="valid", snapshot_s=round(self.latest_at - start, 4),
                    age_ms=round(age * 1000, 1))
