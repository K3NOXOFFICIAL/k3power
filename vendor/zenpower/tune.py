"""zenpower self-tuner -- learns its own targets from what happens (pure functions, no I/O).

Learned values live in model["params"] (only the daemon writes model.json). effective() lays them
over the user's config, then policy.sanitize() and bound() clamp them: learning can move a target
up or down, but only inside fixed limits that stay below the thermal guard. When Keno changes a
tuned setting, reseed() takes his value as the new starting point.

Only ticks where the adaptive layer owns the actuators teach anything (no manual hold, guard,
battery guard or schedule window), and the tuner reads a 3-tick median temperature, so a single
EC spike cannot move a target.

Rules (each change is returned as a "tune" event for decisions.jsonl):
  1 temp target  -2 C on a guard trip or a near-guard peak; +0.25 C per clean loaded hour near target
  2 fan boost    earlier after a hot boost; quieter after 5 clean boosts; wider hysteresis when it
                 flaps; sooner release when a boost idles far below off_c
  3 tier offset  power-starved with predicted headroom votes up; predicted too hot or a trip votes
                 down; 3 votes move the per (power|class) offset by one tier
  4 PL1 trim     (only with RAPL write access) +0.5 W/min while starved with headroom,
                 -1 W/min above the target; the final PL1 is clamped by pl1_target()
  5 dwell        longer when it switches more than 6x/h, shorter after a quiet hour
  6 recovery     each calm owned hour (no danger) moves every value 10 % back toward its seed and,
                 every 3 calm hours, each tier offset one step toward 0 -- danger pushes, calm pulls
                 back, so the values settle instead of ratcheting to their floors
"""
import copy

import policy

TUNABLE = (("temp_target_c",), ("fan", "on_c"), ("fan", "off_c"), ("fan", "slope_c_per_10s"),
           ("fan", "slope_min_c"), ("fan", "min_hold_s"), ("dwell_up_s",))
DANGER_COOLDOWN_S = 300
VOTE_COOLDOWN_S = 600
VOTES_TO_MOVE = 3
OFFSET_MIN, OFFSET_MAX = -2, 1
LOADED_WINDOW_S = 3600
DWELL_WINDOW_S = 3600
SWITCHES_TOO_MANY = 6
CLEAN_BOOSTS = 5
LONG_BOOST_S = 600
TRIM_EVERY_S = 60
CALM_WINDOW_S = 3600
RELAX = 0.1
OFFSET_RELAX_HOURS = 3
TRIM_MIN, TRIM_MAX = -5.0, 5.0
PL1_MIN = 7.0
PL1_MAX = {"ac": 15.0, "bat": 12.0}
PL1_MAX_PERF = 21.0
PL2_ABOVE_PL1 = 3.0


def _clamp(v, lo, hi):
    return min(hi, max(lo, v))  # hi wins: the guard-side limit is the safety one


def _get(d, path):
    for k in path:
        d = d[k]
    return d


def _set(d, path, v):
    for k in path[:-1]:
        d = d.setdefault(k, {})
    d[path[-1]] = v


def bound(cfg, guard_hot):
    """Tuner limits (tighter than sanitize) and the ordering invariant:
    off_c + 4 <= on_c <= guard_hot - 4 and target <= min(on_c + 1, guard_hot - 5): throttle first, fan second."""
    c = copy.deepcopy(cfg)
    f = c["fan"]
    f["on_c"] = _clamp(float(f["on_c"]), 70.0, guard_hot - 4)
    f["off_c"] = _clamp(float(f["off_c"]), 55.0, f["on_c"] - 4)
    f["slope_c_per_10s"] = _clamp(float(f["slope_c_per_10s"]), 1.5, 5.0)
    f["slope_min_c"] = _clamp(float(f["slope_min_c"]), 60.0, f["on_c"])
    f["min_hold_s"] = int(_clamp(int(f["min_hold_s"]), 30, 180))
    c["temp_target_c"] = _clamp(float(c["temp_target_c"]), 70.0, min(guard_hot - 5, f["on_c"] + 1))
    c["dwell_up_s"] = int(_clamp(int(c["dwell_up_s"]), 30, 300))
    return c


def effective(user_raw, params, guard_hot):
    """Config the controller runs with: user config, learned values on top, then every clamp."""
    base = policy.sanitize(user_raw, guard_hot)
    if not base.get("learn", True) or not params or not params.get("values"):
        return base
    over = {}
    for path in TUNABLE:
        v = params["values"].get(".".join(path))
        if v is not None:
            _set(over, path, v)
    return bound(policy.sanitize(policy.merge(user_raw, over), guard_hot), guard_hot)


def reseed(params, user_cfg):
    """Seed learned values from the sanitized user config; a key Keno changed restarts from his value.

    Returns (new params, events)."""
    p = copy.deepcopy(params or {})
    vals, seed, ev = p.setdefault("values", {}), p.setdefault("seed", {}), []
    for path in TUNABLE:
        k, u = ".".join(path), _get(user_cfg, path)
        if seed.get(k) != u:
            if k in seed:
                ev.append(_event(k, vals.get(k), u, "setting changed by hand: new seed"))
            seed[k], vals[k] = u, u
        vals.setdefault(k, u)
    return p, ev


def pl1_target(tier_pl1, trim, power, allow_perf):
    """Final PL1 watts for a tier plus the learned trim, in 0.5 W steps, inside fixed bounds."""
    hi = PL1_MAX_PERF if allow_perf and power == "ac" else PL1_MAX[power]
    return _clamp(round((tier_pl1 + trim) * 2) / 2, PL1_MIN, hi)


def _event(k, old, new, why):
    return {"event": "tune", "param": k, "old": old, "new": new, "why": why}


def _nudge(vals, why, k, delta, reason):
    vals[k] = vals[k] + delta
    why.setdefault(k, reason)


def _vote(p, key, d, now, ev, reason):
    vt = p["st"].setdefault("vote_t", {})
    vt[key] = now
    votes = p.setdefault("votes", {})
    votes[key] = votes.get(key, 0) + d
    if abs(votes[key]) < VOTES_TO_MOVE:
        return
    offs = p.setdefault("tier_offset", {})
    old = offs.get(key, 0)
    offs[key] = int(_clamp(old + (1 if votes[key] > 0 else -1), OFFSET_MIN, OFFSET_MAX))
    votes[key] = 0
    if offs[key] != old:
        ev.append(_event(f"tier_offset.{key}", old, offs[key], reason))


def _end_boost(p, ep, now, cfg, hot, vals, why):
    st, f = p["st"], cfg["fan"]
    dur, gap = now - ep["start"], ep["start"] - st.get("boost_end", -1e9)
    st["boost_end"] = now
    if ep["peak"] >= hot - 3:
        st["clean_boosts"] = 0
        r = f"boost peaked {ep['peak']:.0f}C near guard {hot:.0f}C: boost earlier"
        _nudge(vals, why, "fan.on_c", -1.0, r)
        _nudge(vals, why, "fan.slope_min_c", -1.0, r)
        _nudge(vals, why, "fan.slope_c_per_10s", -0.25, r)
    elif ep["peak"] <= f["on_c"] + 3:
        st["clean_boosts"] = st.get("clean_boosts", 0) + 1
        if st["clean_boosts"] >= CLEAN_BOOSTS:
            st["clean_boosts"] = 0
            _nudge(vals, why, "fan.on_c", 0.25, f"{CLEAN_BOOSTS} clean boosts: start later (quieter)")
    if gap < 2 * f["min_hold_s"]:
        r = f"boost flapping (gap {gap:.0f}s)"
        _nudge(vals, why, "fan.off_c", -0.5, r)
        _nudge(vals, why, "fan.min_hold_s", 15, r)
    if dur > LONG_BOOST_S and ep["n"] and ep["cold"] >= 0.5 * ep["n"]:
        _nudge(vals, why, "fan.off_c", 0.5, f"{dur / 60:.0f} min boost mostly far below off: release sooner")


def step(params, obs, cfg):
    """Fold one daemon tick into the learned params. Returns (new params, events).

    obs: now, dt_s, owned, temp_f (3-tick median), cls, power ('ac'|'bat'), guard_hot,
    guard_trip (edge), fan_full_ours, starved, pred_cur, pred_next, switched, pl_ok, pl1_writable.
    cfg: the effective config of this tick (current learned values, already bounded)."""
    p = copy.deepcopy(params)
    st, vals = p.setdefault("st", {}), p["values"]
    before, why, ev = dict(vals), {}, []
    now, hot, tf = obs["now"], obs["guard_hot"], obs.get("temp_f")
    key = f"{obs['power']}|{obs['cls']}"
    target = cfg["temp_target_c"]
    owned = obs["owned"]

    # 1 + danger: guard trip or a filtered near-guard peak while we own the actuators
    danger = obs.get("guard_trip") or (owned and tf is not None and tf >= hot - 2)
    if danger and now - st.get("danger_t", -1e9) >= DANGER_COOLDOWN_S:
        st["danger_t"] = now
        r = "guard trip" if obs.get("guard_trip") else f"{tf:.0f}C within 2C of guard {hot:.0f}C"
        _nudge(vals, why, "temp_target_c", -2.0, r)
        _vote(p, key, -1, now, ev, r)
        if obs.get("pl1_writable"):
            tr = p.setdefault("pl1_trim", {})
            tr[key] = _clamp(tr.get(key, 0.0) - 2.0, TRIM_MIN, TRIM_MAX)
        st.pop("loaded", None)
        st["calm_s"] = 0.0

    # 6 recovery toward the seed after calm owned hours
    if owned and not danger:
        st["calm_s"] = st.get("calm_s", 0.0) + obs["dt_s"]
        if st["calm_s"] >= CALM_WINDOW_S:
            st["calm_s"] = 0.0
            for k, seed_v in p.get("seed", {}).items():
                if k in vals and vals[k] != seed_v:
                    _nudge(vals, why, k, RELAX * (seed_v - vals[k]), "calm hour: relax toward seed")
            st["calm_h"] = st.get("calm_h", 0) + 1
            if st["calm_h"] >= OFFSET_RELAX_HOURS:
                st["calm_h"] = 0
                for key2, off in list(p.get("tier_offset", {}).items()):
                    if off:
                        p["tier_offset"][key2] = off - (1 if off > 0 else -1)
                        ev.append(_event(f"tier_offset.{key2}", off, p["tier_offset"][key2], "calm hours: relax"))

    # 2 fan boost episodes (only boosts we started while owning the fan)
    if owned and obs.get("fan_full_ours"):
        ep = st.get("boost") or {"start": now, "peak": 0.0, "cold": 0, "n": 0}
        ep["peak"] = max(ep["peak"], tf if tf is not None else 0.0)
        ep["n"] += 1
        ep["cold"] += 1 if tf is not None and tf <= cfg["fan"]["off_c"] - 6 else 0
        st["boost"] = ep
    elif st.get("boost"):
        ep = st.pop("boost")
        if owned:
            _end_boost(p, ep, now, cfg, hot, vals, why)

    # 1 up: a clean loaded hour spent near the target raises it a little
    if owned and obs["cls"] in ("medium", "heavy") and tf is not None and obs.get("pl_ok", True):
        lh = st.setdefault("loaded", {"s": 0.0, "max": 0.0})
        lh["s"] += obs["dt_s"]
        lh["max"] = max(lh["max"], tf)
        if lh["s"] >= LOADED_WINDOW_S:
            if target - 3 <= lh["max"] <= hot - 5:
                _nudge(vals, why, "temp_target_c", 0.25, f"clean loaded hour, peak {lh['max']:.0f}C")
            st.pop("loaded")

    # 3 tier offset votes
    if owned and now - st.get("vote_t", {}).get(key, -1e9) >= VOTE_COOLDOWN_S:
        pc, pn = obs.get("pred_cur"), obs.get("pred_next")
        if pc is not None and pc > target:
            _vote(p, key, -1, now, ev, f"predicted {pc:.0f}C > target {target:.0f}C")
        elif obs.get("starved") and pn is not None and pn <= target - 3:
            _vote(p, key, 1, now, ev, f"power-starved, next tier predicted {pn:.0f}C")

    # 4 PL1 trim (needs RAPL write access)
    if owned and obs.get("pl1_writable") and tf is not None and now - st.get("trim_t", -1e9) >= TRIM_EVERY_S:
        st["trim_t"] = now
        tr = p.setdefault("pl1_trim", {})
        old = tr.get(key, 0.0)
        if tf > target:
            tr[key] = _clamp(old - 1.0, TRIM_MIN, TRIM_MAX)
        elif obs.get("starved") and tf <= target - 3:
            tr[key] = _clamp(old + 0.5, TRIM_MIN, TRIM_MAX)

    # 5 dwell from the switch rate
    if obs.get("switched"):
        st["switches"] = st.get("switches", 0) + 1
    st.setdefault("dwell_t", now)
    if now - st["dwell_t"] >= DWELL_WINDOW_S:
        n = st.get("switches", 0)
        if n > SWITCHES_TOO_MANY:
            _nudge(vals, why, "dwell_up_s", 30, f"{n} switches in the last hour")
        elif n <= 1:
            _nudge(vals, why, "dwell_up_s", -15, f"quiet hour ({n} switches)")
        st["dwell_t"], st["switches"] = now, 0

    # clamp the stored values too (bound against the live guard) and report what moved
    full = policy.merge(cfg, {})
    for path in TUNABLE:
        _set(full, path, vals[".".join(path)])
    full = bound(full, hot)
    for path in TUNABLE:
        k = ".".join(path)
        v = _get(full, path)
        vals[k] = round(v, 2) if isinstance(v, float) else v
        if vals[k] != before.get(k):
            ev.append(_event(k, before.get(k), vals[k], why.get(k, "bound")))
    return p, ev


def summary(params):
    """Short dict for status.json / --status."""
    p = params or {}
    return {"values": p.get("values", {}), "seed": p.get("seed", {}),
            "tier_offset": p.get("tier_offset", {}), "votes": p.get("votes", {}),
            "pl1_trim": p.get("pl1_trim", {})}
