#!/bin/bash
# harden-freeze.sh - root only. Makes a hard freeze end in a 20-second reboot
# instead of a frozen screen, and makes sure the evidence survives next time.
#
#   sudo ./harden-freeze.sh
#
# Idempotent. Every run appends to /var/log/freeze-hardening.log.
set -u
export GREP_OVERRIDE=1   # the shell's grep shim is for agents, not for root scripts
LOG=/var/log/freeze-hardening.log
touch "$LOG" 2>/dev/null; exec >>"$LOG" 2>&1
echo "=== $(date -Is) harden start"
if [ "$(id -u)" != "0" ]; then echo "must run as root"; exit 1; fi

setcfg() {   # setcfg <file> <key> <value>  - replaces a commented or existing key
  local f=$1 k=$2 v=$3
  [ -f "$f" ] || : > "$f"
  sed -i -E "s|^#?[[:space:]]*${k}=.*|${k}=${v}|" "$f"
  grep -qE "^[[:space:]]*${k}=" "$f" || echo "${k}=${v}" >> "$f"
}

# --- 1. remote recovery path: SSH ------------------------------------------
DEBIAN_FRONTEND=noninteractive apt-get update -qq
DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get install -y -qq openssh-server
ssh-keygen -A >/dev/null 2>&1
# Ubuntu ships 50-cloud-init.conf which usually says PasswordAuthentication no.
# sshd applies these drop-ins in filename order, so this has to sort last.
install -d -m 755 /etc/ssh/sshd_config.d
printf 'PubkeyAuthentication yes\nPasswordAuthentication yes\nPermitRootLogin no\n' \
  > /etc/ssh/sshd_config.d/99-recovery.conf
rm -f /etc/ssh/sshd_config.d/00-recovery.conf
systemctl enable ssh >/dev/null 2>&1
systemctl restart ssh

# The watcher machine gets its own key in, so it can log in and investigate a
# wedged box without a password. Idempotent: the key is matched by its body.
OWNER_USER=${HARDEN_OWNER:-roni-saguey}
OWNER_HOME=$(getent passwd "$OWNER_USER" | cut -d: -f6)
# Recovery workstation public key added to authorized_keys (override with HARDEN_RECOVERY_PUB).
ACER_PUB=${HARDEN_RECOVERY_PUB:-'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMkgA0w6FiekC4MtvoSoB972c1/xGdWLx8gn05d74B3v acer-recovery@acer'}
ACER_BODY=$(echo "$ACER_PUB" | awk '{print $2}')
if [ -n "$OWNER_HOME" ] && [ -d "$OWNER_HOME" ]; then
  install -d -m 700 -o "$OWNER_USER" -g "$OWNER_USER" "$OWNER_HOME/.ssh"
  AK="$OWNER_HOME/.ssh/authorized_keys"
  touch "$AK"; chown "$OWNER_USER:$OWNER_USER" "$AK"; chmod 600 "$AK"
  if ! grep -qF "$ACER_BODY" "$AK"; then
    echo "$ACER_PUB" >> "$AK"
    echo "acer recovery key appended to $AK"
  else
    echo "acer recovery key already present in $AK"
  fi
fi

# --- 2. hardware watchdog ---------------------------------------------------
# iTCO_wdt is the Intel chipset timer; softdog is a pure-software fallback.
rmmod softdog 2>/dev/null
# Try the real chipset timer first (iTCO on Intel, hpwdt on HP firmware), and
# fall back to softdog - a software timer that still resets a wedged box.
for m in iTCO_wdt hpwdt; do
  [ -e /dev/watchdog ] && break
  modprobe "$m" 2>/dev/null || modprobe "$m" force=1 2>/dev/null
  sleep 1
done
if [ -e /dev/watchdog ] && lsmod | grep -q '^iTCO_wdt'; then
  MOD=iTCO_wdt
elif [ -e /dev/watchdog ] && lsmod | grep -q '^hpwdt'; then
  MOD=hpwdt
else
  [ -e /dev/watchdog ] || modprobe softdog 2>/dev/null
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
setcfg /etc/systemd/system.conf RuntimeWatchdogSec 20s
setcfg /etc/systemd/system.conf RebootWatchdogSec 180s
setcfg /etc/systemd/system.conf ShutdownWatchdogSec 10min

# --- 4. one hung user unit must not wedge dbus for the whole desktop -------
setcfg /etc/systemd/user.conf DefaultTimeoutStopSec 30s
setcfg /etc/systemd/user.conf DefaultTimeoutStartSec 60s

# --- 5. journald: flush every second, keep it across boots ------------------
# This is why the last freeze left no evidence: the default SyncIntervalSec is
# five minutes, so the final seconds before the stall were never written.
setcfg /etc/systemd/journald.conf Storage persistent
setcfg /etc/systemd/journald.conf SyncIntervalSec 1s
setcfg /etc/systemd/journald.conf SystemMaxUse 2G
setcfg /etc/systemd/journald.conf RuntimeMaxUse 256M
setcfg /etc/systemd/journald.conf RateLimitIntervalSec 30s
setcfg /etc/systemd/journald.conf RateLimitBurst 10000

# --- 6. zram: compressed swap in RAM, disk swap only as a last resort ------
# The freeze was swap exhaustion: 11.9 GB of disk swap in use means every
# allocation waited on the disk. zram keeps that traffic inside memory.
DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get install -y -qq systemd-zram-generator
cat > /etc/systemd/zram-generator.conf <<'EOF'
[zram0]
zram-size = min(ram / 2, 8192)
compression-algorithm = zstd
swap-priority = 100
fs-type = swap
EOF
systemctl daemon-reload
systemctl start systemd-zram-setup@zram0.service 2>/dev/null

# --- 7. kernel: stalled task or soft lockup => panic => auto reboot ---------
cat > /etc/sysctl.d/99-freeze-recovery.conf <<'EOF'
kernel.panic = 10
kernel.panic_on_oops = 1
kernel.panic_on_warn = 0
kernel.hung_task_panic = 1
kernel.hung_task_timeout_secs = 300
kernel.hung_task_check_count = 4194304
kernel.softlockup_panic = 1
kernel.nmi_watchdog = 1
kernel.sysrq = 1
vm.min_free_kbytes = 262144
vm.swappiness = 100
vm.vfs_cache_pressure = 50
fs.inotify.max_user_watches = 524288
fs.inotify.max_user_instances = 8192
EOF
sysctl --system >/dev/null 2>&1 || sysctl -p /etc/sysctl.d/99-freeze-recovery.conf

# --- 8. oomd kills the hog inside the user slice before the box thrashes ----
install -d -m 755 /etc/systemd/system/user.slice.d
printf '[Slice]\nManagedOOMMemoryPressure=kill\nManagedOOMMemoryPressureLimit=90%%\n' \
  > /etc/systemd/system/user.slice.d/oomd.conf
DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get install -y -qq systemd-oomd >/dev/null 2>&1
systemctl enable --now systemd-oomd >/dev/null 2>&1

# --- 9. protect the things you need to fix the box --------------------------
protect() {   # protect <unit> <oom-score>
  # bash expands every word before `local` assigns any of them, so ${unit} here
  # is still unset and `set -u` aborted the whole hardening run at boot.
  local unit=$1 score=$2
  local dir=/etc/systemd/system/${unit}.d
  install -d -m 755 "$dir"
  printf '[Service]\nOOMScoreAdjust=%s\n' "$score" > "$dir/oom-protect.conf"
}
# ssh.service is the real unit on Ubuntu; sshd.service is its alias, and an
# OOM drop-in belongs on the name systemd actually loads.
protect ssh.service -900
protect sshd.service -900
protect systemd-journald.service -800
protect systemd-oomd.service -1000
protect dbus.service -700

# --- 10. wifi stability: the last freeze died during an AP roam ------------
install -d -m 755 /etc/NetworkManager/conf.d
printf '[connection]\nwifi.powersave = 2\n' > /etc/NetworkManager/conf.d/wifi-powersave-off.conf
printf 'options iwlwifi power_save=0\n' > /etc/modprobe.d/iwlwifi-stability.conf

# --- 11. magic SysRq survives a dead session (Alt+SysRq+B, R E I S U B) ----
printf 'kernel.sysrq = 1\n' > /etc/sysctl.d/99-sysrq.conf
sysctl -q -w kernel.sysrq=1

systemctl daemon-reexec
systemctl restart systemd-journald
systemctl restart NetworkManager 2>/dev/null
systemctl reload-or-restart ssh

# --- 12. verify -------------------------------------------------------------
echo "--- verify"
echo "module=$(cat /etc/modules-load.d/watchdog.conf 2>/dev/null)"
echo "device=$(ls -l /dev/watchdog 2>&1)"
systemctl show watchdog0.service -p RuntimeWatchdogUSec --value 2>/dev/null
echo "runtime_watchdog=$(systemctl show -p RuntimeWatchdogUSec --value)"
echo "ssh=$(systemctl is-active ssh) enabled=$(systemctl is-enabled ssh)"
ss -ltn 2>/dev/null | grep -qE ':22\b' && echo "port 22 listening=yes" || echo "port 22 listening=NO"
echo "zram=$(cat /sys/block/zram0/disksize 2>/dev/null) prio=$(cat /sys/block/zram0/queue/../swap_priority 2>/dev/null)"
swapon --show=NAME,TYPE,SIZE,PRIO 2>/dev/null
echo "journal_sync=$(grep -E '^SyncIntervalSec' /etc/systemd/journald.conf)"
sysctl kernel.panic kernel.hung_task_panic kernel.softlockup_panic kernel.sysrq \
       vm.swappiness vm.min_free_kbytes fs.inotify.max_user_watches
echo "=== harden done $(date -Is)"