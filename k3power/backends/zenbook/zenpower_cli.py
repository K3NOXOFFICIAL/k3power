#!/usr/bin/python3
"""zenpower -- temp / wattage / fan / GPU control TUI for kenos-laptop (ZenBook Duo UX482EGR).

Arrows: Up/Down select row, Enter apply/toggle, Left/Right change a value. q quits.
Everything here works without root:
  profiles  tuned-adm (polkit, active session)   -> RAPL PL1/PL2 + EC policy + max_perf
  fans      asus-nb-wmi pwm*_enable (udev 0666)  -> 2 = EC auto, 0 = full speed
  guard     zenbook-thermal-guard user unit; thresholds via drop-in zz-zenpower.conf
Read-only: iGPU (i915) freq/throttle, dGPU (MX450, nouveau) runtime-PM state and holders.
CLI: zenpower --json | --profile NAME | --fan auto|full | --guard on|off
     zenpower --auto off|shadow|live | --status | --learn | --model | --tune-reset
     zenpower --daemon [--once] [--dry-run]   (adaptive controller; unit zenpower-auto.service)
Auto mode: ~/.local/share/zenpower/{policy,learn,daemon}.py, config ~/.config/zenpower/config.json
"""
import curses, glob, json, os, re, subprocess, sys, threading, time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))  # policy / learn / daemon

HOME = os.path.expanduser("~")
RAPL = "/sys/class/powercap/intel-rapl:0"
TUNED_DEAD = "Cannot enable the tuning"   # tuned-adm: profile thread died after a switch
TUNED_HEAL_EVERY_S = 600                  # restart tuned.service at most every 10 min
_LAST_TUNED_HEAL = [0.0]
TUNED_DIR = "/etc/tuned/profiles"
GUARD = "zenbook-thermal-guard.service"
GUARD_STATE = f"{HOME}/.local/state/zenbook-thermal-guard.saved"
GUARD_DROPIN = f"{HOME}/.config/systemd/user/{GUARD}.d/zz-zenpower.conf"
DGPU = "/sys/bus/pci/devices/0000:01:00.0"
HOT_MAX, HOT_MIN, COOL_MIN = 88, 70, 60  # EC cuts power near 94-95 C acpitz
FAN_MODES = {"2": "auto", "0": "full", "1": "manual"}
SPARK = " ▁▂▃▄▅▆▇█"
RISKY = {"zenbook-performance"}  # the profile that hit the EC thermal cut on 2026-11-30
AUTO_UNIT = "zenpower-auto.service"
AUTO_MODES = ["off", "shadow", "live"]
# auto rows: key -> (label, config path, step); None step = toggle/cycle
AUTO_ROWS = {
    "a_daemon": ("Auto daemon", None, None),
    "a_mode": ("Auto mode", ("mode",), None),
"a_learn": ("Self-tune", ("learn",), None),
    "a_target": ("Temp target", ("temp_target_c",), 1),
    "a_fan_on": ("Fan boost on", ("fan", "on_c"), 1),
    "a_fan_off": ("Fan boost off", ("fan", "off_c"), 1),
    "a_fan_hold": ("Fan min hold", ("fan", "min_hold_s"), 15),
    "a_fan_slope": ("Pre-boost ramp", ("fan", "slope_c_per_10s"), 0.5),
    "a_dwell_up": ("Step-up dwell", ("dwell_up_s",), 30),
    "a_allow_perf": ("Allow performance", ("allow_performance",), None),
    "a_night": ("Night schedule", ("schedules", 0, "enabled"), None),
    "a_night_max": ("Night max profile", ("schedules", 0, "max_profile"), None),
}


def rd(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def rd_int(path):
    v = rd(path)
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def run(cmd, timeout=20):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def hwmon(name):
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        if rd(f"{h}/name") == name:
            return h
    return None


def zone(kind):
    for z in glob.glob("/sys/class/thermal/thermal_zone*"):
        if rd(f"{z}/type") == kind:
            return f"{z}/temp"
    return None


ASUS = hwmon("asus")
NVME = hwmon("nvme")
ACPI_T, PKG_T = zone("acpitz"), zone("x86_pkg_temp")


def igpu_card():
    for c in sorted(glob.glob("/sys/class/drm/card?")):
        if rd(f"{c}/device/vendor") == "0x8086":
            return c
    return None


IGPU = igpu_card()


def milli_c(path):
    v = rd_int(path) if path else None
    return None if v is None else v / 1000


# ---------- state readers ----------

def profiles():
    """Every zenbook-* tuned profile with the PL1/PL2 watts from its own tuned.conf."""
    out = []
    for d in sorted(glob.glob(f"{TUNED_DIR}/zenbook-*")):
        conf = rd(f"{d}/tuned.conf", "")
        pl = {}
        for m in re.finditer(r"intel-rapl:0/constraint_([01])_power_limit_uw\s*=\s*(\d+)", conf):
            pl[m.group(1)] = int(m.group(2)) // 1_000_000
        perf = re.search(r"max_perf_pct\s*=\s*(\d+)", conf)
        out.append({"name": os.path.basename(d), "pl1": pl.get("0"), "pl2": pl.get("1"),
                    "max_perf": int(perf.group(1)) if perf else None})
    out.sort(key=lambda p: (p["pl1"] or 0, p["name"]))
    return out


def active_profile():
    rc, out = run(["tuned-adm", "active"], 10)
    m = re.search(r"Current active profile:\s*(\S+)", out)
    return m.group(1) if rc == 0 and m else None


def fan_mode():
    return FAN_MODES.get(rd(f"{ASUS}/pwm1_enable") if ASUS else None, "?")


def guard_env():
    rc, out = run(["systemctl", "--user", "show", GUARD, "-p", "Environment", "--value"], 5)
    env = dict(kv.split("=", 1) for kv in out.split() if "=" in kv) if rc == 0 else {}
    return {"hot": float(env.get("GUARD_HOT_C", 88)), "pkg_hot": float(env.get("GUARD_PKG_HOT_C", 93)),
            "cool": float(env.get("GUARD_COOL_C", 78)), "safe": env.get("GUARD_SAFE_PROFILE", "zenbook-eco")}


def unit_state(unit, user=True):
    cmd = ["systemctl"] + (["--user"] if user else []) + ["is-active", unit]
    return run(cmd, 5)[1] or "?"


def dgpu_holders():
    """PIDs (own user only) holding the dGPU DRM nodes open -- they keep it awake."""
    nodes = {f"/dev/dri/{os.path.basename(n)}" for n in glob.glob(f"{DGPU}/drm/*")}
    hold = {}
    for fd in glob.glob("/proc/[0-9]*/fd/*"):
        try:
            if os.readlink(fd) in nodes:
                pid = fd.split("/")[2]
                hold[pid] = rd(f"/proc/{pid}/comm", "?")
        except OSError:
            pass
    return sorted(set(hold.values()))


def gpu_state(with_holders=False):
    g = {}
    if IGPU:
        g["igpu_mhz"] = rd_int(f"{IGPU}/gt_act_freq_mhz")
        g["igpu_max_mhz"] = rd_int(f"{IGPU}/gt_max_freq_mhz")
        reasons = [os.path.basename(p)[len("throttle_reason_"):]
                   for p in glob.glob(f"{IGPU}/gt/gt0/throttle_reason_*")
                   if not p.endswith("_status") and rd(p) == "1"]
        g["igpu_throttle"] = reasons
    if os.path.isdir(DGPU):
        g["dgpu"] = rd(f"{DGPU}/power/runtime_status", "?")
        g["dgpu_pm"] = rd(f"{DGPU}/power/control", "?")
        drv = os.path.realpath(f"{DGPU}/driver")
        g["dgpu_driver"] = os.path.basename(drv) if os.path.exists(drv) else "none"
        if with_holders:
            g["dgpu_holders"] = dgpu_holders()
    return g


def state(with_holders=False):
    bat = "/sys/class/power_supply/BAT0"
    pw = rd_int(f"{bat}/power_now")
    st = {
        "profile": active_profile(),
        "acpitz_c": milli_c(ACPI_T), "pkg_c": milli_c(PKG_T),
        "nvme_c": milli_c(f"{NVME}/temp1_input") if NVME else None,
        "fan_cpu_rpm": rd_int(f"{ASUS}/fan1_input") if ASUS else None,
        "fan_gpu_rpm": rd_int(f"{ASUS}/fan2_input") if ASUS else None,
        "fan_mode": fan_mode(),
        "pl1_w": (rd_int(f"{RAPL}/constraint_0_power_limit_uw") or 0) / 1e6,
        "pl2_w": (rd_int(f"{RAPL}/constraint_1_power_limit_uw") or 0) / 1e6,
        "max_perf_pct": rd_int("/sys/devices/system/cpu/intel_pstate/max_perf_pct"),
        "platform_profile": rd("/sys/firmware/acpi/platform_profile"),
        "epp": rd("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference"),
        "ac": rd("/sys/class/power_supply/AC0/online") == "1",
        "battery_pct": rd_int(f"{bat}/capacity"), "battery_status": rd(f"{bat}/status"),
        "battery_w": None if pw is None else pw / 1e6,
        "charge_limit": rd_int(f"{bat}/charge_control_end_threshold"),
        "guard": unit_state(GUARD), "guard_engaged": rd(GUARD_STATE),
        "guard_env": guard_env(),
        "autoboost": unit_state("zenbook-autoboost.service", user=False),
        "fanpower": unit_state("zenbook-fanpower.service", user=False),
        "auto_unit": unit_state(AUTO_UNIT),
        "no_turbo": rd(NO_TURBO),
        "energy_uj": rd_int(f"{RAPL}/energy_uj"),
        "load": rd("/proc/loadavg", "").split(" ")[0],
    }
    st.update(gpu_state(with_holders))
    return st


# ---------- actions (shared by TUI and CLI) ----------

def set_profile(name, rearm=True):
    """Apply a tuned profile, then read back that it stuck (tuned-ppd may remap it).

    rearm=False (auto daemon): do not restart the guard on every automatic switch.
    """
    if name not in {p["name"] for p in profiles()}:
        return False, f"unknown profile {name}"
    rc, out = run(["tuned-adm", "profile", name], 30)
    healed = ""
    if rc != 0 and TUNED_DEAD in out and time.time() - _LAST_TUNED_HEAL[0] > TUNED_HEAL_EVERY_S:
        # tuned 2.28 leaks udev filters per switch; after ~200 its profile thread dies. A restart
        # (polkit rule 49-zenpower-tuned.rules, no prompt) gives it a fresh udev monitor.
        _LAST_TUNED_HEAL[0] = time.time()
        if run(["systemctl", "restart", "tuned.service"], 30)[0] == 0:
            rc, out = run(["tuned-adm", "profile", name], 30)
            healed = "  (tuned restarted)"
    if rc != 0:
        return False, f"tuned-adm failed: {out[:120]}"
    for _ in range(10):
        time.sleep(0.5)
        if active_profile() == name:
            pl1 = (rd_int(f"{RAPL}/constraint_0_power_limit_uw") or 0) / 1e6
            pl2 = (rd_int(f"{RAPL}/constraint_1_power_limit_uw") or 0) / 1e6
            note = ""
            if rearm and name not in {"zenbook-eco", "zenbook-powersave", "zenbook-cool"} and unit_state(GUARD) == "active":
                rc, _ = run(["systemctl", "--user", "restart", GUARD], 15)  # re-arm guard
                note = "  guard re-armed" if rc == 0 else "  WARN guard re-arm failed"
            return True, f"{name} active: PL1 {pl1:g} W / PL2 {pl2:g} W{note}{healed}"
    return False, f"{name} did not stick (active: {active_profile()})"


def set_fan(mode):
    val = {"auto": "2", "full": "0"}.get(mode)
    if val is None or not ASUS:
        return False, "fan control unavailable"
    try:  # pwm1 drives the EC fan mode; pwm2 (GPU fan) often answers EIO on this EC
        with open(f"{ASUS}/pwm1_enable", "w") as f:
            f.write(val)
    except OSError as e:
        return False, f"fan write failed: {e}"
    try:
        with open(f"{ASUS}/pwm2_enable", "w") as f:
            f.write(val)
    except OSError:
        pass
    now = fan_mode()
    return now == mode, f"fans {now}"


def set_guard(on):
    rc, out = run(["systemctl", "--user", "start" if on else "stop", GUARD], 15)
    now = unit_state(GUARD)
    ok = rc == 0 and (now == "active") == on
    return ok, f"guard {now}" + ("" if ok else f": {out[:100]}")


def set_guard_thresholds(hot, cool):
    hot = max(HOT_MIN, min(HOT_MAX, int(hot)))
    cool = max(COOL_MIN, min(hot - 5, int(cool)))
    os.makedirs(os.path.dirname(GUARD_DROPIN), exist_ok=True)
    with open(GUARD_DROPIN, "w") as f:
        f.write("# written by zenpower; sorts last so it overrides the other drop-ins\n"
                f"[Service]\nEnvironment=GUARD_HOT_C={hot} GUARD_COOL_C={cool}\n")
    rc1, _ = run(["systemctl", "--user", "daemon-reload"], 15)
    rc2 = run(["systemctl", "--user", "restart", GUARD], 15)[0] if unit_state(GUARD) == "active" else 0
    e = guard_env()
    ok = rc1 == 0 and rc2 == 0 and e["hot"] == hot and e["cool"] == cool
    return ok, f"guard hot {e['hot']:g} C / cool {e['cool']:g} C"


# ---------- auto mode (config + daemon status; logic lives in ~/.local/share/zenpower) ----------

SYS_ROWS = ["s_turbo", "s_igpu", "s_charge"]
NO_TURBO = "/sys/devices/system/cpu/intel_pstate/no_turbo"
CHARGE = "/sys/class/power_supply/BAT0/charge_control_end_threshold"
ROOT_KNOBS = "sudo bash ~/Documents/zenpower-root-knobs-2026-11-30.sh"
NIGHT_MAX = ["zenbook-powersave", "zenbook-eco", "zenbook-cool", "zenbook-balanced-battery"]
AUTO_HINT = {
    "a_daemon": "user unit zenpower-auto (Enter start/stop)",
    "a_mode": "off | shadow = log only | live = switches itself",
    "a_learn": "learns targets, fan thresholds, tier steps (Enter on/off)",
    "a_target": "C  keep predicted acpitz below (max guard hot - 3)",
    "a_fan_on": "C  full fan (~9500 rpm) at/above",
    "a_fan_off": "C  back to EC auto at/below, after hold",
    "a_fan_hold": "s  min time at full fan (anti-flap)",
    "a_fan_slope": "C/10s  pre-boost when temp rises this fast",
    "a_dwell_up": "s  wait before stepping a profile up",
    "a_allow_perf": "let auto use 21/24 W (hit EC cut before)",
    "a_night": "quiet hours: profile cap, no fan boost below guard-1",
    "a_night_max": "profile cap while the night schedule is active",
}


def cfg_get(cfg, path):
    v = cfg
    for p in path:
        try:
            v = v[p]
        except (KeyError, IndexError, TypeError):
            return None
    return v


def auto_load(st):
    """(sanitized config, daemon status) for the TUI; empty dicts if the modules are missing."""
    try:
        import daemon
    except ImportError:
        return {}, {}
    cfg = daemon.load_config(st.get("guard_env", {}).get("hot", 82.0))
    au = daemon.read_status()
    try:
        au["_mtime"] = os.path.getmtime(daemon.STATUS)
    except OSError:
        pass
    return cfg, au


def auto_set(path, value):
    """Write one setting into config.json, then read back the clamped effective value."""
    import daemon, policy  # noqa: E401
    try:
        with open(daemon.CONFIG) as f:
            raw = json.load(f)
    except (OSError, ValueError):
        raw = {}
    full = policy.merge(policy.DEFAULTS, raw)
    node = full
    for p in path[:-1]:
        node = node[p]
    node[path[-1]] = value
    daemon.save_config({path[0]: full[path[0]]})
    eff = cfg_get(daemon.load_config(guard_env()["hot"]), path)
    label = ".".join(str(p) for p in path)
    return True, f"{label} = {eff}" + ("  (clamped)" if eff != value else "")


def unit_toggle(unit, on):
    rc, out = run(["systemctl", "--user", "start" if on else "stop", unit], 15)
    now = unit_state(unit)
    ok = rc == 0 and (now == "active") == on
    return ok, f"{unit} {now}" + ("" if ok else f": {out[:100]}")


def auto_row_text(kind, cfg, st):
    label, path, _ = AUTO_ROWS[kind]
    val = st.get("auto_unit", "?") if kind == "a_daemon" else cfg_get(cfg, path)
    if isinstance(val, bool):
        val = "on" if val else "off"
    elif isinstance(val, float):
        val = f"{val:g}"
    return f"{label:19} < {val} >   {AUTO_HINT[kind]}"


def wr(path, val):
    try:
        with open(path, "w") as f:
            f.write(str(val))
        return True, ""
    except OSError as e:
        return False, f"{e.strerror} -- run: {ROOT_KNOBS}"


def set_turbo(on):
    ok, err = wr(NO_TURBO, 0 if on else 1)
    now = rd(NO_TURBO) == "0"
    return ok and now == on, f"turbo {'on' if now else 'off'} {err}".strip()


def set_igpu_max(mhz):
    lo, hi = rd_int(f"{IGPU}/gt_RPn_freq_mhz") or 100, rd_int(f"{IGPU}/gt_RP0_freq_mhz") or 1400
    mhz = max(max(lo, rd_int(f"{IGPU}/gt_min_freq_mhz") or lo), min(hi, int(mhz)))
    ok, err = wr(f"{IGPU}/gt_max_freq_mhz", mhz)
    now = rd_int(f"{IGPU}/gt_max_freq_mhz")
    return ok and now == mhz, f"iGPU max {now} MHz {err}".strip()


def set_charge(pct):
    pct = max(50, min(100, int(pct)))
    ok, err = wr(CHARGE, pct)
    now = rd_int(CHARGE)
    return ok and now == pct, f"charge limit {now}% {err}".strip()


def sys_row_text(kind, st):
    w = {"s_turbo": NO_TURBO, "s_igpu": f"{IGPU}/gt_max_freq_mhz", "s_charge": CHARGE}[kind]
    tag = "" if os.access(w, os.W_OK) else "   (needs root-knobs script)"
    if kind == "s_turbo":
        return f"Turbo boost         < {'off' if st.get('no_turbo') == '1' else 'on'} >   CPU above base clock" + tag
    if kind == "s_igpu":
        return f"iGPU max MHz        < {st.get('igpu_max_mhz')} >   step 100, caps iGPU heat" + tag
    return f"Charge limit        < {st.get('charge_limit')}% >   step 5, 80 = battery-friendly" + tag


# ---------- TUI ----------

def bar(v, lo, hi, width):
    if v is None:
        return " " * width
    n = int(max(0, min(1, (v - lo) / (hi - lo))) * width)
    return "█" * n + "·" * (width - n)


def spark(hist, lo=40, hi=95):
    return "".join(SPARK[int(max(0, min(1, (v - lo) / (hi - lo))) * (len(SPARK) - 1))] for v in hist)


def temp_color(v):
    if v is None:
        return 0
    return curses.color_pair(3) if v >= 88 else curses.color_pair(2) if v >= 80 else curses.color_pair(1)


class App:
    def __init__(self, scr):
        self.scr, self.sel, self.msg, self.busy = scr, 0, "ready", False
        self.profs = profiles()
        self.hist, self.st, self.lock = [], {}, threading.Lock()
        self.pending = None  # (hot, cool) edits not yet written
        self.confirm = None
        self.last_holders = 0.0
        self.top, self.cfg, self.auto, self.energy = 0, {}, {}, None

    def rows(self):
        r = [("profile", p["name"]) for p in self.profs]
        r += [("fan", None), ("guard", None), ("hot", None), ("cool", None)]
        return r + [(k, None) for k in AUTO_ROWS] + [(k, None) for k in SYS_ROWS]

    def refresh(self):
        holders = time.monotonic() - self.last_holders > 5
        st = state(with_holders=holders)
        if holders:
            self.last_holders = time.monotonic()
        elif "dgpu_holders" in self.st:
            st["dgpu_holders"] = self.st["dgpu_holders"]
        e, t = st.get("energy_uj"), time.monotonic()
        if e is not None and self.energy and e >= self.energy[0] and t > self.energy[1]:
            st["pkg_w"] = (e - self.energy[0]) / 1e6 / (t - self.energy[1])
        self.energy = (e, t) if e is not None else None
        cfg, au = auto_load(st)
        with self.lock:
            self.st, self.cfg, self.auto = st, cfg, au
            if st["acpitz_c"] is not None:
                self.hist = (self.hist + [st["acpitz_c"]])[-60:]

    def act(self, fn, *a):
        if self.busy:
            self.msg = "busy..."
            return
        self.busy, self.msg = True, "working..."

        def job():
            try:
                ok, m = fn(*a)
                self.msg = ("OK  " if ok else "FAIL  ") + m
            except Exception as e:  # keep the UI alive, show the error
                self.msg = f"FAIL  {e}"
            self.busy = False
            self.refresh()
        threading.Thread(target=job, daemon=True).start()

    def put(self, y, x, s, attr=0):
        h, w = self.scr.getmaxyx()
        if 0 <= y < h and x < w:
            try:
                self.scr.addstr(y, x, s[: max(0, w - x - 1)], attr)
            except curses.error:
                pass

    def draw(self):
        s, scr = self.st, self.scr
        scr.erase()
        B, D = curses.A_BOLD, curses.A_DIM
        ac = "AC" if s.get("ac") else "BAT"
        bw = s.get("battery_w")
        self.put(0, 0, " ZENPOWER  kenos-laptop ", curses.A_REVERSE | B)
        self.put(0, 25, f"{ac} {s.get('battery_pct')}% {s.get('battery_status')}"
                 + (f" {bw:.1f} W batt" if bw else "") + f"  limit {s.get('charge_limit')}%  load {s.get('load')}")
        a, p, n = s.get("acpitz_c"), s.get("pkg_c"), s.get("nvme_c")
        self.put(2, 0, "TEMP", B)
        self.put(2, 6, (f"acpitz {a:5.1f}C" if a is not None else "acpitz   n/a ") + f" {bar(a, 40, 95, 20)}", temp_color(a))
        self.put(2, 42, (f"pkg {p:5.1f}C" if p is not None else "pkg   n/a ") + f" {bar(p, 40, 100, 14)}", temp_color(p))
        self.put(2, 72, f"nvme {n or 0:.0f}C")
        self.put(3, 6, f"{spark(self.hist)}", temp_color(a))
        self.put(3, 68, "EC cut ~94C", D)
        self.put(4, 0, "FAN", B)
        self.put(4, 6, f"cpu {s.get('fan_cpu_rpm')} rpm   gpu {s.get('fan_gpu_rpm')} rpm   mode {s.get('fan_mode')}")
        self.put(5, 0, "POWER", B)
        pw = s.get("pkg_w")
        self.put(5, 6, (f"pkg {pw:4.1f} W  " if pw is not None else "") + f"PL1 {s.get('pl1_w', 0):g} W  PL2 {s.get('pl2_w', 0):g} W  max_perf {s.get('max_perf_pct')}%"
                 f"  EC {s.get('platform_profile')}  EPP {s.get('epp')}")
        self.put(6, 0, "GPU", B)
        thr = ",".join(s.get("igpu_throttle") or []) or "none"
        self.put(6, 6, f"iGPU {s.get('igpu_mhz')}/{s.get('igpu_max_mhz')} MHz throttle:{thr}")
        dg = s.get("dgpu", "?")
        hold = ",".join(s.get("dgpu_holders") or []) or "-"
        self.put(7, 6, f"dGPU MX450 {dg} ({s.get('dgpu_driver')}, pm {s.get('dgpu_pm')})  held by: {hold}",
                 curses.color_pair(2) if dg == "active" else 0)
        g = s.get("guard_env", {})
        self.put(8, 0, "GUARD", B)
        eng = s.get("guard_engaged")
        self.put(8, 6, f"{s.get('guard')}  hot {g.get('hot', 0):g}C pkg {g.get('pkg_hot', 0):g}C cool {g.get('cool', 0):g}C"
                 f" -> {g.get('safe')}" + (f"  ENGAGED (restores {eng})" if eng else "")
                 + f"   autoboost {s.get('autoboost')}  fanpower {s.get('fanpower')}",
                 curses.color_pair(2) if eng else 0)

        au = self.auto
        fresh = au.get("ts") and time.time() - au.get("_mtime", 0) < 30
        self.put(9, 0, "AUTO", B)
        if fresh:
            tgt = au.get("want") or au.get("virtual") or "-"
            self.put(9, 6, f"{au.get('mode')} · {au.get('layer')} · {au.get('cls')} util {au.get('util')}%"
                     f" {au.get('slope_c_per_10s') or 0:+.1f}C/10s · target {tgt} · fan: {au.get('fan_reason')}"
                     f" · {au.get('reason')}", curses.color_pair(1) if au.get("mode") == "live" else D)
        else:
            self.put(9, 6, f"daemon {s.get('auto_unit', '?')} (no fresh status) -- Enter on 'Auto daemon' starts it", D)

        lines = [(None, "─ profiles (Enter apply) " + "─" * 30)]
        cur = s.get("profile")
        hot, cool = self.pending or (g.get("hot", 84), g.get("cool", 75))
        for i, (kind, name) in enumerate(self.rows()):
            if kind == "fan":
                lines.append((None, "─ controls (Enter toggle, ←/→ adjust) " + "─" * 17))
            if kind == "s_turbo":
                lines.append((None, "─ system (not owned by tuned; ←/→ adjust, Enter toggle) " + "─" * 10))
            if kind == "a_daemon":
                lines.append((None, "─ auto: adaptive profile + fan boost (←/→ adjust, Enter toggle) " + "─" * 4))
            if kind == "profile":
                pr = self.profs[i]
                mp = f"{pr['max_perf']}%" if pr["max_perf"] else "-"
                txt = (f"{'●' if name == cur else ' '} {name:26} {pr['pl1'] or '?':>2}/{pr['pl2'] or '?':<2} W"
                       f"  max {mp}" + ("  ! risky: hit EC cut" if name in RISKY else ""))
            elif kind == "fan":
                txt = f"  Fan mode            < {s.get('fan_mode')} >   (full = loud, auto = EC curve)"
            elif kind == "guard":
                txt = f"  Thermal guard       < {s.get('guard')} >"
            elif kind == "hot":
                txt = f"  Guard hot  (acpitz) < {hot:g} C >   max {HOT_MAX}" + ("  *Enter saves" if self.pending else "")
            elif kind == "cool":
                txt = f"  Guard cool (acpitz) < {cool:g} C >" + ("  *Enter saves" if self.pending else "")
            elif kind in SYS_ROWS:
                txt = "  " + sys_row_text(kind, s)
            else:
                txt = "  " + auto_row_text(kind, self.cfg, s)
            lines.append((i, ("›" if i == self.sel else " ") + txt))
        h, _ = scr.getmaxyx()
        y0, room = 11, max(1, h - 13)
        sel_line = next(n for n, (i, _) in enumerate(lines) if i == self.sel)
        self.top = min(max(self.top, sel_line - room + 1), sel_line)
        if self.sel == 0:
            self.top = 0
        for n, (i, txt) in enumerate(lines[self.top:self.top + room]):
            if i is None:
                self.put(y0 + n, 0, txt, D)
                continue
            kind, name = self.rows()[i]
            attr = curses.A_REVERSE if i == self.sel else 0
            if (kind == "profile" and name in RISKY) or (kind == "a_allow_perf" and self.cfg.get("allow_performance")):
                attr |= curses.color_pair(2)
            self.put(y0 + n, 0, txt, attr)
        prompt = self.confirm[0] if self.confirm else self.msg
        self.put(h - 2, 0, prompt, B | (curses.color_pair(2) if self.confirm else 0))
        self.put(h - 1, 0, "↑↓ select  Enter apply  ←→ adjust  f fan  g guard  a auto mode  r refresh  q quit", D)
        scr.refresh()

    def key(self, k):
        if self.confirm:
            _, fn, a = self.confirm
            self.confirm = None
            if k in (ord("y"), ord("Y")):
                self.act(fn, *a)
            else:
                self.msg = "cancelled"
            return True
        rows = self.rows()
        kind, name = rows[self.sel]
        g = self.st.get("guard_env", {})
        if k in (ord("q"), 27):
            return False
        if k in (curses.KEY_UP, ord("k")):
            self.sel = (self.sel - 1) % len(rows)
        elif k in (curses.KEY_DOWN, ord("j")):
            self.sel = (self.sel + 1) % len(rows)
        elif k == ord("r"):
            self.refresh()
            self.msg = "refreshed"
        elif k == ord("f") or (kind == "fan" and k in (10, 13, curses.KEY_ENTER, curses.KEY_LEFT, curses.KEY_RIGHT)):
            self.act(set_fan, "auto" if self.st.get("fan_mode") == "full" else "full")
        elif k == ord("g") or (kind == "guard" and k in (10, 13, curses.KEY_ENTER, curses.KEY_LEFT, curses.KEY_RIGHT)):
            if self.st.get("guard") == "active":
                self.confirm = ("Stop thermal guard? Laptop may hit the EC power-off. y/N", set_guard, (False,))
            else:
                self.act(set_guard, True)
        elif kind in ("hot", "cool") and k in (curses.KEY_LEFT, curses.KEY_RIGHT):
            hot, cool = self.pending or (g.get("hot", 84), g.get("cool", 75))
            d = 1 if k == curses.KEY_RIGHT else -1
            if kind == "hot":
                hot = max(HOT_MIN, min(HOT_MAX, hot + d))
            else:
                cool = max(COOL_MIN, min(hot - 5, cool + d))
            self.pending = (hot, cool)
        elif kind in ("hot", "cool") and k in (10, 13, curses.KEY_ENTER) and self.pending:
            hot, cool = self.pending
            self.pending = None
            self.act(set_guard_thresholds, hot, cool)
        elif k == ord("a"):
            self.auto_key("a_mode", curses.KEY_RIGHT)
        elif kind in SYS_ROWS and k in (10, 13, curses.KEY_ENTER, curses.KEY_LEFT, curses.KEY_RIGHT):
            d = -1 if k == curses.KEY_LEFT else 1
            if kind == "s_turbo":
                self.act(set_turbo, self.st.get("no_turbo") == "1")
            elif kind == "s_igpu" and k != 10 and k != 13:
                self.act(set_igpu_max, (self.st.get("igpu_max_mhz") or 1400) + 100 * d)
            elif kind == "s_charge" and k != 10 and k != 13:
                self.act(set_charge, (self.st.get("charge_limit") or 80) + 5 * d)
        elif kind in AUTO_ROWS and k in (10, 13, curses.KEY_ENTER, curses.KEY_LEFT, curses.KEY_RIGHT):
            self.auto_key(kind, k)
        elif kind == "profile" and k in (10, 13, curses.KEY_ENTER):
            if name in RISKY:
                self.confirm = (f"{name} hit the EC thermal cut before. Apply anyway? y/N", set_profile, (name,))
            else:
                self.act(set_profile, name)
        return True

    def auto_key(self, kind, k):
        """Adjust one auto row; writes config.json (the daemon reloads it on change)."""
        _, path, step = AUTO_ROWS[kind]
        d = -1 if k == curses.KEY_LEFT else 1
        cur = cfg_get(self.cfg, path) if path else None
        if path and cur is None and kind != "a_night_max":
            self.msg = "FAIL  auto config unavailable (~/.local/share/zenpower missing?)"
            return
        if kind == "a_daemon":
            on = self.st.get("auto_unit") != "active"
            self.act(lambda: unit_toggle(AUTO_UNIT, on))
        elif kind == "a_mode":
            nxt = AUTO_MODES[(AUTO_MODES.index(cur) + d) % len(AUTO_MODES)]
            if nxt == "live":
                self.confirm = ("Auto LIVE: the daemon will switch profiles and fan itself. y/N", auto_set, (path, nxt))
            else:
                self.act(auto_set, path, nxt)
        elif kind == "a_allow_perf":
            if not cur:
                self.confirm = ("Allow auto to pick zenbook-performance (hit the EC cut before)? y/N",
                                auto_set, (path, True))
            else:
                self.act(auto_set, path, False)
        elif kind in ("a_night", "a_learn"):
            self.act(auto_set, path, not cur)
        elif kind == "a_night_max":
            opts = NIGHT_MAX
            i = opts.index(cur) if cur in opts else 1
            self.act(auto_set, path, opts[(i + d) % len(opts)])
        elif step and k in (curses.KEY_LEFT, curses.KEY_RIGHT):
            self.act(auto_set, path, round(cur + d * step, 1))

    def loop(self):
        curses.curs_set(0)
        curses.use_default_colors()
        for i, c in enumerate((curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_RED), 1):
            curses.init_pair(i, c, -1)
        self.scr.timeout(250)
        self.refresh()
        last = time.monotonic()
        while True:
            self.draw()
            k = self.scr.getch()
            if k != -1 and not self.key(k):
                return
            if time.monotonic() - last >= 1.5:
                self.refresh()
                last = time.monotonic()


def auto_cli(cmd, argv):
    """--daemon / --learn / --model / --auto / --status. Returns an exit code or None."""
    import daemon, learn  # noqa: E401  (~/.local/share/zenpower)
    if cmd == "--daemon":
        return daemon.Daemon(sys.modules[__name__], dry_run="--dry-run" in argv).run(once="--once" in argv)
    if cmd == "--learn":
        fitted, st = learn.fit()
        if st["used"] == 0:
            print(f"FAIL no usable telemetry rows: {st}")
            return 1
        model = learn.merge_fit(learn.load(), fitted)
        learn.save(model)
        print(f"OK fitted {len(model['cells'])} cells from {st['files']} files, {st['rows']} rows "
              f"({st['used']} settled), {st['first']} .. {st['last']}")
        print(learn.table(model), end="")
        return 0
    if cmd == "--model":
        model = learn.load()
        print(learn.table(model), end="")
        print(json.dumps({"learned": (model.get("params") or {}).get("values"),
                          "seed": (model.get("params") or {}).get("seed"),
                          "tier_offset": (model.get("params") or {}).get("tier_offset"),
                          "pl1_trim": (model.get("params") or {}).get("pl1_trim")}, indent=1))
        return 0
    if cmd == "--tune-reset":  # the daemon owns model.json: ask it via the config
        daemon.save_config({"tune_reset": True})
        print("OK self-tuning reset requested; the daemon reseeds from config.json on its next tick")
        return 0
    if cmd == "--status":
        print(json.dumps(daemon.read_status(), indent=1))
        return 0
    if cmd == "--auto" and len(argv) > 2 and argv[2] in ("off", "shadow", "live"):
        daemon.save_config({"mode": argv[2]})
        print(f"OK auto mode {argv[2]} (daemon {unit_state(AUTO_UNIT)})")
        return 0
    return None


def main(argv):
    if len(argv) > 1:
        cmd = argv[1]
        if cmd == "--json":
            print(json.dumps(state(with_holders=True), indent=1))
            return 0
        rc = auto_cli(cmd, argv)
        if rc is not None:
            return rc
        acts = {"--profile": lambda v: set_profile(v), "--fan": lambda v: set_fan(v),
                "--guard": lambda v: set_guard(v == "on") if v in ("on", "off") else (False, "use on|off")}
        if cmd in acts and len(argv) > 2:
            ok, m = acts[cmd](argv[2])
            print(("OK " if ok else "FAIL ") + m)
            return 0 if ok else 1
        print(__doc__)
        return 2
    curses.wrapper(lambda scr: App(scr).loop())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
