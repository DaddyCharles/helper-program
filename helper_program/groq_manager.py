"""Groq-based document manager.

Reads build documents and:
- Extracts setup questions (credentials, URLs, env vars the user must provide)
- Verifies whether a builder completed what a doc asked for
- Produces a one-line intro for a doc

Uses Groq's `llama-3.3-70b-versatile` by default — fast and cheap, well-suited
for short structured-output tasks.

Rate-limit philosophy: Groq is a *safety net*, not a hard gate. The free
tier has aggressive daily token limits (TPD) that trip on bursty usage. We
defend against that two ways:

1. Module-level `_last_groq_call` timestamp enforces a minimum 2-second gap
   between any two Groq calls anywhere in the process (prevents burst usage).
2. On 429 of any kind, callers receive a permissive default — verify returns
   YES, extract returns []. The build keeps moving rather than dying because
   the safety net was unavailable.
"""

import asyncio
import json
import logging
import os
import re
import time
from typing import Awaitable, Callable

from groq import APIStatusError, AsyncGroq

from helper_program import config as _config

logger = logging.getLogger(__name__)

# Minimum spacing between any two Groq API calls, anywhere in the process.
# Why 2s: free tier TPD (tokens-per-day) limits trip on bursty usage. A small
# floor between calls smooths burst patterns enough to stay under the limit
# without meaningfully slowing the builder (Groq calls are infrequent already).
_MIN_GROQ_INTERVAL_SECONDS = 2.0
_last_groq_call: float = 0.0
_groq_lock = asyncio.Lock()

# GR1: model fallback chain. If the primary model 429s, 5xx's, or returns
# "model not found"/"deprecated", walk this list in order. Each fallback model
# is tried once before giving up and returning the caller's permissive default.
# Decommissioned and intentionally absent: llama-3.1-70b-versatile, gemma2-9b-it.
# Per https://console.groq.com/docs/models the confirmed-active production
# models are llama-3.3-70b-versatile and llama-3.1-8b-instant; llama3-70b-8192
# and mixtral-8x7b-32768 are kept as best-effort fallbacks — if they're dead,
# FIX 3's _trip_auto_approve flips Groq into auto-approve mode automatically.
_FALLBACK_MODELS: tuple[str, ...] = (
    "llama3-70b-8192",
    "mixtral-8x7b-32768",
    "llama-3.1-8b-instant",
)

# N3: cheap per-day token meter. Resets at local midnight. When we cross the
# soft threshold we keep working but log a warning; at the hard threshold the
# caller-side rate-limit fallback kicks in (we synthesize a 429-like signal).
_TPD_SOFT_THRESHOLD = 80_000
_TPD_HARD_THRESHOLD = 95_000
_tpd_used: int = 0
_tpd_day: str = ""

# FIX 3: kill-switch. When every model in the fallback chain has come back
# with a model_decommissioned-style error, flip this to True and short-circuit
# all Groq calls to their permissive defaults for the rest of the process.
# The operator gets a single Discord ping; we don't keep retrying a dead
# model list once we know it's dead.
_groq_auto_approve_mode: bool = False
_AutoApproveNoticeFn = Callable[[str], Awaitable[None]] | None
_auto_approve_notice: _AutoApproveNoticeFn = None


def set_auto_approve_notice(fn: _AutoApproveNoticeFn) -> None:
    """Wire a Discord ping for when Groq enters auto-approve mode."""
    global _auto_approve_notice
    _auto_approve_notice = fn


def is_auto_approve_mode() -> bool:
    return _groq_auto_approve_mode


async def _trip_auto_approve(reason: str) -> None:
    global _groq_auto_approve_mode
    if _groq_auto_approve_mode:
        return
    _groq_auto_approve_mode = True
    logger.warning("Groq entering auto-approve mode: %s", reason)
    if _auto_approve_notice is not None:
        try:
            await _auto_approve_notice(reason)
        except Exception as e:
            logger.warning("auto_approve_notice failed: %s", e)


def _today_key() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())


def _tpd_record(prompt_chars: int, completion_chars: int) -> None:
    """Approximate token cost ~ chars/4. Cheap and safe for budgeting."""
    global _tpd_used, _tpd_day
    today = _today_key()
    if today != _tpd_day:
        _tpd_day = today
        _tpd_used = 0
    _tpd_used += max(1, (prompt_chars + completion_chars) // 4)


def _tpd_exhausted() -> bool:
    today = _today_key()
    return today == _tpd_day and _tpd_used >= _TPD_HARD_THRESHOLD


def _extract_json_object(text: str) -> dict:
    """GR2: pull the first JSON object out of `text`. Robust to prose/fences."""
    text = (text or "").strip()
    if not text:
        return {}
    try:
        loaded = json.loads(text)
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        return {}
    try:
        loaded = json.loads(m.group(0))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _is_model_unavailable(exc: BaseException) -> bool:
    """Detect 404 / model-not-found / decommissioned / deprecated."""
    code = getattr(exc, "status_code", None)
    if code in (400, 404):
        msg = str(exc).lower()
        return any(
            k in msg for k in (
                "model", "decommission", "deprecated", "not found",
                "does not exist", "no longer supported",
            )
        )
    msg = str(exc).lower()
    return "model_decommissioned" in msg or "model_not_found" in msg


async def _create_with_fallback(
    client: AsyncGroq,
    primary_model: str,
    *,
    label: str,
    **kwargs,
):
    """GR1: try primary then walk the fallback chain on 429/5xx/model-unavailable.

    Re-raises the LAST exception if every model fails. Caller is responsible
    for converting rate-limit errors into permissive defaults.
    """
    models_to_try = [primary_model]
    for m in _FALLBACK_MODELS:
        if m != primary_model and m not in models_to_try:
            models_to_try.append(m)

    last_exc: BaseException | None = None
    decommissioned_count = 0
    for idx, mdl in enumerate(models_to_try):
        try:
            # FIX 12 — 30s hard timeout on every Groq API call. Groq
            # occasionally hangs without returning a rate-limit error; an
            # unbounded await here freezes the turn loop and trips the
            # stuck-session watchdog with no diagnostic trail. asyncio.TimeoutError
            # is handled below as a transient error so the fallback chain
            # still walks — callers also convert any total-fallback-failure
            # into a permissive default (empty list / no enhancement / etc).
            return await asyncio.wait_for(
                client.chat.completions.create(model=mdl, **kwargs),
                timeout=30,
            )
        except asyncio.TimeoutError as e:
            last_exc = e
            logger.warning(
                "%s: Groq model %s timed out after 30s — falling back",
                label, mdl,
            )
            if idx == len(models_to_try) - 1:
                raise GroqError(
                    f"Groq timeout after 30s on all models (label={label})"
                ) from e
            continue
        except APIStatusError as e:
            last_exc = e
            if _is_model_unavailable(e):
                decommissioned_count += 1
            transient = (
                _is_rate_limit(e)
                or (e.status_code or 0) >= 500
                or _is_model_unavailable(e)
            )
            if not transient or idx == len(models_to_try) - 1:
                # FIX 3: if every model in the chain came back decommissioned,
                # flip the kill-switch so the rest of the build skips Groq.
                if decommissioned_count == len(models_to_try):
                    await _trip_auto_approve(
                        "all Groq fallback models returned model_decommissioned"
                    )
                raise
            logger.warning(
                "%s: Groq model %s failed (HTTP %s) — falling back to %s",
                label, mdl, e.status_code, models_to_try[idx + 1],
            )
        except Exception as e:
            last_exc = e
            if _is_model_unavailable(e):
                decommissioned_count += 1
            transient = _is_rate_limit(e) or _is_model_unavailable(e)
            if not transient or idx == len(models_to_try) - 1:
                if decommissioned_count == len(models_to_try):
                    await _trip_auto_approve(
                        "all Groq fallback models returned model_decommissioned"
                    )
                raise
            logger.warning(
                "%s: Groq model %s failed (%s) — falling back to %s",
                label, mdl, type(e).__name__, models_to_try[idx + 1],
            )
    if last_exc is not None:
        raise last_exc
    return None  # unreachable


async def _groq_throttle() -> None:
    """Sleep just long enough to honor the 2-second minimum gap between Groq calls.

    Module-level — applies across all Groq functions and all sessions in the
    same process. Held under a lock so concurrent callers serialize through it.
    """
    global _last_groq_call
    async with _groq_lock:
        now = time.monotonic()
        elapsed = now - _last_groq_call
        wait = _MIN_GROQ_INTERVAL_SECONDS - elapsed
        if wait > 0:
            await asyncio.sleep(wait)
        _last_groq_call = time.monotonic()


def _is_rate_limit(exc: BaseException) -> bool:
    """Detect Groq 429 (TPD/RPM/etc) regardless of which SDK exception class wraps it."""
    code = getattr(exc, "status_code", None)
    if code == 429:
        return True
    msg = str(exc).lower()
    return "rate limit" in msg or "429" in msg or "tpd" in msg or "tpm" in msg


def _is_vpn_blocked(exc: BaseException) -> bool:
    """IMP 3 — detect 403s that look like VPN / firewall / geo blocks so we
    can fall back to Anthropic Haiku instead of killing the feature. Most
    of these carry "access denied" / "please check your network settings"
    from Groq's edge layer."""
    code = getattr(exc, "status_code", None)
    if code == 403:
        return True
    msg = str(exc).lower()
    return (
        "access denied" in msg
        or "please check your network settings" in msg
        or "forbidden" in msg
    )


# IMP 3 — Haiku fallback model + pricing. When Groq returns 403 (VPN/firewall
# block) for a non-critical helper call, we route the same prompt through
# Anthropic Haiku. ~$0.001/call is within an order of magnitude of Groq's
# free-tier cost, so the fallback is viable for:
#   - enhance_credential_questions (and bulk variant) — rewording
#   - split_document                                    — doc splitting
#   - WHAT-I-BUILT generation (owned by session_manager, imports this shim)
# NOT for: verification (already uses Anthropic), build-critical paths.
_HAIKU_FALLBACK_MODEL = "claude-haiku-4-5-20251001"


class _HaikuGroqShim:
    """Groq-response-shaped shim so callers can keep using
    `resp.choices[0].message.content` without conditional branches after a
    403 fallback.
    """

    class _Msg:
        def __init__(self, content: str):
            self.content = content

    class _Choice:
        def __init__(self, content: str):
            self.message = _HaikuGroqShim._Msg(content)

    def __init__(self, content: str):
        self.choices = [self._Choice(content)]


async def _haiku_fallback_chat(
    *,
    messages: list[dict],
    label: str,
    max_tokens: int = 1024,
    temperature: float = 0.2,
    response_format: dict | None = None,
) -> "_HaikuGroqShim":
    """Route a Groq-style (messages=[system, user]) request through Anthropic
    Haiku and return a Groq-shaped shim. Used as the 403/VPN fallback path.
    Raises GroqError on failure so the caller's normal exception handling
    still applies (fall through to permissive default).
    """
    from anthropic import AsyncAnthropic, APIStatusError as _AnthAPIStatusError

    cfg = _config.get_config() or {}
    anth_key = (cfg.get("anthropic") or {}).get("api_key", "") or ""
    if not anth_key:
        raise GroqError(
            f"{label}: Groq blocked (403) and no Anthropic key configured for fallback.",
            status_code=None,
        )

    # Anthropic wants `system` as a string (or list of blocks) separately
    # from `messages`. Extract the first system message if present.
    system_text = ""
    conv: list[dict] = []
    for m in messages:
        role = m.get("role")
        content = m.get("content", "")
        if role == "system" and not system_text:
            system_text = content
        else:
            conv.append({"role": role, "content": content})
    if not conv:
        conv = [{"role": "user", "content": "."}]

    client = AsyncAnthropic(api_key=anth_key)
    try:
        kwargs = {
            "model": _HAIKU_FALLBACK_MODEL,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "system": system_text or "",
            "messages": conv,
        }
        resp = await client.messages.create(**kwargs)
    except _AnthAPIStatusError as e:
        raise GroqError(
            f"{label}: Haiku fallback failed (HTTP {e.status_code}): {e}",
            status_code=e.status_code,
        ) from e
    except Exception as e:
        raise GroqError(
            f"{label}: Haiku fallback failed ({type(e).__name__}): {e}",
        ) from e
    finally:
        try:
            await client.close()
        except Exception:
            pass

    parts: list[str] = []
    for block in resp.content or []:
        if getattr(block, "type", "") == "text":
            parts.append(getattr(block, "text", "") or "")
    out = "".join(parts).strip()

    # Strip markdown fences when caller asked for structured output —
    # Haiku is slightly more prone to wrapping JSON in ```json ... ```.
    if response_format and response_format.get("type") in ("json_object", "json_array"):
        out = _strip_json_fence(out)
    logger.info(
        "%s: Haiku fallback used (Groq 403) — %d output chars",
        label, len(out),
    )
    return _HaikuGroqShim(out)


def _strip_json_fence(text: str) -> str:
    """Trim ```json / ``` fences Haiku sometimes adds around structured output."""
    t = (text or "").strip()
    if t.startswith("```"):
        # Drop opening fence (``` or ```json).
        nl = t.find("\n")
        if nl > 0:
            t = t[nl + 1:]
    if t.endswith("```"):
        t = t[:-3]
    return t.strip()


class GroqError(Exception):
    """Raised when a Groq call fails."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _client(api_key: str) -> AsyncGroq:
    if not api_key:
        raise GroqError(
            "No Groq API key configured. Add one in Settings.", status_code=None
        )
    return AsyncGroq(api_key=api_key)


def _resolve(api_key: str | None, model: str | None) -> tuple[str, str]:
    cfg = _config.get_config() or {}
    g = cfg.get("groq") or {}
    return (
        api_key if api_key is not None else (g.get("api_key", "") or ""),
        (model or g.get("model", "") or _config.DEFAULT_GROQ_MODEL),
    )


def _extract_json_array(text: str) -> list:
    """Pull the first JSON array out of `text`. Robust to leading/trailing prose."""
    text = (text or "").strip()
    if not text:
        return []
    try:
        return json.loads(text)
    except Exception:
        pass
    m = re.search(r"\[[\s\S]*?\]", text)
    if not m:
        return []
    try:
        loaded = json.loads(m.group(0))
        return loaded if isinstance(loaded, list) else []
    except Exception:
        return []


async def extract_setup_questions(
    doc_text: str,
    *,
    api_key: str | None = None,
    model: str | None = None,
) -> list[str]:
    """Return the list of credentials/URLs/env-vars the user must provide.

    Empty list means no setup needed.

    No caching — every call hits Groq fresh. This is intentional: setup
    answers from prior sessions (rotated API keys, retired endpoints) must
    never silently carry over. Sessions wipe `setup_answers` at the start
    of each doc's `pending` phase so the placeholder detector and the user
    form always start clean.
    """
    key, mdl = _resolve(api_key, model)
    client = _client(key)
    system = (
        "You read build documents and identify what the human operator must "
        "provide before the builder can run. Return ONLY a JSON array of "
        "short questions. No prose, no markdown."
    )
    user = (
        "Read this build document. List ONLY the credentials, API keys, URLs, "
        "or environment variables the user must provide before building. "
        "Return as a JSON array of short questions. If none needed return []. "
        "Do not summarize or interpret the document.\n\n"
        f"---\n{doc_text}\n---"
    )
    if _tpd_exhausted() or _groq_auto_approve_mode:
        logger.warning("extract_setup_questions: Groq disabled (TPD/auto-approve) — assuming no setup needed")
        return []
    await _groq_throttle()
    try:
        resp = await _create_with_fallback(
            client,
            mdl,
            label="extract_setup_questions",
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=0.0,
            max_tokens=512,
        )
    except APIStatusError as e:
        if _is_rate_limit(e):
            logger.warning("extract_setup_questions: Groq 429 — assuming no setup needed")
            return []
        raise GroqError(
            f"Groq error (HTTP {e.status_code}): {e.message}", status_code=e.status_code
        ) from e
    except Exception as e:
        if _is_rate_limit(e):
            logger.warning("extract_setup_questions: Groq rate-limited — assuming no setup needed")
            return []
        raise GroqError(f"Groq call failed: {type(e).__name__}: {e}") from e

    raw = (resp.choices[0].message.content or "").strip()
    _tpd_record(len(system) + len(user), len(raw))
    arr = _extract_json_array(raw)
    return [str(q).strip() for q in arr if str(q).strip()]


async def enhance_credential_questions(
    placeholders: list[str],
    doc_text: str,
    *,
    api_key: str | None = None,
    model: str | None = None,
) -> dict[str, str]:
    """Given a fixed list of credential placeholder names + the doc they came
    from, ask Groq to produce a friendly question for each one.

    The SET of placeholders is invariant — caller has already decided what
    must be asked via regex. This function only rewords. On any failure
    (Groq disabled, rate-limited, malformed JSON), returns an empty dict
    and the caller falls back to the template "Please provide your X".

    Returns: {placeholder_name: friendly_question_text}
    """
    if not placeholders:
        return {}
    key, mdl = _resolve(api_key, model)
    if not key:
        return {}
    if _tpd_exhausted() or _groq_auto_approve_mode:
        logger.info("enhance_credential_questions: Groq disabled — caller will use templates")
        return {}

    # Trim doc_text aggressively — Groq just needs context, not the full body.
    # Most credentials are referenced near a "Setup" / "Configuration" /
    # "Environment" heading, but we don't try to be clever here; the first
    # 4000 chars usually contain enough context for naming.
    snippet = (doc_text or "")[:4000]
    bullet_list = "\n".join(f"- {{{p}}}" for p in placeholders)
    system = (
        "You write short, friendly setup questions. For each placeholder "
        "the user must provide, return one question on its own line that "
        "tells them what it is and where to get it (if you know). Do NOT "
        "invent extra questions. Return EXACTLY one line per placeholder, "
        "in the same order. Format each line as:\n"
        "PLACEHOLDER_NAME :: Question text"
    )
    user = (
        f"Build doc context (first 4000 chars):\n{snippet}\n\n"
        f"Placeholders the user must provide:\n{bullet_list}\n\n"
        "Return one 'NAME :: question' line per placeholder, no preamble, "
        "no trailing prose."
    )
    client = _client(key)
    await _groq_throttle()
    try:
        resp = await _create_with_fallback(
            client,
            mdl,
            label="enhance_credential_questions",
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=0.2,
            max_tokens=64 + 64 * len(placeholders),
        )
    except APIStatusError as e:
        if _is_rate_limit(e):
            logger.warning("enhance_credential_questions: Groq 429 — falling back to templates")
            return {}
        if _is_vpn_blocked(e):
            logger.warning(
                "enhance_credential_questions: Groq blocked (likely VPN/firewall) "
                "— switching to Anthropic Haiku for this call",
            )
            try:
                resp = await _haiku_fallback_chat(
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    label="enhance_credential_questions",
                    temperature=0.2,
                    max_tokens=64 + 64 * len(placeholders),
                )
            except GroqError as fb_err:
                logger.warning(
                    "enhance_credential_questions: Haiku fallback also failed (%s) — using templates",
                    fb_err,
                )
                return {}
        else:
            logger.warning("enhance_credential_questions: Groq error %s — falling back to templates", e)
            return {}
    except Exception as e:
        logger.warning("enhance_credential_questions: Groq call failed (%s) — falling back to templates", e)
        return {}

    raw = (resp.choices[0].message.content or "").strip()
    _tpd_record(len(system) + len(user), len(raw))
    out: dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip().lstrip("-*0123456789. ").strip()
        if "::" not in line:
            continue
        name, _, question = line.partition("::")
        name = name.strip().strip("`{}")
        question = question.strip()
        # Match by case-insensitive name. Only accept names we asked about —
        # Groq sometimes invents extra placeholders despite instructions.
        for p in placeholders:
            if p.lower() == name.lower() and question:
                out[p] = question
                break
    return out


async def bulk_enhance_credential_questions(
    placeholders: list[str],
    excerpts: dict[str, str],
    *,
    api_key: str | None = None,
    model: str | None = None,
    chunk_size: int = 25,
) -> dict[str, str]:
    """Friendly questions for ALL credentials across ALL docs in one pass.

    Used by the upfront-collection flow: scan every doc, gather every
    placeholder, then ask Groq once (or in chunks) to write friendly
    wording for every name. The SET of placeholders is invariant — caller
    has already decided what must be asked. This function only rewords.

    Args:
      placeholders: full list of credential names (first-occurrence order).
      excerpts: {name: 2000-char doc snippet} for context.
      chunk_size: max placeholders per Groq call. Defaults to 25 — fits
        comfortably under Groq's per-request token limits even with full
        excerpts. Names beyond this are processed in subsequent chunks
        with the standard 2-second throttle between calls.

    Returns: {placeholder_name: friendly_question_text}. Empty dict on
    total failure; partial dict if some chunks succeeded and others
    didn't (caller falls back to "Please provide your X" templates for
    anything missing).
    """
    if not placeholders:
        return {}
    out: dict[str, str] = {}
    # Process in chunks to keep Groq payloads bounded and to let the
    # 2-second inter-call throttle smooth out token usage.
    for i in range(0, len(placeholders), chunk_size):
        chunk = placeholders[i:i + chunk_size]
        # Reuse the single-call helper per chunk — it already has the
        # right rate-limit / TPD / retry handling. We pass a synthesised
        # mini-doc that concatenates the per-placeholder excerpts so each
        # name has its own context.
        mini_doc_parts: list[str] = []
        for name in chunk:
            snippet = (excerpts.get(name) or "").strip()
            if snippet:
                mini_doc_parts.append(f"--- context for {{{name}}} ---\n{snippet}")
        mini_doc = "\n\n".join(mini_doc_parts) if mini_doc_parts else ""
        try:
            partial = await enhance_credential_questions(
                chunk, mini_doc, api_key=api_key, model=model,
            )
            out.update(partial or {})
        except Exception as e:
            logger.warning(
                "bulk_enhance_credential_questions chunk %d-%d failed (%s) — "
                "caller will fall back to template wording for missing names",
                i, i + len(chunk), e,
            )
    logger.info(
        "bulk_enhance_credential_questions: enhanced %d/%d placeholder(s)",
        len(out), len(placeholders),
    )
    return out


async def verify_completion(
    doc_text: str,
    claude_code_output: str,
    *,
    api_key: str | None = None,
    model: str | None = None,
) -> tuple[bool, str]:
    """Decide whether the builder completed what the doc asked.

    Returns (verified, raw_groq_reply).
    """
    key, mdl = _resolve(api_key, model)
    client = _client(key)
    system = (
        "You are a strict QA reviewer. Reply with EXACTLY one token: YES or NO. "
        "Nothing else."
    )
    user = (
        "This is a build document and the builder's output.\n\n"
        f"=== BUILD DOCUMENT ===\n{doc_text}\n\n"
        f"=== BUILDER OUTPUT ===\n{claude_code_output}\n\n"
        "Did the builder complete what the document asked? Reply with only YES or NO."
    )
    if _tpd_exhausted() or _groq_auto_approve_mode:
        raise GroqError("Groq disabled (TPD exhausted or auto-approve mode)")

    async def _attempt() -> tuple[bool, str]:
        await _groq_throttle()
        resp = await _create_with_fallback(
            client,
            mdl,
            label="verify_completion",
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=0.0,
            max_tokens=8,
        )
        raw = (resp.choices[0].message.content or "").strip()
        _tpd_record(len(system) + len(user), len(raw))
        verdict = raw.upper().split()[0] if raw else ""
        return (verdict == "YES", raw)

    try:
        return await _attempt()
    except Exception as e:
        if not _is_rate_limit(e):
            if isinstance(e, APIStatusError):
                raise GroqError(
                    f"Groq error (HTTP {e.status_code}): {e.message}",
                    status_code=e.status_code,
                ) from e
            raise GroqError(f"Groq call failed: {type(e).__name__}: {e}") from e
        logger.warning("verify_completion: Groq rate-limited — sleeping 60s and retrying once")
        await asyncio.sleep(60.0)
        try:
            return await _attempt()
        except Exception as e2:
            if _is_rate_limit(e2):
                raise GroqError("Groq still rate-limited after 60s retry") from e2
            if isinstance(e2, APIStatusError):
                raise GroqError(
                    f"Groq error (HTTP {e2.status_code}): {e2.message}",
                    status_code=e2.status_code,
                ) from e2
            raise GroqError(f"Groq call failed: {type(e2).__name__}: {e2}") from e2


async def verify_completion_tiebreaker(
    doc_text: str,
    claude_code_output: str,
    *,
    anthropic_api_key: str,
    anthropic_model: str | None = None,
) -> tuple[bool, str]:
    """Anthropic Sonnet tiebreaker for verify_completion.

    Used when Groq has either failed (rate limit / disabled) or returned
    NO three times in a row — Sonnet gives a second opinion before we
    either skip the doc or auto-approve as a last resort.

    Returns (verified, raw_reply). Raises LLMError on failure — caller
    decides whether to auto-approve or escalate.
    """
    from helper_program import llm_client

    system = (
        "You are a strict QA reviewer. Reply with EXACTLY one token: YES or NO. "
        "Nothing else."
    )
    user = (
        "This is a build document and the builder's output.\n\n"
        f"=== BUILD DOCUMENT ===\n{doc_text}\n\n"
        f"=== BUILDER OUTPUT ===\n{claude_code_output}\n\n"
        "Did the builder complete what the document asked? Reply with only YES or NO."
    )
    reply, _usage = await llm_client.send_message(
        actor="GROQ_TIEBREAKER",
        messages=[{"role": "user", "content": user}],
        system_prompt=system,
        api_key=anthropic_api_key,
        model=anthropic_model or llm_client.SONNET_FALLBACK_MODEL,
    )
    raw = (reply or "").strip()
    verdict = raw.upper().split()[0] if raw else ""
    return (verdict == "YES", raw)


async def get_next_doc_intro(
    doc_text: str,
    *,
    api_key: str | None = None,
    model: str | None = None,
) -> str:
    """Return a one-line summary of what the doc wants built."""
    key, mdl = _resolve(api_key, model)
    client = _client(key)
    system = "Reply with ONE concise sentence (max 25 words). No preamble."
    user = (
        "Summarize what this build document is asking the builder to create, "
        "in one sentence:\n\n"
        f"---\n{doc_text}\n---"
    )
    if _tpd_exhausted() or _groq_auto_approve_mode:
        return ""
    await _groq_throttle()
    try:
        resp = await _create_with_fallback(
            client,
            mdl,
            label="get_next_doc_intro",
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=0.2,
            max_tokens=120,
        )
    except APIStatusError as e:
        if _is_rate_limit(e):
            logger.warning("get_next_doc_intro: Groq 429 — returning empty intro")
            return ""
        raise GroqError(
            f"Groq error (HTTP {e.status_code}): {e.message}", status_code=e.status_code
        ) from e
    except Exception as e:
        if _is_rate_limit(e):
            return ""
        raise GroqError(f"Groq call failed: {type(e).__name__}: {e}") from e
    raw = (resp.choices[0].message.content or "").strip()
    _tpd_record(len(system) + len(user), len(raw))
    return raw.splitlines()[0].strip() if raw else ""


async def simplify_for_human(
    raw_message: str,
    *,
    session_name: str = "",
    urgency_hint: str = "needs_input",
    progress: dict | None = None,
    api_key: str | None = None,
    model: str | None = None,
) -> dict:
    """Rewrite a raw technical [TO:HUMAN] ping as a phone-readable message for Charlie.

    Returns a dict:
        {
            "emoji": "🔑" | "⚠️" | "✅" | "❓",
            "summary": "one-line plain-English description of what happened",
            "action": "one clear action Charlie should take",
            "location": "Dashboard → <session>" or "VS Code terminal",
            "urgency": "needs_input" | "error" | "complete" | "question",
            "progress": "📄 Doc 3/8 · Turn 47 · 37%" (or "" when no context),
        }

    Falls back to a safe generic dict if Groq is unavailable or parsing fails —
    this function never raises. Discord is a notification, not a dependency.
    """
    progress_line = _format_progress(progress or {})
    fallback = {
        "emoji": {"error": "⚠️", "complete": "✅", "question": "❓"}.get(urgency_hint, "🔑"),
        "summary": (raw_message or "Helper Program needs your attention.").strip().splitlines()[0][:200],
        "action": "Open the dashboard and take a look.",
        "location": f"Dashboard → {session_name}" if session_name else "Dashboard",
        "urgency": urgency_hint,
        "progress": progress_line,
    }

    key, mdl = _resolve(api_key, model)
    if not key:
        return fallback

    system = (
        "You summarize notifications for a non-technical person named Charlie. "
        "A software build system needs his attention. Reply with ONLY a JSON "
        "object. No prose, no markdown, no code fences. Required keys: "
        "emoji, summary, action, location, urgency."
    )
    user = (
        f"Session name: {session_name or '(unnamed)'}\n\n"
        f"Raw technical message:\n{raw_message}\n\n"
        "Write a JSON object with these exact keys:\n"
        '  "emoji": a single emoji matching urgency — 🔑 for credentials/API keys, '
        "⚠️ for errors/failures, ✅ for completion, ❓ for clarifying questions\n"
        '  "summary": one plain-English sentence describing what happened (no jargon, '
        "no variable names, no stack traces). If it needs an API key or credential, "
        "name it simply: 'your Stripe key' not 'STRIPE_SECRET_KEY'. Max 120 chars.\n"
        '  "action": one clear action Charlie should take — imperative, phone-friendly, '
        "max 100 chars (e.g. 'Paste your Stripe secret key in the dashboard.')\n"
        '  "location": where to do it — prefer "Dashboard \u2192 {session}" unless the '
        "raw message explicitly references VS Code or a terminal\n"
        '  "urgency": one of "needs_input", "error", "complete", "question"\n\n'
        "Return ONLY the JSON object."
    )
    if _tpd_exhausted() or _groq_auto_approve_mode:
        return fallback
    try:
        client = _client(key)
        await _groq_throttle()
        resp = await _create_with_fallback(
            client,
            mdl,
            label="simplify_for_human",
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=0.2,
            max_tokens=300,
            response_format={"type": "json_object"},
        )
    except Exception as e:
        logger.warning("simplify_for_human: Groq call failed (%s) — using fallback", e)
        return fallback

    raw = (resp.choices[0].message.content or "").strip()
    _tpd_record(len(system) + len(user), len(raw))
    obj = _extract_json_object(raw)
    if not obj:
        logger.warning("simplify_for_human: could not parse Groq JSON — using fallback")
        return fallback

    def _pick(key_name: str, default: str, max_len: int) -> str:
        v = obj.get(key_name)
        if not isinstance(v, str) or not v.strip():
            return default
        return v.strip()[:max_len]

    emoji = _pick("emoji", fallback["emoji"], 8)
    summary = _pick("summary", fallback["summary"], 200)
    action = _pick("action", fallback["action"], 200)
    location = _pick("location", fallback["location"], 120)
    urgency = _pick("urgency", fallback["urgency"], 30)
    if urgency not in {"needs_input", "error", "complete", "question"}:
        urgency = fallback["urgency"]
    return {
        "emoji": emoji,
        "summary": summary,
        "action": action,
        "location": location,
        "urgency": urgency,
        "progress": progress_line,
    }


def _format_progress(ctx: dict) -> str:
    """Render a short 'Doc N/M · Turn T · P%' line from a progress context.

    ctx keys (all optional):
        doc_index (0-based), doc_total, turn, max_turns.
    Returns '' when nothing useful is supplied.
    """
    parts: list[str] = []
    try:
        d_idx = ctx.get("doc_index")
        d_tot = ctx.get("doc_total")
        if d_idx is not None and d_tot:
            parts.append(f"📄 Doc {int(d_idx) + 1}/{int(d_tot)}")
    except Exception:
        pass
    try:
        turn = ctx.get("turn")
        max_turns = ctx.get("max_turns")
        if turn is not None:
            parts.append(f"Turn {int(turn)}")
        if turn is not None and max_turns:
            pct = int(100 * int(turn) / max(1, int(max_turns)))
            parts.append(f"{pct}% complete")
    except Exception:
        pass
    return " · ".join(parts)


# FIX 1 — hard cap on tasks-per-part when splitting an over-complex doc.
# Lowered 5 -> 4 so philosophical / multi-concern docs get MORE parts with
# LESS in each part. More buffer per part = Claude Code is less likely to
# silent-hang on the complexity tail.
MAX_TASKS_PER_SPLIT = 4


async def split_document(
    doc_text: str,
    *,
    api_key: str | None = None,
    model: str | None = None,
    max_tasks_per_part: int = MAX_TASKS_PER_SPLIT,
) -> list[dict]:
    """U3: split an over-complex build doc into 2-3 smaller, focused docs.

    Returns a list of ``{"title": str, "content": str}`` dicts with at least
    two entries. Falls back to a simple 50/50 text split when Groq fails or
    returns unusable output — we never drop the doc.

    ``max_tasks_per_part`` caps the number of distinct tasks Groq packs into
    each split part (defaults to MAX_TASKS_PER_SPLIT = 4).
    """
    doc_text = (doc_text or "").strip()
    if not doc_text:
        return []

    def _halves() -> list[dict]:
        lines = doc_text.splitlines()
        mid = max(1, len(lines) // 2) if lines else 0
        part_a = "\n".join(lines[:mid]).strip() or doc_text[: len(doc_text) // 2]
        part_b = "\n".join(lines[mid:]).strip() or doc_text[len(doc_text) // 2 :]
        return [
            {"title": "Part 1", "content": part_a},
            {"title": "Part 2", "content": part_b},
        ]

    api_key, model = _resolve(api_key, model)
    if not api_key or _tpd_exhausted():
        return _halves()

    prompt = (
        "This build document is too complex for one session. Split it into "
        "2-4 smaller documents, each focused on a single concern. "
        f"Each part may contain AT MOST {max_tasks_per_part} discrete tasks — "
        "err on the side of more parts with fewer tasks each. "
        "Preserve every requirement from the original — nothing may be "
        "dropped. Return ONLY a JSON array of objects with keys \"title\" "
        "and \"content\". No prose, no fences.\n\n"
        f"Document:\n{doc_text}"
    )

    try:
        await _groq_throttle()
        client = _client(api_key)
        try:
            resp = await _create_with_fallback(
                client,
                model,
                label="split_document",
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                max_tokens=4096,
            )
        except APIStatusError as e:
            if _is_vpn_blocked(e):
                logger.warning(
                    "split_document: Groq blocked (likely VPN/firewall) — "
                    "switching to Anthropic Haiku for this call",
                )
                resp = await _haiku_fallback_chat(
                    messages=[{"role": "user", "content": prompt}],
                    label="split_document",
                    temperature=0.1,
                    max_tokens=4096,
                    response_format={"type": "json_array"},
                )
            else:
                raise
        raw = (resp.choices[0].message.content or "").strip()
        _tpd_record(len(prompt), len(raw))
        parsed = _extract_json_array(raw)
        parts: list[dict] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            content = str(item.get("content") or "").strip()
            if not content:
                continue
            if not title:
                title = f"Part {len(parts) + 1}"
            parts.append({"title": title, "content": content})
            # FIX 1 — allow up to 4 parts now (was 3) so philosophical docs
            # with many concerns get more, smaller slices.
            if len(parts) >= 4:
                break
        if len(parts) >= 2:
            return parts
        logger.warning("split_document: Groq returned <2 usable parts; falling back")
    except Exception as e:
        logger.warning(f"split_document: Groq call failed ({e}); falling back to 50/50")

    return _halves()


async def scan_doc_dependencies(
    doc_text: str,
    all_doc_names: list[str],
    *,
    api_key: str | None = None,
    model: str | None = None,
    timeout: float = 10.0,
) -> list[str]:
    """Identify which of ``all_doc_names`` this doc references / depends on.

    Groq call capped at ``timeout`` seconds; any failure (network, JSON parse,
    Groq outage, TPD exhaustion, missing key) returns ``[]`` so the build is
    never blocked. Only returns names that appear in ``all_doc_names`` — we
    don't invent new doc names.
    """
    doc_text = (doc_text or "").strip()
    if not doc_text or not all_doc_names:
        return []

    # Regex-first pass: any doc name mentioned literally in the text is a
    # dependency regardless of Groq availability. Cheap, deterministic, and
    # works on doc-outage.
    base_deps: list[str] = []
    for nm in all_doc_names:
        if not nm or nm in base_deps:
            continue
        # Match on the filename and on the stem (without extension).
        stem = os.path.splitext(nm)[0] if "." in nm else nm
        pattern = r"\b" + re.escape(stem) + r"\b"
        try:
            if re.search(pattern, doc_text, flags=re.IGNORECASE):
                base_deps.append(nm)
        except re.error:
            continue

    api_key, model = _resolve(api_key, model)
    if not api_key or _tpd_exhausted():
        return base_deps

    # Build a compact prompt — only names, no paths — to keep tokens low.
    names_block = "\n".join(f"- {n}" for n in all_doc_names[:64])
    prompt = (
        "Read the build document below and list which OTHER docs from the "
        "provided list it depends on (references, requires, builds on, or "
        "assumes exist). Only return names that appear in the list; do not "
        "invent new names. Return ONLY a JSON array of strings. No prose, "
        "no fences.\n\n"
        f"Available docs:\n{names_block}\n\nDocument:\n{doc_text[:8000]}"
    )

    async def _call() -> list[str]:
        await _groq_throttle()
        client = _client(api_key)
        resp = await _create_with_fallback(
            client,
            model,
            label="scan_doc_dependencies",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.0,
            max_tokens=512,
        )
        raw = (resp.choices[0].message.content or "").strip()
        _tpd_record(len(prompt), len(raw))
        parsed = _extract_json_array(raw)
        out: list[str] = []
        allowed = {n: n for n in all_doc_names}
        for item in parsed:
            if not isinstance(item, str):
                continue
            nm = item.strip()
            if nm in allowed and nm not in out:
                out.append(nm)
        return out

    try:
        llm_deps = await asyncio.wait_for(_call(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning(
            f"scan_doc_dependencies: Groq timed out after {timeout}s; "
            f"returning regex-only deps ({len(base_deps)})"
        )
        return base_deps
    except Exception as e:
        logger.warning(
            f"scan_doc_dependencies: Groq failed ({e}); returning regex-only "
            f"deps ({len(base_deps)})"
        )
        return base_deps

    # Merge — keep the union but preserve order (regex-first, then Groq-only).
    merged = list(base_deps)
    for nm in llm_deps:
        if nm not in merged:
            merged.append(nm)
    return merged


async def test_api_key(api_key: str, model: str | None = None) -> tuple[bool, str]:
    """Make a tiny call to verify the Groq key. Returns (ok, message)."""
    if not api_key:
        return False, "No Groq API key provided."
    try:
        client = _client(api_key)
        resp = await client.chat.completions.create(
            model=model or _config.DEFAULT_GROQ_MODEL,
            messages=[{"role": "user", "content": "Reply with the single word: pong"}],
            temperature=0.0,
            max_tokens=8,
        )
        out = (resp.choices[0].message.content or "").strip()
        return True, f"Groq API key valid (model said: {out!r})."
    except APIStatusError as e:
        if e.status_code == 401:
            return False, "Invalid Groq API key (401 Unauthorized)."
        return False, f"Groq error (HTTP {e.status_code}): {e.message}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
