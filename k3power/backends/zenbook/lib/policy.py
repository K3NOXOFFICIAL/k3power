"""zenpower policy -- pure decision logic for the adaptive daemon (no I/O in decide()).

Priority, highest first (only one layer may choose the profile per tick):
  1. thermal guard engaged      -> hands off (guard owns the profile until it restores)
  2. battery guard engaged      -> hands off (it holds power-saver over D-Bus)
  3. manual choice by the user  -> hold it for manual_hold_min, record feedback for the learner
  4. schedule rule              -> caps / floors the adaptive pick (e.g. quiet nights)
  5. adaptive                   -> workload class -> profile, corrected by learned feedback
                                   and the learned thermal model, with hysteresis + dwell.
Fan boost (EC auto <-> full) is a separate controller with its own hysteresis and hold.
The fan has no RPM setpoint on this EC: full (~9500 rpm) or EC auto (~5400 rpm plateau).
"""
import copy
import datetime as dt

# Profiles ordered by package power (tuned.conf, 2026-11-30): 7/9, 9/11, 10/12, 12/15 quiet, 12/15, 21/24 W.
TIERS = ["zenbook-powersave", "zenbook-eco", "zenbook-cool",
         "zenbook-balanced-battery", "zenbook-balanced", "zenbook-performance"]
RISKY = "zenbook-performance"        # hit the EC thermal cut on 2026-11-30
CLASSES = ["idle", "light", "medium", "heavy"]
CLASS_UP = {"light": 10.0, "medium": 32.0, "heavy": 62.0}   # util % (EWMA) to enter a class
CLASS_HYST = 6.0                                            # must drop this far below to leave it
EC_CUT_C = 94.0
TARGET_MIN_C = 60.0
FEEDBACK_MAX = 4
FEEDBACK_WINDOW_S = 600                                     # override this soon after our switch = feedback
NO_WRITE_MARGIN_C = 2.0                                     # no profile writes within this of guard hot
MIN_CELL_N = 120                                            # samples before a learned cell counts
OWN_GRACE_S = 120                # our switch may land late (tuned-adm times out at 30 s, then still applies)
GUARD_GRACE_S = 90               # changes this soon after guard activity are the guard's, not Keno's
EXPLORE_EVERY_S = 1800
EXPLORE_FOR_S = 600
EXPLORE_MARGIN_C = 8.0

DEFAULTS = {
    "mode": "shadow",                # off | shadow (log only) | live
    "learn": True,                   # self-tune targets (tune.py); False = use these values as set
    "temp_target_c": 78.0,           # adaptive keeps predicted acpitz below this
    "dwell_up_s": 120,               # min seconds before stepping UP again
    "dwell_down_s": 30,              # min seconds before stepping DOWN again
    "manual_hold_min": 30,
    "allow_performance": False,
    "battery_low_pct": 25,
    "class_map": {
        "ac": {"idle": "zenbook-eco", "light": "zenbook-cool",
               "medium": "zenbook-balanced", "heavy": "zenbook-balanced"},
        "bat": {"idle": "zenbook-powersave", "light": "zenbook-eco",
                "medium": "zenbook-cool", "heavy": "zenbook-balanced-battery"},
    },
    "boost_procs": ["llama-server", "llama-cli", "ollama", "whisper-cli", "cc1", "cc1plus", "rustc",
                    "cargo", "clang", "gcc", "ld", "ninja", "make", "ffmpeg", "x264", "x265",
                    "HandBrakeCLI", "blender", "stress-ng"],
    "fan": {"enabled": True, "on_c": 79.0, "off_c": 71.0, "min_hold_s": 60,
            "slope_c_per_10s": 3.0, "slope_min_c": 74.0},
    "schedules": [
        {"name": "night", "enabled": False, "days": "mon,tue,wed,thu,fri,sat,sun",
         "from": "23:00", "to": "07:00", "max_profile": "zenbook-eco", "min_profile": None,
         "fan_boost": False},
    ],
}


def merge(base, over):
    """Deep-merge user config over defaults; returns a new dict."""
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def tier(name):
    return TIERS.index(name) if name in TIERS else None


def sanitize(cfg, guard_hot_c):
    """Clamp every safety-relevant value: learning or edits can never loosen the guard."""
    c = merge(DEFAULTS, cfg)
    ceiling = min(guard_hot_c, EC_CUT_C - 6) - 3
    c["temp_target_c"] = max(TARGET_MIN_C, min(ceiling, float(c["temp_target_c"])))
    f = c["fan"]
    f["on_c"] = max(TARGET_MIN_C, min(guard_hot_c - 1, float(f["on_c"])))
    f["off_c"] = max(TARGET_MIN_C - 10, min(f["on_c"] - 4, float(f["off_c"])))
    f["min_hold_s"] = max(15, int(f["min_hold_s"]))
    f["slope_min_c"] = min(f["on_c"], float(f["slope_min_c"]))
    f["slope_c_per_10s"] = max(0.5, float(f["slope_c_per_10s"]))
    c["dwell_up_s"] = max(30, int(c["dwell_up_s"]))
    c["dwell_down_s"] = max(10, int(c["dwell_down_s"]))
    c["manual_hold_min"] = max(1, int(c["manual_hold_min"]))
    if c["mode"] not in ("off", "shadow", "live"):
        c["mode"] = "shadow"
    return c


def classify(util, prev, gpu_busy=False, boost_proc=False):
    """Workload class from smoothed CPU util with hysteresis; GPU work / boost procs lift it."""
    cls = "idle"
    for name in ("light", "medium", "heavy"):
        thr = CLASS_UP[name]
        if prev in CLASSES and CLASSES.index(prev) >= CLASSES.index(name):
            thr -= CLASS_HYST
        if util >= thr:
            cls = name
    if gpu_busy and CLASSES.index(cls) < CLASSES.index("medium"):
        cls = "medium"
    if boost_proc and util >= CLASS_UP["medium"] - CLASS_HYST:
        cls = "heavy"
    return cls


def _in_window(now, rule):
    days = [d.strip()[:3].lower() for d in str(rule.get("days", "")).split(",") if d.strip()]
    try:
        f = dt.time.fromisoformat(rule["from"])
        t = dt.time.fromisoformat(rule["to"])
    except (KeyError, TypeError, ValueError):
        return False
    cur = now.time()
    today = now.strftime("%a").lower()
    if f <= t:
        return (not days or today in days) and f <= cur < t
    if cur >= f:  # window crosses midnight: it belongs to the day it started on
        return not days or today in days
    if cur < t:
        yday = (now - dt.timedelta(days=1)).strftime("%a").lower()
        return not days or yday in days
    return False


def active_schedule(now, cfg):
    for rule in cfg.get("schedules", []):
        if rule.get("enabled") and _in_window(now, rule):
            return rule
    return None


def model_bias(model, power, cls):
    """Manual-override feedback plus the tuner's learned tier offset, clamped to [-2, +1]."""
    score = (model or {}).get("feedback", {}).get(f"{power}|{cls}", 0)
    offset = (model or {}).get("params", {}).get("tier_offset", {}).get(f"{power}|{cls}", 0)
    return max(-2, min(1, int(score / 2) + int(offset)))


def predict_temp(model, power, profile, cls):
    """Learned steady acpitz (p90) for this cell plus a penalty per guard trip; None = unknown."""
    cell = (model or {}).get("cells", {}).get(f"{power}|{profile}|{cls}")
    if not cell or cell.get("n", 0) < MIN_CELL_N:
        return None
    return cell["temp_p90"] + 2.0 * min(cell.get("trips", 0), 3)


def adaptive_target(ctx, cfg, model, cls, schedule):
    """Profile the adaptive layer wants (before dwell). Returns (profile, why)."""
    power = "ac" if ctx["ac"] else "bat"
    base = cfg["class_map"][power].get(cls, "zenbook-eco")
    t = tier(base) if tier(base) is not None else 1
    why = [f"{power}/{cls}->{base}"]
    bias = model_bias(model, power, cls)
    if bias:
        t += bias
        why.append(f"learned bias {bias:+d}")
    hi = tier("zenbook-balanced")
    if cfg["allow_performance"] and ctx["ac"]:
        hi = tier(RISKY)
    if not ctx["ac"]:
        hi = tier("zenbook-balanced-battery")
        if ctx.get("battery_pct") is not None and ctx["battery_pct"] <= cfg["battery_low_pct"]:
            hi = tier("zenbook-eco")
            why.append("battery low")
    lo = 0
    if schedule:
        if schedule.get("max_profile") in TIERS:
            hi = min(hi, tier(schedule["max_profile"]))
        if schedule.get("min_profile") in TIERS:
            lo = min(hi, tier(schedule["min_profile"]))
        why.append(f"schedule {schedule.get('name')}")
    t = max(lo, min(hi, t))
    target = cfg["temp_target_c"]
    while t > lo:  # learned thermal model: step down while the prediction exceeds the target
        pred = predict_temp(model, power, TIERS[t], cls)
        if pred is None or pred <= target:
            break
        why.append(f"{TIERS[t]} predicted {pred:.0f}C>{target:.0f}C")
        t -= 1
    # exploration: try one tier up into a cell the model has not learned yet (cool, power-starved, on AC)
    if ctx.get("explore") and t < hi and predict_temp(model, power, TIERS[t + 1], cls) is None:
        t += 1
        why.append(f"explore: {TIERS[t]}")
    # live headroom: at/over target and not cooling -> never above one tier below the current one
    cur_t = tier(ctx.get("profile"))
    temp, slope = ctx.get("temp_c"), ctx.get("slope_c_per_10s", 0.0)
    if temp is not None and cur_t is not None and temp >= target:
        if slope >= 0 and t >= cur_t:
            t = max(lo, cur_t - 1)
            why.append(f"live {temp:.0f}C>={target:.0f}C")
        elif t > cur_t:  # never step up while hot, even if briefly cooling (guard fires once per episode)
            t = cur_t
            why.append(f"hold: {temp:.0f}C>={target:.0f}C")
    return TIERS[t], "; ".join(why)


def fan_decide(ctx, cfg, mem, schedule, guard_hot_c):
    """EC auto <-> full boost with hysteresis, minimum hold and slope pre-boost.

    Returns (fan, why); fan is 'auto' | 'full' | 'manual' (user changed it) | None (no change).
    """
    f = cfg["fan"]
    now, temp, mode = ctx["now"], ctx.get("temp_c"), ctx.get("fan_mode")
    if not f["enabled"] or temp is None or mode not in ("auto", "full"):
        return None, "fan control off"
    if mem.get("fan_set") and mode != mem["fan_set"]:
        return "manual", f"fan changed by hand to {mode}"
    if now < mem.get("fan_manual_until", 0):
        return None, "fan manual hold"
    quiet = schedule is not None and schedule.get("fan_boost") is False
    on_c = guard_hot_c - 1 if quiet else f["on_c"]  # safety boost still fires in quiet hours
    if mode == "full":
        if not mem.get("fan_set"):
            return None, "fan full (not ours)"
        held = now - mem.get("fan_since", 0)
        if temp <= f["off_c"] and held >= f["min_hold_s"]:
            return "auto", f"{temp:.0f}C<={f['off_c']:.0f}C after {held:.0f}s"
        return None, "boost holding"
    slope = ctx.get("slope_c_per_10s", 0.0)
    if temp >= on_c:
        return "full", f"{temp:.0f}C>={on_c:.0f}C" + (" (quiet schedule)" if quiet else "")
    if not quiet and temp >= f["slope_min_c"] and slope >= f["slope_c_per_10s"]:
        return "full", f"pre-boost: +{slope:.1f}C/10s at {temp:.0f}C"
    return None, "fan auto"


def _commit(act, m, cfg, now):
    if act["profile"]:
        m["last_switch"] = now
        if cfg["mode"] == "live":
            m["applied"] = act["profile"]
            m["pending"] = (act["profile"], now)
        else:
            m["virtual"] = act["profile"]
    return act


def decide(ctx, cfg, model, mem):
    """One control tick. ctx: sensor snapshot; mem: daemon memory (not mutated).

    Returns (action, new_mem). action keys: profile (str|None), fan ('auto'|'full'|None),
    layer, reason, fan_reason, cls, feedback ((key, delta)|None).
    """
    m = dict(mem)
    now = ctx["now"]
    guard_hot = ctx.get("guard_hot_c", 82.0)
    temp = ctx.get("temp_c")
    if ctx.get("guard_engaged") or (temp is not None and temp >= guard_hot):
        m["guard_seen"] = now
    guard_recent = now - m.get("guard_seen", -1e9) <= GUARD_GRACE_S
    act = {"profile": None, "fan": None, "layer": "", "reason": "", "fan_reason": "",
           "cls": None, "feedback": None}
    if cfg["mode"] == "off":
        act.update(layer="off", reason="auto mode off")
        return act, m

    schedule = active_schedule(ctx["dt"], cfg)
    if cfg["mode"] == "shadow" and m.get("vfan"):  # shadow: judge the fan we would have set
        ctx = dict(ctx, fan_mode=m["vfan"])
    fan, fan_why = fan_decide(ctx, cfg, m, schedule, guard_hot)
    if fan == "manual" and guard_recent:  # the guard set the fan: adopt it, release it with hysteresis later
        m["fan_set"], m["fan_since"] = ctx.get("fan_mode"), now
        fan, fan_why = None, f"{fan_why} by the guard: adopted"
    elif fan == "manual":
        m["fan_manual_until"] = now + cfg["manual_hold_min"] * 60
        m["fan_set"] = None
        fan = None
    elif fan == "auto" and ctx.get("guard_engaged"):
        fan, fan_why = None, "guard engaged: boost kept"
    elif fan:
        m["fan_set"], m["fan_since"] = fan, now
        if cfg["mode"] == "shadow":
            m["vfan"] = fan
    act["fan"], act["fan_reason"] = fan, fan_why

    cls = classify(ctx.get("util", 0.0), m.get("cls"), ctx.get("gpu_busy", False), ctx.get("boost_proc", False))
    m["cls"] = act["cls"] = cls
    real = ctx.get("profile")
    if real is None:  # tuned-adm failed this tick: no decision, no false manual detection
        act.update(layer="unknown", reason="active profile unreadable")
        return act, m

    if ctx.get("guard_engaged") or ctx.get("battery_guard"):
        layer = "guard" if ctx.get("guard_engaged") else "battery"
        if now - m.get("manual_since", -1e9) <= GUARD_GRACE_S:  # that "manual" change was the guard's drop
            m.pop("manual_until", None)
        m.update(seen_real=real, applied=None, virtual=None, post_guard=True)
        act.update(layer=layer, reason="thermal guard engaged; hands off" if layer == "guard"
                   else "battery guard holds power-saver; hands off")
        return act, m

    # manual: the real profile changed since last tick and it was not our own write
    # (the first tick after a guard released is its restore, not the user)
    post_guard = m.pop("post_guard", False)
    if post_guard:
        m["last_switch"] = now
    elif m.get("seen_real") and real != m["seen_real"] and real != m.get("applied"):
        pend = m.get("pending")
        if pend and real == pend[0] and now - pend[1] <= OWN_GRACE_S:
            m["applied"] = real  # our own slow switch landed after the call gave up
        elif guard_recent:
            m["applied"], m["last_switch"] = None, now  # the guard moved it, not Keno
        else:
            m = _manual(m, ctx, cfg, cls, real, now, act)
    m["seen_real"] = real
    if now < m.get("manual_until", 0):
        left = int((m["manual_until"] - now) / 60) + 1
        act.update(layer="manual", reason=f"manual {real}, hold {left} min")
        return act, m

    eff = m.get("virtual") if cfg["mode"] == "shadow" and m.get("virtual") else real
    explore_on = now < m.get("explore_until", 0)
    explore_new = (not explore_on and now - m.get("last_explore", -1e9) >= EXPLORE_EVERY_S
                   and ctx["ac"] and ctx.get("starved") and ctx.get("slope_c_per_10s", 0.0) <= 0
                   and temp is not None and temp <= cfg["temp_target_c"] - EXPLORE_MARGIN_C)
    want, why = adaptive_target(dict(ctx, profile=eff, explore=explore_on or explore_new), cfg, model, cls, schedule)
    if explore_new and "explore:" in why and want != eff:
        m["last_explore"], m["explore_until"] = now, now + EXPLORE_FOR_S
    return _step(act, m, ctx, cfg, schedule, eff, want, why, guard_hot)


def _manual(m, ctx, cfg, cls, real, now, act):
    """Keno changed the profile: hold it, and score feedback if it overrode a recent auto switch."""
    m = dict(m, manual_until=now + cfg["manual_hold_min"] * 60, manual_since=now)
    auto_t, real_t = tier(m.get("applied")), tier(real)
    recent = now - m.get("last_switch", -1e9) <= FEEDBACK_WINDOW_S
    if recent and auto_t is not None and real_t is not None and real_t != auto_t:
        power = "ac" if ctx["ac"] else "bat"
        act["feedback"] = (f"{power}|{cls}", 1 if real_t > auto_t else -1)
    m["virtual"] = m["applied"] = None
    return m


def _step(act, m, ctx, cfg, schedule, eff, want, why, guard_hot):
    """Dwell and guard-zone checks, then commit the switch."""
    now = ctx["now"]
    act["layer"] = "schedule" if schedule else "adaptive"
    cur_t, want_t = tier(eff), tier(want)
    if want == eff:
        act["reason"] = why
        return act, m
    if cur_t is not None:
        dwell = cfg["dwell_up_s"] if want_t > cur_t else cfg["dwell_down_s"]
        since = now - m.get("last_switch", 0)
        if since < dwell:
            act["reason"] = f"{why}; dwell {int(dwell - since)}s"
            return act, m
    temp = ctx.get("temp_c")
    if temp is not None and temp >= guard_hot - NO_WRITE_MARGIN_C:  # the guard owns this zone
        act["reason"] = f"{why}; {temp:.0f}C near guard {guard_hot:.0f}C: no write"
        return act, m
    act.update(profile=want, reason=why)
    return _commit(act, m, cfg, now), m


def feedback_apply(model, key, delta):
    """Return a new model with one user-override event folded in (clamped)."""
    out = copy.deepcopy(model or {})
    fb = out.setdefault("feedback", {})
    fb[key] = max(-FEEDBACK_MAX, min(FEEDBACK_MAX, fb.get(key, 0) + delta))
    return out
