#!/bin/bash
# install.sh - install the userspace guard for the current user.
# The kernel side needs root: sudo ./hardening/harden-freeze.sh
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
BIN=${BIN:-$HOME/.local/bin}
UNIT=${UNIT:-$HOME/.config/systemd/user}

install -d "$BIN" "$UNIT"
install -m 0755 "$HERE/box-watchdog.py" "$BIN/box-watchdog.py"
install -m 0644 "$HERE/systemd/box-watchdog.service" "$UNIT/box-watchdog.service"
systemctl --user daemon-reload
systemctl --user enable --now box-watchdog.service
systemctl --user is-active box-watchdog.service

cat <<'EOF'

Userspace guard is running. Now the kernel layers, which need root:

    sudo ./hardening/harden-freeze.sh

That installs openssh-server, loads the hardware watchdog, sets
RuntimeWatchdogSec=20s, panic-on-hung-task, SysRq and the oomd slice limits.
EOF