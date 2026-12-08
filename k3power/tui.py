"""Curses TUI for the PC backend. Look and keys follow the zenpower TUI.

Rendering (render_lines) and key handling (Ui.key) use no curses calls, so tests run them on plain data.
All hardware actions go through the backend's own apply/restore/verify: the TUI has no write path.
"""

import contextlib
import curses
import signal
import sys
import threading
import time

from . import core, hwmon, profiles
from .backends.pc_nct6798 import ROLE_CHOICES, TARGET_FULL_MAX_C, TARGET_GAP_C, TARGET_QUIET_C

BOGUS_C = 120  # unconnected AUXTIN inputs read 127 C
BAR_FULL, BAR_EMPTY = "█", "░"
TEMP_WARN_C, TEMP_HOT_C = 80, 88  # same colour thresholds as zenpower
REFRESH_S = 1.0  # also the thermal-guard period for manual fans
HELP = ("j/k move  Enter/y apply  v verify  o on/off  m manual  +/- duty  0 off  d DC/PWM  c curve"
        "  p profile  g group  R fan/pump  r refresh  q quit")
GROUP_LETTERS = "ABCDEFGH"  # names `g` offers for a new group
GROUP_KEYS = {ord(c) for c in "m+=-_op"} | {10, 13, curses.KEY_ENTER, curses.KEY_LEFT, curses.KEY_RIGHT}
FAN_KEYS = {ord(c) for c in "m+=-_0dcopgR"} | {10, 13, curses.KEY_ENTER, curses.KEY_LEFT, curses.KEY_RIGHT}
TARGET_KEYS = {curses.KEY_LEFT, curses.KEY_RIGHT, ord("["), ord("]")}


def bar(v, lo, hi, width):
    if v is None:
        return ""
    n = int(max(0.0, min(1.0, (v - lo) / (hi - lo))) * width)
    return BAR_FULL * n + BAR_EMPTY * (width - n)


def _next_profile(current):
    """None (inherit) -> quiet -> balanced -> performance -> None."""
    options = [None, *profiles.PROFILES]
    return options[(options.index(current) + 1) % len(options)] if current in options else None


def rows(managed=(), locks=(), groups=()):
    return ([("profile", n) for n in profiles.PROFILES] + [("fan", n) for n in managed]
            + [("group", g) for g in groups] + [("target", None)] + [("lock", n) for n in locks] + [("verify", None), ("restore", None)])


class Ui:
    """State and key handling. Actions are queued in `pending`; run_pending() executes them."""

    def __init__(self, backend):
        self.backend, self.sel, self.msg = backend, 0, "ready"
        self.confirm = None  # (kind, arg) waiting for y/Enter
        self.pending = None  # (kind, arg) to run
        self.log, self.st, self.busy, self.sensors = [], {}, False, []
        self.curve = None  # curve editor: {'n', 'i', 'pts'}
        self.target = {"quiet": 60, "full": 70}  # temp target, applied through backend.target on confirm

    def refresh(self):
        try:
            self.st = self.backend.status()
            self.sensors = self._read_sensors()
            forced = getattr(self.backend, "guard", lambda: [])()
            if forced:
                self.msg = f"OVERRIDE  thermal guard raised fans {forced}"
        except (OSError, ValueError, core.Refused, core.Failed, profiles.InvariantError) as e:
            self.msg = f"FAIL  status: {e}"

    def rows(self):
        managed = [f["n"] for f in self.st.get("fans", []) if _controllable(f)]
        locks = list(self.st.get("unlock", {}))
        return rows(managed, locks, sorted(self.st.get("groups", {})))

    def _fan_key(self, k, n):
        f = next((x for x in self.st.get("fans", []) if x["n"] == n), None)
        if f is None:
            return
        manual = f["enable"] == 1
        k = {10: ord("m"), 13: ord("m"), curses.KEY_ENTER: ord("m"),
             curses.KEY_LEFT: ord("-"), curses.KEY_RIGHT: ord("+"), ord("="): ord("+"), ord("_"): ord("-")}.get(k, k)
        if k == ord("m"):
            if manual:
                self.pending = ("auto", n)
            else:
                self.confirm = ("manual", (n, f["pwm"] or 255))
        elif k in (ord("+"), ord("-")):
            if not manual:
                self.msg = "press m first: this fan is on its hardware curve"
                return
            step = 5 if k == ord("+") else -5
            self.pending = ("pwm", (n, max(0, min(255, (f["pwm"] or 0) + step))))
        elif k == ord("o"):
            if manual and f["pwm"] == 0:
                self.pending = ("auto", n)  # on: back to the hardware curve
            else:
                self.confirm = ("off", n)  # refused with no write when off is not allowed now
        elif k == ord("0"):
            self.confirm = ("manual", (n, 0))
        elif k == ord("R"):  # fan <-> pump (and aux): asks first, saved to pc.json
            cur = "aux" if f.get("aux") else f["role"]
            nxt = ROLE_CHOICES[(ROLE_CHOICES.index(cur) + 1) % len(ROLE_CHOICES)] if cur in ROLE_CHOICES else ROLE_CHOICES[0]
            self.confirm = ("role", (n, nxt, cur))
        elif k == ord("g"):  # none -> each existing group -> a new letter -> none
            groups = self.st.get("groups", {})
            names = sorted(g for g, v in groups.items() if v["headers"] != [n])  # its own solo group is the "new" slot
            free = next((c for c in GROUP_LETTERS if c not in names), None)
            options = [None, *names, *([free] if free else [])]
            cur = f.get("group")
            self.pending = ("group", (n, options[(options.index(cur) + 1) % len(options)] if cur in options else None))
        elif k == ord("p"):
            if f.get("aux") or f["role"] in (None, "ignored"):
                self.msg = f"fan{n} has no curve, so no profile"
            else:
                self.confirm = ("hprofile", (n, _next_profile(f.get("assigned"))))
        elif k in (ord("d"), ord("c")) and f.get("aux"):
            self.msg = f"fan{n} has no curve or mode here: o on/off  m manual  +/- duty"
        elif k == ord("d"):
            self.confirm = ("mode", (n, 0 if f.get("mode") == 1 else 1))
        elif k == ord("c"):
            self.curve = {"n": n, "i": 0, "pts": [[round(t), p] for t, p in f["points"]]}

    def _curve_key(self, k):
        c = self.curve
        pts, i = c["pts"], c["i"]
        if k in (27, ord("q")):
            self.curve, self.msg = None, "curve edit cancelled"
        elif k in (curses.KEY_UP, ord("k")):
            c["i"] = (i - 1) % len(pts)
        elif k in (curses.KEY_DOWN, ord("j")):
            c["i"] = (i + 1) % len(pts)
        elif k == curses.KEY_LEFT:
            pts[i][0] = max(0, pts[i][0] - 1)
        elif k == curses.KEY_RIGHT:
            pts[i][0] = min(125, pts[i][0] + 1)
        elif k in (ord("-"), ord("_")):
            pts[i][1] = max(0, pts[i][1] - 5)
        elif k in (ord("+"), ord("=")):
            pts[i][1] = min(255, pts[i][1] + 5)
        elif k in (10, 13, curses.KEY_ENTER):
            self.confirm = ("curve", (c["n"], [tuple(p) for p in pts]))
        return True

    def _manual_action(self, kind, arg):
        b = self.backend
        if kind == "role":
            b.set_role(arg[0], arg[1], allow_unpump=True)  # the confirm text carried the pump warning
            return f"fan{arg[0]} is now {arg[1]}"
        if kind == "group":
            b.set_group(*arg)
            return f"fan{arg[0]} " + (f"is in group {arg[1]}" if arg[1] else "left its group")
        if kind == "hprofile":
            b.set_profile(*arg)
            self._apply_assigned([arg[0]])
            return f"fan{arg[0]} profile {arg[1] or 'cleared (group or global profile)'}"
        if kind == "gprofile":
            b.set_profile(*arg)
            self._apply_assigned(b.groups.get(arg[0], []))
            return f"group {arg[0]} profile {arg[1] or 'cleared (global profile)'}"
        if kind == "goff":
            b.group_off(arg)
            return f"group {arg} off (duty 0)"
        if kind in ("gmanual", "gpwm"):
            return f"group {arg[0]} manual, duty {b.group_manual(*arg)}"
        if kind == "gauto":
            b.group_auto(arg)
            return f"group {arg} back on its hardware curves"
        if kind == "off":
            b.switch_off(arg)
            return f"fan{arg} off (duty 0)"
        if kind in ("manual", "pwm"):
            return f"fan{arg[0]} manual, duty {b.set_manual(*arg)}"
        if kind == "auto":
            b.set_auto(arg)
            return f"fan{arg} back on its hardware curve"
        if kind == "mode":
            b.set_mode(*arg)
            return f"fan{arg[0]} mode {'PWM (4-pin)' if arg[1] else 'DC (3-pin)'}"
        b.set_curve(*arg)
        return f"fan{arg[0]} curve written"

    def _read_sensors(self):
        """Every temp input of the chip as (index, label, celsius or None). Read-only."""
        b = self.backend
        try:
            labels = hwmon.temp_labels(b.io, b.chip)
            temps = hwmon.read_all_temps(b.io, b.chip)
        except (OSError, ValueError, AttributeError):
            return []
        return sorted((n, label, temps.get(n)) for label, n in labels.items())

    def key(self, k):
        """Handle one key. Returns False when the UI should quit."""
        if self.confirm:
            if k in (ord("y"), 10, 13, curses.KEY_ENTER):
                self.pending, self.confirm = self.confirm, None
                if self.pending[0] == "curve":
                    self.curve = None
            else:
                self.confirm, self.msg = None, "cancelled"
            return True
        if self.curve:
            return self._curve_key(k)
        if k in (ord("q"), ord("Q"), 27):
            return False
        rs = self.rows()
        self.sel = min(self.sel, len(rs) - 1)  # rows can shrink: a group vanishes with its last member
        kind, arg = rs[self.sel]
        if k in (curses.KEY_UP, ord("k")):
            self.sel = (self.sel - 1) % len(rs)
        elif k in (curses.KEY_DOWN, ord("j")):
            self.sel = (self.sel + 1) % len(rs)
        elif k == ord("r"):
            self.refresh()
            self.msg = "refreshed"
        elif k == ord("v"):
            self.pending = ("verify", None)
        elif kind == "fan" and k in FAN_KEYS:
            self._fan_key(k, arg)
        elif kind == "group" and k in GROUP_KEYS:
            self._group_key(k, arg)
        elif kind == "target" and k in TARGET_KEYS:
            self._target_key(k)
        elif kind == "target" and k in (10, 13, curses.KEY_ENTER):
            self.confirm = ("target", (self.target["quiet"], self.target["full"]))
        elif kind == "lock" and k in (10, 13, curses.KEY_ENTER):
            self.msg = "root-only knob: the NEEDS KENO script (k3power root-script) grants group write"
        elif k in (10, 13, curses.KEY_ENTER, curses.KEY_LEFT, curses.KEY_RIGHT):
            if kind == "verify":
                self.pending = ("verify", None)
            else:
                self.confirm = ("apply" if kind == "profile" else "restore", arg)
        return True

    def _group_key(self, k, name):
        """Keys on a group row act on every member except the pump."""
        members = [f for f in self.st.get("fans", []) if f.get("group") == name and f["role"] != "pump"]
        manual = [f for f in members if f["enable"] == 1]
        k = {10: ord("m"), 13: ord("m"), curses.KEY_ENTER: ord("m"), curses.KEY_LEFT: ord("-"),
             curses.KEY_RIGHT: ord("+"), ord("="): ord("+"), ord("_"): ord("-")}.get(k, k)
        if k == ord("o"):
            if len(manual) == len(members) and all(f["pwm"] == 0 for f in manual):
                self.pending = ("gauto", name)  # all off: on = back to the hardware curves
            else:
                self.confirm = ("goff", name)
        elif k == ord("m"):
            if manual:
                self.pending = ("gauto", name)
            else:
                self.confirm = ("gmanual", (name, max((f["pwm"] or 0 for f in members), default=0) or 255))
        elif k in (ord("+"), ord("-")):
            if not manual:
                self.msg = "press m first: this group is on its hardware curves"
                return
            base = max(f["pwm"] or 0 for f in manual) + (5 if k == ord("+") else -5)
            self.pending = ("gpwm", (name, max(0, min(255, base))))
        elif k == ord("p"):
            self.confirm = ("gprofile", (name, _next_profile(self.st["groups"][name].get("profile"))))

    def _apply_assigned(self, headers):
        if self.backend.apply_assigned(headers):
            raise core.Failed("profile not applied")

    def _target_key(self, k):
        t = self.target
        if k == curses.KEY_LEFT:
            t["quiet"] = max(TARGET_QUIET_C[0], t["quiet"] - 5)
        elif k == curses.KEY_RIGHT:
            t["quiet"] = min(TARGET_QUIET_C[1], TARGET_FULL_MAX_C - TARGET_GAP_C, t["quiet"] + 5)
        elif k == ord("["):
            t["full"] = max(t["quiet"] + TARGET_GAP_C, t["full"] - 1)
        else:
            t["full"] = min(TARGET_FULL_MAX_C, t["full"] + 1)
        t["full"] = max(t["full"], t["quiet"] + TARGET_GAP_C)
        self.msg = f"target: quiet below {t['quiet']} C, full at {t['full']} C (Enter applies)"

    def run_pending(self):
        """Run the queued action synchronously through the backend. Never raises."""
        if not self.pending:
            return
        kind, arg = self.pending
        self.pending, self.busy = None, True
        out, old = [], self.backend.out
        self.backend.out = out.append
        try:
            if kind == "apply":
                rc = self.backend.apply(arg)
            elif kind == "restore":
                rc = self.backend.restore()
            elif kind == "verify":
                rc = self.backend.verify()
            elif kind == "target":
                rc = self.backend.target(arg[0], arg[1])
            else:
                rc = 0
                out.append(self._manual_action(kind, arg))
        except (core.Refused, profiles.InvariantError) as e:
            rc, out = 2, [f"REFUSED: {e}"]
        except core.Failed as e:
            rc, out = 1, [f"FAIL: {e}"]
        except OSError as e:
            rc, out = 1, [f"FAIL: {e}"]
        finally:
            self.backend.out = old
        self.log = out
        self.msg = ("OK  " if rc == 0 else "FAIL  ") + (out[-1] if out else kind)
        self.busy = False
        self.refresh()


def _controllable(f):
    """Fans with a row of controls: managed roles, and aux headers (on/off and duty only)."""
    return f["role"] not in (None, "ignored") or bool(f.get("aux"))


def _fan_line(f):
    rpm = f"{f['rpm']:5d} rpm" if f["tach"] and f["rpm"] is not None else "  no tach"
    pwm = f["pwm"]
    pct = f" ({round(pwm * 100 / 255):3d}%)" if pwm is not None else ""
    off = (" OFF" + ("" if f["tach"] else " (unconfirmed: no rpm)")) if f["enable"] == 1 and pwm == 0 else ""
    curve = "no curve: on/off and duty only" if f.get("aux") else " ".join(f"{t:g}:{p}" for t, p in f["points"])
    role = "aux" if f.get("aux") else str(f["role"] or "-")
    tags = (f" grp {f['group']}" if f.get("group") else "") + (f" prof {f['assigned']}" if f.get("assigned") else "")
    return (f"  fan{f['n']} {role:8} {rpm}  pwm {pwm}{pct}{off}  en {f['enable']} {'PWM' if f.get('mode') == 1 else 'DC'}"
            f"  src {f['source_label']}{tags}  | {curve}")


def render_lines(ui, width=100):
    """Body lines as (text, style, value). style: rev, bold, dim, sel, temp, plain."""
    st, out = ui.st, []
    if not st:
        return [(" K3POWER  loading...", "rev", None)]
    prof = st.get("profile") or ("stock" if not st.get("managed") else "?")
    out.append((f" K3POWER  {st['host']}  {st['backend']}  profile {prof} ", "rev", None))
    out.append(("", "plain", None))
    t = st["temps"]
    src = t["source"]
    if src["c"] is not None:
        out.append((f"TEMP  {src['label']} {src['c']:5.1f}C {bar(src['c'], 30, 100, 20)}", "temp", src["c"]))
    if t["coretemp_package_c"] is not None:
        out.append((f"      coretemp {t['coretemp_package_c']:5.1f}C {bar(t['coretemp_package_c'], 30, 100, 20)}",
                    "temp", t["coretemp_package_c"]))
    for g in t["gpus"]:
        if g.get("temp_c") is not None:
            out.append((f"      gpu{g['index']:g} {g['temp_c']:5.1f}C {bar(g['temp_c'], 30, 100, 20)}"
                        f"  fan {g.get('fan_pct')}%  {g.get('power_w')} W", "temp", g["temp_c"]))
    c = st["cpu"]
    out.append((f"      PL1 {c['pl1_w']} W  governor {c['governor']}  EPP {c['epp']}", "dim", None))
    out.append(("", "plain", None))
    out.append(("SENSORS", "bold", None))
    for n, label, v in ui.sensors:
        if v is None:
            out.append((f"  temp{n} {label:16}   n/a", "dim", None))
        elif v >= BOGUS_C:
            out.append((f"  temp{n} {label:16} {v:5.1f}C  (unconnected input)", "dim", None))
        else:
            out.append((f"  temp{n} {label:16} {v:5.1f}C {bar(v, 20, 100, 20)}", "temp", v))
    out.append(("", "plain", None))
    out.append(("FANS", "bold", None))
    for f in st["fans"]:
        out.append((_fan_line(f), "plain" if _controllable(f) else "dim", None))
    out.append(("", "plain", None))
    out.append(("PROFILE", "bold", None))
    aux = {f["n"] for f in st["fans"] if f.get("aux")}
    for i, (kind, arg) in enumerate(ui.rows()):
        label = {"profile": f"{arg}" + ("   <- active" if arg == st.get("profile") else ""),
                 "fan": (f"fan{arg} (no curve) controls: o on/off  m manual/auto  +/- duty  g group  R fan/pump"
                         if arg in aux else
                         f"fan{arg} controls: o on/off  m manual/auto  +/- duty  d DC/PWM  c curve"
                         "  p profile  g group  R fan/pump"),
                 "group": _group_text(arg, st.get("groups", {}).get(arg)),
                 "verify": "verify fans follow the curve", "restore": "restore saved snapshot",
                 "target": f"temp target: quiet below {ui.target['quiet']} C, full at {ui.target['full']} C"
                           "  (left/right quiet, [ ] full, Enter applies)",
                 "lock": _lock_text(arg, ui.st.get("unlock", {}).get(arg))}[kind]
        out.append((f"  {'>' if i == ui.sel else ' '} {label}", "sel" if i == ui.sel else "plain", None))
    for line in ui.log[-6:]:
        out.append((f"    {line}", "dim", None))
    if ui.curve:
        c = ui.curve
        out.append(("", "plain", None))
        out.append((f"CURVE fan{c['n']}  up/down point  left/right temp  +/- duty  Enter write  Esc cancel",
                    "bold", None))
        for i, (t, p) in enumerate(c["pts"]):
            out.append((f"  {'>' if i == c['i'] else ' '} {t:3d} C -> duty {p:3d} ({round(p * 100 / 255):3d}%)",
                        "sel" if i == c["i"] else "plain", None))
    return [(s[: max(0, width - 1)], a, v) for s, a, v in out]


def _group_text(name, group):
    if not group:
        return f"group {name}"
    fans = ",".join(str(n) for n in group["headers"])
    return (f"group {name}: fans {fans}  profile {group.get('profile') or 'inherit'}"
            "  (o on/off  m manual/auto  +/- duty  p profile)")


def _lock_text(name, knob):
    if knob is None:
        return f"unlock {name}"
    if not knob.get("present"):
        return f"unlock {name}: not on this machine"
    state = "writable (group rule applied)" if knob.get("writable") else "locked (root-only)"
    return f"unlock {name}: {state}, now {knob.get('value')}"


def _confirm_text(kind, arg):
    if kind == "target":
        return f"write temp target on managed fans: quiet below {arg[0]} C, full at {arg[1]} C"
    if kind == "apply":
        return f"apply {arg}"
    if kind == "restore":
        return "restore the saved snapshot"
    if kind == "role":
        n, new, cur = arg
        warn = ("  WARNING: this is the loop pump; a pump run as a fan can overheat the CPU" if cur == "pump" else "")
        return f"fan{n} from {cur} to {new} (saved to pc.json; curves must not be managed){warn}"
    if kind == "hprofile":
        return f"fan{arg[0]} own profile: {arg[1] or 'none'}; writes its curve now"
    if kind == "gprofile":
        return f"group {arg[0]} profile: {arg[1] or 'none'}; writes the curves of its fans now"
    if kind == "goff":
        return f"group {arg} OFF (duty 0, only while the CPU is below 55 C, all fans or none; back to auto when you quit)"
    if kind == "gmanual":
        return f"group {arg[0]} manual at duty {arg[1]} (back to auto when you quit)"
    if kind == "off":
        return f"fan{arg} OFF (duty 0, only while the CPU is below 55 C; back to auto when you quit)"
    if kind == "manual":
        return f"fan{arg[0]} manual at duty {arg[1]} (back to auto when you quit)"
    if kind == "mode":
        return f"fan{arg[0]} to {'PWM (4-pin)' if arg[1] else 'DC (3-pin)'} mode"
    return f"write the fan{arg[0]} curve"


def bottom_lines(ui):
    """(prompt-or-message, style) and the help line."""
    if ui.confirm:
        what = _confirm_text(*ui.confirm)
        return f" {what}? y/Enter = yes, any other key = no", "warn", HELP
    return ui.msg, "bold", HELP


def temp_attr(v):
    if v is None:
        return 0
    pair = 3 if v >= TEMP_HOT_C else 2 if v >= TEMP_WARN_C else 1
    return curses.color_pair(pair)


class App:
    def __init__(self, scr, backend):
        self.scr, self.ui = scr, Ui(backend)

    def put(self, y, s, attr=0):
        h, w = self.scr.getmaxyx()
        if 0 <= y < h:
            try:
                self.scr.addstr(y, 0, s[: max(0, w - 1)], attr)
            except curses.error:
                pass

    def draw(self):
        self.scr.erase()
        h, w = self.scr.getmaxyx()
        attrs = {"rev": curses.A_REVERSE | curses.A_BOLD, "bold": curses.A_BOLD, "dim": curses.A_DIM,
                 "sel": curses.A_REVERSE, "plain": 0}
        for y, (s, style, v) in enumerate(render_lines(self.ui, w)):
            self.put(y, s, temp_attr(v) if style == "temp" else attrs[style])
        text, style, help_line = bottom_lines(self.ui)
        self.put(h - 2, text, curses.A_BOLD | (curses.color_pair(2) if style == "warn" else 0))
        self.put(h - 1, help_line, curses.A_DIM)
        self.scr.refresh()

    def loop(self):
        curses.curs_set(0)
        curses.use_default_colors()
        for i, c in enumerate((curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_RED), 1):
            curses.init_pair(i, c, -1)
        self.scr.timeout(250)
        self.ui.refresh()
        last = time.monotonic()
        while True:
            self.draw()
            k = self.scr.getch()
            if k != -1 and k != curses.KEY_RESIZE and not self.ui.key(k):
                return
            if self.ui.pending and not self.ui.busy:
                threading.Thread(target=self.ui.run_pending, daemon=True).start()
                self.ui.msg = "working..."
            if time.monotonic() - last >= REFRESH_S and not self.ui.busy:
                self.ui.refresh()
                last = time.monotonic()


EXIT_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


@contextlib.contextmanager
def release_on_exit(backend):
    """Manual fans go back to their hardware curve however the block ends: return, error, SIGTERM or SIGHUP."""
    old = {sig: signal.signal(sig, lambda *_: sys.exit(0)) for sig in EXIT_SIGNALS}
    try:
        yield
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)
        release = getattr(backend, "release_all", None)
        if release:
            try:
                release()
            except (OSError, core.Failed, core.Refused, profiles.InvariantError) as e:
                print(f"WARNING: a fan may still be in manual mode ({e}). Run: k3power release", file=sys.stderr)


def run(backend, sysfs_root="/"):
    """Run the TUI. Manual fans always go back to their hardware curve on exit, also on SIGTERM/SIGHUP."""
    with release_on_exit(backend):
        try:
            curses.wrapper(lambda scr: App(scr, backend).loop())
        except KeyboardInterrupt:
            pass  # Ctrl+C quits like q; release_on_exit still hands manual fans back
        except curses.error as e:
            raise core.Refused(f"the TUI needs a terminal ({e})")
    return 0
