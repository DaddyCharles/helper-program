#!/bin/bash
set -e

echo ""
echo "╔══════════════════════════════════════╗"
echo "║     HELPER PROGRAM — INSTALLER       ║"
echo "╚══════════════════════════════════════╝"
echo ""

# Check requirements
echo "→ Checking requirements..."

if ! command -v python3.11 &>/dev/null; then
  echo "✗ Python 3.11 not found."
  echo "  Install from: https://python.org/downloads"
  exit 1
fi

if ! command -v node &>/dev/null; then
  echo "✗ Node.js not found."
  echo "  Install from: https://nodejs.org"
  exit 1
fi

if ! command -v claude &>/dev/null; then
  echo "✗ Claude Code not found."
  echo "  Install from: https://claude.ai/download"
  echo "  Then run this installer again."
  exit 1
fi

echo "✓ Python 3.11 found"
echo "✓ Node.js found"
echo "✓ Claude Code found"
echo ""

# Install or update
INSTALL_DIR="$HOME/helper-program"

if [ -d "$INSTALL_DIR/.git" ]; then
  echo "→ Updating existing installation..."
  cd "$INSTALL_DIR" && git pull --quiet
else
  echo "→ Installing Helper Program..."
  git clone --quiet https://github.com/GITHUB_USERNAME/helper-program.git "$INSTALL_DIR"
  cd "$INSTALL_DIR"
fi

# Python setup
echo "→ Setting up Python environment..."
python3.11 -m venv .venv --quiet
source .venv/bin/activate
pip install -e . --quiet

# Create data directories
echo "→ Creating data directories..."
mkdir -p ~/.helper-program/sessions
mkdir -p ~/.helper-program/profiles
mkdir -p ~/.helper-program/memory
mkdir -p ~/.helper-program/templates

# Copy templates
cp -r templates/docs ~/.helper-program/templates/ 2>/dev/null || true

# Create default config
if [ ! -f ~/.helper-program/config.yaml ]; then
  cat > ~/.helper-program/config.yaml << 'CONFIGEOF'
anthropic:
  api_key: ""
groq:
  api_key: ""
discord:
  bot_token: ""
  channel_id: ""
defaults:
  max_turns: 500
  model: "claude-sonnet-4-6"
  overnight_mode: false
  per_session_cost_cap_usd: 30.0
  daily_cost_cap_usd: 100.0
CONFIGEOF
fi

# Install launchd service
echo "→ Installing background service..."
PLIST="$HOME/Library/LaunchAgents/com.helper-program.plist"
PYTHON_PATH="$INSTALL_DIR/.venv/bin/python"

cat > "$PLIST" << PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.helper-program</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON_PATH</string>
    <string>-m</string>
    <string>uvicorn</string>
    <string>helper_program.api:app</string>
    <string>--port</string>
    <string>7777</string>
  </array>
  <key>WorkingDirectory</key>
  <string>$INSTALL_DIR</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/tmp/helper-program.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/helper-program-error.log</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin</string>
  </dict>
</dict>
</plist>
PLISTEOF

# Load service
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"

# Wait for service to start
echo "→ Starting service..."
sleep 3

# Check if it started
if curl -s http://localhost:7777/health | grep -q "ok"; then
  echo ""
  echo "╔══════════════════════════════════════╗"
  echo "║     ✓ INSTALLATION COMPLETE          ║"
  echo "╚══════════════════════════════════════╝"
  echo ""
  echo "Opening dashboard..."
  open http://localhost:7777
else
  echo "✗ Service failed to start. Check: tail -20 /tmp/helper-program-error.log"
  exit 1
fi
