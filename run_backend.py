#!/usr/bin/env python3
"""Wrapper that launches uvicorn as a background process with no dock icon."""
import sys
import os

# macOS: mark this process as background (LSUIElement=1 at runtime)
if sys.platform == "darwin":
    try:
        from Foundation import NSBundle
        bundle = NSBundle.mainBundle()
        info = bundle.localizedInfoDictionary() or bundle.infoDictionary()
        if info:
            info['LSUIElement'] = '1'
    except Exception:
        pass  # PyObjC not installed, oh well — fall through

# Launch uvicorn
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "helper_program.api:app",
        host="127.0.0.1",
        port=8000,
        log_config=None,
    )
