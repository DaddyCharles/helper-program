"""Discord bot notifier — fire-and-forget pings for human-input events.

Uses the Discord REST API with a bot token (not a webhook URL). The bot must
already be in the target server and have Send Messages permission in the
channel.
"""

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import httpx

from helper_program.groq_manager import simplify_for_human

logger = logging.getLogger(__name__)

_API_BASE = "https://discord.com/api/v10"

# D1: minimum spacing between Discord posts so a burst of pings
# (e.g. multi-actor handoffs in the same second) doesn't trip rate limits.
_MIN_DISCORD_INTERVAL = 3.0
_last_ping_ts: float = 0.0
_ping_lock: asyncio.Lock | None = None

# Persistent queue of failed pings. Kept on disk so a launchd restart never
# loses a notification — the operator gets every important ping eventually
# even if Discord is down at the time we tried.
_QUEUE_PATH = Path(os.path.expanduser("~/.helper-program/discord_queue.json"))
_QUEUE_LOCK: asyncio.Lock | None = None
_QUEUE_RETRY_INTERVAL = 60.0  # seconds between retry sweeps
_QUEUE_MAX_AGE = 24 * 3600.0  # drop entries older than 24h — UX is no longer useful
_queue_task: asyncio.Task | None = None


def _get_queue_lock() -> asyncio.Lock:
    global _QUEUE_LOCK
    if _QUEUE_LOCK is None:
        _QUEUE_LOCK = asyncio.Lock()
    return _QUEUE_LOCK


def _load_queue_sync() -> list[dict]:
    if not _QUEUE_PATH.exists():
        return []
    try:
        data = json.loads(_QUEUE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception as e:
        logger.warning("discord_queue: failed to read %s (%s) — starting empty", _QUEUE_PATH, e)
        return []


def _write_queue_sync(items: list[dict]) -> None:
    try:
        _QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _QUEUE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(items, indent=2), encoding="utf-8")
        os.replace(tmp, _QUEUE_PATH)
    except Exception as e:
        logger.warning("discord_queue: failed to persist %s: %s", _QUEUE_PATH, e)


async def _enqueue_failed_ping(item: dict) -> None:
    item = dict(item)
    item.setdefault("queued_at", time.time())
    async with _get_queue_lock():
        items = _load_queue_sync()
        items.append(item)
        _write_queue_sync(items)
    logger.info("discord_queue: enqueued failed ping (queue size now %d)", len(items))


async def _retry_loop() -> None:
    """Background sweep — retries any queued pings every minute."""
    while True:
        try:
            await asyncio.sleep(_QUEUE_RETRY_INTERVAL)
            async with _get_queue_lock():
                items = _load_queue_sync()
            if not items:
                continue
            now = time.time()
            keep: list[dict] = []
            for item in items:
                age = now - float(item.get("queued_at") or now)
                if age > _QUEUE_MAX_AGE:
                    logger.warning(
                        "discord_queue: dropping ping older than %.0fh", _QUEUE_MAX_AGE / 3600
                    )
                    continue
                ok = await _send_raw(
                    bot_token=item.get("bot_token", ""),
                    channel_id=item.get("channel_id", ""),
                    payload=item.get("payload", {}),
                )
                if not ok:
                    keep.append(item)
            async with _get_queue_lock():
                _write_queue_sync(keep)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("discord_queue: retry loop error: %s", e)


def start_queue_worker() -> None:
    """Kick off the retry loop. Safe to call multiple times — no-op if running."""
    global _queue_task
    if _queue_task is not None and not _queue_task.done():
        return
    try:
        loop = asyncio.get_event_loop()
        _queue_task = loop.create_task(_retry_loop())
        logger.info("discord_queue: retry worker started (queue at %s)", _QUEUE_PATH)
    except RuntimeError:
        # No running loop yet — caller will retry from a startup hook.
        logger.debug("discord_queue: no event loop yet; deferring worker start")


def _get_ping_lock() -> asyncio.Lock:
    global _ping_lock
    if _ping_lock is None:
        _ping_lock = asyncio.Lock()
    return _ping_lock


async def _discord_throttle() -> None:
    """Enforce a minimum interval between Discord posts."""
    global _last_ping_ts
    lock = _get_ping_lock()
    async with lock:
        now = time.monotonic()
        wait = _MIN_DISCORD_INTERVAL - (now - _last_ping_ts)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_ping_ts = time.monotonic()


def _truncate(text: str, limit: int, suffix: str = "... [truncated]") -> str:
    """D2: truncate to `limit` chars, appending suffix when truncation occurs."""
    if text is None:
        return ""
    if len(text) <= limit:
        return text
    keep = max(0, limit - len(suffix))
    return text[:keep] + suffix

# Phone-friendly embed colors — one per urgency bucket.
_COLOR_BY_URGENCY = {
    "complete":     0x2F7A3A,  # green
    "needs_input":  0xE8A86B,  # orange
    "question":     0xE8A86B,  # orange (same bucket as needs_input)
    "error":        0xE86C4D,  # red
}


async def send_human_ping(
    session_name: str,
    actor_name: str,
    question_text: str,
    bot_token: str,
    channel_id: str,
    progress: dict | None = None,
) -> bool:
    """POST a human-friendly embed to the given Discord channel using a bot token.

    Runs the raw technical question through Groq first to produce a short,
    phone-readable summary. The original text is preserved in a spoiler-tagged
    "Technical details" block for anyone who wants to expand it.

    `progress` (optional) — {doc_index, doc_total, turn, max_turns}. When
    supplied, renders as a Progress embed field.

    Returns True on success, False on any failure. Never raises — Discord is a
    notification, not a dependency.
    """
    if not bot_token or not channel_id:
        return False

    simplified = await simplify_for_human(
        question_text,
        session_name=session_name or "",
        urgency_hint="needs_input",
        progress=progress,
    )
    emoji = simplified["emoji"]
    summary = simplified["summary"]
    action = simplified["action"]
    location = simplified["location"]
    progress_line = simplified.get("progress", "")
    color = _COLOR_BY_URGENCY.get(simplified["urgency"], 0xE8A86B)

    # Keep the raw technical message accessible but collapsed.
    raw_trimmed = (question_text or "").strip()[:900]
    spoiler_block = f"\n\n||Technical details: {raw_trimmed}||" if raw_trimmed else ""

    fields: list[dict] = [
        {"name": "What to do", "value": _truncate(action, 1024), "inline": False},
        {"name": "Where", "value": _truncate(location, 1024), "inline": False},
    ]
    if progress_line:
        fields.append({"name": "Progress", "value": _truncate(progress_line, 1024), "inline": False})

    description = _truncate(
        f"**Session:** {session_name or '(unnamed)'}" + spoiler_block,
        4096,
    )
    title = _truncate(f"{emoji} {summary}", 256)

    payload: dict[str, Any] = {
        "embeds": [
            {
                "title": title,
                "description": description,
                "color": color,
                "fields": fields,
                "footer": {"text": "Helper Program \u2022 tap to open dashboard"},
            }
        ]
    }

    ok = await _send_raw(bot_token=bot_token, channel_id=channel_id, payload=payload)
    if not ok:
        await _enqueue_failed_ping({
            "bot_token": bot_token,
            "channel_id": channel_id,
            "payload": payload,
        })
    return ok


async def _send_raw(*, bot_token: str, channel_id: str, payload: dict) -> bool:
    """POST a prebuilt payload to a channel. Returns True on 2xx, False otherwise.

    Used both by send_human_ping for the live send and by the retry worker
    when draining the persisted queue. Honors the global throttle.
    """
    if not bot_token or not channel_id or not payload:
        return False
    url = f"{_API_BASE}/channels/{channel_id}/messages"
    headers = {
        "Authorization": f"Bot {bot_token}",
        "Content-Type": "application/json",
    }
    try:
        await _discord_throttle()
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json=payload, headers=headers)
        if 200 <= resp.status_code < 300:
            return True
        logger.warning(
            "Discord bot API returned HTTP %s: %s",
            resp.status_code,
            resp.text[:300],
        )
        return False
    except Exception as e:
        logger.warning("Discord bot API send failed: %s", e)
        return False
