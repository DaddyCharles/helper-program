"""Async SQLite session and message persistence."""

import asyncio
import functools
import json
import logging
import os
import sqlite3
from datetime import datetime, timezone

import aiosqlite

from helper_program import HELPER_PROGRAM_VERSION

logger = logging.getLogger(__name__)

DB_PATH = os.path.expanduser("~/.helper-program/state.db")

# 2F — retry transient SQLITE_BUSY / "database is locked" failures. Multiple
# session loops, the API thread, and the Discord notifier all hit the same
# DB; under burst write contention SQLite returns OperationalError. WAL mode
# (set in _get_db) eliminates most of this, but keep a retry safety net.
_RETRY_ATTEMPTS = 4  # 1 initial + 3 retries
_RETRY_BASE_SLEEP = 0.05  # seconds; doubles each attempt: 50ms, 100ms, 200ms

_TRANSIENT_MARKERS = ("locked", "busy")


def _is_transient_db_error(exc: BaseException) -> bool:
    if not isinstance(exc, (sqlite3.OperationalError, aiosqlite.OperationalError)):
        return False
    msg = str(exc).lower()
    return any(m in msg for m in _TRANSIENT_MARKERS)


def with_retry(fn):
    """Decorate an async DB function so transient lock/busy errors retry
    with exponential backoff. Non-transient errors bubble immediately."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        delay = _RETRY_BASE_SLEEP
        last_exc: BaseException | None = None
        for attempt in range(1, _RETRY_ATTEMPTS + 1):
            try:
                return await fn(*args, **kwargs)
            except Exception as e:
                if not _is_transient_db_error(e) or attempt == _RETRY_ATTEMPTS:
                    raise
                logger.warning(
                    f"DB transient error in {fn.__name__} (attempt "
                    f"{attempt}/{_RETRY_ATTEMPTS}): {e} — retrying in {delay:.2f}s"
                )
                last_exc = e
                await asyncio.sleep(delay)
                delay *= 2
        # Unreachable, but keeps type-checkers happy.
        if last_exc is not None:
            raise last_exc
    return wrapper

_INIT_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'created',
    project_dir TEXT,
    actors_enabled TEXT NOT NULL DEFAULT '[]',
    system_prompts TEXT NOT NULL DEFAULT '{}',
    max_turns INTEGER NOT NULL DEFAULT 500,
    current_turn INTEGER NOT NULL DEFAULT 0,
    discord_webhook_url TEXT DEFAULT '',
    chat_url TEXT DEFAULT '',
    docs_state TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS messages (
    message_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    turn INTEGER NOT NULL,
    actor TEXT NOT NULL,
    content TEXT NOT NULL,
    routing_tag TEXT,
    routing_target TEXT,
    routing_inferred INTEGER NOT NULL DEFAULT 0,
    timestamp TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id)
);

CREATE TABLE IF NOT EXISTS watcher_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    turn INTEGER NOT NULL,
    verdict TEXT NOT NULL,
    score INTEGER NOT NULL,
    reasoning TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT 'continue',
    nudge_message TEXT DEFAULT '',
    human_alert TEXT DEFAULT '',
    timestamp TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id)
);

CREATE TABLE IF NOT EXISTS call_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    message_id INTEGER,
    model_id TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    doc_filename TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cache_ttl TEXT NOT NULL DEFAULT '',
    total_cost_usd REAL NOT NULL DEFAULT 0,
    timestamp TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id),
    FOREIGN KEY (message_id) REFERENCES messages(message_id)
);

CREATE INDEX IF NOT EXISTS idx_call_usage_session_doc
  ON call_usage(session_id, doc_filename);
"""


async def _get_db() -> aiosqlite.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    # WAL + busy_timeout dramatically reduce SQLITE_BUSY under concurrent
    # writes. busy_timeout makes SQLite itself wait for a held lock instead
    # of immediately raising — caught errors that slip through trigger our
    # with_retry decorator on top.
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA busy_timeout=5000")  # 5s
    await db.execute("PRAGMA synchronous=NORMAL")  # safe under WAL
    await db.executescript(_INIT_SQL)
    # Migrate: add chat_url column if missing
    try:
        await db.execute("SELECT chat_url FROM sessions LIMIT 1")
    except Exception:
        await db.execute("ALTER TABLE sessions ADD COLUMN chat_url TEXT DEFAULT ''")
        await db.commit()
    # Migrate: add routing_note column if missing
    try:
        await db.execute("SELECT routing_note FROM messages LIMIT 1")
    except Exception:
        await db.execute("ALTER TABLE messages ADD COLUMN routing_note TEXT DEFAULT ''")
        await db.commit()
    # Migrate: add docs_state column if missing
    try:
        await db.execute("SELECT docs_state FROM sessions LIMIT 1")
    except Exception:
        await db.execute("ALTER TABLE sessions ADD COLUMN docs_state TEXT DEFAULT '{}'")
        await db.commit()
    # Migrate: persistent cost tracking — feeds the Settings → Usage panel.
    try:
        await db.execute("SELECT total_cost_usd FROM sessions LIMIT 1")
    except Exception:
        await db.execute("ALTER TABLE sessions ADD COLUMN total_cost_usd REAL NOT NULL DEFAULT 0")
        await db.commit()
    try:
        await db.execute("SELECT cache_saved_usd FROM sessions LIMIT 1")
    except Exception:
        await db.execute("ALTER TABLE sessions ADD COLUMN cache_saved_usd REAL NOT NULL DEFAULT 0")
        await db.commit()
    # Migrate: per-session effective model. Set when an Opus->Sonnet
    # fallback fires so the switch persists across the rest of the build,
    # even if the process restarts mid-session. Empty string = use config.
    try:
        await db.execute("SELECT effective_model FROM sessions LIMIT 1")
    except Exception:
        await db.execute("ALTER TABLE sessions ADD COLUMN effective_model TEXT NOT NULL DEFAULT ''")
        await db.commit()
    # 4E: stamp the helper-program version that created each session so the
    # dashboard can show which build produced which session, and so post-hoc
    # debugging can correlate behaviour quirks with the version that ran them.
    try:
        await db.execute("SELECT helper_program_version FROM sessions LIMIT 1")
    except Exception:
        await db.execute(
            "ALTER TABLE sessions ADD COLUMN helper_program_version TEXT NOT NULL DEFAULT ''"
        )
        await db.commit()
    # FIX 8 — persistent post-build session summary. Set once, at
    # completion, by the completion pipeline; queryable afterwards.
    # completion_status vocabulary: complete | partial | needs_attention
    # quality_score is an integer 0..100.
    _summary_cols = (
        ("quality_score", "INTEGER NOT NULL DEFAULT -1"),
        ("files_created", "INTEGER NOT NULL DEFAULT -1"),
        ("tests_passing", "INTEGER NOT NULL DEFAULT -1"),
        ("tests_failing", "INTEGER NOT NULL DEFAULT -1"),
        ("completion_status", "TEXT NOT NULL DEFAULT ''"),
        ("certificate_hash", "TEXT NOT NULL DEFAULT ''"),
    )
    for col_name, col_decl in _summary_cols:
        try:
            await db.execute(f"SELECT {col_name} FROM sessions LIMIT 1")
        except Exception:
            await db.execute(f"ALTER TABLE sessions ADD COLUMN {col_name} {col_decl}")
            await db.commit()
    return db


@with_retry
async def wal_checkpoint_truncate() -> None:
    """SY4: collapse the WAL back to zero. Cheap to call periodically — keeps
    the WAL file from growing unbounded across long-running sessions and
    flushes recent writes to the main DB. Best-effort; logs and swallows."""
    db = await _get_db()
    try:
        await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        await db.commit()
    finally:
        await db.close()


@with_retry
async def create_session(
    session_id: str,
    name: str,
    project_dir: str | None = None,
    actors_enabled: list[str] | None = None,
    system_prompts: dict | None = None,
    max_turns: int = 500,
    discord_webhook_url: str = "",
    chat_url: str = "",
) -> dict:
    db = await _get_db()
    now = datetime.now(timezone.utc).isoformat()
    actors = json.dumps(actors_enabled or ["CLAUDE_ONE", "CLAUDE_CODE"])
    prompts = json.dumps(system_prompts or {})
    await db.execute(
        """INSERT INTO sessions
           (session_id, name, created_at, status, project_dir,
            actors_enabled, system_prompts, max_turns, current_turn,
            discord_webhook_url, chat_url, docs_state, helper_program_version)
           VALUES (?, ?, ?, 'created', ?, ?, ?, ?, 0, ?, ?, '{}', ?)""",
        (session_id, name, now, project_dir, actors, prompts, max_turns,
         discord_webhook_url, chat_url, HELPER_PROGRAM_VERSION),
    )
    await db.commit()
    session = await get_session(session_id, db=db)
    await db.close()
    return session


@with_retry
async def get_session(session_id: str, *, db: aiosqlite.Connection | None = None) -> dict | None:
    close = db is None
    if db is None:
        db = await _get_db()
    cursor = await db.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,))
    row = await cursor.fetchone()
    if row is None:
        if close:
            await db.close()
        return None
    session = _row_to_session(row)
    # Attach messages
    msg_cursor = await db.execute(
        "SELECT * FROM messages WHERE session_id = ? ORDER BY message_id", (session_id,)
    )
    rows = await msg_cursor.fetchall()
    session["transcript"] = [_row_to_message(r) for r in rows]
    if close:
        await db.close()
    return session


@with_retry
async def list_sessions() -> list[dict]:
    db = await _get_db()
    cursor = await db.execute("SELECT * FROM sessions ORDER BY created_at DESC")
    rows = await cursor.fetchall()
    sessions = [_row_to_session(r) for r in rows]
    await db.close()
    return sessions


@with_retry
async def update_session_status(session_id: str, status: str) -> dict | None:
    db = await _get_db()
    await db.execute("UPDATE sessions SET status = ? WHERE session_id = ?", (status, session_id))
    await db.commit()
    session = await get_session(session_id, db=db)
    await db.close()
    return session


# FIX 8 — persistent post-build summary writer. Whitelisted kwargs only —
# never takes raw column names to rule out injection. Missing kwargs leave
# the column unchanged.
_SUMMARY_FIELDS: tuple[str, ...] = (
    "quality_score",
    "files_created",
    "tests_passing",
    "tests_failing",
    "completion_status",
    "certificate_hash",
)


@with_retry
async def update_session_summary(session_id: str, **fields) -> dict | None:
    """Patch the post-build summary columns for a completed session.

    Only keys listed in ``_SUMMARY_FIELDS`` are written — unknown keys are
    silently dropped so the caller can splat a stats dict without prefiltering.
    """
    sets: list[str] = []
    params: list = []
    for key in _SUMMARY_FIELDS:
        if key in fields and fields[key] is not None:
            sets.append(f"{key} = ?")
            params.append(fields[key])
    if not sets:
        return await get_session(session_id)
    params.append(session_id)
    db = await _get_db()
    await db.execute(
        f"UPDATE sessions SET {', '.join(sets)} WHERE session_id = ?",
        tuple(params),
    )
    await db.commit()
    session = await get_session(session_id, db=db)
    await db.close()
    return session


@with_retry
async def update_session_prompts(session_id: str, prompts: dict) -> dict | None:
    db = await _get_db()
    await db.execute(
        "UPDATE sessions SET system_prompts = ? WHERE session_id = ?",
        (json.dumps(prompts), session_id),
    )
    await db.commit()
    session = await get_session(session_id, db=db)
    await db.close()
    return session


@with_retry
async def extend_turns(session_id: str, additional: int) -> dict | None:
    db = await _get_db()
    await db.execute(
        "UPDATE sessions SET max_turns = max_turns + ? WHERE session_id = ?",
        (additional, session_id),
    )
    await db.commit()
    session = await get_session(session_id, db=db)
    await db.close()
    return session


@with_retry
async def increment_turn(session_id: str) -> int:
    db = await _get_db()
    await db.execute(
        "UPDATE sessions SET current_turn = current_turn + 1 WHERE session_id = ?",
        (session_id,),
    )
    await db.commit()
    cursor = await db.execute(
        "SELECT current_turn FROM sessions WHERE session_id = ?", (session_id,)
    )
    row = await cursor.fetchone()
    await db.close()
    return row["current_turn"] if row else 0


@with_retry
async def save_message(
    session_id: str,
    turn: int,
    actor: str,
    content: str,
    routing_tag: str | None = None,
    routing_target: str | None = None,
    routing_inferred: bool = False,
    routing_note: str = "",
) -> dict:
    db = await _get_db()
    now = datetime.now(timezone.utc).isoformat()
    cursor = await db.execute(
        """INSERT INTO messages
           (session_id, turn, actor, content, routing_tag, routing_target,
            routing_inferred, routing_note, timestamp)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (session_id, turn, actor, content, routing_tag, routing_target,
         int(routing_inferred), routing_note or "", now),
    )
    await db.commit()
    msg_cursor = await db.execute(
        "SELECT * FROM messages WHERE message_id = ?", (cursor.lastrowid,)
    )
    row = await msg_cursor.fetchone()
    await db.close()
    return _row_to_message(row)


@with_retry
async def save_call_usage(
    session_id: str,
    message_id: int | None,
    model_id: str,
    actor: str,
    doc_filename: str | None,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    cache_ttl: str,
    total_cost_usd: float,
) -> None:
    """Persist one Anthropic call's usage record for per-doc / per-model
    cost analysis. Additive write — does NOT replace sessions.total_cost_usd.
    """
    db = await _get_db()
    now = datetime.now(timezone.utc).isoformat()
    try:
        await db.execute(
            """INSERT INTO call_usage
               (session_id, message_id, model_id, actor, doc_filename,
                input_tokens, output_tokens, cache_read_tokens,
                cache_write_tokens, cache_ttl, total_cost_usd, timestamp)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (session_id, message_id, model_id, actor, doc_filename,
             int(input_tokens), int(output_tokens),
             int(cache_read_tokens), int(cache_write_tokens),
             cache_ttl, float(total_cost_usd), now),
        )
        await db.commit()
    finally:
        await db.close()


@with_retry
async def save_watcher_check(
    session_id: str,
    turn: int,
    verdict: str,
    score: int,
    reasoning: str = "",
    action: str = "continue",
    nudge_message: str = "",
    human_alert: str = "",
) -> dict:
    db = await _get_db()
    now = datetime.now(timezone.utc).isoformat()
    cursor = await db.execute(
        """INSERT INTO watcher_log
           (session_id, turn, verdict, score, reasoning, action, nudge_message, human_alert, timestamp)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (session_id, turn, verdict, score, reasoning, action, nudge_message, human_alert, now),
    )
    await db.commit()
    row_cursor = await db.execute("SELECT * FROM watcher_log WHERE id = ?", (cursor.lastrowid,))
    row = await row_cursor.fetchone()
    await db.close()
    return _row_to_watcher_entry(row)


@with_retry
async def get_watcher_log(session_id: str | None = None, limit: int = 50) -> list[dict]:
    db = await _get_db()
    if session_id:
        cursor = await db.execute(
            "SELECT * FROM watcher_log WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        )
    else:
        cursor = await db.execute(
            "SELECT * FROM watcher_log ORDER BY id DESC LIMIT ?", (limit,)
        )
    rows = await cursor.fetchall()
    await db.close()
    return [_row_to_watcher_entry(r) for r in rows]


@with_retry
async def update_docs_state(session_id: str, docs_state: dict) -> dict | None:
    db = await _get_db()
    await db.execute(
        "UPDATE sessions SET docs_state = ? WHERE session_id = ?",
        (json.dumps(docs_state), session_id),
    )
    await db.commit()
    session = await get_session(session_id, db=db)
    await db.close()
    return session


@with_retry
async def truncate_messages_after_turn(session_id: str, turn: int) -> int:
    """Delete all messages with turn > `turn`. Returns rows deleted."""
    db = await _get_db()
    cursor = await db.execute(
        "DELETE FROM messages WHERE session_id = ? AND turn > ?",
        (session_id, turn),
    )
    await db.commit()
    deleted = cursor.rowcount or 0
    await db.close()
    return deleted


@with_retry
async def set_current_turn(session_id: str, turn: int) -> dict | None:
    db = await _get_db()
    await db.execute(
        "UPDATE sessions SET current_turn = ? WHERE session_id = ?",
        (turn, session_id),
    )
    await db.commit()
    session = await get_session(session_id, db=db)
    await db.close()
    return session


@with_retry
async def update_session_cost(
    session_id: str, total_cost_usd: float, cache_saved_usd: float
) -> None:
    """Persist running cost totals for a session (called per-turn)."""
    db = await _get_db()
    await db.execute(
        "UPDATE sessions SET total_cost_usd = ?, cache_saved_usd = ? WHERE session_id = ?",
        (float(total_cost_usd or 0), float(cache_saved_usd or 0), session_id),
    )
    await db.commit()
    await db.close()


@with_retry
async def get_today_total_cost() -> float:
    """ADD 5: sum total_cost_usd across all sessions created today (UTC).

    Used by the cost-cap watchdog. created_at is stored as ISO-8601 UTC, so
    a date-prefix LIKE matches all rows from the current calendar day. Best
    effort — returns 0.0 on any error (caps fail open rather than blocking
    builds when the DB is briefly unavailable).
    """
    from datetime import datetime, timezone
    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d") + "%"
    db = await _get_db()
    try:
        cur = await db.execute(
            "SELECT COALESCE(SUM(total_cost_usd), 0) AS total "
            "FROM sessions WHERE created_at LIKE ?",
            (today_prefix,),
        )
        row = await cur.fetchone()
        return float(row["total"] or 0.0) if row is not None else 0.0
    finally:
        await db.close()


@with_retry
async def update_session_effective_model(session_id: str, model: str) -> None:
    """Persist the session's currently-active model. Called when an
    Opus->Sonnet fallback fires so the switch survives a process restart.
    """
    db = await _get_db()
    await db.execute(
        "UPDATE sessions SET effective_model = ? WHERE session_id = ?",
        (model or "", session_id),
    )
    await db.commit()
    await db.close()


@with_retry
async def get_usage_summary() -> dict:
    """Aggregate per-session cost rows into Usage panel totals.

    Why a Python-side month boundary: SQLite stores ISO-8601 created_at as
    text, and `strftime('%Y-%m', ...)` works but a literal prefix match keeps
    the index usable and dodges any timezone-format edge cases.
    """
    db = await _get_db()
    cursor = await db.execute(
        """SELECT session_id, name, created_at, status,
                  total_cost_usd, cache_saved_usd
             FROM sessions
             ORDER BY created_at DESC"""
    )
    rows = await cursor.fetchall()
    await db.close()

    now = datetime.now(timezone.utc)
    month_prefix = f"{now.year:04d}-{now.month:02d}"

    all_time_cost = 0.0
    all_time_saved = 0.0
    this_month_cost = 0.0
    this_month_saved = 0.0
    by_session: list[dict] = []

    for r in rows:
        cost = float(r["total_cost_usd"] or 0)
        saved = float(r["cache_saved_usd"] or 0)
        created = r["created_at"] or ""
        all_time_cost += cost
        all_time_saved += saved
        if created.startswith(month_prefix):
            this_month_cost += cost
            this_month_saved += saved
        by_session.append({
            "session_id": r["session_id"],
            "name": r["name"],
            "created_at": created,
            "status": r["status"],
            "total_cost_usd": cost,
            "cache_saved_usd": saved,
        })

    return {
        "month": month_prefix,
        "this_month_cost_usd": round(this_month_cost, 6),
        "this_month_saved_usd": round(this_month_saved, 6),
        "all_time_cost_usd": round(all_time_cost, 6),
        "all_time_saved_usd": round(all_time_saved, 6),
        "session_count": len(by_session),
        "by_session": by_session,
    }


@with_retry
async def delete_session(session_id: str) -> None:
    """Delete a session and its messages from the database."""
    db = await _get_db()
    await db.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
    await db.execute("DELETE FROM watcher_log WHERE session_id = ?", (session_id,))
    await db.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
    await db.commit()
    await db.close()


def _row_to_session(row) -> dict:
    docs_state_raw = row["docs_state"] if "docs_state" in row.keys() else "{}"
    try:
        docs_state = json.loads(docs_state_raw or "{}")
    except Exception:
        docs_state = {}
    keys = row.keys()
    return {
        "session_id": row["session_id"],
        "name": row["name"],
        "created_at": row["created_at"],
        "status": row["status"],
        "project_dir": row["project_dir"],
        "actors_enabled": json.loads(row["actors_enabled"]),
        "system_prompts": json.loads(row["system_prompts"]),
        "max_turns": row["max_turns"],
        "current_turn": row["current_turn"],
        "discord_webhook_url": row["discord_webhook_url"],
        "chat_url": row["chat_url"] or "",
        "docs_state": docs_state,
        "total_cost_usd": float(row["total_cost_usd"]) if "total_cost_usd" in keys else 0.0,
        "cache_saved_usd": float(row["cache_saved_usd"]) if "cache_saved_usd" in keys else 0.0,
        "effective_model": (row["effective_model"] if "effective_model" in keys else "") or "",
        "helper_program_version": (
            row["helper_program_version"] if "helper_program_version" in keys else ""
        ) or "",
        # FIX 8 — post-build summary fields. -1 sentinel in the integer
        # columns = "not yet computed" (pre-completion or legacy session).
        "quality_score": (
            int(row["quality_score"]) if "quality_score" in keys else -1
        ),
        "files_created": (
            int(row["files_created"]) if "files_created" in keys else -1
        ),
        "tests_passing": (
            int(row["tests_passing"]) if "tests_passing" in keys else -1
        ),
        "tests_failing": (
            int(row["tests_failing"]) if "tests_failing" in keys else -1
        ),
        "completion_status": (
            (row["completion_status"] if "completion_status" in keys else "") or ""
        ),
        "certificate_hash": (
            (row["certificate_hash"] if "certificate_hash" in keys else "") or ""
        ),
    }


def _row_to_watcher_entry(row) -> dict:
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "turn": row["turn"],
        "verdict": row["verdict"],
        "score": row["score"],
        "reasoning": row["reasoning"],
        "action": row["action"],
        "nudge_message": row["nudge_message"],
        "human_alert": row["human_alert"],
        "timestamp": row["timestamp"],
    }


def _row_to_message(row) -> dict:
    return {
        "message_id": row["message_id"],
        "session_id": row["session_id"],
        "turn": row["turn"],
        "actor": row["actor"],
        "content": row["content"],
        "routing_tag": row["routing_tag"],
        "routing_target": row["routing_target"],
        "routing_inferred": bool(row["routing_inferred"]),
        "routing_note": (row["routing_note"] if "routing_note" in row.keys() else "") or "",
        "timestamp": row["timestamp"],
    }
