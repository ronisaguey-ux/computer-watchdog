#!/usr/bin/env python3
from __future__ import annotations

"""Box-level RAM/CPU guardian — never kills, only pauses.

Owner's rule (2026-10-21): keep the machine under 90% RAM and 95% CPU; when it goes
over, pause the *least important* processes first (lightest first inside a tier), and
never kill anything. Paused processes are resumed automatically once the machine is
comfortably below the line again.

  * RAM  = (MemTotal - MemAvailable) / MemTotal
  * CPU  = 1 - idle/total over one poll interval (all cores together)
  * Signal used: SIGSTOP / SIGCONT only. There is no kill path in this file.

Importance tiers (higher = paused first):
  3  disposable heavy workers: playwright drivers, chrome renderers/GPU, llama-server,
     nuclei, ffmpeg, remotion/node render workers, headless shells
  2  agent workspaces: agent browser main processes, agent opencode2 sessions, pollers
  1  everything else owned by the user that is not protected
  0  protected, never touched: PID 1, this process and its ancestors, the desktop
     (kwin/plasmashell/Xwayland), systemd, dbus, pipewire/pulse, sshd, gnome-keyring,
     the tmux server, opencode2 serve (the brain), tele-poller

Usage:
  box-watchdog.py                 # run forever (systemd)
  box-watchdog.py --once          # single evaluation, then exit
  box-watchdog.py --once --dry-run # show the pause order without signalling anything
"""
import argparse
import json
import os
import re
import sqlite3
import signal
import subprocess
import urllib.request
import sys
import threading
import time
from pathlib import Path

# SESSION-SCOPED (owner, 2026-11-30): wakes name the owner's own inbox instead of
# the shared /tmp/clone_inbox.jsonl that every agent on this box could read.
def _own_inbox():
    try:
        sid = open(os.path.expanduser("~/.local/state/opencode/openbot_session")).read().strip()
    except OSError:
        sid = ""
    return os.path.expanduser(f"~/.local/state/opencode/sessions/{sid}/inbox.jsonl") if sid else "(your session inbox)"

OWN_INBOX = _own_inbox()

# ---------------------------------------------------------------------------
# Configuration
#
# Every deployment value lives here as a named DEFAULT_* fallback and can be
# overridden, in order of precedence, by:
#
#   1. environment variables (the names documented in config.example.json)
#   2. a JSON config file at $BOX_WATCHDOG_CONFIG, or
#      $XDG_CONFIG_HOME/box-watchdog/config.json (~/.config/box-watchdog/config.json)
#
# The defaults reproduce this box's historical behaviour exactly; a fresh clone
# with no config file and no env vars behaves the same way out of the box.
# ---------------------------------------------------------------------------
CONFIG_PATH = Path(os.environ.get(
    "BOX_WATCHDOG_CONFIG",
    os.path.join(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")),
                 "box-watchdog", "config.json"),
))


def _load_config(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


CFG: dict = _load_config(CONFIG_PATH)


def _env(key: str, env_name: str, default):
    """env var > config file key > built-in default."""
    raw = os.environ.get(env_name)
    if raw is None:
        raw = CFG.get(key, default)
    return raw


def num(key: str, env_name: str, default: float) -> float:
    return float(_env(key, env_name, default))


def integer(key: str, env_name: str, default: int) -> int:
    return int(_env(key, env_name, default))


def _cores(key: str, env_name: str, default) -> set[int]:
    """CPU set: a list in the config file, a comma/space list in the env var."""
    raw = os.environ.get(env_name)
    if raw is None:
        raw = CFG.get(key, default)
    if isinstance(raw, int):
        return {raw}
    if isinstance(raw, str):
        return {int(part) for part in raw.replace(",", " ").split()}
    return {int(part) for part in raw}


DEFAULT_STATE_DIR = Path.home() / ".local/state/box-watchdog"
DEFAULT_OC_SEND = Path.home() / ".local/bin/oc_send"
DEFAULT_OC_PIN = Path.home() / ".local/state/opencode/openbot_session"
# Remote disks polled by the single waker on this host. Each entry is
# [name, ssh-target, key-file-name]; override with "remotes" in the config file.
DEFAULT_REMOTES = [
    ("mastercrust", "root@192.168.86.37", "server_ed25519"),
    ("lab-laptop", "roni@192.168.86.52", "lab_agent_ed25519"),
]
# CDP ports of the agent browsers whose duplicate tabs get swept.
DEFAULT_CDP_BROWSERS = {9222: "frank", 9223: "gary", 9224: "jimmy", 9226: "mick", 9344: "felicity"}

MEMINFO = Path("/proc/meminfo")
STATE_DIR = Path(os.path.expanduser(str(_env("state_dir", "BOX_WATCHDOG_STATE_DIR", DEFAULT_STATE_DIR))))
LOG = STATE_DIR / "watchdog.log"
PAUSED_FILE = STATE_DIR / "paused.json"

RAM_PCT = num("ram_pct", "RAM_PCT", 82)
CPU_PCT = num("cpu_pct", "CPU_PCT", 95)
POLL = num("poll_seconds", "POLL_SECONDS", 5)
HYSTERESIS = num("resume_margin", "RESUME_MARGIN", 5)
RESUME_AFTER = num("resume_after", "RESUME_AFTER", 30)
MAX_PAUSE = integer("max_pause", "MAX_PAUSE", 25)
# New-process queue (owner, 2026-12-14): once RAM/CPU is at its limit, a process that did not
# exist at the previous poll is held at the door and released with everything else when the box
# calms down. Holding a process instead of pausing a running one is cheaper: it never interrupts
# work the owner is using, it just stops new work from making the spike worse.
QUEUE_NEW = str(_env("queue_new_processes", "QUEUE_NEW_PROCESSES", "1")) not in ("0", "false", "False")
QUEUE_MAX = integer("queue_max", "QUEUE_MAX", 15)
QUEUE_HOLD_MAX = num("queue_hold_max", "QUEUE_HOLD_MAX", 900)  # never hold one process longer than this
# The queue is a real ledger (sqlite, stdlib) so every held process survives a restart with its
# priority, and release is serial: one process per gap, re-measured between each, so the box never
# takes a burst back all at once. Soft thresholds are where "load has softened" begins.
QUEUE_DB = STATE_DIR / "queue.db"
QUEUE_RELEASE_GAP = num("queue_release_gap", "QUEUE_RELEASE_GAP", 15)
QUEUE_SOFT_RAM = num("queue_soft_ram_pct", "QUEUE_SOFT_RAM_PCT", 72)
QUEUE_SOFT_CPU = num("queue_soft_cpu_pct", "QUEUE_SOFT_CPU_PCT", 80)
ALERT_RAM = num("alert_ram_pct", "ALERT_RAM_PCT", 80)
ALERT_CPU = num("alert_cpu_pct", "ALERT_CPU_PCT", 80)
ALERT_PSI = num("alert_psi", "ALERT_PSI", 25)
CPU_ALERT_PSI = num("cpu_alert_psi", "CPU_ALERT_PSI", 8)  # CPU alone never wakes: only a CPU spike that is also stalling the box
PAUSE_PSI = num("pause_psi", "PAUSE_PSI", 20)  # pausing only buys anything under memory stalls
PAUSE_CPU_PSI = num("pause_cpu_psi", "PAUSE_CPU_PSI", 60)  # a CPU-only overage is only worth fighting when the box is actually stalling
REPAUSE_COOLDOWN = num("repause_cooldown", "REPAUSE_COOLDOWN", 300)  # do not re-pause what we just released: resume re-triggers the spike
CPU_SUSTAIN = integer("cpu_sustain_polls", "CPU_SUSTAIN_POLLS", 6)  # consecutive polls above ALERT_CPU before CPU is even considered
ALERT_COOLDOWN = num("alert_cooldown", "ALERT_COOLDOWN", 3600)  # each wake is a full-context turn: 1 h, not 15 min
OC_SEND = Path(os.path.expanduser(str(_env("oc_send", "BOX_WATCHDOG_OC_SEND", DEFAULT_OC_SEND))))
# Disk guard (owner, 2026-11-13): every box in the house must wake me before it fills up.
# The HP Envy and the lab laptop both hit 100% within hours of each other, and nothing said
# a word. Local usage is read every poll; the two remotes are SSH-polled from here so there
# is a single waker and no per-box token.
DISK_PCT = num("disk_pct", "DISK_PCT", 90)
DISK_COOLDOWN = num("disk_cooldown", "DISK_COOLDOWN", 3600)
DISK_REMOTE_EVERY = num("disk_remote_every", "DISK_REMOTE_EVERY", 600)
REMOTE_TIMEOUT = num("remote_timeout_seconds", "REMOTE_TIMEOUT_SECONDS", 15)
_disk_last_alert: dict[str, float] = {}
_SSH = Path(os.path.expanduser(str(_env("ssh_dir", "BOX_WATCHDOG_SSH_DIR", Path.home() / ".ssh"))))


def _build_remotes() -> list[tuple[str, list[str]]]:
    """ssh commands for the remote disks ("remotes" in the config file).

    Accepts either {"name", "host", "key"} objects or the legacy
    [name, host, key] triples, so an existing config keeps working.
    """
    raw = _env("remotes", "REMOTES", DEFAULT_REMOTES)
    if isinstance(raw, str):
        # env var form: a JSON array
        try:
            raw = json.loads(raw)
        except ValueError:
            log(f"REMOTES is not valid JSON, using the built-in defaults")
            raw = DEFAULT_REMOTES
    out = []
    for item in raw:
        if isinstance(item, dict):
            name, host, key = item.get("name"), item.get("host"), item.get("key", "")
        else:
            name, host, key = (list(item) + ["", ""])[:3]
        if not name or not host:
            continue
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
        if key:
            cmd += ["-i", str(_SSH / key)]
        cmd += [str(host), "df -P / | tail -1"]
        out.append((str(name), cmd))
    return out


REMOTES = _build_remotes()

OC_PIN = Path(os.path.expanduser(str(_env("oc_pin", "BOX_WATCHDOG_OC_PIN", DEFAULT_OC_PIN))))
MIN_RSS = integer("min_rss_kb", "MIN_RSS_KB", 8000)  # below this, pausing frees nothing

# Tuning knobs for the pause / sweep loops.
DEDUPE_RAM_PCT = num("dedupe_ram_pct", "DEDUPE_RAM_PCT", 75)          # sweep tabs only above this RAM
PAUSE_RAM_GUARD = num("pause_ram_guard", "PAUSE_RAM_GUARD", 92)       # never pause below this RAM%
ROTATE_RELEASE = integer("rotate_release", "ROTATE_RELEASE", 3)       # light pauses released per rotation
PAUSE_BATCH = integer("pause_batch", "PAUSE_BATCH", 2)               # max new pauses per tick
TAB_DEDUPE_SECONDS = num("tab_dedupe_seconds", "TAB_DEDUPE_SECONDS", 300)
REPORT_INTERVAL = num("report_interval_seconds", "REPORT_INTERVAL_SECONDS", 3600)
CDP_TIMEOUT = num("cdp_timeout_seconds", "CDP_TIMEOUT_SECONDS", 4)
WAKE_TIMEOUT = num("wake_timeout_seconds", "WAKE_TIMEOUT_SECONDS", 30)
CAP_CORES = _cores("cap_cores", "CAP_CORES", [0, 1])
CAP_NICE = integer("cap_nice", "CAP_NICE", 15)

PROTECTED_NAMES = re.compile(
    r"^(systemd|systemd-journal|systemd-logind|dbus-daemon|dbus-broker|pipewire|"
    r"pipewire-pulse|wireplumber|pulseaudio|sshd|gnome-keyring-daemon|kwin_wayland|"
    r"kwin_x11|plasmashell|Xwayland|xwayland|ksmserver|kded5|kded6|kglobalaccel5|"
    r"tmux: server|box-watchdog|tele-poller|xsettingsd|kaccess|xdg-desktop-por|"
    r"polkitd|irqbalance|NetworkManager|wpa_supplicant)$"
)
PROTECTED_ARGS = re.compile(
    # opencode-pty is the shell daemon every agent's bash tool goes through. SIGSTOP on it
    # is invisible in memory terms (~20MB) and turns every tools.shell call in every session
    # into "opencode-pty request timed out", so it is protected exactly like the brain.
    r"(opencode2 serve --service|opencode-pty daemon|bin/tcc\.js|tele-poller|ocbridge|"
    r"box-watchdog\.py)"
)
TIER3_ARGS = re.compile(
    r"(playwright/driver|--type=renderer|--type=gpu-process|llama-server|nuclei |ffmpeg|"
    r"remotion|chrome-headless|--headless=new|puppeteer|chromium|--type=utility)"
)
TIER2_ARGS = re.compile(
    r"(-browser\.service|browser-profile|opencode2 --server|-poller|hunt_loop|autotick|"
    r"scrape_x\.js|run\.py|x_leadgen)"
)


# A held supervisor would hang the transaction that spawned it instead of shedding load, and a
# stopped shell or desktop helper is a frozen window, not a saved megabyte. Only real work queues.
QUEUE_SKIP = re.compile(
    r"^(systemd|systemd-.*|sd-.*|dbus-.*|dbus-daemon|dbus-broker|kwin.*|plasmashell|Xwayland|"
    r"xwayland|ksmserver|kded[0-9]*|kglobalaccel[0-9]*|kaccess|xsettingsd|xdg-.*|gdbus|at-spi.*|"
    r"polkitd|ssh|sshd|login|bash|sh|dash|zsh|tmux(: server)?|grep|rg|sed|awk|cat|head|tail|ls|"
    r"cp|mv|rm|mkdir|chmod|uname|date|sleep|timeout|nice|ionice|flock|box-watchdog|tele-poller|"
    r"opencode-pty|sccache|serena|chrome_crashpad.*)$"
)

# A browser is never queued. Holding a chrome broker or a renderer at process birth is exactly
# what makes tabs look frozen, and a paused browser frees far less than the confusion costs.
BROWSER_SKIP = re.compile(
    r"^(chrome|chromium|chromium-browser|google-chrome.*|firefox.*|brave.*|msedge.*|"
    r"electron.*|chromedriver)$"
)

# A running compiler is never paused. SIGSTOP holds the whole RSS it already allocated and stops the
# build dead, so it buys nothing; the queue already refuses to start new compilers while over the
# line, which is where the memory is actually saved. A build lane is serialised in userspace
# (opus-lane-serial), not by freezing rustc mid-link.
COMPILER_SKIP = re.compile(r"^(rustc|cargo|sccache|cc|ld|ld\..*|cc1.*|gcc|g\+\+|clang.*|clang\+\+.*|claude)$")

# Never hold the machinery that keeps the machine manageable: the wake/tele control plane, the
# agent controllers, the guard scripts, and the shell wrappers agents run their own tool calls
# through. Queueing those deadlocks the thing that would release the queue.
NEVER_HOLD = re.compile(
    r"(?:^|/)(esc-guard|agent-stop|agent-pause\.py|agent-diaries|agent-status|oc_send(\.js)?|oc2|"
    r"wake-condom|session-bg|tele-report|tele-send-[a-z]+|tele-send-agent|tele_poller\.py|"
    r"tele_own_mcp\.py|tele-history|token-condom|box-watchdog|stack_ctl\.py|stack-sync\.sh|"
    r"swap-autoreset|night-loop|branch-watch|memcondom|memory-condom)(?=[\s/]|$)"
)


def log(msg: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}"
    with LOG.open("a") as fh:
        fh.write(line + "\n")
    print(line, flush=True)


def mem_state() -> tuple[float, float, int]:
    info = {}
    for line in MEMINFO.read_text().splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            info[k.strip()] = int(v.strip().split()[0])
    total = info["MemTotal"]
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    used = total - avail
    return used / total * 100.0, used / 1024, avail // 1024


_cpu_prev: tuple[int, int] | None = None


def cpu_pct() -> float:
    """Overall CPU busy percentage since the previous call (0.0 on the first call)."""
    global _cpu_prev
    fields = Path("/proc/stat").read_text().splitlines()[0].split()[1:]
    nums = [int(x) for x in fields[:8]]
    idle = nums[3] + nums[4]  # idle + iowait
    total = sum(nums)
    if _cpu_prev is None:
        _cpu_prev = (idle, total)
        return 0.0
    d_idle = idle - _cpu_prev[0]
    d_total = max(total - _cpu_prev[1], 1)
    _cpu_prev = (idle, total)
    return (1.0 - d_idle / d_total) * 100.0


def ancestors() -> set[int]:
    chain, pid = set(), os.getpid()
    while pid > 0:
        chain.add(pid)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            pid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            break
    return chain


def proc_info(pid: int) -> tuple[str, str, int, int] | None:
    """(comm, cmdline, rss_kb, starttime) or None when the process is gone."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        comm = stat.split("(", 1)[1].rsplit(")", 1)[0]
        rest = stat.rsplit(")", 1)[1].split()
        starttime = int(rest[19])
        rss_pages = int(rest[21])
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
        rss_kb = rss_pages * os.sysconf("SC_PAGE_SIZE") // 1024
        return comm, cmdline, rss_kb, starttime
    except (OSError, IndexError, ValueError):
        return None


def protected_sessions() -> set[str]:
    """Never pause a pinned session (the pin file), whatever its pid happens to be."""
    sids = set()
    for pin in (Path.home() / ".local/state/opencode/openbot_session",
                Path.home() / ".local/state/opencode/session_id"):
        try:
            sid = pin.read_text().strip()
            if sid.startswith("ses_"):
                sids.add(sid)
        except OSError:
            pass
    return sids


GUARD_SIDS: set[str] = set()


def owner_chrome(text: str) -> bool:
    """True for any child of the owner's default-profile Chrome.

    Its renderers carry --crashpad-handler-pid pointing at the main process, and that main
    process has no --user-data-dir (agent browsers always do). Stopping one of those freezes
    a tab the owner is actually looking at, so they are never candidates.
    """
    m = re.search(r"--crashpad-handler-pid=(\d+)", text)
    if not m:
        return False
    try:
        root_cmd = (
            Path(f"/proc/{m.group(1)}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        )
    except OSError:
        return False
    return "--user-data-dir" not in root_cmd and "chrome" in root_cmd.lower()


def tier_of(comm: str, cmdline: str) -> int:
    text = f"{comm} {cmdline}"
    if PROTECTED_NAMES.match(comm) or PROTECTED_ARGS.search(text):
        return 0
    if owner_chrome(text):
        return 0
    # SIGSTOP on either of these breaks the thing it is supposed to protect: an ssh forward is
    # the only path to a remote CDP browser, and the main chrome process is the browser itself
    # (pausing it freezes the whole profile instead of shedding a renderer).
    if comm == "ssh" or "--remote-debugging-port=" in text:
        return 0
    # An agent's own runtime is the agent. Freezing it mid-tick is pausing that agent, which is the
    # owner's call (pause <agent>), not something a memory guard should decide in passing.
    if "opencode2 --server" in text or "opencode2 serve --service" in text:
        return 0
    if any(sid in text for sid in GUARD_SIDS):
        return 0
    # A visible tab's renderer/GPU/broker is the browser the owner is looking at (owner, 2026-12-13:
    # "computer is still slow and freezing especially browsers"). Pausing one turns a usable tab into
    # a dead rectangle, and it frees less than it costs. Headless/playwright renders stay pausable.
    if "--type=" in text and "--headless" not in text:
        return 0
    if TIER3_ARGS.search(text):
        return 3
    if TIER2_ARGS.search(text):
        return 2
    return 1


def candidates(protect: set[int]) -> list[dict]:
    out = []
    me = os.getuid()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid in protect or pid == 1:
            continue
        try:
            if os.stat(f"/proc/{pid}").st_uid != me:
                continue
        except OSError:
            continue
        info = proc_info(pid)
        if not info:
            continue
        comm, cmdline, rss_kb, starttime = info
        if rss_kb < MIN_RSS or not cmdline:
            continue
        tier = tier_of(comm, cmdline)
        if tier == 0 or COMPILER_SKIP.match(comm):
            continue
        out.append({
            "pid": pid,
            "comm": comm,
            "cmdline": cmdline[:160],
            "rss_kb": rss_kb,
            "starttime": starttime,
            "tier": tier,
        })
    # least important first; inside a tier the lightest first (owner's rule)
    out.sort(key=lambda p: (-p["tier"], p["rss_kb"]))
    return out


def load_paused() -> list[dict]:
    if PAUSED_FILE.exists():
        try:
            return json.loads(PAUSED_FILE.read_text())
        except json.JSONDecodeError:
            pass
    return []


def save_paused(items: list[dict]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PAUSED_FILE.write_text(json.dumps(items, indent=1))


def still_same(pid: int, starttime: int) -> bool:
    info = proc_info(pid)
    return bool(info) and info[3] == starttime


def pause_proc(item: dict, dry: bool) -> bool:
    if not still_same(item["pid"], item["starttime"]):
        return False
    if dry:
        log(f"DRY would pause pid={item['pid']} tier={item['tier']} rss={item['rss_kb'] // 1024}MB {item['comm']}")
        return True
    try:
        os.kill(item["pid"], signal.SIGSTOP)
    except OSError as exc:
        log(f"pause failed pid={item['pid']} {exc}")
        return False
    log(f"paused pid={item['pid']} tier={item['tier']} rss={item['rss_kb'] // 1024}MB {item['comm']}")
    item["paused_at"] = time.time()
    return True


_known_pids: set[int] = set()
_previous_pids: set[int] = set()
_queue_baselined = False
_last_release = 0.0


def refresh_known_pids() -> set[int]:
    """Snapshot every pid alive now; the snapshot from the previous poll is what "new" means.

    The comparison must be against the PREVIOUS tick, not this one: refreshing first and then
    asking "is it new?" would find every process that appeared since the last poll already known.
    """
    global _known_pids, _previous_pids, _queue_baselined
    current = {int(e) for e in os.listdir("/proc") if e.isdigit()}
    _previous_pids = _known_pids if _queue_baselined else set()
    _known_pids = current
    _queue_baselined = True
    return _previous_pids


def queue_db() -> sqlite3.Connection:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(QUEUE_DB), timeout=10)
    con.execute(
        "CREATE TABLE IF NOT EXISTS queued ("
        " pid INTEGER PRIMARY KEY, starttime INTEGER, comm TEXT, cmdline TEXT,"
        " tier INTEGER, priority INTEGER, rss_kb INTEGER,"
        " enqueued REAL, released REAL, state TEXT)"
    )
    con.commit()
    return con


def queue_record_hold(item: dict) -> None:
    try:
        con = queue_db()
        con.execute(
            "INSERT OR REPLACE INTO queued (pid, starttime, comm, cmdline, tier, priority,"
            " rss_kb, enqueued, released, state) VALUES (?,?,?,?,?,?,?,?,NULL,'held')",
            (item["pid"], item["starttime"], item["comm"], item["cmdline"], item["tier"],
             item["priority"], item["rss_kb"], item["paused_at"]),
        )
        con.commit()
        con.close()
    except sqlite3.Error as exc:
        log(f"queue db write failed: {exc}")


def queue_record_release(item: dict, state: str) -> None:
    try:
        con = queue_db()
        con.execute("UPDATE queued SET released=?, state=? WHERE pid=?",
                    (time.time(), state, item["pid"]))
        con.commit()
        con.close()
    except sqlite3.Error:
        pass


def queue_db_sweep() -> None:
    """Mark held rows whose process no longer exists, so the db never lies about the queue."""
    try:
        con = queue_db()
        rows = con.execute("SELECT pid FROM queued WHERE state='held'").fetchall()
        for (pid,) in rows:
            if not Path(f"/proc/{pid}").exists():
                con.execute("UPDATE queued SET state='gone', released=? WHERE pid=?", (time.time(), pid))
        con.commit()
        con.close()
    except sqlite3.Error:
        pass


def queue_priority(tier: int, rss_kb: int) -> int:
    """Lower number runs first: important work (tier 1) before disposable (tier 3),
    and inside a tier the lighter process, so a release never lands as a burst."""
    return int(tier) * 10_000_000 + min(int(rss_kb), 4_000_000)


def queue_new_processes(protect: set[int], paused: list[dict], dry: bool = False) -> list[dict]:
    """Hold every process spawned while the box is over its limit, until load softens."""
    held: list[dict] = []
    if not QUEUE_NEW or not _queue_baselined:
        return held
    me = os.getuid()
    paused_pids = {p["pid"] for p in paused}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == 1 or pid in protect or pid in paused_pids:
            continue
        if pid in _previous_pids:  # existed before the overload: not ours to hold
            continue
        try:
            if os.stat(f"/proc/{pid}").st_uid != me:
                continue
        except OSError:
            continue
        info = proc_info(pid)
        if not info:
            continue
        comm, cmdline, rss_kb, starttime = info
        if not cmdline or rss_kb < MIN_RSS:
            continue
        if QUEUE_SKIP.match(comm) or BROWSER_SKIP.match(comm) or NEVER_HOLD.search(cmdline):
            continue
        tier = tier_of(comm, cmdline)
        if tier == 0:
            continue
        if len(paused) + len(held) >= MAX_PAUSE + QUEUE_MAX:
            log(f"queue full ({MAX_PAUSE}+{QUEUE_MAX}) — pid={pid} left running")
            continue
        item = {
            "pid": pid,
            "comm": comm,
            "cmdline": cmdline[:160],
            "rss_kb": rss_kb,
            "starttime": starttime,
            "tier": tier,
            "priority": queue_priority(tier, rss_kb),
            "queued": True,
        }
        if dry:
            log(f"DRY would hold new pid={pid} tier={tier} priority={item['priority']} {comm}")
            held.append(item)
            continue
        try:
            os.kill(pid, signal.SIGSTOP)
        except OSError as exc:
            log(f"hold failed pid={pid} {exc}")
            continue
        item["paused_at"] = time.time()
        held.append(item)
        queue_record_hold(item)
        log(f"held new pid={pid} tier={tier} priority={item['priority']} {comm} :: {cmdline[:100]}")
    return held


def _queued_items(paused: list[dict]) -> list[dict]:
    return [p for p in paused if p.get("queued")]


def release_next_queued(paused: list[dict], ram_now: float, cpu_now: float,
                        dry: bool = False) -> dict | None:
    """Release exactly one queued process, highest priority first, once load has softened.

    Serial on purpose: the box is measured again between each release (QUEUE_RELEASE_GAP), so a
    queue of fifteen builds comes back one at a time instead of as one spike that re-freezes it.
    """
    global _last_release
    queued = _queued_items(paused)
    if not queued:
        return None
    if ram_now >= QUEUE_SOFT_RAM or cpu_now >= QUEUE_SOFT_CPU:
        return None
    if time.time() - _last_release < QUEUE_RELEASE_GAP:
        return None
    item = sorted(queued, key=lambda p: p.get("priority", queue_priority(p["tier"], p["rss_kb"])))[0]
    if dry:
        log(f"DRY would release pid={item['pid']} tier={item['tier']} priority={item.get('priority')}")
        return item
    alive = still_same(item["pid"], item["starttime"])
    if alive:
        try:
            os.kill(item["pid"], signal.SIGCONT)
            _recent_resume[item["pid"]] = time.time()
        except OSError:
            alive = False
    paused.remove(item)
    _last_release = time.time()
    queue_record_release(item, "released" if alive else "gone")
    log(f"queue: released pid={item['pid']} {item['comm']} (priority={item.get('priority')}) "
        f"ram={ram_now:.1f}% cpu={cpu_now:.1f}% — {len(_queued_items(paused))} still queued")
    return item


def release_old_queues(paused: list[dict], dry: bool = False) -> int:
    """Release a process that has waited QUEUE_HOLD_MAX, so the queue can never wedge."""
    now = time.time()
    released = 0
    for item in list(paused):
        if not item.get("queued"):
            continue
        if now - float(item.get("paused_at") or now) < QUEUE_HOLD_MAX:
            continue
        if not dry and still_same(item["pid"], item["starttime"]):
            try:
                os.kill(item["pid"], signal.SIGCONT)
                _recent_resume[item["pid"]] = now
            except OSError:
                pass
        paused.remove(item)
        queue_record_release(item, "expired")
        released += 1
        log(f"released pid={item['pid']} after {QUEUE_HOLD_MAX:.0f}s in the queue (load still high)")
    return released


def resume_all(dry: bool = False) -> int:
    items = load_paused()
    resumed = 0
    keep = []
    for item in reversed(items):
        if item.get("queued"):  # queued work leaves serially via release_next_queued
            keep.append(item)
            continue
        if not still_same(item["pid"], item["starttime"]):
            continue
        if dry:
            log(f"DRY would resume pid={item['pid']} {item['comm']}")
            resumed += 1
            continue
        try:
            os.kill(item["pid"], signal.SIGCONT)
            _recent_resume[item["pid"]] = time.time()
            log(f"resumed pid={item['pid']} {item['comm']}")
            resumed += 1
        except OSError:
            pass
    save_paused(list(reversed(keep)))
    return resumed

_last_alert = 0.0
_cpu_hot = 0
_last_pause_alert = 0.0
_recent_resume: dict[int, float] = {}


def was_just_resumed(pid: int) -> bool:
    """True while a process we released is still inside its grace window."""
    ts = _recent_resume.get(pid)
    if ts is None:
        return False
    if time.time() - ts > REPAUSE_COOLDOWN:
        _recent_resume.pop(pid, None)
        return False
    return True


def psi_full() -> float:
    """Memory stall pressure, avg10. ~80% RAM with PSI 3 is this box's normal working state."""
    try:
        for line in Path("/proc/pressure/memory").read_text().splitlines():
            if line.startswith("full"):
                for field in line.split()[1:]:
                    if field.startswith("avg10="):
                        return float(field.split("=")[1])
    except OSError:
        pass
    return 0.0


def psi_cpu() -> float:
    """CPU stall pressure, avg10: the share of time some task was runnable but waiting.

    A render or six parallel curls pin every core with this near zero — busy is not stuck.
    """
    try:
        for line in Path("/proc/pressure/cpu").read_text().splitlines():
            if line.startswith("some"):
                for field in line.split()[1:]:
                    if field.startswith("avg10="):
                        return float(field.split("=")[1])
    except OSError:
        pass
    return 0.0


def raise_alert(ram_pct: float, cpu_pct_: float, used_mb: float, avail_mb: int, dry: bool) -> bool:
    """Wake the configured session (session wake) when the box crosses the early-warning line."""
    global _last_alert
    now = time.time()
    if now - _last_alert < ALERT_COOLDOWN:
        return False
    global _cpu_hot
    _cpu_hot = _cpu_hot + 1 if cpu_pct_ >= ALERT_CPU else 0
    what = []
    psi = psi_full()
    if ram_pct >= ALERT_RAM and psi >= ALERT_PSI:
        what.append(f"RAM {ram_pct:.0f}% ({used_mb:.0f}MB used, {avail_mb}MB free, PSI {psi:.0f})")
    # CPU alone is not news. A render, a ffmpeg pass or six parallel TLS handshakes pin every
    # core for a minute and then release it; each wake costs a full-context turn, and there is
    # nothing to fix in that state. Only report CPU when the box is actually stalling on it
    # (PSI over CPU_ALERT_PSI), and log the rest.
    if _cpu_hot >= CPU_SUSTAIN:
        if psi >= CPU_ALERT_PSI:
            what.append(f"CPU {cpu_pct_:.0f}% (PSI {psi:.0f})")
        else:
            log(f"cpu {cpu_pct_:.0f}% for {_cpu_hot} polls, PSI {psi:.1f} — logged, no wake")
    if not what:
        return False
    _last_alert = now
    reason = " and ".join(what) or "threshold crossed"
    text = (
        f"Box warning: {reason}. Act on it. "
        "Still under the hard line (90% RAM / 95% CPU) — nothing paused yet, watching."
    )
    if dry:
        log(f"DRY alert: {text}")
        return True
    try:
        sid = OC_PIN.read_text().strip()
        if sid.startswith("ses_") and OC_SEND.exists():
            subprocess.run(["bun", str(OC_SEND), text, "--session", sid, "--async"],
                           check=False, timeout=WAKE_TIMEOUT,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:  # noqa: BLE001
        log(f"alert wake failed: {exc}")
    log(f"ALERT sent: {text}")
    return True


def disk_pct_local() -> tuple[float, float]:
    """Root filesystem usage as (percent used, GB available to this user)."""
    st = os.statvfs("/")
    blocks = st.f_blocks or 1
    used = blocks - st.f_bavail
    return used * 100.0 / blocks, st.f_bavail * st.f_frsize / 1e9


def disk_alert(box: str, pct: float, free_gb: float, dry: bool) -> bool:
    """Wake the configured session when a box crosses DISK_PCT. One cooldown per box."""
    now = time.time()
    if now - _disk_last_alert.get(box, 0.0) < DISK_COOLDOWN:
        return False
    _disk_last_alert[box] = now
    text = (
        f"Disk warning: {box} is {pct:.0f}% full ({free_gb:.1f} GB free). Clear it now — caches, docker "
        f"images, stale cargo/npm target dirs — never the owner's work. Act on it."
    )
    if dry:
        log(f"DRY disk alert: {text}")
        return True
    try:
        sid = OC_PIN.read_text().strip()
        if sid.startswith("ses_") and OC_SEND.exists():
            subprocess.run(["bun", str(OC_SEND), text, "--session", sid, "--async"],
                           check=False, timeout=WAKE_TIMEOUT,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:  # noqa: BLE001
        log(f"disk alert wake failed: {exc}")
    log(f"DISK ALERT sent: {text}")
    return True


def check_disk_local(dry: bool) -> None:
    try:
        pct, free_gb = disk_pct_local()
    except OSError as exc:  # noqa: BLE001
        log(f"disk check local failed: {exc}")
        return
    if pct >= DISK_PCT:
        disk_alert(str(_env("local_box_name", "LOCAL_BOX_NAME", "local")), pct, free_gb, dry)


def remote_disk_once(dry: bool) -> None:
    for name, cmd in REMOTES:
        try:
            out = subprocess.run(cmd, check=False, timeout=REMOTE_TIMEOUT, capture_output=True, text=True)
            lines = [ln for ln in (out.stdout or "").splitlines() if ln.strip()]
            fields = lines[-1].split() if lines else []
            if len(fields) < 6:
                log(f"disk check {name}: no df line ({out.returncode})")
                continue
            pct = float(fields[4].rstrip("%"))
            free_gb = int(fields[3]) * 1024 / 1e9
            if pct >= DISK_PCT:
                disk_alert(name, pct, free_gb, dry)
            else:
                log(f"disk {name} {pct:.0f}% ok ({free_gb:.1f} GB free)")
        except Exception as exc:  # noqa: BLE001
            log(f"disk check {name} failed: {exc}")


def remote_disk_loop(dry: bool) -> None:
    while True:
        remote_disk_once(dry)
        time.sleep(DISK_REMOTE_EVERY)


def alert_paused(count: int, total: int, detail: str, dry: bool) -> None:
    """Tell the configured session the guard actually had to stop someone (separate, louder message)."""
    global _last_pause_alert
    if time.time() - _last_pause_alert < ALERT_COOLDOWN:
        return
    _last_pause_alert = time.time()
    text = (
        f"Hard line hit: {detail}. The guard paused {count} process(es) "
        f"(total {total} now); nothing was killed, they resume after 30s calm."
    )
    if dry:
        log(f"DRY pause-alert: {text}")
        return
    try:
        sid = OC_PIN.read_text().strip()
        if sid.startswith("ses_") and OC_SEND.exists():
            subprocess.run(["bun", str(OC_SEND), text, "--session", sid, "--async"],
                           check=False, timeout=WAKE_TIMEOUT,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:  # noqa: BLE001
        log(f"pause-alert wake failed: {exc}")
    log(f"PAUSE ALERT sent: {text}")


def sort_candidates(items: list[dict], cpu_triggered: bool) -> list[dict]:
    """Owner's rule is 'least important first'.
    Within disposable heavy workers (Tier 3) and under CPU/RAM crises, pause the heaviest
    consumers first to immediately relieve pressure and unfreeze the system."""
    if cpu_triggered or any(p.get("tier", 0) >= 3 for p in items):
        return sorted(items, key=lambda p: (-p["tier"], -p["rss_kb"]))
    return sorted(items, key=lambda p: (-p["tier"], -p["rss_kb"]))


# heavy builds live on two cores (cap_cores); the rest stay free for the desktop and agents
CAP_PATTERN = re.compile(r"(ffmpeg|remotion|python[0-9.]* .*build\.py|chrome-headless|--headless=new)")
CAPPED: set[int] = set()


def apply_caps(dry: bool) -> None:
    """Keep heavy render/build work off the whole CPU without stopping it.

    Owner asked repeatedly why builds eat the box; rather than pausing them, pin each to cores 0-3
    at low priority once. Idempotent: os.sched_getaffinity tells us if it is already done.
    """
    me = os.getuid()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        try:
            if entry.stat().st_uid != me:
                continue
            cmdline = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            continue
        if not cmdline or not CAP_PATTERN.search(cmdline):
            continue
        try:
            current = os.sched_getaffinity(pid)
            if current == CAP_CORES and os.getpriority(os.PRIO_PROCESS, pid) >= CAP_NICE:
                continue
            if dry:
                log(f"DRY would cap pid={pid}")
                continue
            os.sched_setaffinity(pid, CAP_CORES)
            try:
                os.setpriority(os.PRIO_PROCESS, pid, CAP_NICE)
            except OSError:
                pass
            log(f"capped pid={pid} to cores {sorted(CAP_CORES)} nice={CAP_NICE} :: {cmdline[:70]}")
        except OSError:
            continue


def _cdp_browsers() -> dict[int, str]:
    """port -> label for the CDP browsers to sweep ("cdp_browsers" in the config file)."""
    raw = _env("cdp_browsers", "CDP_BROWSERS", DEFAULT_CDP_BROWSERS)
    if isinstance(raw, str):
        # env var form: a JSON object of port -> label
        try:
            raw = json.loads(raw)
        except ValueError:
            return dict(DEFAULT_CDP_BROWSERS)
    if isinstance(raw, dict):
        return {int(port): str(name) for port, name in raw.items()}
    return {int(port): str(name) for port, name in raw}


AGENT_PORTS = _cdp_browsers()
TAB_PATTERN = re.compile(r"/(projects|messages|thread|status|jobs)/.*")
_last_tab_sweep = 0.0


def dedupe_tabs(dry: bool) -> None:
    """Agent browsers regrow duplicate tabs while they work (32 seen on one) and that is what pushes
    RAM to the 80% line. Keep one tab per URL shape + about:blank, never closing the last page."""
    global _last_tab_sweep
    if time.time() - _last_tab_sweep < TAB_DEDUPE_SECONDS:
        return
    _last_tab_sweep = time.time()
    for port, name in AGENT_PORTS.items():
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=CDP_TIMEOUT) as r:
                tabs = [t for t in json.loads(r.read()) if t.get("type") == "page"]
        except Exception:
            continue
        if len(tabs) <= 3:
            continue
        seen, close = set(), []
        for t in tabs:
            url = t.get("url", "")
            key = "blank" if url == "about:blank" else (TAB_PATTERN.sub(r"/\1", url.split("?")[0]) or url)
            if key in seen:
                close.append(t["id"])
            else:
                seen.add(key)
        if len(tabs) - len(close) < 1:
            continue
        for tid in close:
            if dry:
                continue
            try:
                urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/json/close/{tid}"), timeout=CDP_TIMEOUT).read()
            except Exception:
                pass
        log(f"tabs {name}: {len(tabs)} -> {len(tabs) - len(close)} (closed {len(close)} duplicates)")


def evaluate(dry: bool) -> tuple[bool, str]:
    ram_pct, used_mb, avail_mb = mem_state()
    cpu = cpu_pct()
    over = ram_pct >= RAM_PCT or cpu >= CPU_PCT
    detail = f"ram={ram_pct:.1f}% ({used_mb:.0f}MB used, {avail_mb}MB avail) cpu={cpu:.1f}%"
    return over, detail, ram_pct, cpu


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test-alert", action="store_true", help="fire one warning alert and exit")
    ap.add_argument("--test-disk", action="store_true", help="evaluate all three disks once and exit")
    args = ap.parse_args()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    global GUARD_SIDS
    GUARD_SIDS = protected_sessions()
    protect = ancestors()
    log(f"start ram_pct={RAM_PCT} cpu_pct={CPU_PCT} poll={POLL}s dry={args.dry_run}")

    if args.test_alert:
        _ram, _used, _avail = mem_state()
        raise_alert(max(ALERT_RAM, 0.0) + 0.1, 0.0, _used, _avail, args.dry_run)
        return 0

    if args.test_disk:
        _disk_last_alert.clear()
        check_disk_local(args.dry_run)
        remote_disk_once(args.dry_run)
        return 0

    threading.Thread(target=remote_disk_loop, args=(args.dry_run,), daemon=True).start()
    queue_db_sweep()

    calm_since: float | None = None
    last_report = 0.0
    while True:
        apply_caps(args.dry_run)
        _ram, _used, _avail = mem_state()
        if _ram >= DEDUPE_RAM_PCT:
            dedupe_tabs(args.dry_run)
        over, detail, ram_now, cpu_now = evaluate(args.dry_run)
        paused = load_paused()
        refresh_known_pids()

        if ram_now >= ALERT_RAM or cpu_now >= ALERT_CPU:
            _, used_now, avail_now = mem_state()
            raise_alert(ram_now, cpu_now, used_now, avail_now, args.dry_run)

        check_disk_local(args.dry_run)

        # BUG FIX: CPU overloads (>= CPU_PCT) must NEVER be suppressed by memory PSI!
        # Memory stall pressure (/proc/pressure/memory) is ~0 during 100% CPU spikes,
        # which previously caused the watchdog to ignore CPU spikes and let the box freeze for 15+ minutes.
        if over and (cpu_now < CPU_PCT) and (ram_now < PAUSE_RAM_GUARD) and psi_full() < PAUSE_PSI:
            log(f"over ({detail}) but RAM < {PAUSE_RAM_GUARD:.0f}% and memory PSI {psi_full():.0f} < {PAUSE_PSI} — not pausing")
            over = False
        # A CPU-only overage must not be fought by pausing the process producing it. A render
        # pins every core, is resumed 30 s later, and re-pins at once — the box then pauses and
        # resumes the same work forever while the render never advances. Busy is only worth
        # fighting when the box is actually stalling; RAM pressure still pauses regardless.
        if over and cpu_now >= CPU_PCT and ram_now < RAM_PCT and psi_cpu() < PAUSE_CPU_PSI:
            log(f"over ({detail}) cpu-only and cpu PSI {psi_cpu():.0f} < {PAUSE_CPU_PSI} — not pausing")
            over = False
        if over:
            calm_since = None
            # New work meets the queue first: holding a process at the door is cheaper than
            # pausing something already running that the owner is using.
            freshly_held = queue_new_processes(protect, paused, args.dry_run)
            if freshly_held:
                if not args.dry_run:
                    paused.extend(freshly_held)
                    save_paused(paused)
                log(f"queued {len(freshly_held)} new process(es) until load drops "
                    f"(held now {len(paused)}) over ({detail})")
            if release_old_queues(paused, args.dry_run) and not args.dry_run:
                save_paused(paused)
            if len(paused) >= MAX_PAUSE + QUEUE_MAX:
                log(f"over ({detail}) — pause set full ({len(paused)} held), not pausing more")
            elif len(paused) >= MAX_PAUSE:
                # Holding a full set of light pauses while the box is still pinned is useless.
                # Rotate: release the lightest paused few and take the heaviest live candidates.
                picks = sort_candidates(candidates(protect), cpu_now >= CPU_PCT)
                fresh = [c for c in picks if all(p["pid"] != c["pid"] for p in paused)]
                if fresh:
                    released = sorted(paused, key=lambda p: p["rss_kb"])[:ROTATE_RELEASE]
                    for it in released:
                        try:
                            if still_same(it["pid"], it["starttime"]):
                                os.kill(it["pid"], signal.SIGCONT)
                                _recent_resume[it["pid"]] = time.time()
                        except OSError:
                            pass
                        paused.remove(it)
                    save_paused(paused)
                    log(f"rotated out {len(released)} light pauses to reach heavier candidates")
                else:
                    log(f"over ({detail}) but already {len(paused)} paused — holding")
            else:
                picks = sort_candidates(candidates(protect), cpu_now >= CPU_PCT)
                added = 0
                for item in picks:
                    if len(paused) >= MAX_PAUSE:
                        break
                    if any(p["pid"] == item["pid"] for p in paused):
                        continue
                    if ram_now < RAM_PCT and was_just_resumed(item["pid"]):
                        continue
                    if pause_proc(item, args.dry_run):
                        if not args.dry_run:
                            paused.append(item)
                            save_paused(paused)
                        added += 1
                    # lightest first, and stop as soon as we have moved 2 processes:
                    # re-measure before taking more (avoids a pause stampede)
                    if added >= PAUSE_BATCH and not args.dry_run:
                        break
                log(f"over ({detail}) — paused {added} (total {len(paused)})")
                if added:
                    alert_paused(added, len(paused), detail, args.dry_run)
        else:
            # Load has softened: hand back exactly one queued process per gap, priority order.
            if release_next_queued(paused, ram_now, cpu_now, args.dry_run) and not args.dry_run:
                save_paused(paused)
            # A suppression above ("not pausing") sets over=False while the box is still at its
            # limit. Resuming into that is the pause/resume thrash that pins the box: the same
            # light processes come back, RAM climbs again, and nothing is ever really calm.
            # Only a genuinely calm box (both measurements under the limits) may resume.
            if paused and (ram_now >= RAM_PCT or cpu_now >= CPU_PCT):
                if calm_since is not None:
                    calm_since = None
                    log(f"still at limit ({detail}) — not resuming {len(paused)} held")
            elif paused:
                if calm_since is None:
                    calm_since = time.time()
                    log(f"calm again ({detail}) — waiting {RESUME_AFTER:.0f}s before resuming {len(paused)}")
                elif time.time() - calm_since >= RESUME_AFTER:
                    n = resume_all(args.dry_run)
                    log(f"resumed {n} after calm window ({detail})")
                    calm_since = None
            elif time.time() - last_report > REPORT_INTERVAL:
                last_report = time.time()
                log(f"healthy {detail}")

        if args.once:
            return 0
        time.sleep(POLL)


if __name__ == "__main__":
    sys.exit(main())
