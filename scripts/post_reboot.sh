#!/bin/bash
# One shot for kenos-pc after a reboot: apply the quiet fan profile, check that the fans really
# follow it, run a short CPU load test, and roll back to stock on any failure.
# Needs no root. Final line is OK or FAIL: <step>. Exit code 0 or 1.
set -uo pipefail
cd "$(dirname "$0")/.."
K="python3 -m k3power"

H=""
for h in /sys/class/hwmon/hwmon*; do [ "$(cat "$h/name" 2>/dev/null)" = nct6798 ] && H=$h; done
[ -n "$H" ] || { echo "FAIL: preflight, no nct6798 chip"; exit 1; }

# Preflight: a reboot resets the step times to the BIOS value 0. Anything else means no reset yet.
for n in 2 4 7; do
  su=$(cat "$H/pwm${n}_step_up_time"); sd=$(cat "$H/pwm${n}_step_down_time")
  if [ "$su" != 0 ] || [ "$sd" != 0 ]; then
    echo "FAIL: preflight, pwm$n step times are $su/$sd, not 0/0. Reboot the PC first."; exit 1
  fi
done

systemctl --user stop k3power-guard 2>/dev/null   # only exists before a reboot

echo "== apply quiet"
$K apply quiet || { echo "FAIL: apply"; exit 1; }

echo "== wait 20 s, then check the fans follow the curves"
sleep 20
$K verify || { echo "== not following, restoring stock"; $K restore; echo "FAIL: verify"; exit 1; }

echo "== load test: 12 threads, 60 s (aborts at PECI 88 C or coretemp 85 C)"
python3 scripts/loadtest.py 60 12 || { echo "== load test failed, restoring stock"; $K restore; echo "FAIL: load test"; exit 1; }

echo "== verify again after load"
sleep 15
$K verify || { $K restore; echo "FAIL: verify after load"; exit 1; }
echo OK
