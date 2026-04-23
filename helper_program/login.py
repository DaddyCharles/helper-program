import os
import subprocess


def run_login():
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    login_script = os.path.join(project_root, "browser", "login.js")
    subprocess.run(["node", login_script], cwd=os.path.join(project_root, "browser"), check=True)


if __name__ == "__main__":
    run_login()
