"""Command line: python3 -m k3power <command>. Exit 0 ok, 1 FAIL, 2 refused or bad usage."""

import argparse
import json
import sys
import time

from . import core, profiles
from .backends import pc_nct6798

ROOT_SCRIPT = """#!/bin/bash
# NEEDS KENO: k3power printed this script and never runs it.
# Read it, then run it yourself: sudo bash k3power-root.sh
# Effect: group "k3power" may write RAPL PL1 and cpufreq EPP without a password.
set -euo pipefail
groupadd -f k3power
usermod -aG k3power "${SUDO_USER:?run with sudo}"
cat > /etc/tmpfiles.d/k3power.conf <<'EOF'
z /sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw 0664 root k3power -
z /sys/devices/system/cpu/cpufreq/policy*/energy_performance_preference 0664 root k3power -
z /sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw 0664 root k3power -
z /sys/devices/system/cpu/intel_pstate/no_turbo 0664 root k3power -
EOF
systemd-tmpfiles --create /etc/tmpfiles.d/k3power.conf
# GPU fans: changing them needs root/NVML (nvidia-settings Coolbits or an NVML daemon).
# Not set up here. The GPU power limit stays as nvidia-power-limit.service sets it.
echo OK
"""


def build_parser():
    p = argparse.ArgumentParser(prog="k3power", description="Quieter fans via hardware curves.")
    p.add_argument("--sysfs", default="/", metavar="ROOT", help="sysfs root (default /)")
    sub = p.add_subparsers(dest="cmd")  # no command = open the TUI, like zenpower
    sub.add_parser("status").add_argument("--json", action="store_true")
    sub.add_parser("init").add_argument("--force", action="store_true")
    sub.add_parser("profiles")
    a = sub.add_parser("apply")
    a.add_argument("profile", choices=sorted(profiles.PROFILES))
    a.add_argument("--dry-run", action="store_true")
    sub.add_parser("restore")
    sub.add_parser("verify")
    sub.add_parser("snapshot")
    sub.add_parser("root-script")
    sub.add_parser("tui")
    sub.add_parser("release")  # every manual fan back to its hardware curve
    tg = sub.add_parser("target", help="quiet up to a temperature, then ramp linearly to 255")
    tg.add_argument("quiet_below_c", type=int)
    tg.add_argument("full_at_c", type=int)
    tg.add_argument("--header", type=int, action="append", dest="headers", help="managed header (repeatable)")
    tg.add_argument("--quiet-pwm", type=int, help="pwm held while quiet (default: header's lowest current point)")
    tg.add_argument("--dry-run", action="store_true")
    lt = sub.add_parser("latency", help="seconds a manual fan's rise or fall must hold before it moves")
    lt.add_argument("--up", type=float, help="seconds a rise must hold (0..120)")
    lt.add_argument("--down", type=float, help="seconds a fall must hold (0..120)")
    fw = sub.add_parser("follow", help="foreground: manual case/cpu fans track their curve through the latency")
    fw.add_argument("--interval", type=float, default=1.0, help="seconds between checks (default 1)")
    return p


def _profiles_text():
    lines = []
    for name, spec in profiles.PROFILES.items():
        lines.append(f"{name}:")
        for role, pts in spec["curves"].items():
            lines.append(f"  {role:5} " + " ".join(f"{t}:{p}" for t, p in pts))
    lines.append("stock: restore the saved snapshot")
    return "\n".join(lines)


def _status_text(st):
    lines = [f"{st['host']} backend {st['backend']} managed={st['managed']} profile={st['profile']}"]
    for f in st["fans"]:
        pts = " ".join(f"{t:g}:{p}" for t, p in f["points"])
        rpm = f"rpm {f['rpm']}" if f["tach"] else "no tach (3-pin or unused)"
        lines.append(f"  fan{f['n']} {str(f['role']):8} {rpm} pwm {f['pwm']} "
                     f"enable {f['enable']} src {f['source_label']} | {pts}")
    t, c = st["temps"], st["cpu"]
    lines.append(f"  source {t['source']['label']} {t['source']['c']} C, "
                 f"coretemp {t['coretemp_package_c']} C, gpus {t['gpus']}")
    lines.append(f"  PL1 {c['pl1_w']} W PL2 {c['pl2_w']} W governor {c['governor']} EPP {c['epp']}")
    for name, knob in (st.get("unlock") or {}).items():
        state = "missing" if not knob["present"] else ("writable" if knob["writable"] else "locked")
        lines.append(f"  unlock {name:8} {state} {knob.get('value') or ''}".rstrip())
    return "\n".join(lines)


def _init(force):
    path = pc_nct6798.config_path()
    if path.exists() and not force:
        raise core.Refused(f"{path} exists; use --force to overwrite")
    core.save_json(path, pc_nct6798.DEFAULT_CONFIG)
    print(f"OK: wrote {path}")
    return 0


def _latency(backend, args):
    if not hasattr(backend, "set_latency"):
        raise core.Refused("latency is not supported on this backend")
    if args.up is None and args.down is None:
        print(f"spin latency: up {backend.spin_up_s:g} s, down {backend.spin_down_s:g} s")
        return 0
    up = backend.spin_up_s if args.up is None else args.up
    down = backend.spin_down_s if args.down is None else args.down
    try:
        backend.set_latency(up, down)
    except ValueError as e:
        raise core.Refused(str(e)) from None
    print(f"OK: spin latency up {up:g} s, down {down:g} s")
    return 0


def _follow(backend, interval):
    """Foreground loop: the thermal guard, then the curve follower, once per interval. Manual fans
    go back to their hardware curve on Ctrl+C, SIGTERM or SIGHUP (tui.release_on_exit)."""
    from . import tui
    if not hasattr(backend, "follow"):
        raise core.Refused("follow is not supported on this backend")
    print(f"following curves with spin latency up {backend.spin_up_s:g} s, down {backend.spin_down_s:g} s; Ctrl+C to stop")
    with tui.release_on_exit(backend):
        try:
            while True:
                backend.guard()
                backend.follow(time.monotonic())
                time.sleep(interval)
        except KeyboardInterrupt:
            pass
    return 0


def main(argv=None, io=None, gpu_reader=None):
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as e:
        return e.code
    if args.cmd is None:
        args.cmd = "tui"
    if args.cmd == "profiles":
        print(_profiles_text())
        return 0
    if args.cmd == "root-script":
        print(ROOT_SCRIPT, end="")
        return 0
    try:
        cls = core.detect(args.sysfs)
        if cls is None:
            raise core.Refused(f"no supported fan chip under {args.sysfs}")
        if args.cmd == "init":
            return _init(args.force)
        backend = cls(args.sysfs, io=io, gpu_reader=gpu_reader)
        if args.cmd == "tui":
            hook = getattr(backend, "tui_main", None)
            if hook:
                return hook(args.sysfs)
            from . import tui
            return tui.run(backend, args.sysfs)
        if args.cmd == "release":
            if not hasattr(backend, "release_all"):
                raise core.Refused("release is not supported on this backend")
            backend.release_all()
            print("OK: all fans on their hardware curves")
            return 0
        if args.cmd == "target":
            if not hasattr(backend, "target"):
                raise core.Refused("target is not supported on this backend")
            return backend.target(args.quiet_below_c, args.full_at_c, headers=args.headers,
                                  quiet_pwm=args.quiet_pwm, dry_run=args.dry_run)
        if args.cmd == "latency":
            return _latency(backend, args)
        if args.cmd == "follow":
            return _follow(backend, args.interval)
        if args.cmd == "status":
            st = backend.status()
            print(json.dumps(st, indent=2) if args.json or st.get("backend") != "pc_nct6798" else _status_text(st))
            return 0
        if args.cmd == "apply":
            return backend.apply(args.profile, args.dry_run)
        if args.cmd == "restore":
            return backend.restore()
        if args.cmd == "verify":
            return backend.verify()
        return backend.snapshot()
    except (core.Refused, profiles.InvariantError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    except core.Failed as e:
        print(f"FAIL: {e}")
        return 1
