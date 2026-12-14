#!/usr/bin/env python3
"""heartbeat-watch.py - runs on the watcher machine (the Acer).

Every 2 minutes it looks at the newest heartbeat file from the monitored box.
If that heartbeat is older than HEARTBEAT_GRACE seconds it:

  1. sends the owner a Telegram message saying a heartbeat was missed,
  2. wakes the local opencode agent with the diagnostics it needs to
     investigate the dead box from here,
  3. repeats at most once per HEARTBEAT_REPEAT seconds while the box stays
     silent, and sends one recovery message when it comes back.

It never runs a command against the dead box itself: the agent decides how to
investigate. Everything it does is appended to events.log.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_DIR = "~/.heartbeat"
DEFAULT_WATCH_STATE = "~/.local/state/heartbeat-watch"
DEFAULT_NAME = "hp-envy"
DEFAULT_GRACE = 900            # 15 min = 3 missed beats
DEFAULT_INTERVAL = 120         # how often this watcher runs
DEFAULT_REPEAT = 1800          # re-alert every 30 min
DEFAULT_TELE = "~/.local/bin/tele-report"
DEFAULT_TELE_AGENT = ""        # e.g. <agent> -> tele-send-<agent>
DEFAULT_PIN = "~/.local/state/opencode/openbot_session"
DEFAULT_OC2 = "~/.local/bin/oc2"
DEFAULT_BOX_SSH = "hp-envy"    # ssh alias the agent should use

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


WATCH = Path(os.path.expanduser(str(setting("dir", "HEARTBEAT_DIR", DEFAULT_DIR))))
STATE = Path(os.path.expanduser(str(setting("watch_state", "HEARTBEAT_WATCH_STATE",
                                            DEFAULT_WATCH_STATE))))
NAME = str(setting("name", "HEARTBEAT_NAME", DEFAULT_NAME))
GRACE = int(setting("grace", "HEARTBEAT_GRACE", DEFAULT_GRACE))
INTERVAL = int(setting("interval", "HEARTBEAT_INTERVAL", DEFAULT_INTERVAL))
REPEAT = int(setting("repeat", "HEARTBEAT_REPEAT", DEFAULT_REPEAT))
TELE = os.path.expanduser(str(setting("tele", "HEARTBEAT_TELE", DEFAULT_TELE)))
TELE_AGENT = str(setting("tele_agent", "HEARTBEAT_TELE_AGENT", DEFAULT_TELE_AGENT))
PIN_FILE = Path(os.path.expanduser(str(setting("pin", "HEARTBEAT_PIN", DEFAULT_PIN))))
OC2 = os.path.expanduser(str(setting("oc2", "HEARTBEAT_OC2", DEFAULT_OC2)))
BOX_SSH = str(setting("box_ssh", "HEARTBEAT_BOX_SSH", DEFAULT_BOX_SSH))


def log(line: str) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "events.log").open("a", encoding="utf-8") as handle:
        handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {line}\n")


def read_state() -> dict:
    try:
        return json.loads((STATE / f"{NAME}.state.json").read_text())
    except (OSError, ValueError):
        return {}


def write_state(state: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / f"{NAME}.state.json").write_text(json.dumps(state, indent=2) + "\n")


def newest_heartbeat() -> tuple[int | None, dict]:
    """Return (arrival time, payload) of the newest heartbeat file, or (None, {}).

    The clock that matters is this machine's: the mtime is when this watcher
    received the beat, so a skew between the two boxes can neither hide a dead
    box nor invent one.
    """
    best_ts, best = None, {}
    for path in sorted(WATCH.glob(f"{NAME}*.json")):
        try:
            data = json.loads(path.read_text())
            stamp = int(path.stat().st_mtime)
        except (OSError, ValueError):
            continue
        if best_ts is None or stamp > best_ts:
            best_ts, best = stamp, data
    return best_ts, best


def run(argv: list[str], timeout: int = 60, stdin: str | None = None) -> tuple[int, str]:
    try:
        done = subprocess.run(argv, input=stdin, text=True,
                              capture_output=True, timeout=timeout)
        return done.returncode, (done.stdout + done.stderr).strip()
    except (subprocess.TimeoutExpired, OSError) as error:
        return 1, str(error)


def tell_owner(text: str) -> None:
    if TELE_AGENT:
        code, out = run([os.path.expanduser(f"~/.local/bin/tele-send-{TELE_AGENT}"), text])
    else:
        code, out = run([TELE, text])
    log(f"tele rc={code} {out[:120]}")


def wake_agent(text: str) -> None:
    """Wake the local opencode agent with a job, if this machine runs one."""
    try:
        pin = PIN_FILE.read_text().strip()
    except OSError:
        log("no agent pin - skipped wake")
        return
    if not pin.startswith("ses"):
        log(f"bad pin {pin!r} - skipped wake")
        return
    code, out = run([OC2, "send", text, "--session", pin], timeout=120)
    log(f"wake rc={code} {out[:160]}")


def alert_silent(age_min: int, payload: dict) -> None:
    last_seen = payload.get("iso", "never")
    kernel = payload.get("kernel", "?")
    text = (
        f"MISSED HEARTBEAT - {NAME} has been silent {age_min} min.\n"
        f"Last beat {last_seen} (kernel {kernel}).\n"
        f"Waking the Acer agent to investigate."
    )
    tell_owner(text)
    wake_agent(
        f"OWNER ALERT: {NAME} missed its heartbeat for {age_min} minutes "
        f"(last beat {last_seen}, kernel {kernel}). "
        f"Investigate from this machine now, in this order and do not ask first: "
        f"1) `ping -c3 {BOX_SSH}` and `ssh -o ConnectTimeout=8 {BOX_SSH} uptime`; "
        f"2) if ssh responds, collect `uptime`, `cat /proc/loadavg`, "
        f"`free -m`, `journalctl -b -p err --no-pager -n 40`, "
        f"`systemctl --failed --no-legend`, and the tail of ~/.local/state/heartbeat/send.log; "
        f"3) look for a freeze: `journalctl -b --no-pager | tail -40` on the box (the ssh "
        f"alias is {BOX_SSH}; if it refused, say the box never accepted ssh), "
        f"and `journalctl -b -1 --no-pager | tail -30` if it rebooted; "
        f"4) if it is up but wedged and you have a way to reboot it, reboot it; "
        f"if it is unreachable, say so plainly. "
        f"Then report the findings and any fix to the owner on Telegram in one short message. "
        f"Never run sudo on the box."
    )


def main() -> int:
    STATE.mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    if (WATCH / f"{NAME}.disabled").exists():
        # Deliberate downtime: the owner is taking the box offline, stay quiet.
        log("disabled flag present - skipping")
        return 0
    beat, payload = newest_heartbeat()
    state = read_state()

    # This watcher being off (or suspended) is not the monitored box dying.
    # One cycle of silence from the watcher's own timer must not page anyone.
    last_check = int(state.get("last_check") or 0)
    state["last_check"] = now
    if last_check and now - last_check > 3 * INTERVAL + GRACE:
        log(f"watcher was down {now - last_check}s - re-arming without alarm")
        write_state(state)
        return 0
    write_state(state)

    if beat is None:
        # Nothing has ever arrived. Only complain if the watcher has been armed long enough.
        first = int(state.get("first_run") or now)
        state["first_run"] = first
        write_state(state)
        if now - first > GRACE and not state.get("alerting"):
            tell_owner(
                f"MISSED HEARTBEAT - {NAME} has never delivered a heartbeat "
                f"since this watcher was armed {now - first} s ago."
            )
            wake_agent(
                f"OWNER ALERT: {NAME} has never delivered a heartbeat to this "
                f"watcher ({WATCH}). Check whether the sender is installed and "
                f"running there, fix it, and report to the owner on Telegram."
            )
            state.update(alerting=True, last_alert=now)
            write_state(state)
        return 0

    age = now - beat
    if age <= GRACE:
        if state.get("alerting"):
            tell_owner(
                f"HEARTBEAT RESTORED - {NAME} is alive again "
                f"(last beat {age // 60} min ago)."
            )
            log("recovered")
            state.update(alerting=False, last_alert=0)
            write_state(state)
        return 0

    if state.get("alerting") and now - int(state.get("last_alert") or 0) < REPEAT:
        return 0

    age_min = age // 60
    alert_silent(age_min, payload)
    state.update(alerting=True, last_alert=now, last_age_min=age_min)
    write_state(state)
    log(f"alerted age={age_min}min")
    return 0


if __name__ == "__main__":
    sys.exit(main())