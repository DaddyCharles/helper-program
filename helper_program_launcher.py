import os
import sys
import signal
import subprocess
import time
import webbrowser
import logging
from pathlib import Path

try:
    import rumps
except ImportError:
    print("rumps not installed, run: pip install rumps")
    sys.exit(1)

HOME = str(Path.home())
HELPER_DIR = os.path.join(HOME, "helper-program")
LOG_DIR = "/tmp"
BROWSER_LOG = os.path.join(LOG_DIR, "helper-browser.log")
BACKEND_LOG = os.path.join(LOG_DIR, "helper-backend.log")
APP_LOG = os.path.join(LOG_DIR, "helper-launcher.log")

logging.basicConfig(
    filename=APP_LOG,
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("helper-launcher")


def _kill_existing():
    """Kill any existing Helper Program processes so we start clean."""
    try:
        subprocess.run(["pkill", "-9", "-f", "start_browser.js"], capture_output=True)
        subprocess.run(["pkill", "-9", "-f", "chrome-he"], capture_output=True)
        time.sleep(1)
        # Kill only Python processes on 8000 (not Docker)
        subprocess.run(
            ["bash", "-c",
             "kill $(lsof -ti :8000 | xargs -I {} sh -c 'ps -p {} -o comm= | grep -q Python && echo {}') 2>/dev/null"],
            capture_output=True,
        )
        time.sleep(1)
    except Exception as e:
        log.warning(f"kill_existing failed: {e}")


def _launch_browser():
    """Launch start_browser.js fully detached."""
    try:
        subprocess.Popen(
            ["node", os.path.join(HELPER_DIR, "browser", "start_browser.js")],
            stdout=open(BROWSER_LOG, "w"),
            stderr=subprocess.STDOUT,
            start_new_session=True,
            cwd=HELPER_DIR,
        )
        log.info("Browser launched")
        return True
    except Exception as e:
        log.error(f"Browser launch failed: {e}")
        return False


def _launch_backend():
    """Launch uvicorn backend fully detached."""
    try:
        subprocess.Popen(
            ["uvicorn", "helper_program.api:app", "--host", "127.0.0.1", "--port", "8000"],
            stdout=open(BACKEND_LOG, "w"),
            stderr=subprocess.STDOUT,
            start_new_session=True,
            cwd=HELPER_DIR,
        )
        log.info("Backend launched")
        return True
    except Exception as e:
        log.error(f"Backend launch failed: {e}")
        return False


def _wait_for_backend(timeout=15):
    """Poll until /sessions responds 200 or timeout."""
    import urllib.request
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen("http://127.0.0.1:8000/sessions", timeout=1)
            return True
        except Exception:
            time.sleep(0.5)
    return False


class HelperProgramApp(rumps.App):
    def __init__(self):
        super().__init__(
            name="Helper Program",
            title="◆",  # diamond character as menu bar icon
            quit_button=None,  # we handle quit ourselves
        )
        self.menu = [
            rumps.MenuItem("Open Dashboard", callback=self.open_dashboard),
            rumps.MenuItem("Open Project Folder", callback=self.open_project_folder),
            None,
            rumps.MenuItem("View Browser Log", callback=self.view_browser_log),
            rumps.MenuItem("View Backend Log", callback=self.view_backend_log),
            rumps.MenuItem("View App Log", callback=self.view_app_log),
            None,
            rumps.MenuItem("Restart Services", callback=self.restart_services),
            None,
            rumps.MenuItem("Quit Helper Program", callback=self.quit_clean),
        ]

    def start_services(self):
        """Kill anything running, launch fresh browser + backend, open dashboard."""
        log.info("Starting services...")
        _kill_existing()
        if not _launch_browser():
            rumps.alert("Browser failed to launch", "Check /tmp/helper-browser.log")
            return False
        if not _launch_backend():
            rumps.alert("Backend failed to launch", "Check /tmp/helper-backend.log")
            return False
        if _wait_for_backend(timeout=15):
            log.info("Services up")
            webbrowser.open("http://127.0.0.1:8000")
            return True
        else:
            rumps.alert("Backend didn't come up in 15s", "Check /tmp/helper-backend.log")
            return False

    def open_dashboard(self, _):
        webbrowser.open("http://127.0.0.1:8000")

    def open_project_folder(self, _):
        subprocess.Popen(["open", HELPER_DIR])

    def view_browser_log(self, _):
        subprocess.Popen(["open", "-a", "Console", BROWSER_LOG])

    def view_backend_log(self, _):
        subprocess.Popen(["open", "-a", "Console", BACKEND_LOG])

    def view_app_log(self, _):
        subprocess.Popen(["open", "-a", "Console", APP_LOG])

    def restart_services(self, _):
        log.info("User requested restart")
        self.start_services()

    def quit_clean(self, _):
        log.info("Quitting — killing services")
        _kill_existing()
        time.sleep(2)  # grace period for any final writes
        rumps.quit_application()


if __name__ == "__main__":
    app = HelperProgramApp()
    # Start services on launch in a background thread
    import threading
    threading.Thread(target=app.start_services, daemon=True).start()
    app.run()
