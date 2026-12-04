# k3power tui + zenbook backend (ready for Keno's merge)

Branches: `feat/tui` (e84f3c0) then `feat/zenbook` (5cc4d0a, f63d7d2), stacked. Merge `feat/zenbook` into `build/k3power-v0` to get both. Nothing is pushed or merged yet.

## What
- `k3power tui` for the PC (nct6798): zenpower look and keys. Temps, fans, profiles quiet/balanced/performance, verify, restore. No write path of its own; every action goes through backend apply/restore/verify behind a y/Enter confirm.
- Backend `zenbook`: zenpower CLI + TUI ported unchanged (CLI differs only in the sys.path line 17; lib/ modules identical). Selected by DMI product name. `k3power tui` on the laptop runs the zenpower TUI. `status` = zenpower `--json`. `apply/restore/snapshot/verify` are refused there (profile names differ). Laptop state paths kept, so zenpower-auto.service is undisturbed.

## Checks run
- `python3 -I -m unittest discover -s tests`: 147 OK (PC backend, TUI, zenbook detection and port tests, 71 ported zenpower tests; path fix in test_heal only).
- PC pty smoke 100x30: draws, exit 0 on q, read-only.
- Laptop (kenos-laptop) run from /dev/shm: `k3power status` returned JSON; `k3power tui` drew ZENPOWER + TEMP, exit 0 on q; temp copy removed; nothing written under ~/.config or ~/.local.
- Negative gates: breaking DMI detection fails test_dmi_zenbook_selects_zenbook_backend; the forbidden-write check flags step_* and *_enable names.

## Not done
- Independent fresh-context review (Agent tool blocked by a prompt-rewriting hook).
- Daemon, systemd unit and install of k3power on the laptop (needs Keno's yes; zenpower-auto.service stays the live controller).
- PC fan curves: reboot, then `bash ~/k3power/scripts/post_reboot.sh`.
- TUI shows source temp, coretemp and GPUs from `status()`; CPUTIN/SYSTIN rows not added.

## Merge steps (Keno)
1. Review the diff: `git diff build/k3power-v0...feat/zenbook`.
2. `git checkout build/k3power-v0 && git merge --ff-only feat/zenbook`.
3. Remove worktrees: `git worktree remove ~/k3power-wt-tui` and `~/k3power-wt-zenbook`.
