# 07 — launchd daemon, auto-start, logs

## Objective
Run `{PROJECT_NAME}` as a user-level launchd daemon that starts at login, restarts on crash, and writes structured logs. Provide install/uninstall scripts and a single status command.

## Tech stack
- launchd (`~/Library/LaunchAgents/com.user.{PROJECT_NAME}.plist`)
- `launchctl bootstrap` / `bootout` (modern API; avoid legacy `load`/`unload`)
- Log rotation via `logrotate`-like sized cap handled in code

## Prerequisites
- 06-orb complete, everything works when run manually
- A stable venv path (we'll bake it into the plist)

## Tasks (do in order)

1. **Plist template** — `packaging/com.user.{PROJECT_NAME}.plist.tpl`:
   ```xml
   <?xml version="1.0" encoding="UTF-8"?>
   <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
   <plist version="1.0"><dict>
     <key>Label</key><string>com.user.{PROJECT_NAME}</string>
     <key>ProgramArguments</key>
     <array>
       <string>__VENV__/bin/{PROJECT_NAME}</string>
       <string>run</string>
     </array>
     <key>RunAtLoad</key><true/>
     <key>KeepAlive</key>
     <dict><key>SuccessfulExit</key><false/><key>Crashed</key><true/></dict>
     <key>ThrottleInterval</key><integer>10</integer>
     <key>StandardOutPath</key><string>__HOME__/Library/Logs/{PROJECT_NAME}/stdout.log</string>
     <key>StandardErrorPath</key><string>__HOME__/Library/Logs/{PROJECT_NAME}/stderr.log</string>
     <key>EnvironmentVariables</key>
     <dict>
       <key>PATH</key><string>/usr/local/bin:/usr/bin:/bin:__HOME__/.cargo/bin</string>
     </dict>
   </dict></plist>
   ```

2. **Installer** — `packaging/install.sh` (POSIX sh):
   ```sh
   #!/bin/sh
   set -eu
   VENV="${VENV:-$PWD/.venv}"
   LABEL="com.user.{PROJECT_NAME}"
   PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
   mkdir -p "$HOME/Library/Logs/{PROJECT_NAME}" "$(dirname "$PLIST")"
   sed -e "s|__VENV__|$VENV|g" -e "s|__HOME__|$HOME|g" \
     packaging/com.user.{PROJECT_NAME}.plist.tpl > "$PLIST"
   launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
   launchctl bootstrap "gui/$(id -u)" "$PLIST"
   launchctl kickstart -k "gui/$(id -u)/$LABEL"
   echo "installed: $PLIST"
   ```
   Uninstaller symmetric: `launchctl bootout "gui/$(id -u)/$LABEL"` + remove plist.

3. **Status CLI** — `{PROJECT_NAME} status`:
   - Prints plist path, pid (via `launchctl print gui/$(id -u)/$LABEL | awk '/pid/'`), last 5 stderr log lines
   - Exit 0 when running, 1 when not loaded

4. **Log hygiene** — daemon writes structured JSON to `~/Library/Logs/{PROJECT_NAME}/app.log`. Rotate in-process when the file exceeds 10MB (rename `.1`, truncate `.log`). Keep last 3. stdout/stderr from the plist are a small safety net only — the main log is the JSON one.

5. **Dev-vs-daemon guardrails**:
   - Refuse to run two instances: lock file at `~/Library/Application Support/{PROJECT_NAME}/run.lock` (flock). Second process exits 0 with a friendly message.
   - When launched by launchd, read a `{PROJECT_NAME}_LAUNCHD=1` env var; log that it is the daemon copy; put pid into the lock file.

## Files to create (explicit)
- `packaging/com.user.{PROJECT_NAME}.plist.tpl`
- `packaging/install.sh`, `packaging/uninstall.sh` (chmod +x both)
- (Update) `src/{PROJECT_NAME}/cli.py` — `run` (main loop, with lock), `status`

## Success criteria
```bash
. .venv/bin/activate
# Installer renders a valid plist
sh packaging/install.sh
PLIST="$HOME/Library/LaunchAgents/com.user.{PROJECT_NAME}.plist"
plutil -lint "$PLIST" && echo "plist: PASS" || echo "plist: FAIL"
# Daemon is bootstrapped
launchctl print "gui/$(id -u)/com.user.{PROJECT_NAME}" >/dev/null 2>&1 && echo "load: PASS" || echo "load: FAIL"
# Status command reports running
sleep 2
{PROJECT_NAME} status && echo "status: PASS" || echo "status: FAIL"
# Stderr log has content (or is empty with zero size — either is fine; file must exist)
test -f "$HOME/Library/Logs/{PROJECT_NAME}/stderr.log" && echo "logs: PASS" || echo "logs: FAIL"
# Clean up
sh packaging/uninstall.sh
```
All four `PASS` lines required.

## Git
```bash
git add -A && git commit -m "feat(07): launchd daemon + install scripts + status"
git tag v0.1.0
```
