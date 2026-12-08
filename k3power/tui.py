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
from .backends.pc_nct6798 import MANUAL_ENABLES, ROLE_CHOICES, TARGET_FULL_MAX_C, TARGET_GAP_C, TARGET_QUIET_C

BOGUS_C = 120  # unconnected AUXTIN inputs read 127 C
BAR_FULL, BAR_EMPTY = "█", "░"
TEMP_WARN_C, TEMP_HOT_C = 80, 88  # same colour thresholds as zenpower
REFRESH_S = 1.0  # also the thermal-guard period for manual fans
IDENTIFY_S = 5  # seconds a fan runs at full speed so you can tell which one it is
NAME_MAX = 20
ROLE_NAMES = {"case": "Case fan", "cpu": "CPU fan", "pump": "Pump"}  # default labels; aux headers read "Header N"
PROFILE_NOTES = {"quiet": "slowest fans, least noise", "balanced": "in between", "performance": "fastest fans, coolest"}
HELP_LINES = (
    "HELP   (any key closes this page)",
    "",
    "Move with j/k or the up/down arrows. Quit with q or Ctrl+C: fans in manual mode go back to auto.",
    "",
    "FANS - select a fan row, then press:",
    "  o        switch the fan OFF (only while the CPU is cool). Press o again to turn it back on.",
    "  m        manual speed / back to automatic. Automatic = the fan follows its temperature curve.",
    "  + and -  faster / slower in manual mode (the left and right arrows do the same).",
    "  p        profile for this fan: none, quiet, balanced, performance (its own curve).",
    "  g        group: put the fan in a group. A GROUPS row then acts on all fans in it.",
    "  R        what this header is: case fan, CPU fan, pump, or aux (no curve: on/off and speed only).",
    "  i        identify: runs this fan at full speed for 5 seconds so you can hear which one it is.",
    "  n        rename this header, for example Front fan. Names are saved.",
    "",
    "The number (#3) is the chip's output, not the label on the motherboard. Use i and n to map them.",
    "STATE: auto, MANUAL or OFF. OFF? means the fan has no rpm signal, so a stop cannot be confirmed.",
    "PROFILE rows: Enter applies quiet / balanced / performance to every fan without its own profile.",
    "a  show more (all sensors, DC/PWM, curve editor c, power limits)    r  refresh now",
)
GROUP_LETTERS = "ABCDEFGH"  # names `g` offers for a new group
GROUP_KEYS = {ord(c) for c in "m+=-_op"} | {10, 13, curses.KEY_ENTER, curses.KEY_LEFT, curses.KEY_RIGHT}
FAN_KEYS = {ord(c) for c in "m+=-_0dcopgRin"} | {10, 13, curses.KEY_ENTER, curses.KEY_LEFT, curses.KEY_RIGHT}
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
        self.advanced = False  # `a`: all sensors, DC/PWM, curve editor, power limits
        self.show_help = False  # `?`
        self.edit = None  # rename prompt: {'n', 'text'}
        self.identify = None  # (header, deadline): a fan running at full speed to be recognised
        self.clock = time.monotonic

    def _end_identify(self):
        n, self.identify = self.identify[0], None
        self.backend.set_auto(n)
        self.msg = f"fan{n} back on auto"

    def refresh(self):
        try:
            if self.identify and self.clock() >= self.identify[1]:
                self._end_identify()
            getattr(self.backend, "reload_config", lambda: None)()  # pc.json may have changed elsewhere
            self.st = self.backend.status()
            self.sensors = self._read_sensors()
            forced = getattr(self.backend, "guard", lambda: [])()
            if forced:
                self.msg = f"OVERRIDE  thermal guard raised fans {forced}"
        except (OSError, ValueError, core.Refused, core.Failed, profiles.InvariantError) as e:
            self.msg = f"FAIL  status: {e}"

    def rows(self):
        managed = [f["n"] for f in self.st.get("fans", []) if _controllable(f)]
        locks = list(self.st.get("unlock", {})) if self.advanced else []
        return rows(managed, locks, sorted(self.st.get("groups", {})))

    def _fan_key(self, k, n):
        f = next((x for x in self.st.get("fans", []) if x["n"] == n), None)
        if f is None:
            return
        manual = f["enable"] in MANUAL_ENABLES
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
        elif k == ord("i"):
            if manual:
                self.msg = f"fan{n} is in manual mode already: use + and - to change its speed"
            else:
                self.pending = ("identify", n)
        elif k == ord("n"):
            self.edit = {"n": n, "text": f.get("name") or ""}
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
        if kind == "rename":
            b.set_name(*arg)
            return f"header {arg[0]} named {arg[1].strip()!r}" if arg[1].strip() else f"header {arg[0]} name cleared"
        if kind == "identify":
            if self.identify:
                self._end_identify()  # one fan at a time
            b.set_manual(arg, 255)
            self.identify = (arg, self.clock() + IDENTIFY_S)
            return f"fan{arg} runs at full speed for {IDENTIFY_S} s: listen for which fan it is"
        if kind == "role":
            b.set_role(arg[0], arg[1], allow_unpump=True)  # the confirm text carried the pump warning
            return f"fan{arg[0]} is now {arg[1]}"
        if kind == "group":
            b.set_group(*arg)
            return f"fan{arg[0]} " + (f"is in group {arg[1]}" if arg[1] else "left its group")
        if kind == "hprofile":
            b.assign_profile(*arg)
            return f"fan{arg[0]} profile {arg[1] or 'cleared (group, global or stock curve)'}"
        if kind == "gprofile":
            b.assign_profile(*arg)
            return f"group {arg[0]} profile {arg[1] or 'cleared (global or stock curves)'}"
        if kind == "goff":
            b.group_off(arg)
            return f"group {arg} off (duty 0)"
        if kind == "gmanual":
            return f"group {arg[0]} manual, duty {b.group_manual(*arg)}"
        if kind == "gpwm":  # arg = (group, step): only members already in manual mode move
            return f"group {arg[0]} duty {b.group_step(*arg)}"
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
        if self.edit is not None:
            return self._edit_key(k)
        if self.show_help:
            self.show_help = False
            return True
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
        elif k == ord("?"):
            self.show_help = True
        elif k == ord("a"):
            self.advanced = not self.advanced
            self.sel = min(self.sel, len(self.rows()) - 1)
            self.msg = "more details " + ("on" if self.advanced else "off")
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

    def _edit_key(self, k):
        """Rename prompt: type, Backspace, Enter saves (empty clears), Esc cancels."""
        e = self.edit
        if k in (10, 13, curses.KEY_ENTER):
            self.pending, self.edit = ("rename", (e["n"], e["text"])), None
        elif k == 27:
            self.edit, self.msg = None, "rename cancelled"
        elif k in (127, 8, curses.KEY_BACKSPACE):
            e["text"] = e["text"][:-1]
        elif 32 <= k < 127 and len(e["text"]) < NAME_MAX:
            e["text"] += chr(k)
        return True

    def _group_key(self, k, name):
        """Keys on a group row act on every member except the pump."""
        members = [f for f in self.st.get("fans", []) if f.get("group") == name and f["role"] != "pump"]
        manual = [f for f in members if f["enable"] in MANUAL_ENABLES]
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
            self.pending = ("gpwm", (name, 5 if k == ord("+") else -5))
        elif k == ord("p"):
            self.confirm = ("gprofile", (name, _next_profile(self.st["groups"][name].get("profile"))))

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


def fan_name(f):
    """Label of a header: the saved name, else a plain default from its role."""
    if f.get("name"):
        return f["name"]
    return ROLE_NAMES.get(None if f.get("aux") else f.get("role"), f"Header {f['n']}")


def _fan_state(f):
    if f["enable"] == 0:
        return "FULL"  # out of control, full speed: m or quitting hands it back
    if f["enable"] == 1:
        if f["pwm"] == 0:
            return "OFF" if f["tach"] else "OFF?"  # no rpm signal: a stop cannot be confirmed
        return "MANUAL"
    return "auto"


FAN_HEAD = " " * 7 + "NAME".ljust(17) + "SPEED".ljust(11) + "DUTY".ljust(6) + "STATE".ljust(8) + "GROUP".ljust(6) + "PROFILE"


def _fan_row(f, mark, advanced):
    rpm = f"{f['rpm']:>5} rpm" if f["tach"] and f["rpm"] is not None else "   no rpm"
    duty = f"{round(f['pwm'] * 100 / 255):>3}%" if f["pwm"] is not None else "   -"
    row = (f"  {mark} #{f['n']} {fan_name(f):<16} {rpm}  {duty}  {_fan_state(f):<7} "
           f"{(f.get('group') or '-'):<5} {f.get('assigned') or '-'}")
    if advanced:
        curve = "no curve" if f.get("aux") else " ".join(f"{t:g}:{p}" for t, p in f["points"])
        row += f"   [{'PWM' if f.get('mode') == 1 else 'DC'}  src {f['source_label']}  {curve}]"
    return row


SECTIONS = {"profile": "PROFILE   (Enter applies it to every fan without its own profile)",
            "fan": "FANS", "group": "GROUPS   (a group row acts on all its fans)"}


def _row_label(kind, arg, ui, fans):
    st = ui.st
    if kind == "profile":
        return f"{arg:<12} {PROFILE_NOTES.get(arg, '')}" + ("   <- active" if arg == st.get("profile") else "")
    if kind == "group":
        return _group_text(arg, st.get("groups", {}).get(arg), fans)
    if kind == "target":
        return f"temperature target: quiet below {ui.target['quiet']} C, full speed at {ui.target['full']} C"
    if kind == "lock":
        return _lock_text(arg, st.get("unlock", {}).get(arg))
    return {"verify": "check that the fans follow their curve",
            "restore": "restore the stock curves saved before k3power changed them"}[kind]


def render_lines(ui, width=100):
    """Body lines as (text, style, value). style: rev, bold, dim, sel, temp, plain."""
    st, out = ui.st, []
    if not st:
        return [(" K3POWER  loading...", "rev", None)]
    if ui.show_help:
        return [(line, "bold" if i == 0 else "plain", None)[:3] for i, line in enumerate(HELP_LINES)]
    prof = st.get("profile") or ("stock" if not st.get("managed") else "?")
    out.append((f" K3POWER  {st['host']}  profile {prof} ", "rev", None))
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
    if ui.advanced:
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
    fans = {f["n"]: f for f in st["fans"]}
    section = None
    for i, (kind, arg) in enumerate(ui.rows()):
        head = SECTIONS.get(kind, "TOOLS")
        if head != section:
            section = head
            out += [("", "plain", None), (head, "bold", None)]
            if kind == "fan":
                out.append((FAN_HEAD, "dim", None))
        mark = ">" if i == ui.sel else " "
        line = _fan_row(fans[arg], mark, ui.advanced) if kind == "fan" else f"  {mark} {_row_label(kind, arg, ui, fans)}"
        out.append((line, "sel" if i == ui.sel else "plain", None))
    if ui.advanced:
        for f in st["fans"]:
            if not _controllable(f):
                out.append((f"    #{f['n']} not controlled by k3power (listed under ignore in pc.json)", "dim", None))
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


def _group_text(name, group, fans):
    if not group:
        return f"group {name}"
    members = ", ".join(f"#{n} {fan_name(fans[n])}" if n in fans else f"#{n}" for n in group["headers"])
    return f"group {name}: {members}   profile {group.get('profile') or '-'}"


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


def key_hint(ui):
    """Keys that work on the selected row, in words."""
    rs = ui.rows()
    tail = "  ? help  a " + ("less" if ui.advanced else "more") + "  q quit"
    if not rs:
        return "q quit"
    kind, arg = rs[min(ui.sel, len(rs) - 1)]
    if kind == "fan":
        f = next((x for x in ui.st.get("fans", []) if x["n"] == arg), {})
        keys = ("o on/off  m manual  +/- speed" + ("" if f.get("aux") else "  p profile")
                + "  g group  R role  i identify  n name")
        return keys + ("  d DC/PWM  c curve" if ui.advanced else "") + tail
    return {"group": "o on/off  m manual/auto  +/- speed  p profile",
            "profile": "Enter apply this profile to all fans without their own",
            "target": "left/right quiet-below  [ ] full-at  Enter apply",
            "lock": "Enter explains this power limit", "verify": "Enter check the fans now",
            "restore": "Enter restore the stock curves"}[kind] + tail


def bottom_lines(ui):
    """(prompt-or-message, style) and the key hint line."""
    if ui.edit is not None:
        return (f" Name for header {ui.edit['n']}: {ui.edit['text']}_   Enter saves (empty clears), Esc cancels",
                "warn", f"type a name, up to {NAME_MAX} characters")
    if ui.confirm:
        what = _confirm_text(*ui.confirm)
        return f" {what}? y/Enter = yes, any other key = no", "warn", key_hint(ui)
    return ui.msg, "bold", key_hint(ui)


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
