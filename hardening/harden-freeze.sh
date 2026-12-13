#!/bin/bash
# harden-freeze.sh - root only. Turns a hard freeze into a 20-second reboot.
# Idempotent: safe to run on every boot or every re-install.
#
#   sudo ./harden-freeze.sh
#
# Every layer writes a log line to /var/log/freeze-hardening.log.
set -u
LOG=/var/log/freeze-hardening.log
touch "$LOG" 2>/dev/null; exec >>"$LOG" 2>&1
echo "=== $(date -Is) harden start"
if [ "$(id -u)" != "0" ]; then echo "must run as root"; exit 1; fi

# --- 1. remote recovery path: SSH ------------------------------------------
# Without this you cannot repair the box from another machine.
DEBIAN_FRONTEND=noninteractive apt-get update -qq
DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get install -y -qq openssh-server
ssh-keygen -A >/dev/null 2>&1
install -d -m 755 /etc/ssh/sshd_config.d
printf 'PubkeyAuthentication yes\nPasswordAuthentication yes\nPermitRootLogin no\n' \
  > /etc/ssh/sshd_config.d/00-recovery.conf
systemctl enable ssh >/dev/null 2>&1
systemctl restart ssh

# --- 2. hardware watchdog ---------------------------------------------------
# iTCO_wdt is the Intel chipset timer; softdog is a pure-software fallback
# that still gives systemd something to kick.
rmmod softdog 2>/dev/null
modprobe iTCO_wdt 2>/dev/null || modprobe iTCO_wdt force=1 2>/dev/null
sleep 1
if [ -e /dev/watchdog ]; then
  MOD=$(lsmod | awk '/^iTCO_wdt/{print "iTCO_wdt"; exit}')
  [ -z "$MOD" ] && MOD=softdog
else
  modprobe softdog
  MOD=softdog
fi
echo "$MOD" > /etc/modules-load.d/watchdog.conf
if [ -e /dev/watchdog ]; then
  chgrp systemd-journal /dev/watchdog 2>/dev/null
  chmod 0640 /dev/watchdog 2>/dev/null
  echo "watchdog device loaded: $MOD"
else
  echo "WARNING: no /dev/watchdog - kernel watchdog unavailable"
fi

# --- 3. systemd keeps the timer alive; a stalled PID1 = hardware reset ------
setcfg() {
  local f=$1 k=$2 v=$3
  sed -i -E "s|^#?[[:space:]]*${k}=.*|${k}=${v}|" "$f"
  grep -qE "^[[:space:]]*${k}=" "$f" || echo "${k}=${v}" >> "$f"
}
setcfg /etc/systemd/system.conf RuntimeWatchdogSec 20s
setcfg /etc/systemd/system.conf RebootWatchdogSec 180s
setcfg /etc/systemd/system.conf ShutdownWatchdogSec 10min

# --- 4. one hung user unit must not wedge dbus for the whole desktop -------
setcfg /etc/systemd/user.conf DefaultTimeoutStopSec 30s
setcfg /etc/systemd/user.conf DefaultTimeoutStartSec 60s

# --- 5. kernel: stalled task / soft lockup => panic => auto reboot ---------
cat > /etc/sysctl.d/99-freeze-recovery.conf <<'EOF'
kernel.panic = 10
kernel.panic_on_oops = 1
kernel.panic_on_warn = 0
kernel.hung_task_panic = 1
kernel.hung_task_timeout_secs = 120
kernel.hung_task_check_count = 4194304
kernel.softlockup_panic = 1
kernel.nmi_watchdog = 1
kernel.sysrq = 1
vm.min_free_kbytes = 262144
EOF
sysctl --system >/dev/null 2>&1 || sysctl -p /etc/sysctl.d/99-freeze-recovery.conf

# --- 6. oomd kills the hog inside the user slice before the box thrashes ---
install -d -m 755 /etc/systemd/system/user.slice.d
printf '[Slice]\nManagedOOMMemoryPressure=kill\nManagedOOMMemoryPressureLimit=90%%\n' \
  > /etc/systemd/system/user.slice.d/oomd.conf
systemctl enable --now systemd-oomd >/dev/null 2>&1
systemctl daemon-reexec

# --- 7. magic SysRq survives a dead session (Alt+SysRq+B, R E I S U B) ----
printf 'kernel.sysrq = 1\n' > /etc/sysctl.d/99-sysrq.conf
sysctl -q -w kernel.sysrq=1

# --- 8. verify -------------------------------------------------------------
echo "--- verify"
echo "module=$(cat /etc/modules-load.d/watchdog.conf 2>/dev/null)"
echo "device=$(ls -l /dev/watchdog 2>&1)"
echo "runtime_watchdog=$(systemctl show -p RuntimeWatchdogUSec --value)"
echo "ssh=$(systemctl is-active ssh) enabled=$(systemctl is-enabled ssh)"
sysctl kernel.panic kernel.hung_task_panic kernel.hung_task_timeout_secs \
       kernel.softlockup_panic kernel.sysrq vm.min_free_kbytes
echo "=== harden done $(date -Is)"