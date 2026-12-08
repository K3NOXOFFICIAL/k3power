# k3power SPEC v0 (2026-12-03)

Goal: one tool, `k3power`, that makes Keno's PC and laptop quieter by controlling fan RPM, temperature limits and power/throttling.
It replaces `zenpower` (laptop, lives on kenos-laptop in `~/.local/share/zenpower`, not available now).
Python 3.14 stdlib only. No pip deps. Tests use `unittest` (no pytest installed).

## Hosts
- **kenos-pc** (this work): ASUS ROG STRIX Z790-F GAMING WIFI, i7-13700K, RTX 3090 + GTX 1660 SUPER, Fedora, user `k3nox`.
- **kenos-laptop**: ZenBook Duo, user `keno`, offline now. Backend `zenbook` is a passthrough to the existing `zenpower` CLI until the code is ported.

## Measured facts, kenos-pc (2026-12-03, read-only)
- `/sys/class/hwmon/hwmon1` name `nct6798`, 7 fans, 7 PWM. Find it by `name` file, never by number (numbers change).
- All 7 headers: `pwmN_enable=5` (SmartFan IV, hardware curve), `pwmN_mode=1`, `pwmN_temp_sel=9`.
- udev rule `/etc/udev/rules.d/60-fan-control.rules` does `chmod a+w /sys%p/pwm*`. So all `pwm*` files (incl. `pwmN_auto_pointM_{pwm,temp}`, `_temp_sel`, `_step_up_time`, `_step_down_time`) are writable by user without root. A same-value write to `pwm3_auto_point1_pwm` was tested OK.
- Curves are 5 points: `pwmN_auto_pointM_temp` (millidegrees C, e.g. 45000) and `pwmN_auto_pointM_pwm` (0-255).
- Headers 1, 5, 6: rpm 0, flat curve 255. No tach, may hold 3-pin fans; untouched until Keno names them.
- Header 7: rpm 4470 at pwm 255, curve flat 255 at all temps (p1=0C/255). **Main noise source.** Pump of Keno's custom water loop (2026-12-03): constant speed, never stall it. Radiator fans are headers 2 and 4.
- Header 4: rpm ~3068 at pwm 136; curve 20C/51 45C/102 65C/178 70C/255 125C/255.
- Header 2: rpm ~1553 at pwm 178; curve 20C/153 45C/178 60C/216 70C/255 125C/255 (60% minimum).
- Header 3: rpm 0, curve 40C/91 65C/140 75C/165 88C/255 (step_up 8000, step_down 2000). No tach, may hold 3-pin fans; untouched until Keno names them.
- Temp inputs in that hwmon (labels from `tempN_label`): SYSTIN 36C, CPUTIN 49C, AUXTIN2 127C (bogus), AUXTIN4 127C (bogus), PECI Agent 0 64C, PECI Agent 0 Calibration 45C (this is what temp_sel=9 uses; reads ~15C below real, so curves react late), PCH_CHIP_CPU_MAX_TEMP 0C (bogus), PCH_CHIP_TEMP 74C, PCH_CPU_TEMP 0C (bogus).
- coretemp (`name`=coretemp) temp1_input 57C at the same moment.
- RAPL `/sys/class/powercap/intel-rapl:0`: PL1 constraint_0 = 125 W, PL2 constraint_1 = 4095 W (root-only write).
- cpufreq: intel_pstate, governor `performance`, EPP `performance`. Root-only write.
- GPUs via `nvidia-smi`: 3090 power limit 350 W set by `nvidia-power-limit.service`. LEAVE ALONE (Keno wants speed, not watts: memory `feedback-no-power-saving`). 1660 fan sits at 40% idle (root/NVML needed to change).
- tuned active profile `throughput-performance`. tuned-ppd runs. Switching needs a password.
- Free to use without root: PWM curves, all reads, `nvidia-smi` reads.

## Hard stops (the code must enforce these)
- No code writes outside `pwm*` files of the nct6798 hwmon, plus k3power's own config/state files. No sudo, no root writes, no tuned, no nvidia-smi writes, no RAPL/EPP writes. Root things go into a printed script (see `root-script`), never executed by k3power.
- Never change `pwmN_enable` from 5 in v0. Hardware curves stay in charge, so a crash or kill of k3power leaves fans safe.
- Never touch a header that is "unused" (rpm 0 and flat 255 curve) unless the user config names it.
- Never touch the GPU power limit.

## Layout
```
k3power/__init__.py   k3power/__main__.py   k3power/cli.py
k3power/core.py       backend ABC, registry, detect(), config/state paths (XDG), JSON helpers
k3power/hwmon.py      find chip by name under a sysfs root, read/write helpers, label->tempN lookup
k3power/profiles.py   role curves, profile table, validator (the safety invariants)
k3power/backends/pc_nct6798.py   status, snapshot, plan, apply, restore
k3power/backends/zenbook.py      passthrough to `zenpower` (task B)
k3power/gpu.py        read-only nvidia-smi status (task B may extend)
k3power/cpu.py        read-only cpufreq/RAPL status
tests/fakesys.py      builds a fake sysfs tree that mimics the facts above
tests/test_*.py
```
`--sysfs ROOT` global option (default `/`) lets every sysfs path be redirected to a fake tree. All backend code takes the root as an argument. Tests never touch real sysfs.

## Roles, defaults and config
Config file `~/.config/k3power/pc.json` (created by `k3power init`, never overwritten without `--force`):
`{"chip":"nct6798","roles":{"2":"case","4":"cpu","7":"pump"},"ignore":[1,3,5,6],"aux":[1,3,5,6],"source":"PECI Agent 0","source_fallback":"CPUTIN"}`
- `aux` (2026-12-08, Keno: the TUI must switch fans on and off, also a fan without an rpm reading; default = the `ignore` list when the key is absent) = headers with no k3power curve. The TUI and `set_manual` may write only `pwmN_enable` (1 or 5) and `pwmN` there: manual duty and on/off, with the same floors (51, 0 only below 55 C source), full speed at or above 80 C or with no trusted sensor, the 1 s guard and release to auto on exit. Curves, `temp_sel`, mode, step times, profiles, snapshot and `target` never touch them. `"aux": []` takes them out of reach again.
- Roles, groups, profiles (2026-12-08, Keno). The TUI switches a header between `case`, `cpu`, `pump` and `aux` (`R`; fan / pump mode) and saves it to `pc.json`. Refused while curves are managed (restore first) or the fan is manual; leaving `pump` needs an extra confirm (a loop pump run as a fan can overheat the CPU). `"groups":{"A":[2,4]}`: a header is in one group (`g` cycles none, existing groups, one new letter). `"profiles":{"2":"quiet","@A":"balanced"}`: a header profile (`p`) beats its group profile beats the profile of `apply`; `apply_assigned` writes only the assigned headers, or only the asked ones, through the same validator and write order, and refuses headers in manual mode. A group row has on/off (all members or none, pump skipped), manual and duty. Role, group and profile changes write only `pc.json` (and the curve registers for a profile); apply, verify and restore are unchanged.
- `source` = label of the temp input that all managed headers follow. Resolve label -> index N by reading `tempN_label`, then write N to `pwmM_temp_sel`. Plausibility gate at apply time: the source reading must be 15..110 C, else try `source_fallback`, else refuse (exit 2).
- Role floors (pwm 0-255): pump >= 140 at any temp; cpu >= 64; case >= 51.

## Profiles (5 points each; `temp C : pwm`)
| role | quiet | balanced | performance |
|---|---|---|---|
| pump | flat 153 (60%) | flat 191 (75%) | flat 255 |
| cpu | 35:64 50:90 62:140 70:205 78:255 | 35:89 50:115 60:165 68:215 75:255 | 35:128 50:166 60:204 68:242 72:255 |
| case | 35:51 50:64 62:102 70:165 78:255 | 35:64 50:89 60:128 68:190 75:255 | 35:102 50:140 60:178 68:230 72:255 |
**Step times are never written** (see live evidence below). The case curves start at pwm 115+ because the fan on header 2 stalls between pwm 90 and 110.
Live evidence 2026-12-03 (real nct6798): the chip rounds step times up to a 400 ms grid with a one-step minimum. A write of 1000 read back 1200; a write of 0 read back 400; the BIOS stock value reads 0. So a step-time register counts as "equal" to a wanted value `w` when it reads `w` or `max(400, ceil(w/400)*400)` (`step_ok`). Every other register is compared exactly. Profile values are on the grid so reads match exactly.
More live evidence 2026-12-03 (kenos-pc):
- The chip forces the last curve point's pwm (`auto_point5_pwm`) to 255; a written 153 reads back 255. The pump curve therefore holds one speed to 85 C and ramps to 255 at 92 C.
- After step-time and curve writes on headers 2, 4 and 7, SmartFan IV output on them stopped following temperature (pwm2 stayed 178, pwm4 139, also under a 12-thread load that peaked at PECI 76 C). Header 1 (stock step times 0) followed curve writes within 2 s, header 3 (untouched) tracked temperature. Cause not proven; the step-time writes are the only change that cannot be undone, so they are banned. A reboot (BIOS re-init) clears it.
- Auto mode HOLDS the last output: leaving manual mode at pwm 90 left the fan 2 stalled (0 rpm). Never leave manual mode at a low value; the guard script ends at 255 first.
- Header 7 (loop pump, about 4485 rpm) does not respond to PWM at all (manual pwm 153: rpm unchanged). It is not worth managing; its curves are harmless but have no effect.
- `pwmN_mode=0` (DC mode) is refused with EINVAL on this chip, so 3-pin fans on PWM-mode headers cannot be slowed.
- Manual mode (`pwmN_enable=1`) works on the 4-pin fans: header 2: pwm 178 -> 1516 rpm, 140 -> 1218, 110 -> 981, 90 -> stall. Header 4: 139 -> 3358 rpm, 45 -> 2532 (no stall).
- `scripts/guard_manual.py` is a stopgap: fans 2 and 4 held in manual mode, full speed above 80 C PECI and on exit.

Failure state: if apply fails and the restore fully succeeds, state is `{"managed": false}`. If the restore is only partial, state stays managed with `"restore_failed": [register names]`, the snapshot is kept, and the command exits 1.
Profile `stock` = restore the snapshot (all registers it saved).

## Safety invariants (validator in profiles.py; EVERY one needs a failing-then-passing test)
- I1 5 points, temps strictly increasing, pwm non-decreasing, pwm 0..255, temps 0..100 C.
- I2 pwm >= role floor at every point.
- I3-pump: header 7 is the pump of a custom water loop and runs at a CONSTANT speed: all 5 points equal, value >= 140 (flat curves use temps 35/50/60/68/75 C).
- I3 For role cpu (and any unknown role): pwm >= 204 at every point whose temp >= 70 C, and the last point reaches 255 at a temp <= 80 C. For role case: pwm >= 150 at points >= 75 C and last point 255 at <= 80 C.
- I4 Source plausibility (above). A source that reads 127 C or 0 C is rejected.
- I5 Before the first write, save a snapshot of every register that will change to `~/.local/state/k3power/stock-nct6798.json` (chip, header, enable, temp_sel, mode, step times, 5 points). Never overwrite an existing snapshot while the live curves still differ from stock-by-k3power (use a `"managed": true` marker in state); `restore` writes the snapshot back and clears the marker.
- I6 Read back every value after writing it. On mismatch or any OSError: restore the snapshot, print `FAIL: <step>`, exit 1.
- I7 `apply` is idempotent: a second run writes nothing (compare first) and says `already applied`.
- I8 (implemented 2026-12-03 as three phases, because the two-way rule below dipped between points on header 4: raise pwms, with every point whose temp moves set to 255 first; then move temps; then lower pwms to final values.) Order of writes per header: lower-risk first. When a new curve is hotter than the current one, write temps then pwms; otherwise write pwms then temps. Never leave a transient state where pwm is low at a high temp point. (Test with a fake that records write order.)

## CLI (`python3 -m k3power` and `~/.local/bin/k3power`)
- `status [--json]`: host, backend, per-header {n, role, rpm, pwm, enable, temp_sel, source_label, points}, temps (managed source, coretemp package, gpus via nvidia-smi if present), RAPL PL1/PL2, EPP/governor. JSON keys stable; test them.
- `init [--force]`: write default config for this host.
- `profiles`: list profiles with the curves.
- `apply <quiet|balanced|performance> [--dry-run]`; `restore`; `snapshot` (force-refresh only if not managed).
- `root-script`: print a bash script (to stdout) for Keno: group-writable RAPL PL1 (`constraint_0_power_limit_uw`) and cpufreq EPP via a udev/tmpfiles rule, plus a note for GPU fan control. NEVER executed by k3power. Header says `NEEDS KENO`.
- Exit codes: 0 ok, 1 FAIL, 2 refused by a safety gate or bad usage.

## Gates (task A)
G1 `cd ~/k3power && python3 -m unittest discover -s tests -v` -> `OK`, >= 30 tests, 0 skipped.
G2 `python3 -m k3power status --json` on the real machine parses as JSON, has 7 fans, backend `pc_nct6798`, and does not write anything.
G3 `python3 -m k3power apply quiet --dry-run` on the real machine exits 0, prints a per-header diff, and changes no `pwm*` file (compare `cat /sys/class/hwmon/hwmon1/pwm*` before and after).
G4 tests exist and pass for every invariant I1..I8, including: injected write failure on the 3rd write restores the snapshot (I6); readback mismatch restores (I6); second apply writes nothing (I7); write-order recorder (I8); headers 1/3/5/6 are never written by apply, restore, target or curve edits (hard stop); since 2026-12-08 they take only manual enable and duty as `aux` headers.
G5 Negative gates: a test asserts `validate()` rejects (a) pump pwm 0 at 30 C, (b) a curve whose last point is 200, (c) source reading 127 C.
Real-hardware writes are NOT part of task A. The orchestrator does the live apply.
