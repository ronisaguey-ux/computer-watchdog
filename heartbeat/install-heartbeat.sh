#!/bin/bash
# install-heartbeat.sh - install the heartbeat on this machine.
#
#   ./install-heartbeat.sh send    # on the machine to be watched (hp-envy)
#   ./install-heartbeat.sh watch   # on the machine that watches (acer)
#
# Everything lands in ~/.local/bin and ~/.config/systemd/user; no root needed.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
ROLE=${1:-}
BIN=${BIN:-$HOME/.local/bin}
UNIT=${UNIT:-$HOME/.config/systemd/user}
install -d "$BIN" "$UNIT"

case "$ROLE" in
  send)
    install -m 0755 "$HERE/heartbeat-send.py" "$BIN/heartbeat-send.py"
    install -m 0644 "$HERE/../systemd/heartbeat-send.service" "$UNIT/heartbeat-send.service"
    install -m 0644 "$HERE/../systemd/heartbeat-send.timer" "$UNIT/heartbeat-send.timer"
    systemctl --user daemon-reload
    systemctl --user enable --now heartbeat-send.timer
    systemctl --user start heartbeat-send.service
    echo "sender installed; first beat:"
    "$BIN/heartbeat-send.py" || echo "WARNING: first beat failed (network or watcher down)"
    ;;
  watch)
    install -m 0755 "$HERE/heartbeat-watch.py" "$BIN/heartbeat-watch.py"
    install -m 0644 "$HERE/../systemd/heartbeat-watch.service" "$UNIT/heartbeat-watch.service"
    install -m 0644 "$HERE/../systemd/heartbeat-watch.timer" "$UNIT/heartbeat-watch.timer"
    systemctl --user daemon-reload
    systemctl --user enable --now heartbeat-watch.timer
    "$BIN/heartbeat-watch.py" || true
    ;;
  *)
    echo "usage: $0 send|watch" >&2
    exit 2
    ;;
esac

systemctl --user list-timers --no-legend | grep heartbeat || true