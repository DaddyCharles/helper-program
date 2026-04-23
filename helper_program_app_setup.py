"""
py2app setup for Helper Program menu bar app.

Build with:
    cd ~/helper-program
    python3 helper_program_app_setup.py py2app
"""

from setuptools import setup

APP = ['helper_program_launcher.py']
DATA_FILES = []
OPTIONS = {
    'argv_emulation': False,
    'plist': {
        'CFBundleName': 'Helper Program',
        'CFBundleDisplayName': 'Helper Program',
        'CFBundleIdentifier': 'com.charlieprest.helperprogram',
        'CFBundleVersion': '0.1.0',
        'CFBundleShortVersionString': '0.1.0',
        'LSUIElement': True,  # hide dock icon, menu bar only
        'NSHighResolutionCapable': True,
    },
    'packages': ['rumps'],
    'iconfile': None,
}

setup(
    app=APP,
    data_files=DATA_FILES,
    options={'py2app': OPTIONS},
    setup_requires=['py2app'],
)
