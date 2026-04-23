#!/bin/bash
set -e
echo "→ Updating Helper Program..."
cd "$HOME/helper-program"
git pull --quiet
source .venv/bin/activate
pip install -e . --quiet
launchctl kickstart -k "gui/$(id -u)/com.helper-program"
sleep 2
echo "✓ Updated to latest version"
open http://localhost:7777
