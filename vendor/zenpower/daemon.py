"""zenpower daemon -- adaptive profile + fan-boost controller (user service, no root).

Started by `zenpower --daemon` (unit zenpower-auto.service). Every TICK_S seconds it samples
sensors, calls policy.decide() and -- only in mode "live" -- switches the tuned profile
(polkit) and the EC fan mode (udev-writable pwm1_enable). In "shadow" it only logs what it
would do. It never writes RAPL/EPP itself and never touches the thermal guard.

Learning while it runs (model: ~/.local/state/zenpower/model.json, written only by this daemon):
  * per settled minute: max acpitz / fan / battery watts folded into the (power|profile|class) cell
  * thermal guard engaging: +1 trip on the cell that was active -> that cell predicts hotter
  * a manual profile change right after an automatic one: feedback score -> class bias
  * self-tuning (tune.py, model["params"]): temp target, fan boost thresholds, dwell, per-class
    tier offset and -- with RAPL write access -- a PL1 trim, learned from owned ticks only
Power limits are enforced: if the live PL1 drifts from the active tier (firmware reset to 40 W
after resume, tuned-adm timeouts), the tier is re-applied (or written directly when writable).
Files: config ~/.config/zenpower/config.json (reloaded on change),
       status ~/.local/state/zenpower/status.json, decisions .../decisions.jsonl (rotated at 2 MB).
"""
import collections
import datetime as dt
import glob
import json
import os
import signal
import time

import learn
import policy
import tune

HOME = os.path.expanduser("~")
CONFIG = f"{HOME}/.config/zenpower/config.json"
STATE_DIR = f"{HOME}/.local/state/zenpower"
STATUS = f"{STATE_DIR}/status.json"
DECISIONS = f"{STATE_DIR}/decisions.jsonl"
BATTERY_GUARD_STATE = "/run/zenbook-battery-guard.state"
TICK_S = 5
UTIL_TAU_S = 30.0
SLOPE_WIN_S = 10
SETTLE_S = 120
SAVE_EVERY_S = 300
LOG_MAX = 2 * 1024 * 1024
BOOST_CORE_SHARE = 0.5        # a boost process must use >= half a core to count
STARVED_CORES = 1.5           # this much busy work ...
STARVED_FREQ = 0.6            # ... at a busy-weighted clock below this share of max = power-starved
STARVED_FOR_S = 120
PL_TOL_W = 0.6
PL_REAPPLY_S = 60
PL_STUCK_AFTER = 3
CPUFREQ = "/sys/devices/system/cpu"
RAPL_MMIO = "/sys/class/powercap/intel-rapl-mmio:0"
CLK = os.sysconf("SC_CLK_TCK")


def read_raw():
    try:
        with open(CONFIG) as f:
            raw = json.load(f)
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def effective(raw, params, guard_hot):
    try:
        return tune.effective(raw, params, guard_hot)
    except (TypeError, ValueError, AttributeError, KeyError):
        return policy.sanitize({}, guard_hot)  # malformed config: safe defaults


def load_config(guard_hot):
    """Effective config (user config + learned params, clamped); used by the TUI."""
    return effective(read_raw(), learn.load().get("params"), guard_hot)


def save_config(updates):
    """Merge updates into the user's config file (only the keys given)."""
    try:
        with open(CONFIG) as f:
            raw = json.load(f)
    except (OSError, ValueError):
        raw = {}
    new = policy.merge(raw, updates)
    os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
    tmp = CONFIG + ".tmp"
    with open(tmp, "w") as f:
        json.dump(new, f, indent=1)
    os.replace(tmp, CONFIG)
    return new


def read_status():
    try:
        with open(STATUS) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


class Sampler:
    """CPU util EWMA, temperature slope and per-process CPU share from /proc."""

    def __init__(self):
        self.cpu_prev = None
        self.util = None
        self.temps = collections.deque()
        self.proc_prev = {}
        self.t_prev = None
        self.core_prev = None
        self.tq = collections.deque(maxlen=3)
        self.starved_since = None
        try:
            with open(f"{CPUFREQ}/cpu0/cpufreq/cpuinfo_max_freq") as f:
                self.fmax = int(f.read())
        except (OSError, ValueError):
            self.fmax = None

    def temp_f(self, temp):
        """3-tick median: one EC spike does not teach the tuner anything."""
        if temp is not None:
            self.tq.append(temp)
        return sorted(self.tq)[len(self.tq) // 2] if self.tq else None

    def starved(self, now):
        """True when >= STARVED_CORES of work run at a low busy-weighted clock for STARVED_FOR_S."""
        cur = []
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("cpu") and line[3].isdigit():
                    v = list(map(int, line.split()[1:]))
                    cur.append((sum(v), v[3] + v[4]))
        prev, self.core_prev = self.core_prev, cur
        inst = False
        if prev and len(prev) == len(cur) and self.fmax:
            busy = [max(0.0, 1 - (c[1] - p[1]) / (c[0] - p[0])) if c[0] > p[0] else 0.0
                    for c, p in zip(cur, prev)]
            freqs = []
            for i in range(len(cur)):
                try:
                    with open(f"{CPUFREQ}/cpu{i}/cpufreq/scaling_cur_freq") as f:
                        freqs.append(int(f.read()))
                except (OSError, ValueError):
                    freqs.append(self.fmax)
            work = sum(busy)
            if work >= STARVED_CORES:
                inst = sum(b * fr for b, fr in zip(busy, freqs)) / work < STARVED_FREQ * self.fmax
        if not inst:
            self.starved_since = None
            return False
        self.starved_since = self.starved_since or now
        return now - self.starved_since >= STARVED_FOR_S

    def cpu(self, now):
        with open("/proc/stat") as f:
            v = list(map(int, f.readline().split()[1:]))
        total, idle = sum(v), v[3] + v[4]
        if self.cpu_prev:
            dt_tot, dt_idle = total - self.cpu_prev[0], idle - self.cpu_prev[1]
            inst = 100.0 * (1 - dt_idle / dt_tot) if dt_tot > 0 else 0.0
            a = min(1.0, (now - self.cpu_prev[2]) / UTIL_TAU_S)
            self.util = inst if self.util is None else (1 - a) * self.util + a * inst
        self.cpu_prev = (total, idle, now)
        return self.util

    def slope(self, now, temp):
        if temp is None:
            return 0.0
        self.temps.append((now, temp))
        while self.temps and now - self.temps[0][0] > SLOPE_WIN_S:
            self.temps.popleft()
        t0, v0 = self.temps[0]
        return (temp - v0) * 10.0 / (now - t0) if now - t0 >= 3 else 0.0

    def procs(self, now):
        """Return [(comm, cores)] sorted by CPU use since the last call."""
        cur, out = {}, []
        for p in glob.glob("/proc/[0-9]*/stat"):
            try:
                with open(p) as f:
                    s = f.read()
            except OSError:
                continue
            r = s.rfind(")")
            comm = s[s.find("(") + 1:r]
            fields = s[r + 2:].split()
            ticks = int(fields[11]) + int(fields[12])
            pid = p.split("/")[2]
            cur[pid] = (comm, ticks)
            if self.t_prev and pid in self.proc_prev:
                d = ticks - self.proc_prev[pid][1]
                if d > 0:
                    out.append((comm, d / CLK / (now - self.t_prev)))
        self.proc_prev, self.t_prev = cur, now
        out.sort(key=lambda x: -x[1])
        return out


class Daemon:
    def __init__(self, z, dry_run=False):
        self.z = z                      # the zenpower module: sensor readers + set_profile/set_fan
        self.dry = dry_run
        self.s = Sampler()
        self.mem = {}
        self.model = learn.load()
        self.guard_hot, self.guard_t = 82.0, 0
        self.raw = read_raw()
        self.cfg = effective(self.raw, self.model.get("params"), self.guard_hot)
        self.pl_map, self.pl_t = {}, -1e9
        self.pl = {"bad": 0, "fix_t": -1e9, "fails": 0, "fixes": 0}
        self.last_tick = None
        self.minute = None              # (key, start, max_temp, fans, bat_ws)
        self.prof_since = (None, 0.0)
        self.last_guard = False
        self.last_save = time.monotonic()
        self.last_log = None
        self.stop = False

    # ---------- sensors ----------
    def snapshot(self, now):
        z = self.z
        if now - self.guard_t > 60:
            self.guard_hot, self.guard_t = z.guard_env()["hot"], now
        temp = z.milli_c(z.ACPI_T)
        g = z.gpu_state()
        igpu = (g.get("igpu_mhz") or 0) / (g.get("igpu_max_mhz") or 1)
        procs = self.s.procs(now)
        boost = set(self.cfg["boost_procs"])
        bat = "/sys/class/power_supply/BAT0"
        pw = z.rd_int(f"{bat}/power_now")
        return {
            "now": now, "dt": dt.datetime.now(),
            "temp_c": temp, "pkg_c": z.milli_c(z.PKG_T),
            "slope_c_per_10s": round(self.s.slope(now, temp), 2),
            "util": round(self.s.cpu(now) or 0.0, 1),
            "profile": z.active_profile(), "fan_mode": z.fan_mode(),
            "fan_rpm": z.rd_int(f"{z.ASUS}/fan1_input") if z.ASUS else None,
            "ac": z.rd("/sys/class/power_supply/AC0/online") == "1",
            "battery_pct": z.rd_int(f"{bat}/capacity"),
            "bat_w": None if pw is None else pw / 1e6,
            "guard_engaged": bool(z.rd(z.GUARD_STATE)),
            "battery_guard": os.path.exists(BATTERY_GUARD_STATE),
            "guard_hot_c": self.guard_hot,
            "gpu_busy": igpu >= 0.6,
            "boost_proc": any(c in boost and share >= BOOST_CORE_SHARE for c, share in procs),
            "top": [f"{c}:{share:.1f}" for c, share in procs[:3]],
            "temp_f": self.s.temp_f(temp),
            "starved": self.s.starved(now),
            "pl1_w": None if z.rd_int(f"{z.RAPL}/constraint_0_power_limit_uw") is None
            else z.rd_int(f"{z.RAPL}/constraint_0_power_limit_uw") / 1e6,
            "rapl_writable": os.access(f"{z.RAPL}/constraint_0_power_limit_uw", os.W_OK)
            and os.access(f"{z.RAPL}/constraint_1_power_limit_uw", os.W_OK),
        }

    # ---------- learning ----------
    def learn_tick(self, ctx, act):
        now = ctx["now"]
        if ctx["guard_engaged"] and not self.last_guard and self.minute:
            self.model = learn.trip(self.model, self.minute[0])
            self.log({"event": "guard_trip", "cell": self.minute[0]})
        self.last_guard = ctx["guard_engaged"]
        if act.get("feedback"):
            key, delta = act["feedback"]
            self.model = policy.feedback_apply(self.model, key, delta)
            self.log({"event": "feedback", "key": key, "delta": delta})
        prof = ctx["profile"]
        if prof != self.prof_since[0]:
            self.prof_since = (prof, now)
        settled = now - self.prof_since[1] >= SETTLE_S and not ctx["guard_engaged"]
        key = f"{'ac' if ctx['ac'] else 'bat'}|{prof}|{act.get('cls')}"
        if not settled or ctx["temp_c"] is None or prof not in policy.TIERS:
            self.minute = (key, now, None, [], []) if self.minute is None or self.minute[0] != key else self.minute
            return
        if self.minute is None or self.minute[0] != key:
            self.minute = (key, now, ctx["temp_c"], [], [])
        k, start, tmax, fans, bats = self.minute
        tmax = max(tmax if tmax is not None else ctx["temp_c"], ctx["temp_c"])
        fans = fans + ([ctx["fan_rpm"]] if ctx["fan_rpm"] is not None else [])
        bats = bats + ([ctx["bat_w"]] if ctx["bat_w"] is not None and not ctx["ac"] else [])
        if now - start >= 60:
            self.model = learn.update(self.model, k, tmax,
                                      fan=sum(fans) / len(fans) if fans else None,
                                      bat_w=sum(bats) / len(bats) if bats else None)
            self.minute = (k, now, None, [], [])
        else:
            self.minute = (k, start, tmax, fans, bats)
        if now - self.last_save >= SAVE_EVERY_S:
            self.save()

    def save(self):
        if not self.dry:
            learn.save(self.model)
        self.last_save = time.monotonic()

    # ---------- output ----------
    def log(self, rec):
        rec = dict(rec, ts=dt.datetime.now().isoformat(timespec="seconds"))
        line = json.dumps(rec)
        print(line, flush=True)
        if self.dry:
            return
        os.makedirs(STATE_DIR, exist_ok=True)
        try:
            if os.path.getsize(DECISIONS) > LOG_MAX:
                os.replace(DECISIONS, DECISIONS + ".1")
        except OSError:
            pass
        with open(DECISIONS, "a") as f:
            f.write(line + "\n")

    def write_status(self, ctx, act, applied):
        st = {k: ctx[k] for k in ("temp_c", "temp_f", "slope_c_per_10s", "util", "profile", "fan_mode", "ac",
                                  "guard_engaged", "battery_guard", "gpu_busy", "boost_proc", "starved",
                                  "top")}
        f = self.cfg["fan"]
        st.update(mode=self.cfg["mode"], layer=act["layer"], cls=act["cls"], reason=act["reason"],
                  fan_reason=act["fan_reason"], want=act["profile"], fan_want=act["fan"],
                  virtual=self.mem.get("virtual"), applied=applied, pid=os.getpid(),
                  learn=self.cfg.get("learn", True),
                  targets={"temp_target_c": self.cfg["temp_target_c"], "fan_on_c": f["on_c"],
                           "fan_off_c": f["off_c"], "fan_slope_c_per_10s": f["slope_c_per_10s"],
                           "fan_min_hold_s": f["min_hold_s"], "dwell_up_s": self.cfg["dwell_up_s"]},
                  tune=tune.summary(self.model.get("params")),
                  power=dict(self.pl, live_w=ctx["pl1_w"], writable=ctx["rapl_writable"]),
                  ts=dt.datetime.now().isoformat(timespec="seconds"))
        if self.dry:
            return
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = STATUS + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(st, fh)
        os.replace(tmp, STATUS)

    # ---------- config + learned params ----------
    def refresh_config(self):
        """Read the user config every tick (tiny), reseed edited keys, honour a tune reset."""
        self.raw = read_raw()
        params = self.model.get("params") or {}
        if self.raw.get("tune_reset"):
            params = {}
            self.log({"event": "tune_reset"})
            if not self.dry:
                save_config({"tune_reset": False})
                self.raw["tune_reset"] = False
        try:
            params, ev = tune.reseed(params, policy.sanitize(self.raw, self.guard_hot))
        except (TypeError, ValueError, AttributeError, KeyError):
            params, ev = tune.reseed(params, policy.sanitize({}, self.guard_hot))
        for e in ev:
            self.log(e)
        self.model = dict(self.model, params=params)
        self.cfg = effective(self.raw, params, self.guard_hot)

    # ---------- power limits ----------
    def write_pl(self, pl1):
        """Direct RAPL write (only when the root-knobs udev rule granted group write)."""
        pl2 = pl1 + tune.PL2_ABOVE_PL1
        order = (1, 0) if pl1 > (self.z.rd_int(f"{self.z.RAPL}/constraint_0_power_limit_uw") or 0) / 1e6 else (0, 1)
        ok = True
        for dom in (self.z.RAPL, RAPL_MMIO):
            for idx in order:
                try:
                    with open(f"{dom}/constraint_{idx}_power_limit_uw", "w") as fh:
                        fh.write(str(int((pl1, pl2)[idx] * 1e6)))
                except OSError:
                    ok = ok and dom != self.z.RAPL  # the mmio mirror is optional
        return ok

    def power_limits(self, ctx, owned, cls):
        """Keep the live PL1 at the active tier's watts (+ learned trim). Returns (pl_ok, want_w)."""
        now, prof, live = ctx["now"], ctx["profile"], ctx["pl1_w"]
        if now - self.pl_t > 600:
            self.pl_map = {p["name"]: p["pl1"] for p in self.z.profiles() if p.get("pl1")}
            self.pl_t = now
        tier_w = self.pl_map.get(prof)
        if tier_w is None or live is None:  # guards still get their tier's watts enforced (trim stays off: not owned)
            self.pl["bad"] = 0
            return True, None
        want = float(tier_w)
        temp = ctx["temp_c"]
        trim_on = (ctx["rapl_writable"] and owned and self.cfg.get("learn", True)
                   and temp is not None and temp < ctx["guard_hot_c"] - policy.NO_WRITE_MARGIN_C)
        if trim_on:
            power = "ac" if ctx["ac"] else "bat"
            trim = (self.model.get("params") or {}).get("pl1_trim", {}).get(f"{power}|{cls}", 0.0)
            want = tune.pl1_target(tier_w, trim, power, self.cfg["allow_performance"])
        self.pl.update(tier_w=tier_w, want_w=want)
        if abs(live - want) <= PL_TOL_W:
            self.pl["bad"], self.pl["fails"] = 0, 0
            return True, want
        self.pl["bad"] += 1
        if self.cfg["mode"] != "live" or self.dry:
            return False, want
        if ctx["rapl_writable"]:
            ok = self.write_pl(want)
            fix = "rapl write"
        else:  # no write access: re-apply the tier through tuned (rate limited, needs 2 bad ticks)
            backoff = PL_REAPPLY_S * (5 if self.pl["fails"] >= PL_STUCK_AFTER else 1)
            if self.pl["bad"] < 2 or now - self.pl["fix_t"] < backoff:
                return False, want
            ok, _ = self.z.set_profile(prof, rearm=False)
            fix = "tuned re-apply"
        self.pl["fix_t"] = now
        after = (self.z.rd_int(f"{self.z.RAPL}/constraint_0_power_limit_uw") or 0) / 1e6
        ok = ok and abs(after - want) <= PL_TOL_W
        self.pl["fixes"] += 1
        self.pl["fails"] = 0 if ok else self.pl["fails"] + 1
        if not trim_on or abs(live - want) > 1.0 or not ok:  # trim nudges are routine; log real drift
            self.log({"event": "pl_drift", "profile": prof, "live_w": live, "want_w": want, "fix": fix,
                      "after_w": after, "ok": ok, "stuck": self.pl["fails"] >= PL_STUCK_AFTER})
        return ok, want

    # ---------- self-tuning ----------
    def tune_tick(self, ctx, act, owned, switched, pl_ok, guard_trip):
        if not self.cfg.get("learn", True) or self.cfg["mode"] != "live":
            return
        power = "ac" if ctx["ac"] else "bat"
        prof, cls = ctx["profile"], act["cls"]
        cur_t = policy.tier(prof)
        top = len(policy.TIERS) - 1 if self.cfg["allow_performance"] and ctx["ac"] else policy.tier("zenbook-balanced")
        nxt = policy.TIERS[cur_t + 1] if cur_t is not None and cur_t < top else None
        obs = {"now": ctx["now"], "dt_s": ctx["now"] - self.last_tick if self.last_tick else TICK_S,
               "owned": owned, "temp_f": ctx["temp_f"], "cls": cls or "idle", "power": power,
               "guard_hot": ctx["guard_hot_c"], "guard_trip": guard_trip,
               "fan_full_ours": self.mem.get("fan_set") == "full" and ctx["fan_mode"] == "full",
               "starved": ctx["starved"],
               "pred_cur": policy.predict_temp(self.model, power, prof, cls) if prof else None,
               "pred_next": policy.predict_temp(self.model, power, nxt, cls) if nxt else None,
               "switched": switched, "pl_ok": pl_ok, "pl1_writable": ctx["rapl_writable"]}
        params, ev = tune.step(self.model["params"], obs, self.cfg)
        self.model = dict(self.model, params=params)
        for e in ev:
            self.log(e)
        if ev:
            self.cfg = effective(self.raw, params, self.guard_hot)

    # ---------- control ----------
    def guards_engaged(self):
        return bool(self.z.rd(self.z.GUARD_STATE)) or os.path.exists(BATTERY_GUARD_STATE)

    def tick(self):
        now = time.monotonic()
        ctx = self.snapshot(now)
        self.refresh_config()  # after snapshot: uses the live guard hot
        act, self.mem = policy.decide(ctx, self.cfg, self.model, self.mem)
        applied = []
        if self.cfg["mode"] == "live" and not self.dry:
            if act["profile"] and self.guards_engaged():
                applied.append(("profile", False, "guard engaged just now: skipped"))
                self.mem = dict(self.mem, applied=None)
            elif act["profile"]:
                ok, msg = self.z.set_profile(act["profile"], rearm=False)
                if self.guards_engaged():  # guard fired while we switched: give it its safe profile back
                    safe = self.z.guard_env()["safe"]
                    if os.path.exists(BATTERY_GUARD_STATE) and not self.z.rd(self.z.GUARD_STATE):
                        safe = "zenbook-powersave"
                    self.z.set_profile(safe, rearm=False)
                    msg += f"; guard raced -> restored {safe}"
                applied.append(("profile", ok, msg))
                if not ok:  # could not switch: do not pretend we own the profile (pending still covers a late landing)
                    self.mem = dict(self.mem, applied=None)
            if act["fan"]:
                ok, msg = self.z.set_fan(act["fan"])
                applied.append(("fan", ok, msg))
                if not ok:
                    self.mem = dict(self.mem, fan_set=None)
        owned = (self.cfg["mode"] == "live" and act["layer"] == "adaptive"
                 and not ctx["guard_engaged"] and not ctx["battery_guard"])
        pl_ok, _ = self.power_limits(ctx, owned, act["cls"])
        sig = (act["layer"], act["profile"], act["fan"], act["cls"], ctx["profile"])
        if act["profile"] or act["fan"] or act["feedback"] or sig != self.last_log:
            self.log({"mode": self.cfg["mode"], "layer": act["layer"], "cls": act["cls"],
                      "profile_now": ctx["profile"], "want": act["profile"], "fan": act["fan"],
                      "reason": act["reason"], "fan_reason": act["fan_reason"],
                      "temp": ctx["temp_c"], "slope": ctx["slope_c_per_10s"], "util": ctx["util"],
                      "top": ctx["top"], "applied": applied})
            self.last_log = sig
        guard_trip = ctx["guard_engaged"] and not self.last_guard
        switched = any(k == "profile" and ok for k, ok, _ in applied)
        self.learn_tick(ctx, act)
        self.tune_tick(ctx, act, owned, switched, pl_ok, guard_trip)
        self.last_tick = now
        self.write_status(ctx, act, applied)
        return ctx, act

    def run(self, once=False):
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "stop", True))
        self.s.cpu(time.monotonic())
        self.s.procs(time.monotonic())
        if self.z.fan_mode() == "full":  # left full by the guard or an old run: adopt it so hysteresis can release it
            self.mem = dict(self.mem, fan_set="full", fan_since=time.monotonic())
        time.sleep(1 if once else TICK_S)
        try:
            while not self.stop:
                self.tick()
                if once:
                    return 0
                for _ in range(TICK_S * 4):
                    if self.stop:
                        break
                    time.sleep(0.25)
        except KeyboardInterrupt:
            pass
        finally:
            if not once:
                if self.cfg["mode"] == "live" and not self.dry and self.mem.get("fan_set") == "full":
                    self.z.set_fan("auto")  # never leave our boost behind
                self.save()
        return 0
