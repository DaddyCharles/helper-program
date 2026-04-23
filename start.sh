#!/bin/bash
# Background-service entrypoint for Helper Program.
# Invoked by launchd (~/Library/LaunchAgents/com.helper-program.plist).
#
# Launchd runs this with a minimal environment and no TTY, so:
#   - no `open` of the dashboard (helper-open handles that interactively)
#   - no trailing `wait` (uvicorn runs in the foreground and IS the service)
#   - absolute paths for uvicorn / node, since PATH is stripped

cd /Users/charlieprest/helper-program

# 2H — port conflict guard. If something already holds :7777, only kill it
# when it's clearly our own stale uvicorn/python (same user, recognisable
# command name). Foreign processes get logged and we exit, letting the
# operator investigate rather than silently killing whatever the user is
# running. launchd's KeepAlive will retry us; if the conflict persists the
# error log makes it obvious why.
PORT=7777
EXISTING_PID="$(/usr/sbin/lsof -ti tcp:$PORT -sTCP:LISTEN 2>/dev/null | head -1)"
if [ -n "$EXISTING_PID" ]; then
  PROC_NAME="$(ps -p "$EXISTING_PID" -o comm= 2>/dev/null | tr -d '[:space:]')"
  PROC_USER="$(ps -p "$EXISTING_PID" -o user= 2>/dev/null | tr -d '[:space:]')"
  CURRENT_USER="$(whoami)"
  case "$PROC_NAME" in
    *uvicorn*|*python*|*Python*) IS_OURS=1 ;;
    *) IS_OURS=0 ;;
  esac
  if [ "$PROC_USER" = "$CURRENT_USER" ] && [ "$IS_OURS" = "1" ]; then
    echo "[start.sh] Port $PORT held by stale $PROC_NAME (pid=$EXISTING_PID); SIGTERM..." >&2
    kill -TERM "$EXISTING_PID" 2>/dev/null
    for _ in 1 2 3 4 5; do
      sleep 1
      kill -0 "$EXISTING_PID" 2>/dev/null || break
    done
    if kill -0 "$EXISTING_PID" 2>/dev/null; then
      echo "[start.sh] Stale process did not exit, SIGKILL" >&2
      kill -KILL "$EXISTING_PID" 2>/dev/null
      sleep 1
    fi
  else
    echo "[start.sh] Port $PORT held by foreign process pid=$EXISTING_PID name=$PROC_NAME user=$PROC_USER — refusing to kill, exiting." >&2
    exit 1
  fi
fi

# Optional browser sidecar — start only if the script is actually present.
if [ -f browser/start_browser.js ]; then
  /usr/local/bin/node browser/start_browser.js &
fi

# Uvicorn runs in the foreground so launchd can supervise it.
# KeepAlive will restart us if this process ever exits.
exec /Library/Frameworks/Python.framework/Versions/3.13/bin/uvicorn \
  helper_program.api:app \
  --host 127.0.0.1 \
  --port 7777
