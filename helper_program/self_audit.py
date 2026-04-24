"""Self-audit — periodic health checks for the running service.

Runs the seven checks listed in the spec and classifies each as ok / warning
/ critical. The 4-hour scheduler is a simple asyncio loop the FastAPI startup
hook spawns; the manual /system/audit endpoint reuses run_audit() directly.

Result handling lives in this module:
  - all-pass    → silent log only
  - any warning → emit an audit_alert event (level="warning") and let the
                  dashboard auto-dismiss after 30s
  - any critical → emit audit_alert (level="critical") AND send Discord ping
                   so Charlie sees it on his phone

The audit never interrupts a running session — checks are read-only.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import time
from typing import Any, Awaitable, Callable

from helper_program import config as _config
from helper_program import db
from helper_program.discord_notifier import send_human_ping

logger = logging.getLogger(__name__)

AUDIT_INTERVAL_SECONDS = 4 * 60 * 60  # 4 hours
CLAUDE_CLI_PATH = "/Users/charlieprest/.local/bin/claude"
HELPER_HOME = os.path.expanduser("~/.helper-program")
CHECKPOINTS_DIR = os.path.join(HELPER_HOME, "checkpoints")

DISK_WARN_BYTES = 500 * 1024 * 1024     # 500 MB
DISK_CRITICAL_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB

STUCK_SESSION_SECONDS = 60 * 60         # 1 hour with no turn change
OLD_CHECKPOINT_DAYS = 7

# Optional broadcast hook — wired up by api.py at startup so the dashboard
# can show audit_alert banners. Signature: async fn(data: dict) -> None.
_broadcast: Callable[[dict], Awaitable[None]] | None = None
_loop_task: asyncio.Task | None = None
_last_audit: dict | None = None


def set_broadcast(fn: Callable[[dict], Awaitable[None]] | None) -> None:
    global _broadcast
    _broadcast = fn


# ── Individual checks ────────────────────────────────────────────────────

async def _check_anthropic_ping() -> dict:
    from helper_program.llm_client import test_api_key
    cfg = _config.get_config() or {}
    anth = cfg.get("anthropic") or {}
    key = anth.get("api_key", "") or ""
    if not key:
        return {"name": "Anthropic API", "level": "critical", "ok": False,
                "detail": "No key configured."}
    try:
        ok, msg = await test_api_key(key, anth.get("model") or _config.DEFAULT_ANTHROPIC_MODEL)
    except Exception as e:
        return {"name": "Anthropic API", "level": "critical", "ok": False,
                "detail": f"{type(e).__name__}: {e}"}
    return {"name": "Anthropic API", "level": "critical" if not ok else "ok",
            "ok": bool(ok), "detail": msg}


async def _check_groq_ping() -> dict:
    from helper_program.groq_manager import test_api_key, _is_vpn_blocked
    cfg = _config.get_config() or {}
    groq = cfg.get("groq") or {}
    key = groq.get("api_key", "") or ""
    if not key:
        return {"name": "Groq API", "level": "warning", "ok": False,
                "detail": "No Groq key configured."}
    try:
        ok, msg = await test_api_key(key, groq.get("model") or _config.DEFAULT_GROQ_MODEL)
    except Exception as e:
        # IMP 3 — 403 (VPN/firewall block) isn't a failure for us anymore:
        # enhance_credential_questions / split_document / WHAT-I-BUILT all
        # fall back to Anthropic Haiku automatically. Report OK with a note
        # so the audit is green as long as the Anthropic key is configured.
        if _is_vpn_blocked(e) and (cfg.get("anthropic") or {}).get("api_key"):
            return {"name": "Groq API", "level": "ok", "ok": True,
                    "detail": "Groq blocked (VPN/firewall) — Anthropic Haiku fallback active."}
        return {"name": "Groq API", "level": "warning", "ok": False,
                "detail": f"{type(e).__name__}: {e}"}
    # IMP 3 — same treatment for structured failures that reach here.
    if not ok and (cfg.get("anthropic") or {}).get("api_key"):
        ml = (msg or "").lower()
        if (
            "403" in ml
            or "access denied" in ml
            or "please check your network settings" in ml
        ):
            return {"name": "Groq API", "level": "ok", "ok": True,
                    "detail": "Groq blocked (VPN/firewall) — Anthropic Haiku fallback active."}
    return {"name": "Groq API", "level": "warning" if not ok else "ok",
            "ok": bool(ok), "detail": msg}


async def _check_claude_cli() -> dict:
    try:
        proc = await asyncio.create_subprocess_exec(
            CLAUDE_CLI_PATH, "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=8.0)
    except FileNotFoundError:
        return {"name": "Claude Code CLI", "level": "critical", "ok": False,
                "detail": f"Not found at {CLAUDE_CLI_PATH}."}
    except asyncio.TimeoutError:
        return {"name": "Claude Code CLI", "level": "critical", "ok": False,
                "detail": "claude --version timed out."}
    except Exception as e:
        return {"name": "Claude Code CLI", "level": "critical", "ok": False,
                "detail": f"{type(e).__name__}: {e}"}
    if proc.returncode != 0:
        return {"name": "Claude Code CLI", "level": "critical", "ok": False,
                "detail": (stderr or b"").decode(errors="replace").strip()[:200] or "non-zero exit"}
    out = (stdout or b"").decode(errors="replace").strip().splitlines()[0:1]
    return {"name": "Claude Code CLI", "level": "ok", "ok": True,
            "detail": out[0] if out else "ok"}


async def _check_config_completeness() -> dict:
    cfg = _config.get_config() or {}
    anth = cfg.get("anthropic") or {}
    groq = cfg.get("groq") or {}
    discord = cfg.get("discord") or {}
    missing = []
    if not (anth.get("api_key") or "").strip():
        missing.append("anthropic.api_key")
    if not (groq.get("api_key") or "").strip():
        missing.append("groq.api_key")
    if not (discord.get("bot_token") or "").strip():
        missing.append("discord.bot_token")
    if not (discord.get("channel_id") or "").strip():
        missing.append("discord.channel_id")
    if not missing:
        return {"name": "Config completeness", "level": "ok", "ok": True,
                "detail": "All keys + Discord configured."}
    # Anthropic key missing is critical; everything else is a warning.
    is_critical = "anthropic.api_key" in missing
    return {
        "name": "Config completeness",
        "level": "critical" if is_critical else "warning",
        "ok": False,
        "detail": f"Missing: {', '.join(missing)}",
    }


async def _check_disk_space() -> dict:
    """Walk ~/.helper-program/ and add up file sizes. Mirrors `du -sh`."""
    if not os.path.isdir(HELPER_HOME):
        return {"name": "Disk usage (~/.helper-program)", "level": "ok", "ok": True,
                "detail": "Directory does not exist yet."}

    def _walk_total() -> int:
        total = 0
        for dirpath, _dirnames, filenames in os.walk(HELPER_HOME):
            for fn in filenames:
                try:
                    total += os.path.getsize(os.path.join(dirpath, fn))
                except OSError:
                    pass
        return total

    try:
        total_bytes = await asyncio.to_thread(_walk_total)
    except Exception as e:
        return {"name": "Disk usage (~/.helper-program)", "level": "warning", "ok": False,
                "detail": f"{type(e).__name__}: {e}"}
    mb = total_bytes / (1024 * 1024)
    detail = f"{mb:.1f} MB"
    if total_bytes > DISK_CRITICAL_BYTES:
        return {"name": "Disk usage (~/.helper-program)", "level": "critical", "ok": False,
                "detail": f"{detail} — over 2 GB. Consider clearing old checkpoints."}
    if total_bytes > DISK_WARN_BYTES:
        return {"name": "Disk usage (~/.helper-program)", "level": "warning", "ok": False,
                "detail": f"{detail} — over 500 MB."}
    return {"name": "Disk usage (~/.helper-program)", "level": "ok", "ok": True,
            "detail": detail}


async def _check_stuck_sessions() -> dict:
    """Flag any 'running' session whose current_turn hasn't moved in >1h."""
    try:
        sessions = await db.list_sessions()
    except Exception as e:
        return {"name": "Stuck sessions", "level": "warning", "ok": False,
                "detail": f"Could not list sessions: {e}"}
    now = time.time()
    stuck: list[str] = []
    for s in sessions or []:
        if s.get("status") != "running":
            continue
        updated_at = s.get("updated_at") or s.get("created_at") or ""
        # updated_at is an ISO string — parse to epoch seconds.
        try:
            from datetime import datetime
            ts = datetime.fromisoformat(updated_at.replace("Z", "+00:00")).timestamp()
        except Exception:
            continue
        if now - ts > STUCK_SESSION_SECONDS:
            stuck.append(s.get("name") or s.get("session_id") or "?")
    if not stuck:
        return {"name": "Stuck sessions", "level": "ok", "ok": True,
                "detail": "None."}
    return {
        "name": "Stuck sessions",
        "level": "warning",
        "ok": False,
        "detail": f"{len(stuck)} session(s) idle >1h: {', '.join(stuck)}",
    }


async def _check_old_checkpoints() -> dict:
    """Flag checkpoint files older than 7 days."""
    if not os.path.isdir(CHECKPOINTS_DIR):
        return {"name": "Old checkpoints", "level": "ok", "ok": True,
                "detail": "No checkpoint dir yet."}
    cutoff = time.time() - (OLD_CHECKPOINT_DAYS * 86400)
    old_count = 0
    try:
        for dirpath, _dirnames, filenames in os.walk(CHECKPOINTS_DIR):
            for fn in filenames:
                try:
                    if os.path.getmtime(os.path.join(dirpath, fn)) < cutoff:
                        old_count += 1
                except OSError:
                    pass
    except Exception as e:
        return {"name": "Old checkpoints", "level": "warning", "ok": False,
                "detail": f"{type(e).__name__}: {e}"}
    if old_count == 0:
        return {"name": "Old checkpoints", "level": "ok", "ok": True,
                "detail": "All checkpoints fresh."}
    return {
        "name": "Old checkpoints",
        "level": "warning",
        "ok": False,
        "detail": f"{old_count} checkpoint file(s) older than {OLD_CHECKPOINT_DAYS} days.",
    }


# ── Orchestration ────────────────────────────────────────────────────────

async def run_audit() -> dict:
    """Run all seven checks and return a summary dict.

    Always succeeds — individual check failures are captured in the result.
    """
    global _last_audit
    started = time.time()
    checks = await asyncio.gather(
        _check_anthropic_ping(),
        _check_groq_ping(),
        _check_claude_cli(),
        _check_config_completeness(),
        _check_disk_space(),
        _check_stuck_sessions(),
        _check_old_checkpoints(),
        return_exceptions=True,
    )
    safe: list[dict] = []
    for c in checks:
        if isinstance(c, Exception):
            safe.append({"name": "(unknown)", "level": "warning", "ok": False,
                         "detail": f"{type(c).__name__}: {c}"})
        else:
            safe.append(c)

    has_critical = any(c.get("level") == "critical" and not c.get("ok") for c in safe)
    has_warning = any(c.get("level") == "warning" and not c.get("ok") for c in safe)
    summary = {
        "checks": safe,
        "has_critical": has_critical,
        "has_warning": has_warning,
        "ok": not (has_critical or has_warning),
        "ran_at": started,
        "duration_seconds": round(time.time() - started, 2),
    }
    _last_audit = summary
    await _handle_result(summary)
    return summary


def get_last_audit() -> dict | None:
    return _last_audit


async def _handle_result(summary: dict) -> None:
    """Emit dashboard banner + Discord ping per the severity rules."""
    if summary["ok"]:
        logger.info("self_audit: all checks passed in %.2fs", summary["duration_seconds"])
        return

    failing = [c for c in summary["checks"] if not c.get("ok")]
    detail_lines = [f"- {c['name']}: {c.get('detail', '')}" for c in failing]
    detail_text = "\n".join(detail_lines)

    if summary["has_critical"]:
        level = "critical"
        logger.warning("self_audit CRITICAL:\n%s", detail_text)
    else:
        level = "warning"
        logger.info("self_audit WARNING:\n%s", detail_text)

    # Dashboard broadcast.
    if _broadcast is not None:
        try:
            await _broadcast({
                "event": "audit_alert",
                "level": level,
                "summary": summary,
            })
        except Exception as e:
            logger.warning("audit broadcast failed: %s", e)

    # Discord ping for critical only.
    if summary["has_critical"]:
        cfg = _config.get_config() or {}
        discord = cfg.get("discord") or {}
        token = discord.get("bot_token", "") or ""
        channel = discord.get("channel_id", "") or ""
        if token and channel:
            try:
                await send_human_ping(
                    session_name="Self-audit",
                    actor_name="HELPER",
                    question_text=(
                        "[TO:HUMAN] Helper Program self-audit found a critical "
                        "issue:\n\n" + detail_text
                    ),
                    bot_token=token,
                    channel_id=channel,
                )
            except Exception as e:
                logger.warning("audit Discord ping failed: %s", e)


async def _audit_loop() -> None:
    """Background task — runs the audit every 4h. Sleeps 60s before the
    first run so startup hooks finish first.
    """
    await asyncio.sleep(60)
    while True:
        try:
            await run_audit()
        except Exception as e:
            logger.warning("self_audit loop iteration failed: %s", e)
        await asyncio.sleep(AUDIT_INTERVAL_SECONDS)


def start_scheduler() -> None:
    global _loop_task
    if _loop_task is not None and not _loop_task.done():
        return
    _loop_task = asyncio.create_task(_audit_loop(), name="self_audit_loop")
    logger.info("self_audit scheduler started (every %d s)", AUDIT_INTERVAL_SECONDS)


def stop_scheduler() -> None:
    global _loop_task
    if _loop_task is not None and not _loop_task.done():
        _loop_task.cancel()
    _loop_task = None
