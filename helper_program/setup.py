import os
import sqlite3
import subprocess
import yaml


def _get_project_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def first_run_setup():
    base_dir = os.path.expanduser("~/.helper-program")
    sessions_dir = os.path.join(base_dir, "sessions")
    profiles_dir = os.path.join(base_dir, "profiles")
    config_path = os.path.join(base_dir, "config.yaml")
    db_path = os.path.join(base_dir, "state.db")

    os.makedirs(sessions_dir, exist_ok=True)
    os.makedirs(profiles_dir, exist_ok=True)

    if not os.path.exists(config_path):
        default_config = {
            "discord": {
                "webhook_url": "",
            },
            "max_turns": 500,
            "per_turn_timeout_seconds": 300,
        }
        with open(config_path, "w") as f:
            yaml.dump(default_config, f, default_flow_style=False)

    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            name TEXT,
            created_at TEXT,
            status TEXT,
            project_dir TEXT,
            actors_enabled TEXT,
            system_prompts TEXT,
            max_turns INTEGER,
            current_turn INTEGER,
            discord_webhook_url TEXT
        )
    """)
    conn.commit()
    conn.close()

    # Install browser dependencies if needed
    browser_dir = os.path.join(_get_project_root(), "browser")
    if os.path.isdir(browser_dir) and not os.path.isdir(os.path.join(browser_dir, "node_modules")):
        subprocess.run(["npm", "install"], cwd=browser_dir, check=True)
