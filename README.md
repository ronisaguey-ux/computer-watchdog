# computer-watchdog

A Linux box should never freeze with a cursor still moving and no way back in.
This is the set of layers that turns "power-button recovery" into "it rebooted
itself in 20 seconds".

Built after an HP ENVY 13 (Ubuntu 24.04, 16 GB) hard-froze with the desktop
picture frozen, the mouse cursor still moving, and nothing responding: journald
had already stopped writing, no OOM message, no panic, no lockup warning. A
whole day of `iwlwifi` PCIe correctable errors, one earlier global OOM kill, and
a swap file that was already full. The box was dead and nothing recorded why.

## What is in here

| File | What it does |
| --- | --- |
| `hardening/harden-freeze.sh` | Root hardening: hardware watchdog, panic-on-hang, oomd slice limits, SSH recovery access, SysRq. |
| `box-watchdog.py` | Userspace guard: holds RAM under a ceiling and CPU under a ceiling by **pausing** (SIGSTOP) the least important processes, never killing them. |
| `install.sh` | Installs the userspace guard for the current user and prints the one root command for the kernel side. |
| `systemd/*.service` | Unit files for the guard and for re-applying the hardening at boot. |

## The five layers

1. **Hardware watchdog (`iTCO_wdt`, `softdog` fallback).** systemd pets
   `/dev/watchdog` every second. Set `RuntimeWatchdogSec=20s`: if PID 1 cannot
   pet it for 20 seconds, the chip resets the machine. This is the layer that
   fixes the "cursor moves, nothing else works" case, because a wedged PID 1 is
   the usual reason a desktop stops responding to everything.
2. **Panic on a stuck task (`hung_task_panic=1`, 300 s timeout).** A process
   blocked in uninterruptible I/O for two minutes means the storage is gone.
   The kernel panics and, with `kernel.panic=10`, reboots 10 seconds later.
   Soft lockups and oopses do the same.
3. **A watchdog on the user manager (`DefaultTimeoutStopSec=30s`).** A single
   user unit that hangs for the default 90 seconds blocks the user's dbus, and
   a desktop whose dbus is blocked looks exactly like a frozen desktop even
   though X is alive and drawing the cursor.
4. **Memory guard (`box-watchdog.py` + systemd-oomd).** The guard pauses the
   least important processes, lightest first, when RAM crosses the ceiling, and
   resumes them after the load drops. `systemd-oomd` with a
   `ManagedOOMMemoryPressure` limit on `user.slice` kills the heaviest cgroup
   before the box starts swapping itself to death. Swap exhaustion is what makes
   a freeze total: nothing can allocate, nothing can free, and the kernel's OOM
   killer arrives too late.
5. **A way back in (`openssh-server`, key + password auth, SysRq).** Recovery
   from another machine is the difference between a five-minute fix and a
   power-cycle. `kernel.sysrq=1` also enables the Alt+SysRq+B (and R-E-I-S-U-B)
   escape hatch from the physical keyboard.

## Heartbeat

The sender and the watcher are two halves of one alarm:

* **Sender** (the box that must stay alive): every 5 minutes it writes a JSON
  payload to the watcher over SSH - load, free memory, swap, failed units,
  kernel, boot id. Every network call is bounded, so a dead network cannot hang
  the box it is trying to report on.
* **Watcher** (the machine that must notice): every 2 minutes it checks the
  newest payload. Older than 15 minutes (3 missed beats) and it sends the owner
  a Telegram message and wakes the local opencode agent with a playbook:
  ping, ssh, collect uptime / loadavg / free -m / journalctl -p err, reboot if
  it can, then report. It re-alerts at most every 30 minutes and sends one
  "restored" message when beats come back.

Deliberate downtime: create `~/.heartbeat/<name>.disabled` on the watcher and it
stays silent until you remove that file. A laptop that is legitimately powered
off should not page anyone.

## Install

```bash
git clone https://github.com/ronisaguey-ux/computer-watchdog.git
cd computer-watchdog
./install.sh                    # userspace guard
sudo ./hardening/harden-freeze.sh   # kernel + watchdog + ssh
```

`harden-freeze.sh` is idempotent and logs to `/var/log/freeze-hardening.log`.
Re-run it on any kernel upgrade, because the watchdog module choice is per-kernel.

## One command: `dickcheese`

For a planned maintenance run (138 pending packages, a kernel that only lands on
boot, a fleet of agents that must not survive the reboot half-configured):

```bash
sudo install -m755 ./dickcheese /usr/local/bin/dickcheese
sudo dickcheese              # pause -> rescue-push -> harden -> upgrade -> reboot
sudo dickcheese --no-reboot  # same, minus the reboot
sudo dickcheese --dry-run    # print every step, change nothing
```

It pauses every user unit except the desktop and its own infrastructure, saves
the enabled list, pushes any unpushed branch to a `rescue/dickcheese-<stamp>-*`
branch (falling back to a local bundle when the push is refused), disarms the
heartbeat watcher so a long upgrade does not page anyone, arms
`dickcheese-boot.service`, then upgrades and reboots. The boot hook verifies the
kernel, Chrome, dpkg and the watchdog, waits for the user manager, resumes the
fleet from the saved list, rearms the watcher, and sends the evidence to the
owner on Telegram plus a wake to the configured agent (`DICKCHEESE_TELE_AGENT`)
to double-check it.

Logs: `/var/log/dickcheese.log`, `/var/log/dickcheese-boot.log`,
`/var/log/freeze-hardening.log`. State: `/var/lib/dickcheese/`.

## Verify

```bash
systemctl show -p RuntimeWatchdogUSec --value     # expect 20s
ls -l /dev/watchdog                               # must exist
sysctl kernel.hung_task_panic kernel.panic        # 1 and 10
systemctl is-active ssh systemd-oomd              # both active
```

Then the honest test: `sudo sysrq-trigger` a soft lockup, or `echo c >
/proc/sysrq-trigger` on a throwaway VM, and confirm the machine comes back by
itself.

## Heartbeat configuration

`heartbeat-send.py` and `heartbeat-watch.py` have no hardcoded deployment
values either. Each setting is a named `DEFAULT_*` constant in the script and can
be overridden by `$XDG_CONFIG_HOME/heartbeat/config.json` (or
`$HEARTBEAT_CONFIG`) and then by the environment. `heartbeat/config.example.json`
documents every key: the box name, the watcher ssh target and key, timeouts and
attempts, the grace window, re-alert interval, the alert script and agent wake,
and the ssh alias used to investigate a dead box. With no config file the
defaults reproduce this deployment.

## Tuning

Nothing about a deployment is hardcoded. Every value has a named `DEFAULT_*`
fallback in `box-watchdog.py` and can be overridden by a config file and/or an
environment variable:

1. **Config file** (recommended): copy `config.example.json` to
   `$XDG_CONFIG_HOME/box-watchdog/config.json` (usually
   `~/.config/box-watchdog/config.json`) or anywhere and point
   `BOX_WATCHDOG_CONFIG` at it. Every key is documented in that file.
2. **Environment** (wins over the file; see `systemd/box-watchdog.service`):
   `RAM_PCT`, `CPU_PCT`, `POLL_SECONDS`, `RESUME_AFTER`, `MAX_PAUSE`,
   `DISK_PCT`, `BOX_WATCHDOG_CONFIG`, `BOX_WATCHDOG_OC_SEND`,
   `BOX_WATCHDOG_OC_PIN`, `BOX_WATCHDOG_STATE_DIR`, `CDP_BROWSERS`,
   `REMOTES`, `CAP_CORES`, `CAP_NICE`, `LOCAL_BOX_NAME`, ...

The two values a fresh install almost always changes are `remotes` (which boxes
are ssh-polled for disk usage) and `cdp_browsers` (which CDP ports hold browsers
whose duplicate tabs get swept). Both default to this author's fleet; set them
to `[]` / `{}` to turn those behaviours off.

`box-watchdog.py` only ever `SIGSTOP`s processes and `SIGCONT`s them in reverse
order after the calm window. There is no kill path in the file on purpose.

## Platforms

Linux with systemd: Ubuntu, Debian, Fedora, Arch. `iTCO_wdt` is Intel; on AMD
use `sp5100_tco`, and any machine can fall back to `softdog`.

## Our stack

Built inside our own agent stack and recommended alongside it:

- [memory-condom](https://github.com/ronisaguey-ux/memory-condom) — append-only agent memory rendered into AGENTS.md, artifacts for the long text.
- [wake-condom](https://github.com/ronisaguey-ux/wake-condom) — delivers a wake into a pinned agent session, budget-checked and quiet-hours aware.
- [commit-condom](https://github.com/ronisaguey-ux/commit-condom) — the pre-push gate these commits go through: file and line caps, conventional subjects, secret scan.

This project still runs standalone, but outside that stack you re-wire delivery, model fallback
and the commit gate yourself.

## License

MIT.

## Our stack

Built inside our own agent stack and recommended alongside it:

- [tool-call-compactor](https://github.com/ronisaguey-ux/tool-call-compactor) — one MCP entry point for an agent: grouped tools, budgeted results, a single config line.
- [wake-condom](https://github.com/ronisaguey-ux/wake-condom) — delivers a wake into a pinned agent session, budget-checked and quiet-hours aware.
- [commit-condom](https://github.com/ronisaguey-ux/commit-condom) — the pre-push gate these commits go through: file and line caps, conventional subjects, secret scan.
- [token-condom](https://github.com/ronisaguey-ux/token-condom) — trims tool output (JSON, logs, tables) before it reaches the model.
- [memory-condom](https://github.com/ronisaguey-ux/memory-condom) — append-only agent memory rendered into AGENTS.md, artifacts for the long text.
- [secret-condom](https://github.com/ronisaguey-ux/secret-condom) — keeps credentials out of the tree and out of every diff.
- [free-ai](https://github.com/ronisaguey-ux/free-ai) — the fallback model lane when the paid provider is down or rate-limited.

This project still runs standalone, but outside that stack you re-wire delivery, model fallback and
the commit gate yourself.
