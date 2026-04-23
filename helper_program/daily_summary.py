"""Daily Discord summary scheduler.

Two scheduled posts per day, both fire-and-forget Discord embeds:

1. **Daily summary** (Settings → Advanced → daily_summary_time, default 00:00)
   — past-24h recap of completed / errored / in-flight sessions plus
   cumulative cost from active sessions in memory.

2. **Morning summary** (4A, Settings → Advanced → morning_summary_time,
   default 08:00) — overnight digest framed for the operator who is just
   waking up: what shipped overnight, what stalled and needs human input,
   what's still building. Distinct from the midnight summary because it
   leads with action items ("3 sessions are waiting on you") rather than
   a 24h retrospective.

Both schedulers live as background asyncio tasks started from FastAPI's
startup hook. They share the same Discord channel and helper functions.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from helper_program import config as _config
from helper_program import db
from helper_program import session_manager
from helper_program.discord_bot import send_progress_update

logger = logging.getLogger(__name__)

_task: Optional[asyncio.Task] = None
_morning_task: Optional[asyncio.Task] = None
_stop = asyncio.Event()


def _parse_hhmm(s: str) -> tuple[int, int]:
    """Return (hour, minute). Falls back to (0, 0) on parse failure."""
    try:
        hh, mm = (s or "00:00").split(":", 1)
        h = max(0, min(23, int(hh)))
        m = max(0, min(59, int(mm)))
        return h, m
    except Exception:
        return 0, 0


def _seconds_until_next(hour: int, minute: int) -> float:
    now = datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target = target + timedelta(days=1)
    return max(1.0, (target - now).total_seconds())


async def _build_summary() -> str:
    """Compose a one-message Discord summary for the past 24h."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    sessions = await db.list_sessions()
    completed = []
    errored = []
    running = []
    for s in sessions:
        try:
            ts = datetime.fromisoformat(s.get("created_at", "").replace("Z", "+00:00"))
        except Exception:
            ts = None
        recent = ts is None or ts >= cutoff
        if not recent:
            continue
        st = s.get("status", "")
        if st == "completed":
            completed.append(s["name"])
        elif st in {"cc_failed", "api_error", "errored", "no_api_key", "turn_timeout", "max_turns_reached"}:
            errored.append(f"{s['name']} ({st})")
        elif st in {"running", "waiting", "paused"}:
            running.append(f"{s['name']} ({st})")

    # Cost sum from in-memory totals (we don't persist cost — best-effort only).
    cost_total = 0.0
    saved = 0.0
    active = session_manager._active  # noqa: SLF001 — internal but stable
    for sid, info in active.items():
        totals = info.get("cost_totals") or {}
        cost_total += float(totals.get("total_cost_usd") or 0.0)
        saved += float(totals.get("saved_by_cache_usd") or 0.0)

    lines = ["Helper Program — daily summary"]
    lines.append(f"  completed: {len(completed)}")
    if completed:
        lines.append("    " + ", ".join(completed[:8]))
    lines.append(f"  errored:   {len(errored)}")
    if errored:
        lines.append("    " + ", ".join(errored[:8]))
    lines.append(f"  in flight: {len(running)}")
    if running:
        lines.append("    " + ", ".join(running[:8]))
    lines.append(f"  cost (active sessions in memory): ${cost_total:.4f}  (cache savings ${saved:.4f})")
    return "\n".join(lines)


async def _build_morning_summary() -> str:
    """4A: overnight digest tailored for an operator who just woke up.

    Window is the last 12 hours (covers a typical overnight build run).
    Leads with the count of sessions waiting on human input — that's the
    fact that determines whether the operator needs to act before coffee.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=12)
    sessions = await db.list_sessions()

    completed_overnight: list[str] = []
    errored_overnight: list[str] = []
    waiting_now: list[str] = []      # status == "waiting" — needs human reply
    running_now: list[str] = []      # status == "running" — actively building
    paused_now: list[str] = []       # status == "paused"  — operator-paused

    for s in sessions:
        try:
            ts_raw = s.get("created_at", "") or ""
            ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        except Exception:
            ts = None
        st = s.get("status", "")
        name = s.get("name", "")

        if st == "waiting":
            waiting_now.append(name)
        elif st == "running":
            running_now.append(name)
        elif st == "paused":
            paused_now.append(name)

        recent = ts is None or ts >= cutoff
        if recent:
            if st == "completed":
                completed_overnight.append(name)
            elif st in {"cc_failed", "api_error", "errored", "no_api_key", "turn_timeout", "max_turns_reached"}:
                errored_overnight.append(f"{name} ({st})")

    # Cost over the in-memory window — best-effort (we don't persist costs).
    cost_total = 0.0
    saved = 0.0
    active = session_manager._active  # noqa: SLF001 — internal but stable
    for sid, info in active.items():
        totals = info.get("cost_totals") or {}
        cost_total += float(totals.get("total_cost_usd") or 0.0)
        saved += float(totals.get("saved_by_cache_usd") or 0.0)

    needs_action = len(waiting_now) + len(errored_overnight)
    headline = (
        f"\u2615 Good morning — {needs_action} item(s) need your attention"
        if needs_action
        else "\u2615 Good morning — overnight build ran clean"
    )

    lines = [headline, ""]
    if waiting_now:
        lines.append(f"\u23f3 Waiting on you ({len(waiting_now)}):")
        lines.extend(f"  - {n}" for n in waiting_now[:8])
    if errored_overnight:
        lines.append(f"\u26a0 Errored overnight ({len(errored_overnight)}):")
        lines.extend(f"  - {n}" for n in errored_overnight[:8])
    if completed_overnight:
        lines.append(f"\u2705 Completed overnight ({len(completed_overnight)}):")
        lines.extend(f"  - {n}" for n in completed_overnight[:8])
    if running_now:
        lines.append(f"\u25b6 Still running ({len(running_now)}):")
        lines.extend(f"  - {n}" for n in running_now[:8])
    if paused_now:
        lines.append(f"\u23f8 Paused ({len(paused_now)}):")
        lines.extend(f"  - {n}" for n in paused_now[:8])
    if not (waiting_now or errored_overnight or completed_overnight or running_now or paused_now):
        lines.append("(no activity in the last 12 hours)")
    lines.append("")
    lines.append(f"Cost since launchd start: ${cost_total:.4f}  (cache savings ${saved:.4f})")
    return "\n".join(lines)


async def _run_morning_loop():
    """Background loop for the 4A morning summary. Mirrors _run_loop."""
    while not _stop.is_set():
        adv = _config.get_advanced() or {}
        h, m = _parse_hhmm(adv.get("morning_summary_time") or "08:00")
        delay = _seconds_until_next(h, m)
        logger.info(f"morning_summary: next run in {delay:.0f}s ({h:02d}:{m:02d})")
        try:
            await asyncio.wait_for(_stop.wait(), timeout=delay)
            return
        except asyncio.TimeoutError:
            pass
        try:
            text = await _build_morning_summary()
            await send_progress_update(
                session_name="(morning summary)",
                session_id="morning",
                turn=0,
                max_turns=0,
                current_actor="HELPER",
                last_action_summary=text,
            )
        except Exception as e:
            logger.warning(f"morning summary send failed: {e}")
        # Sleep one minute to avoid double-firing within the same minute.
        try:
            await asyncio.wait_for(_stop.wait(), timeout=60)
            return
        except asyncio.TimeoutError:
            pass


async def _run_loop():
    while not _stop.is_set():
        adv = _config.get_advanced() or {}
        h, m = _parse_hhmm(adv.get("daily_summary_time") or "00:00")
        delay = _seconds_until_next(h, m)
        logger.info(f"daily_summary: next run in {delay:.0f}s ({h:02d}:{m:02d})")
        try:
            await asyncio.wait_for(_stop.wait(), timeout=delay)
            return  # _stop fired
        except asyncio.TimeoutError:
            pass
        # Time fired — send the summary.
        try:
            text = await _build_summary()
            await send_progress_update(
                session_name="(daily summary)",
                session_id="daily",
                turn=0,
                max_turns=0,
                current_actor="HELPER",
                last_action_summary=text,
            )
        except Exception as e:
            logger.warning(f"daily summary send failed: {e}")
        # Sleep one minute to avoid double-firing within the same minute.
        try:
            await asyncio.wait_for(_stop.wait(), timeout=60)
            return
        except asyncio.TimeoutError:
            pass


def start():
    """Start both the daily and morning summary schedulers. Idempotent."""
    global _task, _morning_task
    _stop.clear()
    if not (_task and not _task.done()):
        _task = asyncio.create_task(_run_loop(), name="daily_summary")
        logger.info("daily_summary scheduler started")
    if not (_morning_task and not _morning_task.done()):
        _morning_task = asyncio.create_task(_run_morning_loop(), name="morning_summary")
        logger.info("morning_summary scheduler started")


def stop():
    global _task, _morning_task
    _stop.set()
    if _task:
        _task.cancel()
        _task = None
    if _morning_task:
        _morning_task.cancel()
        _morning_task = None
