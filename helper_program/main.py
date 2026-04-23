"""Entry point for the `helper-program` CLI command.

Execs the bundled start.sh which brings up the headless Chromium, runs
first-run login if needed, launches uvicorn, and opens the dashboard.
"""

import os
import sys
from pathlib import Path


def run():
    script = Path(__file__).resolve().parent.parent / "start.sh"
    if not script.is_file():
        sys.stderr.write(f"start.sh not found at {script}\n")
        sys.exit(1)
    if not os.access(script, os.X_OK):
        try:
            os.chmod(script, 0o755)
        except OSError:
            pass
    # Replace this Python process with bash running the script so Ctrl+C and
    # `wait` propagate naturally to the spawned browser + uvicorn processes.
    os.execvp("bash", ["bash", str(script)])


if __name__ == "__main__":
    run()
