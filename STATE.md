# k3power STATE (2026-12-03, kenos-pc)

## Set up
- Repo `~/k3power`, branch `build/k3power-v0` (HEAD 80c61fd). Python 3.14, stdlib only. Contract: `docs/SPEC.md`.
- `python3 -m k3power status|profiles|apply <quiet|balanced|performance> [--dry-run]|restore|snapshot|init|root-script` (PC backend `pc_nct6798`, programs nct6798 SmartFan IV curves). 52 unit tests: `python3 -m unittest discover -s tests`.
- Installed: `scripts/install.sh` put a wrapper at `~/.local/bin/k3power` (no service). `k3power verify` checks the live fan output follows the curve; `scripts/post_reboot.sh` applies quiet, verifies, load-tests and rolls back on any failure (it refuses before a reboot).
- No systemd unit for k3power itself yet.
- Stopgap running now: user unit `k3power-guard` (transient, from `scripts/guard_manual.py`): fans 2 and 4 in manual mode at pwm 178/139, full speed above 80 C PECI, full speed then auto on exit. It disappears at reboot.

## Status quo
- Goal: quieter PC and laptop. PC: NOT finished. Laptop: NOT started (kenos-laptop offline, zenpower code only exists there in `~/.local/share/zenpower`, user `keno`).
- Hardware (kenos-pc, nct6798): header 7 = loop pump (about 4485 rpm), ignores PWM, leave alone. Header 2 = case fan, header 4 = radiator/cpu fan, both PWM, work in manual mode. Headers 1/3/5/6: no tach, maybe 3-pin fans; `pwmN_mode=0` is refused (EINVAL), so they cannot be slowed from Linux.
- Broken by my live writes: step-time writes (400 ms grid, BIOS 0 not restorable) and curve writes left SmartFan IV on headers 2/4/7 not following temperature. A reboot clears it. Now banned in code (tests prove no `step_` write ever).
- Chip forces the last curve point pwm to 255. Auto mode holds the last output, so never leave manual mode at a low pwm.
- Cooling is strong: 12-thread load peaks at PECI 76 C with the pump at full speed.
- Root-only knobs (RAPL PL1 125 W, EPP `performance`, GPU fans) are not touched. `k3power root-script` prints a script; nothing ran.

## Open TODOs
1. Keno chose "reboot later" (2026-12-03). After the reboot run `bash ~/k3power/scripts/post_reboot.sh` (apply, verify, load test, auto rollback). If verify fails on 2/4, switch to a manual-mode daemon (floors: fan 2 >= 115, fan 4 any).
2. Keno: BIOS Q-Fan: set the 3-pin headers to DC mode (software cannot).
3. Build daemon + user unit + install script (reapply after boot/resume), TUI, `zenbook` passthrough backend.
4. Laptop: when kenos-laptop is on Tailscale, copy `~/.local/share/zenpower` and `~/.local/bin/zenpower`, port as the `zenbook` backend; gate = its 68 tests green.
5. Independent review of the diff by a fresh reviewer before merge. Do not push or merge without Keno.
