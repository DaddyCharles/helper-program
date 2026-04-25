"""Direct Anthropic API client — replaces the old browser_bridge.

Each actor maintains its own conversation history (list of role/content dicts).
Per turn we append the incoming message as a user message, call the API, and
append the assistant reply.

Phase 1 upgrades:
  - Prompt caching: cache_control on the system prompt and the first user
    message in the actor's history (which carries the build-document text).
  - Beta headers: prompt-caching-2024-07-31 + token-efficient-tools-2025-02-19.
  - send_message returns (reply, usage) so callers can track cost & cache hits.
"""

import asyncio
import json
import logging
import time as _time
from copy import deepcopy
from typing import Awaitable, Callable

import httpx

from anthropic import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncAnthropic,
)

# Explicit per-phase HTTP timeouts so a stale connection or slow DNS can't
# silently hang the whole session loop. The SDK default is generous; we
# tighten connect/write/pool while leaving read long enough for big streams.
# An APITimeoutError surfaces as LLMError(kind="timeout"), which the session
# loop already maps to a "turn_timeout" actionable error state.
_HTTP_TIMEOUT = httpx.Timeout(connect=15.0, read=600.0, write=30.0, pool=15.0)

logger = logging.getLogger(__name__)

# Overnight-build resilience: auto-retry transient 429 (rate limit) and
# 529 (overloaded) responses. The fixed schedule below is a fallback —
# whenever the 429 response carries a Retry-After header we honor that
# value exactly (Anthropic tells us precisely when the bucket refills, so
# fixed 10/20/30s waits are strictly worse). The schedule's length still
# caps total attempts at 1 + len(RETRY_DELAYS_SECONDS).
RETRY_STATUSES = {429, 503, 529}  # N2: 503 = Anthropic maintenance/unavailable
RETRY_DELAYS_SECONDS = (10, 20, 30, 60, 120)  # N2: 5 attempts (was 3) so maintenance windows ride through
RETRY_AFTER_MAX_SECONDS = 120  # safety clamp on a server-supplied wait

# G2 — network-blip retry policy. Connection errors and timeouts are treated
# as network flakiness and retried silently with long waits. Ten attempts at
# 30s each gives a 5-minute recovery window before the session gives up —
# well inside the patience band for an overnight build. Fires the maintenance
# notice on the 3rd consecutive blip so the operator sees "network unstable,
# build continuing" in Discord rather than wondering why the dashboard stalled.
_BLIP_RETRY_MAX_ATTEMPTS = 10
_BLIP_RETRY_WAIT_SECONDS = 30

# G2 — 500/502/504 server errors get their own slower retry schedule.
# Distinct from rate-limit 429/503: these are server-side fires, not bucket
# refills, so waiting longer between attempts is the right tradeoff.
_SERVER_RETRY_STATUSES = {500, 502, 504}
_SERVER_RETRY_MAX_ATTEMPTS = 5
_SERVER_RETRY_WAIT_SECONDS = 60

# N1 — context-window guard. Sonnet/Opus 4.x take 200k tokens; we trim well
# below that to leave room for output + safety margin. ~4 chars/token is the
# standard rough rule.
_CONTEXT_TRIM_TRIGGER_TOKENS = 180_000
_CONTEXT_KEEP_RECENT_TURNS = 10
_CHARS_PER_TOKEN = 4

# IMP 1 — 200K token trap. Sonnet/Opus bill any call >200K at the doubled
# "1M context" rate (input ~2x, output ~2x). The thresholds below escalate
# from log-only -> forced trim + dashboard banner -> hard cap.
_TOKEN_WARN_THRESHOLD = 150_000        # log a warning; still send the call
_TOKEN_FORCE_TRIM_THRESHOLD = 190_000  # aggressive trim + dashboard warning
_TOKEN_HARD_CAP = 195_000              # never send a call above this

# Recent turns preserved after a FORCE trim. Lower than N1's
# _CONTEXT_KEEP_RECENT_TURNS because we're in danger zone and can afford
# to drop more history to get well under 200K.
_FORCE_TRIM_KEEP_RECENT_TURNS = 6

# N5 — if the stream hasn't produced its first token in this many seconds,
# we treat it as a hung connection (distinct from a slow response) and
# cancel/retry. The whole-call timeout still lives in _HTTP_TIMEOUT.read.
_FIRST_TOKEN_TIMEOUT_SECONDS = 120.0


def _estimate_tokens(messages: list[dict], system_prompt: str = "") -> int:
    """N1: very rough token estimate via JSON length / 4. Good enough for a
    "should we trim?" decision; we don't need the exact number."""
    try:
        return (len(json.dumps(messages, default=str)) + len(system_prompt or "")) // _CHARS_PER_TOKEN
    except Exception:
        return 0


def _trim_history_for_context(
    messages: list[dict],
    system_prompt: str = "",
    trace_pfx: str = "",
) -> tuple[list[dict], list[dict]]:
    """N1: if estimated tokens exceed 180k, drop OLD history turns while
    keeping the first message (carries doc text) and the last 10 turns.

    The first message in each actor's history is the build-document turn —
    dropping it would lose the spec. The recent N turns carry the live
    state. Everything in between is the trimmable middle.

    Returns (trimmed_messages, dropped_messages). dropped_messages is empty
    when no trim occurred — callers use it to summarise dropped content
    into session notes so Claude One's earlier decisions aren't lost.
    """
    if not messages or len(messages) <= _CONTEXT_KEEP_RECENT_TURNS + 1:
        return messages, []
    est_before = _estimate_tokens(messages, system_prompt)
    if est_before <= _CONTEXT_TRIM_TRIGGER_TOKENS:
        return messages, []

    head = messages[:1]
    tail = messages[-_CONTEXT_KEEP_RECENT_TURNS:]
    middle = messages[1:-_CONTEXT_KEEP_RECENT_TURNS]
    dropped: list[dict] = []
    # Drop oldest middle entries one by one until estimate fits.
    while middle and _estimate_tokens(head + middle + tail, system_prompt) > _CONTEXT_TRIM_TRIGGER_TOKENS:
        dropped.append(middle.pop(0))
    trimmed = head + middle + tail
    est_after = _estimate_tokens(trimmed, system_prompt)
    logger.warning(
        "%s Context trimmed from ~%dk to ~%dk tokens to fit context window "
        "(dropped %d middle turns, kept first + last %d)",
        trace_pfx, est_before // 1000, est_after // 1000,
        len(dropped), _CONTEXT_KEEP_RECENT_TURNS,
    )
    return trimmed, dropped


async def _guard_200k_token_trap(
    messages: list[dict],
    system_prompt: str,
    trace_pfx: str,
    session_id: str | None,
) -> list[dict]:
    """IMP 1 — keep request token count well under 200K to avoid the
    doubled-rate '1M context' tier.

    Escalation:
      - >= 150K: log only (still send the call).
      - >= 190K: force-trim to the last _FORCE_TRIM_KEEP_RECENT_TURNS turns
                 (preserving messages[0] — the cached doc anchor) AND emit
                 a dashboard warning so the operator sees it immediately.
      - >= 195K after forced trim: raise LLMError('context_over_cap') —
                 we refuse to send a call that would bill at the 2x rate.
    """
    est = _estimate_tokens(messages, system_prompt)
    if est < _TOKEN_WARN_THRESHOLD:
        return messages

    if est < _TOKEN_FORCE_TRIM_THRESHOLD:
        logger.warning(
            "%s Approaching 200K token threshold (est=%dK) — monitor for cost doubling",
            trace_pfx, est // 1000,
        )
        return messages

    # >= 190K: force-trim + dashboard warning.
    logger.warning(
        "%s Context at %dK tokens — force-trimming to avoid 200K cost-doubling tier",
        trace_pfx, est // 1000,
    )
    if _context_pressure_notice is not None and session_id:
        try:
            await _context_pressure_notice(
                session_id,
                "warning",
                est,
                "Context approaching 200K token limit — trimming to avoid cost doubling",
            )
        except Exception as notice_exc:
            logger.warning("context_pressure_notice failed: %s", notice_exc)

    if len(messages) > _FORCE_TRIM_KEEP_RECENT_TURNS + 1:
        head = messages[:1]
        tail = messages[-_FORCE_TRIM_KEEP_RECENT_TURNS:]
        messages = head + tail
        est = _estimate_tokens(messages, system_prompt)
        logger.info(
            "%s force-trim kept first + last %d turns, now ~%dK tokens",
            trace_pfx, _FORCE_TRIM_KEEP_RECENT_TURNS, est // 1000,
        )

    # >= 195K after forced trim: a single turn is large enough that even
    # keeping only the first message + a few recent turns can't get under
    # the cap. Refuse to send the call rather than pay the 2x rate.
    if est >= _TOKEN_HARD_CAP:
        if _context_pressure_notice is not None and session_id:
            try:
                await _context_pressure_notice(
                    session_id,
                    "critical",
                    est,
                    f"Context still over 195K after trim ({est // 1000}K) — refusing to send to avoid cost doubling",
                )
            except Exception as notice_exc:
                logger.warning("context_pressure_notice failed: %s", notice_exc)
        raise LLMError(
            f"Context at {est // 1000}K tokens exceeds hard cap "
            f"({_TOKEN_HARD_CAP // 1000}K) — refusing to send to avoid "
            f"2x billing tier.",
            kind="context_over_cap",
        )

    return messages


# Hook fired whenever _trim_history_for_context drops messages mid-conversation.
# session_manager registers a handler on startup that appends a summary of the
# dropped messages to the session notes file — so Claude One's earlier
# decisions are summarised rather than truly lost.
ContextTrimHookFn = Callable[[str, str, list[dict]], Awaitable[None]] | None
_context_trim_hook: ContextTrimHookFn = None


def set_context_trim_hook(fn: ContextTrimHookFn) -> None:
    global _context_trim_hook
    _context_trim_hook = fn


# IMP 1 — context-pressure notice. Fires when we cross the 190K force-trim
# threshold (severity="warning") or the 195K hard-cap (severity="critical").
# session_manager registers a handler that forwards to the dashboard via
# WebSocket; callers without a handler just log and proceed.
#   fn(session_id, severity, token_estimate, message)
ContextPressureNoticeFn = Callable[[str, str, int, str], Awaitable[None]] | None
_context_pressure_notice: ContextPressureNoticeFn = None


def set_context_pressure_notice(fn: ContextPressureNoticeFn) -> None:
    global _context_pressure_notice
    _context_pressure_notice = fn


# FIX 2 — per-session cache-hit accumulator. session_manager registers a
# handler on startup that folds each call's cache_read / input totals into
# info["cache_totals"] so the session's rolling hit rate can be surfaced in
# BUILD-CERTIFICATE.md, the dashboard, and /analytics.
CacheAccumulatorFn = Callable[[str, int, int], None] | None
_session_cache_accumulator: CacheAccumulatorFn = None


def set_cache_accumulator(fn: CacheAccumulatorFn) -> None:
    global _session_cache_accumulator
    _session_cache_accumulator = fn


# FIX 4 — cost attribution. Each Anthropic call is tagged with one of these
# categories so the session's spend can be broken down:
#   - coordination: Claude One ↔ Claude Code routing/build-loop turns
#   - verification: post-build audits, quality gate, test-summary calls
#   - analysis: pre-build doc scoring, watcher sweeps, complexity ratings
# Callers that don't pass an explicit category land in "coordination" (the
# build-loop default), so untagged callers are accounted for correctly.
COST_CATEGORIES = ("coordination", "verification", "analysis")
CostAttrFn = Callable[[str, str, float], None] | None
_session_cost_attributor: CostAttrFn = None


def set_cost_attributor(fn: CostAttrFn) -> None:
    global _session_cost_attributor
    _session_cost_attributor = fn

# Minimum spacing between consecutive Anthropic calls. Smooths bursts when
# multiple sessions fire turns simultaneously. The lock is lazy-initialized
# because asyncio.Lock binds to the running event loop at construction time.
# Bumped from 200ms -> 1000ms: at 1 RPS = 60 RPM we're nowhere near the
# 1000 RPM ceiling, but the wider gap means a 10-turn parallel-session burst
# spreads across 10s instead of 2s — far less likely to trip the per-second
# input-token bucket that drives most of our 429s.
_MIN_CALL_SPACING_SECONDS = 1.0
_last_call_time: float = 0.0
_call_lock: asyncio.Lock | None = None

# Adaptive throttle — set by _record_rate_limit_headers() after each
# successful call based on remaining-token headroom. Consumed by
# _throttle_call() on the NEXT call, so we slow down BEFORE we hit the wall
# rather than recovering after a 429. Bands:
#   >= 50% remaining: 0s extra (full speed)
#   20% – 50%       : 0s extra (still healthy)
#   5%  – 20%       : 2s extra
#   < 5%            : 10s extra
_adaptive_extra_delay: float = 0.0


def _read_rate_limit_headers(headers) -> dict:
    """Parse Anthropic rate-limit headers into a normalised snapshot.

    Anthropic returns these on every Messages response:
      anthropic-ratelimit-tokens-limit
      anthropic-ratelimit-tokens-remaining
      anthropic-ratelimit-tokens-reset    (RFC 3339 timestamp — unused here)
    Returns {} on missing/non-numeric headers; otherwise returns
      {tokens_remaining, tokens_limit, tokens_remaining_pct}.
    Pure parse — no side effects. Callers that also want to update the
    adaptive throttle should use _record_rate_limit_headers().
    """
    if not headers:
        return {}
    try:
        # httpx.Headers is case-insensitive; .get() works for both dict and
        # Headers. Defensive: cast to int through float to tolerate "0.0".
        remaining_raw = headers.get("anthropic-ratelimit-tokens-remaining")
        limit_raw = headers.get("anthropic-ratelimit-tokens-limit")
        if remaining_raw is None or limit_raw is None:
            return {}
        remaining = int(float(remaining_raw))
        limit = int(float(limit_raw))
    except (ValueError, TypeError):
        return {}
    if limit <= 0:
        return {}
    return {
        "tokens_remaining": remaining,
        "tokens_limit": limit,
        "tokens_remaining_pct": remaining / limit,
    }


def _record_rate_limit_headers(headers) -> dict:
    """Read headers, update the adaptive delay, and return the parsed snapshot.

    The snapshot is used by send_message() to attach token-headroom fields
    onto the per-call usage dict, which lets session_manager fire its
    proactive Opus->Sonnet switch *before* the next call hits a 429.
    Robust to missing/non-numeric headers — returns {} on parse failure.
    """
    global _adaptive_extra_delay
    snap = _read_rate_limit_headers(headers)
    if not snap:
        return {}
    remaining = snap["tokens_remaining"]
    limit = snap["tokens_limit"]
    pct = snap["tokens_remaining_pct"]
    if pct < 0.05:
        new_delay = 10.0
        if _adaptive_extra_delay != new_delay:
            logger.warning(
                "Adaptive throttle: <5%% tokens remaining (%d/%d) — adding 10s gap",
                remaining, limit,
            )
    elif pct < 0.20:
        new_delay = 2.0
        if _adaptive_extra_delay != new_delay:
            logger.info(
                "Adaptive throttle: <20%% tokens remaining (%d/%d) — adding 2s gap",
                remaining, limit,
            )
    else:
        new_delay = 0.0
        if _adaptive_extra_delay != new_delay:
            logger.info(
                "Adaptive throttle: %d%% tokens remaining (%d/%d) — back to full speed",
                int(pct * 100), remaining, limit,
            )
    _adaptive_extra_delay = new_delay
    return snap


def _parse_retry_after(exc: APIStatusError) -> int | None:
    """Pull a seconds value out of a 429 response's Retry-After header.

    Returns None if the header is missing/unparseable so the caller can fall
    back to its default schedule. Clamped to [1, RETRY_AFTER_MAX_SECONDS] so
    a misbehaving upstream can't park us for an hour.
    """
    try:
        resp = getattr(exc, "response", None)
        if resp is None:
            return None
        headers = getattr(resp, "headers", None)
        if not headers:
            return None
        ra = headers.get("retry-after")
        if ra is None:
            return None
        # Anthropic returns integer seconds; tolerate stringy floats too.
        seconds = int(float(ra))
    except Exception:
        return None
    if seconds < 1:
        return 1
    if seconds > RETRY_AFTER_MAX_SECONDS:
        return RETRY_AFTER_MAX_SECONDS
    return seconds


async def _throttle_call() -> None:
    """Block until at least _MIN_CALL_SPACING_SECONDS has passed since the
    last call across all sessions, plus any adaptive delay set by the prior
    call's rate-limit headers. Updates the timestamp atomically so two
    concurrent coroutines can't both see a stale value during a sleep."""
    global _last_call_time, _call_lock
    if _call_lock is None:
        _call_lock = asyncio.Lock()
    async with _call_lock:
        now = _time.monotonic()
        elapsed = now - _last_call_time
        # Floor wait = the static spacing; adaptive gap stacks on top so the
        # combined effect is at least both. Adaptive is one-shot — consumed
        # here, then the next successful call resets it via the headers.
        required = max(_MIN_CALL_SPACING_SECONDS, _adaptive_extra_delay)
        if elapsed < required:
            await asyncio.sleep(required - elapsed)
        _last_call_time = _time.monotonic()

# Optional hook — session_manager wires this up so the dashboard can show a
# "rate limited, retrying" banner without llm_client importing from there.
RateLimitNoticeFn = Callable[[int, int], Awaitable[None]]  # (attempt, wait_seconds)
_rate_limit_notice: RateLimitNoticeFn | None = None


def set_rate_limit_notice(fn: RateLimitNoticeFn | None) -> None:
    """Register an async callback invoked before each retry sleep.

    fn(attempt, wait_seconds) — attempt is 1-based; callback must not raise.
    """
    global _rate_limit_notice
    _rate_limit_notice = fn


# Optional hook — fired once when we fall back from Opus to Sonnet because
# the user's Opus rate limit is 0. session_manager wires this to the dashboard.
ModelFallbackNoticeFn = Callable[[str, str], Awaitable[None]]  # (orig, fallback)
_model_fallback_notice: ModelFallbackNoticeFn | None = None


def set_model_fallback_notice(fn: ModelFallbackNoticeFn | None) -> None:
    """Register an async callback invoked when an Opus call falls back to Sonnet."""
    global _model_fallback_notice
    _model_fallback_notice = fn


# N2 — Discord ping hook fired on the 3rd retry of a 429/503 storm so the
# operator knows we're riding out an Anthropic incident rather than silently
# hanging. session_manager wires this; signature mirrors set_rate_limit_notice.
MaintenanceNoticeFn = Callable[[int, int], Awaitable[None]]  # (status_code, attempt)
_maintenance_notice: MaintenanceNoticeFn | None = None


def set_maintenance_notice(fn: MaintenanceNoticeFn | None) -> None:
    """Register an async callback fired on the 3rd consecutive retryable
    failure (429/503). Used to ping Discord that Anthropic may be down."""
    global _maintenance_notice
    _maintenance_notice = fn


# FIX 2 — Discord ping hook fired when Anthropic returns "model deprecated /
# not found / decommissioned" and we auto-fall-back to Sonnet. The signature
# is (original_model, fallback_model) so the operator knows which pin to
# update in Settings.
ModelDeprecationNoticeFn = Callable[[str, str], Awaitable[None]]
_model_deprecation_notice: ModelDeprecationNoticeFn | None = None


def set_model_deprecation_notice(fn: ModelDeprecationNoticeFn | None) -> None:
    global _model_deprecation_notice
    _model_deprecation_notice = fn


def _looks_like_model_deprecated(exc: APIStatusError) -> bool:
    """FIX 2: 404 or a 400 whose message names the model + deprecated/not-found/decommissioned."""
    code = getattr(exc, "status_code", None)
    msg = (str(exc) or "").lower()
    if code == 404 and "model" in msg:
        return True
    if code in (400, 404):
        return "model" in msg and any(
            k in msg for k in (
                "deprecated", "not found", "does not exist",
                "decommission", "no longer supported", "unknown",
            )
        )
    return False


def _extract_bad_beta_header(exc: APIStatusError, current_headers: str) -> str | None:
    """FIX 4: pull the offending beta header name out of an Anthropic 400.

    Anthropic's error text looks like: 'invalid beta header: foo-2025-...'
    or '...beta header "foo-..." is not enabled / deprecated...'. We match
    each currently-configured header against the error text; first hit wins.
    Returns None if no current header is implicated.
    """
    if (getattr(exc, "status_code", None) or 0) != 400:
        return None
    msg = (str(exc) or "").lower()
    if "beta" not in msg and "anthropic-beta" not in msg:
        return None
    for h in (current_headers or "").split(","):
        h = h.strip()
        if h and h.lower() in msg:
            return h
    return None


SONNET_FALLBACK_MODEL = "claude-sonnet-4-6"

DEFAULT_MODEL = "claude-sonnet-4-6"
MAX_TOKENS = 8096

# U1/U2/U4 — Haiku is the smallest, cheapest tier. Used for
# pre-delegation tasks: decomposing docs into a task list, classifying
# tasks as simple/complex, summarising conversation history. Routinely
# costs $0.001 per call.
HAIKU_MODEL = "claude-haiku-4-5-20251001"

# Per-million-token pricing by model family. cache_read is
# billed separately from input_tokens. cache_write_5m is
# 1.25x input; cache_write_1h is 2x input.
_MODEL_PRICING = {
    "opus": {
        "input": 15.00,
        "output": 75.00,
        "cache_write_5m": 18.75,
        "cache_write_1h": 30.00,
        "cache_read": 1.50,
    },
    "sonnet": {
        "input": 3.00,
        "output": 15.00,
        "cache_write_5m": 3.75,
        "cache_write_1h": 6.00,
        "cache_read": 0.30,
    },
    "haiku": {
        "input": 1.00,
        "output": 5.00,
        "cache_write_5m": 1.25,
        "cache_write_1h": 2.00,
        "cache_read": 0.10,
    },
}

def _pricing_for_model(model_id: str) -> dict:
    """Return the pricing dict for a given model ID. Defaults
    to Sonnet if the family can't be identified (safer than
    Opus overcount or Haiku undercount)."""
    m = (model_id or "").lower()
    if "opus" in m:
        return _MODEL_PRICING["opus"]
    if "haiku" in m:
        return _MODEL_PRICING["haiku"]
    return _MODEL_PRICING["sonnet"]

# Backwards compatibility — some callers may still read these.
# They now reflect Sonnet (the default) but are not used by
# _compute_cost directly.
PRICE_INPUT_PER_M = _MODEL_PRICING["sonnet"]["input"]
PRICE_OUTPUT_PER_M = _MODEL_PRICING["sonnet"]["output"]
PRICE_CACHE_WRITE_PER_M = _MODEL_PRICING["sonnet"]["cache_write_5m"]
PRICE_CACHE_READ_PER_M = _MODEL_PRICING["sonnet"]["cache_read"]

_BETA_HEADERS = "token-efficient-tools-2025-02-19,prompt-caching-2024-07-31,extended-cache-ttl-2025-04-11"


class LLMError(Exception):
    """Raised when an Anthropic API call fails. `status_code` is the HTTP
    status when the server responded, otherwise None (network/client error).

    `kind` is a coarse category the session loop can map to an error status:
      - "status"  : APIStatusError (HTTP error from the API)
      - "timeout" : APITimeoutError (server didn't respond in time)
      - "connection" : APIConnectionError
      - "empty"   : API returned no text
      - "other"   : anything else
    """

    def __init__(self, message: str, status_code: int | None = None, kind: str = "other"):
        super().__init__(message)
        self.status_code = status_code
        self.kind = kind


def _compute_cost(usage: dict, model_id: str = "") -> dict:
    """Add cost fields to a usage dict (in-place safe — returns the same dict).

    Pricing is looked up via ``_pricing_for_model(model_id)``. When
    ``model_id`` is omitted, Sonnet pricing is used as a conservative
    fallback (matches old hardcoded behaviour — safer than Opus overcount
    or Haiku undercount).

    cache_write pricing assumes 1h TTL by default (patches 1-3 set
    ``"ttl": "1h"`` on every cache_control literal in this module). A
    caller that opts out of extended TTL can set
    ``usage["cache_ttl"] = "5m"`` before calling to get the cheaper rate.
    """
    inp = usage.get("input_tokens", 0) or 0
    out = usage.get("output_tokens", 0) or 0
    cw = usage.get("cache_write_tokens", 0) or 0
    cr = usage.get("cache_read_tokens", 0) or 0

    price = _pricing_for_model(model_id)
    cw_key = "cache_write_5m" if usage.get("cache_ttl") == "5m" else "cache_write_1h"

    input_cost = inp / 1_000_000 * price["input"]
    output_cost = out / 1_000_000 * price["output"]
    cache_write_cost = cw / 1_000_000 * price[cw_key]
    cache_read_cost = cr / 1_000_000 * price["cache_read"]
    total = input_cost + output_cost + cache_write_cost + cache_read_cost
    # "Saved by cache" — cache reads vs. what they would have cost as full input.
    saved = cr / 1_000_000 * (price["input"] - price["cache_read"])

    usage["input_cost_usd"] = round(input_cost, 6)
    usage["output_cost_usd"] = round(output_cost, 6)
    usage["cache_write_cost_usd"] = round(cache_write_cost, 6)
    usage["cache_read_cost_usd"] = round(cache_read_cost, 6)
    usage["total_cost_usd"] = round(total, 6)
    usage["saved_by_cache_usd"] = round(saved, 6)
    return usage


def _prepare_messages_with_cache(messages: list[dict]) -> list[dict]:
    """Return a copy of messages with TWO cache breakpoints:
      1. messages[0]   — stable doc anchor
      2. messages[-2]  — most recent assistant reply

    Anthropic caches backward from each breakpoint. #1 keeps
    the doc hot. #2 keeps the growing history hot so turn N+1
    cache-hits on everything up to turn N's reply.
    """
    if not messages:
        return messages
    out = [dict(m) for m in messages]

    # Breakpoint 1: messages[0]
    first = dict(out[0])
    content = first.get("content")
    if isinstance(content, str):
        first["content"] = [{
            "type": "text",
            "text": content,
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        }]
    elif isinstance(content, list) and content:
        new_content = [dict(b) for b in content]
        for b in new_content:
            if b.get("type") == "text":
                b["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
                break
        first["content"] = new_content
    out[0] = first

    # Breakpoint 2: messages[-2] — skip if history too short
    if len(out) >= 3:
        idx = len(out) - 2
        target = dict(out[idx])
        tcontent = target.get("content")
        if isinstance(tcontent, str):
            target["content"] = [{
                "type": "text",
                "text": tcontent,
                "cache_control": {"type": "ephemeral", "ttl": "1h"},
            }]
        elif isinstance(tcontent, list) and tcontent:
            new_tcontent = [dict(b) for b in tcontent]
            for b in reversed(new_tcontent):
                if b.get("type") == "text":
                    b["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
                    break
            target["content"] = new_tcontent
        out[idx] = target

    return out


# ── OPT 1 — Cache keepalive ──────────────────────────────────────────────
# Anthropic reduced prompt-cache TTL from 60 min to 5 min in early 2026.
# Between turns that take longer than 5 min the cache expires and the next
# real turn pays full input price for the system prompt + doc content
# (~90% more expensive than the cached path). The keepalive pings the same
# system prompt every 4 min with max_tokens=1 so the TTL keeps getting
# reset. Per-ping cost is ~$0.0001; savings on a slow build can be 30-60%
# of cache-miss cost.
class CacheKeepalive:
    """Background asyncio task that refreshes the prompt-cache TTL.

    Usage:
        ka = CacheKeepalive(api_key, system_prompt, model, session_id=sid)
        ka.start()
        # later, whenever the system prompt changes:
        ka.update_system_prompt(new_prompt)
        # on session stop/complete/error:
        await ka.stop()
    """

    _DEFAULT_INTERVAL_SECONDS = 240  # 4 min — inside the 5-min TTL window

    def __init__(
        self,
        api_key: str,
        system_prompt: str,
        model: str | None = None,
        session_id: str | None = None,
        interval_seconds: int = _DEFAULT_INTERVAL_SECONDS,
    ):
        self.api_key = api_key
        self.system_prompt = system_prompt or ""
        self.model = (model or DEFAULT_MODEL)
        self.session_id = session_id
        self.interval = max(60, int(interval_seconds))
        self._task: "asyncio.Task | None" = None
        self._stop_event: "asyncio.Event | None" = None
        self._ping_count = 0
        self._fail_count = 0

    def update_system_prompt(self, system_prompt: str) -> None:
        """Swap in the current system prompt so the next ping matches the
        cache key used by real turns. Called by session_manager whenever the
        prompt it feeds send_message changes (e.g. per-turn recomposition)."""
        self.system_prompt = system_prompt or ""

    def update_model(self, model: str) -> None:
        if model:
            self.model = model

    def start(self) -> None:
        if not self.api_key:
            logger.info(
                "CacheKeepalive: no API key — keepalive disabled (session=%s)",
                self.session_id,
            )
            return
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run())
        logger.info(
            "CacheKeepalive: started (session=%s, interval=%ds, model=%s)",
            self.session_id, self.interval, self.model,
        )

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        logger.info(
            "CacheKeepalive: stopped (session=%s, pings=%d, failures=%d)",
            self.session_id, self._ping_count, self._fail_count,
        )
        self._task = None

    async def _run(self) -> None:
        assert self._stop_event is not None
        # First sleep BEFORE first ping — no point pinging immediately after
        # session start when the first real turn will fire in seconds anyway.
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.interval)
                return  # stop() was called
            except asyncio.TimeoutError:
                pass  # interval elapsed, time to ping
            if self._stop_event.is_set():
                return
            if not self.system_prompt:
                # Nothing to keep warm yet — wait another interval for the
                # first real turn to populate the prompt.
                continue
            try:
                await self._ping()
                self._ping_count += 1
            except asyncio.CancelledError:
                return
            except Exception as e:
                self._fail_count += 1
                logger.warning(
                    "CacheKeepalive: ping failed (session=%s, fails=%d): %s",
                    self.session_id, self._fail_count, e,
                )

    async def _ping(self) -> None:
        """Issue a minimal request that re-reads the cached system prompt.

        The request uses max_tokens=1 so output cost is essentially zero.
        We don't care about the reply — we care that the server re-loaded
        the cache entry, which resets its TTL.
        """
        client = AsyncAnthropic(api_key=self.api_key, timeout=_HTTP_TIMEOUT)
        system_param = [{
            "type": "text",
            "text": self.system_prompt,
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        }]
        try:
            await client.messages.create(
                model=self.model,
                max_tokens=1,
                system=system_param,
                messages=[{"role": "user", "content": "."}],
                extra_headers={"anthropic-beta": _BETA_HEADERS},
            )
        finally:
            # Best-effort close to not leak connections across pings.
            try:
                await client.close()
            except Exception:
                pass


def _trace_prefix(trace_id: str | None, actor: str) -> str:
    """5C: build the `[trace=<id> actor=<name>]` log prefix used on every
    Anthropic-related log line so a single turn can be grepped end-to-end.
    Falls back to just `[actor]` when trace_id is empty (test_api_key, etc.)."""
    if trace_id:
        return f"[trace={trace_id} actor={actor}]"
    return f"[actor={actor}]"


async def send_message(
    actor: str,
    messages: list[dict],
    system_prompt: str,
    api_key: str,
    model: str | None = None,
    on_token: Callable[[str], Awaitable[None]] | None = None,
    fast_mode: bool = False,
    trace_id: str | None = None,
    session_id: str | None = None,
    category: str = "coordination",
) -> tuple[str, dict]:
    """Send `messages` to Claude and return (reply_text, usage_dict).

    The usage dict carries token counts and computed USD costs:
      input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
      input_cost_usd, output_cost_usd, cache_write_cost_usd,
      cache_read_cost_usd, total_cost_usd, saved_by_cache_usd.

    Args:
        actor: Logical sender name, used only for logging.
        messages: Full conversation history for this actor — list of
            {"role": "user"|"assistant", "content": str}. The latest user
            message must already be appended.
        system_prompt: System prompt for the call (actor's persona + protocol).
        api_key: Anthropic API key.
        model: Model ID; falls back to DEFAULT_MODEL when blank.

    Raises:
        LLMError: API/network/empty-response failures.
    """
    if not api_key:
        raise LLMError(
            "No Anthropic API key configured. Add one in Settings.",
            status_code=None,
        )
    if not messages:
        raise LLMError(f"send_message called with no messages for {actor}")

    client = AsyncAnthropic(api_key=api_key, timeout=_HTTP_TIMEOUT)
    model_id = (model or "").strip() or DEFAULT_MODEL
    trace_pfx = _trace_prefix(trace_id, actor)

    # System: send as a list of blocks so we can attach cache_control.
    system_param = [{
        "type": "text",
        "text": system_prompt or "",
        "cache_control": {"type": "ephemeral", "ttl": "1h"},
    }] if system_prompt else []

    # OPT 2 — static-first ordering check. Contract for max cache hits:
    #   system (cached) -> messages[0] = doc content (cached) -> history -> current turn
    # messages[0] must be the stable doc-anchor user message. If a caller
    # ever accidentally prepends a history entry (role=assistant, or a short
    # dynamic user message) at position 0, we log it — the mis-ordered first
    # message invalidates the cache every turn and is a silent cost bleed.
    if messages and messages[0].get("role") != "user":
        logger.warning(
            "%s cache-order violation: messages[0].role=%r (expected 'user'). "
            "This invalidates prompt cache every turn — investigate caller.",
            trace_pfx, messages[0].get("role"),
        )

    # IMP 1 — 200K token trap protection. A call over 200K flips to the
    # doubled-rate "1M context" tier; a single such turn can silently
    # double a build's cost. We escalate:
    #   >= 150K  : log warning, send as-is
    #   >= 190K  : force trim to _FORCE_TRIM_KEEP_RECENT_TURNS + emit dashboard warning
    #   >= 195K  : hard cap — aggressive trim AND a second warning; if still
    #              over, raise LLMError rather than send.
    messages = await _guard_200k_token_trap(
        messages, system_prompt or "", trace_pfx, session_id
    )

    # N1: trim ancient history if the conversation is about to overflow the
    # context window. Done BEFORE prompt-cache annotation so the head we
    # cache is the same head we send.
    messages, _dropped_msgs = _trim_history_for_context(messages, system_prompt or "", trace_pfx)
    if _dropped_msgs and session_id and _context_trim_hook is not None:
        try:
            await _context_trim_hook(session_id, actor, _dropped_msgs)
        except Exception as e:
            logger.warning("%s context_trim_hook failed: %s", trace_pfx, e)

    cached_messages = _prepare_messages_with_cache(messages)

    # IMP 2 — stop sequences for Claude One. Once the coordinator has written
    # its routing tag the message is complete; anything after is unused
    # continuation. Stopping on the tag saves 10-15% of Claude One output
    # tokens. Applied ONLY to CLAUDE_ONE — Claude Code gets its replies via
    # the CLI, and Haiku helper calls (decompose/classify/summarise) don't
    # use routing tags so adding these sequences would be a no-op at best
    # and a premature-stop risk at worst.
    stop_sequences: list[str] | None = None
    if actor == "CLAUDE_ONE":
        stop_sequences = [
            "[TO:CLAUDE_CODE]\n",
            "[TO:HUMAN]\n",
            "[TO:CLAUDE_ONE]\n",
            "[DONE]\n",
        ]

    # Fast Mode: opt-in beta that asks the API for faster (more expensive)
    # output. Off by default — set in Settings panel → anthropic.fast_mode.
    # Fast Mode is OPUS-ONLY. Sending speed:"fast" or the fast-mode beta
    # header against Sonnet returns a 400 — silently ignore the flag when
    # the effective model isn't an Opus variant (also covers the post-fallback
    # case where the session was started on Opus and fell through to Sonnet).
    beta_headers = _BETA_HEADERS
    extra_body: dict = {}
    fast_mode_effective = bool(fast_mode) and model_id.startswith("claude-opus")
    if fast_mode and not fast_mode_effective:
        logger.info(
            "%s fast_mode requested but model is %s — ignoring (Opus-only feature)",
            trace_pfx, model_id,
        )
    if fast_mode_effective:
        beta_headers = beta_headers + ",fast-mode-2026-02-01"
        extra_body["speed"] = "fast"

    # Retry loop: transient 429/529 responses get honored via Retry-After when
    # the server provides it (falling back to our schedule when absent).
    # G2 extends this to handle:
    #   - connection errors / timeouts as "blips" (30s × 10 attempts)
    #   - 500/502/504 server errors (60s × 5 attempts)
    #   - 400/401/404 real errors — no retry, raise immediately
    # All three counters tick independently so a build that sees both rate
    # limits AND blips within one turn still gets the full retry budget for
    # each category. Cap is the sum of per-category budgets.
    resp = None
    rl_snapshot: dict = {}  # populated from response headers; used by usage attach
    max_attempts = 1 + len(RETRY_DELAYS_SECONDS)
    attempt_idx = 0          # rate-limit retry counter (429/503/529)
    blip_attempt = 0         # connection/timeout retry counter (G2)
    server_attempt = 0       # 500/502/504 retry counter (G2)
    wait_s = 0
    _global_cap = (
        max_attempts
        + _BLIP_RETRY_MAX_ATTEMPTS
        + _SERVER_RETRY_MAX_ATTEMPTS
    )
    _loop_count = 0
    while _loop_count < _global_cap:
        _loop_count += 1
        if wait_s > 0:
            logger.warning(
                "%s Rate limited — waiting %ds before retry %d/%d",
                trace_pfx, wait_s, attempt_idx, len(RETRY_DELAYS_SECONDS),
            )
            if _rate_limit_notice is not None:
                try:
                    await _rate_limit_notice(attempt_idx, wait_s)
                except Exception as notice_exc:
                    logger.warning("rate_limit_notice callback failed: %s", notice_exc)
            await asyncio.sleep(wait_s)
        # Smooth out micro-bursts when several sessions hit send simultaneously
        # AND apply any adaptive delay set by the prior call's headroom.
        await _throttle_call()
        try:
            stream_kwargs: dict = {
                "model": model_id,
                "max_tokens": MAX_TOKENS,
                "system": system_param,
                "messages": cached_messages,
                "extra_headers": {"anthropic-beta": beta_headers},
            }
            if stop_sequences:
                stream_kwargs["stop_sequences"] = stop_sequences
            if extra_body:
                stream_kwargs["extra_body"] = extra_body
            async with client.messages.stream(**stream_kwargs) as stream:
                # N5: hung-stream detection. If the first token doesn't arrive
                # within 120s, treat the connection as dead — cancel + retry.
                # We use a small async generator wrapper so only the *first*
                # iteration is timeout-bounded; subsequent chunks keep the
                # SDK's normal read timeout (could be a slow long answer).
                stream_iter = stream.text_stream.__aiter__()
                try:
                    first_chunk = await asyncio.wait_for(
                        stream_iter.__anext__(),
                        timeout=_FIRST_TOKEN_TIMEOUT_SECONDS,
                    )
                except StopAsyncIteration:
                    first_chunk = None
                except asyncio.TimeoutError as te:
                    logger.warning(
                        "%s First-token timeout after %ds — treating as hung stream",
                        trace_pfx, int(_FIRST_TOKEN_TIMEOUT_SECONDS),
                    )
                    raise LLMError(
                        f"Anthropic stream produced no tokens in "
                        f"{int(_FIRST_TOKEN_TIMEOUT_SECONDS)}s (first-token hang)",
                        kind="timeout",
                    ) from te
                if first_chunk is not None and on_token is not None:
                    try:
                        await on_token(first_chunk)
                    except Exception as cb_exc:
                        logger.warning("on_token callback failed: %s", cb_exc)
                async for text_chunk in stream_iter:
                    if on_token is not None and text_chunk:
                        try:
                            await on_token(text_chunk)
                        except Exception as cb_exc:
                            # A failing UI emit must not abort the stream.
                            logger.warning("on_token callback failed: %s", cb_exc)
                resp = await stream.get_final_message()
                # Pre-emptive throttle: update the adaptive delay NOW so the
                # next call (from anywhere in this process) is already paced
                # based on fresh headroom. Defensive — SDK internals may vary.
                # We also capture the parsed snapshot so send_message can
                # surface it on the per-call `usage` dict for session_manager's
                # proactive Opus->Sonnet switch.
                try:
                    rl_snapshot = _record_rate_limit_headers(
                        getattr(getattr(stream, "response", None), "headers", None)
                    )
                except Exception as hdr_exc:
                    logger.debug("rate-limit header read failed: %s", hdr_exc)
                    rl_snapshot = {}
            break
        except APIStatusError as e:
            # FIX 4 — invalid/deprecated beta header. Strip the offending one
            # and retry once at the same attempt index (no backoff, doesn't
            # consume a retry slot). Keeps us alive across silent header
            # deprecations without the operator having to redeploy.
            bad_hdr = _extract_bad_beta_header(e, beta_headers)
            if bad_hdr:
                kept = ",".join(
                    h.strip() for h in beta_headers.split(",")
                    if h.strip() and h.strip() != bad_hdr
                )
                logger.warning(
                    "%s Anthropic rejected beta header %r — removing and retrying",
                    trace_pfx, bad_hdr,
                )
                beta_headers = kept
                wait_s = 0
                continue

            # FIX 2 — model deprecated / not found / decommissioned. Switch
            # to Sonnet for the rest of this call and ping the operator.
            # Don't loop the fallback: if Sonnet itself errors we surface it.
            if _looks_like_model_deprecated(e) and model_id != SONNET_FALLBACK_MODEL:
                original_model = model_id
                model_id = SONNET_FALLBACK_MODEL
                logger.warning(
                    "%s Model %s deprecated/not-found — falling back to %s",
                    trace_pfx, original_model, SONNET_FALLBACK_MODEL,
                )
                if _model_deprecation_notice is not None:
                    try:
                        await _model_deprecation_notice(original_model, SONNET_FALLBACK_MODEL)
                    except Exception as notice_exc:
                        logger.warning("model_deprecation_notice failed: %s", notice_exc)
                # Strip Opus-only fast-mode bits if we were carrying them.
                if "extra_body" in stream_kwargs:
                    stream_kwargs["extra_body"].pop("speed", None)
                wait_s = 0
                continue

            # "Rate limit of 0" means the user's account simply isn't
            # provisioned for this model right now (common for Opus on lower
            # tiers or during regional capacity drops). Retrying Opus will
            # never succeed — immediately try Sonnet for this single turn.
            err_text = (str(e) or "").lower()
            is_opus_zero_rate = (
                e.status_code == 429
                and model_id.startswith("claude-opus")
                and "rate limit of 0" in err_text
            )
            if is_opus_zero_rate:
                original_model = model_id
                model_id = SONNET_FALLBACK_MODEL
                stream_kwargs["model"] = model_id
                # Fast Mode is Opus-only — Sonnet 400s on the `speed` param
                # and the fast-mode beta header. Strip both for the fallback.
                if "extra_body" in stream_kwargs:
                    stream_kwargs["extra_body"].pop("speed", None)
                    if not stream_kwargs["extra_body"]:
                        stream_kwargs.pop("extra_body")
                stream_kwargs["extra_headers"]["anthropic-beta"] = _BETA_HEADERS
                logger.warning(
                    "%s Opus rate limited — falling back to Sonnet "
                    "(usage.model will reflect the switch so callers can pin it)",
                    trace_pfx,
                )
                # NOTE: we no longer fire _model_fallback_notice here.
                # The caller (session_manager) detects the switch by comparing
                # the requested model to usage["model"] post-call, which lets
                # it update per-session state and emit a session-scoped banner.
                # Single immediate retry with Sonnet — no backoff, no further
                # fallback. If Sonnet also errors, surface it normally.
                try:
                    await _throttle_call()
                    async with client.messages.stream(**stream_kwargs) as stream:
                        async for text_chunk in stream.text_stream:
                            if on_token is not None and text_chunk:
                                try:
                                    await on_token(text_chunk)
                                except Exception as cb_exc:
                                    logger.warning("on_token callback failed: %s", cb_exc)
                        resp = await stream.get_final_message()
                        try:
                            rl_snapshot = _record_rate_limit_headers(
                                getattr(getattr(stream, "response", None), "headers", None)
                            )
                        except Exception as hdr_exc:
                            logger.debug("rate-limit header read failed: %s", hdr_exc)
                            rl_snapshot = {}
                    break
                except APIStatusError as e2:
                    msg = f"Sonnet fallback failed (HTTP {e2.status_code}): {e2.message}"
                    logger.warning("%s %s", trace_pfx, msg)
                    raise LLMError(msg, status_code=e2.status_code, kind="status") from e2
                except Exception as e2:
                    raise LLMError(
                        f"Sonnet fallback failed: {type(e2).__name__}: {e2}",
                    ) from e2
            if e.status_code in RETRY_STATUSES and (attempt_idx + 1) < max_attempts:
                # Transient — schedule the next retry. Prefer Retry-After when
                # the server provides it (exact bucket-refill time), otherwise
                # fall back to our static schedule.
                ra = _parse_retry_after(e)
                wait_s = ra if ra is not None else RETRY_DELAYS_SECONDS[attempt_idx]
                if ra is not None:
                    logger.info(
                        "[%s] Honoring Retry-After=%ds for attempt %d",
                        actor, ra, attempt_idx + 1,
                    )
                attempt_idx += 1
                # N2: on the 3rd retry of a 503/429 storm, ping Discord. By
                # this point we've already burned ~30s+ — likely an Anthropic
                # incident, not a transient blip.
                if attempt_idx == 3 and _maintenance_notice is not None:
                    try:
                        await _maintenance_notice(e.status_code or 0, attempt_idx)
                    except Exception as notice_exc:
                        logger.warning("maintenance_notice callback failed: %s", notice_exc)
                continue
            # G2 — 500/502/504 server errors. Distinct from 429/503 rate-limit
            # handling (slower, less frequent retries — server-side fires).
            if (
                e.status_code in _SERVER_RETRY_STATUSES
                and server_attempt < _SERVER_RETRY_MAX_ATTEMPTS
            ):
                server_attempt += 1
                wait_s = _SERVER_RETRY_WAIT_SECONDS
                logger.warning(
                    "%s Anthropic %d — server error, retry %d/%d in %ds",
                    trace_pfx, e.status_code, server_attempt,
                    _SERVER_RETRY_MAX_ATTEMPTS, wait_s,
                )
                if server_attempt == 3 and _maintenance_notice is not None:
                    try:
                        await _maintenance_notice(e.status_code or 0, server_attempt)
                    except Exception as notice_exc:
                        logger.warning("maintenance_notice callback failed: %s", notice_exc)
                continue
            # 400/401/404 and anything else with a status: real error — raise.
            msg = f"Anthropic API error (HTTP {e.status_code}): {e.message}"
            logger.warning("%s %s", trace_pfx, msg)
            raise LLMError(msg, status_code=e.status_code, kind="status") from e
        except APITimeoutError as e:
            # G2 — treat timeouts as network blips. Wait 30s and retry silently
            # up to 10x. The session loop never sees these unless all blips
            # are exhausted.
            if blip_attempt < _BLIP_RETRY_MAX_ATTEMPTS:
                blip_attempt += 1
                wait_s = _BLIP_RETRY_WAIT_SECONDS
                logger.warning(
                    "%s Anthropic timeout — blip retry %d/%d in %ds",
                    trace_pfx, blip_attempt, _BLIP_RETRY_MAX_ATTEMPTS, wait_s,
                )
                if blip_attempt == 3 and _maintenance_notice is not None:
                    try:
                        await _maintenance_notice(0, blip_attempt)
                    except Exception as notice_exc:
                        logger.warning("maintenance_notice callback failed: %s", notice_exc)
                continue
            raise LLMError(
                f"Anthropic API timed out after {blip_attempt} retries: {e}",
                kind="timeout",
            ) from e
        except APIConnectionError as e:
            # G2 — connection errors are also blips.
            if blip_attempt < _BLIP_RETRY_MAX_ATTEMPTS:
                blip_attempt += 1
                wait_s = _BLIP_RETRY_WAIT_SECONDS
                logger.warning(
                    "%s Anthropic connection error — blip retry %d/%d in %ds: %s",
                    trace_pfx, blip_attempt, _BLIP_RETRY_MAX_ATTEMPTS, wait_s, e,
                )
                if blip_attempt == 3 and _maintenance_notice is not None:
                    try:
                        await _maintenance_notice(0, blip_attempt)
                    except Exception as notice_exc:
                        logger.warning("maintenance_notice callback failed: %s", notice_exc)
                continue
            raise LLMError(
                f"Anthropic API connection failed after {blip_attempt} retries: {e}",
                kind="connection",
            ) from e
        except Exception as e:
            raise LLMError(f"Anthropic API call failed: {type(e).__name__}: {e}") from e
    if resp is None:
        # All retries exhausted on a retryable status.
        raise LLMError(
            f"Anthropic rate-limited for >{sum(RETRY_DELAYS_SECONDS)}s "
            f"across {len(RETRY_DELAYS_SECONDS)} retries — giving up.",
            status_code=429,
            kind="status",
        )

    text_parts: list[str] = []
    for block in resp.content:
        if getattr(block, "type", "") == "text":
            text_parts.append(block.text)
    reply = "".join(text_parts).strip()
    if not reply:
        raise LLMError(f"Anthropic returned empty content for {actor}", kind="empty")

    # IMP 2 — when a stop_sequence fires, Anthropic does NOT include the
    # matched sequence in the output. Downstream routing (in session_manager)
    # scans the reply for tags like [TO:CLAUDE_CODE] / [DONE] — without this
    # fix-up, Claude One's turn would look untagged and get rerouted back to
    # itself. Append the matched sequence so the reply shape matches what
    # session_manager expects.
    _early_stop_seq = getattr(resp, "stop_sequence", None)
    if (
        stop_sequences
        and getattr(resp, "stop_reason", "") == "stop_sequence"
        and isinstance(_early_stop_seq, str)
        and _early_stop_seq
    ):
        reply = reply.rstrip() + "\n" + _early_stop_seq.rstrip()
        logger.debug(
            "%s stop_sequence triggered: restored tag %r to reply",
            trace_pfx, _early_stop_seq.strip(),
        )

    # N4: response truncation detection. If the model hit max_tokens we make
    # ONE follow-up call asking it to continue, then merge. We don't loop
    # repeatedly — a runaway continuation chain would burn tokens silently.
    # Failures during continuation are non-fatal: we keep the original reply.
    stop_reason = getattr(resp, "stop_reason", "") or ""
    if stop_reason == "max_tokens":
        logger.warning(
            "%s Response truncated at max_tokens (%d) — making one continuation call",
            trace_pfx, MAX_TOKENS,
        )
        try:
            cont_messages = list(cached_messages) + [
                {"role": "assistant", "content": reply},
                {
                    "role": "user",
                    "content": "[TRUNCATED — response was cut off. Please continue from where you left off.]",
                },
            ]
            cont_kwargs = dict(stream_kwargs)
            cont_kwargs["messages"] = cont_messages
            await _throttle_call()
            cont_text_parts: list[str] = []
            async with client.messages.stream(**cont_kwargs) as cont_stream:
                async for chunk in cont_stream.text_stream:
                    if chunk:
                        cont_text_parts.append(chunk)
                cont_resp = await cont_stream.get_final_message()
            cont_reply = "".join(cont_text_parts).strip()
            if cont_reply:
                reply = reply + cont_reply
                # Roll continuation token usage into the main usage dict so
                # cost accounting stays accurate.
                cu = getattr(cont_resp, "usage", None)
                if cu is not None:
                    # Mutate resp.usage by hand — _compute_cost runs below
                    # off the assembled `usage` dict, not resp directly.
                    try:
                        resp.usage.input_tokens = (resp.usage.input_tokens or 0) + (cu.input_tokens or 0)
                        resp.usage.output_tokens = (resp.usage.output_tokens or 0) + (cu.output_tokens or 0)
                    except Exception:
                        pass
        except Exception as cont_exc:
            logger.warning(
                "%s Continuation call after max_tokens failed: %s — returning truncated reply",
                trace_pfx, cont_exc,
            )

    u = resp.usage
    usage = {
        "input_tokens": getattr(u, "input_tokens", 0) or 0,
        "output_tokens": getattr(u, "output_tokens", 0) or 0,
        "cache_read_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
        "cache_write_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0,
        "model": model_id,
        # FIX 1 — expose stop_reason to the caller so session_manager can
        # detect "truncated, no routing tag" and retry a completion call.
        "stop_reason": stop_reason,
    }
    # Surface the Anthropic request_id (`request-id` response header) so
    # operators correlating logs with the API audit log can find the exact
    # call. Best-effort — falls back to empty when SDK internals don't expose
    # the response object.
    request_id = ""
    try:
        request_id = (
            getattr(getattr(resp, "_response", None), "headers", {}).get(
                "request-id", ""
            )
            or getattr(resp, "id", "")
            or ""
        )
    except Exception:
        request_id = getattr(resp, "id", "") or ""
    usage["anthropic_request_id"] = request_id
    if trace_id:
        usage["trace_id"] = trace_id
    # Attach the rate-limit headroom snapshot from the final response so
    # session_manager can react to it before the next call (proactive
    # Opus->Sonnet switch when headroom drops below 15%). Empty dict when
    # the headers weren't present or didn't parse — caller handles absence.
    if rl_snapshot:
        usage["tokens_remaining"] = rl_snapshot["tokens_remaining"]
        usage["tokens_limit"] = rl_snapshot["tokens_limit"]
        usage["tokens_remaining_pct"] = rl_snapshot["tokens_remaining_pct"]

    _compute_cost(usage, model_id)
    # FIX 4 — tag the call with its cost category and fold into the session's
    # attribution bucket. Unknown categories fall back to "coordination".
    if category not in COST_CATEGORIES:
        category = "coordination"
    usage["cost_category"] = category
    if _session_cost_attributor is not None and session_id:
        try:
            _session_cost_attributor(session_id, category, usage["total_cost_usd"])
        except Exception:
            pass
    # FIX 2 — cache-hit ratio surfacing. The ratio is cache_read over the
    # billable input (cache_read + input_tokens), because the SDK reports
    # cache_read separately from input_tokens. Ratio >= 60% is the target;
    # anything under 30% on a steady-state call suggests a cache invalidation
    # bug (content shifting under the cache breakpoint) worth investigating.
    _cache_read = usage["cache_read_tokens"]
    _billable_input = _cache_read + usage["input_tokens"]
    cache_hit_ratio = (_cache_read / _billable_input) if _billable_input else 0.0
    usage["cache_hit_ratio"] = round(cache_hit_ratio, 3)
    if _session_cache_accumulator is not None and session_id:
        try:
            _session_cache_accumulator(session_id, _cache_read, usage["input_tokens"])
        except Exception:
            pass
    logger.info(
        "%s tokens in=%d out=%d cache_r=%d cache_w=%d cache_hit=%.0f%% cost=$%.4f request_id=%s",
        trace_pfx, usage["input_tokens"], usage["output_tokens"],
        usage["cache_read_tokens"], usage["cache_write_tokens"],
        cache_hit_ratio * 100.0,
        usage["total_cost_usd"], request_id or "(unknown)",
    )
    return reply, usage


# ── FIX 1 — Anthropic Message Batches API (50% off) ─────────────────────────
# Non-urgent post-build summaries (WHAT-I-BUILT, audit write-ups, pre-build
# doc scoring) don't need sub-minute latency — they can wait for a batch job
# to drain. Anthropic's /v1/messages/batches endpoint charges 50% of the
# standard rate and usually completes in minutes.
#
# Hard rule enforced in code: the main session loop MUST NOT call this path.
# The _SESSION_LOOP_SENTINEL check below is a belt-and-braces guard — the
# route is "post-build or analysis only".

_BATCH_POLL_INTERVAL_SECONDS = 20.0
_BATCH_MAX_WAIT_SECONDS = 3600  # 1h ceiling; summaries typically finish in <5min


async def send_batch_message(
    *,
    prompt: str,
    system_prompt: str,
    api_key: str,
    model: str | None = None,
    max_tokens: int = 4096,
    category: str = "analysis",
    session_id: str | None = None,
    trace_id: str | None = None,
    poll_interval_seconds: float = _BATCH_POLL_INTERVAL_SECONDS,
    max_wait_seconds: float = _BATCH_MAX_WAIT_SECONDS,
) -> tuple[str, dict]:
    """Submit a single-request batch to Anthropic and block until it drains.

    Returns ``(reply_text, usage_dict)`` identical in shape to
    ``send_message``, plus ``usage["billing"] = "batch"`` so cost analytics
    can distinguish batch spend from real-time spend.

    Intended callers: WHAT-I-BUILT summary, post-build audit write-up,
    pre-build doc scoring. Never call this from the build loop — the 20s+
    poll interval guarantees latency too high for live coordination.
    """
    if not api_key:
        raise LLMError("No Anthropic API key configured for batch call.", status_code=None)
    if category not in COST_CATEGORIES:
        category = "analysis"

    client = AsyncAnthropic(api_key=api_key, timeout=_HTTP_TIMEOUT)
    model_id = (model or "").strip() or DEFAULT_MODEL
    trace_pfx = _trace_prefix(trace_id, f"BATCH/{category}")
    custom_id = f"bp-{int(_time.time() * 1000)}"

    batch_request = {
        "custom_id": custom_id,
        "params": {
            "model": model_id,
            "max_tokens": max_tokens,
            "system": [{
                "type": "text",
                "text": system_prompt or "",
                "cache_control": {"type": "ephemeral", "ttl": "1h"},
            }] if system_prompt else [],
            "messages": [{"role": "user", "content": prompt}],
        },
    }

    # Submit the batch. The SDK handles the endpoint + auth header.
    try:
        batch = await client.messages.batches.create(requests=[batch_request])
    except Exception as e:
        raise LLMError(f"Batch submit failed: {e}", status_code=None)
    batch_id = getattr(batch, "id", "") or ""
    logger.info("%s submitted batch %s (model=%s)", trace_pfx, batch_id, model_id)

    # Poll until ended. The SDK exposes `processing_status` which transitions
    # in_progress -> canceling|ended. We tolerate transient poll failures.
    waited = 0.0
    final = batch
    while waited < max_wait_seconds:
        await asyncio.sleep(poll_interval_seconds)
        waited += poll_interval_seconds
        try:
            final = await client.messages.batches.retrieve(batch_id)
        except Exception as e:
            logger.warning("%s batch %s poll error: %s (retrying)", trace_pfx, batch_id, e)
            continue
        status = getattr(final, "processing_status", "")
        if status == "ended":
            break
        if status == "canceling":
            raise LLMError(f"Batch {batch_id} canceling — aborting wait.", status_code=None)
    else:
        raise LLMError(
            f"Batch {batch_id} did not finish within {max_wait_seconds:.0f}s",
            status_code=None,
        )

    # Stream results. Single-request batch -> expect exactly one entry.
    reply_text = ""
    usage: dict = {
        "input_tokens": 0, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_write_tokens": 0,
        "model": model_id, "stop_reason": "",
        "billing": "batch",  # 50% discount multiplier applied in _compute_cost
    }
    try:
        async for result in await client.messages.batches.results(batch_id):
            r_type = getattr(result, "result", None)
            r_kind = getattr(r_type, "type", "") if r_type else ""
            if r_kind != "succeeded":
                err = getattr(r_type, "error", None)
                raise LLMError(
                    f"Batch {batch_id} result kind={r_kind} err={err}",
                    status_code=None,
                )
            msg = getattr(r_type, "message", None)
            if msg is None:
                continue
            for block in getattr(msg, "content", []) or []:
                if getattr(block, "type", "") == "text":
                    reply_text += getattr(block, "text", "") or ""
            u = getattr(msg, "usage", None)
            if u is not None:
                usage["input_tokens"] += getattr(u, "input_tokens", 0) or 0
                usage["output_tokens"] += getattr(u, "output_tokens", 0) or 0
                usage["cache_read_tokens"] += getattr(u, "cache_read_input_tokens", 0) or 0
                usage["cache_write_tokens"] += getattr(u, "cache_creation_input_tokens", 0) or 0
            usage["stop_reason"] = getattr(msg, "stop_reason", "") or ""
    except LLMError:
        raise
    except Exception as e:
        raise LLMError(f"Batch {batch_id} result streaming failed: {e}", status_code=None)

    _compute_cost(usage, model_id)
    # 50% discount — Anthropic publishes batch pricing at exactly half of
    # real-time. _compute_cost doesn't know about batch, so apply the
    # multiplier here and keep the discount visible in the usage dict.
    for _k in ("input_cost_usd", "output_cost_usd",
               "cache_write_cost_usd", "cache_read_cost_usd",
               "total_cost_usd", "saved_by_cache_usd"):
        if _k in usage:
            usage[_k] = round(usage[_k] * 0.5, 6)
    usage["cost_category"] = category
    usage["saved_by_batch_usd"] = round(usage["total_cost_usd"], 6)

    if _session_cost_attributor is not None and session_id:
        try:
            _session_cost_attributor(session_id, category, usage["total_cost_usd"])
        except Exception:
            pass

    logger.info(
        "%s batch %s done in ~%.0fs tokens in=%d out=%d cost=$%.4f (batch -50%%)",
        trace_pfx, batch_id, waited,
        usage["input_tokens"], usage["output_tokens"], usage["total_cost_usd"],
    )
    return reply_text, usage


async def test_api_key(api_key: str, model: str | None = None) -> tuple[bool, str]:
    """Make a tiny call to verify the API key is valid.

    Returns (ok, message). Never raises.
    """
    if not api_key:
        return False, "No API key provided."
    try:
        await send_message(
            actor="HEALTHCHECK",
            messages=[{"role": "user", "content": "ping"}],
            system_prompt="Reply with the single word: pong",
            api_key=api_key,
            model=model,
        )
        return True, "API key valid."
    except LLMError as e:
        if e.status_code == 401:
            return False, "Invalid API key (401 Unauthorized)."
        return False, str(e)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


# ─────────────────────────────────────────────────────────────────────
# U1 / U2 / U4 — Haiku-powered helpers
#
# All three functions below use the cheapest tier (Haiku 4.5) so pre-
# delegation planning is effectively free (~$0.001 per call). They all
# fail gracefully: on error they return a safe default instead of
# raising, so the main loop can always fall back to the previous
# behaviour.
# ─────────────────────────────────────────────────────────────────────

async def decompose_document(
    doc_text: str,
    api_key: str,
    project_context: str = "",
) -> str:
    """U1 — Break a build document into a numbered task list.

    Uses Haiku to turn a potentially large build document into a short
    list of <=8 tasks, each scoped to something a CLI coding agent can
    complete in under 5 minutes. Returned as a plain-text numbered list
    ready to prepend to Claude One's opening message.

    Returns "" on any failure — the caller treats an empty string as
    "no decomposition available, fall back to the raw document".
    """
    if not api_key or not (doc_text or "").strip():
        return ""
    prompt = (
        "Break this build document into individual tasks. Each task must "
        "be completable in under 5 minutes by a CLI coding agent. Return "
        "a numbered list only — no preamble, no closing remarks. Maximum "
        "8 tasks. If more than 8 are needed, focus on the most critical "
        "ones.\n\n"
        + (f"PROJECT CONTEXT:\n{project_context}\n\n" if project_context else "")
        + "BUILD DOCUMENT:\n"
        + doc_text
    )
    try:
        reply, _usage = await send_message(
            actor="TASK_DECOMPOSER",
            messages=[{"role": "user", "content": prompt}],
            system_prompt=(
                "You decompose build documents into small, concrete tasks "
                "for a CLI coding agent. You return a numbered list and "
                "nothing else."
            ),
            api_key=api_key,
            model=HAIKU_MODEL,
        )
    except Exception as e:
        logger.warning("decompose_document failed: %s", e)
        return ""
    return (reply or "").strip()


async def classify_task(task_text: str, api_key: str) -> str:
    """U4 — Classify a single task as "simple" or "complex".

    Cheap Haiku call (~$0.0001). Returns "simple" or "complex". On any
    failure returns "complex" (conservative default — complex routes to
    the stronger model, so failure doesn't degrade output quality).
    """
    if not api_key or not (task_text or "").strip():
        return "complex"
    prompt = (
        "Classify the following task for a CLI coding agent. Return "
        "exactly one word: simple or complex.\n\n"
        "Simple: creating files, adding imports, updating config, "
        "installing packages, small edits.\n"
        "Complex: designing architecture, implementing algorithms, "
        "optimising, integrating multiple systems.\n\n"
        f"TASK:\n{task_text.strip()}"
    )
    try:
        reply, _usage = await send_message(
            actor="TASK_CLASSIFIER",
            messages=[{"role": "user", "content": prompt}],
            system_prompt=(
                "You classify coding tasks. Reply with exactly one word: "
                "simple or complex."
            ),
            api_key=api_key,
            model=HAIKU_MODEL,
        )
    except Exception as e:
        logger.warning("classify_task failed: %s", e)
        return "complex"
    verdict = (reply or "").strip().lower().split()
    if verdict and verdict[0] in ("simple", "complex"):
        return verdict[0]
    return "complex"


async def summarize_history(messages: list[dict], api_key: str) -> str:
    """U2 — Summarise a slice of old conversation history.

    Given a list of {role, content} dicts (typically the oldest 20 of a
    long conversation), returns a single dense summary the main loop can
    substitute in place of those messages. Empty string on failure — the
    caller simply drops the oldest messages instead.
    """
    if not api_key or not messages:
        return ""
    formatted_lines = []
    for m in messages:
        role = (m.get("role") or "").upper()
        content = str(m.get("content") or "")[:2000]
        formatted_lines.append(f"[{role}] {content}")
    formatted = "\n\n".join(formatted_lines)
    prompt = (
        "Summarise the conversation excerpt below into a dense paragraph. "
        "Focus on decisions made, files created or modified, outstanding "
        "blockers, and any operator instructions. Omit greetings and "
        "meta-chatter. No more than 250 words.\n\n"
        f"CONVERSATION:\n{formatted}"
    )
    try:
        reply, _usage = await send_message(
            actor="HISTORY_SUMMARIZER",
            messages=[{"role": "user", "content": prompt}],
            system_prompt=(
                "You summarise AI-agent conversation history into concise, "
                "information-dense paragraphs."
            ),
            api_key=api_key,
            model=HAIKU_MODEL,
        )
    except Exception as e:
        logger.warning("summarize_history failed: %s", e)
        return ""
    return (reply or "").strip()


# ── COMPLIANCE ENGINE ────────────────────────────────────────────────────
# Extract the document's hard requirements before the build (C1), verify
# what was actually built matches those requirements (C2), then suggest
# post-build improvements via Sonnet (C3). Every function here is
# defensive: a failing extraction returns an empty shape so the main
# build loop falls through to the pre-compliance behaviour rather than
# wedging. No external frameworks — all done with the existing
# send_message plumbing.


def _safe_parse_compliance_json(raw: str) -> dict | list | None:
    """Best-effort JSON extractor for Haiku/Sonnet replies.

    Models sometimes wrap JSON in ```json … ``` fences or add a trailing
    sentence. We strip fences and scan for the first balanced `{…}` or
    `[…]` payload. Returns None when nothing parses — callers must
    handle None gracefully.
    """
    if not raw:
        return None
    text = raw.strip()
    # Strip code fences if present.
    if text.startswith("```"):
        # remove first line (``` or ```json) and trailing ```
        lines = text.splitlines()
        if lines:
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    # Fast path — full payload is valid JSON.
    try:
        return json.loads(text)
    except Exception:
        pass
    # Scan for first balanced object/array. Handles stray prose before/after.
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        if start < 0:
            continue
        depth = 0
        for i in range(start, len(text)):
            ch = text[i]
            if ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:i + 1])
                    except Exception:
                        break
    return None


def _empty_doc_requirements() -> dict:
    return {
        "required_files": [],
        "required_features": [],
        "success_criteria": [],
        "constraints": [],
    }


async def extract_doc_requirements(doc_text: str, api_key: str) -> dict:
    """C1 — Ask Haiku to extract the hard requirements from a build doc.

    Returns ``{required_files, required_features, success_criteria,
    constraints}`` as string lists. Every value is a list of short
    one-line strings. Returns the empty shape on any failure so the
    main loop always has a predictable structure to work with.
    """
    empty = _empty_doc_requirements()
    if not api_key or not (doc_text or "").strip():
        return empty
    prompt = (
        "Extract the hard requirements from the build document below. "
        "Return a STRICT JSON object with exactly these keys (all "
        "string arrays; empty array if none apply):\n"
        "  required_files       — explicit file paths the doc says to "
        "create or modify\n"
        "  required_features    — features/capabilities the doc says "
        "to implement, 1 per line\n"
        "  success_criteria     — exact success checks / acceptance "
        "conditions the doc states\n"
        "  constraints          — must / must-not rules the doc states\n"
        "Keep each entry under 120 characters. No commentary outside "
        "the JSON. Respond with JSON only.\n\n"
        f"BUILD DOCUMENT:\n{doc_text}"
    )
    try:
        reply, _usage = await send_message(
            actor="COMPLIANCE_EXTRACTOR",
            messages=[{"role": "user", "content": prompt}],
            system_prompt=(
                "You extract structured requirements from build "
                "documents. You return ONLY JSON matching the exact "
                "schema the user specifies. No prose, no markdown "
                "fences around the JSON, no commentary."
            ),
            api_key=api_key,
            model=HAIKU_MODEL,
        )
    except Exception as e:
        logger.warning("extract_doc_requirements failed: %s", e)
        return empty
    parsed = _safe_parse_compliance_json(reply or "")
    if not isinstance(parsed, dict):
        return empty
    out = _empty_doc_requirements()
    for key in out.keys():
        val = parsed.get(key)
        if isinstance(val, list):
            out[key] = [str(x).strip() for x in val if str(x).strip()][:50]
    return out


def _empty_quality_score() -> dict:
    return {
        "clarity": 0,
        "completeness": 0,
        "risk": 0,
        "overall": 0,
        "issues": [],
        "suggestions": [],
    }


async def score_doc_quality(doc_text: str, api_key: str) -> dict:
    """IMP 4 — Ask Haiku to score a build document's quality.

    Returns a dict shaped like::

        {
            "clarity": 1-10,       # are instructions clear for Claude Code?
            "completeness": 1-10,  # are success criteria present?
            "risk": 1-10,          # 10 = very likely to hang/fail the build
            "overall": 1-10,       # weighted blend
            "issues": ["…"],       # concrete problems, max 5
            "suggestions": ["…"],  # one-line fixes, max 5
        }

    Returns the empty shape (all zeros) on any failure so callers have a
    predictable structure to render.
    """
    empty = _empty_quality_score()
    if not api_key or not (doc_text or "").strip():
        return empty
    prompt = (
        "You are reviewing a build-automation document that an "
        "autonomous agent (Claude Code) will execute. Score it across "
        "three axes and return STRICT JSON with exactly these keys:\n"
        "  clarity       (int 1-10) — are the instructions concrete and "
        "unambiguous enough for an agent to execute without human input?\n"
        "  completeness  (int 1-10) — are success criteria / acceptance "
        "tests explicit? can an agent know when it's done?\n"
        "  risk          (int 1-10) — how likely is this doc to cause a "
        "hang, failure, or loop? (10 = very risky — starts servers, "
        "requires interactive input, vague scope; 1 = very safe)\n"
        "  issues        (string[]) — concrete problems, max 5 items, "
        "each under 140 chars.\n"
        "  suggestions   (string[]) — one-line actionable fixes, max 5 "
        "items, each under 140 chars.\n"
        "No prose, no markdown fences — JSON only.\n\n"
        f"BUILD DOCUMENT:\n{(doc_text or '')[:20_000]}"
    )
    try:
        reply, _usage = await send_message(
            actor="DOC_QUALITY_SCORER",
            messages=[{"role": "user", "content": prompt}],
            system_prompt=(
                "You score build documents rigorously and return ONLY "
                "the JSON schema the user specifies. No commentary."
            ),
            api_key=api_key,
            model=HAIKU_MODEL,
        )
    except Exception as e:
        logger.warning("score_doc_quality failed: %s", e)
        return empty
    parsed = _safe_parse_compliance_json(reply or "")
    if not isinstance(parsed, dict):
        return empty

    def _clip_int(val, lo: int = 1, hi: int = 10, default: int = 0) -> int:
        try:
            n = int(val)
        except Exception:
            return default
        if n < lo:
            return lo
        if n > hi:
            return hi
        return n

    def _clip_list(val, limit: int = 5) -> list:
        if not isinstance(val, list):
            return []
        return [str(x).strip() for x in val if str(x).strip()][:limit]

    clarity = _clip_int(parsed.get("clarity"))
    completeness = _clip_int(parsed.get("completeness"))
    risk = _clip_int(parsed.get("risk"))
    # Overall: clarity + completeness matter most; risk penalises (invert
    # so 1 = safest = boosts the score; 10 = riskiest = drags it down).
    risk_bonus = (11 - risk) if risk else 0
    overall_raw = (clarity * 2 + completeness * 2 + risk_bonus) / 5.0
    overall = int(round(overall_raw)) if (clarity or completeness or risk) else 0
    if overall > 10:
        overall = 10
    return {
        "clarity": clarity,
        "completeness": completeness,
        "risk": risk,
        "overall": overall,
        "issues": _clip_list(parsed.get("issues")),
        "suggestions": _clip_list(parsed.get("suggestions")),
    }


def _empty_compliance_record() -> dict:
    return {
        "score": 0,
        "files_ratio": 0.0,
        "features_ratio": 0.0,
        "missing_required": [],
        "scope_additions": [],
        "notes": "",
    }


async def verify_doc_compliance(
    requirements: dict,
    build_summary: dict,
    api_key: str,
) -> dict:
    """C2 — Haiku-verify what was built against the extracted requirements.

    ``build_summary`` is a best-effort dict describing what the doc
    produced: ``{files_created: [...], files_modified: [...],
    features_summary: str, notes: str}``.

    Returns ``{score (0-100), files_ratio, features_ratio,
    missing_required, scope_additions, notes}``. Returns the empty
    record on any failure — callers should treat score==0 as "unknown"
    and still ship the build.
    """
    empty = _empty_compliance_record()
    if not api_key:
        return empty
    if not isinstance(requirements, dict):
        requirements = {}
    req = {
        k: list(requirements.get(k) or [])
        for k in _empty_doc_requirements().keys()
    }
    if not any(req.values()):
        # No requirements extracted → nothing to verify against. Score
        # as 100 because the doc was either pure prose or too sparse to
        # extract from; the BUILD-CERTIFICATE will note "no requirements".
        return {
            **empty,
            "score": 100,
            "notes": "no extractable requirements — compliance not applicable",
        }
    payload = {
        "requirements": req,
        "build_output": {
            "files_created": list(build_summary.get("files_created") or [])[:200],
            "files_modified": list(build_summary.get("files_modified") or [])[:200],
            "features_summary": str(build_summary.get("features_summary") or "")[:4000],
            "notes": str(build_summary.get("notes") or "")[:2000],
        },
    }
    prompt = (
        "Compare what was REQUIRED against what was BUILT. Return STRICT "
        "JSON with these exact keys:\n"
        "  score              — integer 0-100, overall compliance percentage\n"
        "  files_ratio        — float 0.0-1.0, fraction of required files present\n"
        "  features_ratio     — float 0.0-1.0, fraction of required features implemented\n"
        "  missing_required   — string array: required things not built\n"
        "  scope_additions    — string array: things built that were NOT "
        "in the requirements (scope creep)\n"
        "  notes              — one-line summary, max 200 chars\n"
        "Score rubric: 100 = every required file + feature present and no "
        "scope creep; each missing required item -10; each scope addition "
        "-3 (to a floor of 0). If files_ratio and features_ratio are both "
        "1.0 with zero scope_additions, score must be 100.\n"
        "Output JSON only. No prose, no markdown fences.\n\n"
        f"PAYLOAD:\n{json.dumps(payload, indent=2)}"
    )
    try:
        reply, _usage = await send_message(
            actor="COMPLIANCE_VERIFIER",
            messages=[{"role": "user", "content": prompt}],
            system_prompt=(
                "You compare build outputs against extracted "
                "requirements. You return ONLY JSON matching the schema. "
                "Be strict — missing required items are not optional."
            ),
            api_key=api_key,
            model=HAIKU_MODEL,
        )
    except Exception as e:
        logger.warning("verify_doc_compliance failed: %s", e)
        return empty
    parsed = _safe_parse_compliance_json(reply or "")
    if not isinstance(parsed, dict):
        return empty
    try:
        score = int(parsed.get("score") or 0)
    except (TypeError, ValueError):
        score = 0
    try:
        fr = float(parsed.get("files_ratio") or 0.0)
    except (TypeError, ValueError):
        fr = 0.0
    try:
        ftr = float(parsed.get("features_ratio") or 0.0)
    except (TypeError, ValueError):
        ftr = 0.0
    missing = parsed.get("missing_required") or []
    if not isinstance(missing, list):
        missing = []
    scope_add = parsed.get("scope_additions") or []
    if not isinstance(scope_add, list):
        scope_add = []
    return {
        "score": max(0, min(100, score)),
        "files_ratio": max(0.0, min(1.0, fr)),
        "features_ratio": max(0.0, min(1.0, ftr)),
        "missing_required": [str(x).strip() for x in missing if str(x).strip()][:50],
        "scope_additions": [str(x).strip() for x in scope_add if str(x).strip()][:50],
        "notes": str(parsed.get("notes") or "")[:400],
    }


async def generate_improvements(
    all_requirements: list[dict],
    build_summary: dict,
    skipped_list: list[dict],
    api_key: str,
) -> list[dict]:
    """C3 — Sonnet-powered post-build improvement suggestion engine.

    Inputs:
      all_requirements — list of {doc_name, requirements_dict}
      build_summary    — {docs_verified, docs_skipped, files_total,
                          project_name, ...}
      skipped_list     — list of {filename, reason, status}

    Returns a list of improvement dicts (max 10):
      {title, description, in_documents (yes/no), effort, est_cost,
       priority, why}

    Returns [] on any failure.
    """
    if not api_key:
        return []
    payload = {
        "project_name": build_summary.get("project_name") or "",
        "docs_verified": build_summary.get("docs_verified") or 0,
        "docs_skipped": build_summary.get("docs_skipped") or 0,
        "files_total": build_summary.get("files_total") or 0,
        "doc_requirements": all_requirements[:40],
        "skipped": skipped_list[:30],
        "features_summary": str(build_summary.get("features_summary") or "")[:6000],
    }
    prompt = (
        "You are a senior software architect reviewing a completed build "
        "orchestrated by Helper Program (an autonomous Claude One / "
        "Claude Code / Groq pipeline). Suggest up to 10 high-value "
        "improvements that would make this project better. Focus on "
        "practical, shippable changes — avoid nitpicks.\n\n"
        "For EACH suggestion return an object with EXACTLY these keys:\n"
        "  title         — short imperative title, max 80 chars\n"
        "  description   — 1-2 sentences explaining the change\n"
        "  in_documents  — \"yes\" or \"no\" (was this already in the "
        "original build docs)\n"
        "  effort        — \"Small\" (<2h) | \"Medium\" (2-8h) | \"Large\" "
        "(>8h)\n"
        "  est_cost      — estimated Helper Program cost range string, "
        "e.g. \"$0.30-0.80\"\n"
        "  priority      — \"High\" | \"Medium\" | \"Low\"\n"
        "  why           — one-sentence rationale\n"
        "Return a STRICT JSON ARRAY (no object wrapper, no prose, no "
        "markdown fences). Maximum 10 entries. If you have nothing of "
        "value to suggest, return [].\n\n"
        f"BUILD CONTEXT:\n{json.dumps(payload, indent=2)}"
    )
    try:
        reply, _usage = await send_message(
            actor="IMPROVEMENT_ARCHITECT",
            messages=[{"role": "user", "content": prompt}],
            system_prompt=(
                "You suggest practical post-build improvements. You "
                "return ONLY a JSON array matching the schema. No "
                "commentary, no markdown fences, no object wrapper."
            ),
            api_key=api_key,
            model=SONNET_FALLBACK_MODEL,
        )
    except Exception as e:
        logger.warning("generate_improvements failed: %s", e)
        return []
    parsed = _safe_parse_compliance_json(reply or "")
    if not isinstance(parsed, list):
        return []
    out: list[dict] = []
    for entry in parsed[:10]:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or "").strip()[:200]
        if not title:
            continue
        priority = str(entry.get("priority") or "Medium").strip().title()
        if priority not in ("High", "Medium", "Low"):
            priority = "Medium"
        effort = str(entry.get("effort") or "Medium").strip().title()
        if effort not in ("Small", "Medium", "Large"):
            effort = "Medium"
        in_docs_raw = str(entry.get("in_documents") or "no").strip().lower()
        in_docs = "yes" if in_docs_raw.startswith("y") else "no"
        out.append({
            "title": title,
            "description": str(entry.get("description") or "").strip()[:1200],
            "in_documents": in_docs,
            "effort": effort,
            "est_cost": str(entry.get("est_cost") or "").strip()[:60],
            "priority": priority,
            "why": str(entry.get("why") or "").strip()[:400],
        })
    # Stable priority ordering for downstream rendering.
    prio_rank = {"High": 0, "Medium": 1, "Low": 2}
    out.sort(key=lambda x: prio_rank.get(x.get("priority"), 3))
    return out[:10]
