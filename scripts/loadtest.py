#!/usr/bin/env python3
"""CPU load test with live fan/temp sampling. Aborts workers if a temp limit is hit.
usage: loadtest.py SECONDS [WORKERS]   (read-only on sysfs; only burns CPU)"""
import glob, multiprocessing as mp, os, sys, time

ABORT_PECI = 88.0   # C, PECI Agent 0
ABORT_CORE = 85.0   # C, coretemp package


def burn(stop):
    x = 0
    while not stop.is_set():
        for i in range(200000):
            x = (x * 31 + i) % 1000003


def rd(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def find(name):
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        if rd(h + "/name") == name:
            return h
    return None


def main():
    secs = int(sys.argv[1])
    workers = int(sys.argv[2]) if len(sys.argv) > 2 else os.cpu_count()
    nct, core = find("nct6798"), find("coretemp")
    peci_n = next(n for n in range(1, 20) if rd(f"{nct}/temp{n}_label") == "PECI Agent 0")
    stop = mp.Event()
    procs = [mp.Process(target=burn, args=(stop,)) for _ in range(workers)]
    for p in procs:
        p.start()
    peak_peci = peak_core = 0.0
    t0 = time.time()
    print("t    peci core | rpm2  rpm4  rpm7 | pwm2 pwm4 pwm7")
    aborted = False
    try:
        while time.time() - t0 < secs:
            peci = int(rd(f"{nct}/temp{peci_n}_input", "0")) / 1000
            cor = int(rd(f"{core}/temp1_input", "0")) / 1000
            peak_peci, peak_core = max(peak_peci, peci), max(peak_core, cor)
            r = [rd(f"{nct}/fan{n}_input") for n in (2, 4, 7)]
            w = [rd(f"{nct}/pwm{n}") for n in (2, 4, 7)]
            print(f"{int(time.time()-t0):<4} {peci:4.0f} {cor:4.0f} | {r[0]:>5} {r[1]:>5} {r[2]:>5} | {w[0]:>4} {w[1]:>4} {w[2]:>4}", flush=True)
            if peci >= ABORT_PECI or cor >= ABORT_CORE:
                aborted = True
                print("ABORT: temperature limit hit", flush=True)
                break
            time.sleep(3)
    finally:
        stop.set()
        for p in procs:
            p.join(timeout=5)
    print(f"RESULT peak_peci={peak_peci:.0f} peak_core={peak_core:.0f} aborted={aborted}")
    sys.exit(3 if aborted else 0)


if __name__ == "__main__":
    main()
