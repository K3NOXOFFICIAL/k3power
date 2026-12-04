"""zenpower learner -- thermal/battery model per (power, profile, workload class).

Offline: fit() reads /var/log/zenbook-telemetry/*.csv.gz (1 Hz rows, see zenbook-telemetry).
  * The telemetry 'profile' column holds PPD names (balanced/power-saver), so rows are mapped to
    zenbook-* tuned profiles by their live PL1 watts + EC platform policy instead.
  * Only "settled" rows count: the same PL1 for >= SETTLE_S seconds (no ramp transients).
  * Workload class uses the same classify() as the daemon on a 30 s mean of util_pct.
  * The last gzip member of today's file is still open and may be truncated: reading stops
    cleanly at the damage, everything before it is kept.
Online: update() folds one per-minute daemon sample into a cell (EWMA); trip() records a thermal
guard engagement against the cell that caused it (each trip adds +2 C to its prediction, max 3).
Every value only ever makes the policy MORE conservative than the hard clamps in policy.sanitize().
"""
import collections
import copy
import csv
import glob
import io
import json
import os
import time
import zlib

import policy

TELEMETRY = "/var/log/zenbook-telemetry"
MODEL = os.path.expanduser("~/.local/state/zenpower/model.json")
SETTLE_S = 120
UTIL_WIN = 30
ALPHA = 0.02                 # online EWMA weight per one-minute sample
TRIP_DECAY_N = 240           # clean online samples (4 h) that forgive one guard trip
# (PL1 W, EC platform_profile) -> tuned profile; PL1 15 W was the pre-2026-11-30 balanced (not current)
PL_MAP = {(7, "quiet"): "zenbook-powersave", (9, "quiet"): "zenbook-eco", (10, "balanced"): "zenbook-cool",
          (12, "quiet"): "zenbook-balanced-battery", (12, "balanced"): "zenbook-balanced",
          (21, "performance"): "zenbook-performance"}


def empty():
    return {"version": 1, "cells": {}, "feedback": {}}


def profile_of(pl1_w, platform):
    try:
        return PL_MAP.get((int(round(float(pl1_w))), platform))
    except (TypeError, ValueError):
        return None


GZ_MAGIC = b"\x1f\x8b\x08"
CHUNK = 1 << 16
PLAUSIBLE = {"fan_rpm": 12000, "pkg_w": 60, "bat_w": 80}  # RAPL wraps produce 1000+ W glitches


def _members(raw):
    """Decompress every gzip member; a damaged member (power cut mid-write) is skipped, not fatal."""
    pos = raw.find(GZ_MAGIC)
    while pos != -1:
        d, out, i = zlib.decompressobj(wbits=31), [], pos
        try:  # chunked, so a member damaged at its end still yields everything before the damage
            while i < len(raw) and not d.eof:
                out.append(d.decompress(raw[i:i + CHUNK]))
                i += CHUNK
        except zlib.error:
            pass
        ok = d.eof
        yield b"".join(out)
        nxt = min(i, len(raw)) - len(d.unused_data) if ok else pos + 1
        pos = raw.find(GZ_MAGIC, max(nxt, pos + 1))


def _lines(path):
    """Yield text lines of a multi-member gzip file, resuming after damaged members."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return
    tail = ""
    for data in _members(raw):
        text = tail + data.decode("utf-8", "replace")
        parts = text.split("\n")
        tail = parts.pop()
        yield from (p + "\n" for p in parts)
    if tail:
        yield tail


def _rows(path):
    reader = csv.reader(_lines(path))
    header = next(reader, None)
    if not header:
        return
    idx = {k: i for i, k in enumerate(header)}
    need = ("ts", "ac", "platform", "pl1_w", "z_acpitz", "util_pct")
    if any(k not in idx for k in need):
        return
    for r in reader:
        if len(r) != len(header):
            continue  # torn line at the truncation point
        yield {k: r[i] for k, i in idx.items()}


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _pct(counter, q):
    total = sum(counter.values())
    acc = 0
    for k in sorted(counter):
        acc += counter[k]
        if acc >= q * total:
            return float(k)
    return float(max(counter))


def fit(paths=None):
    """Fit cells from telemetry files. Returns (model, stats)."""
    paths = sorted(paths if paths is not None else glob.glob(f"{TELEMETRY}/*.csv.gz"))
    temps = collections.defaultdict(collections.Counter)
    sums = collections.defaultdict(collections.Counter)
    stats = {"files": 0, "rows": 0, "used": 0, "first": None, "last": None}
    for path in paths:
        stats["files"] += 1
        prev_prof, since, cls = None, 0, None
        util_q = collections.deque(maxlen=UTIL_WIN)
        for r in _rows(path):
            stats["rows"] += 1
            stats["first"] = stats["first"] or r["ts"]
            stats["last"] = r["ts"]
            prof = profile_of(r["pl1_w"], r["platform"])
            temp, util = _f(r["z_acpitz"]), _f(r["util_pct"])
            if util is not None:
                util_q.append(util)
            since = since + 1 if prof == prev_prof else 0
            prev_prof = prof
            if prof is None or temp is None or not util_q or since < SETTLE_S:
                continue
            cls = policy.classify(sum(util_q) / len(util_q), cls)
            key = f"{'ac' if r['ac'] == '1' else 'bat'}|{prof}|{cls}"
            temps[key][int(round(temp))] += 1
            s = sums[key]
            s["n"] += 1
            for col, name in (("fan_rpm", "fan"), ("pkg_w", "pkg"), ("bat_w", "bat")):
                v = _f(r.get(col))
                if v is not None and 0 <= v <= PLAUSIBLE[col]:
                    s[name] += v
                    s[name + "_n"] += 1
            stats["used"] += 1
    cells = {}
    for key, c in temps.items():
        s = sums[key]
        cells[key] = {"n": s["n"], "temp_p50": _pct(c, 0.5), "temp_p90": _pct(c, 0.9),
                      "temp_max": float(max(c)),
                      "fan_avg": round(s["fan"] / s["fan_n"]) if s["fan_n"] else None,
                      "pkg_w": round(s["pkg"] / s["pkg_n"], 2) if s["pkg_n"] else None,
                      "bat_w": round(s["bat"] / s["bat_n"], 2) if s["bat_n"] else None,
                      "trips": 0, "clean": 0, "src": "telemetry"}
    model = dict(empty(), fitted=time.strftime("%Y-%m-%d %H:%M:%S"), cells=cells)
    return model, stats


def merge_fit(old, fitted):
    """New offline fit replaces cell temperatures but keeps learned trips and user feedback."""
    out = copy.deepcopy(fitted)
    for key, cell in (old or {}).get("cells", {}).items():
        if key in out["cells"]:
            out["cells"][key]["trips"] = cell.get("trips", 0)
            out["cells"][key]["clean"] = cell.get("clean", 0)
        else:
            out["cells"][key] = copy.deepcopy(cell)
    out["feedback"] = copy.deepcopy((old or {}).get("feedback", {}))
    return out


def update(model, key, temp_max, fan=None, pkg_w=None, bat_w=None):
    """Fold one per-minute sample (max acpitz of the minute) into a cell. Returns a new model."""
    out = copy.deepcopy(model or empty())
    cell = out.setdefault("cells", {}).get(key)
    if cell is None:
        cell = {"n": 0, "temp_p50": temp_max, "temp_p90": temp_max, "temp_max": temp_max,
                "fan_avg": fan, "pkg_w": pkg_w, "bat_w": bat_w, "trips": 0, "clean": 0, "src": "online"}
    else:
        cell = dict(cell)
        # learn faster while the cell is young, then settle to ALPHA
        a = max(ALPHA, 60.0 / (cell["n"] + 60)) if cell["n"] < policy.MIN_CELL_N else ALPHA
        cell["temp_p90"] = (1 - a) * cell["temp_p90"] + a * temp_max
        cell["temp_max"] = max(cell.get("temp_max") or temp_max, temp_max)
        for name, v in (("fan_avg", fan), ("pkg_w", pkg_w), ("bat_w", bat_w)):
            if v is not None:
                cell[name] = v if cell.get(name) is None else round((1 - a) * cell[name] + a * v, 2)
    cell["n"] += 60  # one sample = one minute of 1 Hz rows, the same unit as the offline fit
    cell["clean"] = cell.get("clean", 0) + 1
    if cell.get("trips") and cell["clean"] >= TRIP_DECAY_N:
        cell["trips"], cell["clean"] = cell["trips"] - 1, 0
    out["cells"][key] = cell
    return out


def trip(model, key):
    """The thermal guard engaged while this cell was active: make its prediction hotter."""
    out = copy.deepcopy(model or empty())
    cell = dict(out.setdefault("cells", {}).get(key) or {"n": 0, "temp_p90": 0.0, "src": "online"})
    cell["trips"], cell["clean"] = min(cell.get("trips", 0) + 1, 5), 0
    out["cells"][key] = cell
    return out


def load(path=MODEL):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return empty()


def save(model, path=MODEL):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(model, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def table(model):
    """Human-readable model table (one line per cell)."""
    buf = io.StringIO()
    buf.write(f"{'cell':40} {'min':>6} {'p50':>5} {'p90':>5} {'max':>5} {'fan':>5} {'pkgW':>5} {'batW':>5} trips\n")
    for key in sorted(model.get("cells", {})):
        c = model["cells"][key]
        buf.write(f"{key:40} {c.get('n', 0) // 60:>6} {c.get('temp_p50') or 0:>5.1f} {c.get('temp_p90') or 0:>5.1f}"
                  f" {c.get('temp_max') or 0:>5.1f} {c.get('fan_avg') or 0:>5} {c.get('pkg_w') or 0:>5}"
                  f" {c.get('bat_w') or 0:>5} {c.get('trips', 0)}\n")
    for key, v in sorted(model.get("feedback", {}).items()):
        buf.write(f"feedback {key}: {v:+d} -> bias {policy.model_bias(model, *key.split('|'))}\n")
    return buf.getvalue()
