"""Role curves, the profile table and the safety validator (invariants I1..I4)."""

from .core import Refused

ROLE_FLOORS = {"pump": 140, "cpu": 64, "case": 51, "aux": 51}  # aux: no-curve header, case-like off rule
CASE_LIKE = ("case", "aux")  # roles that may be switched off when the CPU source is cool
STRICT_FLOOR = max(ROLE_FLOORS.values())  # unknown roles get the strictest floor
SOURCE_RANGE_C = (15, 110)
PUMP_TEMPS = (35, 55, 70, 85, 92)
PUMP_HOLD_C = 85  # the pump holds one speed at least up to here


def pump_curve(pwm):
    """Loop pump: one constant pwm. The chip forces the last point's pwm to 255 (live evidence
    2026-12-03: writing 153 read back 255), so the pump only ramps to full at a very hot CPU."""
    return [(t, pwm) for t in PUMP_TEMPS[:4]] + [(PUMP_TEMPS[4], 255)]


PUMP_PWM = 255  # Keno 2026-12-08: the loop pump runs at 100 % at every temperature, in every profile

PROFILES = {
    # case floor 115: the case fan on header 2 stalls between pwm 90 and 110 (live test 2026-12-03)
    "quiet": {"curves": {
        "pump": pump_curve(PUMP_PWM),
        "cpu": [(35, 64), (50, 90), (62, 140), (70, 205), (78, 255)],
        "case": [(35, 115), (50, 120), (62, 135), (70, 170), (78, 255)],
    }},
    "balanced": {"curves": {
        "pump": pump_curve(PUMP_PWM),
        "cpu": [(35, 89), (50, 115), (60, 165), (68, 215), (75, 255)],
        "case": [(35, 128), (50, 135), (60, 150), (68, 195), (75, 255)],
    }},
    "performance": {"curves": {
        "pump": pump_curve(PUMP_PWM),
        "cpu": [(35, 128), (50, 166), (60, 204), (68, 242), (72, 255)],
        "case": [(35, 140), (50, 150), (60, 180), (68, 230), (72, 255)],
    }},
}


class InvariantError(ValueError):
    def __init__(self, invariant, message):
        self.invariant = invariant
        super().__init__(f"{invariant}: {message}")


def curve(profile, role):
    try:
        return PROFILES[profile]["curves"][role]
    except KeyError:
        raise Refused(f"no {profile!r} curve for role {role!r}") from None


def check_source(temp_c):
    lo, hi = SOURCE_RANGE_C
    if not lo <= temp_c <= hi:
        raise InvariantError("I4", f"source reads {temp_c:g} C, outside {lo}..{hi} C")


def validate(role, points, source_c=None):
    """Raise InvariantError naming the first broken invariant. points: [(temp C, pwm)]."""
    if len(points) != 5:
        raise InvariantError("I1", f"need 5 points, got {len(points)}")
    temps = [t for t, _ in points]
    pwms = [p for _, p in points]
    if any(b <= a for a, b in zip(temps, temps[1:])):
        raise InvariantError("I1", f"temps not strictly increasing: {temps}")
    if any(b < a for a, b in zip(pwms, pwms[1:])):
        raise InvariantError("I1", f"pwm decreases: {pwms}")
    if any(not 0 <= p <= 255 for p in pwms):
        raise InvariantError("I1", f"pwm outside 0..255: {pwms}")
    if any(not 0 <= t <= 100 for t in temps):
        raise InvariantError("I1", f"temp outside 0..100 C: {temps}")
    floor = ROLE_FLOORS.get(role, STRICT_FLOOR)
    if any(p < floor for p in pwms):
        raise InvariantError("I2", f"{role} pwm below floor {floor}: {pwms}")
    if role == "pump":
        if len(set(pwms[:4])) != 1:
            raise InvariantError("I3", f"pump must hold one speed (points 1-4 equal): {pwms}")
        if temps[3] < PUMP_HOLD_C or pwms[4] != 255:
            raise InvariantError(
                "I3", f"pump holds its speed to >= {PUMP_HOLD_C} C, then ramps to 255: {points}")
        if source_c is not None:
            check_source(source_c)
        return
    hot_c, hot_pwm = (75, 150) if role == "case" else (70, 204)
    cold = [(t, p) for t, p in points if t >= hot_c and p < hot_pwm]
    if cold:
        raise InvariantError("I3", f"{role} needs pwm >= {hot_pwm} at >= {hot_c} C: {cold}")
    if pwms[-1] != 255 or temps[-1] > 80:
        raise InvariantError("I3", f"last point must be 255 at <= 80 C, got {temps[-1]}:{pwms[-1]}")
    if source_c is not None:
        check_source(source_c)
