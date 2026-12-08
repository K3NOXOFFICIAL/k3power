"""nct6798 SmartFan IV backend. Programs the hardware curves. Manual fan control (pwmN_enable 1, base
pwm, pwmN_mode) exists since 2026-12-04, with Keno's explicit yes, for managed headers only."""

import os
from pathlib import Path

from .. import core, cpu, hwmon, profiles
from ..core import Failed, Refused

CHIP = "nct6798"
HEADERS = range(1, 8)
POINTS = range(1, 6)
WRITABLE = {"temp_sel", "step_up_time", "step_down_time", "enable", "mode", ""} | {
    f"auto_point{m}_{k}" for m in POINTS for k in ("temp", "pwm")}
ALLOWED_VALUES = {"enable": {1, 5}, "mode": {0, 1}}  # 1 manual, 5 SmartFan IV; 0 DC (3-pin), 1 PWM (4-pin)
MANUAL_HOT_C = 80  # manual headers go to full speed at or above this source temp
CASE_OFF_MAX_C = 55  # the case fan may be switched off only below this
TARGET_QUIET_C = (40, 75)  # quiet_below_c bounds for `k3power target`
TARGET_GAP_C = 5  # full_at_c is at least this far above quiet_below_c
TARGET_FULL_MAX_C = 79  # the last point is 255 at MANUAL_HOT_C, so the ramp ends below it
RAMP_TOP_PWM = 255
UNLOCK_KNOBS = {  # root-only knobs: k3power only reads them, root-script prints the group rule
    "pl1_uw": "sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw",
    "pl2_uw": "sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw",
    "epp": "sys/devices/system/cpu/cpufreq/policy0/energy_performance_preference",
    "no_turbo": "sys/devices/system/cpu/intel_pstate/no_turbo",
}
# "aux" headers (default: the ignored ones) have no curve of ours and may have no tach. They take only
# manual duty and on/off through the same floors and thermal guard; curves, modes, profiles and
# snapshots never touch them. Set "aux": [] in pc.json to take them out of reach again.
AUX_ROLE = "aux"
AUX_WRITABLE = {"enable", ""}
DEFAULT_CONFIG = {"chip": CHIP, "roles": {"2": "case", "4": "cpu", "7": "pump"},
                  "ignore": [1, 3, 5, 6], "aux": [1, 3, 5, 6],
                  "source": "PECI Agent 0", "source_fallback": "CPUTIN"}
STEP_ATTRS = ("step_up_time", "step_down_time")
# Live evidence 2026-12-03: the chip rounds step times up to a 400 ms grid, one step minimum.
# A write of 1000 reads back 1200 and a write of 0 reads back 400, while the BIOS stock value reads 0.
STEP_QUANTUM = 400


def step_ok(want, read):
    """True when a step-time register holds `want` as the hardware stores it: rounded up to the
    400 ms grid with a one-step minimum (a stock 0 is also accepted for want 0)."""
    rounded = max(STEP_QUANTUM, -(-want // STEP_QUANTUM) * STEP_QUANTUM)
    return read in (want, rounded)


def _same(attr, want, read):
    return step_ok(want, read) if attr in STEP_ATTRS else want == read


def config_path():
    return core.config_dir() / "pc.json"


def snapshot_path():
    return core.state_dir() / f"stock-{CHIP}.json"


def state_path():
    return core.state_dir() / "state.json"


def aux_taken_path():
    """Aux headers k3power itself put in manual mode. Release touches only these."""
    return core.state_dir() / "aux-manual.json"


def curve_at(points, temp_c):
    """Duty at temp_c for [(millidegrees, pwm)] points, linear between points."""
    t = temp_c * 1000
    if t <= points[0][0]:
        return points[0][1]
    for (t0, p0), (t1, p1) in zip(points, points[1:]):
        if t0 <= t < t1:
            return p0 + (p1 - p0) * (t - t0) / (t1 - t0)
    return points[-1][1]


def order_writes(cur, new, source_hotter):
    """Write order for one header (I8): no transient with low pwm at a high temp.

    Three phases: (1) raise pwms; a point whose temp moves goes to 255 first,
    (2) move temps, (3) lower pwms to their final values. Phase 1 only raises, so the
    curve stays >= the old one; while temps move, every moving point sits at 255;
    phase 3 runs on the new temps with every point >= its new value. The plain
    "temps then pwms / pwms then temps" rule dips between points on header 4.
    """
    pre, post = [], []
    for attr in STEP_ATTRS:
        if not step_ok(new[attr], cur[attr]):
            pre.append((attr, new[attr]))
    if cur["temp_sel"] != new["temp_sel"]:
        # A hotter-reading source only makes fans spin earlier, so it is safe first.
        (pre if source_hotter else post).append(("temp_sel", new["temp_sel"]))
    old_pts, new_pts = cur["points"], new["points"]
    up = [m for m in POINTS if new_pts[m - 1][0] > old_pts[m - 1][0]]
    down = [m for m in POINTS if new_pts[m - 1][0] < old_pts[m - 1][0]]
    # Raised temps top-down, lowered temps bottom-up: temps stay monotonic at every step.
    temp_writes = [(f"auto_point{m}_temp", new_pts[m - 1][0]) for m in [*reversed(up), *down]]
    raises, lowers = [], []
    for m in POINTS:
        old_p, new_p, attr = old_pts[m - 1][1], new_pts[m - 1][1], f"auto_point{m}_pwm"
        if m in up or m in down:
            if old_p != 255:
                raises.append((attr, 255))
            if new_p != 255:
                lowers.append((attr, new_p))
        elif new_p > old_p:
            raises.append((attr, new_p))
        elif new_p < old_p:
            lowers.append((attr, new_p))
    return pre + raises + temp_writes + lowers + post


def _old_value(cur, attr):
    if attr.startswith("auto_point"):
        m, kind = int(attr[10]), attr.rsplit("_", 1)[1]
        return cur["points"][m - 1][0 if kind == "temp" else 1]
    return cur[attr]


def target_points(quiet_below_c, full_at_c, quiet_pwm):
    """Five-point curve: hold quiet_pwm up to quiet_below_c, ramp linearly to 255 at full_at_c, 255 after.
    Floors and hot-temperature rules are checked by profiles.validate, not here."""
    lo, hi = TARGET_QUIET_C
    if not lo <= quiet_below_c <= hi:
        raise Refused(f"quiet_below_c must be {lo}..{hi} C, got {quiet_below_c}")
    if not quiet_below_c + TARGET_GAP_C <= full_at_c <= TARGET_FULL_MAX_C:
        raise Refused(f"full_at_c must be {quiet_below_c + TARGET_GAP_C}..{TARGET_FULL_MAX_C} C, got {full_at_c}")
    if not 0 <= quiet_pwm <= RAMP_TOP_PWM:
        raise Refused(f"quiet_pwm must be 0..{RAMP_TOP_PWM}, got {quiet_pwm}")
    return [
        (quiet_below_c - 10, quiet_pwm),
        (quiet_below_c, quiet_pwm),
        ((quiet_below_c + full_at_c) // 2, (quiet_pwm + RAMP_TOP_PWM) // 2),
        (full_at_c, RAMP_TOP_PWM),
        (MANUAL_HOT_C, RAMP_TOP_PWM),
    ]


@core.register
class PcNct6798(core.Backend):
    name = "pc_nct6798"

    @classmethod
    def probe(cls, root):
        return hwmon.find_chip(root, CHIP) is not None

    def __init__(self, root="/", io=None, gpu_reader=None, out=print):
        self.root = root
        self.io = io or hwmon.SysIO()
        self.chip = hwmon.find_chip(root, CHIP)
        if self.chip is None:
            raise Refused(f"no {CHIP} hwmon under {root}")
        self.gpu_reader = gpu_reader or (core.read_gpus if str(root) == "/" else list)
        self.out = out
        self.config = core.load_json(config_path()) or DEFAULT_CONFIG
        self.ignore = {int(n) for n in self.config.get("ignore", [])}
        self.roles = {int(n): r for n, r in self.config.get("roles", {}).items()
                      if int(n) not in self.ignore}
        aux = self.config.get("aux")
        if aux is None:  # absent or null: the ignored headers
            aux = self.config.get("ignore") or []
        self.aux = {int(n) for n in aux if int(n) in HEADERS} - set(self.roles)
        self._restoring = set()

    def _p(self, n, attr=""):
        return self.chip / (f"pwm{n}_{attr}" if attr else f"pwm{n}")

    def _try_int(self, path):
        try:
            return self.io.read_int(path)
        except (OSError, ValueError):
            return None

    def read_header(self, n):
        r = lambda attr: self.io.read_int(self._p(n, attr))  # noqa: E731
        return {"enable": r("enable"), "mode": r("mode"), "temp_sel": r("temp_sel"),
                "step_up_time": r("step_up_time"), "step_down_time": r("step_down_time"),
                "points": [[r(f"auto_point{m}_temp"), r(f"auto_point{m}_pwm")] for m in POINTS]}

    def _write(self, n, attr, value):
        """The only write path. Enforces the hard stops, then reads back (I6)."""
        if attr not in WRITABLE:
            raise Refused(f"hard stop: pwm{n}_{attr} is never written by k3power")
        if attr in ALLOWED_VALUES and value not in ALLOWED_VALUES[attr]:
            raise Refused(f"hard stop: pwm{n}_{attr} only takes {sorted(ALLOWED_VALUES[attr])}, not {value}")
        if n not in (set(self.roles) | self.aux | self._restoring):
            raise Refused(f"hard stop: header {n} is not managed")
        if n in self.aux and attr not in AUX_WRITABLE:
            raise Refused(f"hard stop: pwm{n}_{attr} is never written on a header without a k3power curve")
        if attr == "" and self._try_int(self._p(n, "enable")) != 1:
            raise Refused(f"hard stop: pwm{n} is only written in manual mode")
        path = self._p(n, attr)
        self.io.write(path, value)
        got = self.io.read_int(path)
        if not _same(attr, value, got):
            raise Failed(f"readback mismatch, read {got}")

    # -- source and planning --

    def _source(self):
        labels = hwmon.temp_labels(self.io, self.chip)
        tried = []
        for key in ("source", "source_fallback"):
            label = self.config.get(key)
            if not label:
                continue
            n = labels.get(label)
            if n is None:
                tried.append(f"{label!r} missing")
                continue
            temp_c = hwmon.read_temp_c(self.io, self.chip, n)
            try:
                profiles.check_source(temp_c)
            except profiles.InvariantError as e:
                tried.append(f"{label!r} {e}")
                continue
            return label, n, temp_c
        raise profiles.InvariantError("I4", "no plausible temp source: " + "; ".join(tried))

    def _targets(self, profile):
        if profile not in profiles.PROFILES:
            raise Refused(f"unknown profile {profile!r}")
        _, sel, _ = self._source()
        targets = {}
        for n, role in sorted(self.roles.items()):
            pts = profiles.curve(profile, role)
            profiles.validate(role, pts)
            targets[n] = {"temp_sel": sel, "points": [[t * 1000, p] for t, p in pts]}
        return targets

    def _plan(self, targets):
        temps = hwmon.read_all_temps(self.io, self.chip)
        plan = []
        for n, new in sorted(targets.items()):
            cur = self.read_header(n)
            # Step times are never written: the BIOS value 0 (no smoothing) cannot be written back,
            # and after live writes on 2026-12-03 the fans stopped following the curve until a reboot.
            new = {**new, **{a: cur[a] for a in STEP_ATTRS}}
            hotter = temps.get(new["temp_sel"], 0) >= temps.get(cur["temp_sel"], 0)
            plan += [(n, attr, value, _old_value(cur, attr))
                     for attr, value in order_writes(cur, new, hotter)]
        return plan

    def _execute(self, plan):
        for i, (n, attr, value, _) in enumerate(plan):
            try:
                self._write(n, attr, value)
            except (OSError, ValueError, Failed) as e:
                err = Failed(f"pwm{n}_{attr}={value} ({e})")
                # The failed write and everything not yet written; apply stops at the first failure (I8).
                err.pending = [f"pwm{m}_{a}" for m, a, _, _ in plan[i:]]
                raise err from e

    def _print_plan(self, plan):
        for n in sorted({p[0] for p in plan}):
            self.out(f"header {n} ({self.roles.get(n, '?')}):")
            for _, attr, value, old in (p for p in plan if p[0] == n):
                self.out(f"  pwm{n}_{attr}: {old} -> {value}")

    # -- snapshot (I5) --

    def _managed(self):
        return bool((core.load_json(state_path()) or {}).get("managed"))

    def _take_snapshot(self):
        snap = {"chip": CHIP, "headers": {str(n): self.read_header(n) for n in sorted(self.roles)}}
        core.save_json(snapshot_path(), snap)
        return snap

    def _ensure_snapshot(self, headers):
        if not self._managed():
            return self._take_snapshot()
        snap = core.load_json(snapshot_path())
        if snap is None:
            raise Refused("I5: state says managed but no snapshot exists; refusing to save non-stock curves")
        missing = sorted(n for n in headers if str(n) not in snap["headers"])
        if missing:
            raise Refused(f"I5: headers {missing} are not in the snapshot; run restore first")
        return snap

    def snapshot(self):
        if self._managed():
            raise Refused("I5: curves are managed by k3power; restore before a new snapshot")
        self._take_snapshot()
        self.out(f"OK: snapshot saved to {snapshot_path()}")
        return 0

    def _restore_from(self, snap):
        targets = {int(n): {k: h[k] for k in ("temp_sel", "step_up_time", "step_down_time", "points")}
                   for n, h in snap["headers"].items() if int(n) not in self.ignore}
        self._restoring = set(targets)
        try:
            self._execute(self._plan(targets))
        except Failed as e:
            # Partial restore: stay managed, keep the snapshot, and say what is still not stock.
            profile = (core.load_json(state_path()) or {}).get("profile")
            pending = getattr(e, "pending", [])
            core.save_json(state_path(), {"managed": True, "profile": profile, "restore_failed": pending})
            raise Failed("restore incomplete: " + ", ".join(pending) + f" ({e})") from e
        finally:
            self._restoring = set()
        core.save_json(state_path(), {"managed": False})

    # -- commands --

    def apply(self, profile, dry_run=False):
        plan = self._plan(self._targets(profile))
        if dry_run:
            self._print_plan(plan)
            self.out(f"dry-run {profile}: {len(plan)} writes planned, nothing written")
            return 0
        if not plan:
            self.out(f"already applied: {profile}")
            return 0
        snap = self._ensure_snapshot({p[0] for p in plan})
        core.save_json(state_path(), {"managed": True, "profile": profile})
        try:
            self._execute(plan)
        except Failed as e:
            self.out(f"FAIL: {e}")
            try:
                self._restore_from(snap)
            except Failed as e2:
                self.out(f"FAIL: {e2}")
                return 1
            self.out("restored snapshot")
            return 1
        self.out(f"OK: applied {profile} ({len(plan)} writes)")
        return 0

    def restore(self):
        snap = core.load_json(snapshot_path())
        if snap is None:
            raise Refused("no snapshot to restore")
        self._restore_from(snap)
        self.out("OK: restored snapshot")
        return 0

    def verify(self, tolerance=40):
        """Do the managed headers follow their curve? Compares the live pwm output with the curve
        at the header's own temp source. Live evidence 2026-12-03: after unsafe writes the output
        stopped following temperature while every register still read back correctly."""
        temps = hwmon.read_all_temps(self.io, self.chip)
        ok = True
        for n in sorted(self.roles):
            h = self.read_header(n)
            temp_c = temps.get(h["temp_sel"])
            if temp_c is None:
                self.out(f"header {n}: temp source {h['temp_sel']} unreadable")
                ok = False
                continue
            want = round(curve_at(h["points"], temp_c))
            now = self.io.read_int(self._p(n))
            good = abs(now - want) <= tolerance
            ok = ok and good
            self.out(f"header {n} ({self.roles[n]}): pwm {now}, curve says {want} at {temp_c:g} C "
                     f"-> {'OK' if good else 'NOT FOLLOWING'}")
        self.out("verify: " + ("OK" if ok else "FAIL"))
        return 0 if ok else 1

    # -- manual controls (relaxes SPEC v0, Keno's yes 2026-12-04): managed headers only --

    def _role(self, n):
        if n in self.aux:
            return AUX_ROLE
        if n not in self.roles:
            raise Refused(f"header {n} is not managed (name it under roles or aux in {config_path()})")
        return self.roles[n]

    def _curve_role(self, n):
        """Role of a header that may get a curve: aux headers have none, the pump keeps its own."""
        role = self._role(n)
        if role == AUX_ROLE:
            raise Refused(f"header {n} has no k3power curve (on/off and duty only)")
        return role

    def _aux_taken(self):
        return {int(n) for n in (core.load_json(aux_taken_path()) or {}).get("headers", [])} & self.aux

    def _aux_mark(self, n, taken):
        marked = self._aux_taken()
        marked.add(n) if taken else marked.discard(n)
        core.save_json(aux_taken_path(), {"headers": sorted(marked)})

    def manual_headers(self):
        mine = set(self.roles) | self._aux_taken()  # an aux header someone else left in manual is not ours
        return [n for n in sorted(mine) if self._try_int(self._p(n, "enable")) == 1]

    def _hot(self):
        try:
            return self._source()[2] >= MANUAL_HOT_C
        except profiles.InvariantError:
            return True  # no trustworthy sensor: assume hot

    def _take_over(self, n):
        self._ensure_snapshot({n})
        profile = (core.load_json(state_path()) or {}).get("profile") or "custom"
        core.save_json(state_path(), {"managed": True, "profile": profile})

    def set_manual(self, n, pwm):
        """Manual duty for one header. Floors: 255 when hot, else the role floor; the case fan may
        be 0 only below CASE_OFF_MAX_C. The pump stays on its hardware curve. Returns the duty set."""
        role = self._role(n)
        if role == "pump":
            raise Refused("the pump stays on its hardware curve")
        pwm = max(0, min(255, int(pwm)))
        if self._hot():
            floor = 255
        elif role in profiles.CASE_LIKE and pwm == 0 and self._source()[2] < CASE_OFF_MAX_C:
            floor = 0
        else:
            floor = profiles.ROLE_FLOORS.get(role, profiles.STRICT_FLOOR)
        pwm = max(pwm, floor)
        if n in self.aux:  # aux headers have no curve or snapshot to take over
            self._aux_mark(n, True)
        else:
            self._take_over(n)
        if self._try_int(self._p(n, "enable")) != 1:
            self._write(n, "enable", 1)
        self._write(n, "", pwm)
        return pwm

    def set_auto(self, n):
        """Back to the hardware curve. Full speed first: auto holds the last output."""
        self._role(n)
        if self._try_int(self._p(n, "enable")) == 1:
            self._write(n, "", 255)
            self._write(n, "enable", 5)
        if n in self.aux:
            self._aux_mark(n, False)

    def release_all(self):
        for n in self.manual_headers():
            self.set_auto(n)

    def switch_off(self, n):
        """Duty 0 or nothing. Unlike set_manual it never clamps: when off cannot be honoured it refuses
        with no write, so a refused off leaves the fan on its curve. Returns 0."""
        role = self._role(n)
        if role == "pump":
            raise Refused("the pump stays on its hardware curve")
        if role not in profiles.CASE_LIKE:
            raise Refused(f"fan {n} ({role}) can never be fully off: its floor is {profiles.ROLE_FLOORS[role]}")
        try:
            temp = self._source()[2]
        except profiles.InvariantError as e:
            raise Refused(f"off refused, no trusted temperature sensor ({e})") from e
        if temp >= CASE_OFF_MAX_C:
            raise Refused(f"fan {n} can be off only below {CASE_OFF_MAX_C} C, the source reads {temp:g} C")
        return self.set_manual(n, 0)

    def guard(self):
        """Thermal override for manual headers. At or above MANUAL_HOT_C they go to full speed; at or above
        CASE_OFF_MAX_C a fan that is off is lifted to its role floor. Returns the headers it changed."""
        manual = self.manual_headers()
        if not manual:
            return []
        try:
            temp = self._source()[2]
        except profiles.InvariantError:
            temp = None  # no trustworthy sensor: assume hot
        forced = []
        for n in manual:
            cur = self._try_int(self._p(n))
            if temp is None or temp >= MANUAL_HOT_C:
                want = 255 if cur != 255 else None
            elif temp >= CASE_OFF_MAX_C:
                floor = profiles.ROLE_FLOORS.get(self._role(n), profiles.STRICT_FLOOR)
                want = floor if cur is not None and cur < floor else None
            else:
                want = None
            if want is not None:
                self._write(n, "", want)
                forced.append(n)
        return forced

    def set_mode(self, n, mode):
        """0 = DC (3-pin), 1 = PWM (4-pin). The chip may refuse (EINVAL seen on headers 1/3/5/6)."""
        if self._role(n) in ("pump", AUX_ROLE):
            raise Refused(f"the header {n} mode stays as it is")
        try:
            self._write(n, "mode", mode)
        except (OSError, ValueError) as e:
            raise Failed(f"pwm{n}_mode refused by the chip ({e}); the BIOS Q-Fan setting may own it") from e

    def set_curve(self, n, points_c):
        """Write a 5-point curve [(celsius, pwm)] through the profile validator and the ordered writer."""
        role = self._curve_role(n)
        pts = [(int(t), int(p)) for t, p in points_c]
        profiles.validate(role, pts)
        cur = self.read_header(n)
        plan = self._plan({n: {"temp_sel": cur["temp_sel"], "points": [[t * 1000, p] for t, p in pts]}})
        if not plan:
            return
        self._ensure_snapshot({n})
        core.save_json(state_path(), {"managed": True, "profile": "custom"})
        self._execute(plan)

    def target(self, quiet_below_c, full_at_c, headers=None, quiet_pwm=None, dry_run=False):
        """Curve shaping for managed headers. Writes only through set_curve, so its validator and write order apply.
        quiet_pwm defaults to each header's current lowest point."""
        plans = {}
        for n in headers or self._targetable():
            role = self._curve_role(n)
            if role == "pump":
                raise Refused("the pump keeps its hardware curve")
            if self._try_int(self._p(n, "enable")) == 1:
                raise Refused(f"header {n} is in manual mode: run k3power release first")
            qp = quiet_pwm if quiet_pwm is not None else self.read_header(n)["points"][0][1]
            pts = target_points(quiet_below_c, full_at_c, qp)
            try:
                profiles.validate(role, pts)
            except profiles.InvariantError as e:
                raise Refused(f"header {n} ({role}): {e}") from e
            plans[n] = pts
        for n, pts in plans.items():
            self.out(f"header {n} ({self.roles[n]}): " + " ".join(f"{t}C:{p}" for t, p in pts))
        if dry_run:
            self.out("dry run: nothing written")
            return 0
        for n, pts in plans.items():
            self.set_curve(n, pts)
        self.out("OK: target applied")
        return 0

    def _targetable(self):
        return [n for n in sorted(self.roles) if self.roles[n] != "pump"]

    def unlock_status(self):
        """Read-only: which root-only knobs exist, their value, and whether this process can write them now."""
        out = {}
        for name, rel in UNLOCK_KNOBS.items():
            path = Path(self.root) / rel
            if not path.exists():
                out[name] = {"path": str(path), "present": False}
                continue
            try:
                value = self.io.read(str(path))
            except OSError:
                value = None
            out[name] = {"path": str(path), "present": True, "value": value,
                         "writable": os.access(path, os.W_OK)}
        return out

    def status(self):
        labels = hwmon.temp_labels(self.io, self.chip)
        by_index = {n: label for label, n in labels.items()}
        temps = hwmon.read_all_temps(self.io, self.chip)
        state = core.load_json(state_path()) or {}
        fans = []
        for n in HEADERS:
            h = self.read_header(n)
            rpm = self._try_int(self.chip / f"fan{n}_input")
            fans.append({
                "n": n, "role": self.roles.get(n, "ignored" if n in self.ignore else None),
                "aux": n in self.aux,  # on/off and duty only; no curve, mode or profile
                "rpm": rpm,
                # 3-pin fans report no rpm, so rpm 0 on an ignored header is not proof it is empty.
                "tach": not (rpm == 0 and (n in self.ignore or n in self.aux)),
                "pwm": self._try_int(self._p(n)), "enable": h["enable"], "mode": h["mode"],
                "temp_sel": h["temp_sel"], "source_label": by_index.get(h["temp_sel"]),
                "points": [[t / 1000, p] for t, p in h["points"]],
            })
        src = self.config.get("source")
        src_n = labels.get(src)
        return {
            "host": core.hostname(), "backend": self.name, "chip": str(self.chip),
            "managed": bool(state.get("managed")), "profile": state.get("profile"),
            "fans": fans,
            "temps": {"source": {"label": src, "index": src_n, "c": temps.get(src_n)},
                      "coretemp_package_c": self._coretemp(), "gpus": self.gpu_reader()},
            "cpu": cpu.read_cpu(self.root),
            "unlock": self.unlock_status(),
        }

    def _coretemp(self):
        chip = hwmon.find_chip(self.root, "coretemp")
        if chip is None:
            return None
        n = hwmon.temp_labels(self.io, chip).get("Package id 0", 1)
        try:
            return hwmon.read_temp_c(self.io, chip, n)
        except (OSError, ValueError):
            return None
