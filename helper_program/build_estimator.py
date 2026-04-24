"""Build Time & Cost Estimator.

Sends each build document to Groq for a quick complexity read (estimated
turns, complexity tier, whether it asks for credentials, and whether the work
needs strong reasoning), then projects time & cost across the three runtime
profiles the wizard exposes:

    - sonnet_standard : Sonnet 4.6, normal speed
    - opus_standard   : Opus 4.7, normal speed
    - opus_fast       : Opus 4.7, Fast Mode (same cost, ~58% faster)

The function never raises — Groq failures fall back to a conservative
per-doc estimate so the wizard always shows numbers.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

from groq import APIStatusError, AsyncGroq

from helper_program import config as _config
from helper_program import groq_manager as _gm

logger = logging.getLogger(__name__)

# Per-turn time budgets (seconds) — observed averages for a single
# Claude One <-> Claude Code round trip including verification overhead.
_SECONDS_PER_TURN = {
    "sonnet_standard": 45,
    "opus_standard": 60,
    "opus_fast": 25,
}

# Per-turn cost (USD) — derived from the Phase 1 spec assuming a typical
# turn shape (~3K cached input + 1K output for Sonnet, slightly more for Opus).
# Fast Mode is speed-only — it does NOT change pricing.
_COST_PER_TURN = {
    "sonnet_standard": 0.0084,
    "opus_standard": 0.014,
    "opus_fast": 0.014,
}

_PROFILE_LABELS = {
    "sonnet_standard": "Sonnet 4.6 (Standard)",
    "opus_standard": "Opus 4.7 (Standard)",
    "opus_fast": "Opus 4.7 (Fast Mode)",
}

_PROFILE_MODEL = {
    "sonnet_standard": "claude-sonnet-4-6",
    "opus_standard": "claude-opus-4-7",
    "opus_fast": "claude-opus-4-7",
}

_PROFILE_FAST = {
    "sonnet_standard": False,
    "opus_standard": False,
    "opus_fast": True,
}

# 3-option wizard schema — Fast / Balanced / Thorough. Each option maps to
# concrete runtime settings (model id, overnight toggle, fast_mode) that the
# UI applies when the card is selected.
# Calibrated against the real Jarvis build: 1,107 turns cost $40.82 = $0.037/turn
# average across a Sonnet+occasional-Opus run. Fast/Balanced/Thorough are anchored
# to that observation instead of the old spec-sheet numbers.
_OPTION_SPEC: dict = {
    "fast": {
        "label": "FAST DEPLOY",
        "model": "claude-sonnet-4-6",
        "overnight_mode": False,
        "fast_mode": False,
        "turns_per_task": 1.0 / 1.5,  # 1.5 tasks/turn
        "overhead_multiplier": 1.20,
        "cost_per_turn_usd": 0.025,
        "seconds_per_turn": 20,
        "completion_rate": 0.75,
        "tradeoff": (
            "Fastest and cheapest. Complex docs may be stubbed rather than "
            "fully built. Good for prototypes."
        ),
    },
    "balanced": {
        "label": "BALANCED MISSION",
        "model": "claude-sonnet-4-6",
        "overnight_mode": False,
        "fast_mode": False,
        "auto_opus_upgrade": True,
        "turns_per_task": 1.0 / 1.2,  # 1.2 tasks/turn
        "overhead_multiplier": 1.40,
        "cost_per_turn_usd": 0.040,
        "seconds_per_turn": 30,
        "completion_rate": 0.88,
        "tradeoff": (
            "Best balance of speed, cost and quality. Recommended for most "
            "projects."
        ),
    },
    "thorough": {
        "label": "THOROUGH SWEEP",
        "model": "claude-opus-4-7",
        "overnight_mode": True,
        "fast_mode": False,
        "turns_per_task": 1.0 / 1.0,  # 1.0 task/turn
        "overhead_multiplier": 1.60,
        "cost_per_turn_usd": 0.080,
        "seconds_per_turn": 45,
        "completion_rate": 0.95,
        "tradeoff": (
            "Highest quality and completion rate. Best for production "
            "projects where quality matters most."
        ),
    },
}


def _read_doc_text(path: str, max_chars: int = 12000) -> str:
    """Best-effort text read for a doc file. Truncates very large docs so
    Groq doesn't blow past the model's context for a quick estimate."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except Exception as e:
        logger.warning("estimator: could not read %s: %s", path, e)
        return ""
    if len(text) > max_chars:
        return text[:max_chars] + "\n\n[…truncated for estimation…]"
    return text


def _format_seconds(total_s: int) -> str:
    """Human-friendly duration: '12 min', '1 h 24 min', '6 h 10 min'."""
    if total_s < 60:
        return f"{total_s} sec"
    minutes = round(total_s / 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, mins = divmod(minutes, 60)
    if mins == 0:
        return f"{hours} h"
    return f"{hours} h {mins} min"


def _count_tasks_in_text(text: str) -> int:
    """Rough task count — numbered steps, bullet items, or checklist items.

    Looks for lines starting with "1.", "- ", "* ", "[ ]", or "- [ ]". Clamped
    to [1, 200] so a garbage file can't skew the estimator. Used by the 3-option
    projection as the `total_tasks` denominator.
    """
    if not text:
        return 1
    import re
    count = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if re.match(r"^(\d+[\.)]\s|[-*+]\s+|\[\s?[xX ]?\s?\]\s|- \[\s?[xX ]?\s?\])", stripped):
            count += 1
    return max(1, min(200, count))


def _heuristic_estimate(text: str) -> dict:
    """Conservative fallback when Groq is unreachable.

    Estimates turns from doc length (~1 turn per 200 lines, min 5, max 80)
    and flags reasoning if the doc mentions algorithms / architecture.
    """
    lines = (text or "").count("\n") + 1
    estimated = max(5, min(80, lines // 200 + 8))
    tasks = _count_tasks_in_text(text or "")
    lower = (text or "").lower()
    reasoning_keywords = (
        "algorithm", "optimi", "architect", "design pattern", "trade-off",
        "tradeoff", "concurren", "distributed", "consensus",
    )
    needs_reasoning = any(k in lower for k in reasoning_keywords)
    has_creds = any(k in lower for k in ("api key", "secret", "credential", "token", "env var"))
    complexity = (
        "complex" if estimated > 40
        else "moderate" if estimated > 15
        else "simple"
    )
    return {
        "estimated_turns": estimated,
        "estimated_tasks": tasks,
        "complexity": complexity,
        "needs_credentials": has_creds,
        "needs_strong_reasoning": needs_reasoning,
        "reasoning_note": (
            "Document mentions architecture or algorithm work."
            if needs_reasoning
            else "Looks like routine implementation work."
        ),
        "source": "heuristic",
    }


async def _analyze_one_doc(
    client: AsyncGroq,
    model: str,
    filename: str,
    text: str,
) -> dict:
    """Ask Groq to score one doc. Returns a dict with the canonical fields."""
    if not text.strip():
        return {
            "filename": filename,
            **_heuristic_estimate(""),
            "source": "empty",
        }

    system = (
        "You analyze software build documents and estimate how much agentic "
        "work they will require. Reply with ONLY a JSON object, no prose, no "
        "markdown, no code fences."
    )
    user = (
        "Analyze this build document and return JSON with these EXACT keys:\n"
        '  "estimated_turns": integer between 3 and 100 — how many '
        "Claude One <-> Claude Code round trips this doc will likely take "
        "to complete. Most docs land between 8 and 40.\n"
        '  "complexity": one of "simple", "moderate", "complex".\n'
        '  "needs_credentials": boolean — does the doc require API keys, '
        "secrets, or environment variables to be supplied by the user?\n"
        '  "needs_strong_reasoning": boolean — does the work require '
        "non-trivial reasoning (architecture decisions, complex algorithms, "
        "concurrency, novel design)? Routine CRUD/UI/glue work = false.\n"
        '  "reasoning_note": one short sentence explaining the reasoning '
        "verdict in plain English (max 25 words).\n\n"
        f"DOCUMENT (filename: {filename}):\n---\n{text}\n---\n\n"
        "Return ONLY the JSON object."
    )
    try:
        resp = await client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=0.0,
            max_tokens=400,
            response_format={"type": "json_object"},
        )
        raw = (resp.choices[0].message.content or "").strip()
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError("not a JSON object")
    except APIStatusError:
        # Let 429 (and other status errors) propagate so the caller can
        # apply rate-limit retry logic. Other failures fall through below.
        raise
    except Exception as e:
        logger.warning("estimator: Groq analysis failed for %s (%s) — falling back", filename, e)
        h = _heuristic_estimate(text)
        return {"filename": filename, **h}

    turns = obj.get("estimated_turns")
    try:
        turns = int(turns)
    except (TypeError, ValueError):
        turns = _heuristic_estimate(text)["estimated_turns"]
    turns = max(3, min(100, turns))

    complexity = obj.get("complexity")
    if complexity not in {"simple", "moderate", "complex"}:
        complexity = (
            "complex" if turns > 40
            else "moderate" if turns > 15
            else "simple"
        )

    needs_creds = bool(obj.get("needs_credentials", False))
    needs_reasoning = bool(obj.get("needs_strong_reasoning", False))
    note_raw = obj.get("reasoning_note")
    note = note_raw.strip() if isinstance(note_raw, str) and note_raw.strip() else (
        "Requires careful design decisions." if needs_reasoning
        else "Routine implementation work."
    )
    return {
        "filename": filename,
        "estimated_turns": turns,
        "estimated_tasks": _count_tasks_in_text(text),
        "complexity": complexity,
        "needs_credentials": needs_creds,
        "needs_strong_reasoning": needs_reasoning,
        "reasoning_note": note[:200],
        "source": "groq",
    }


def _projected(profile: str, total_turns: int) -> dict:
    sec = _SECONDS_PER_TURN[profile] * total_turns
    cost = round(_COST_PER_TURN[profile] * total_turns, 2)
    return {
        "profile": profile,
        "label": _PROFILE_LABELS[profile],
        "model": _PROFILE_MODEL[profile],
        "fast_mode": _PROFILE_FAST[profile],
        "seconds_per_turn": _SECONDS_PER_TURN[profile],
        "cost_per_turn_usd": _COST_PER_TURN[profile],
        "total_seconds": sec,
        "total_time_human": _format_seconds(sec),
        "total_cost_usd": cost,
    }


def _build_options(total_tasks: int, complex_doc_count: int) -> list[dict]:
    """Project Fast / Balanced / Thorough from a single task count.

    The three options share task count but diverge on turns-per-task, cost-per-turn,
    seconds-per-turn, overhead, and completion rate — exactly as specified in
    _OPTION_SPEC. Complex docs get a small completion-rate penalty on Fast to
    reflect the stubbing risk.
    """
    out: list[dict] = []
    tasks = max(1, int(total_tasks))
    for key in ("fast", "balanced", "thorough"):
        spec = _OPTION_SPEC[key]
        raw_turns = tasks * spec["turns_per_task"]
        turns = int(round(raw_turns * spec["overhead_multiplier"]))
        turns = max(1, turns)
        total_cost = round(turns * spec["cost_per_turn_usd"], 2)
        total_sec = int(turns * spec["seconds_per_turn"])
        completion = spec["completion_rate"]
        if key == "fast" and complex_doc_count > 0:
            completion = max(0.60, completion - 0.05 * min(complex_doc_count, 3))
        option = {
            "key": key,
            "label": spec["label"],
            "model": spec["model"],
            "overnight_mode": spec["overnight_mode"],
            "fast_mode": spec["fast_mode"],
            "auto_opus_upgrade": bool(spec.get("auto_opus_upgrade", False)),
            "estimated_turns": turns,
            "estimated_cost_usd": total_cost,
            "estimated_cost_human": f"${total_cost:.2f}",
            "estimated_seconds": total_sec,
            "estimated_time_human": _format_seconds(total_sec),
            "completion_rate": round(completion, 2),
            "completion_rate_human": f"{int(round(completion * 100))}%",
            "tradeoff": spec["tradeoff"],
            "recommended": key == "balanced",
        }
        out.append(option)
    return out


def _recommend(total_turns: int, any_reasoning: bool) -> tuple[str, str]:
    """Apply the IMP 2 decision matrix. Returns (profile_key, plain_english)."""
    if any_reasoning and total_turns > 50:
        return (
            "opus_fast",
            (
                f"This build needs strong reasoning AND is large "
                f"({total_turns} turns). Opus is the right brain; Fast Mode "
                f"keeps it from dragging on for hours."
            ),
        )
    if any_reasoning:
        return (
            "opus_standard",
            (
                f"This build needs strong reasoning but is small "
                f"({total_turns} turns). Opus delivers the quality with no "
                f"need for the Fast Mode premium."
            ),
        )
    return (
        "sonnet_standard",
        (
            f"This is mostly routine implementation work "
            f"({total_turns} turns). Sonnet is plenty capable and a third "
            f"the cost of Opus."
        ),
    )


async def estimate_build(
    docs: list[Any],
    api_key: str | None = None,
    model: str | None = None,
) -> dict:
    """Project time and cost for a full build across all three runtime profiles.

    `docs` is a list of either dict items (with at least `filename` and
    `path`) or raw strings (treated as filesystem paths). Empty list returns
    an empty estimate without calling Groq.
    """
    cfg = _config.get_config() or {}
    g = cfg.get("groq") or {}
    key = (api_key if api_key is not None else g.get("api_key", "")) or ""
    mdl = (model or g.get("model", "") or _config.DEFAULT_GROQ_MODEL)

    # Normalize docs into [(filename, text), ...] tuples. Each entry can be:
    #   - {"filename": ..., "text": ...}  (wizard pre-upload — text already in memory)
    #   - {"filename": ..., "path": ...}  (post-upload doc record)
    #   - "/abs/path/to/doc.md"           (string path)
    norm: list[tuple[str, str]] = []
    for d in docs or []:
        if isinstance(d, dict):
            fname = d.get("filename") or os.path.basename(d.get("path", "")) or "doc"
            text = d.get("text")
            if isinstance(text, str) and text.strip():
                norm.append((fname, text[:12000]))
                continue
            path = d.get("path", "")
        else:
            path = str(d)
            fname = os.path.basename(path)
        if path:
            norm.append((fname, _read_doc_text(path)))

    if not norm:
        return {
            "documents": [],
            "total_turns": 0,
            "total_tasks": 0,
            "complex_doc_count": 0,
            "estimates": [],
            "options": _build_options(0, 0),
            "recommendation": "sonnet_standard",
            "recommended_option": "balanced",
            "recommendation_reason": "No documents uploaded yet.",
            "notes": ["Upload at least one build doc to see an estimate."],
        }

    # If we have no Groq key, OR Groq is already in TPD-exhausted/auto-approve
    # mode, skip the API and use heuristics for every doc. The TPD short-circuit
    # is what fixes the wizard's "Failed to fetch": without it, 25+ docs each
    # taking the per-doc 2s gap + retry-after wait + 5s retry can run for several
    # minutes — long enough for the browser fetch to time out.
    groq_disabled = (
        not key
        or _gm.is_auto_approve_mode()
        or _gm._tpd_exhausted()
    )
    if groq_disabled:
        per_doc: list[dict] = [
            {"filename": fname, **_heuristic_estimate(text)} for fname, text in norm
        ]
        if not key:
            notes = ["Estimate based on document length only — add a Groq key in Settings for a smarter read."]
        else:
            notes = ["Estimate based on document length only — Groq daily limit reached."]
    else:
        client = AsyncGroq(api_key=key)
        per_doc = []
        # Sequential analysis with a 2s gap between docs — Groq's free tier
        # rate-limits aggressively if multiple requests hit at once. On 429
        # we wait 5s and retry the same doc one more time; if it still fails
        # we silently drop to the heuristic estimate.
        # FIX: as soon as we hit a TPD-style 429, stop calling Groq entirely
        # for the rest of this estimate — every remaining doc would just
        # eat another 5s+5s round-trip on the same depleted bucket and the
        # browser fetch would time out before we finished. After the switch
        # we still produce per-doc estimates via the heuristic path.
        groq_dead_for_this_call = False
        for i, (fname, text) in enumerate(norm):
            if groq_dead_for_this_call:
                per_doc.append({"filename": fname, **_heuristic_estimate(text)})
                continue
            if i > 0:
                await asyncio.sleep(2)
            try:
                result = await _analyze_one_doc(client, mdl, fname, text)
            except APIStatusError as e:
                err_text = (str(e) or "").lower()
                is_tpd = (
                    e.status_code == 429
                    and ("tpd" in err_text or "tokens per day" in err_text)
                )
                if is_tpd:
                    logger.warning(
                        "estimator: Groq TPD exhausted at doc %s — switching "
                        "remaining %d docs to heuristic to avoid browser timeout",
                        fname, len(norm) - i,
                    )
                    groq_dead_for_this_call = True
                    result = {"filename": fname, **_heuristic_estimate(text)}
                elif e.status_code == 429:
                    logger.warning(
                        "estimator: Groq 429 for %s — waiting 5s and retrying once",
                        fname,
                    )
                    await asyncio.sleep(5)
                    try:
                        result = await _analyze_one_doc(client, mdl, fname, text)
                    except Exception as e2:
                        logger.warning(
                            "estimator: retry failed for %s (%s) — using heuristic",
                            fname, e2,
                        )
                        result = {"filename": fname, **_heuristic_estimate(text)}
                else:
                    logger.warning(
                        "estimator: Groq HTTP %s for %s — using heuristic",
                        e.status_code, fname,
                    )
                    result = {"filename": fname, **_heuristic_estimate(text)}
            except Exception as e:
                logger.warning(
                    "estimator: unexpected error for %s (%s) — using heuristic",
                    fname, e,
                )
                result = {"filename": fname, **_heuristic_estimate(text)}
            per_doc.append(result)
        notes = []
        if groq_dead_for_this_call:
            notes.append("Groq daily limit reached partway — remaining docs estimated by length only.")

    total_turns = sum(int(d.get("estimated_turns") or 0) for d in per_doc)
    total_tasks = sum(int(d.get("estimated_tasks") or 0) for d in per_doc)
    complex_doc_count = sum(1 for d in per_doc if d.get("complexity") == "complex")
    any_reasoning = any(bool(d.get("needs_strong_reasoning")) for d in per_doc)
    any_creds = any(bool(d.get("needs_credentials")) for d in per_doc)
    if any_creds:
        notes.append("One or more docs need credentials — you'll be prompted before each one starts.")

    estimates = [_projected(p, total_turns) for p in ("sonnet_standard", "opus_standard", "opus_fast")]
    options = _build_options(total_tasks, complex_doc_count)

    rec_key, rec_reason = _recommend(total_turns, any_reasoning)
    # Which of the 3 options do we nudge the user toward?
    # Complex+reasoning heavy → thorough; trivial → fast; everything else → balanced.
    if any_reasoning and total_turns > 50:
        recommended_option = "thorough"
    elif total_turns <= 15 and not any_reasoning:
        recommended_option = "fast"
    else:
        recommended_option = "balanced"
    for opt in options:
        opt["recommended"] = (opt["key"] == recommended_option)

    return {
        "documents": per_doc,
        "total_turns": total_turns,
        "total_tasks": total_tasks,
        "complex_doc_count": complex_doc_count,
        "estimates": estimates,
        "options": options,
        "recommendation": rec_key,
        "recommended_option": recommended_option,
        "recommendation_reason": rec_reason,
        "any_strong_reasoning": any_reasoning,
        "any_credentials": any_creds,
        "notes": notes,
    }
