#!/usr/bin/env python3
"""Stopgap guard for kenos-pc: fans 2 and 4 are held in manual mode at fixed speeds.
Manual mode does not react to heat, so this raises both to full speed when the CPU is hot.
On exit (also SIGTERM) both go to full speed and back to the chip's auto mode.
Only writes pwm2, pwm4 and their _enable files of the nct6798 hwmon."""
import glob
import signal
import sys
import time

BASE = {2: 178, 4: 139}          # speeds held while the CPU is cool
HOT_ON, HOT_OFF = 80.0, 72.0     # PECI Agent 0, C, with hysteresis
WARM_ON, WARM_OFF = 72.0, 66.0
WARM = {2: 215, 4: 200}


def find(name):
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            if open(h + "/name").read().strip() == name:
                return h
        except OSError:
            pass
    sys.exit(f"no {name} hwmon")


H = find("nct6798")


def rd(p):
    with open(f"{H}/{p}") as f:
        return int(f.read())


def wr(p, v):
    with open(f"{H}/{p}", "w") as f:
        f.write(str(v))


def peci_c():
    for n in range(1, 20):
        try:
            if open(f"{H}/temp{n}_label").read().strip() == "PECI Agent 0":
                return rd(f"temp{n}_input") / 1000
        except OSError:
            pass
    return 99.0  # no sensor: act as if hot


def set_all(speeds):
    for n, v in speeds.items():
        wr(f"pwm{n}", v)


def leave(*_):
    for n in BASE:
        try:
            wr(f"pwm{n}_enable", 1)
            wr(f"pwm{n}", 255)
            wr(f"pwm{n}_enable", 5)
        except OSError:
            pass
    sys.exit(0)


signal.signal(signal.SIGTERM, leave)
signal.signal(signal.SIGINT, leave)
for n in BASE:
    wr(f"pwm{n}_enable", 1)
level = "base"
set_all(BASE)
while True:
    t = peci_c()
    if t >= HOT_ON or (level == "hot" and t > HOT_OFF):
        level = "hot"
    elif t >= WARM_ON or (level == "warm" and t > WARM_OFF):
        level = "warm"
    else:
        level = "base"
    set_all({"hot": {2: 255, 4: 255}, "warm": WARM, "base": BASE}[level])
    time.sleep(2)
