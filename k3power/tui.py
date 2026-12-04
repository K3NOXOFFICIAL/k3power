"""Curses TUI for the PC backend. Look and keys follow the zenpower TUI.

Rendering (render_lines) and key handling (Ui.key) use no curses calls, so tests run them on plain data.
All hardware actions go through the backend's own apply/restore/verify: the TUI has no write path.
"""

import curses
import threading
import time

from . import core, hwmon, profiles

BOGUS_C = 120  # unconnected AUXTIN inputs read 127 C
BAR_FULL, BAR_EMPTY = "█", "░"
TEMP_WARN_C, TEMP_HOT_C = 80, 88  # same colour thresholds as zenpower
REFRESH_S = 1.5
HELP = "j/k move  Enter select  y confirm  v verify  r refresh  q quit"


def bar(v, lo, hi, width):
    if v is None:
        return ""
    n = int(max(0.0, min(1.0, (v - lo) / (hi - lo))) * width)
    return BAR_FULL * n + BAR_EMPTY * (width - n)


def rows():
    return [("profile", n) for n in profiles.PROFILES] + [("verify", None), ("restore", None)]


class Ui:
    """State and key handling. Actions are queued in `pending`; run_pending() executes them."""

    def __init__(self, backend):
        self.backend, self.sel, self.msg = backend, 0, "ready"
        self.confirm = None  # (kind, arg) waiting for y/Enter
        self.pending = None  # (kind, arg) to run
        self.log, self.st, self.busy, self.sensors = [], {}, False, []

    def refresh(self):
        try:
            self.st = self.backend.status()
            self.sensors = self._read_sensors()
        except (OSError, ValueError, core.Refused, core.Failed) as e:
            self.msg = f"FAIL  status: {e}"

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
            else:
                self.confirm, self.msg = None, "cancelled"
            return True
        if k in (ord("q"), ord("Q"), 27):
            return False
        kind, arg = rows()[self.sel]
        if k in (curses.KEY_UP, ord("k")):
            self.sel = (self.sel - 1) % len(rows())
        elif k in (curses.KEY_DOWN, ord("j")):
            self.sel = (self.sel + 1) % len(rows())
        elif k == ord("r"):
            self.refresh()
            self.msg = "refreshed"
        elif k == ord("v"):
            self.pending = ("verify", None)
        elif k in (10, 13, curses.KEY_ENTER, curses.KEY_LEFT, curses.KEY_RIGHT):
            if kind == "verify":
                self.pending = ("verify", None)
            else:
                self.confirm = ("apply" if kind == "profile" else "restore", arg)
        return True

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
            else:
                rc = self.backend.verify()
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


def _fan_line(f):
    rpm = f"{f['rpm']:5d} rpm" if f["tach"] and f["rpm"] is not None else "  no tach"
    pwm = f["pwm"]
    pct = f" ({round(pwm * 100 / 255):3d}%)" if pwm is not None else ""
    curve = " ".join(f"{t:g}:{p}" for t, p in f["points"])
    return (f"  fan{f['n']} {str(f['role'] or '-'):8} {rpm}  pwm {pwm}{pct}  en {f['enable']}"
            f"  src {f['source_label']}  | {curve}")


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
        managed = f["role"] not in (None, "ignored")
        out.append((_fan_line(f), "plain" if managed else "dim", None))
    out.append(("", "plain", None))
    out.append(("PROFILE", "bold", None))
    for i, (kind, arg) in enumerate(rows()):
        label = {"profile": f"{arg}" + ("   <- active" if arg == st.get("profile") else ""),
                 "verify": "verify fans follow the curve", "restore": "restore saved snapshot"}[kind]
        out.append((f"  {'>' if i == ui.sel else ' '} {label}", "sel" if i == ui.sel else "plain", None))
    for line in ui.log[-6:]:
        out.append((f"    {line}", "dim", None))
    return [(s[: max(0, width - 1)], a, v) for s, a, v in out]


def bottom_lines(ui):
    """(prompt-or-message, style) and the help line."""
    if ui.confirm:
        kind, arg = ui.confirm
        what = f"apply {arg}" if kind == "apply" else "restore the saved snapshot"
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


def run(backend, sysfs_root="/"):
    try:
        curses.wrapper(lambda scr: App(scr, backend).loop())
    except curses.error as e:
        raise core.Refused(f"the TUI needs a terminal ({e})")
    return 0
