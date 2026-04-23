#!/bin/bash
echo "→ Removing Helper Program service..."
launchctl unload ~/Library/LaunchAgents/com.helper-program.plist 2>/dev/null || true
rm -f ~/Library/LaunchAgents/com.helper-program.plist
echo "✓ Service removed"
echo ""
echo "Your data is kept at ~/.helper-program"
echo "Your code is kept at ~/helper-program"
echo ""
echo "To fully remove everything:"
echo "  rm -rf ~/helper-program ~/.helper-program"
