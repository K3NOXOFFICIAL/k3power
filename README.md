# k3power

Quieter fans through hardware curves - a small Python tool plus TUI that reads and writes fan,
temperature and power controls through hwmon/sysfs on Linux.

Python 3, standard library only. No pip dependencies.

## What it does

- Finds the fan controller by hwmon `name` (never by hwmon number - those change between boots).
- Reads and writes the SmartFan IV curve points (`pwmN_auto_pointM_{temp,pwm}`), fan targets and
  temperature sources.
- Applies named profiles, or ramps from quiet to full above a temperature target.
- Prints the state as text, or as JSON for scripts.
- Ships root-only knobs as a *printed script* - it never runs anything as root itself.

## Supported hardware

| Backend | Hardware | Notes |
|---|---|---|
| `pc_nct6798` | Nuvoton NCT6798 Super-I/O (desktop) | 7 fan headers, 5-point curves per header |
| `zenbook` | AMD Zen laptops | Passthrough to the existing `zenpower` CLI |

Other machines: the hwmon discovery works anywhere; named backends are the part that is
machine-specific. Add one under `k3power/backends/`.

## Usage

```
k3power status [--json]     # current fans, temps, curve points
k3power init                # write the default config
k3power profiles            # list profiles
k3power apply <profile>     # apply a profile
k3power target <T>          # quiet up to T degrees, then ramp linearly
k3power verify              # check the applied state
k3power snapshot            # save the current state
k3power restore <snap>      # restore a snapshot
k3power release             # hand control back to the hardware curve
k3power tui                 # interactive UI
k3power root-script         # print the script for root-only steps (RAPL, EPP)
```

Also: `python3 -m k3power <command>`, and `--sysfs ROOT` to point at a fake sysfs tree.

## Safety model

- The code writes only to `pwm*` files of the NCT6798 hwmon plus its own config/state files.
- No sudo, no root writes, no tuned, no `nvidia-smi` writes. Those go into the printed
  `root-script`, which you review and run yourself.
- A custom-loop pump must never be stalled - pump and unnamed 3-pin headers stay untouched.
- Fan settings can overheat hardware. Read `docs/SPEC.md` first and watch the temperatures after
  every change.

## Configuration

`~/.config/k3power/pc.json`, created by `k3power init` (the state snapshot lives next to it).

## Development

```
python3 -m unittest discover tests
```

`tests/fakesys.py` builds a fake sysfs tree, so the tests never touch real hardware.

## Layout

```
k3power/cli.py      command line
k3power/tui.py      interactive UI
k3power/core.py     config, state, JSON helpers
k3power/hwmon.py    hwmon discovery and reads
k3power/cpu.py      RAPL / cpufreq / EPP reads
k3power/profiles.py named profiles
k3power/backends/   machine-specific backends (pc_nct6798, zenbook)
docs/SPEC.md        the hardware measurements and the hard stops
```
