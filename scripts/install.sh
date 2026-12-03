#!/bin/bash
# Install the `k3power` command for this user (no root): a small wrapper in ~/.local/bin.
# Safe to run twice. Does not start any service and does not change any fan setting.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
BIN="$HOME/.local/bin"
mkdir -p "$BIN"
cat > "$BIN/k3power" <<EOF
#!/bin/sh
PYTHONPATH="$REPO\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -m k3power "\$@"
EOF
chmod +x "$BIN/k3power"
"$BIN/k3power" profiles >/dev/null
echo "OK: $BIN/k3power -> $REPO"
