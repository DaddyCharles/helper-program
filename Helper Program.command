#!/bin/bash
# Helper Program — double-click launcher
# Kills stale processes, starts browser + backend, opens dashboard.
cd ~/helper-program

echo "=== Helper Program starting ==="

# Kill stale processes
pkill -9 -f start_browser.js 2>/dev/null
pkill -9 -f chrome-he 2>/dev/null
sleep 1
kill $(lsof -ti :8000 | xargs -I {} sh -c 'ps -p {} -o comm= | grep -q Python && echo {}') 2>/dev/null
sleep 1

echo "Starting browser..."
python3 -c "
import subprocess, os
subprocess.Popen(
    ['node', os.path.expanduser('~/helper-program/browser/start_browser.js')],
    stdout=open('/tmp/helper-browser.log', 'w'),
    stderr=subprocess.STDOUT,
    start_new_session=True,
    cwd=os.path.expanduser('~/helper-program')
)
"
sleep 3

echo "Starting backend..."
nohup uvicorn helper_program.api:app --host 127.0.0.1 --port 8000 > /tmp/helper-backend.log 2>&1 &
sleep 3

echo "Opening dashboard..."
open http://127.0.0.1:8000

echo "=== Helper Program running ==="
echo "Close this terminal window when done, or press Ctrl+C to stop."
echo "Dashboard: http://127.0.0.1:8000"
echo ""
echo "Logs:"
echo "  Backend: /tmp/helper-backend.log"
echo "  Browser: /tmp/helper-browser.log"
echo "  Launcher: /tmp/helper-launcher.log"

# Keep the terminal window open — tail the backend log
tail -f /tmp/helper-backend.log
