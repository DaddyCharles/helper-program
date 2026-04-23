import os
from typing import Any

import yaml


CONFIG_PATH = os.path.expanduser("~/.helper-program/config.yaml")

DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-4-6"
DEFAULT_GROQ_MODEL = "llama-3.3-70b-versatile"

# Advanced settings — surfaced via the Settings modal's Advanced section.
# Defaults preserve current behavior for users who never open the panel.
ADVANCED_DEFAULTS: dict = {
    "max_turns_per_doc": 50,
    "cc_max_retries": 3,
    "loop_threshold": 12,
    "git_auto_commit": True,
    "daily_summary_time": "00:00",
    # 4A: morning recap fires *separately* from the midnight summary so the
    # operator gets a fresh, action-oriented digest of what happened overnight
    # without having to scroll Discord history. Local time, HH:MM.
    "morning_summary_time": "08:00",
    "sound_notifications": False,
    "groq_verification": True,
    "cost_display": True,
    "session_checkpoints": True,
    # ADD 5: cost caps. When per-session cost exceeds per_session_cost_cap_usd
    # OR rolling-day total exceeds daily_cost_cap_usd, the session is paused
    # and the operator is pinged on Discord. Set to 0 to disable a cap.
    "per_session_cost_cap_usd": 30.0,
    "daily_cost_cap_usd": 100.0,
    # IMP 2 — overnight autonomous mode. Toggled from the dashboard sidebar.
    # When True: force claude-sonnet-4-6, gate most Discord pings to critical
    # only, and append a conservative-implementation addendum to Claude One's
    # system prompt. Off by default — normal behaviour is fully retained.
    "overnight_mode": False,
    # Storage cleanup — runs on startup and every 24h when enabled. Deletes
    # old transcripts/checkpoints/build-manifests only; DB rows and the
    # WHAT-I-BUILT.md / BUILD-CERTIFICATE.md / MANUAL-ACTIONS.md artefacts
    # are immortal regardless of age.
    "storage_auto_cleanup": True,
    "storage_transcript_retention_days": 60,
    "storage_checkpoint_retention_days": 30,
    "storage_manifest_retention_days": 90,
}


def get_config() -> dict:
    try:
        with open(CONFIG_PATH, "r") as f:
            cfg = yaml.safe_load(f) or {}
    except FileNotFoundError:
        cfg = {}
    anth = cfg.get("anthropic")
    if not isinstance(anth, dict):
        anth = {}
    anth.setdefault("api_key", "")
    anth.setdefault("model", DEFAULT_ANTHROPIC_MODEL)
    anth.setdefault("fast_mode", False)
    cfg["anthropic"] = anth
    groq = cfg.get("groq")
    if not isinstance(groq, dict):
        groq = {}
    groq.setdefault("api_key", "")
    groq.setdefault("model", DEFAULT_GROQ_MODEL)
    cfg["groq"] = groq
    advanced = cfg.get("advanced")
    if not isinstance(advanced, dict):
        advanced = {}
    for k, v in ADVANCED_DEFAULTS.items():
        advanced.setdefault(k, v)
    cfg["advanced"] = advanced
    return cfg


def get_advanced() -> dict:
    """Convenience accessor — returns the merged advanced settings dict."""
    return (get_config() or {}).get("advanced") or dict(ADVANCED_DEFAULTS)


def _deep_merge(base: dict, updates: dict) -> dict:
    for key, value in updates.items():
        if (
            isinstance(value, dict)
            and isinstance(base.get(key), dict)
        ):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def save_config(updates: dict[str, Any]) -> dict:
    """Deep-merge `updates` into ~/.helper-program/config.yaml and return the new config.

    Creates the file (and parent dir) if missing. Values set to None or empty
    strings are preserved as-is (so a user can explicitly clear a field).
    """
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    current = get_config()
    merged = _deep_merge(current, updates)
    with open(CONFIG_PATH, "w") as f:
        yaml.safe_dump(merged, f, default_flow_style=False, sort_keys=False)
    return merged
