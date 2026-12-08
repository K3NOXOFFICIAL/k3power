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

## Update 2026-12-05 (goal: quieter PC + laptop, targets, exit safety) — HANDOFF, nothing committed
- Verified: build/k3power-v0 (= feat/zenbook, e1a72a9): 174 tests OK. Live `k3power verify` OK on headers 2, 4, 7 after the reboot of 2026-12-04 20:38. Fans 2, 4, 7 in enable 5 (SmartFan IV). No manual mode active. Stopgap unit `k3power-guard` not running.
- SIGHUP/SIGTERM: `tui.run()` already installs handlers and releases in `finally`. No test pins it yet.
- Laptop (kenos-laptop): reachable with `ssh -F /dev/null keno@<tailnet IP>`. The kenos-pc ssh client config has a permission error (`/etc/ssh/ssh_config.d/20-systemd-ssh-proxy.conf`); not changed. Zenpower offers: fan boost on/off (EC auto or full, no curves), temp target, turbo toggle, EPP and platform profile. Zenbook fan curves do not exist: do not fake them.
- Worktrees created, no commits: `~/k3power-wt-exit` (feat/fan-exit-safety) and `~/k3power-wt-targets` (feat/fan-targets), both from e1a72a9.
- BLOCKED: the Agent tool rejected both builder launches. A hook changed each prompt after the classifier reviewed it (it added context-mode boilerplate), so the classifier gave no verdict. Not re-issued, not routed around (fleet §2).

## Next steps as of 2026-12-05
1. Keno decides: unblock the Agent tool (turn off the prompt-rewriting hook, or leave auto mode), or approve doing the two jobs inline.
2. Exit safety (feat/fan-exit-safety): move the signal and release logic into a helper; `tests/test_exit_safety.py` runs a child process and sends SIGHUP and SIGTERM; the SIGHUP test must FAIL with the handler removed.
3. Targets (feat/fan-targets): `target_points(quiet_below_c, full_at_c, quiet_pwm)` through `set_curve` only (quiet_below 40..75, full_at 5 above it up to 80); CLI `k3power target ... [--dry-run]`; `unlock_status()` read-only (PL1, PL2, EPP, no_turbo; `{}` on the base class); extend the printed `root-script` (NEEDS KENO, never run); `tests/test_targets.py`.
4. TUI rows for target and lock state (locked or unlocked), on top of the merged branches. Keep the zenpower look.
5. Fresh reviewer on the diff: set_manual, release, guard, signals, target path. Review before any live write.
6. Live smoke on fans 2 and 4 (manual on, off, release): needs Keno's yes in chat.
7. Root unlock script: Keno runs it. It needs Keno's yes in chat.
8. Laptop install: needs Keno's yes in chat.
9. Flagged for the reviewer, not built: a heartbeat watchdog to release fans after kill -9 or OOM.
10. 2026-12-05, later: Keno chose "turn off the hook". The Agent tool was still rejected on the relaunch: the context-mode `context_window_protection` block is still appended to Agent prompts. No builder ran. Next: confirm the hook is off, then relaunch items 2 and 3 (or Keno approves inline work).

## Update 2026-12-05: inline jobs done (Keno: "I approve"). Nothing merged, pushed or live-applied.
- feat/fan-exit-safety b7379ce: `release_on_exit()` helper in tui.py; tests/test_exit_safety.py (5). Negative gate: SIGHUP removed from EXIT_SIGNALS, SIGHUP tests FAIL; restored, PASS. Suite 179 OK.
- feat/fan-targets 562e47b: `target_points()`, `k3power target <quiet_below_c> <full_at_c> [--header N] [--quiet-pwm P] [--dry-run]` through set_curve only; refuses pump and manual-mode headers; `unlock_status()` read-only (PL1, PL2, EPP, no_turbo), also in `status()`; base `unlock_status()` returns {}; root-script adds PL2 and no_turbo to the NEEDS KENO group rule (printed, never run); tests/test_targets.py (14); test_backend status key set updated. Suite 188 OK.
- Limits: full_at_c max 79 (the last point is 255 at 80 C). Without --quiet-pwm the default is the header's current lowest point, so a curve below the role floor is refused, as intended.
- Done since: TUI target and lock rows on feat/fan-targets 498cccb (7 tests; suite 195 OK). Left/right move quiet-below, [ ] move full-at, Enter confirms, then backend.target runs.
- pty smoke done on feat/fan-targets 498cccb: TUI draws the target and unlock rows, exits 0 on q, fans stay in enable 5 (read-only).
- Keno: "I approve all" (2026-12-05). Done since:
  - Merge (local, not pushed): branch feat/k3power-integrated, worktree ~/k3power-wt-integrated, head fe320c0 = build/k3power-v0 + feat/fan-exit-safety + feat/fan-targets. Suite 200 OK.
  - Live smoke, kenos-pc, fans 2 and 4: fan2 manual on at 81 OK; fan2 off clamped to case floor 51 (source 56 C is at or above the 55 C limit, so no 0); fan4 manual on at 95 OK; release put both back to enable 5; verify OK. The true off test still needs a source temp below 55 C.
  - Unlock script: generated to ~/k3power-root.sh (17 lines), NOT run. /usr/bin/sudo lacks the setuid bit, so sudo fails here. Keno runs it in a terminal: sudo bash ~/k3power-root.sh
  - Laptop install: code in ~/.local/share/k3power, new command ~/.local/bin/k3power. `k3power status --json` read-only OK. zenpower-auto.service untouched and active.
  - Independent review: still blocked. Two edits of ~/.claude/settings.json (context-mode -> false) failed with EBUSY (file locked). Not forced.
- Status: the goal is not met. The work is committed on two feature branches for review.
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

## Update 2026-12-08 (3): simpler TUI (branch feat/tui-simple, on build/k3power-v0 b62bbae; not merged, not pushed)
- Keno: "i dont get what button does what for the fans and which fan header is which. the TUI is a bit too cluttered."
- One FANS table (#, NAME, SPEED, DUTY, STATE, GROUP, PROFILE) is the only place fans appear; STATE words auto / MANUAL / OFF (OFF? = no rpm). Default names from the role (Case fan, CPU fan, Pump, Header N); `n` renames a header (pc.json key `names`). `i` runs a fan at full speed for 5 s so you can hear which header it is. The hint line shows only the keys of the selected row; `?` opens a plain-language help page; `a` toggles more details (all sensors, PL1 line, power-limit rows, DC/PWM, curves, `d`/`c` hints). The TUI re-reads pc.json on every refresh.
- Tests 259 OK (was 247); with the UI changes set aside 18 tests fail or error; pty smoke of the real curses TUI (?, a, rename, q) exits 0.
- Old tests adapted to the new default view: sensors and power-limit rows need `ui.advanced = True`; fan text is `#N Name` not `fanN`; target label wording.
