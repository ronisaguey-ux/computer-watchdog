#!/bin/bash
# dickcheese-boot - runs once after the dickcheese reboot.
# Verifies the upgrade actually landed, resumes the fleet, then wakes the agent
# with the evidence so he can double-check it and report to the owner.
set -uo pipefail
OWNER=${DICKCHEESE_OWNER:-roni-saguey}
OWNER_HOME=$(getent passwd "$OWNER" | cut -d: -f6)
OWNER_UID=$(id -u "$OWNER")
RT=/run/user/$OWNER_UID
STATE=/var/lib/dickcheese
LOG=/var/log/dickcheese-boot.log
PIN_FILE=$OWNER_HOME/.local/state/opencode/openbot_session

log() { echo "$(date -Is) $*" >> "$LOG"; }
userctl() { runuser -u "$OWNER" -- env XDG_RUNTIME_DIR="$RT" DBUS_SESSION_BUS_ADDRESS="unix:path=$RT/bus" systemctl --user "$@"; }
asowner() { runuser -u "$OWNER" -- env XDG_RUNTIME_DIR="$RT" DBUS_SESSION_BUS_ADDRESS="unix:path=$RT/bus" HOME="$OWNER_HOME" PATH="$OWNER_HOME/.local/bin:/usr/local/bin:/usr/bin:/bin" "$@"; }

: > "$LOG"
log "=== dickcheese-boot start"
[ -f "$STATE/pending" ] || { log "no pending flag, exiting"; exit 0; }

# wait for the network, bounded
for i in $(seq 1 30); do
  ping -c1 -W1 1.1.1.1 >/dev/null 2>&1 && break
  sleep 2
done
log "network: $(ping -c1 -W2 1.1.1.1 >/dev/null 2>&1 && echo up || echo down)"

# --- verify ---------------------------------------------------------------
KERNEL=$(uname -r)
CHROME=$(dpkg-query -W -f='${Version}' google-chrome-stable 2>/dev/null || echo none)
CHROME_BIN=$(google-chrome-stable --version 2>/dev/null | awk '{print $3}')
AUDIT=$(dpkg --audit 2>&1)
FAILED_SYS=$(systemctl list-units --failed --no-legend --plain 2>/dev/null | wc -l)
DISK=$(df -h / | awk 'NR==2{print $4" free ("$5" used)"}')
MEM=$(awk '/MemAvailable/{print int($2/1024)"MB available"}' /proc/meminfo)
SWAP=$(free -m | awk '/Swap:/{print $3"MB used / "$2"MB"}')
WATCHDOG=$(systemctl show -p RuntimeWatchdogUSec --value)
ZRAM=$(ls /sys/block/zram0/disksize >/dev/null 2>&1 && echo yes || echo no)
log "verify kernel=$KERNEL chrome_pkg=$CHROME chrome_bin=$CHROME_BIN audit=${AUDIT:-clean} failed=$FAILED_SYS disk=$DISK mem=$MEM swap=$SWAP watchdog=$WATCHDOG zram=$ZRAM"

# --- remote recovery path: can the watcher machine still get in? -----------
ACER_HOST=${DICKCHEESE_ACER:-roni@192.168.86.27}
# Agent (on this box) that receives the boot report.
TELE_AGENT=${DICKCHEESE_TELE_AGENT:-gideon}
SSHD=$(systemctl is-active ssh 2>/dev/null)
SSHD_ENABLED=$(systemctl is-enabled ssh 2>/dev/null)
PORT22=$(ss -ltn 2>/dev/null | awk '$4 ~ /:22$/ {c++} END {print c+0}')
ACER_SSH=$(asowner timeout 40 ssh -i "$OWNER_HOME/.ssh/lab_agent_ed25519" \
  -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=accept-new \
  "$ACER_HOST" 'timeout 12 ssh -o BatchMode=yes hp-envy "echo ACER-TO-BOX-OK"' 2>&1 | tail -1)
log "sshd=$SSHD enabled=$SSHD_ENABLED port22_listeners=$PORT22 acer_access=${ACER_SSH:-none}"

# --- wait for the user manager ---------------------------------------------
# lingering is enabled, so the user manager starts at boot without a login; it
# still takes a few seconds, and every userctl below needs its bus.
for i in $(seq 1 60); do
  [ -S "$RT/bus" ] && break
  sleep 2
done
log "user bus: $([ -S "$RT/bus" ] && echo up || echo MISSING after 120s)"

# --- resume --------------------------------------------------------------
log "starting opencode2-serve"
userctl start opencode2-serve.service >/dev/null 2>&1
for i in $(seq 1 20); do
  ss -ltn 2>/dev/null | grep -q ':49374' && break
  sleep 1
done
log "serve: $(ss -ltn 2>/dev/null | grep -c ':49374') listener(s)"

log "resuming the fleet"
asowner "$OWNER_HOME/.local/bin/stack-boot-resume" >> "$LOG" 2>&1
FAILED_USER=$(userctl list-units --failed --no-legend --plain 2>/dev/null | wc -l)
LOAD=$(cat /proc/loadavg)
log "resume done: user_failed=$FAILED_USER load=$LOAD"
# --- heartbeat: the watcher was told to stay quiet, tell it to start again --
HB_RESULT=$(asowner timeout 40 ssh -i "$OWNER_HOME/.ssh/lab_agent_ed25519" \
  -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=accept-new \
  "$ACER_HOST" 'rm -f ~/.heartbeat/hp-envy.disabled && echo rearmed' 2>&1 | tail -1)
log "heartbeat: ${HB_RESULT:-rearm failed}"
for i in $(seq 1 36); do
  BEAT_AGE=$(asowner timeout 20 ssh -i "$OWNER_HOME/.ssh/lab_agent_ed25519" \
    -o BatchMode=yes -o ConnectTimeout=5 "$ACER_HOST" \
    'f=~/.heartbeat/hp-envy.latest.json; [ -f "$f" ] && echo $(( $(date +%s) - $(stat -c %Y "$f") ))' 2>/dev/null | tail -1)
  case "$BEAT_AGE" in ''|*[!0-9]*) BEAT_AGE=9999 ;; esac
  [ "$BEAT_AGE" -lt 600 ] && break
  sleep 5
done
log "heartbeat: newest beat ${BEAT_AGE:-unknown}s old"
HB_STATE=$([ "${BEAT_AGE:-9999}" -lt 600 ] && echo beating || echo STALE)

# --- report -------------------------------------------------------------
REPORT=$(printf '%s\n' \
  "dickcheese done: box is back." \
  "kernel $KERNEL | chrome $CHROME (bin $CHROME_BIN) | dpkg ${AUDIT:-clean}" \
  "failed: system $FAILED_SYS, user $FAILED_USER | $DISK | $MEM | swap $SWAP" \
  "watchdog $WATCHDOG | zram $ZRAM | load $LOAD" \
  "ssh: $SSHD (port22=$PORT22) | watcher access: ${ACER_SSH:-FAILED}" \
  "heartbeat: $HB_STATE (${BEAT_AGE:-?}s old), watcher ${HB_RESULT:-not rearmed}" \
  "fleet resumed: $(asowner "$OWNER_HOME/.local/bin/pause" --list 2>/dev/null | tr '\n' ';' | cut -c1-160)")

log "report: $REPORT"
asowner "$OWNER_HOME/.local/bin/tele-send-agent" "$TELE_AGENT" "$REPORT" >> "$LOG" 2>&1
log "tele rc=$?"

if [ -r "$PIN_FILE" ]; then
  PIN=$(cat "$PIN_FILE")
  if [ -n "$PIN" ]; then
    asowner "$OWNER_HOME/.local/bin/oc2" send "$PIN" \
      "$REPORT

OWNER: dickcheese finished and the fleet is back up. Verify it properly and report on tele: 1) systemctl --user list-units --failed, 2) the tail of $LOG, 3) journalctl -b -p err, 4) confirm the hardened settings (RuntimeWatchdogUSec, hung_task_panic, zram). Fix anything broken before you reply." >> "$LOG" 2>&1
    log "wake rc=$?"
  fi
else
  log "no pin file - could not wake $TELE_AGENT"
fi

rm -f "$STATE/pending"
systemctl disable dickcheese-boot.service >/dev/null 2>&1
log "=== dickcheese-boot done"