"""macOS sleep-prevention helper.

Spawns `caffeinate -i` in the background while at least one session is
running and terminates it when none remain. The caffeinate PID is stored
at ~/.helper-program/caffeinate.pid so a crashed backend can still find
and reap the previous process on restart.

The dashboard displays a small "☕ Mac staying awake" indicator driven
by is_active() (also broadcast via `caffeinate_state` WebSocket events).
"""

import logging
import os
import signal
import subprocess

logger = logging.getLogger(__name__)

PID_PATH = os.path.expanduser("~/.helper-program/caffeinate.pid")


def _read_pid() -> int | None:
    try:
        with open(PID_PATH, "r", encoding="utf-8") as f:
            raw = (f.read() or "").strip()
        if not raw:
            return None
        return int(raw)
    except (OSError, ValueError):
        return None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def is_active() -> bool:
    """True when a caffeinate process we spawned is still alive."""
    pid = _read_pid()
    return pid is not None and _pid_alive(pid)


def start_caffeinate() -> bool:
    """Spawn `caffeinate -i` if not already running. Returns True if a new
    process was started, False if one was already running or spawn failed.
    Never raises.
    """
    if is_active():
        return False
    try:
        os.makedirs(os.path.dirname(PID_PATH), exist_ok=True)
        # SY3: -dims keeps display, disk, idle-sleep, and system-sleep all
        # blocked while a build is running — prevents the Mac from going to
        # sleep mid-build even with the lid closed (when on power).
        proc = subprocess.Popen(
            ["caffeinate", "-dims"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        with open(PID_PATH, "w", encoding="utf-8") as f:
            f.write(str(proc.pid))
        logger.info("caffeinate started (pid=%d) — Mac will stay awake", proc.pid)
        return True
    except FileNotFoundError:
        logger.warning("caffeinate binary not found — skipping (non-macOS?)")
        return False
    except Exception as e:
        logger.warning("caffeinate start failed: %s", e)
        return False


def stop_caffeinate() -> bool:
    """Kill the tracked caffeinate process if it's alive. Removes the PID
    file either way. Returns True if a live process was killed.
    """
    pid = _read_pid()
    killed = False
    if pid is not None and _pid_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
            killed = True
            logger.info("caffeinate stopped (pid=%d)", pid)
        except OSError as e:
            logger.warning("caffeinate stop failed for pid %d: %s", pid, e)
    try:
        if os.path.isfile(PID_PATH):
            os.remove(PID_PATH)
    except OSError:
        pass
    return killed
