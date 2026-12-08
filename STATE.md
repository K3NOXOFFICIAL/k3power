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
4. Laptop: kenos-laptop came online (ssh keno@100.86.254.83 works). Source is copied, untouched, into `vendor/zenpower/` (policy, learn, tune, daemon, 3 test files) plus `vendor/zenpower-cli` and `vendor/laptop-extras.txt` (unit, config). Baseline: 71 tests, 70 pass; the 1 error is `test_heal.py` reading `~/.local/bin/zenpower` (path only). Port plan: move the modules to `k3power/backends/zenbook/`, run the CLI via `runpy.run_path` so behaviour stays byte-identical, change only the `sys.path` line in the CLI and the test path, route `k3power` to it when DMI says Zenbook, keep the laptop's state paths (`~/.config/zenpower`, `~/.local/state/zenpower`) so the live `zenpower-auto.service` is not disturbed. Gate: all 71 tests green. Then copy the repo to the laptop as a new command only; do not touch the running daemon.
5. Independent review of the diff by a fresh reviewer before merge. Do not push or merge without Keno.

## Update 2026-12-04 (TUI + laptop port, built inline)
- Branch `feat/tui` (e84f3c0): `k3power tui` curses TUI for the PC backend (zenpower look and keys). Rendering/keys are curses-free and tested; actions go through backend apply/restore/verify behind a y/Enter confirm. 65 tests green. pty smoke on the real PC: draws, exits 0 on q, read-only.
- Branch `feat/zenbook` (5cc4d0a, on top of feat/tui): backend `zenbook` = zenpower ported unchanged into k3power/backends/zenbook/ (CLI byte-identical except sys.path line 17; lib/ modules identical). DMI detection, `k3power tui` runs the zenpower TUI on the laptop, `status` = zenpower --json, apply/restore/snapshot/verify refused (profile names differ). 147 tests green (incl. 71 ported).
- NOT done: independent review (the Agent tool was blocked by a hook that rewrites prompts); copy to the laptop and a real-terminal run there (needs Keno's yes, writes on kenos-laptop); zenbook negative gate was only partly conclusive (errors, not assertion failures); daemon/systemd unit; PC fan curves still need the reboot + post_reboot.sh; nothing merged or pushed.

- Merge notes and checklist: docs/PR-tui-zenbook.md. Laptop run done 2026-12-04 (status JSON + TUI draw + q exit from /dev/shm, copy removed).

## Update 2026-12-04 late: manual fan controls (Keno said yes, relaxes SPEC v0)
- feat/zenbook 6b15a2c + 13f59f1: backend set_manual/set_auto/release_all/guard/set_mode/set_curve (managed headers only, enable 1/5, mode 0/1, base pwm only in manual). Floors: radiator never below cpu floor, case fan 0 only below 55 C, 255 at/above 80 C or with no trusted sensor, pump untouched. TUI: fan rows (m manual/auto, +/- duty, 0 off, d DC/PWM, c curve editor), guard every 1 s, release to auto on exit/SIGTERM. `k3power release` = every manual fan back to auto (use after a crash). 174 tests green. Not run on real fans (no live writes yet).
- Headers 1/3/5/6 stay unmanaged: name them under roles in ~/.config/k3power/pc.json to control them. A kill -9 leaves manual fans at their last duty: run `k3power release`.

## Update 2026-12-08: per-fan on/off in the TUI, also for fans without rpm (branch feat/fan-onoff, on feat/k3power-integrated fe320c0)
- Why: headers 1/3/5/6 report rpm 0 (live: enable 5, mode PWM, pwm 255/110/255/255) and sat in `ignore`, so the TUI gave them no row.
- New `aux` class (config key `aux`, default = `ignore` list; `"aux": []` opts out): manual enable (1/5) and duty only, same floors (51; 0 only below 55 C source), full speed at 80 C or no trusted sensor, 1 s guard, release on exit. No curve, temp_sel, mode, step, profile, snapshot or target writes (`_write` refuses them).
- TUI: every fan row has `o` = on/off (off asks y/Enter, `o` again = back to the hardware curve); aux rows have no `d`/`c`. A refused off (radiator floor 64, heat) says so. `status()` fans carry `aux: bool`; role stays "ignored" (contract kept).
- Tests: 208 OK (was 200). Negative gate: source set aside, 8 tests fail/error; restored, all pass. Old tests updated for the new contract: status key set, "header 3 has no row", "header 3 refused" (now opt-out via `aux: []`).
- Read-only render on the real chip OK (fans 1/3/5/6 show "aux ... no tach"). NO live write done.
- Open: independent review; live smoke of `o` on the no-tach fan (needs Keno's yes; do it with source below 55 C and watch the case/CPU temps); merge into feat/k3power-integrated; nothing pushed.
- Review fixes 2026-12-08 (reviewer: PASS WITH FIXES): `guard()` lifts an off fan to its floor once the source is at or above 55 C (was only at 80 C); `o` calls `switch_off()`, which refuses with no write when off is not allowed (radiator, pump, 55 C or more, no sensor) instead of clamping and locking the fan in manual; release touches only aux headers k3power took manual (state file `aux-manual.json`, so `k3power release` still works after a crash); `"aux": null` and out-of-range entries handled; OFF on a no-rpm fan reads "OFF (unconfirmed: no rpm)". 213 tests OK; with the fixes set aside the new tests fail.

## Update 2026-12-08 (2): fan/pump mode, groups, per-header and per-group profiles (branch feat/fan-groups, on feat/fan-onoff d168ab2)
- Backend (a25f32b + TUI commit after it): `set_role` (case/cpu/pump/aux, saved to pc.json; refused while managed or manual; leaving pump needs `allow_unpump`), `set_group` (one group per header), `set_profile` (header int or group name; own beats group beats default), `apply(profile, headers=)` + `apply_assigned(headers)`, `group_manual/off/auto` (off is all-or-nothing, pump skipped). `status()` adds per-fan `group`/`assigned` and top-level `groups`.
- TUI: fan rows `R` fan/pump/aux (confirm; pump warning), `g` group (cycle), `p` profile (cycle, writes the curve); group rows `o` on/off, `m` manual/auto, `+/-` duty, `p` profile.
- Tests 239 OK (was 213). Negative gate: with the feature set aside 27 tests fail or error. Read-only render on the real chip OK; no pc.json written, no live write.
- Not done: independent review of this branch; live smoke (needs Keno's yes: role switch writes pc.json, profile writes curves); merge feat/fan-onoff and feat/fan-groups into feat/k3power-integrated; CLI commands for groups (TUI only for now).
- Ctrl+C fix 2026-12-08: `tui.run()` catches KeyboardInterrupt (quit like q; fans still released by release_on_exit). tests/test_tui_quit.py runs the real TUI on a pty against the fake sysfs: Ctrl+C was a traceback before, q was already clean; both exit 0 now. 215 tests OK.
- Review 2 fixes 2026-12-08 (reviewer: PASS WITH FIXES), all on feat/fan-groups: set_role/set_group/set_profile re-read pc.json first (a stale save no longer undoes an outside edit, e.g. pump turned back into a fan); `assign_profile` = check manual first, save, apply, roll back the assignment on any failure; clearing a profile gives the header its stock curve back from the snapshot (`release_curves`); group `+/-` uses `group_step` and moves only members already manual; bad types in `groups`/`profiles` are skipped instead of crashing startup. Ctrl+C fix merged in. 247 tests OK; with the fixes set aside 6 new tests fail.
- Known, by design: after any manual use of a curve fan the state stays managed until `restore`, and a role switch needs that restore first.
