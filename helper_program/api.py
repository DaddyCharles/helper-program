"""FastAPI application — REST endpoints and WebSocket support."""

import asyncio
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from helper_program import HELPER_PROGRAM_VERSION

logger = logging.getLogger(__name__)

from fastapi import (
    FastAPI,
    File,
    HTTPException,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import AliasChoices, BaseModel, Field

from helper_program import caffeinate_manager, daily_summary, db, discord_bot, self_audit, session_manager

PROJECTS_ROOT = Path(os.path.expanduser("~/.helper-program/projects"))
# Legacy per-session storage — kept readable for any sessions created before
# the per-project move so their docs_state still resolves.
LEGACY_DOCS_ROOT = Path(os.path.expanduser("~/.helper-program/sessions"))
SESSIONS_ROOT = Path(os.path.expanduser("~/.helper-program/sessions"))
CHECKPOINTS_ROOT = Path(os.path.expanduser("~/.helper-program/checkpoints"))

# Upload cap — enforced in both the wizard and the upload endpoint.
MAX_DOCS_PER_SESSION = 50

_HERE = Path(__file__).parent
# 5B: process-start timestamp powers /health uptime calculation. Captured
# at module import (before the FastAPI app exists) so the first /health
# response is accurate even if the request arrives during startup.
_PROCESS_START_AT = time.time()
app = FastAPI(title="Helper Program", version=HELPER_PROGRAM_VERSION)
app.mount("/static", StaticFiles(directory=_HERE / "static"), name="static")
templates = Jinja2Templates(directory=_HERE / "templates")


@app.on_event("startup")
async def _wire_broadcast():
    session_manager.set_broadcast(ws_manager.broadcast)

    # Start Discord bot and wire reply callback
    discord_bot.set_reply_callback(
        lambda sid, content: session_manager.submit_human_reply(sid, content)
    )
    try:
        await discord_bot.start_bot()
    except Exception as e:
        logger.warning("Discord bot failed to start: %s", e)

    # Rehydrate sessions that were running/waiting before restart
    try:
        await session_manager.rehydrate_running_sessions()
    except Exception as e:
        logger.warning("Session rehydration failed: %s", e)

    # Daily summary scheduler — fires at advanced.daily_summary_time.
    try:
        daily_summary.start()
    except Exception as e:
        logger.warning("daily_summary scheduler failed to start: %s", e)

    # Self-audit — wire dashboard broadcast and start the 4h loop.
    try:
        self_audit.set_broadcast(ws_manager.broadcast_all)
        self_audit.start_scheduler()
    except Exception as e:
        logger.warning("self_audit scheduler failed to start: %s", e)

    # Discord persisted-queue retry worker. Drains failed pings every 60s
    # so a Discord outage or restart never loses a notification.
    try:
        from helper_program import discord_notifier
        discord_notifier.start_queue_worker()
    except Exception as e:
        logger.warning("discord_notifier queue worker failed to start: %s", e)

    # Storage cleanup — run immediately on boot, then every 24h. Settings can
    # disable the recurring pass via ``storage_auto_cleanup = false``.
    try:
        cfg_s = _load_storage_settings()
        if cfg_s.get("auto_cleanup", True):
            asyncio.create_task(session_manager.start_cleanup_scheduler())
        else:
            # One-shot pass at boot so orphaned files still get reaped even
            # when the recurring scheduler is disabled.
            asyncio.create_task(
                asyncio.to_thread(session_manager._run_storage_cleanup)
            )
    except Exception as e:
        logger.warning("storage cleanup scheduler failed to start: %s", e)


@app.on_event("shutdown")
async def _shutdown():
    try:
        daily_summary.stop()
    except Exception:
        pass
    try:
        self_audit.stop_scheduler()
    except Exception:
        pass
    # Kill any user-launched project processes so they don't orphan on macOS.
    try:
        session_manager.shutdown_all_projects()
    except Exception:
        pass


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    return templates.TemplateResponse(request=request, name="dashboard.html")


@app.get("/system/caffeinate")
@app.get("/caffeinate/status")
async def caffeinate_state() -> dict:
    """Current caffeinate status — dashboard polls on load so the indicator
    is correct before any caffeinate_state event fires. Aliased at
    /caffeinate/status for convenience.
    """
    return {"active": caffeinate_manager.is_active()}


CLAUDE_CLI_PATH = "/Users/charlieprest/.local/bin/claude"


async def _preflight_check_claude_cli() -> dict:
    """Run `claude --version` and return a check dict."""
    try:
        proc = await asyncio.create_subprocess_exec(
            CLAUDE_CLI_PATH, "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=8.0)
    except FileNotFoundError:
        return {"name": "Claude Code CLI", "level": "critical", "ok": False,
                "detail": f"Not found at {CLAUDE_CLI_PATH}. Install: docs.claude.com/claude-code"}
    except asyncio.TimeoutError:
        return {"name": "Claude Code CLI", "level": "critical", "ok": False,
                "detail": "claude --version timed out (>8s)."}
    except Exception as e:
        return {"name": "Claude Code CLI", "level": "critical", "ok": False,
                "detail": f"{type(e).__name__}: {e}"}
    if proc.returncode != 0:
        return {"name": "Claude Code CLI", "level": "critical", "ok": False,
                "detail": (stderr or b"").decode(errors="replace").strip() or "non-zero exit"}
    out = (stdout or b"").decode(errors="replace").strip().splitlines()[0:1]
    return {"name": "Claude Code CLI", "level": "critical", "ok": True,
            "detail": (out[0] if out else "ok")}


async def _preflight_check_anthropic() -> dict:
    from helper_program import config as _config
    from helper_program.llm_client import test_api_key as _test
    cfg = _config.get_config() or {}
    anth = cfg.get("anthropic") or {}
    key = anth.get("api_key", "") or ""
    if not key:
        return {"name": "Anthropic API key", "level": "critical", "ok": False,
                "detail": "No key set — open Settings to add one."}
    ok, msg = await _test(key, anth.get("model") or _config.DEFAULT_ANTHROPIC_MODEL)
    return {"name": "Anthropic API key", "level": "critical", "ok": bool(ok), "detail": msg}


async def _preflight_check_groq() -> dict:
    from helper_program import config as _config
    from helper_program.groq_manager import test_api_key as _test
    cfg = _config.get_config() or {}
    groq = cfg.get("groq") or {}
    key = groq.get("api_key", "") or ""
    if not key:
        return {"name": "Groq API key", "level": "warning", "ok": False,
                "detail": "No Groq key — Groq features (estimates, simplified pings) will be skipped."}
    ok, msg = await _test(key, groq.get("model") or _config.DEFAULT_GROQ_MODEL)
    return {"name": "Groq API key", "level": "warning", "ok": bool(ok), "detail": msg}


async def _preflight_check_project_dir(project_dir: str | None) -> dict:
    if not project_dir:
        return {"name": "Project folder", "level": "critical", "ok": False,
                "detail": "No project folder supplied — Claude Code needs a writable directory."}
    expanded = os.path.expanduser(project_dir)
    if not os.path.isdir(expanded):
        return {"name": "Project folder", "level": "critical", "ok": False,
                "detail": f"Folder does not exist: {expanded}"}
    test_path = os.path.join(expanded, ".helper-program-write-test")
    try:
        with open(test_path, "w") as f:
            f.write("")
        os.remove(test_path)
    except Exception as e:
        return {"name": "Project folder", "level": "critical", "ok": False,
                "detail": f"Not writable: {e}"}
    return {"name": "Project folder", "level": "critical", "ok": True,
            "detail": expanded}


async def _preflight_check_git(project_dir: str | None) -> dict:
    if not project_dir:
        return {"name": "Git repository", "level": "warning", "ok": False,
                "detail": "Not checked — no project folder selected."}
    expanded = os.path.expanduser(project_dir)
    if not os.path.isdir(os.path.join(expanded, ".git")):
        return {"name": "Git repository", "level": "warning", "ok": False,
                "detail": "No .git/ in project folder — auto-commits will be skipped."}
    return {"name": "Git repository", "level": "warning", "ok": True,
            "detail": ".git/ found — auto-commits enabled."}


async def _preflight_check_discord() -> dict:
    from helper_program import config as _config
    cfg = _config.get_config() or {}
    discord = cfg.get("discord") or {}
    token = discord.get("bot_token", "") or ""
    channel = discord.get("channel_id", "") or ""
    if not token or not channel:
        return {"name": "Discord bot", "level": "warning", "ok": False,
                "detail": "Bot token or channel not set — Discord pings will not be sent."}
    return {"name": "Discord bot", "level": "warning", "ok": True,
            "detail": "Token + channel configured."}


def _preflight_check_fast_mode() -> dict:
    from helper_program import config as _config
    cfg = _config.get_config() or {}
    anth = cfg.get("anthropic") or {}
    if anth.get("fast_mode"):
        return {"name": "Fast Mode", "level": "warning", "ok": True,
                "detail": "Fast Mode is ON — turns are faster but no cheaper. Cost projection assumes Fast pricing."}
    return {"name": "Fast Mode", "level": "warning", "ok": True,
            "detail": "Off (standard speed)."}


class PreflightRequest(BaseModel):
    project_dir: str | None = None


@app.post("/system/preflight")
async def preflight(req: PreflightRequest | None = None) -> dict:
    """Run the seven preflight checks before initialising a build.

    Returns a list of checks with name / level / ok / detail. The frontend
    decides whether to block (critical + !ok) or warn (warning + !ok).
    """
    project_dir = (req.project_dir if req else None) or None
    checks = await asyncio.gather(
        _preflight_check_anthropic(),
        _preflight_check_groq(),
        _preflight_check_claude_cli(),
        _preflight_check_project_dir(project_dir),
        _preflight_check_git(project_dir),
        _preflight_check_discord(),
        return_exceptions=True,
    )
    safe: list[dict] = []
    for c in checks:
        if isinstance(c, Exception):
            safe.append({"name": "(unknown)", "level": "warning", "ok": False,
                         "detail": f"{type(c).__name__}: {c}"})
        else:
            safe.append(c)
    safe.append(_preflight_check_fast_mode())
    has_critical_failure = any(c.get("level") == "critical" and not c.get("ok") for c in safe)
    return {
        "checks": safe,
        "ok": not has_critical_failure,
        "blockers": [c["name"] for c in safe if c.get("level") == "critical" and not c.get("ok")],
    }


@app.post("/system/audit")
async def trigger_audit() -> dict:
    """Run the seven self-audit checks on demand. Returns the same shape as
    the periodic 4h audit and emits the same audit_alert event when there
    is a warning or critical failure.
    """
    return await self_audit.run_audit()


@app.get("/system/audit/last")
async def get_last_audit_endpoint() -> dict:
    """Return the most recent audit summary (or an empty placeholder)."""
    last = self_audit.get_last_audit()
    if last is None:
        return {"checks": [], "ok": True, "ran_at": None, "has_critical": False, "has_warning": False}
    return last


# ── Storage + cleanup ───────────────────────────────────────────────────
_HELPER_ROOT = Path(os.path.expanduser("~/.helper-program"))


def _load_storage_settings() -> dict:
    """Read the storage-related keys from config.advanced with defaults."""
    from helper_program import config as _cfg
    adv = _cfg.get_advanced()
    return {
        "auto_cleanup": bool(adv.get("storage_auto_cleanup", True)),
        "transcript_days": int(adv.get("storage_transcript_retention_days", 60) or 60),
        "checkpoint_days": int(adv.get("storage_checkpoint_retention_days", 30) or 30),
        "manifest_days":   int(adv.get("storage_manifest_retention_days",   90) or 90),
    }


@app.get("/system/storage")
async def get_storage_usage() -> dict:
    """Current disk usage under ``~/.helper-program`` plus retention settings."""
    usage = await asyncio.to_thread(session_manager._dir_size_bytes, str(_HELPER_ROOT))
    cfg_s = _load_storage_settings()
    return {
        "bytes": int(usage),
        "mb": round(usage / (1024 * 1024), 2),
        "root": str(_HELPER_ROOT),
        "settings": cfg_s,
    }


class StorageCleanupRequest(BaseModel):
    transcript_days: int | None = None
    checkpoint_days: int | None = None
    manifest_days:   int | None = None


@app.post("/system/cleanup")
async def run_storage_cleanup(body: StorageCleanupRequest | None = None) -> dict:
    """Run the cleanup pass immediately. Optionally override retention windows
    for this one run (settings on disk are not mutated)."""
    cfg_s = _load_storage_settings()
    kw = {
        "transcript_days": (body.transcript_days if body and body.transcript_days else cfg_s["transcript_days"]),
        "checkpoint_days": (body.checkpoint_days if body and body.checkpoint_days else cfg_s["checkpoint_days"]),
        "manifest_days":   (body.manifest_days   if body and body.manifest_days   else cfg_s["manifest_days"]),
    }
    result = await asyncio.to_thread(session_manager._run_storage_cleanup, **kw)
    after = await asyncio.to_thread(session_manager._dir_size_bytes, str(_HELPER_ROOT))
    result["usage_bytes_after"] = int(after)
    result["usage_mb_after"] = round(after / (1024 * 1024), 2)
    return result


# ── One-click project runner ────────────────────────────────────────────
@app.post("/projects/{session_id}/start")
async def project_start(session_id: str) -> dict:
    """Detect the project under the session's ``project_dir`` and launch
    backend (+ optional frontend) dev servers. Returns the new status."""
    s = await db.get_session(session_id)
    if s is None:
        raise HTTPException(status_code=404, detail="Session not found")
    project_dir = (s.get("project_dir") or "").strip()
    if not project_dir or not os.path.isdir(project_dir):
        raise HTTPException(status_code=400, detail="Session has no project_dir or it no longer exists on disk.")
    try:
        status = await asyncio.to_thread(session_manager.start_project, session_id, project_dir)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Unexpected error starting project: {e}")
    return status


@app.post("/projects/{session_id}/stop")
async def project_stop(session_id: str) -> dict:
    return await asyncio.to_thread(session_manager.stop_project, session_id)


@app.get("/projects/{session_id}/status")
async def project_status(session_id: str) -> dict:
    return session_manager.get_project_status(session_id)


@app.get("/projects/{session_id}/logs")
async def project_logs_http(session_id: str, tail: int = 200) -> dict:
    """Non-WS fallback: return the last N lines of buffered logs."""
    return {"session_id": session_id, "lines": session_manager.get_project_logs(session_id, tail=tail)}


@app.websocket("/projects/{session_id}/logs")
async def project_logs_ws(ws: WebSocket, session_id: str) -> None:
    """Stream project logs to the dashboard. Replays the current ring buffer
    first so reconnects don't lose context, then tails live output."""
    await ws.accept()
    q = session_manager.subscribe_project_logs(session_id)
    try:
        # Replay buffered lines so a late-connecting dashboard sees history.
        for line in session_manager.get_project_logs(session_id):
            try:
                await ws.send_text(line)
            except Exception:
                return
        while True:
            try:
                line = await asyncio.wait_for(q.get(), timeout=30.0)
            except asyncio.TimeoutError:
                # Heartbeat to keep idle connections alive through proxies.
                try:
                    await ws.send_text("")
                except Exception:
                    return
                continue
            try:
                await ws.send_text(line)
            except Exception:
                return
    except WebSocketDisconnect:
        pass
    finally:
        session_manager.unsubscribe_project_logs(session_id, q)


# ── Build history ───────────────────────────────────────────────────────
_DONE_STATUSES = {"complete", "completed", "verified", "done"}


def _iter_docs(docs_state):
    """Normalise docs_state to a list of (name, meta) pairs.

    DB stores either a ``{"docs": [ {filename, status, ...}, ...]}`` dict (new
    shape), or a flat ``{name: meta_dict}`` mapping (legacy). Return an empty
    list for anything else.
    """
    if isinstance(docs_state, dict):
        docs = docs_state.get("docs")
        if isinstance(docs, list):
            pairs = []
            for d in docs:
                if not isinstance(d, dict):
                    continue
                name = d.get("filename") or d.get("name") or d.get("path") or ""
                pairs.append((name, d))
            return pairs
        # Legacy flat mapping
        return [(name, meta) for name, meta in docs_state.items() if isinstance(meta, dict)]
    if isinstance(docs_state, list):
        pairs = []
        for d in docs_state:
            if not isinstance(d, dict):
                continue
            name = d.get("filename") or d.get("name") or ""
            pairs.append((name, d))
        return pairs
    return []


def _history_entry(s: dict) -> dict:
    """Flatten a session row into the shape the /history UI expects."""
    pairs = _iter_docs(s.get("docs_state"))
    docs_total = len(pairs)
    docs_done = 0
    doc_items: list[dict] = []
    for name, meta in pairs:
        status = (meta or {}).get("status", "")
        if status in _DONE_STATUSES:
            docs_done += 1
        doc_items.append({
            "name": name,
            "status": status,
            "started_at": (meta or {}).get("started_at") or "",
            "completed_at": (meta or {}).get("completed_at") or "",
            "commit": (meta or {}).get("commit_sha") or (meta or {}).get("commit") or "",
        })
    completion_pct = round((docs_done / docs_total) * 100) if docs_total else 0

    # Rough duration: first doc.started_at → last doc.completed_at if present.
    started = [d["started_at"] for d in doc_items if d["started_at"]]
    ended = [d["completed_at"] for d in doc_items if d["completed_at"]]
    duration_seconds = 0
    try:
        if started and ended:
            from datetime import datetime as _dt
            t0 = _dt.fromisoformat(sorted(started)[0].replace("Z", "+00:00"))
            t1 = _dt.fromisoformat(sorted(ended)[-1].replace("Z", "+00:00"))
            duration_seconds = max(int((t1 - t0).total_seconds()), 0)
    except Exception:
        duration_seconds = 0

    # Tech stack — cheap detection from project_dir. Never fails loudly.
    stack_hints: list[str] = []
    try:
        pdir = s.get("project_dir") or ""
        if pdir and os.path.isdir(pdir):
            names = set(os.listdir(pdir))
            if "pyproject.toml" in names or "requirements.txt" in names:
                stack_hints.append("Python")
            if "package.json" in names:
                stack_hints.append("Node")
            if "Cargo.toml" in names:
                stack_hints.append("Rust")
            if "go.mod" in names:
                stack_hints.append("Go")
            if "Dockerfile" in names or "docker-compose.yml" in names:
                stack_hints.append("Docker")
            if "manifest.config.ts" in names:
                stack_hints.append("Chrome Ext")
            # Cheap framework sniff
            try:
                if "package.json" in names:
                    import json as _json
                    pj = _json.loads((Path(pdir) / "package.json").read_text("utf-8"))
                    deps = {**(pj.get("dependencies") or {}), **(pj.get("devDependencies") or {})}
                    if "react" in deps:   stack_hints.append("React")
                    if "next" in deps:    stack_hints.append("Next.js")
                    if "vue" in deps:     stack_hints.append("Vue")
                    if "svelte" in deps:  stack_hints.append("Svelte")
                    if "typescript" in deps: stack_hints.append("TypeScript")
                if "pyproject.toml" in names:
                    txt = (Path(pdir) / "pyproject.toml").read_text("utf-8", errors="ignore")
                    if "fastapi" in txt.lower():  stack_hints.append("FastAPI")
                    if "django"  in txt.lower():  stack_hints.append("Django")
                    if "flask"   in txt.lower():  stack_hints.append("Flask")
            except Exception:
                pass
    except Exception:
        pass

    # Completion badge vocabulary: complete | partial | needs_attention | (empty)
    cs = (s.get("completion_status") or "").strip()
    if cs == "complete":
        badge = "complete"
    elif cs == "partial":
        badge = "partial"
    elif cs == "needs_attention":
        badge = "needs_attention"
    elif s.get("status") in ("error", "failed"):
        badge = "failed"
    elif completion_pct == 0 and s.get("status") in ("running", "waiting", "waiting_input"):
        badge = "running"
    elif completion_pct >= 100:
        badge = "complete"
    elif completion_pct > 0:
        badge = "partial"
    else:
        badge = "failed"

    return {
        "session_id": s.get("session_id"),
        "name": s.get("name") or "",
        "created_at": s.get("created_at"),
        "status": s.get("status") or "",
        "completion_status": cs,
        "completion_badge": badge,
        "completion_pct": completion_pct,
        "docs_total": docs_total,
        "docs_done": docs_done,
        "docs": doc_items,
        "turns_used": int(s.get("current_turn") or 0),
        "max_turns": int(s.get("max_turns") or 0),
        "total_cost_usd": float(s.get("total_cost_usd") or 0.0),
        "cache_saved_usd": float(s.get("cache_saved_usd") or 0.0),
        "duration_seconds": duration_seconds,
        "quality_score": int(s.get("quality_score") if s.get("quality_score") is not None else -1),
        "files_created": int(s.get("files_created") if s.get("files_created") is not None else -1),
        "tests_passing": int(s.get("tests_passing") if s.get("tests_passing") is not None else -1),
        "tests_failing": int(s.get("tests_failing") if s.get("tests_failing") is not None else -1),
        "project_dir": s.get("project_dir") or "",
        "stack": stack_hints,
    }


def _find_build_summary(session: dict) -> dict:
    """Locate WHAT-I-BUILT.md / BUILD-CERTIFICATE.md / MANUAL-ACTIONS.md under
    the session's project dir. Returns relative paths + first-200-char previews."""
    out = {"what_i_built": None, "build_certificate": None, "manual_actions": None}
    pdir = session.get("project_dir") or ""
    if not (pdir and os.path.isdir(pdir)):
        return out
    wanted = {
        "WHAT-I-BUILT.md": "what_i_built",
        "BUILD-CERTIFICATE.md": "build_certificate",
        "MANUAL-ACTIONS.md": "manual_actions",
    }
    try:
        for root, _dirs, files in os.walk(pdir, followlinks=False):
            for f in files:
                if f in wanted:
                    full = os.path.join(root, f)
                    try:
                        text = Path(full).read_text("utf-8", errors="ignore")
                    except Exception:
                        text = ""
                    out[wanted[f]] = {
                        "path": full,
                        "preview": text[:600],
                    }
    except Exception:
        pass
    return out


@app.get("/history")
async def list_history() -> list[dict]:
    """All sessions, sorted by created_at desc, flattened for the History UI."""
    sessions = await db.list_sessions()
    # list_sessions already returns newest-first.
    return [_history_entry(s) for s in sessions]


@app.get("/history/{session_id}")
async def history_detail(session_id: str) -> dict:
    """Expanded detail for one history entry — docs list, commit refs, and
    previews of WHAT-I-BUILT.md / BUILD-CERTIFICATE.md / MANUAL-ACTIONS.md."""
    s = await db.get_session(session_id)
    if s is None:
        raise HTTPException(status_code=404, detail="Session not found")
    entry = _history_entry(s)
    entry["artefacts"] = _find_build_summary(s)
    return entry


def _bucket_doc(name: str) -> str:
    """Map a doc filename to a short type bucket for analytics.

    E.g. ``02-auth.md`` → ``auth``. Strips numeric prefix + extension and
    takes the first hyphen-delimited token (lowered). Unknowns bucket to the
    stem so the UI still surfaces them."""
    base = os.path.splitext(os.path.basename(name or ""))[0]
    # Strip leading digits + dashes (e.g. "01-" or "001_")
    i = 0
    while i < len(base) and (base[i].isdigit() or base[i] in "._-"):
        i += 1
    base = base[i:] or base
    # First word token
    for sep in ("-", "_", " "):
        if sep in base:
            base = base.split(sep, 1)[0]
            break
    return base.lower() or "unknown"


@app.get("/history/analytics/summary")
async def history_analytics() -> dict:
    """Aggregate stats across every session in the DB. Safe to call while
    builds are in flight — uses whatever ``docs_state`` is persisted now."""
    sessions = await db.list_sessions()
    total_sessions = len(sessions)
    total_cost = 0.0
    total_files = 0
    completion_pcts: list[float] = []
    # Per-doc-type outcomes for success/difficulty ranking.
    bucket_stats: dict[str, dict] = {}
    # Cost trend series (chronological)
    trend: list[dict] = []
    # Hour-of-day where successful builds complete.
    finish_hours: list[int] = []
    status_counts = {"complete": 0, "partial": 0, "needs_attention": 0, "failed": 0, "other": 0}

    for s in sessions:
        pairs = _iter_docs(s.get("docs_state"))
        docs_total = len(pairs)
        docs_done = sum(1 for (_n, v) in pairs if (v or {}).get("status") in _DONE_STATUSES)
        pct = (docs_done / docs_total * 100.0) if docs_total else 0.0
        completion_pcts.append(pct)
        total_cost += float(s.get("total_cost_usd") or 0.0)
        fc = int(s.get("files_created") or 0)
        if fc > 0:
            total_files += fc
        cs = (s.get("completion_status") or "").strip()
        if cs in status_counts:
            status_counts[cs] += 1
        elif s.get("status") in ("error", "failed"):
            status_counts["failed"] += 1
        else:
            status_counts["other"] += 1

        # Bucketed doc outcomes
        for name, meta in pairs:
            b = _bucket_doc(name)
            slot = bucket_stats.setdefault(b, {"total": 0, "complete": 0})
            slot["total"] += 1
            if (meta or {}).get("status") in _DONE_STATUSES:
                slot["complete"] += 1

        # Trend entry (one per session; oldest first)
        trend.append({
            "session_id": s.get("session_id"),
            "name": s.get("name") or "",
            "created_at": s.get("created_at"),
            "cost_usd": round(float(s.get("total_cost_usd") or 0.0), 4),
            "completion_pct": round(pct, 1),
        })

        # Finish-hour: latest completed_at among docs
        try:
            ends = [(v or {}).get("completed_at") for (_n, v) in pairs]
            ends = [e for e in ends if e]
            if ends and cs == "complete":
                from datetime import datetime as _dt
                latest = sorted(ends)[-1]
                dt = _dt.fromisoformat(latest.replace("Z", "+00:00"))
                finish_hours.append(dt.hour)
        except Exception:
            pass

    trend.sort(key=lambda r: r.get("created_at") or "")

    # Rank doc types by success rate (needs ≥ 2 samples to avoid noise)
    ranked = []
    for name, st in bucket_stats.items():
        if st["total"] < 1:
            continue
        rate = st["complete"] / st["total"]
        ranked.append({"type": name, "samples": st["total"], "success_rate": round(rate, 3)})
    ranked.sort(key=lambda r: (-r["samples"] >= 2, -r["success_rate"]))  # keep stable
    most_successful = sorted([r for r in ranked if r["samples"] >= 2], key=lambda r: -r["success_rate"])[:5]
    hardest         = sorted([r for r in ranked if r["samples"] >= 2], key=lambda r:  r["success_rate"])[:5]
    if not most_successful:
        # Fall back to single-sample buckets so the UI isn't blank on day 1.
        most_successful = sorted(ranked, key=lambda r: -r["success_rate"])[:5]
        hardest         = sorted(ranked, key=lambda r:  r["success_rate"])[:5]

    # Best build hour — highest count of successful completions.
    best_hour = None
    if finish_hours:
        from collections import Counter as _Counter
        c = _Counter(finish_hours)
        hr, _count = c.most_common(1)[0]
        best_hour = {"hour_utc": hr, "count": _count}

    avg_completion = round(sum(completion_pcts) / len(completion_pcts), 1) if completion_pcts else 0.0
    return {
        "total_sessions": total_sessions,
        "total_cost_usd": round(total_cost, 4),
        "total_files_created": total_files,
        "avg_completion_pct": avg_completion,
        "status_counts": status_counts,
        "most_successful_doc_types": most_successful,
        "hardest_doc_types": hardest,
        "cost_trend": trend,
        "best_build_hour_utc": best_hour,
    }


@app.get("/version")
async def version_endpoint() -> dict:
    """Bare-minimum version probe. Used by the dashboard footer; cheap to
    poll. Always returns the constant from helper_program/__init__.py."""
    return {"version": HELPER_PROGRAM_VERSION}


@app.get("/analytics")
async def analytics_endpoint() -> dict:
    """FIX 4 — cost attribution + cache ratio aggregated across sessions.

    Pulls per-session cost_totals from SQLite and live `_active` entries for
    still-running sessions, then sums:
      - total_cost_usd (grand total)
      - coordination_cost_usd / verification_cost_usd / analysis_cost_usd
      - rolling cache-hit ratio (cache_read / billable_input)
      - session count by status
    Also includes the latest session's breakdown so a single build can be
    inspected without a DB query.
    """
    sessions = await db.list_sessions()
    agg = {
        "total_cost_usd": 0.0,
        "coordination_cost_usd": 0.0,
        "verification_cost_usd": 0.0,
        "analysis_cost_usd": 0.0,
        "cache_read_tokens": 0,
        "billable_input_tokens": 0,
        "sessions_by_status": {},
        "session_count": len(sessions),
    }
    live = session_manager._active  # read-only snapshot
    latest = None
    for s in sessions:
        sid = s["session_id"]
        status = s.get("status") or "unknown"
        agg["sessions_by_status"][status] = agg["sessions_by_status"].get(status, 0) + 1
        # Prefer live in-memory totals over persisted session row — the row
        # only carries total_cost_usd, not the per-category breakdown.
        info = live.get(sid) if isinstance(live, dict) else None
        totals = (info or {}).get("cost_totals") if info else None
        if not isinstance(totals, dict):
            totals = {"total_cost_usd": float(s.get("total_cost_usd") or 0.0)}
        agg["total_cost_usd"] += float(totals.get("total_cost_usd") or 0.0)
        agg["coordination_cost_usd"] += float(totals.get("coordination_cost_usd") or 0.0)
        agg["verification_cost_usd"] += float(totals.get("verification_cost_usd") or 0.0)
        agg["analysis_cost_usd"] += float(totals.get("analysis_cost_usd") or 0.0)
        ctotals = (info or {}).get("cache_totals") if info else None
        if isinstance(ctotals, dict):
            agg["cache_read_tokens"] += int(ctotals.get("cache_read_tokens") or 0)
            agg["billable_input_tokens"] += int(ctotals.get("billable_input_tokens") or 0)
        if latest is None:
            latest = {
                "session_id": sid,
                "name": s.get("name"),
                "status": status,
                "total_cost_usd": float(totals.get("total_cost_usd") or 0.0),
                "coordination_cost_usd": float(totals.get("coordination_cost_usd") or 0.0),
                "verification_cost_usd": float(totals.get("verification_cost_usd") or 0.0),
                "analysis_cost_usd": float(totals.get("analysis_cost_usd") or 0.0),
            }
    billable = agg["billable_input_tokens"]
    cache_ratio = (agg["cache_read_tokens"] / billable) if billable else 0.0
    for k in (
        "total_cost_usd", "coordination_cost_usd",
        "verification_cost_usd", "analysis_cost_usd",
    ):
        agg[k] = round(agg[k], 4)
    agg["cache_hit_ratio"] = round(cache_ratio, 3)
    agg["cache_hit_pct"] = round(cache_ratio * 100.0, 1)
    agg["latest_session"] = latest
    return agg


@app.get("/health")
async def health_endpoint() -> dict:
    """5B — liveness/health probe. Always returns 200 unless the process
    itself is broken. Includes version, uptime, active-session count, and
    the most-recent self-audit summary so monitoring can alert on stale
    audits or critical failures without a second round-trip.
    """
    last_audit = self_audit.get_last_audit() or {
        "checks": [], "ok": True, "ran_at": None,
        "has_critical": False, "has_warning": False,
    }
    try:
        active_count = len(session_manager.list_active_sessions())
    except Exception:
        active_count = 0
    uptime = max(0.0, time.time() - _PROCESS_START_AT)
    return {
        "status": "ok",
        "version": HELPER_PROGRAM_VERSION,
        "uptime_seconds": round(uptime, 1),
        "active_sessions": active_count,
        "last_audit": last_audit,
    }


@app.get("/status")
async def status_endpoint() -> dict:
    """ADD 7 — at-a-glance roll-up of every session for monitoring/dashboards.

    Returns one row per session in DB order:
      {"name", "status", "doc": "N/M", "turn": int, "cost": "$X.XX"}

    The doc counter pulls live from in-memory `_active` when available
    (current_doc_index is the only place it exists at runtime), and falls
    back to "?/M" for stopped sessions where the index isn't persisted.
    Cost reads from the persisted total_cost_usd so even non-active rows
    show their last-known spend.
    """
    sessions = await db.list_sessions()
    rows: list[dict] = []
    for s in sessions:
        sid = s.get("session_id", "")
        info = session_manager.get_active_session(sid)
        # Read full session row so docs_state is populated (list_sessions
        # returns a lighter projection that may not include it).
        try:
            full = await db.get_session(sid) or {}
        except Exception:
            full = {}
        ds = (full.get("docs_state") or {}) if isinstance(full, dict) else {}
        docs_list = ds.get("docs") or []
        total_docs = len(docs_list)
        cur_idx = int(ds.get("current_index") or 0) + 1
        doc_str = f"{cur_idx}/{total_docs}" if total_docs else "0/0"
        if info is not None:
            totals = info.get("cost_totals") or {}
            cost_val = float(totals.get("total_cost_usd") or s.get("total_cost_usd") or 0.0)
        else:
            cost_val = float(s.get("total_cost_usd") or 0.0)
        rows.append({
            "name": s.get("name", ""),
            "status": s.get("status", ""),
            "doc": doc_str,
            "turn": int(s.get("current_turn") or 0),
            "cost": f"${cost_val:.2f}",
        })
    return {"sessions": rows}


# ─── /system/opus-available ───────────────────────────────────────────
# Probes the configured Anthropic key against claude-opus-4-7 with
# max_tokens=1 to check whether Opus is unlocked on the account. Some
# accounts get "rate limit of 0" on Opus until they request access from
# Anthropic; those users would otherwise pick an Opus option from the
# wizard and hit a hard failure mid-build. Result is cached for 1 hour
# so the wizard / Settings panel don't re-probe on every page load.
_OPUS_CACHE: dict = {"checked_at": 0.0, "result": None}
_OPUS_CACHE_TTL_SECONDS = 60 * 60  # 1 hour
_OPUS_PROBE_MODEL = "claude-opus-4-7"


async def _probe_opus_available() -> dict:
    """Return {available: bool, reason: str}. Never raises."""
    from helper_program import config as _config
    cfg = _config.get_config() or {}
    anth = cfg.get("anthropic") or {}
    api_key = (anth.get("api_key") or "").strip()
    if not api_key:
        return {"available": False, "reason": "No Anthropic API key configured"}

    try:
        from anthropic import AsyncAnthropic, APIStatusError
    except Exception as e:
        return {"available": False, "reason": f"anthropic SDK not importable: {e}"}

    client = AsyncAnthropic(api_key=api_key)
    try:
        await client.messages.create(
            model=_OPUS_PROBE_MODEL,
            max_tokens=1,
            messages=[{"role": "user", "content": "ok"}],
        )
        return {"available": True, "reason": ""}
    except APIStatusError as e:
        # Anthropic returns 429 with body "rate limit of 0" for accounts
        # that don't have Opus enabled. Sniff the body string both ways
        # (response.text() and serialized message) since the SDK's error
        # surface varies by version.
        status = getattr(e, "status_code", 0) or 0
        body = ""
        try:
            body = (e.message or "") + " " + str(getattr(e, "body", "") or "")
        except Exception:
            body = str(e)
        body_lower = body.lower()
        if status == 429 and "rate limit of 0" in body_lower:
            return {
                "available": False,
                "reason": "Opus rate limits not enabled on your account",
            }
        return {"available": False, "reason": f"HTTP {status}: {body[:200]}"}
    except Exception as e:
        return {"available": False, "reason": f"{type(e).__name__}: {str(e)[:200]}"}


@app.get("/system/opus-available")
async def opus_available_endpoint(refresh: bool = False) -> dict:
    """Return {available, reason, checked_at, cached}. Cached for 1h.

    Pass ?refresh=1 to force a fresh probe (used by the Settings test
    button). Wizard and Settings page-load lookups always honor the
    cache so a busy operator doesn't burn quota on every navigation.
    """
    now = time.time()
    cached = _OPUS_CACHE.get("result")
    age = now - float(_OPUS_CACHE.get("checked_at") or 0.0)
    if cached is not None and not refresh and age < _OPUS_CACHE_TTL_SECONDS:
        return {**cached, "checked_at": _OPUS_CACHE["checked_at"], "cached": True}

    result = await _probe_opus_available()
    _OPUS_CACHE["result"] = result
    _OPUS_CACHE["checked_at"] = now
    return {**result, "checked_at": now, "cached": False}


@app.post("/system/discord-action")
async def discord_action_endpoint(payload: dict) -> dict:
    """Dispatch a session control action triggered from outside the dashboard.

    The Discord rate-limit ping uses gateway-based component buttons (handled
    inside discord_bot.RateLimitView) which call session_manager directly —
    this HTTP endpoint exists for testing, scripting, and any future
    public-URL flow (e.g. Shortcuts, Stream Deck, ngrok-fronted callbacks).
    """
    action = (payload.get("action") or "").strip().lower()
    session_id = (payload.get("session_id") or "").strip()
    if not session_id:
        raise HTTPException(status_code=400, detail="session_id is required")
    if action == "retry":
        try:
            session = await session_manager.retry_session(session_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"ok": True, "action": "retry", "status": session["status"]}
    if action == "pause":
        try:
            session = await session_manager.pause_session(session_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"ok": True, "action": "pause", "status": session["status"]}
    raise HTTPException(status_code=400, detail=f"Unknown action: {action!r}")


@app.post("/system/test-rate-limit-ping")
async def test_rate_limit_ping(payload: dict) -> dict:
    """Send a real rate-limit Discord ping for verification (no countdown
    edits — just the initial post). Used for end-to-end testing the embed
    + buttons render correctly without waiting for an actual 429."""
    sid = (payload.get("session_id") or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="session_id is required")
    sess = await db.get_session(sid)
    if sess is None:
        raise HTTPException(status_code=404, detail="Session not found")
    msg_id = await discord_bot.notify_rate_limited(
        session_name=sess.get("name") or "(unnamed)",
        session_id=sid,
        doc_label=payload.get("doc_label") or "test-doc",
        turn=int(sess.get("current_turn") or 0),
        cooldown_seconds=int(payload.get("cooldown_seconds") or 30),
    )
    return {"ok": bool(msg_id), "message_id": msg_id}


@app.get("/usage")
async def get_usage_summary_endpoint() -> dict:
    """Return aggregated cost totals for the Settings → Usage panel.

    Anthropic's /v1/usage requires admin/org keys most users don't have, so
    the source of truth here is our own per-session cost tracking persisted
    to SQLite.
    """
    return await db.get_usage_summary()

# ---------------------------------------------------------------------------
# WebSocket connection manager
# ---------------------------------------------------------------------------

class ConnectionManager:
    """One dashboard tab per session.

    BUG 2 fix: a fresh `connectWS` from the dashboard kicks any prior sockets
    bound to the same session, and `broadcast` prunes any socket that fails
    `send_json`. Without this, the dashboard's reconnect logic could leave
    stale entries in `_connections[sid]` — each subsequent broadcast then
    fanned out to N stale + 1 live socket and the live one rendered dupes
    (typically 4× by the time the user noticed).
    """

    def __init__(self):
        self._connections: dict[str, list[WebSocket]] = {}

    async def connect(self, session_id: str, ws: WebSocket):
        await ws.accept()
        # Kick any prior sockets for this session — only the newest tab wins.
        # If the user genuinely wants two tabs, the older one will just
        # silently stop receiving events; harmless and self-evident.
        prior = self._connections.get(session_id, [])
        if prior:
            for old in list(prior):
                try:
                    await old.close(code=1000, reason="superseded by newer connection")
                except Exception:
                    pass
            self._connections[session_id] = []
        self._connections.setdefault(session_id, []).append(ws)

    def disconnect(self, session_id: str, ws: WebSocket):
        conns = self._connections.get(session_id, [])
        if ws in conns:
            conns.remove(ws)

    async def broadcast(self, session_id: str, data: dict):
        # Snapshot so we can prune in-place without mutating during iteration.
        live = self._connections.get(session_id, [])
        dead: list[WebSocket] = []
        for ws in list(live):
            try:
                await ws.send_json(data)
            except Exception:
                dead.append(ws)
        if dead:
            # Drop the carcasses so the next broadcast doesn't try them again.
            self._connections[session_id] = [w for w in live if w not in dead]

    async def broadcast_all(self, data: dict):
        """Fan out a message to every open dashboard socket regardless of session.
        Used for non-session-scoped events like self-audit alerts.
        """
        for sid, sid_conns in list(self._connections.items()):
            dead: list[WebSocket] = []
            for ws in list(sid_conns):
                try:
                    await ws.send_json(data)
                except Exception:
                    dead.append(ws)
            if dead:
                self._connections[sid] = [w for w in sid_conns if w not in dead]


ws_manager = ConnectionManager()

# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------

class CreateSessionRequest(BaseModel):
    name: str
    project_dir: str | None = None
    actors_enabled: list[str] = Field(default_factory=lambda: ["CLAUDE_ONE", "CLAUDE_CODE"])
    system_prompts: dict[str, str] = Field(default_factory=dict)
    max_turns: int = Field(default=500, ge=1, le=500)
    discord_webhook_url: str = ""
    # Optional: preload build docs from a shipped template (slug from
    # GET /templates where kind == "builtin"). When provided, the
    # template's docs are materialized into the session's project-docs
    # folder with {PROJECT_NAME} substitution before the response is
    # returned, so the client doesn't need a second round-trip.
    template_name: str | None = None


class InjectMessageRequest(BaseModel):
    content: str
    actor: str = "CLAUDE_ONE"


class HumanReplyRequest(BaseModel):
    content: str


class UpdatePromptsRequest(BaseModel):
    system_prompts: dict[str, str]


class ExtendTurnsRequest(BaseModel):
    additional_turns: int


class StartSessionRequest(BaseModel):
    opening_prompt: str | None = None


class GeneratePromptRequest(BaseModel):
    project_description: str
    tech_stack: str = ""
    success_criteria: str = ""
    constraints: str = ""


class ConfigPatchRequest(BaseModel):
    discord_bot_token: str | None = None
    discord_channel_id: str | None = None
    anthropic_api_key: str | None = None
    model: str | None = None
    fast_mode: bool | None = None
    groq_api_key: str | None = None
    groq_model: str | None = None
    # Explicit clear flags — empty strings are otherwise ignored by the
    # save logic. Setting any of these true wipes the corresponding secret.
    clear_anthropic_api_key: bool = False
    clear_groq_api_key: bool = False
    clear_discord_bot_token: bool = False
    # Advanced settings — any subset may be supplied; absent keys keep their
    # current value. See helper_program.config.ADVANCED_DEFAULTS for the menu.
    advanced: dict | None = None


class TestPingRequest(BaseModel):
    bot_token: str | None = None
    channel_id: str | None = None


class TestApiKeyRequest(BaseModel):
    api_key: str | None = None
    model: str | None = None


class SetupAnswersRequest(BaseModel):
    answers: dict[str, str]


class ResumeCheckpointRequest(BaseModel):
    turn: int


class NotesRequest(BaseModel):
    content: str


class SaveTemplateRequest(BaseModel):
    template_name: str
    description: str = ""


class EstimateDoc(BaseModel):
    filename: str
    # Accept BOTH `text` (canonical, used by the wizard) and `content` (used by
    # ad-hoc clients and our own debug curls). Without the alias, sending
    # `content` silently drops the doc body and the estimator returns "no
    # documents uploaded yet" — exactly the bug the user hit.
    text: str = Field(default="", validation_alias=AliasChoices("text", "content"))
    path: str = ""

    model_config = {"populate_by_name": True}


class EstimateBuildRequest(BaseModel):
    docs: list[EstimateDoc] = Field(default_factory=list)
    # Wizard never sends an api_key — server reads from config.
    api_key: str | None = None
    model: str | None = None


# ---------------------------------------------------------------------------
# REST endpoints — Sessions
# ---------------------------------------------------------------------------

@app.post("/sessions", status_code=201)
async def create_session(req: CreateSessionRequest) -> dict:
    session_id = str(uuid.uuid4())
    session = await db.create_session(
        session_id=session_id,
        name=req.name,
        project_dir=req.project_dir,
        actors_enabled=req.actors_enabled,
        system_prompts=req.system_prompts,
        max_turns=req.max_turns,
        discord_webhook_url=req.discord_webhook_url,
        chat_url="",
    )
    # If a shipped template was requested, materialize its build docs
    # into the project-docs folder right now so the caller doesn't need
    # a second round-trip. Silently skip on missing template so a typo
    # in the UI doesn't block session creation.
    tmpl = (req.template_name or "").strip()
    if tmpl:
        try:
            proj_dir = _project_dir_for(req.name)
            written, _m = _materialize_doc_template(tmpl, req.name, proj_dir)
            if written:
                docs = _project_docs_list(req.name)
                docs_state = {
                    "docs": docs,
                    "current_index": 0,
                    "max_turns_per_doc": 50,
                }
                await db.update_docs_state(session_id, docs_state)
                session = await db.get_session(session_id) or session
        except Exception as e:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                f"template preload '{tmpl}' failed for session {session_id}: {e}"
            )
    return session


@app.get("/sessions")
async def list_sessions() -> list[dict]:
    return await db.list_sessions()


_ESTIMATE_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    "Cache-Control": "no-store",
}


@app.options("/sessions/estimate")
async def estimate_build_preflight() -> JSONResponse:
    return JSONResponse(content={"ok": True}, headers=_ESTIMATE_HEADERS)


class TestDecomposeRequest(BaseModel):
    doc_text: str
    project_context: str = ""


@app.post("/sessions/test-decompose")
async def test_decompose_endpoint(req: TestDecomposeRequest) -> dict:
    """U6 — smoke-test the Haiku-based task decomposer from a curl probe.

    Reads the Anthropic API key from config. Returns the decomposed task
    list string (empty on Haiku/network failure — decomposition is
    best-effort by design).
    """
    from helper_program import config as _config
    from helper_program import llm_client as _llm_client
    cfg = _config.get_config() or {}
    api_key = (cfg.get("anthropic") or {}).get("api_key") or ""
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="No Anthropic API key configured — add one in Settings.",
        )
    task_list = await _llm_client.decompose_document(
        req.doc_text, api_key, project_context=req.project_context or ""
    )
    return {
        "success": bool(task_list),
        "task_list": task_list,
        "task_count": (task_list.count("\n") + 1) if task_list else 0,
    }


@app.post("/sessions/estimate")
async def estimate_build_endpoint(req: EstimateBuildRequest) -> JSONResponse:
    from helper_program import build_estimator
    payload_docs = [d.dict() for d in req.docs]
    result = await build_estimator.estimate_build(
        docs=payload_docs,
        api_key=req.api_key,
        model=req.model,
    )
    return JSONResponse(
        content={"success": True, **result},
        headers=_ESTIMATE_HEADERS,
    )


@app.get("/sessions/{session_id}")
async def get_session(session_id: str) -> dict:
    session = await db.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return session


def _purge_session_files(session: dict) -> dict:
    """Silently remove on-disk artefacts for a session. Returns a small report.

    Removes (if present):
      - ~/.helper-program/sessions/{id}.jsonl       (transcript)
      - ~/.helper-program/checkpoints/{id}/         (checkpoint dir)
      - ~/.helper-program/notes/{id}.txt            (notes file)
      - ~/.helper-program/projects/{slug}/docs/     (uploaded docs)
    Never raises — session delete should succeed even if cleanup partially fails.
    """
    import shutil

    sid = session.get("session_id") or ""
    name = session.get("name") or ""
    removed = {"transcript": False, "checkpoints": False, "notes": False, "docs": False}

    try:
        p = SESSIONS_ROOT / f"{sid}.jsonl"
        if p.is_file():
            p.unlink()
            removed["transcript"] = True
    except Exception:
        pass

    try:
        p = CHECKPOINTS_ROOT / sid
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
            removed["checkpoints"] = True
    except Exception:
        pass

    try:
        p = NOTES_ROOT / f"{sid}.txt"
        if p.is_file():
            p.unlink()
            removed["notes"] = True
    except Exception:
        pass

    try:
        if name:
            p = PROJECTS_ROOT / _project_slug(name) / "docs"
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
                removed["docs"] = True
    except Exception:
        pass

    return removed


@app.delete("/sessions/{session_id}")
async def delete_session(session_id: str) -> dict:
    session = await db.get_session(session_id)
    _assert_session_exists(session)
    try:
        await session_manager.stop_session(session_id)
    except (ValueError, Exception):
        pass
    await db.delete_session(session_id)
    removed = _purge_session_files(session)
    return {"deleted": session_id, "purged": removed}


@app.post("/sessions/bulk/clear-completed")
async def clear_completed_sessions() -> dict:
    """Delete all sessions whose status is stopped / errored / completed.

    Also cleans up on-disk files for each. Returns a list of deleted ids and
    names so the caller can report what happened.
    """
    CLEAR_STATUSES = {
        "stopped", "completed",
        "errored", "cc_failed", "api_error", "no_api_key",
        "turn_timeout", "max_turns_reached",
    }
    sessions = await db.list_sessions()
    to_delete = [s for s in sessions if (s.get("status") or "") in CLEAR_STATUSES]

    deleted: list[dict] = []
    for s in to_delete:
        sid = s.get("session_id")
        if not sid:
            continue
        try:
            await session_manager.stop_session(sid)
        except Exception:
            pass
        try:
            await db.delete_session(sid)
        except Exception:
            continue
        _purge_session_files(s)
        deleted.append({"session_id": sid, "name": s.get("name", ""), "status": s.get("status", "")})

    return {"success": True, "count": len(deleted), "deleted": deleted}


# ---------------------------------------------------------------------------
# REST endpoints — Session lifecycle
# ---------------------------------------------------------------------------

@app.post("/sessions/{session_id}/start")
async def start_session(session_id: str, req: StartSessionRequest | None = None) -> dict:
    _assert_session_exists(await db.get_session(session_id))
    opening_prompt = req.opening_prompt if req else None
    try:
        session = await session_manager.start_session(session_id, opening_prompt=opening_prompt)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    await ws_manager.broadcast(session_id, {"event": "status_change", "status": "running"})
    return session


@app.post("/sessions/{session_id}/pause")
async def pause_session(session_id: str) -> dict:
    try:
        session = await session_manager.pause_session(session_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    await ws_manager.broadcast(session_id, {"event": "status_change", "status": "paused"})
    return session


@app.post("/sessions/{session_id}/resume")
async def resume_session(session_id: str) -> dict:
    """Resume — always works, even when a session is deeply stuck.

    Stuck guard: if the current doc has been marked ``running`` / ``building``
    with no forward progress for >5 minutes, we force-skip it and advance
    ``current_index`` before handing off to ``session_manager.resume_session``.
    One click always unsticks AND continues — never requires manual DB surgery.
    """
    forced_skip: dict | None = None
    try:
        sess_pre = await db.get_session(session_id)
        if sess_pre is not None:
            info_pre = session_manager._active.get(session_id)
            if session_manager._is_current_doc_stuck(sess_pre, info_pre, threshold_seconds=300):
                forced_skip = await session_manager._force_skip_current_doc(
                    session_id, reason="api_resume_stuck_guard"
                )
    except Exception as e:
        # Pre-check is best-effort — never block the resume itself on it.
        import logging as _logging
        _logging.getLogger(__name__).warning(
            f"[{session_id}] pre-resume stuck guard failed: {e}"
        )

    try:
        session = await session_manager.resume_session(session_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    await ws_manager.broadcast(session_id, {"event": "status_change", "status": "running"})
    if forced_skip:
        session = dict(session)
        session["_forced_skip"] = forced_skip
    return session


@app.post("/sessions/{session_id}/stop")
async def stop_session(session_id: str) -> dict:
    try:
        session = await session_manager.stop_session(session_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    await ws_manager.broadcast(session_id, {"event": "status_change", "status": "stopped"})
    return session


@app.post("/sessions/{session_id}/retry")
async def retry_session(session_id: str) -> dict:
    _assert_session_exists(await db.get_session(session_id))
    try:
        session = await session_manager.retry_session(session_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    await ws_manager.broadcast(session_id, {"event": "status_change", "status": "running"})
    return session


@app.get("/sessions/{session_id}/build-certificate")
async def get_build_certificate(session_id: str) -> dict:
    """Return BUILD-CERTIFICATE.md contents from the session's project dir."""
    session = await db.get_session(session_id)
    _assert_session_exists(session)
    project_dir = session.get("project_dir") or ""
    if not project_dir:
        raise HTTPException(status_code=404, detail="Session has no project_dir")
    cert_path = os.path.join(project_dir, "BUILD-CERTIFICATE.md")
    if not os.path.isfile(cert_path):
        raise HTTPException(status_code=404, detail="BUILD-CERTIFICATE.md not found")
    try:
        with open(cert_path, "r", encoding="utf-8") as f:
            markdown = f.read()
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Could not read certificate: {e}")
    return {"markdown": markdown, "path": cert_path}


# ---------------------------------------------------------------------------
# COMPLIANCE 3/4/5 — Improvements endpoints
# ---------------------------------------------------------------------------

class BuildApprovedRequest(BaseModel):
    # Two input styles are accepted:
    #   - approved: [{title, description, priority, effort, ...}]  (full objects)
    #   - approved_indices: [0, 2, 4]  (indexes into the session's .improvements.json)
    # Using both is fine — the endpoint merges them and deduplicates by title.
    approved: list[dict] = Field(default_factory=list)
    approved_indices: list[int] = Field(default_factory=list)
    name: str | None = None  # Optional override for the child session's name


@app.get("/sessions/{session_id}/improvements")
async def get_improvements(session_id: str) -> dict:
    """Return improvements for a completed session (C4).

    Reads the `.improvements.json` sidecar first (structured, stable) and
    falls back to `IMPROVEMENTS.md` for the markdown body.
    """
    session = await db.get_session(session_id)
    _assert_session_exists(session)
    project_dir = session.get("project_dir") or ""
    if not project_dir:
        raise HTTPException(status_code=404, detail="Session has no project_dir")
    expanded = os.path.expanduser(project_dir)
    sidecar = os.path.join(expanded, ".improvements.json")
    md_path = os.path.join(expanded, "IMPROVEMENTS.md")
    if not os.path.isfile(sidecar) and not os.path.isfile(md_path):
        raise HTTPException(
            status_code=404,
            detail="IMPROVEMENTS.md not found — build may not be complete yet.",
        )
    payload: dict = {
        "session_id": session_id,
        "session_name": session.get("name") or "",
        "improvements": [],
        "skipped_docs": [],
        "overall_compliance": 0,
        "markdown": "",
        "path": md_path,
    }
    if os.path.isfile(sidecar):
        try:
            with open(sidecar, "r", encoding="utf-8") as f:
                data = json.load(f)
            payload["improvements"] = data.get("improvements") or []
            payload["skipped_docs"] = data.get("skipped_docs") or []
            payload["overall_compliance"] = int(
                data.get("overall_compliance") or 0
            )
            payload["generated_at"] = data.get("generated_at")
        except Exception as e:
            logger.warning(f"Could not read improvements sidecar: {e}")
    if os.path.isfile(md_path):
        try:
            with open(md_path, "r", encoding="utf-8") as f:
                payload["markdown"] = f.read()
        except OSError as e:
            raise HTTPException(
                status_code=500, detail=f"Could not read IMPROVEMENTS.md: {e}"
            )
    return payload


@app.get("/sessions/{session_id}/compliance")
async def get_compliance(session_id: str) -> dict:
    """Return per-doc compliance scores + overall (C6)."""
    session = await db.get_session(session_id)
    _assert_session_exists(session)
    docs_state = session.get("docs_state") or {}
    if isinstance(docs_state, str):
        try:
            docs_state = json.loads(docs_state)
        except Exception:
            docs_state = {}
    docs = (docs_state or {}).get("docs") or []
    rows: list[dict] = []
    scored: list[int] = []
    for d in docs:
        comp = d.get("compliance") or {}
        if not comp:
            rows.append({
                "filename": d.get("filename") or "",
                "order": d.get("order"),
                "score": None,
                "status": d.get("status") or "",
            })
            continue
        score = int(comp.get("score") or 0)
        scored.append(score)
        rows.append({
            "filename": d.get("filename") or "",
            "order": d.get("order"),
            "score": score,
            "files_ratio": float(comp.get("files_ratio") or 0.0),
            "features_ratio": float(comp.get("features_ratio") or 0.0),
            "missing_required": list(comp.get("missing_required") or []),
            "scope_additions": list(comp.get("scope_additions") or []),
            "notes": comp.get("notes") or "",
            "manual_review": score < 70,
            "status": d.get("status") or "",
        })
    overall = int(round(sum(scored) / len(scored))) if scored else 0
    return {
        "session_id": session_id,
        "session_name": session.get("name") or "",
        "overall": overall,
        "docs_scored": len(scored),
        "docs_total": len(docs),
        "docs": rows,
    }


@app.post("/sessions/{session_id}/improvements/build", status_code=201)
async def build_approved_improvements(
    session_id: str, req: BuildApprovedRequest
) -> dict:
    """Spawn a new Helper Program session with approved improvements as docs (C5).

    Each approved improvement becomes a single-task doc in the child
    session's project folder. The child inherits the parent's
    ``project_dir`` and credentials (API keys live in the global config,
    so they are already shared).
    """
    parent = await db.get_session(session_id)
    _assert_session_exists(parent)
    approved = list(req.approved or [])

    # Resolve approved_indices against the parent's .improvements.json sidecar.
    if req.approved_indices:
        parent_dir = parent.get("project_dir") or ""
        if not parent_dir:
            raise HTTPException(
                status_code=400,
                detail="approved_indices supplied but parent session has no project_dir.",
            )
        sidecar_path = os.path.join(
            os.path.expanduser(parent_dir), ".improvements.json"
        )
        if not os.path.isfile(sidecar_path):
            raise HTTPException(
                status_code=404,
                detail=(
                    "approved_indices supplied but .improvements.json is missing "
                    "from the parent project — run IMPROVEMENTS generation first."
                ),
            )
        try:
            with open(sidecar_path, "r", encoding="utf-8") as f:
                sidecar = json.load(f)
        except Exception as e:
            raise HTTPException(
                status_code=500, detail=f"Could not parse .improvements.json: {e}"
            )
        stored = sidecar.get("improvements") or []
        for idx in req.approved_indices:
            if not isinstance(idx, int) or idx < 0 or idx >= len(stored):
                raise HTTPException(
                    status_code=400,
                    detail=f"approved_indices[{idx}] is out of range (0..{len(stored)-1}).",
                )
            approved.append(stored[idx])

    # Deduplicate by title so approved + approved_indices overlap is safe.
    seen: set[str] = set()
    deduped: list[dict] = []
    for a in approved:
        key = (a.get("title") or "").strip().lower()
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        deduped.append(a)
    approved = deduped

    if not approved:
        raise HTTPException(
            status_code=400,
            detail="No approved improvements supplied — nothing to build.",
        )

    parent_name = parent.get("name") or "(unnamed)"
    child_name = (req.name or "").strip() or (
        f"{parent_name} — Improvements ({len(approved)})"
    )

    # Child session inherits the parent's project_dir verbatim so the new
    # build runs against the same codebase rather than a fresh folder.
    child_project_dir = parent.get("project_dir") or None

    child_id = str(uuid.uuid4())
    child = await db.create_session(
        session_id=child_id,
        name=child_name,
        project_dir=child_project_dir,
        actors_enabled=parent.get("actors_enabled") or ["CLAUDE_ONE", "CLAUDE_CODE"],
        system_prompts=parent.get("system_prompts") or {},
        max_turns=parent.get("max_turns") or 500,
        discord_webhook_url=parent.get("discord_webhook_url") or "",
        chat_url="",
    )

    # Drop one doc per approved improvement into the child's project folder.
    proj_dir = _project_dir_for(child_name)
    for idx, imp in enumerate(approved, 1):
        title = (imp.get("title") or f"Improvement {idx}").strip()
        desc = (imp.get("description") or "").strip()
        why = (imp.get("why") or "").strip()
        priority = (imp.get("priority") or "Medium").strip()
        effort = (imp.get("effort") or "Medium").strip()
        body_lines = [
            f"# {title}",
            "",
            f"**Priority:** {priority} · **Effort:** {effort}",
            "",
            "## What to build",
            "",
            desc or "_See title._",
            "",
        ]
        if why:
            body_lines.extend(["## Why this matters", "", why, ""])
        body_lines.extend([
            "## Success criteria",
            "",
            f"- The improvement described above is implemented end-to-end.",
            f"- Existing behaviour in the parent project ({parent_name}) "
            "is preserved unless this doc explicitly says to change it.",
            "- No scope creep — build only what this doc specifies.",
            "",
        ])
        safe_title = _SAFE_NAME.sub("_", title)[:80].strip("._") or f"improvement_{idx}"
        fname = f"{idx:02d}_{safe_title}.md"
        (proj_dir / fname).write_text("\n".join(body_lines), encoding="utf-8")

    # Rebuild docs_state from the freshly populated folder.
    docs = _project_docs_list(child_name)
    docs_state = {"docs": docs, "current_index": 0, "max_turns_per_doc": 50}
    child = await db.update_docs_state(child_id, docs_state)

    # Kick off the child's build loop right away so the operator doesn't
    # have to click Start on a freshly spawned session. If start fails for
    # any reason (e.g. config missing, already running) we still return the
    # created session — the dashboard's RESUME button will handle it.
    started = False
    start_error = ""
    try:
        child = await session_manager.start_session(child_id, opening_prompt=None)
        started = True
        await ws_manager.broadcast(
            child_id, {"event": "status_change", "status": "running"}
        )
    except Exception as e:
        start_error = str(e)
        logger.warning(
            f"improvements/build auto-start failed for child {child_id}: {e}"
        )

    return {
        "success": True,
        "child_session_id": child_id,
        "child_session_name": child_name,
        "docs_created": len(docs),
        "parent_session_id": session_id,
        "started": started,
        "start_error": start_error,
        "session": child,
    }


@app.get("/sessions/{session_id}/resume-doc")
async def get_resume_doc(session_id: str):
    """Return RESUME.md for the session as a downloadable file.

    Always regenerates from the latest session state so the operator
    gets the current snapshot — even if the session is still running
    and the on-disk RESUME.md (if any) is stale.
    """
    from fastapi.responses import PlainTextResponse
    session = await db.get_session(session_id)
    _assert_session_exists(session)
    text = session_manager._build_resume_doc_text(session)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", session.get("name") or "session")
    filename = f"RESUME-{safe_name}.md"
    return PlainTextResponse(
        content=text,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# REST endpoints — Messages
# ---------------------------------------------------------------------------

@app.post("/sessions/{session_id}/inject")
async def inject_message(session_id: str, req: InjectMessageRequest) -> dict:
    session = await db.get_session(session_id)
    _assert_session_exists(session)
    turn = await db.increment_turn(session_id)
    msg = await db.save_message(
        session_id=session_id,
        turn=turn,
        actor=req.actor,
        content=req.content,
    )
    await ws_manager.broadcast(session_id, {"event": "new_message", "message": msg})
    return msg


@app.post("/sessions/{session_id}/human-reply")
async def human_reply(session_id: str, req: HumanReplyRequest) -> dict:
    session = await db.get_session(session_id)
    _assert_session_exists(session)
    try:
        msg = await session_manager.submit_human_reply(session_id, req.content)
    except ValueError:
        # Session not active — just save the message
        msg = await db.save_message(
            session_id=session_id,
            turn=session["current_turn"],
            actor="HUMAN",
            content=req.content,
        )
        await ws_manager.broadcast(session_id, {"event": "new_message", "message": msg})
    return msg


# ---------------------------------------------------------------------------
# REST endpoints — Configuration
# ---------------------------------------------------------------------------

@app.patch("/sessions/{session_id}/prompts")
async def update_prompts(session_id: str, req: UpdatePromptsRequest) -> dict:
    session = await db.get_session(session_id)
    _assert_session_exists(session)
    updated = await db.update_session_prompts(session_id, req.system_prompts)
    await ws_manager.broadcast(session_id, {"event": "prompts_updated", "prompts": req.system_prompts})
    return updated


@app.post("/sessions/{session_id}/extend-turns")
async def extend_turns(session_id: str, req: ExtendTurnsRequest) -> dict:
    session = await db.get_session(session_id)
    _assert_session_exists(session)
    updated = await db.extend_turns(session_id, req.additional_turns)
    await ws_manager.broadcast(
        session_id,
        {"event": "turns_extended", "max_turns": updated["max_turns"]},
    )
    return updated


# ---------------------------------------------------------------------------
# REST endpoints — Watcher
# ---------------------------------------------------------------------------

@app.get("/watcher/log")
async def get_watcher_log(session_id: str | None = None, limit: int = 50) -> list[dict]:
    return await db.get_watcher_log(session_id=session_id, limit=limit)


@app.post("/sessions/{session_id}/watcher-check")
async def trigger_watcher_check(session_id: str) -> dict:
    session = await db.get_session(session_id)
    _assert_session_exists(session)
    try:
        result = await session_manager.run_watcher_check_now(session_id)
        return {"success": True, "result": result}
    except Exception as e:
        return {"success": False, "error": str(e)}


# ---------------------------------------------------------------------------
# REST endpoints — Prompt Builder
# ---------------------------------------------------------------------------

@app.post("/prompt-builder/generate")
async def generate_opening_prompt(req: GeneratePromptRequest) -> dict:
    from helper_program import prompt_builder
    try:
        result = await prompt_builder.generate_prompt(
            project_description=req.project_description,
            tech_stack=req.tech_stack,
            success_criteria=req.success_criteria,
            constraints=req.constraints,
        )
        return {"success": True, **(result or {})}
    except Exception as e:
        return {"success": False, "error": str(e)}


# ---------------------------------------------------------------------------
# REST endpoints — Config
# ---------------------------------------------------------------------------

def _mask_secret(value: str, prefix_len: int = 6, suffix_len: int = 4, bullets: int = 20) -> str:
    """Return a masked display string. Empty/short values return ''."""
    s = (value or "").strip()
    if not s:
        return ""
    if len(s) <= prefix_len + suffix_len:
        # Don't leak the entire key when it's short — bullets only.
        return "\u2022" * max(bullets, len(s))
    return f"{s[:prefix_len]}{'\u2022' * bullets}{s[-suffix_len:]}"


@app.get("/config")
async def get_config_endpoint() -> dict:
    from helper_program import config as _config
    cfg = _config.get_config() or {}
    discord = cfg.get("discord") or {}
    anth = cfg.get("anthropic") or {}
    groq = cfg.get("groq") or {}
    token = discord.get("bot_token", "") or ""
    anth_key = anth.get("api_key", "") or ""
    groq_key = groq.get("api_key", "") or ""
    return {
        "discord_bot_token_set": bool(token),
        "discord_bot_token_masked": _mask_secret(token, prefix_len=4, suffix_len=4, bullets=16),
        "discord_channel_id": discord.get("channel_id", "") or "",
        "anthropic_api_key_set": bool(anth_key),
        "anthropic_api_key_masked": _mask_secret(anth_key, prefix_len=7, suffix_len=4, bullets=20),
        "model": anth.get("model") or _config.DEFAULT_ANTHROPIC_MODEL,
        "fast_mode": bool(anth.get("fast_mode", False)),
        "groq_api_key_set": bool(groq_key),
        "groq_api_key_masked": _mask_secret(groq_key, prefix_len=4, suffix_len=4, bullets=20),
        "groq_model": groq.get("model") or _config.DEFAULT_GROQ_MODEL,
        "advanced": cfg.get("advanced") or dict(_config.ADVANCED_DEFAULTS),
        "advanced_defaults": dict(_config.ADVANCED_DEFAULTS),
        # Back-compat aliases for any older dashboard code still in cache.
        "api_key_set": bool(anth_key),
    }


@app.patch("/config")
async def patch_config(req: ConfigPatchRequest) -> dict:
    from helper_program import config as _config
    discord_updates: dict = {}
    if req.clear_discord_bot_token:
        discord_updates["bot_token"] = ""
    elif req.discord_bot_token is not None and req.discord_bot_token != "":
        discord_updates["bot_token"] = req.discord_bot_token
    if req.discord_channel_id is not None:
        discord_updates["channel_id"] = req.discord_channel_id

    anth_updates: dict = {}
    if req.clear_anthropic_api_key:
        anth_updates["api_key"] = ""
    elif req.anthropic_api_key is not None and req.anthropic_api_key != "":
        anth_updates["api_key"] = req.anthropic_api_key
    if req.model is not None:
        anth_updates["model"] = req.model or _config.DEFAULT_ANTHROPIC_MODEL
    if req.fast_mode is not None:
        anth_updates["fast_mode"] = bool(req.fast_mode)

    groq_updates: dict = {}
    if req.clear_groq_api_key:
        groq_updates["api_key"] = ""
    elif req.groq_api_key is not None and req.groq_api_key != "":
        groq_updates["api_key"] = req.groq_api_key
    if req.groq_model is not None:
        groq_updates["model"] = req.groq_model or _config.DEFAULT_GROQ_MODEL

    payload: dict = {}
    if discord_updates:
        payload["discord"] = discord_updates
    if anth_updates:
        payload["anthropic"] = anth_updates
    if groq_updates:
        payload["groq"] = groq_updates
    if isinstance(req.advanced, dict) and req.advanced:
        # Filter to known keys so a typo can't pollute the file.
        adv = {k: v for k, v in req.advanced.items() if k in _config.ADVANCED_DEFAULTS}
        if adv:
            payload["advanced"] = adv
    if not payload:
        return {"success": True, "updated": False}

    merged = _config.save_config(payload)
    merged_discord = merged.get("discord") or {}
    merged_anth = merged.get("anthropic") or {}
    merged_groq = merged.get("groq") or {}
    anth_key = merged_anth.get("api_key", "") or ""
    groq_key = merged_groq.get("api_key", "") or ""
    bot_token = merged_discord.get("bot_token", "") or ""
    return {
        "success": True,
        "updated": True,
        "discord_bot_token_set": bool(bot_token),
        "discord_bot_token_masked": _mask_secret(bot_token, prefix_len=4, suffix_len=4, bullets=16),
        "discord_channel_id": merged_discord.get("channel_id", "") or "",
        "anthropic_api_key_set": bool(anth_key),
        "anthropic_api_key_masked": _mask_secret(anth_key, prefix_len=7, suffix_len=4, bullets=20),
        "model": merged_anth.get("model") or _config.DEFAULT_ANTHROPIC_MODEL,
        "fast_mode": bool(merged_anth.get("fast_mode", False)),
        "groq_api_key_set": bool(groq_key),
        "groq_api_key_masked": _mask_secret(groq_key, prefix_len=4, suffix_len=4, bullets=20),
        "groq_model": merged_groq.get("model") or _config.DEFAULT_GROQ_MODEL,
        "advanced": merged.get("advanced") or dict(_config.ADVANCED_DEFAULTS),
    }


@app.post("/config/test-ping")
async def test_ping(req: TestPingRequest | None = None) -> dict:
    from helper_program import config as _config
    from helper_program.discord_notifier import send_human_ping

    cfg = _config.get_config() or {}
    discord = cfg.get("discord") or {}
    token = (req.bot_token if req and req.bot_token else None) or discord.get("bot_token", "") or ""
    channel = (req.channel_id if req and req.channel_id else None) or discord.get("channel_id", "") or ""

    if not token or not channel:
        missing = []
        if not token: missing.append("bot_token")
        if not channel: missing.append("channel_id")
        return {
            "success": False,
            "error": f"Missing {' and '.join(missing)}. Save credentials first or include them in the request.",
        }

    ok = await send_human_ping(
        session_name="Payments Integration",
        actor_name="HELPER",
        question_text=(
            "[TO:HUMAN] Need STRIPE_SECRET_KEY to proceed — builder cannot "
            "initialize payment client without it. Please paste your Stripe "
            "secret key in the dashboard so the build can continue."
        ),
        bot_token=token,
        channel_id=channel,
    )
    return {"success": bool(ok)}


@app.post("/config/test-api-key")
async def test_api_key(req: TestApiKeyRequest | None = None) -> dict:
    from helper_program import config as _config
    from helper_program.llm_client import test_api_key as _test

    cfg = _config.get_config() or {}
    anth = cfg.get("anthropic") or {}
    api_key = (req.api_key if req and req.api_key else None) or anth.get("api_key", "") or ""
    model = (req.model if req and req.model else None) or anth.get("model", "") or _config.DEFAULT_ANTHROPIC_MODEL
    if not api_key:
        return {"success": False, "error": "No API key provided. Paste one or save it first."}
    ok, msg = await _test(api_key, model)
    return {"success": ok, "message": msg}


@app.post("/config/test-groq")
async def test_groq_key(req: TestApiKeyRequest | None = None) -> dict:
    from helper_program import config as _config
    from helper_program.groq_manager import test_api_key as _test

    cfg = _config.get_config() or {}
    groq = cfg.get("groq") or {}
    api_key = (req.api_key if req and req.api_key else None) or groq.get("api_key", "") or ""
    model = (req.model if req and req.model else None) or groq.get("model", "") or _config.DEFAULT_GROQ_MODEL
    if not api_key:
        return {"success": False, "error": "No Groq API key provided. Paste one or save it first."}
    ok, msg = await _test(api_key, model)
    return {"success": ok, "message": msg}


class ValidateKeyRequest(BaseModel):
    provider: str  # "anthropic" | "groq"
    key: str | None = None
    model: str | None = None


@app.post("/validate-key")
async def validate_key(req: ValidateKeyRequest) -> dict:
    """Unified key-validation endpoint for the onboarding + Settings UI.

    Tries the given key against the provider's API with a minimal call.
    Returns {valid, message, model_accessible}. Never logs or stores the key.
    """
    from helper_program import config as _config

    provider = (req.provider or "").strip().lower()
    key = (req.key or "").strip()
    if not key:
        return {"valid": False, "message": "No key provided.", "model_accessible": ""}

    if provider == "anthropic":
        from helper_program.llm_client import test_api_key as _test
        model = (req.model or "").strip() or _config.DEFAULT_ANTHROPIC_MODEL
        try:
            ok, msg = await _test(key, model)
        except Exception as e:
            return {"valid": False, "message": f"Anthropic check failed: {e}", "model_accessible": ""}
        return {
            "valid": bool(ok),
            "message": (f"Valid — {model} accessible" if ok else (msg or "Invalid — check your key")),
            "model_accessible": model if ok else "",
        }

    if provider == "groq":
        from helper_program.groq_manager import test_api_key as _test
        model = (req.model or "").strip() or _config.DEFAULT_GROQ_MODEL
        try:
            ok, msg = await _test(key, model)
        except Exception as e:
            return {"valid": False, "message": f"Groq check failed: {e}", "model_accessible": ""}
        return {
            "valid": bool(ok),
            "message": (f"Valid — {model} accessible" if ok else (msg or "Invalid — check your key")),
            "model_accessible": model if ok else "",
        }

    return {
        "valid": False,
        "message": f"Unknown provider '{provider}'. Use 'anthropic' or 'groq'.",
        "model_accessible": "",
    }


# ---------------------------------------------------------------------------
# REST endpoints — Build documents
# ---------------------------------------------------------------------------

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_SLUG = re.compile(r"[^a-z0-9]+")


def _safe_filename(name: str) -> str:
    base = os.path.basename(name or "")
    cleaned = _SAFE_NAME.sub("_", base).strip("._") or "doc"
    return cleaned[:160]


def _project_slug(name: str) -> str:
    """Folder-safe slug derived from a session/project name. Stable across runs."""
    s = (name or "").lower().strip()
    s = _SLUG.sub("-", s).strip("-")
    return s[:80] or "untitled"


def _project_dir_for(name: str) -> Path:
    """The persistent per-project docs directory for `name`."""
    p = PROJECTS_ROOT / _project_slug(name) / "docs"
    p.mkdir(parents=True, exist_ok=True)
    return p


@app.post("/sessions/{session_id}/docs", status_code=201)
async def upload_docs(session_id: str, files: list[UploadFile] = File(...)) -> dict:
    """Save uploaded build documents under the project folder and rebuild docs_state.

    Per-project (not per-session): stored at
    ~/.helper-program/projects/{slug}/docs/  where {slug} is derived from the
    session name. Docs persist across sessions with the same name and can be
    reused. The docs_state on the session points at these absolute paths.
    """
    session = await db.get_session(session_id)
    _assert_session_exists(session)

    proj_dir = _project_dir_for(session.get("name", ""))

    accepted = {".md", ".txt", ".pdf"}

    # Enforce the 50-doc ceiling, counting any docs already in the project folder.
    existing_names = {p.name for p in proj_dir.iterdir() if p.is_file()} if proj_dir.is_dir() else set()
    incoming_names = {_safe_filename(f.filename or "") for f in files}
    projected = len(existing_names | incoming_names)
    if projected > MAX_DOCS_PER_SESSION:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Too many documents — limit is {MAX_DOCS_PER_SESSION} per session. "
                f"This upload would bring the total to {projected}."
            ),
        )

    saved: list[dict] = []
    for f in sorted(files, key=lambda x: (x.filename or "").lower()):
        fname = _safe_filename(f.filename or "")
        ext = os.path.splitext(fname)[1].lower()
        if ext not in accepted:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported file type {ext or '(none)'} — only .md, .txt, .pdf are accepted.",
            )
        target = proj_dir / fname
        # If a file with this exact name already lives in the project, just
        # overwrite it (re-uploads count as updates, not duplicates).
        contents = await f.read()
        target.write_bytes(contents)
        saved.append({"filename": target.name, "path": str(target)})

    # docs_state mirrors the full project folder (sorted), not just this batch,
    # so re-uploads / additions accumulate naturally.
    docs = _project_docs_list(session.get("name", ""))
    docs_state = {"docs": docs, "current_index": 0, "max_turns_per_doc": 50}
    updated = await db.update_docs_state(session_id, docs_state)
    return {"success": True, "uploaded": [s["filename"] for s in saved], "docs": docs, "session": updated}


def _project_docs_list(name: str) -> list[dict]:
    """List build docs in a project's folder, sorted by filename."""
    proj_dir = PROJECTS_ROOT / _project_slug(name) / "docs"
    if not proj_dir.is_dir():
        return []
    files = sorted(
        [p for p in proj_dir.iterdir() if p.is_file() and p.suffix.lower() in {".md", ".txt", ".pdf"}],
        key=lambda p: p.name.lower(),
    )
    return [
        {
            "order": i + 1,
            "filename": p.name,
            "path": str(p),
            "status": "pending",
            "setup_questions": [],
            "setup_answers": {},
            "intro": "",
        }
        for i, p in enumerate(files)
    ]


@app.get("/sessions/{session_id}/docs")
async def list_docs(session_id: str) -> dict:
    session = await db.get_session(session_id)
    _assert_session_exists(session)
    return session.get("docs_state") or {"docs": [], "current_index": 0}


@app.delete("/sessions/{session_id}/docs/{filename}")
async def delete_doc(session_id: str, filename: str) -> dict:
    """Remove a single doc from the project folder and refresh docs_state."""
    session = await db.get_session(session_id)
    _assert_session_exists(session)
    safe = _safe_filename(filename)
    proj_dir = PROJECTS_ROOT / _project_slug(session.get("name", "")) / "docs"
    target = proj_dir / safe
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"No such doc: {safe}")
    try:
        target.unlink()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to remove: {e}")
    docs = _project_docs_list(session.get("name", ""))
    docs_state = {"docs": docs, "current_index": 0, "max_turns_per_doc": 50}
    updated = await db.update_docs_state(session_id, docs_state)
    return {"success": True, "removed": safe, "docs": docs, "session": updated}


# ---------------------------------------------------------------------------
# REST endpoints — Projects (persistent doc folders, decoupled from sessions)
# ---------------------------------------------------------------------------

@app.get("/projects")
async def list_projects() -> list[dict]:
    """Return a list of project folders with their doc counts and filenames."""
    if not PROJECTS_ROOT.is_dir():
        return []
    out: list[dict] = []
    for slug_dir in sorted(PROJECTS_ROOT.iterdir(), key=lambda p: p.name.lower()):
        if not slug_dir.is_dir():
            continue
        # Respect the sidebar hide-marker dropped by DELETE /projects/{slug}/recent.
        if (slug_dir / ".hp-hidden").exists():
            continue
        docs_dir = slug_dir / "docs"
        if not docs_dir.is_dir():
            continue
        files = sorted(
            [p.name for p in docs_dir.iterdir()
             if p.is_file() and p.suffix.lower() in {".md", ".txt", ".pdf"}],
            key=str.lower,
        )
        if not files:
            # Skip empty project folders so the sidebar isn't cluttered with
            # one-off projects whose docs were all deleted.
            continue
        out.append({
            "slug": slug_dir.name,
            "doc_count": len(files),
            "docs": files,
        })
    return out


@app.delete("/projects/{slug}/recent")
async def hide_project_from_recent(slug: str) -> dict:
    """Hide a project from the 'Recent Projects' sidebar list.

    Drops a `.hp-hidden` marker inside the slug dir so `list_projects` skips
    it. NEVER deletes the docs folder or any files — this is a sidebar-only
    dismiss, fully reversible by removing the marker file.
    """
    # Slug hygiene — reject traversal. Slugs in PROJECTS_ROOT are directory
    # names only; anything with a separator or "." prefix is rejected.
    if not slug or "/" in slug or "\\" in slug or slug.startswith(".") or slug in {"..", "."}:
        raise HTTPException(status_code=400, detail="Invalid project slug.")
    slug_dir = PROJECTS_ROOT / slug
    if not slug_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"Project '{slug}' not found.")
    try:
        (slug_dir / ".hp-hidden").touch(exist_ok=True)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Failed to hide project: {e}") from e
    return {"ok": True, "slug": slug, "hidden": True}


@app.post("/projects/{slug}/load-into/{session_id}")
async def load_project_into_session(slug: str, session_id: str) -> dict:
    """Copy a project's existing docs into the named session's docs_state.

    Used by the "My Projects" sidebar to reuse a project's docs in a brand new
    session. We don't move files — the session points at the same project
    folder so further uploads to that session continue to land there.
    """
    session = await db.get_session(session_id)
    _assert_session_exists(session)
    proj_dir = PROJECTS_ROOT / slug / "docs"
    if not proj_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"No such project: {slug}")
    files = sorted(
        [p for p in proj_dir.iterdir() if p.is_file() and p.suffix.lower() in {".md", ".txt", ".pdf"}],
        key=lambda p: p.name.lower(),
    )
    docs = [
        {
            "order": i + 1,
            "filename": p.name,
            "path": str(p),
            "status": "pending",
            "setup_questions": [],
            "setup_answers": {},
            "intro": "",
        }
        for i, p in enumerate(files)
    ]
    docs_state = {"docs": docs, "current_index": 0, "max_turns_per_doc": 50}
    updated = await db.update_docs_state(session_id, docs_state)
    return {"success": True, "docs": docs, "session": updated}


@app.post("/sessions/{session_id}/setup-answers")
async def submit_setup_answers(session_id: str, req: SetupAnswersRequest) -> dict:
    session = await db.get_session(session_id)
    _assert_session_exists(session)
    try:
        msg = await session_manager.submit_setup_answers(session_id, req.answers)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"success": True, "message": msg}


# ---------------------------------------------------------------------------
# REST endpoints — Checkpoints (Upgrade 6)
# ---------------------------------------------------------------------------

@app.get("/sessions/{session_id}/checkpoints")
async def list_session_checkpoints(session_id: str) -> dict:
    session = await db.get_session(session_id)
    _assert_session_exists(session)
    cps = session_manager.list_checkpoints(session_id)
    # Strip the on-disk path before returning to the client.
    return {"checkpoints": [{"turn": c["turn"], "mtime": c["mtime"]} for c in cps]}


@app.post("/sessions/{session_id}/resume-from-checkpoint")
async def resume_session_from_checkpoint(session_id: str, req: ResumeCheckpointRequest) -> dict:
    _assert_session_exists(await db.get_session(session_id))
    try:
        session = await session_manager.resume_from_checkpoint(session_id, req.turn)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    await ws_manager.broadcast(session_id, {
        "event": "checkpoint_restored",
        "turn": req.turn,
    })
    await ws_manager.broadcast(session_id, {"event": "status_change", "status": "running"})
    return session


# ---------------------------------------------------------------------------
# REST endpoints — Bulk pause / resume (Upgrade 13)
# ---------------------------------------------------------------------------

@app.post("/sessions/pause-all")
async def pause_all_sessions() -> dict:
    """Pause every active session that is currently running."""
    paused: list[str] = []
    for sid, status in list(session_manager.list_active_sessions().items()):
        if status == "running":
            try:
                await session_manager.pause_session(sid)
                paused.append(sid)
            except Exception:
                continue
    return {"success": True, "paused": paused, "count": len(paused)}


@app.post("/sessions/resume-all")
async def resume_all_sessions() -> dict:
    """Resume every active session that is currently paused."""
    resumed: list[str] = []
    for sid, status in list(session_manager.list_active_sessions().items()):
        if status == "paused":
            try:
                await session_manager.resume_session(sid)
                resumed.append(sid)
            except Exception:
                continue
    return {"success": True, "resumed": resumed, "count": len(resumed)}


# ---------------------------------------------------------------------------
# REST endpoints — Session Notes (Upgrade 12)
# ---------------------------------------------------------------------------

NOTES_ROOT = Path(os.path.expanduser("~/.helper-program/notes"))


def _notes_path(session_id: str) -> Path:
    NOTES_ROOT.mkdir(parents=True, exist_ok=True)
    return NOTES_ROOT / f"{session_id}.txt"


@app.get("/sessions/{session_id}/notes")
async def get_session_notes(session_id: str) -> dict:
    _assert_session_exists(await db.get_session(session_id))
    path = _notes_path(session_id)
    content = ""
    if path.is_file():
        try:
            content = path.read_text(encoding="utf-8")
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to read notes: {e}")
    return {"content": content, "path": str(path)}


@app.put("/sessions/{session_id}/notes")
async def put_session_notes(session_id: str, req: NotesRequest) -> dict:
    _assert_session_exists(await db.get_session(session_id))
    path = _notes_path(session_id)
    try:
        path.write_text(req.content or "", encoding="utf-8")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to write notes: {e}")
    return {"success": True, "bytes": len(req.content or ""), "path": str(path)}


# ---------------------------------------------------------------------------
# REST endpoints — Project Templates (Upgrade 11)
# ---------------------------------------------------------------------------

TEMPLATES_ROOT = Path(os.path.expanduser("~/.helper-program/templates"))
# Shipped doc-template library — curated starting documents for common
# project types (FastAPI, React+TS, CLI, Chrome Extension, fullstack,
# voice assistant). Each subfolder contains a manifest.json + numbered
# .md build docs. Picked up by GET /templates and /templates/{slug}/
# load-into.
DOC_TEMPLATES_ROOT = TEMPLATES_ROOT / "docs"


def _templates_dir() -> Path:
    TEMPLATES_ROOT.mkdir(parents=True, exist_ok=True)
    return TEMPLATES_ROOT


def _template_slug(name: str) -> str:
    s = (name or "").lower().strip()
    s = _SLUG.sub("-", s).strip("-")
    return s[:80] or "template"


def _list_shipped_doc_templates() -> list[dict]:
    """Return metadata for each shipped doc-template folder under
    ``~/.helper-program/templates/docs/``. Each folder must contain a
    ``manifest.json`` with name/description/etc. and at least one .md file."""
    import json as _json
    out: list[dict] = []
    if not DOC_TEMPLATES_ROOT.is_dir():
        return out
    for sub in sorted(DOC_TEMPLATES_ROOT.iterdir(), key=lambda p: p.name.lower()):
        if not sub.is_dir():
            continue
        manifest_path = sub / "manifest.json"
        if not manifest_path.is_file():
            continue
        try:
            meta = _json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
        md_files = sorted(
            [p for p in sub.iterdir() if p.is_file() and p.suffix.lower() == ".md"],
            key=lambda p: p.name.lower(),
        )
        out.append({
            "slug": sub.name,
            "name": meta.get("name") or sub.name,
            "description": meta.get("description", ""),
            "doc_count": len(md_files),
            "estimated_time": meta.get("estimated_time", ""),
            "estimated_cost": meta.get("estimated_cost", ""),
            "stack": meta.get("stack", ""),
            "kind": "builtin",
        })
    return out


DEMO_DOCS_ROOT = TEMPLATES_ROOT / "demo"


@app.get("/demo-docs")
async def get_demo_docs() -> dict:
    """Return the pre-built demo build documents.

    Used by the "Try Demo Build" card in the wizard — a first-time-user
    experience that drives Helper Program end-to-end with a tiny FastAPI
    "Hello World" build (3 docs, ~15 turns, ~$0.15, ~5 minutes). The files
    live at ``~/.helper-program/templates/demo/``.
    """
    if not DEMO_DOCS_ROOT.is_dir():
        return {
            "available": False,
            "reason": f"Demo docs directory not found: {DEMO_DOCS_ROOT}",
            "docs": [],
        }
    docs: list[dict] = []
    for p in sorted(DEMO_DOCS_ROOT.iterdir(), key=lambda p: p.name.lower()):
        if not (p.is_file() and p.suffix.lower() == ".md"):
            continue
        try:
            docs.append({
                "filename": p.name,
                "text": p.read_text(encoding="utf-8"),
            })
        except Exception:
            continue
    return {
        "available": bool(docs),
        "name": "Demo Build",
        "description": "Minimal FastAPI 'Hello World' build — perfect for first-time users.",
        "stack": "Python · FastAPI",
        "estimated_time": "~5 min",
        "estimated_cost": "~$0.15",
        "estimated_turns": 15,
        "docs": docs,
    }


@app.get("/templates")
async def list_templates() -> list[dict]:
    """Return saved + shipped templates with metadata (no full doc content).

    Shipped doc templates (under ``~/.helper-program/templates/docs/``)
    are listed first (``kind=builtin``), followed by user-saved session
    snapshots (``kind=user``). UIs can filter / group by the ``kind`` field.
    """
    import json as _json
    out: list[dict] = _list_shipped_doc_templates()
    d = _templates_dir()
    builtin_slugs = {t["slug"] for t in out}
    for f in sorted(d.iterdir(), key=lambda p: p.name.lower()):
        if not (f.is_file() and f.suffix.lower() == ".json"):
            continue
        try:
            data = _json.loads(f.read_text(encoding="utf-8"))
            slug = f.stem
            # Builtin slugs win on conflict so users can't accidentally
            # shadow shipped templates with a same-named JSON snapshot.
            if slug in builtin_slugs:
                slug = f"user-{slug}"
            out.append({
                "slug": slug,
                "name": data.get("name") or f.stem,
                "description": data.get("description", ""),
                "doc_count": len(data.get("docs") or []),
                "saved_at": data.get("saved_at", ""),
                "actors_enabled": data.get("actors_enabled") or [],
                "kind": "user",
            })
        except Exception:
            continue
    return out


@app.get("/templates/{slug}/docs")
async def get_template_docs(slug: str) -> dict:
    """Return the full contents of a shipped doc-template.

    Returned shape::

        {"slug": "...", "name": "...", "docs": [{"filename": "...",
         "text": "..."}, ...]}

    404 when ``slug`` isn't a shipped doc-template. (User JSON snapshots
    embed their content directly in the JSON and are fetched via the
    existing ``save_session_as_template`` / load-into endpoints.)
    """
    import json as _json
    sub = DOC_TEMPLATES_ROOT / slug
    manifest_path = sub / "manifest.json"
    if not (sub.is_dir() and manifest_path.is_file()):
        raise HTTPException(
            status_code=404, detail=f"No such shipped template: {slug}",
        )
    try:
        meta = _json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        meta = {}
    docs: list[dict] = []
    for p in sorted(sub.iterdir(), key=lambda p: p.name.lower()):
        if not (p.is_file() and p.suffix.lower() == ".md"):
            continue
        try:
            docs.append({
                "filename": p.name,
                "text": p.read_text(encoding="utf-8"),
            })
        except Exception:
            continue
    return {
        "slug": slug,
        "name": meta.get("name") or slug,
        "description": meta.get("description", ""),
        "stack": meta.get("stack", ""),
        "estimated_time": meta.get("estimated_time", ""),
        "estimated_cost": meta.get("estimated_cost", ""),
        "docs": docs,
    }


@app.post("/sessions/{session_id}/save-as-template")
async def save_session_as_template(session_id: str, req: SaveTemplateRequest) -> dict:
    """Snapshot a session's project docs + system prompts into a reusable template."""
    import json as _json
    from datetime import datetime as _dt, timezone as _tz

    session = await db.get_session(session_id)
    _assert_session_exists(session)
    slug = _template_slug(req.template_name)
    docs_state = session.get("docs_state") or {}
    docs = docs_state.get("docs") or []
    doc_payload: list[dict] = []
    for d_meta in docs:
        path = d_meta.get("path", "")
        text = ""
        if path and os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except Exception:
                text = ""
        doc_payload.append({
            "filename": d_meta.get("filename", ""),
            "order": d_meta.get("order", 0),
            "text": text,
        })
    payload = {
        "name": req.template_name,
        "description": req.description,
        "saved_at": _dt.now(_tz.utc).isoformat(),
        "actors_enabled": session.get("actors_enabled") or [],
        "system_prompts": session.get("system_prompts") or {},
        "max_turns": session.get("max_turns", 500),
        "docs": doc_payload,
    }
    target = _templates_dir() / f"{slug}.json"
    target.write_text(_json.dumps(payload, indent=2), encoding="utf-8")
    return {"success": True, "slug": slug, "path": str(target), "doc_count": len(doc_payload)}


def _materialize_doc_template(
    slug: str, project_name: str, proj_dir: Path,
) -> tuple[list[str], dict]:
    """Copy a shipped doc-template folder into ``proj_dir`` with
    ``{PROJECT_NAME}`` substitution. Returns (written_filenames, manifest)."""
    import json as _json

    sub = DOC_TEMPLATES_ROOT / slug
    manifest_path = sub / "manifest.json"
    if not (sub.is_dir() and manifest_path.is_file()):
        return [], {}
    try:
        manifest = _json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        manifest = {}
    written: list[str] = []
    proj_dir.mkdir(parents=True, exist_ok=True)
    for p in sorted(sub.iterdir(), key=lambda p: p.name.lower()):
        if not (p.is_file() and p.suffix.lower() == ".md"):
            continue
        fname = _safe_filename(p.name)
        try:
            raw = p.read_text(encoding="utf-8")
        except Exception:
            continue
        rendered = raw.replace("{PROJECT_NAME}", project_name or "")
        (proj_dir / fname).write_text(rendered, encoding="utf-8")
        written.append(fname)
    return written, manifest


@app.post("/templates/{slug}/load-into/{session_id}")
async def load_template_into_session(slug: str, session_id: str) -> dict:
    """Materialize a template's docs into the named session's project folder.

    Handles BOTH shipped doc-templates (subfolder under
    ``~/.helper-program/templates/docs/<slug>/``) and user-saved JSON
    snapshots (``<slug>.json``). Shipped templates are matched first;
    JSON snapshots win on a slug that matches neither. Shipped templates
    apply ``{PROJECT_NAME}`` substitution using the session name.
    """
    import json as _json

    session = await db.get_session(session_id)
    _assert_session_exists(session)
    proj_dir = _project_dir_for(session.get("name", ""))

    # Shipped doc-template path.
    shipped_dir = DOC_TEMPLATES_ROOT / slug
    if shipped_dir.is_dir() and (shipped_dir / "manifest.json").is_file():
        written, _manifest = _materialize_doc_template(
            slug, session.get("name", ""), proj_dir,
        )
        docs = _project_docs_list(session.get("name", ""))
        docs_state = {"docs": docs, "current_index": 0, "max_turns_per_doc": 50}
        updated = await db.update_docs_state(session_id, docs_state)
        return {
            "success": True, "kind": "builtin",
            "written": written, "docs": docs, "session": updated,
        }

    # User-saved JSON snapshot path.
    src = _templates_dir() / f"{slug}.json"
    if not src.is_file():
        raise HTTPException(status_code=404, detail=f"No such template: {slug}")
    try:
        data = _json.loads(src.read_text(encoding="utf-8"))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read template: {e}")

    written: list[str] = []
    for d in data.get("docs") or []:
        fname = _safe_filename(d.get("filename", "doc.md"))
        text = d.get("text", "") or ""
        (proj_dir / fname).write_text(text, encoding="utf-8")
        written.append(fname)

    docs = _project_docs_list(session.get("name", ""))
    docs_state = {"docs": docs, "current_index": 0, "max_turns_per_doc": 50}
    updated = await db.update_docs_state(session_id, docs_state)

    # Apply system prompts/actors if present.
    sys_prompts = data.get("system_prompts") or {}
    if sys_prompts:
        await db.update_session_prompts(session_id, sys_prompts)

    return {
        "success": True, "kind": "user",
        "written": written, "docs": docs, "session": updated,
    }


@app.post("/sessions/{session_id}/score-docs")
async def score_docs(session_id: str) -> dict:
    """IMP 4 — Haiku-score each uploaded build doc on clarity, completeness,
    and risk. Runs BEFORE Initialize so the operator can spot bad docs
    that would cause hangs/failures once the overnight build starts.

    Scores are also persisted onto ``docs_state.docs[*].quality_score``.
    Response shape::

        {
            "session_id": "...",
            "overall": 7.4,
            "below_threshold_count": 1,
            "threshold": 6,
            "docs": [
                {"filename": "04-auth.md", "overall": 5, "clarity": 6,
                 "completeness": 3, "risk": 8, "issues": [...],
                 "suggestions": [...]},
                ...
            ]
        }
    """
    from helper_program import config as _config
    from helper_program import llm_client as _llm

    session = await db.get_session(session_id)
    _assert_session_exists(session)

    cfg = _config.get_config() or {}
    api_key = ((cfg.get("anthropic") or {}).get("api_key") or "").strip()
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="Anthropic API key not configured — required for doc quality scoring.",
        )

    docs_state = session.get("docs_state") or {}
    docs = docs_state.get("docs") or []
    if not docs:
        return {
            "session_id": session_id,
            "overall": 0,
            "below_threshold_count": 0,
            "threshold": 6,
            "docs": [],
        }

    scored: list[dict] = []
    for d in docs:
        path = d.get("path", "")
        text = ""
        if path and os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except Exception:
                text = ""
        if not text.strip():
            score = {
                "clarity": 0, "completeness": 0, "risk": 0, "overall": 0,
                "issues": ["Could not read document contents."],
                "suggestions": ["Re-upload the document or check the file path."],
            }
        else:
            score = await _llm.score_doc_quality(text, api_key)
        d["quality_score"] = score
        scored.append({
            "filename": d.get("filename", ""),
            "order": d.get("order", 0),
            "clarity": score.get("clarity", 0),
            "completeness": score.get("completeness", 0),
            "risk": score.get("risk", 0),
            "overall": score.get("overall", 0),
            "issues": score.get("issues") or [],
            "suggestions": score.get("suggestions") or [],
        })

    # Persist scores back to docs_state so the dashboard can re-render
    # without re-spending Haiku budget.
    docs_state["docs"] = docs
    await db.update_docs_state(session_id, docs_state)

    rated = [s for s in scored if s["overall"] > 0]
    overall = round(sum(s["overall"] for s in rated) / len(rated), 1) if rated else 0
    threshold = 6
    below = sum(1 for s in scored if 0 < s["overall"] < threshold)
    return {
        "session_id": session_id,
        "overall": overall,
        "below_threshold_count": below,
        "threshold": threshold,
        "docs": scored,
    }


@app.delete("/templates/{slug}")
async def delete_template(slug: str) -> dict:
    target = _templates_dir() / f"{slug}.json"
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"No such template: {slug}")
    try:
        target.unlink()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete: {e}")
    return {"success": True, "deleted": slug}


# ---------------------------------------------------------------------------
# WebSocket
# ---------------------------------------------------------------------------

@app.websocket("/ws/sessions/{session_id}")
async def websocket_session(ws: WebSocket, session_id: str):
    session = await db.get_session(session_id)
    if session is None:
        await ws.close(code=4004, reason="Session not found")
        return

    await ws_manager.connect(session_id, ws)
    try:
        # Send current state on connect
        await ws.send_json({"event": "connected", "session": session})
        # Keep alive — client can send pings or commands
        while True:
            data = await ws.receive_text()
            # Echo back for now; will handle client commands later
            await ws.send_json({"event": "ack", "data": data})
    except WebSocketDisconnect:
        pass
    finally:
        ws_manager.disconnect(session_id, ws)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _assert_session_exists(session: dict | None):
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
