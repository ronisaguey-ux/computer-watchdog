#!/usr/bin/env python3
"""heartbeat-send.py - tell the watcher machine this box is alive.

Runs every 5 minutes from heartbeat-send.timer and writes one JSON payload to
the watcher over SSH. The watcher turns a stale payload into a Telegram alert.

Every network call is bounded (ConnectTimeout + subprocess timeout), so a dead
network or a dead watcher can never hang this box. Failure is logged and the
local copy is still written; the watcher works off the remote timestamp.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_NAME = socket.gethostname().split(".")[0]
DEFAULT_TARGETS = "roni@192.168.86.27"
DEFAULT_KEY = "~/.ssh/lab_agent_ed25519"
DEFAULT_REMOTE_DIR = ".heartbeat"
DEFAULT_STATE = "~/.local/state/heartbeat"
DEFAULT_CONNECT_TIMEOUT = 10
DEFAULT_CALL_TIMEOUT = 30
DEFAULT_ATTEMPTS = 2

CONFIG_PATH = Path(os.environ.get(
    "HEARTBEAT_CONFIG",
    os.path.join(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")),
                 "heartbeat", "config.json"),
))


def _load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        return {}


CFG = _load_config()


def setting(key: str, env_name: str, default):
    """env var, else config file key, else the built-in default."""
    value = os.environ.get(env_name)
    if value is None:
        value = CFG.get(key, default)
    return value


NAME = str(setting("name", "HEARTBEAT_NAME", DEFAULT_NAME))
TARGETS = str(setting("target", "HEARTBEAT_TARGET", DEFAULT_TARGETS)).split()
KEY = os.path.expanduser(str(setting("key", "HEARTBEAT_KEY", DEFAULT_KEY)))
REMOTE_DIR = str(setting("remote_dir", "HEARTBEAT_REMOTE_DIR", DEFAULT_REMOTE_DIR))
STATE_DIR = Path(os.path.expanduser(str(setting("state_dir", "HEARTBEAT_STATE", DEFAULT_STATE))))
CONNECT_TIMEOUT = int(setting("connect_timeout", "HEARTBEAT_CONNECT_TIMEOUT", DEFAULT_CONNECT_TIMEOUT))
CALL_TIMEOUT = int(setting("call_timeout", "HEARTBEAT_CALL_TIMEOUT", DEFAULT_CALL_TIMEOUT))
ATTEMPTS = int(setting("attempts", "HEARTBEAT_ATTEMPTS", DEFAULT_ATTEMPTS))


def meminfo() -> dict[str, int]:
    values: dict[str, int] = {}
    with open("/proc/meminfo", encoding="ascii") as handle:
        for line in handle:
            key, _, rest = line.partition(":")
            fields = rest.split()
            if fields:
                values[key] = int(fields[0])
    total = values.get("SwapTotal", 0)
    free = values.get("SwapFree", 0)
    return {
        "mem_available_mb": values.get("MemAvailable", 0) // 1024,
        "swap_used_mb": (total - free) // 1024,
    }


def failed_units() -> int:
    """Count failed units without letting a hung systemd block the heartbeat."""
    total = 0
    for scope in (["--user"], []):
        try:
            out = subprocess.run(
                ["systemctl", *scope, "list-units", "--failed", "--no-legend", "--plain"],
                capture_output=True, text=True, timeout=8,
            ).stdout
            total += sum(1 for line in out.splitlines() if line.strip())
        except (subprocess.TimeoutExpired, OSError):
            pass
    return total


def payload() -> dict[str, object]:
    load1, load5, load15 = os.getloadavg()
    return {
        "name": NAME,
        "ts": int(time.time()),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "uptime_s": int(float(open("/proc/uptime").read().split()[0])),
        "kernel": os.uname().release,
        "boot_id": open("/proc/sys/kernel/random/boot_id").read().strip(),
        "load": [round(load1, 2), round(load5, 2), round(load15, 2)],
        "failed_units": failed_units(),
        **meminfo(),
    }


def deliver_once(target: str, body: str) -> tuple[bool, str]:
    """Write the payload on one watcher atomically. Returns (ok, detail)."""
    remote_tmp = f"{REMOTE_DIR}/{NAME}.tmp"
    remote_final = f"{REMOTE_DIR}/{NAME}.latest.json"
    command = (
        f"mkdir -p ~/{REMOTE_DIR} && cat > ~/{remote_tmp} "
        f"&& mv ~/{remote_tmp} ~/{remote_final}"
    )
    argv = [
        "ssh", "-i", KEY, "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={CONNECT_TIMEOUT}",
        "-o", "StrictHostKeyChecking=accept-new",
        target, command,
    ]
    last = ""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            done = subprocess.run(argv, input=body, text=True,
                                  capture_output=True, timeout=CALL_TIMEOUT)
            if done.returncode == 0:
                return True, f"delivered on attempt {attempt}"
            last = (done.stderr or done.stdout).strip().splitlines()[-1] if (done.stderr or done.stdout).strip() else f"rc={done.returncode}"
        except subprocess.TimeoutExpired:
            last = f"ssh timed out after {CALL_TIMEOUT}s"
        except OSError as error:
            last = str(error)
        if attempt < ATTEMPTS:
            time.sleep(2)
    return False, f"{target}: {last}"


def deliver(body: str) -> tuple[bool, str]:
    """Try every configured watcher in order; the first success wins."""
    detail = "no watcher configured"
    for target in TARGETS:
        ok, detail = deliver_once(target, body)
        if ok:
            return True, detail
    return False, detail


def main() -> int:
    body = json.dumps(payload(), sort_keys=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "last.json").write_text(body + "\n")
    ok, detail = deliver(body)
    with (STATE_DIR / "send.log").open("a", encoding="utf-8") as log:
        log.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {'ok' if ok else 'FAIL'} {detail}\n")
    print(detail)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())