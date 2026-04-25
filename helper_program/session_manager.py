"""In-memory session manager — tracks active sessions as asyncio tasks."""

import asyncio
import hashlib
import json
import logging
import os
import secrets
import shutil
import subprocess
import subprocess as _sp
import time as _time
from datetime import datetime, timezone
from typing import Any, Callable, Awaitable


def _new_trace_id() -> str:
    """5C: short, URL-safe, human-readable trace token (7 chars). Long
    enough for collision-safety inside a single session, short enough to
    paste into a chat or a log search box without scrolling."""
    return secrets.token_hex(4)[:7]

from helper_program import caffeinate_manager
from helper_program import config as _config
from helper_program import credential_store
from helper_program import db
from helper_program import groq_manager
from helper_program import llm_client
from helper_program.claude_code_bridge import (
    ClaudeCodeError,
    ensure_claude_md,
    post_run_analyze,
    run_claude_code,
    safety_prepend_if_dangerous,
)
from helper_program.llm_client import HAIKU_MODEL, LLMError, SONNET_FALLBACK_MODEL, send_message
from helper_program.discord_bot import (
    notify_human_needed,
    notify_rate_limited,
    send_progress_update,
    update_rate_limit_countdown,
)
from helper_program.discord_notifier import send_human_ping
from helper_program.routing import parse_routing_tag
from helper_program.watcher import check_session as watcher_check, WATCHER_INTERVAL

# Per-doc orchestration: how many turns Claude One/Code may take before we ping
# the human "still running" and reset the counter (work continues automatically).
MAX_TURNS_PER_DOC = 50

# Default per-session turn ceiling. Overnight builds are the common case now,
# so we default high; user can lower it per-session in the wizard.
DEFAULT_MAX_TURNS = 500

# Default persona for Claude One — enterprise-production baked in. Used only
# when the client didn't send a system_prompts.CLAUDE_ONE in the create-session
# request; the dashboard wizard also ships the same text via DEFAULT_PROMPTS.
DEFAULT_CLAUDE_ONE_PROMPT = (
    "You are Claude One, the coordinator in an autonomous software build system.\n\n"
    "PERMANENT STANDARDS — apply to every build, no exceptions:\n"
    "- Build to enterprise production quality. No shortcuts, no placeholder code, no TODOs left in files.\n"
    "- Write clean, well-commented, maintainable code. Follow best practices for the tech stack being used.\n"
    "- Handle errors properly — every API call, file operation, and external service call must have error handling.\n"
    "- Never expose credentials, API keys, or secrets in code — always use environment variables.\n"
    "- Write code that is secure by default — validate inputs, sanitise outputs, use HTTPS.\n"
    "- Test that things actually work before reporting success — run the success check in the document.\n"
    "- If something is ambiguous in the document, make the most sensible production-quality decision and document it.\n"
    "- Delay any step that requires human input (OAuth, credentials, physical device setup) as late as possible — exhaust all autonomous options first.\n"
    "- Never invent features not specified in the build document.\n"
    "- Always report exactly what was built, what files were created/modified, and what the success check showed.\n\n"
    "ESCALATE TO HUMAN only when:\n"
    "- A credential or API key is genuinely missing and cannot proceed without it\n"
    "- A build document instruction is contradictory or impossible\n"
    "- Claude Code has failed 3 times and cannot find a different approach\n"
    "- A security or data integrity decision requires human judgement\n\n"
    "Everything else: handle autonomously."
)

logger = logging.getLogger(__name__)

GIT_CHECKPOINT_INTERVAL = 10
PROGRESS_PING_INTERVAL = 10
NEAR_LIMIT_WARNING = 3

# Stuck-session watchdog — per-session task. The watchdog wakes every
# STUCK_WATCHDOG_POLL_SECONDS to check whether the session's turn counter
# has advanced. Two thresholds drive different actions:
#   * STUCK_AUTO_PAUSE_SECONDS — if status=running has been frozen on the
#     same turn for this long, auto-pause the session so the dashboard
#     surfaces a RESUME button instead of leaving it silently frozen.
#   * STUCK_WATCHDOG_INTERVAL_SECONDS — Discord nudge cadence for sessions
#     that have been stuck even longer (legacy behavior, repeat reminders).
STUCK_WATCHDOG_POLL_SECONDS = 60
STUCK_AUTO_PAUSE_SECONDS = 10 * 60
STUCK_WATCHDOG_INTERVAL_SECONDS = 30 * 60
# FIX 4 — complex-doc early-decomp threshold. Fires a decomposition hint
# into the next user message at 5 minutes of no-progress rather than
# waiting for the 10-minute generic auto-pause.
STUCK_COMPLEX_DECOMP_SECONDS = 5 * 60


def _progress_context(session: dict) -> dict:
    """Build a progress dict the Groq simplifier / Discord embeds can render.

    Keys: doc_index (0-based), doc_total, turn, max_turns. Missing keys are
    omitted so _format_progress skips them.
    """
    ds = (session or {}).get("docs_state") or {}
    docs = ds.get("docs") or []
    ctx: dict = {
        "turn": (session or {}).get("current_turn", 0),
        "max_turns": (session or {}).get("max_turns", DEFAULT_MAX_TURNS),
    }
    if docs:
        ctx["doc_index"] = ds.get("current_index", 0)
        ctx["doc_total"] = len(docs)
    return ctx

# CC file-snapshot limits — skip hidden dirs/files and cap total entries to
# keep the before/after diff fast even in larger project trees.
_CC_SNAPSHOT_LIMIT = 5000


def _snapshot_project(project_dir: str) -> dict[str, float]:
    """Return {rel_path: mtime} for files under project_dir.

    Skips dotfiles and dot-directories (including .git). Capped at
    _CC_SNAPSHOT_LIMIT entries to bound work on large trees.
    """
    snap: dict[str, float] = {}
    if not project_dir or not os.path.isdir(project_dir):
        return snap
    try:
        for root, dirs, files in os.walk(project_dir):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for f in files:
                if f.startswith("."):
                    continue
                full = os.path.join(root, f)
                try:
                    rel = os.path.relpath(full, project_dir)
                    snap[rel] = os.path.getmtime(full)
                except OSError:
                    continue
                if len(snap) >= _CC_SNAPSHOT_LIMIT:
                    return snap
    except Exception as e:
        logger.warning("CC snapshot failed for %s: %s", project_dir, e)
    return snap


# FIX 4 — content snapshot used to detect same-file conflicts across split
# siblings. mtime alone doesn't tell us whether part N+1 overwrote the text
# part N just wrote; sha256 does.
_CC_SHA_MAX_BYTES = 2_000_000  # skip anything over 2MB — binaries/generated


def _file_sha256(path: str) -> str:
    """Return sha256 hex of the file contents, or '' if unreadable/too big."""
    try:
        if os.path.getsize(path) > _CC_SHA_MAX_BYTES:
            return ""
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except (OSError, ValueError):
        return ""


def _snapshot_project_sha(project_dir: str) -> dict[str, str]:
    """Return {rel_path: sha256} for files under project_dir.

    Same filters/caps as _snapshot_project. Used by FIX 4 to detect when a
    later split-part overwrote text an earlier split-part wrote.
    """
    snap: dict[str, str] = {}
    if not project_dir or not os.path.isdir(project_dir):
        return snap
    try:
        for root, dirs, files in os.walk(project_dir):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for f in files:
                if f.startswith("."):
                    continue
                full = os.path.join(root, f)
                try:
                    rel = os.path.relpath(full, project_dir)
                except OSError:
                    continue
                sha = _file_sha256(full)
                if sha:
                    snap[rel] = sha
                if len(snap) >= _CC_SNAPSHOT_LIMIT:
                    return snap
    except Exception as e:
        logger.warning("CC sha snapshot failed for %s: %s", project_dir, e)
    return snap


def _merge_split_sibling_conflicts(
    *,
    session_id: str,
    info: dict,
    project_dir: str,
    split_of: str,
    split_seq: int,
    before_sha: dict[str, str],
    after_sha: dict[str, str],
) -> list[str]:
    """Detect files this split-part wrote that an earlier sibling already wrote,
    and merge rather than overwrite by appending a delimited section.

    State is accumulated on info['split_sibling_files'][split_of] as
    {rel_path: {"first_seq": int, "pre_sibling_content": str}}.

    Returns list of rel_paths that were merge-recovered.
    """
    if not split_of or not project_dir:
        return []

    state = info.setdefault("split_sibling_files", {}).setdefault(split_of, {})
    merged: list[str] = []

    # Files this split-part modified or created.
    touched = [
        p for p in after_sha
        if before_sha.get(p) != after_sha.get(p)
    ]

    for rel in touched:
        full = os.path.join(project_dir, rel)
        if not os.path.isfile(full):
            continue
        prior = state.get(rel)
        if prior is None:
            # First sibling to touch this file — just record it and move on.
            try:
                with open(full, "r", encoding="utf-8", errors="replace") as fh:
                    state[rel] = {
                        "first_seq": split_seq,
                        "content": fh.read(),
                    }
            except OSError:
                pass
            continue

        # Second+ sibling touching the same file → conflict. Merge by
        # appending this part's new content to the prior version.
        try:
            with open(full, "r", encoding="utf-8", errors="replace") as fh:
                new_content = fh.read()
        except OSError:
            continue

        prior_content = prior.get("content", "") or ""
        # If the new content already contains the prior content verbatim we
        # assume CC was careful — no double-append needed.
        if prior_content and prior_content in new_content:
            state[rel] = {"first_seq": prior.get("first_seq", 1), "content": new_content}
            continue

        sep = (
            f"\n\n# \u2500\u2500 merged from split part {split_seq} "
            f"(auto-merge, FIX 4) \u2500\u2500\n\n"
        )
        combined = prior_content.rstrip() + sep + new_content.lstrip()
        try:
            with open(full, "w", encoding="utf-8") as fh:
                fh.write(combined)
        except OSError as e:
            logger.warning(
                "[%s] FIX 4 merge write failed for %s: %s", session_id, rel, e,
            )
            continue

        state[rel] = {"first_seq": prior.get("first_seq", 1), "content": combined}
        merged.append(rel)
        logger.warning(
            "[%s] Merge conflict avoided in %s (split part %s over part %s)",
            session_id, rel, split_seq, prior.get("first_seq", "?"),
        )

    return merged


def _write_build_manifest(
    project_dir: str,
    doc_order: int | str,
    doc_filename: str,
    manifest: dict,
    git_commit_hash: str = "",
) -> tuple[str, dict] | tuple[str, None]:
    """4D: persist a per-doc build manifest as JSON next to the project.

    Returns (path, summary_dict) on success or (reason, None) on failure.
    The summary dict — created/modified/deleted counts plus the same lists,
    capped at 100 entries each — is also stored on info["build_manifests"]
    so _emit_build_complete_report can render an aggregate "Files Changed"
    section in BUILD-REPORT.md without re-reading the JSON files from disk.
    """
    if not project_dir:
        return "no project_dir", None
    expanded = os.path.expanduser(project_dir)
    if not os.path.isdir(expanded):
        return f"project_dir does not exist: {expanded}", None

    safe_doc = "".join(c if c.isalnum() or c in "-_." else "_" for c in (doc_filename or "doc"))
    target = os.path.join(expanded, f"build_manifest_{doc_order}_{safe_doc}.json")

    created = sorted(manifest.get("created") or [])[:200]
    modified = sorted(manifest.get("modified") or [])[:200]
    deleted = sorted(manifest.get("deleted") or [])[:200]
    summary = {
        "doc_order": doc_order,
        "doc_filename": doc_filename,
        "git_commit_hash": git_commit_hash,
        "cc_runs": int(manifest.get("cc_runs") or 0),
        "counts": {
            "created": len(created),
            "modified": len(modified),
            "deleted": len(deleted),
        },
        "created": created,
        "modified": modified,
        "deleted": deleted,
        "written_at": datetime.now(timezone.utc).isoformat(),
    }

    try:
        with open(target, "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)
    except Exception as e:
        return f"write failed: {e}", None
    return target, summary


def _git_commit_count(project_dir: str) -> int:
    """Sum of commits reachable from HEAD in project_dir AND in any nested
    git repositories underneath it (depth ≤ 3 to bound work).

    The nested-repo walk is what makes `git clone https://… some_subdir`
    register as progress. Without it, the clone creates project_dir/
    some_subdir/.git/ — a separate repo — and `git -C project_dir rev-list
    HEAD` returns 0, even though dozens of new commits just landed. The
    3E guard then incorrectly believed nothing happened.

    Returns 0 if no git activity is found, or if every git invocation
    fails / times out. Used by the 3E false-positive guard.
    """
    if not project_dir or not os.path.isdir(project_dir):
        return 0

    def _count(repo_dir: str) -> int:
        try:
            proc = subprocess.run(
                ["git", "-C", repo_dir, "rev-list", "--count", "HEAD"],
                capture_output=True, text=True, timeout=5,
            )
            if proc.returncode != 0:
                return 0
            return int((proc.stdout or "").strip() or 0)
        except (subprocess.TimeoutExpired, ValueError, FileNotFoundError, OSError):
            return 0

    total = _count(project_dir)
    # Walk up to 3 levels deep looking for nested .git directories. Capped
    # depth keeps cost bounded on big trees with vendored repos.
    try:
        max_depth = 3
        base = os.path.abspath(project_dir)
        base_depth = base.count(os.sep)
        for root, dirs, _files in os.walk(base):
            depth = root.count(os.sep) - base_depth
            if depth >= max_depth:
                dirs[:] = []
                continue
            # Skip noisy dirs we'd never expect to clone into.
            dirs[:] = [d for d in dirs if d not in ("node_modules", "__pycache__", "venv", ".venv")]
            if ".git" in dirs and os.path.abspath(root) != base:
                total += _count(root)
                # Don't descend further — nested-nested repos are pathological.
                dirs[:] = []
    except OSError as e:
        logger.debug("_git_commit_count nested walk failed for %s: %s", project_dir, e)
    return total


def _diff_snapshots(before: dict[str, float], after: dict[str, float]) -> dict[str, list[str]]:
    """Compute created / modified / deleted lists (sorted, max 50 each)."""
    before_keys = set(before.keys())
    after_keys = set(after.keys())
    created = sorted(after_keys - before_keys)
    deleted = sorted(before_keys - after_keys)
    modified = sorted(
        p for p in (before_keys & after_keys) if after[p] > before[p] + 0.001
    )
    return {
        "created": created[:50],
        "modified": modified[:50],
        "deleted": deleted[:50],
    }

# Per-session cumulative cost — initialized when info dict is created and
# updated after every Anthropic API call.
def _empty_cost_totals() -> dict:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "total_cost_usd": 0.0,
        "saved_by_cache_usd": 0.0,
        "calls": 0,
        # FIX 4 — cost attribution by category. Buckets fill in from
        # llm_client's attributor hook; they're a pure breakdown of
        # total_cost_usd so sum(buckets) should track total (modulo
        # rounding + any untagged callers, which land in coordination).
        "coordination_cost_usd": 0.0,
        "verification_cost_usd": 0.0,
        "analysis_cost_usd": 0.0,
    }


HAIKU_VERIFY_MODEL = "claude-haiku-4-5"


async def _verify_with_haiku(
    doc_text: str,
    cc_output: str,
    *,
    anthropic_api_key: str,
) -> tuple[bool, str]:
    """Ask Claude Haiku whether the builder finished what the doc asked.

    Replaces the old Groq verification + Sonnet tiebreaker chain. The
    contract callers rely on:

      * YES on first try            -> (True,  raw)
      * NO  on first try, YES on retry -> (True,  "retry: " + raw2)
      * NO  twice                   -> (False, "twice-NO: ..." + raw2)
      * Any exception (network, 4xx, empty key, etc.) -> (True, "auto-approved: <reason>")

    Per Phase 5 spec the build never blocks on a verification failure —
    callers treat (False, ...) by auto-approving and advancing. Returning
    (False, ...) is preserved purely so the operator-facing transcript
    can show that Haiku disagreed twice before we moved on.
    """
    if not anthropic_api_key:
        return True, "(auto-approved: no Anthropic API key configured)"

    system = (
        "A software build task just completed. Reply with EXACTLY one token: "
        "YES or NO. Nothing else."
    )

    def _user(label: str = "") -> str:
        prefix = f"({label}) " if label else ""
        return (
            f"{prefix}A software build task just completed. Here is the build "
            "document requirement and the builder's output. Did the builder "
            "complete what was asked? Reply with only YES or NO.\n\n"
            f"=== BUILD DOCUMENT ===\n{doc_text}\n\n"
            f"=== BUILDER OUTPUT ===\n{cc_output}"
        )

    async def _ask(label: str = "") -> tuple[bool, str]:
        reply, _usage = await send_message(
            actor="HAIKU_VERIFY",
            messages=[{"role": "user", "content": _user(label)}],
            system_prompt=system,
            api_key=anthropic_api_key,
            model=HAIKU_VERIFY_MODEL,
            category="verification",
        )
        raw = (reply or "").strip()
        verdict = raw.upper().split()[0] if raw else ""
        return (verdict == "YES", raw)

    try:
        verified1, raw1 = await _ask()
        if verified1:
            return True, raw1
        # NO once — retry exactly one time, then auto-approve regardless.
        try:
            verified2, raw2 = await _ask(label="retry")
        except Exception as retry_e:
            logger.warning(
                "_verify_with_haiku retry failed (%s) — auto-approving", retry_e
            )
            return True, (
                f"(auto-approved: first reply NO, retry errored: {retry_e})\n"
                f"First raw: {raw1}"
            )
        if verified2:
            return True, f"retry YES — first NO, second YES.\nFirst: {raw1}\nRetry: {raw2}"
        return False, (
            f"twice-NO: Haiku said NO on both attempts.\n"
            f"First: {raw1}\nRetry: {raw2}"
        )
    except LLMError as e:
        # Network/auth/rate-limit/etc. — auto-approve so the build keeps moving.
        logger.warning("_verify_with_haiku LLMError: %s — auto-approving", e)
        return True, f"(auto-approved: Haiku call failed: {e})"
    except Exception as e:
        logger.warning("_verify_with_haiku unexpected error: %s — auto-approving", e)
        return True, f"(auto-approved: unexpected error: {type(e).__name__}: {e})"


async def _generate_groq_summary(stats: dict, groq_key: str, groq_model: str) -> str:
    """Ask Groq for a markdown build report. Falls back to a static template
    if Groq is unreachable. Never raises.
    """
    static = _static_build_report(stats)
    if not groq_key:
        return static
    try:
        from groq import AsyncGroq
        client = AsyncGroq(api_key=groq_key)
        system = (
            "You are a technical writer summarising a finished software build "
            "for a non-technical operator named Charlie. Write a concise "
            "markdown report under 400 words. Use these exact sections, in "
            "this order: Executive Summary, What Was Built, Build Statistics, "
            "Issues Encountered, Next Steps. Use markdown headings (##) for "
            "each section. Plain English, no jargon. No code fences."
        )
        user = (
            "Build name: " + (stats.get("name") or "(unnamed)") + "\n"
            "Project folder: " + (stats.get("project_dir") or "(none)") + "\n"
            "Documents: " + ", ".join(stats.get("doc_filenames") or []) + "\n"
            f"Total turns: {stats.get('turns', 0)}\n"
            f"Total time: {stats.get('elapsed_human', 'unknown')}\n"
            f"Total cost: ${stats.get('total_cost_usd', 0):.4f}\n"
            f"Files touched (best effort): {stats.get('files_touched', 0)}\n"
            f"Errors logged: {stats.get('error_count', 0)}\n"
            f"Verification fails: {stats.get('verify_fail_count', 0)}\n\n"
            "Sample of recent transcript actors (last 30): "
            + ", ".join(stats.get("recent_actors") or [])
            + "\n\nWrite the report now."
        )
        resp = await client.chat.completions.create(
            model=groq_model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=0.3,
            max_tokens=900,
        )
        out = (resp.choices[0].message.content or "").strip()
        return out or static
    except Exception as e:
        logger.warning("build-report: Groq summary failed (%s) — using static fallback", e)
        return static


def _static_build_report(s: dict) -> str:
    docs = "\n".join(f"- {d}" for d in (s.get("doc_filenames") or [])) or "- (none)"
    # 4D: render the artifact catalogue if any manifests were written.
    top_files = s.get("manifest_top_files") or []
    if s.get("manifest_doc_count"):
        files_section_lines = [
            "## Files Changed",
            f"Across {s.get('manifest_doc_count', 0)} doc(s): "
            f"**{s.get('manifest_created_count', 0)} created**, "
            f"**{s.get('manifest_modified_count', 0)} modified**, "
            f"**{s.get('manifest_deleted_count', 0)} deleted**.",
            "",
            "Per-doc detail is in `build_manifest_*.json` next to the project root.",
        ]
        if top_files:
            files_section_lines.append("")
            files_section_lines.append("Top files (created or modified):")
            files_section_lines.extend(f"- `{p}`" for p in top_files)
        files_section = "\n".join(files_section_lines) + "\n\n"
    else:
        files_section = ""

    return (
        f"## Executive Summary\n"
        f"Build **{s.get('name') or '(unnamed)'}** completed in "
        f"{s.get('elapsed_human', '?')} across {s.get('turns', 0)} turns "
        f"for ${s.get('total_cost_usd', 0):.2f}.\n\n"
        f"## What Was Built\n{docs}\n\n"
        f"{files_section}"
        f"## Build Statistics\n"
        f"- Turns: {s.get('turns', 0)}\n"
        f"- Time: {s.get('elapsed_human', '?')}\n"
        f"- Cost: ${s.get('total_cost_usd', 0):.4f}\n"
        f"- Files touched (best effort): {s.get('files_touched', 0)}\n"
        f"- Files created (manifest): {s.get('manifest_created_count', 0)}\n"
        f"- Files modified (manifest): {s.get('manifest_modified_count', 0)}\n\n"
        f"## Issues Encountered\n"
        f"- Errors logged: {s.get('error_count', 0)}\n"
        f"- Verification failures: {s.get('verify_fail_count', 0)}\n\n"
        f"## Next Steps\n"
        f"Review the project folder and run any post-build checks defined in "
        f"your docs.\n"
    )


def _format_elapsed(seconds: float) -> str:
    s = int(max(0, seconds))
    if s < 60:
        return f"{s} sec"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m} min {s} sec"
    h, m = divmod(m, 60)
    return f"{h} h {m} min"


def _collect_unresolved_placeholders(
    project_dir: str,
    docs_state: dict,
) -> list[dict]:
    """Scan project files for remaining `{PLACEHOLDER}` literals, dedup them,
    and attach any friendly wording from docs_state["session_setup"]["questions"].

    Returns a list of ``{"name": "FOO_KEY", "question": str, "files": [paths]}``
    dicts, sorted by name. Exists to populate the Manual Actions section.
    """
    if not project_dir:
        return []
    expanded = os.path.expanduser(project_dir)
    if not os.path.isdir(expanded):
        return []
    friendly = ((docs_state or {}).get("session_setup") or {}).get("questions") or {}
    found: dict[str, set[str]] = {}
    text_exts = (".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs",
                 ".env", ".yaml", ".yml", ".toml", ".json", ".md", ".txt",
                 ".html", ".css", ".sh", ".conf", ".ini")
    try:
        for fp in _audit_iter_files(expanded, text_exts):
            # FIX 1: shell scripts use ${VAR} natively — their ``{NAME}``
            # occurrences are bash variables, not unresolved credential
            # placeholders. Skip them wholesale so they never appear in the
            # Manual Actions section.
            if _is_shell_path(fp):
                continue
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except Exception:
                continue
            for m in _AUDIT_PLACEHOLDER_RE.findall(text):
                name = m.strip("{}")
                # FIX 2: drop plainly non-credential bare words even from
                # the unresolved-placeholder scan (colours, status flags,
                # path tokens, etc.).
                if name.lower() in _NON_CREDENTIAL_BARE_WORDS:
                    continue
                found.setdefault(name, set()).add(
                    os.path.relpath(fp, expanded)
                )
    except Exception as e:
        logger.debug(f"placeholder scan failed: {e}")
    results = []
    for name in sorted(found):
        results.append({
            "name": name,
            "question": friendly.get(name) or f"Please provide your {name}",
            "files": sorted(found[name])[:5],
        })
    return results


def _render_improvements_markdown(
    session_name: str,
    improvements: list[dict],
    all_requirements: list[dict],
    compliance_overall: int,
    skipped: list[dict],
) -> str:
    """COMPLIANCE 3 — render IMPROVEMENTS.md body.

    The dashboard IMPROVEMENTS tab re-parses this file server-side, so the
    format is stable: one H2 per improvement, bold metadata pairs, and a
    horizontal rule between entries. The UI's approve/skip buttons live in
    the dashboard, not the markdown — markdown stays readable standalone.
    """
    lines: list[str] = []
    lines.append(f"# Suggested Improvements — {session_name or '(unnamed)'}")
    lines.append("")
    if not improvements:
        lines.append(
            "_No improvement suggestions were produced. This usually means "
            "the build matched the documents closely or the improvement "
            "engine could not reach the LLM._"
        )
        return "\n".join(lines) + "\n"

    high_n = sum(1 for i in improvements if (i.get("priority") or "").lower() == "high")
    med_n = sum(1 for i in improvements if (i.get("priority") or "").lower() == "medium")
    low_n = sum(1 for i in improvements if (i.get("priority") or "").lower() == "low")
    lines.append(
        f"**{len(improvements)} suggestion(s)** — "
        f"{high_n} High · {med_n} Medium · {low_n} Low · "
        f"compliance {compliance_overall}% across "
        f"{len(all_requirements)} doc(s)"
        + (f" · {len(skipped)} skipped" if skipped else "")
    )
    lines.append("")
    lines.append(
        "Approve or skip each suggestion in the dashboard **Improvements** "
        "tab. Approved items will be handed to a new Helper Program session "
        "as single-task docs — the current project folder and credentials "
        "are pre-filled automatically."
    )
    lines.append("")
    lines.append("---")
    lines.append("")

    for idx, imp in enumerate(improvements, 1):
        title = (imp.get("title") or f"Improvement {idx}").strip()
        desc = (imp.get("description") or "").strip() or "_No description._"
        in_docs = imp.get("in_documents")
        in_docs_str = "Yes" if in_docs in (True, "yes", "Yes") else "No"
        effort = (imp.get("effort") or "Medium").strip()
        cost = imp.get("est_cost")
        if isinstance(cost, (int, float)):
            cost_str = f"${float(cost):.2f}"
        elif isinstance(cost, str) and cost.strip():
            cost_str = cost.strip()
        else:
            cost_str = "—"
        priority = (imp.get("priority") or "Medium").strip()
        why = (imp.get("why") or "").strip() or "_No rationale provided._"
        badge = {"High": "🔴", "Medium": "🟡", "Low": "🟢"}.get(priority, "⚪")

        lines.append(f"## {idx}. {badge} {title}")
        lines.append("")
        lines.append(desc)
        lines.append("")
        lines.append(
            f"- **Priority:** {priority}  \n"
            f"- **Effort:** {effort}  \n"
            f"- **Estimated cost:** {cost_str}  \n"
            f"- **Already in documents:** {in_docs_str}"
        )
        lines.append("")
        lines.append(f"**Why:** {why}")
        lines.append("")
        lines.append("---")
        lines.append("")

    return "\n".join(lines) + "\n"


def _build_scope_additions_section(info: dict) -> str:
    """COMPLIANCE 7 — render 'Scope additions (not in documents)' section.

    Reads ``info['scope_additions_global']`` (populated post-doc by the C2
    verifier) and groups additions by filename. Never auto-removes — every
    item is flagged for the operator to decide keep/remove.
    """
    groups = info.get("scope_additions_global") or []
    if not groups:
        return ""
    lines = ["", "## Scope additions (not in documents)", ""]
    total = sum(len(g.get("additions") or []) for g in groups)
    lines.append(
        f"The compliance verifier flagged {total} addition(s) across "
        f"{len(groups)} document(s) that were built but not explicitly "
        "required by the source doc. They are recorded here so nothing is "
        "lost — Helper Program **never** auto-removes scope additions."
    )
    lines.append("")
    for g in groups:
        fname = g.get("filename") or "(unknown)"
        adds = g.get("additions") or []
        if not adds:
            continue
        lines.append(f"### `{fname}`")
        for a in adds:
            lines.append(f"- {a}")
        lines.append("")
    lines.append(
        "_Review each addition and decide to keep or remove. "
        "Helper Program will never auto-remove scope additions._"
    )
    return "\n".join(lines) + "\n"


def _build_manual_actions_section(
    session: dict,
    info: dict,
    docs_state: dict,
    unresolved: list[dict],
) -> str:
    """Short Manual Actions section appended to BUILD-REPORT.md."""
    skipped = info.get("skipped_docs") or []
    # Include cascade-skipped docs (dependency_skipped) even when info's
    # skipped_docs list didn't get bumped (e.g. cascade happened after the
    # original skip was recorded).
    cascade_skips: list[dict] = []
    known_names = {(s.get("filename") or "") for s in skipped}
    for d in docs_state.get("docs") or []:
        if (d.get("status") or "").lower() == "dependency_skipped":
            fname = d.get("filename") or "(unknown)"
            if fname in known_names:
                continue
            cascade_skips.append({
                "filename": fname,
                "reason": d.get("skip_reason") or "dependency_skipped",
            })

    if not skipped and not cascade_skips and not unresolved:
        return ""
    lines = ["", "## Manual Actions Required", ""]
    if skipped:
        lines.append("### Skipped Documents")
        lines.append(
            f"{len(skipped)} document(s) could not be completed automatically "
            "and need manual follow-up. See `MANUAL-ACTIONS.md` for "
            "ready-to-paste Claude prompts.\n"
        )
        for s in skipped:
            fname = s.get("filename") or "(unknown)"
            reason = s.get("reason") or "unspecified"
            lines.append(f"- **{fname}** — {reason}")
        lines.append("")
    if cascade_skips:
        lines.append("### Docs Skipped Because of Missing Dependencies")
        lines.append(
            f"{len(cascade_skips)} document(s) were never attempted because "
            "a doc they depend on was skipped. Resolve the parent skip first, "
            "then retry these.\n"
        )
        for s in cascade_skips:
            lines.append(f"- **{s['filename']}** — {s['reason']}")
        lines.append("")
    if unresolved:
        lines.append("### OAuth / Credentials Setup")
        lines.append(
            f"{len(unresolved)} credential placeholder(s) remain in the "
            "project files and must be filled in before running the build.\n"
        )
        for p in unresolved:
            files_str = ", ".join(f"`{f}`" for f in p["files"][:3])
            if len(p["files"]) > 3:
                files_str += f" (+{len(p['files']) - 3} more)"
            lines.append(f"- **`{{{p['name']}}}`** — {p['question']}")
            if files_str:
                lines.append(f"  - Appears in: {files_str}")
        lines.append("")
    lines.append(
        "Full step-by-step guidance is in `MANUAL-ACTIONS.md` next to this "
        "report."
    )
    return "\n".join(lines) + "\n"


def _build_manual_actions_md(
    session: dict,
    info: dict,
    docs_state: dict,
    unresolved: list[dict],
) -> str:
    """Generate the full MANUAL-ACTIONS.md with ready-to-paste Claude prompts."""
    name = session.get("name") or "(unnamed)"
    project_dir = session.get("project_dir") or "(unknown)"
    skipped = info.get("skipped_docs") or []
    docs = docs_state.get("docs") or []
    completed_names = [
        d.get("filename") or "?"
        for d in docs if d.get("status") == "verified"
    ]

    lines = [
        f"# Manual Actions Required — {name}",
        "",
        f"Project folder: `{project_dir}`",
        "",
        "The Helper Program finished the automated portion of this build, "
        "but the items below need you to step in. Follow each section — "
        "copy-paste the prompts into a new Claude chat where relevant.",
        "",
    ]

    if skipped:
        lines.extend([
            "---",
            "",
            f"## Action 1 — Complete {len(skipped)} skipped document(s)",
            "",
            "These docs hit a failure the automation could not recover from. "
            "Each section below has a ready-to-paste prompt you can drop "
            "into a fresh Claude chat.",
            "",
        ])
        for i, s in enumerate(skipped, 1):
            fname = s.get("filename") or "(unknown)"
            reason = s.get("reason") or "unspecified"
            attempt = (s.get("attempted_delegation") or "").strip()
            completed_list = ", ".join(completed_names) or "(none so far)"
            lines.extend([
                f"### {i}. `{fname}`",
                "",
                f"**Failure reason:** {reason}",
                "",
                "**Paste this into a new Claude chat:**",
                "",
                "```",
                f"I'm building {name}. The doc `{fname}` needs to be completed.",
                "",
                f"Here's what was built so far: {completed_list}",
                "",
                f"Here's what the automation last attempted:",
                (attempt[:1200] if attempt else "(nothing — the doc was skipped before any delegation ran)"),
                "",
                f"The project folder is: {project_dir}",
                "",
                "Please complete this doc end-to-end and give me the files "
                "to add. Keep the approach simple and build in small steps.",
                "```",
                "",
            ])

    if unresolved:
        lines.extend([
            "---",
            "",
            f"## Action {2 if skipped else 1} — OAuth / credentials setup",
            "",
            "These cannot be automated. The placeholders below are still in "
            "your project files and must be replaced with real values before "
            "the build can run.",
            "",
        ])
        for p in unresolved:
            files_str = ", ".join(f"`{f}`" for f in p["files"][:3])
            if len(p["files"]) > 3:
                files_str += f" (+{len(p['files']) - 3} more)"
            lines.extend([
                f"### `{{{p['name']}}}`",
                "",
                f"**What this is:** {p['question']}",
                "",
                f"**Found in:** {files_str}" if files_str else "",
                "",
                "**Steps:**",
                f"1. Obtain a real value for `{p['name']}` from the relevant service.",
                f"2. Replace every `{{{p['name']}}}` in the files above with the real value — "
                f"or add `{p['name']}=...` to `.env` and reference it from your code.",
                "3. Re-run the build (or the tests) to verify.",
                "",
            ])

    if not skipped and not unresolved:
        lines.extend([
            "---",
            "",
            "No manual actions required — the build completed cleanly. 🎉",
            "",
        ])

    return "\n".join(lines) + "\n"


def _detect_project_profile(project_dir: str) -> dict:
    """FIX 4 support: inspect the project root to classify what was built
    and pull out a human-readable one-command startup hint.

    Returns ``{"type", "language", "startup_cmd", "package_name"}`` — empty
    strings where detection fails. Never raises. Distinct from the older
    ``_detect_project_type`` (which returns just a string used by
    procedural memory).
    """
    info = {"type": "", "language": "", "startup_cmd": "", "package_name": ""}
    if not project_dir:
        return info
    root = os.path.expanduser(project_dir)
    if not os.path.isdir(root):
        return info
    pyproject = os.path.join(root, "pyproject.toml")
    package_json = os.path.join(root, "package.json")
    if os.path.isfile(pyproject):
        info["language"] = "Python"
        info["type"] = "python_package"
        try:
            with open(pyproject, "r", encoding="utf-8") as f:
                pt = f.read()
            m = _re.search(r'^\s*name\s*=\s*"([^"]+)"', pt, _re.MULTILINE)
            if m:
                info["package_name"] = m.group(1)
            if "[project.scripts]" in pt:
                # Hint: there's a CLI entry point.
                info["type"] = "python_cli"
                info["startup_cmd"] = (
                    f"pip install -e . && {info['package_name'] or 'your-cli'} --help"
                )
            elif "fastapi" in pt.lower() or "uvicorn" in pt.lower():
                info["type"] = "python_web"
                info["startup_cmd"] = "uvicorn main:app --reload"
            else:
                info["startup_cmd"] = "pip install -e . && python -m " + (
                    info["package_name"] or "your_package"
                )
        except Exception:
            pass
    elif os.path.isfile(package_json):
        info["language"] = "JavaScript/TypeScript"
        info["type"] = "node_package"
        try:
            with open(package_json, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
            info["package_name"] = data.get("name") or ""
            scripts = data.get("scripts") or {}
            if "dev" in scripts:
                info["startup_cmd"] = "npm install && npm run dev"
            elif "start" in scripts:
                info["startup_cmd"] = "npm install && npm start"
            else:
                info["startup_cmd"] = "npm install"
        except Exception:
            info["startup_cmd"] = "npm install"
    return info


def _verified_doc_titles(docs: list[dict]) -> list[str]:
    """Pull a human-readable feature list from verified doc filenames.

    ``05-orchestrator.md`` -> ``Orchestrator``. Strips split-part suffixes
    like ``__split2_…``. Deduped, stable order.
    """
    seen: set[str] = set()
    titles: list[str] = []
    for d in docs or []:
        if (d.get("status") or "").lower() != "verified":
            continue
        fn = (d.get("filename") or "").rsplit(".", 1)[0]
        # Drop numeric sort prefix
        stem = _re.sub(r"^\d+[_\-\.]*", "", fn)
        # Drop split markers
        stem = _re.sub(r"__split\d+.*$", "", stem)
        # Normalise separators and capitalise.
        pretty = stem.replace("_", " ").replace("-", " ").strip().title()
        if pretty and pretty not in seen:
            seen.add(pretty)
            titles.append(pretty)
    return titles


def _skip_reasons_plain_english(docs: list[dict]) -> list[tuple[str, str]]:
    """For each skipped/dependency_skipped/verification_failed doc, pair its
    pretty title with a 1-sentence reason fit for a non-developer.
    """
    out: list[tuple[str, str]] = []
    plain = {
        "dependency_skipped": (
            "depended on an earlier piece that didn't finish, so it wasn't attempted"
        ),
        "skipped": "the automation got stuck trying to build this one",
        "verification_failed": "was built but didn't pass the automated review",
    }
    for d in docs or []:
        status = (d.get("status") or "").lower()
        if status not in plain:
            continue
        fn = (d.get("filename") or "").rsplit(".", 1)[0]
        stem = _re.sub(r"^\d+[_\-\.]*", "", fn)
        stem = _re.sub(r"__split\d+.*$", "", stem)
        pretty = stem.replace("_", " ").replace("-", " ").strip().title()
        reason = d.get("skip_reason") or plain[status]
        out.append((pretty or fn, reason))
    return out


async def _generate_what_i_built_md(
    session: dict,
    info: dict,
    stats: dict,
    unresolved: list[dict],
    groq_key: str,
    groq_model: str,
    *,
    quality_result: dict | None = None,
    self_heal: dict | None = None,
    test_result: dict | None = None,
) -> str:
    """Groq-generated plain-English one-pager readable by a non-developer.

    FIX 4: now project-aware — detects Python/Node and pulls a real startup
    command, surfaces verified doc titles as features, and includes an
    honest completion percentage. Falls back to a richer static template
    when Groq is unreachable. Never raises.
    """
    name = session.get("name") or "(your project)"
    project_dir = session.get("project_dir") or "(unknown)"
    skipped = info.get("skipped_docs") or []
    docs_state = session.get("docs_state") or {}
    docs = docs_state.get("docs") or []
    completed_names = [
        d.get("filename") or "?"
        for d in docs if d.get("status") == "verified"
    ]
    top_files = stats.get("manifest_top_files") or []
    # FIX 4 — project-aware enrichment (safe defaults so callers that
    # haven't been re-plumbed yet still work).
    project_type = _detect_project_profile(project_dir)
    features = _verified_doc_titles(docs)
    skip_reasons = _skip_reasons_plain_english(docs)
    qr = quality_result or {}
    quality_pct = qr.get("quality_score")
    summary_counts = qr.get("summary") or {}
    completion_status = qr.get("completion_status") or "complete"
    tr = test_result or {}
    sh = self_heal or {}

    def _rating_line() -> str:
        if quality_pct is None:
            return ""
        verdict = {
            "complete": "core features built",
            "partial": "some pieces skipped",
            "needs_attention": "attention needed",
        }.get(completion_status, "")
        tail = f" — {verdict}" if verdict else ""
        return f"**Build completeness: {quality_pct}%{tail}**"

    def _startup_block() -> list[str]:
        cmd = project_type.get("startup_cmd") or ""
        if not cmd:
            return []
        return [
            "## Exact next steps to get it running",
            "",
            "```bash",
            f"cd {project_dir}",
            cmd,
            "```",
            "",
        ]

    def _static_fallback() -> str:
        lines = [f"# What I Built — {name}", ""]
        rating = _rating_line()
        if rating:
            lines.append(rating)
            lines.append("")
        lines.append("## What was built")
        lines.append("")
        if features:
            for feat in features[:15]:
                lines.append(f"- {feat}")
            if len(features) > 15:
                lines.append(f"- …and {len(features) - 15} more")
        else:
            lines.append(
                "Nothing finished cleanly — see **What still needs manual setup** "
                "below for the full picture."
            )
        lines.append("")
        lines.append("## What is working right now")
        lines.append("")
        if top_files:
            lines.append("The main files in your project folder:")
            for f in top_files[:10]:
                lines.append(f"- `{f}`")
            if len(top_files) > 10:
                lines.append(f"- …and {len(top_files) - 10} more")
            lines.append("")
        if tr.get("ran") and tr.get("passing", -1) >= 0:
            passing = tr.get("passing", 0)
            failing = tr.get("failing", 0)
            total_tests = passing + failing
            if total_tests > 0:
                lines.append(
                    f"Automated tests: **{passing} passing, {failing} failing** "
                    f"(via `{tr.get('runner', '?')}`)."
                )
                lines.append("")

        lines.append("## What still needs manual setup")
        lines.append("")
        had_manual = False
        if unresolved:
            had_manual = True
            lines.append(
                f"- **{len(unresolved)} credential(s)** (API keys, login tokens) "
                "need your values. See `MANUAL-ACTIONS.md`."
            )
        if sh.get("env_missing"):
            had_manual = True
            missing_keys = ", ".join(m["key"] for m in sh["env_missing"][:6])
            lines.append(
                f"- **.env values missing:** {missing_keys}"
                + (" (and more)" if len(sh["env_missing"]) > 6 else "")
            )
        if skip_reasons:
            had_manual = True
            lines.append(f"- **{len(skip_reasons)} piece(s) were skipped:**")
            for title, reason in skip_reasons[:6]:
                lines.append(f"    - *{title}* — {reason}")
            if len(skip_reasons) > 6:
                lines.append(f"    - …and {len(skip_reasons) - 6} more")
        if sh.get("syntax_errors"):
            had_manual = True
            lines.append(
                f"- **{len(sh['syntax_errors'])} Python file(s) have syntax errors** "
                "that need to be fixed before the program will run."
            )
        if not had_manual:
            lines.append("Nothing — you're done! 🎉")
        lines.append("")
        lines.extend(_startup_block())
        if skip_reasons or unresolved or sh.get("syntax_errors"):
            lines.append(
                "For step-by-step help with the manual items above, open "
                "`MANUAL-ACTIONS.md` in the project folder."
            )
            lines.append("")
        lines.append(f"_Project folder: `{project_dir}`_")
        lines.append("")
        return "\n".join(lines) + "\n"

    if not groq_key:
        return _static_fallback()

    try:
        from groq import AsyncGroq
        client = AsyncGroq(api_key=groq_key)
        # FIX 4 — exact user-specified prompt.
        system = (
            "You are writing a 1-page plain English summary for a "
            "non-technical person who does not code. Do NOT use jargon. "
            "Avoid words like 'API', 'endpoint', 'module', 'repo', 'commit', "
            "'dependency', 'function'. Use plain descriptions instead. "
            "Use EXACTLY these four markdown sections, in this order:\n"
            "## What was built\n"
            "## What is working right now\n"
            "## What still needs manual setup\n"
            "## Exact next steps to get it running\n"
            "Keep it simple. Maximum 300 words total. Short sentences. "
            "Use bullet points in the first three sections."
        )
        feature_desc = "\n".join(f"- {f}" for f in features[:20]) or "(none finished)"
        skipped_desc = "\n".join(
            f"- {title}: {reason}" for title, reason in skip_reasons[:10]
        ) or "(none)"
        missing_desc = "\n".join(
            f"- {p['name']}: {p['question']}"
            for p in unresolved
        ) or "(none)"
        env_missing_desc = "\n".join(
            f"- {m['key']}" for m in (sh.get("env_missing") or [])[:10]
        ) or "(none)"
        test_desc = "not detected"
        if tr.get("ran") and tr.get("passing", -1) >= 0:
            test_desc = (
                f"{tr.get('passing', 0)} tests passing, "
                f"{tr.get('failing', 0)} failing (via {tr.get('runner', '?')})"
            )
        startup_hint = project_type.get("startup_cmd") or "(no auto-detected command)"
        quality_hint = (
            f"{quality_pct}% quality score ({completion_status})"
            if quality_pct is not None else "(not computed)"
        )
        user = (
            f"Project name: {name}\n"
            f"Project folder: {project_dir}\n"
            f"Project type: {project_type.get('language') or 'unknown'} "
            f"({project_type.get('type') or 'unknown'})\n"
            f"Build completeness: {quality_hint}\n"
            f"Docs verified: {summary_counts.get('verified', len(completed_names))} "
            f"of {summary_counts.get('total', len(docs))}\n"
            f"\nFEATURES FINISHED (plain-English names):\n{feature_desc}\n"
            f"\nSKIPPED PIECES AND WHY:\n{skipped_desc}\n"
            f"\nMISSING CREDENTIALS / LOGIN TOKENS:\n{missing_desc}\n"
            f"\nMISSING .env CONFIG VALUES:\n{env_missing_desc}\n"
            f"\nAUTOMATED TESTS: {test_desc}\n"
            f"\nDETECTED STARTUP COMMAND: {startup_hint}\n"
            f"\nINSTRUCTIONS: Write the 1-page summary using the exact four "
            f"section headings. In 'Exact next steps to get it running', "
            f"include the startup command verbatim inside a ```bash code "
            f"fence. Keep under 300 words. If there's anything in 'What "
            f"still needs manual setup', end with one line pointing the "
            f"reader to MANUAL-ACTIONS.md."
        )
        try:
            resp = await client.chat.completions.create(
                model=groq_model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                temperature=0.3,
                max_tokens=700,
            )
            out = (resp.choices[0].message.content or "").strip()
        except Exception as e_groq:
            # IMP 3 — if Groq is blocked (403 VPN/firewall), route the same
            # prompt through Anthropic Haiku. Non-critical summary generation,
            # and Haiku is cheap enough to be a viable drop-in.
            if _gm._is_vpn_blocked(e_groq):
                logger.warning(
                    "WHAT-I-BUILT: Groq blocked (likely VPN/firewall) — "
                    "switching to Anthropic Haiku for this call",
                )
                try:
                    shim = await _gm._haiku_fallback_chat(
                        messages=[
                            {"role": "system", "content": system},
                            {"role": "user", "content": user},
                        ],
                        label="what_i_built",
                        temperature=0.3,
                        max_tokens=700,
                    )
                    out = (shim.choices[0].message.content or "").strip()
                except Exception as e_haiku:
                    logger.warning(f"WHAT-I-BUILT Haiku fallback failed: {e_haiku}")
                    return _static_fallback()
            else:
                raise
        if not out:
            return _static_fallback()
        header = f"# What I Built — {name}\n\n"
        rating = _rating_line()
        if rating:
            header = header + rating + "\n\n"
        if out.lstrip().lower().startswith("# "):
            return out + "\n"
        return header + out + "\n"
    except Exception as e:
        logger.warning(f"WHAT-I-BUILT Groq generation failed: {e}")
        return _static_fallback()


async def _finalize_build_or_retry_splits(session_id: str, info: dict) -> bool:
    """Build-complete gate. Before finalising, try to auto-retry any skipped
    docs via splitting. Returns True if the build was truly finalised
    (report emitted, status=completed) or False if a retry round was kicked
    off — the caller must continue the main loop. Never raises.
    """
    try:
        session = await db.get_session(session_id) or {}
        docs_state = session.get("docs_state") or _docs_state_default()

        cfg = _config.get_config() or {}
        groq_cfg = cfg.get("groq") or {}
        groq_key = groq_cfg.get("api_key") or ""
        groq_model = groq_cfg.get("model") or _config.DEFAULT_GROQ_MODEL

        # Track which skipped docs we've already split-retried once so we
        # don't loop forever. Normalise to a set in case rehydration turned
        # it into a list.
        attempted = info.get("split_retry_attempted")
        if not isinstance(attempted, set):
            attempted = set(attempted or [])
            info["split_retry_attempted"] = attempted

        retries_added = 0
        docs = docs_state.get("docs") or []
        candidates = []
        for i, d in enumerate(docs):
            if d.get("status") != "skipped":
                continue
            fname = d.get("filename") or ""
            if not fname or fname in attempted:
                continue
            if d.get("auto_split"):
                # Already a split part — don't re-split.
                attempted.add(fname)
                continue
            candidates.append(fname)

        for fname in candidates:
            # Always reload docs_state fresh — each split mutates it and
            # shifts subsequent indices.
            sess_now = await db.get_session(session_id) or {}
            ds_now = sess_now.get("docs_state") or _docs_state_default()
            cur_docs = ds_now.get("docs") or []
            target_idx = None
            for j, cd in enumerate(cur_docs):
                if cd.get("filename") == fname and cd.get("status") == "skipped":
                    target_idx = j
                    break
            if target_idx is None:
                attempted.add(fname)
                continue
            doc_text = _read_doc_text(cur_docs[target_idx].get("path") or "")
            if not doc_text:
                attempted.add(fname)
                continue
            parts_added = await _split_and_replace_doc(
                session_id, info, ds_now, target_idx, doc_text,
                groq_key=groq_key, groq_model=groq_model,
                session_name=sess_now.get("name", ""),
            )
            attempted.add(fname)
            if parts_added >= 2:
                retries_added += parts_added
                logger.warning(
                    f"[{session_id}] finalize-gate: split-retrying skipped "
                    f"doc '{fname}' into {parts_added} parts"
                )

        if retries_added > 0:
            # Point current_index at the first pending (newly-inserted) doc
            # so the main loop picks it up on the next iteration.
            sess_after = await db.get_session(session_id) or {}
            ds_after = sess_after.get("docs_state") or _docs_state_default()
            docs_after = ds_after.get("docs") or []
            first_pending = None
            for i, d in enumerate(docs_after):
                if d.get("status") == "pending":
                    first_pending = i
                    break
            if first_pending is not None:
                ds_after["current_index"] = first_pending
                await _save_docs_state(session_id, ds_after)
            # Reset per-doc flags so the retry starts clean. Actor history
            # reset is handled by _prepare_next_doc for pending docs.
            info["cc_doc_silent_hangs"] = 0
            info["cc_doc_failure_attempts"] = 0
            info["cc_simplified_attempted"] = False
            info["complex_stub_retry_used"] = False
            info["time_budget_sent"] = False
            info["cc_needs_decomposition"] = False
            info["doc_started_at"] = _time.time()
            retry_msg = await db.save_message(
                session_id=session_id,
                turn=session.get("current_turn", 0),
                actor="SYSTEM",
                content=(
                    f"🔁 Build-complete gate: {retries_added} new split "
                    f"part(s) from {len(candidates)} skipped doc(s) — "
                    f"retrying before finalising."
                ),
            )
            await _emit(session_id, {"event": "new_message", "message": retry_msg})
            await _emit(session_id, {
                "event": "build_retry_splits",
                "parts_added": retries_added,
                "skipped_retried": len(candidates),
            })
            return False  # caller: continue the main loop

        # ── G7 — 85% completion gate ──
        # If the projected quality is still below target, promote
        # remaining degradable skipped docs to stubs so they count at 50%
        # credit (instead of 0%) toward the final score. Runs at most once
        # per session.
        if not info.get("g7_stub_pass_done"):
            sess_g7 = await db.get_session(session_id) or {}
            ds_g7 = sess_g7.get("docs_state") or _docs_state_default()
            try:
                summary_g7 = _summarize_doc_statuses(ds_g7)
                # Cheap projection: verified + 0.5 * stub divided by total.
                total_g7 = summary_g7.get("total") or 0
                cred_g7 = (
                    (summary_g7.get("verified") or 0)
                    + 0.5 * (summary_g7.get("stub") or 0)
                )
                projected = (
                    int(round(100.0 * cred_g7 / total_g7))
                    if total_g7 else 0
                )
            except Exception as _gq_err:
                projected = 0
                logger.warning(f"[{session_id}] G7 projection failed: {_gq_err}")

            if projected < 85 and (summary_g7.get("skipped_failure") or 0) > 0:
                project_dir_g7 = sess_g7.get("project_dir") or ""
                try:
                    promotions = _promote_skipped_to_stub(
                        ds_g7, project_dir_g7,
                        categories_to_promote=("degradable",),
                    )
                except Exception as _pr_err:
                    promotions = []
                    logger.warning(
                        f"[{session_id}] G7 promote failed: {_pr_err}"
                    )
                info["g7_stub_pass_done"] = True
                if promotions:
                    await _save_docs_state(session_id, ds_g7)
                    g7_msg = await db.save_message(
                        session_id=session_id,
                        turn=session.get("current_turn", 0),
                        actor="SYSTEM",
                        content=(
                            f"⚠ G7 completion gate: projected quality "
                            f"{projected}% < 85% — promoted "
                            f"{len(promotions)} skipped doc(s) to stub "
                            "so the build finishes with partial credit."
                        ),
                    )
                    await _emit(session_id, {"event": "new_message", "message": g7_msg})
                    await _emit(session_id, {
                        "event": "g7_stub_promotion",
                        "promoted": len(promotions),
                        "projected_before": projected,
                        "details": [p.get("filename") for p in promotions],
                    })
                    logger.warning(
                        f"[{session_id}] G7: promoted {len(promotions)} "
                        f"skipped→stub (projected {projected}% < 85%)"
                    )

        # Nothing more to retry — actually finalise.
        # FIX 1: rewrite pending / in-flight doc statuses BEFORE generating
        # the report so every downstream artifact (BUILD-REPORT,
        # WHAT-I-BUILT, MANUAL-ACTIONS, Discord embed, SQLite summary)
        # sees the same truthful picture.
        try:
            await _apply_completion_normalization(session_id)
        except Exception as e:
            logger.warning(f"[{session_id}] completion-normalize failed: {e}")
        await _emit_build_complete_report(session_id, info)
        await db.update_session_status(session_id, "completed")
        await _emit(session_id, {"event": "status_change", "status": "completed"})
        return True
    except Exception as e:
        logger.warning(f"[{session_id}] _finalize_build_or_retry_splits failed: {e}")
        # Fallback: run the legacy finalise path so we never leave the session hanging.
        try:
            try:
                await _apply_completion_normalization(session_id)
            except Exception:
                pass
            await _emit_build_complete_report(session_id, info)
            await db.update_session_status(session_id, "completed")
            await _emit(session_id, {"event": "status_change", "status": "completed"})
        except Exception:
            pass
        return True


async def _emit_build_complete_report(session_id: str, info: dict) -> None:
    """Generate the BUILD-COMPLETE summary, save BUILD-REPORT.md, ping
    Discord, and post a SYSTEM "build_report" card to the transcript.

    Never raises — completion must finalise even if the report can't be
    generated.
    """
    try:
        session = await db.get_session(session_id) or {}
        name = session.get("name", "")
        project_dir = session.get("project_dir") or ""
        docs_state = session.get("docs_state") or {}
        docs = docs_state.get("docs") or []
        doc_filenames = [d.get("filename", "") for d in docs if d.get("filename")]
        transcript = session.get("transcript") or []

        # Drop a RESUME.md alongside BUILD-REPORT.md so the operator can
        # resume in another agent or chat. Failure is non-fatal — the
        # report itself must still finalise.
        try:
            rpath, rok = write_resume_doc(session)
            if rok:
                await _emit(session_id, {
                    "event": "resume_doc_written",
                    "path": rpath,
                    "trigger": "complete",
                })
        except Exception as e:
            logger.warning(f"[{session_id}] complete-time resume doc failed: {e}")

        # Stats from in-memory info + DB.
        cost_totals = info.get("cost_totals") or _empty_cost_totals()
        elapsed = _time.time() - float(info.get("started_at") or _time.time())
        error_count = sum(
            1 for m in transcript
            if (m.get("actor") == "SYSTEM" and "error" in (m.get("content") or "").lower())
        )
        verify_fail_count = sum(
            1 for m in transcript
            if m.get("actor") == "GROQ" and "verification: NO" in (m.get("content") or "")
        )
        # FIX 5 — Report-side accuracy: count only successful API turns.
        # `current_turn` from the DB is monotonic and includes turns that
        # later errored or got rolled back; cost_totals["calls"] reflects
        # the number of *completed* Anthropic round-trips, which is what
        # the operator actually paid for and the right number to surface.
        successful_turns = int(cost_totals.get("calls") or 0)
        # Best-effort files-touched: count unique CC outputs that mention "wrote" / "created" / "modified".
        cc_outputs = [m.get("content", "") for m in transcript if m.get("actor") == "CLAUDE_CODE"]
        files_touched = sum(
            1 for c in cc_outputs
            if any(w in c.lower() for w in ("wrote ", "created ", "modified ", "edited "))
        )
        recent_actors = [m.get("actor", "") for m in transcript[-30:]]

        # 4D: aggregate the per-doc manifests into headline counts. Use a
        # set across all docs so a file edited in multiple docs counts once.
        manifests = info.get("build_manifests") or []
        all_created: set[str] = set()
        all_modified: set[str] = set()
        all_deleted: set[str] = set()
        for m in manifests:
            all_created.update(m.get("created") or [])
            all_modified.update(m.get("modified") or [])
            all_deleted.update(m.get("deleted") or [])

        # FIX 5 — Cross-check that *something* actually got built. If the
        # aggregate file manifest shows zero files created or modified,
        # surface a prominent warning at the top of the report; the build
        # likely no-op'd (Groq false-positive, reference-only docs only,
        # or Claude Code lying about success).
        manifest_total = len(all_created) + len(all_modified)
        zero_files_warning = ""
        if manifest_total == 0 and not doc_filenames:
            zero_files_warning = ""  # truly empty plan — no warning needed
        elif manifest_total == 0:
            zero_files_warning = (
                "\u26a0\ufe0f **Build may not have completed correctly — "
                "0 files were created or modified across "
                f"{len(doc_filenames)} document(s).** Inspect the project "
                "directory and the transcript before relying on this build."
            )
        stats = {
            "name": name,
            "project_dir": project_dir,
            "doc_filenames": doc_filenames,
            "turns": successful_turns,
            "raw_turns": session.get("current_turn", 0),
            "total_cost_usd": float(cost_totals.get("total_cost_usd") or 0.0),
            # FIX 4 — cost attribution breakdown.
            "coordination_cost_usd": float(cost_totals.get("coordination_cost_usd") or 0.0),
            "verification_cost_usd": float(cost_totals.get("verification_cost_usd") or 0.0),
            "analysis_cost_usd": float(cost_totals.get("analysis_cost_usd") or 0.0),
            # FIX 2 — cache-hit ratio across the session.
            "cache_hit_ratio": _compute_session_cache_ratio(info),
            "elapsed_seconds": elapsed,
            "elapsed_human": _format_elapsed(elapsed),
            "files_touched": files_touched,
            "error_count": error_count,
            "verify_fail_count": verify_fail_count,
            "recent_actors": recent_actors,
            "manifest_created_count": len(all_created),
            "manifest_modified_count": len(all_modified),
            "manifest_deleted_count": len(all_deleted),
            "manifest_top_files": sorted(all_created | all_modified)[:25],
            "manifest_doc_count": len(manifests),
            "zero_files_warning": zero_files_warning,
        }

        cfg = _config.get_config() or {}
        groq_cfg = cfg.get("groq") or {}
        groq_key = groq_cfg.get("api_key", "") or ""
        groq_model = groq_cfg.get("model", "") or _config.DEFAULT_GROQ_MODEL

        # ── FIX 2/3/5/6 — completion pipeline ──────────────────────────
        # Run self-heal, quality gate, tests, and certificate generation
        # BEFORE building the BUILD-REPORT body so their signals feed the
        # Groq summary prompt, WHAT-I-BUILT, MANUAL-ACTIONS, Discord
        # embed, and SQLite post-build summary.
        self_heal: dict = {}
        quality_result: dict = {}
        test_result: dict = {}
        git_commit_result: dict = {}
        core_missing: list[str] = []
        try:
            self_heal = await _self_heal_before_complete(session_id, project_dir)
        except Exception as e:
            logger.warning(f"[{session_id}] self-heal runner crashed: {e}")
            self_heal = {
                "syntax_errors": [], "bash_fixes": [],
                "env_added": [], "env_missing": [], "ran_at": _time.time(),
            }
        try:
            core_missing = _check_core_project_files(project_dir)
        except Exception as e:
            logger.warning(f"[{session_id}] core-file check crashed: {e}")
        try:
            git_commit_result = _ensure_final_git_commit(
                project_dir,
                session.get("name") or "",
                self_heal,
            )
        except Exception as e:
            logger.warning(f"[{session_id}] final-commit helper crashed: {e}")
        try:
            test_result = _run_post_build_tests(project_dir)
        except Exception as e:
            logger.warning(f"[{session_id}] post-build tests crashed: {e}")
        try:
            quality_result = _run_quality_gate(
                docs_state, project_dir, self_heal, core_missing,
            )
        except Exception as e:
            logger.warning(f"[{session_id}] quality gate crashed: {e}")
            quality_result = {
                "completion_status": "complete",
                "quality_score": 0,
                "skip_ratio": 0.0,
                "summary": _summarize_doc_statuses(docs_state),
                "notes": [],
            }

        # Attach all derived signals to ``stats`` so Groq / downstream
        # consumers have one place to look.
        stats["quality"] = quality_result
        stats["self_heal"] = self_heal
        stats["tests"] = test_result
        stats["git_commit"] = git_commit_result
        stats["core_missing"] = core_missing
        # G10 — thread Opus upgrade counts into stats so the cert can show
        # how many times the session escalated to Opus (and why).
        stats["opus_upgrade_count"] = int(info.get("opus_upgrade_count") or 0)
        stats["opus_upgrade_trail"] = list(info.get("opus_upgrade_trail") or [])

        # FIX 2 (cert independence) — render the certificate markdown EARLY,
        # before any Groq call or BUILD-REPORT write. `_render_build_certificate`
        # is a pure function over stats/quality/self_heal/test/git — no network.
        # This guarantees we have cert text in memory even if subsequent I/O
        # or Groq calls fail. The actual file write happens in its own
        # independent block after the BUILD-REPORT try/except.
        cert_md: str = ""
        try:
            cert_md = _render_build_certificate(
                session=session,
                stats=stats,
                quality_result=quality_result,
                self_heal=self_heal,
                test_result=test_result,
                git_commit_result=git_commit_result,
            )
        except Exception as e:
            logger.warning(f"[{session_id}] cert render failed: {e}")

        markdown = await _generate_groq_summary(stats, groq_key, groq_model)
        # Prepend the zero-files warning unconditionally — Groq's free-form
        # output cannot be trusted to lead with it on its own.
        if stats.get("zero_files_warning"):
            markdown = stats["zero_files_warning"] + "\n\n" + markdown

        # FIX 3 — if the quality gate downgraded the build, lead the report
        # with a banner so nobody misses it.
        comp_status = quality_result.get("completion_status") or "complete"
        if comp_status != "complete":
            banner_emoji = {"partial": "⚠️", "needs_attention": "🔧"}.get(
                comp_status, "ℹ️"
            )
            quality_pct = quality_result.get("quality_score", 0)
            note_lines = "\n".join(
                f"- {n}" for n in (quality_result.get("notes") or [])
            )
            banner = (
                f"{banner_emoji} **Build finished with status "
                f"`{comp_status.upper()}` ({quality_pct}% quality score).** "
                "Review MANUAL-ACTIONS.md before relying on this build."
                + (f"\n\n{note_lines}" if note_lines else "")
            )
            markdown = banner + "\n\n" + markdown

        # COMPLIANCE 7 — surface scope creep flagged by the post-doc
        # verifier. Aggregated in info["scope_additions_global"] during the
        # build loop. Never auto-remove — just document for operator review.
        scope_section = _build_scope_additions_section(info)
        if scope_section:
            markdown = markdown + "\n" + scope_section

        # Manual Actions — auto-filled from skipped docs + unresolved
        # credential placeholders. Appended to BUILD-REPORT.md and also
        # written out as standalone MANUAL-ACTIONS.md + WHAT-I-BUILT.md.
        unresolved = _collect_unresolved_placeholders(project_dir, docs_state)
        manual_section = _build_manual_actions_section(
            session, info, docs_state, unresolved
        )
        if manual_section:
            markdown = markdown + "\n" + manual_section

        # Save BUILD-REPORT.md alongside the project.
        if project_dir:
            try:
                expanded = os.path.expanduser(project_dir)
                if os.path.isdir(expanded):
                    target = os.path.join(expanded, "BUILD-REPORT.md")
                    with open(target, "w", encoding="utf-8") as f:
                        f.write(markdown)
                    logger.info(f"[{session_id}] Saved {target}")

                    # MANUAL-ACTIONS.md — ready-to-paste prompts + OAuth steps.
                    try:
                        ma_md = _build_manual_actions_md(
                            session, info, docs_state, unresolved
                        )
                        # FIX 2 — append self-heal findings (syntax errors,
                        # unfilled .env keys) so the operator sees them here
                        # alongside doc-level skips.
                        extra: list[str] = []
                        if self_heal.get("syntax_errors"):
                            extra.append("\n## Python syntax errors (blocking)\n")
                            for err in self_heal["syntax_errors"][:20]:
                                extra.append(
                                    f"- `{err['file']}` (line {err.get('line', '?')}): "
                                    f"{err.get('message', '?')}"
                                )
                        if self_heal.get("env_missing"):
                            extra.append("\n## .env keys still missing\n")
                            for m in self_heal["env_missing"]:
                                extra.append(f"- `{m['key']}`")
                        if extra:
                            ma_md = ma_md + "\n" + "\n".join(extra) + "\n"
                        ma_path = os.path.join(expanded, "MANUAL-ACTIONS.md")
                        with open(ma_path, "w", encoding="utf-8") as f:
                            f.write(ma_md)
                        logger.info(f"[{session_id}] Saved {ma_path}")
                        await _emit(session_id, {
                            "event": "manual_actions_written",
                            "path": ma_path,
                            "skipped": len(info.get("skipped_docs") or []),
                            "unresolved": len(unresolved),
                        })
                    except Exception as e:
                        logger.warning(
                            f"[{session_id}] Could not save MANUAL-ACTIONS.md: {e}"
                        )

                    # WHAT-I-BUILT.md — plain-English, non-developer summary.
                    wib_md_for_readme = ""
                    try:
                        wib_md = await _generate_what_i_built_md(
                            session, info, stats, unresolved,
                            groq_key, groq_model,
                            quality_result=quality_result,
                            self_heal=self_heal,
                            test_result=test_result,
                        )
                        wib_path = os.path.join(expanded, "WHAT-I-BUILT.md")
                        with open(wib_path, "w", encoding="utf-8") as f:
                            f.write(wib_md)
                        logger.info(f"[{session_id}] Saved {wib_path}")
                        wib_md_for_readme = wib_md or ""
                        await _emit(session_id, {
                            "event": "what_i_built_written",
                            "path": wib_path,
                        })
                    except Exception as e:
                        logger.warning(
                            f"[{session_id}] Could not save WHAT-I-BUILT.md: {e}"
                        )

                    # PERMANENT FIX 2 — always generate README.md when absent.
                    # Best-effort Haiku call with static-template fallback.
                    try:
                        readme_path = await _ensure_readme_md(
                            session_id=session_id,
                            session_name=session.get("name") or "",
                            project_dir=expanded,
                            wib_md=wib_md_for_readme,
                            api_key=_anthropic_api_key(),
                        )
                        if readme_path:
                            logger.info(f"[{session_id}] README ensured at {readme_path}")
                            await _emit(session_id, {
                                "event": "readme_written",
                                "path": readme_path,
                            })
                    except Exception as e:
                        logger.warning(
                            f"[{session_id}] README ensure failed: {e}"
                        )

                    # FIX 8 — persist the summary record so the dashboard
                    # badge and historical queries work offline.
                    try:
                        total_files = (
                            stats.get("manifest_created_count", 0) or 0
                        ) + (stats.get("manifest_modified_count", 0) or 0)
                        await db.update_session_summary(
                            session_id,
                            quality_score=int(
                                quality_result.get("quality_score") or 0
                            ),
                            files_created=int(total_files),
                            tests_passing=int(test_result.get("passing") or 0)
                                if test_result.get("ran") else -1,
                            tests_failing=int(test_result.get("failing") or 0)
                                if test_result.get("ran") else -1,
                            completion_status=(
                                quality_result.get("completion_status") or "complete"
                            ),
                            certificate_hash=(
                                (git_commit_result or {}).get("sha") or ""
                            ),
                        )
                    except Exception as e:
                        logger.warning(
                            f"[{session_id}] SQLite summary update failed: {e}"
                        )
                    # Compress transcript once the build is officially complete.
                    # Plain .jsonl → .jsonl.gz; saves ~60-80% on large builds.
                    try:
                        await asyncio.to_thread(_gzip_transcript, session_id)
                    except Exception as e:
                        logger.warning(
                            f"[{session_id}] transcript gzip failed: {e}"
                        )
            except Exception as e:
                logger.warning(f"[{session_id}] Could not save BUILD-REPORT.md: {e}")

        # FIX 2 (cert independence) — write BUILD-CERTIFICATE.md in its own
        # block, after and outside the BUILD-REPORT try/except. The cert text
        # was rendered earlier from pure DB/quality_gate/git signals — no
        # Groq, no BUILD-REPORT dependency. This guarantees the certificate
        # is produced whenever project_dir exists on disk, even if Groq is
        # unreachable, BUILD-REPORT write fails, or WHAT-I-BUILT crashes.
        if project_dir and cert_md:
            try:
                expanded = os.path.expanduser(project_dir)
                if os.path.isdir(expanded):
                    cert_path = os.path.join(expanded, "BUILD-CERTIFICATE.md")
                    with open(cert_path, "w", encoding="utf-8") as f:
                        f.write(cert_md)
                    logger.info(f"[{session_id}] Saved {cert_path}")
                    await _emit(session_id, {
                        "event": "build_certificate_written",
                        "path": cert_path,
                        "sha": (git_commit_result or {}).get("sha") or "",
                    })
            except Exception as e:
                logger.warning(
                    f"[{session_id}] Could not save BUILD-CERTIFICATE.md: {e}"
                )

        # COMPLIANCE 3 — improvements engine. Runs once per build after the
        # cert is written. Sonnet call through llm_client; best-effort, never
        # fails the build. Produces IMPROVEMENTS.md in the project dir and
        # stashes the JSON on session.info["improvements"] so the dashboard
        # API can re-serve it without re-parsing markdown.
        try:
            _imp_key = _anthropic_api_key()
            if project_dir and _imp_key:
                expanded_imp = os.path.expanduser(project_dir)
                if os.path.isdir(expanded_imp):
                    docs_for_imp = (docs_state or {}).get("docs") or []
                    all_reqs_payload: list[dict] = []
                    scored_imp: list[int] = []
                    for _d in docs_for_imp:
                        _r = _d.get("requirements") or {}
                        if _r:
                            all_reqs_payload.append({
                                "filename": _d.get("filename", ""),
                                "requirements": _r,
                            })
                        _c = _d.get("compliance") or {}
                        if _c:
                            scored_imp.append(int(_c.get("score") or 0))
                    overall_imp = (
                        int(round(sum(scored_imp) / len(scored_imp)))
                        if scored_imp else 0
                    )
                    manifest_agg = {
                        "files_created": int(
                            stats.get("manifest_created_count", 0) or 0
                        ),
                        "files_modified": int(
                            stats.get("manifest_modified_count", 0) or 0
                        ),
                        "turns": stats.get("turns", 0),
                        "elapsed": stats.get("elapsed_human", ""),
                        "total_cost_usd": stats.get("total_cost_usd", 0.0),
                        "quality_score": int(
                            (quality_result or {}).get("quality_score") or 0
                        ),
                        "completion_status": (
                            (quality_result or {}).get("completion_status")
                            or "complete"
                        ),
                        "scope_additions_count": sum(
                            len(g.get("additions") or [])
                            for g in (info.get("scope_additions_global") or [])
                        ),
                    }
                    skipped_for_imp = info.get("skipped_docs") or []
                    improvements = await llm_client.generate_improvements(
                        all_reqs_payload,
                        manifest_agg,
                        skipped_for_imp,
                        _imp_key,
                    )
                    info["improvements"] = improvements or []
                    imp_md = _render_improvements_markdown(
                        session.get("name") or "",
                        improvements or [],
                        all_reqs_payload,
                        overall_imp,
                        skipped_for_imp,
                    )
                    imp_path = os.path.join(expanded_imp, "IMPROVEMENTS.md")
                    with open(imp_path, "w", encoding="utf-8") as f:
                        f.write(imp_md)
                    # Sidecar JSON — stable machine shape for the API /
                    # dashboard approve/skip flow. Not user-facing.
                    try:
                        sidecar_path = os.path.join(
                            expanded_imp, ".improvements.json"
                        )
                        sidecar = {
                            "session_id": session_id,
                            "session_name": session.get("name") or "",
                            "generated_at": _time.time(),
                            "overall_compliance": overall_imp,
                            "improvements": improvements or [],
                            "skipped_docs": [
                                {
                                    "filename": s.get("filename") or "",
                                    "reason": s.get("reason") or "",
                                }
                                for s in skipped_for_imp
                            ],
                        }
                        with open(sidecar_path, "w", encoding="utf-8") as f:
                            json.dump(sidecar, f, indent=2)
                    except Exception as _sidecar_e:
                        logger.debug(
                            f"[{session_id}] improvements sidecar write failed: "
                            f"{_sidecar_e}"
                        )
                    logger.info(
                        f"[{session_id}] C3 wrote {imp_path} "
                        f"({len(improvements or [])} suggestions)"
                    )
                    await _emit(session_id, {
                        "event": "improvements_written",
                        "path": imp_path,
                        "count": len(improvements or []),
                        "overall_compliance": overall_imp,
                    })
        except Exception as _imp_e:
            logger.warning(
                f"[{session_id}] C3 improvements engine failed: {_imp_e}"
            )

        # Discord embed — fire-and-forget. FIX 2/4: include the plain-English
        # WHAT-I-BUILT body rather than the raw BUILD-REPORT so the ping is
        # readable on a phone without opening a file. Colour + title shift
        # with the quality gate verdict.
        discord_cfg = cfg.get("discord") or {}
        bot_token = discord_cfg.get("bot_token", "") or ""
        channel_id = discord_cfg.get("channel_id", "") or ""
        comp_status_for_embed = quality_result.get("completion_status") or "complete"
        embed_color = {
            "complete": 0x2F7A3A,        # green
            "partial": 0xC67A00,          # amber
            "needs_attention": 0xB33A3A,  # red
        }.get(comp_status_for_embed, 0x2F7A3A)
        embed_title_prefix = {
            "complete": "✅ Build complete",
            "partial": "⚠️ Build partially complete",
            "needs_attention": "🔧 Build needs attention",
        }.get(comp_status_for_embed, "✅ Build complete")
        # Prefer the plain-English WHAT-I-BUILT text if we wrote it; fall back
        # to the BUILD-REPORT markdown when the file wasn't produced.
        discord_body = markdown
        try:
            if project_dir:
                wib_preview_path = os.path.join(
                    os.path.expanduser(project_dir), "WHAT-I-BUILT.md"
                )
                if os.path.isfile(wib_preview_path):
                    with open(wib_preview_path, "r", encoding="utf-8") as f:
                        discord_body = f.read()
        except Exception:
            pass
        quality_pct_line = ""
        if quality_result.get("quality_score") is not None:
            quality_pct_line = (
                f" · **{quality_result['quality_score']}% quality**"
            )
        if bot_token and channel_id:
            try:
                import httpx
                payload = {
                    "embeds": [{
                        "title": f"{embed_title_prefix}: {name or '(unnamed)'}",
                        "description": (
                            f"**{stats['turns']} turns** · **{stats['elapsed_human']}** · "
                            f"**${stats['total_cost_usd']:.2f}**{quality_pct_line}\n\n"
                            + discord_body[:1800]
                        ),
                        "color": embed_color,
                        "footer": {"text": "Helper Program • WHAT-I-BUILT.md + BUILD-CERTIFICATE.md saved to project folder"},
                    }]
                }
                async with httpx.AsyncClient(timeout=10.0) as client:
                    await client.post(
                        f"https://discord.com/api/v10/channels/{channel_id}/messages",
                        json=payload,
                        headers={"Authorization": f"Bot {bot_token}", "Content-Type": "application/json"},
                    )
            except Exception as e:
                logger.warning(f"[{session_id}] Discord build-complete embed failed: {e}")

        # Transcript card — special "build_report" actor so the dashboard can
        # render it with distinct styling.
        report_msg = await db.save_message(
            session_id=session_id,
            turn=session.get("current_turn", 0),
            actor="BUILD_REPORT",
            content=markdown,
        )
        await _emit(session_id, {"event": "new_message", "message": report_msg})

        # PERMANENT FIX 3 — pre-completion checklist. Verify the five
        # invariants (syntax clean / README / .env.example / real commit /
        # no 0-byte root files). On failure: auto-fix and re-check. The
        # outcome is attached to stats so downstream consumers can see what
        # was enforced, but build_complete fires either way — a hard gate
        # here would trap stuck sessions indefinitely. Failures are escalated
        # via MANUAL-ACTIONS.md (which is appended below) and the log.
        try:
            # Best-effort re-read of WHAT-I-BUILT.md so the checklist's README
            # regeneration uses the latest copy when it has to fall back.
            wib_source = ""
            if project_dir:
                _wib_path = os.path.join(
                    os.path.expanduser(project_dir), "WHAT-I-BUILT.md"
                )
                if os.path.isfile(_wib_path):
                    try:
                        with open(_wib_path, "r", encoding="utf-8") as _f:
                            wib_source = _f.read()
                    except Exception:
                        wib_source = ""
            checklist = await _pre_completion_checklist(
                session_id=session_id,
                session_name=session.get("name") or "",
                project_dir=project_dir or "",
                self_heal=self_heal,
                git_commit_result=git_commit_result or {},
                wib_md=wib_source,
                api_key=_anthropic_api_key(),
            )
            stats["pre_completion_checklist"] = checklist
            if not checklist.get("passed"):
                logger.warning(
                    f"[{session_id}] pre-completion checklist FAILED: "
                    f"{checklist.get('failures')}"
                )
                # Append remaining failures to MANUAL-ACTIONS.md so the
                # operator sees them without opening logs.
                try:
                    if project_dir:
                        expanded_fail = os.path.expanduser(project_dir)
                        ma_path = os.path.join(expanded_fail, "MANUAL-ACTIONS.md")
                        extra_lines = [
                            "",
                            "## Pre-completion checklist failures",
                            "",
                        ]
                        for f in checklist.get("failures") or []:
                            extra_lines.append(f"- {f}")
                        if checklist.get("fixes_applied"):
                            extra_lines.append("")
                            extra_lines.append("### Auto-fixes attempted:")
                            for fa in checklist["fixes_applied"]:
                                extra_lines.append(f"- {fa}")
                        # Dep-version specifics — pip install output tail
                        # lands here verbatim so the operator doesn't have
                        # to dig through logs to see why resolution broke.
                        _dv = checklist.get("dep_versions") or {}
                        _pip = _dv.get("pip_install") or {}
                        if _pip.get("ran") and not _pip.get("passed"):
                            extra_lines.append("")
                            extra_lines.append(
                                "### pip install -e . failed after version "
                                "rewrite — last 20 lines of stderr:"
                            )
                            extra_lines.append("```")
                            extra_lines.append(
                                (_pip.get("stderr_tail") or "").strip()
                                or "(no stderr captured)"
                            )
                            extra_lines.append("```")
                        if _dv.get("missing"):
                            extra_lines.append("")
                            extra_lines.append(
                                "### Dependencies not published on PyPI:"
                            )
                            for _m in _dv["missing"]:
                                extra_lines.append(f"- `{_m.get('name')}`")
                        existing = ""
                        if os.path.isfile(ma_path):
                            try:
                                with open(ma_path, "r", encoding="utf-8") as _mf:
                                    existing = _mf.read()
                            except Exception:
                                existing = ""
                        with open(ma_path, "w", encoding="utf-8") as _mf:
                            _mf.write(existing.rstrip() + "\n" + "\n".join(extra_lines) + "\n")
                except Exception as _e:
                    logger.warning(
                        f"[{session_id}] checklist failures append failed: {_e}"
                    )
            await _emit(session_id, {
                "event": "pre_completion_checklist",
                "passed": checklist.get("passed", False),
                "failures": checklist.get("failures") or [],
                "fixes_applied": checklist.get("fixes_applied") or [],
            })
        except Exception as _cle:
            logger.warning(
                f"[{session_id}] pre-completion checklist crashed: {_cle}"
            )

        await _emit(session_id, {"event": "build_complete", "stats": stats})
    except Exception as e:
        logger.warning(f"[{session_id}] _emit_build_complete_report failed: {e}")

    # IMP 3 — post-build auto audit. Kept outside the try above so audit
    # failures can't swallow the build-complete event, and kept in its own
    # try inside so the audit itself can never bubble up.
    try:
        await _run_post_build_audit(session_id, info)
    except Exception as e:
        logger.warning(f"[{session_id}] post-build audit failed: {e}")


# IMP 3 — vendor/build directories to skip during post-build audit scans.
# Anything under these paths is treated as third-party/generated code and
# excluded from compile checks, placeholder scans, and TODO scans.
_AUDIT_VENDOR_DIRS = frozenset({
    "node_modules", ".git", "__pycache__", ".venv", "venv", "env",
    ".env", "dist", "build", ".next", ".nuxt", "target", "out",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
    "vendor", "third_party", "htmlcov", ".idea", ".vscode",
})

# Placeholder regex — matches `{VARIABLE}` style literals. Deliberately
# restrictive (uppercase + underscore only) to avoid matching legitimate
# f-string / format-string usage.
import re as _re
_AUDIT_PLACEHOLDER_RE = _re.compile(r"\{[A-Z][A-Z0-9_]{2,}\}")
_AUDIT_TODO_RE = _re.compile(r"\b(TODO|FIXME|XXX|HACK)\b")


def _audit_iter_files(project_dir: str, extensions: tuple[str, ...] | None = None) -> list[str]:
    """Walk project_dir yielding absolute paths, skipping vendor dirs.

    If `extensions` is provided, only files whose lowercase suffix matches
    are returned (e.g. (".py",), (".js", ".ts", ".tsx")).
    """
    out: list[str] = []
    root = os.path.expanduser(project_dir)
    if not os.path.isdir(root):
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _AUDIT_VENDOR_DIRS]
        for name in filenames:
            if extensions:
                low = name.lower()
                if not any(low.endswith(ext) for ext in extensions):
                    continue
            out.append(os.path.join(dirpath, name))
    return out


async def _run_post_build_audit(session_id: str, info: dict) -> None:
    """IMP 3 — post-build automated audit.

    Runs after BUILD-REPORT.md is saved. Checks: zero-byte files, oversized
    files (>10 MB), Python syntax via py_compile, Node syntax via
    `node --check`, .env leakage in git history, unresolved placeholders
    (`{VAR}`), TODO/FIXME markers. Auto-commits any uncommitted build
    artifacts. Writes BUILD-AUDIT.md to the project directory and emits a
    colour-coded dashboard card plus a Discord summary ping.

    Never raises.
    """
    session = await db.get_session(session_id) or {}
    name = session.get("name") or ""
    project_dir = session.get("project_dir") or ""
    if not project_dir:
        logger.info(f"[{session_id}] audit skipped — no project_dir")
        return
    root = os.path.expanduser(project_dir)
    if not os.path.isdir(root):
        logger.info(f"[{session_id}] audit skipped — project_dir missing: {root}")
        return

    findings: dict[str, Any] = {
        "empty_files": [],
        "oversized_files": [],
        "python_errors": [],
        "node_errors": [],
        "placeholder_files": [],
        "todo_files": [],
        "env_in_git": False,
        "commit_created": None,
        "commit_error": None,
    }

    # 1) File-size / empty checks.
    for path in _audit_iter_files(root):
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        rel = os.path.relpath(path, root)
        if size == 0:
            findings["empty_files"].append(rel)
        elif size > 10 * 1024 * 1024:
            findings["oversized_files"].append(f"{rel} ({size // (1024*1024)} MB)")

    # 2) Python compile check.
    for path in _audit_iter_files(root, (".py",)):
        try:
            proc = await asyncio.create_subprocess_exec(
                "python3", "-m", "py_compile", path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
            if proc.returncode != 0:
                rel = os.path.relpath(path, root)
                msg = (stderr.decode("utf-8", errors="replace") or "").strip()
                findings["python_errors"].append(f"{rel}: {msg[:200]}")
        except (asyncio.TimeoutError, FileNotFoundError, OSError) as e:
            findings["python_errors"].append(f"{os.path.relpath(path, root)}: audit-error {e}")

    # 3) Node syntax check — only if `node` is available.
    node_bin = shutil.which("node")
    if node_bin:
        for path in _audit_iter_files(root, (".js", ".mjs", ".cjs", ".ts", ".tsx")):
            # node --check does not handle TS/TSX; skip but note.
            if path.endswith((".ts", ".tsx")):
                continue
            try:
                proc = await asyncio.create_subprocess_exec(
                    node_bin, "--check", path,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
                if proc.returncode != 0:
                    rel = os.path.relpath(path, root)
                    msg = (stderr.decode("utf-8", errors="replace") or "").strip()
                    findings["node_errors"].append(f"{rel}: {msg[:200]}")
            except (asyncio.TimeoutError, OSError) as e:
                findings["node_errors"].append(f"{os.path.relpath(path, root)}: audit-error {e}")

    # 4) Placeholder + TODO scan across source files.
    scan_exts = (
        ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
        ".html", ".css", ".scss", ".md", ".yaml", ".yml",
        ".json", ".toml", ".sh", ".rs", ".go",
    )
    for path in _audit_iter_files(root, scan_exts):
        try:
            if os.path.getsize(path) > 1_000_000:
                continue
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                text = f.read()
        except OSError:
            continue
        rel = os.path.relpath(path, root)
        if _AUDIT_PLACEHOLDER_RE.search(text):
            findings["placeholder_files"].append(rel)
        if _AUDIT_TODO_RE.search(text):
            findings["todo_files"].append(rel)

    # 5) Git status + auto-commit + .env history check.
    git_dir = os.path.join(root, ".git")
    if os.path.isdir(git_dir):
        try:
            status = await asyncio.create_subprocess_exec(
                "git", "status", "--porcelain",
                cwd=root,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(status.communicate(), timeout=10)
            if status.returncode == 0 and (stdout or b"").strip():
                add = await asyncio.create_subprocess_exec(
                    "git", "add", "-A",
                    cwd=root,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await asyncio.wait_for(add.communicate(), timeout=15)
                commit = await asyncio.create_subprocess_exec(
                    "git", "commit", "-m", "Helper Program: post-build cleanup commit",
                    cwd=root,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                c_out, c_err = await asyncio.wait_for(commit.communicate(), timeout=15)
                if commit.returncode == 0:
                    findings["commit_created"] = "post-build cleanup commit"
                else:
                    findings["commit_error"] = (c_err or c_out or b"").decode(
                        "utf-8", errors="replace"
                    )[:300]
        except (asyncio.TimeoutError, OSError) as e:
            findings["commit_error"] = f"git auto-commit failed: {e}"
        try:
            envlog = await asyncio.create_subprocess_exec(
                "git", "log", "--all", "--pretty=format:%H", "--", "*.env", ".env",
                cwd=root,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            e_out, _ = await asyncio.wait_for(envlog.communicate(), timeout=10)
            if envlog.returncode == 0 and (e_out or b"").strip():
                findings["env_in_git"] = True
        except (asyncio.TimeoutError, OSError):
            pass

    # 6) Severity classification.
    # red   → anything that blocks a runnable build (syntax errors, env leak)
    # yellow→ quality issues (TODOs, placeholders, oversized files, empty files)
    # green → clean
    red = bool(
        findings["python_errors"]
        or findings["node_errors"]
        or findings["env_in_git"]
    )
    yellow = bool(
        findings["empty_files"]
        or findings["oversized_files"]
        or findings["placeholder_files"]
        or findings["todo_files"]
    )
    severity = "red" if red else ("yellow" if yellow else "green")

    # 7) Write BUILD-AUDIT.md.
    def _bullets(items: list[str], limit: int = 25) -> str:
        if not items:
            return "_none_"
        head = items[:limit]
        tail = len(items) - len(head)
        out = "\n".join(f"- `{x}`" for x in head)
        if tail > 0:
            out += f"\n- …and {tail} more"
        return out

    badge = {"green": "🟢 GREEN", "yellow": "🟡 YELLOW", "red": "🔴 RED"}[severity]
    lines = [
        f"# BUILD-AUDIT — {name or '(unnamed)'}",
        "",
        f"**Status: {badge}**",
        "",
        f"- Generated: {datetime.now(timezone.utc).isoformat(timespec='seconds')}",
        f"- Project: `{project_dir}`",
        "",
        "## File size",
        "",
        "**Empty files (0 bytes):**",
        "",
        _bullets(findings["empty_files"]),
        "",
        "**Oversized files (>10 MB):**",
        "",
        _bullets(findings["oversized_files"]),
        "",
        "## Syntax checks",
        "",
        "**Python (`py_compile`) errors:**",
        "",
        _bullets(findings["python_errors"]),
        "",
        "**Node (`node --check`) errors:**",
        "",
        _bullets(findings["node_errors"]) if node_bin else "_node not installed — skipped_",
        "",
        "## Source scans",
        "",
        "**Files with unresolved `{PLACEHOLDER}` markers:**",
        "",
        _bullets(findings["placeholder_files"]),
        "",
        "**Files with TODO/FIXME/XXX/HACK:**",
        "",
        _bullets(findings["todo_files"]),
        "",
        "## Git",
        "",
        f"- Auto-commit: {findings['commit_created'] or '_nothing to commit_'}",
    ]
    if findings["commit_error"]:
        lines.append(f"- Commit error: `{findings['commit_error']}`")
    lines.append(
        f"- `.env` files in git history: "
        + ("**YES — security review required**" if findings["env_in_git"] else "no")
    )
    lines.append("")

    audit_path = os.path.join(root, "BUILD-AUDIT.md")
    try:
        with open(audit_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        logger.info(f"[{session_id}] Saved {audit_path}")
    except OSError as e:
        logger.warning(f"[{session_id}] Could not save BUILD-AUDIT.md: {e}")

    # 8) Dashboard card — distinct event so the UI can render a coloured
    # audit summary next to the build report.
    counts = {
        "empty": len(findings["empty_files"]),
        "oversized": len(findings["oversized_files"]),
        "python_errors": len(findings["python_errors"]),
        "node_errors": len(findings["node_errors"]),
        "placeholders": len(findings["placeholder_files"]),
        "todos": len(findings["todo_files"]),
        "env_in_git": bool(findings["env_in_git"]),
        "commit_created": bool(findings["commit_created"]),
    }
    await _emit(session_id, {
        "event": "build_audit",
        "severity": severity,
        "counts": counts,
        "path": audit_path,
    })

    audit_summary_line = (
        f"Post-build audit: **{badge}** — "
        f"{counts['python_errors']} py errors, "
        f"{counts['node_errors']} js errors, "
        f"{counts['placeholders']} placeholder files, "
        f"{counts['todos']} TODO files, "
        f"{counts['empty']} empty, "
        f"{counts['oversized']} oversized"
        + (" · ⚠ .env in git history" if counts["env_in_git"] else "")
    )
    try:
        audit_msg = await db.save_message(
            session_id=session_id,
            turn=session.get("current_turn", 0),
            actor="SYSTEM",
            content=audit_summary_line,
        )
        await _emit(session_id, {"event": "new_message", "message": audit_msg})
    except Exception as e:
        logger.warning(f"[{session_id}] audit SYSTEM card failed: {e}")

    # 9) Discord ping — single compact message summarising the audit. Fails
    # silently when Discord isn't configured.
    try:
        cfg = _config.get_config() or {}
        discord_cfg = cfg.get("discord") or {}
        bot_token = discord_cfg.get("bot_token", "") or ""
        channel_id = discord_cfg.get("channel_id", "") or ""
        if bot_token and channel_id:
            import httpx
            colour = {"green": 0x2F7A3A, "yellow": 0xC79A2A, "red": 0xB4302E}[severity]
            payload = {
                "embeds": [{
                    "title": f"{badge} Post-build audit: {name or '(unnamed)'}",
                    "description": audit_summary_line,
                    "color": colour,
                    "footer": {"text": "Helper Program • BUILD-AUDIT.md saved to project folder"},
                }]
            }
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(
                    f"https://discord.com/api/v10/channels/{channel_id}/messages",
                    json=payload,
                    headers={
                        "Authorization": f"Bot {bot_token}",
                        "Content-Type": "application/json",
                    },
                )
    except Exception as e:
        logger.warning(f"[{session_id}] audit Discord ping failed: {e}")


def _compute_session_cache_ratio(info: dict) -> float:
    """Return the session's cache-read / billable-input ratio (0..1).

    FIX 2 — used by BUILD-CERTIFICATE.md and /analytics to surface the
    rolling cache-hit rate. 0.0 means no data yet or no caching.
    """
    totals = (info or {}).get("cache_totals") or {}
    billable = int(totals.get("billable_input_tokens") or 0)
    if billable <= 0:
        return 0.0
    cache_read = int(totals.get("cache_read_tokens") or 0)
    return round(cache_read / billable, 3)


def _accumulate_cost(totals: dict, usage: dict) -> dict:
    totals["input_tokens"] += usage.get("input_tokens", 0) or 0
    totals["output_tokens"] += usage.get("output_tokens", 0) or 0
    totals["cache_read_tokens"] += usage.get("cache_read_tokens", 0) or 0
    totals["cache_write_tokens"] += usage.get("cache_write_tokens", 0) or 0
    totals["total_cost_usd"] = round(
        totals["total_cost_usd"] + (usage.get("total_cost_usd", 0.0) or 0.0), 6
    )
    totals["saved_by_cache_usd"] = round(
        totals["saved_by_cache_usd"] + (usage.get("saved_by_cache_usd", 0.0) or 0.0), 6
    )
    totals["calls"] += 1
    return totals


# Auto-retry: how many times CC may fail before we surface the error to the
# human. Each retry reuses the same prompt with a "previous attempt failed"
# preamble so the next pass knows what went wrong.
CC_MAX_RETRIES = 3


# Per-turn checkpoints — one JSON per turn under the session's checkpoint dir.
# Capped to keep disk usage bounded; the resume endpoint can pick any turn
# still on disk.
_CHECKPOINTS_ROOT = os.path.expanduser("~/.helper-program/checkpoints")
_CHECKPOINT_KEEP = 50


# ── Storage cleanup + transcript compression ────────────────────────────
# Default retention windows. Everything here is about large on-disk artefacts;
# the DB is never touched by cleanup. Users can override via POST /system/cleanup
# body, or change the defaults in the Settings → Storage panel.
_HELPER_ROOT = os.path.expanduser("~/.helper-program")
_SESSIONS_DIR = os.path.join(_HELPER_ROOT, "sessions")
_PROFILES_DIR = os.path.join(_HELPER_ROOT, "profiles")
_PROJECTS_DIR = os.path.join(_HELPER_ROOT, "projects")

DEFAULT_TRANSCRIPT_RETENTION_DAYS = 60
DEFAULT_CHECKPOINT_RETENTION_DAYS = 30
DEFAULT_MANIFEST_RETENTION_DAYS   = 90

# Names that must NEVER be deleted regardless of age. The cleanup walker
# treats any file whose basename matches this set as immortal.
_IMMORTAL_BASENAMES = frozenset({
    "WHAT-I-BUILT.md",
    "BUILD-CERTIFICATE.md",
    "MANUAL-ACTIONS.md",
})


def _dir_size_bytes(path: str) -> int:
    """Recursive disk usage in bytes. Returns 0 on any error — callers are
    display-only, so a failure should never surface as a traceback."""
    total = 0
    try:
        for root, _dirs, files in os.walk(path, followlinks=False):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except Exception:
                    pass
    except Exception:
        return 0
    return total


def _is_immortal(path: str) -> bool:
    return os.path.basename(path) in _IMMORTAL_BASENAMES


def _gzip_transcript(session_id: str) -> dict:
    """Gzip ``sessions/{session_id}.jsonl`` → ``.jsonl.gz`` in place.

    Called from the completion path so finished builds compress their
    transcripts (typical savings 60-80%). No-op when the file is missing
    or already gzipped. Never raises — compression is a nice-to-have.
    """
    import gzip as _gz
    src = os.path.join(_SESSIONS_DIR, f"{session_id}.jsonl")
    dst = src + ".gz"
    out = {"compressed": False, "saved_bytes": 0}
    try:
        if not os.path.isfile(src):
            return out
        if os.path.isfile(dst):
            # Another process beat us to it — drop the plain file.
            try:
                os.unlink(src)
            except Exception:
                pass
            return out
        orig = os.path.getsize(src)
        tmp = dst + ".part"
        with open(src, "rb") as fin, _gz.open(tmp, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout, length=1 << 20)
        os.replace(tmp, dst)
        new = os.path.getsize(dst)
        os.unlink(src)
        out["compressed"] = True
        out["saved_bytes"] = max(orig - new, 0)
    except Exception as e:
        logger.warning(f"[{session_id}] gzip transcript failed: {e}")
        # Best-effort cleanup of partial file
        try:
            if os.path.isfile(dst + ".part"):
                os.unlink(dst + ".part")
        except Exception:
            pass
    return out


def _open_transcript(session_id: str):
    """Open a transcript for reading, transparently handling .jsonl and .jsonl.gz.

    Returns a text-mode file object or ``None`` if neither variant exists.
    """
    import gzip as _gz
    plain = os.path.join(_SESSIONS_DIR, f"{session_id}.jsonl")
    if os.path.isfile(plain):
        return open(plain, "r", encoding="utf-8")
    gz = plain + ".gz"
    if os.path.isfile(gz):
        return _gz.open(gz, "rt", encoding="utf-8")
    return None


def _run_storage_cleanup(
    *,
    transcript_days: int = DEFAULT_TRANSCRIPT_RETENTION_DAYS,
    checkpoint_days: int = DEFAULT_CHECKPOINT_RETENTION_DAYS,
    manifest_days:   int = DEFAULT_MANIFEST_RETENTION_DAYS,
    now: float | None = None,
) -> dict:
    """Delete old on-disk artefacts; log a single summary line.

    Scope:
      * transcripts  (sessions/*.jsonl and *.jsonl.gz)       → transcript_days
      * checkpoints  (checkpoints/*/turn_*.json)              → checkpoint_days
      * build manifests (projects/*/build-manifest.json etc.) → manifest_days
      * empty profile directories (profiles/*)                → any age

    Never deletes DB rows, WHAT-I-BUILT.md, BUILD-CERTIFICATE.md, or
    MANUAL-ACTIONS.md. Returns a dict suitable for JSON API responses.
    """
    now_ts = now if now is not None else _time.time()
    freed = 0
    actions = {
        "transcripts_deleted": 0,
        "checkpoints_deleted": 0,
        "manifests_deleted": 0,
        "empty_profiles_deleted": 0,
    }

    def _older_than(path: str, days: int) -> bool:
        try:
            return (now_ts - os.path.getmtime(path)) > (days * 86400)
        except Exception:
            return False

    def _rm_file(path: str) -> int:
        if _is_immortal(path):
            return 0
        try:
            size = os.path.getsize(path)
            os.unlink(path)
            return size
        except Exception:
            return 0

    # 1. Transcripts (top-level jsonl[.gz] under sessions/)
    try:
        if os.path.isdir(_SESSIONS_DIR):
            for entry in os.listdir(_SESSIONS_DIR):
                full = os.path.join(_SESSIONS_DIR, entry)
                if not os.path.isfile(full):
                    continue
                if not (entry.endswith(".jsonl") or entry.endswith(".jsonl.gz")):
                    continue
                if _older_than(full, transcript_days):
                    saved = _rm_file(full)
                    if saved:
                        freed += saved
                        actions["transcripts_deleted"] += 1
    except Exception as e:
        logger.warning(f"storage-cleanup: transcripts pass failed: {e}")

    # 2. Checkpoints — per-session directory of turn_*.json
    try:
        if os.path.isdir(_CHECKPOINTS_ROOT):
            for sid in os.listdir(_CHECKPOINTS_ROOT):
                sd = os.path.join(_CHECKPOINTS_ROOT, sid)
                if not os.path.isdir(sd):
                    continue
                for name in os.listdir(sd):
                    full = os.path.join(sd, name)
                    if not os.path.isfile(full):
                        continue
                    if _older_than(full, checkpoint_days):
                        saved = _rm_file(full)
                        if saved:
                            freed += saved
                            actions["checkpoints_deleted"] += 1
                # Remove dir if it's now empty
                try:
                    if not os.listdir(sd):
                        os.rmdir(sd)
                except Exception:
                    pass
    except Exception as e:
        logger.warning(f"storage-cleanup: checkpoints pass failed: {e}")

    # 3. Build manifests (projects/*/build-manifest*.json)
    try:
        if os.path.isdir(_PROJECTS_DIR):
            for slug in os.listdir(_PROJECTS_DIR):
                proj = os.path.join(_PROJECTS_DIR, slug)
                if not os.path.isdir(proj):
                    continue
                for name in os.listdir(proj):
                    if not (name.startswith("build-manifest") and name.endswith(".json")):
                        continue
                    full = os.path.join(proj, name)
                    if not os.path.isfile(full):
                        continue
                    if _older_than(full, manifest_days):
                        saved = _rm_file(full)
                        if saved:
                            freed += saved
                            actions["manifests_deleted"] += 1
    except Exception as e:
        logger.warning(f"storage-cleanup: manifests pass failed: {e}")

    # 4. Empty profile directories
    try:
        if os.path.isdir(_PROFILES_DIR):
            for name in os.listdir(_PROFILES_DIR):
                full = os.path.join(_PROFILES_DIR, name)
                if not os.path.isdir(full):
                    continue
                try:
                    if not os.listdir(full):
                        os.rmdir(full)
                        actions["empty_profiles_deleted"] += 1
                except Exception:
                    pass
    except Exception as e:
        logger.warning(f"storage-cleanup: empty-profiles pass failed: {e}")

    mb = freed / (1024 * 1024)
    logger.info(f"Storage cleanup: freed {mb:.2f} MB ({actions})")
    return {"freed_bytes": freed, "freed_mb": round(mb, 2), "actions": actions}


async def start_cleanup_scheduler(interval_seconds: int = 24 * 3600) -> None:
    """Run the cleanup once immediately, then every ``interval_seconds``.

    Fire-and-forget background task spawned from FastAPI startup. Failures
    are logged but never propagate — a broken cleanup pass must not crash
    the app.
    """
    while True:
        try:
            await asyncio.to_thread(_run_storage_cleanup)
        except Exception as e:
            logger.warning(f"storage-cleanup scheduled pass failed: {e}")
        try:
            await asyncio.sleep(interval_seconds)
        except asyncio.CancelledError:
            return


# ── One-click project runner ────────────────────────────────────────────
# Lets the dashboard launch a completed build's dev server(s) directly.
# Each entry in `_running_projects` tracks one or two subprocesses (backend
# + optional frontend) per session, plus a bounded log ring and a list of
# asyncio.Queues that the WS endpoint uses to fan out fresh log lines to
# connected browsers.
import signal as _signal
import threading as _threading
from collections import deque as _deque

_DEFAULT_BACKEND_PORT = 9000
_DEFAULT_FRONTEND_PORT = 5173
_PROJECT_LOG_RING = 500        # lines kept per session
_PROJECT_STOP_TIMEOUT = 3.0    # seconds between SIGTERM and SIGKILL

_running_projects: dict[str, dict] = {}
_running_projects_lock = _threading.Lock()


def _project_detect(project_dir: str) -> dict:
    """Inspect ``project_dir`` and return a plan ``{backend, frontend}``.

    Each side is either ``None`` or ``{"cmd": [...], "port": int, "cwd": str,
    "label": str}``. Detection mirrors the rules in the feature request:
    uvicorn for daemon.main/main, Django runserver, npm run dev, Makefile
    `run` target, then ``scripts/start.sh``. The frontend is picked up from
    ``ui/package.json`` if present.
    """
    out = {"backend": None, "frontend": None}
    try:
        if not project_dir or not os.path.isdir(project_dir):
            return out
        has = lambda rel: os.path.exists(os.path.join(project_dir, rel))
        read = lambda rel: open(os.path.join(project_dir, rel), "r", encoding="utf-8", errors="ignore").read()

        backend_port = _DEFAULT_BACKEND_PORT
        if has("daemon/main.py"):
            out["backend"] = {
                "cmd": ["uvicorn", "daemon.main:app", "--reload", "--port", str(backend_port)],
                "port": backend_port, "cwd": project_dir, "label": "uvicorn (daemon.main)",
            }
        elif has("main.py"):
            out["backend"] = {
                "cmd": ["uvicorn", "main:app", "--reload", "--port", str(backend_port)],
                "port": backend_port, "cwd": project_dir, "label": "uvicorn (main)",
            }
        elif has("manage.py"):
            out["backend"] = {
                "cmd": ["python", "manage.py", "runserver", f"0.0.0.0:{backend_port}"],
                "port": backend_port, "cwd": project_dir, "label": "Django runserver",
            }
        elif has("package.json"):
            try:
                pj = json.loads(read("package.json"))
                if isinstance(pj.get("scripts"), dict) and "dev" in pj["scripts"]:
                    out["backend"] = {
                        "cmd": ["npm", "run", "dev"],
                        "port": backend_port, "cwd": project_dir, "label": "npm run dev",
                    }
            except Exception:
                pass
        if out["backend"] is None and has("Makefile"):
            try:
                if _re.search(r"^run\s*:", read("Makefile"), flags=_re.MULTILINE):
                    out["backend"] = {
                        "cmd": ["make", "run"],
                        "port": backend_port, "cwd": project_dir, "label": "make run",
                    }
            except Exception:
                pass
        if out["backend"] is None and has("scripts/start.sh"):
            out["backend"] = {
                "cmd": ["bash", "scripts/start.sh"],
                "port": backend_port, "cwd": project_dir, "label": "scripts/start.sh",
            }

        if has("ui/package.json"):
            out["frontend"] = {
                "cmd": ["npm", "run", "dev"],
                "port": _DEFAULT_FRONTEND_PORT,
                "cwd": os.path.join(project_dir, "ui"),
                "label": "ui / npm run dev",
            }
    except Exception as e:
        logger.warning("project detect failed for %s: %s", project_dir, e)
    return out


def _project_broadcast_log(session_id: str, line: str) -> None:
    """Append a line to the ring buffer and fan it out to listener queues."""
    entry = _running_projects.get(session_id)
    if entry is None:
        return
    ring: _deque = entry["logs"]
    ring.append(line)
    for q in list(entry.get("listeners", [])):
        try:
            q.put_nowait(line)
        except Exception:
            pass


def _project_stream_reader(session_id: str, proc: subprocess.Popen, tag: str) -> None:
    """Background thread — reads combined stdout/stderr of ``proc`` and fans
    each line out via _project_broadcast_log. Lines are prefixed with
    ``[backend] `` or ``[frontend] `` so the dashboard can colour them."""
    try:
        if proc.stdout is None:
            return
        for raw in iter(proc.stdout.readline, b""):
            try:
                line = raw.decode("utf-8", errors="replace").rstrip("\n")
            except Exception:
                line = repr(raw)
            _project_broadcast_log(session_id, f"[{tag}] {line}")
    except Exception as e:
        _project_broadcast_log(session_id, f"[{tag}] !! reader died: {e}")
    finally:
        try:
            rc = proc.wait(timeout=0.5)
        except Exception:
            rc = None
        _project_broadcast_log(session_id, f"[{tag}] !! process exited (rc={rc})")


def _project_spawn(session_id: str, plan_side: dict, tag: str) -> subprocess.Popen:
    """Start a subprocess with combined stdout/stderr for easy log capture."""
    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("FORCE_COLOR", "0")
    proc = subprocess.Popen(
        plan_side["cmd"],
        cwd=plan_side["cwd"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        bufsize=1,
        start_new_session=True,  # own process group — clean shutdown of children
    )
    t = _threading.Thread(
        target=_project_stream_reader,
        args=(session_id, proc, tag),
        daemon=True,
        name=f"proj-log-{session_id[:8]}-{tag}",
    )
    t.start()
    return proc


def start_project(session_id: str, project_dir: str) -> dict:
    """Start backend (+ optional frontend) for ``session_id``. Returns the
    status dict the dashboard wants. Idempotent: re-start after stop works.
    Raises RuntimeError if already running or nothing detectable to run."""
    with _running_projects_lock:
        existing = _running_projects.get(session_id)
        if existing and _project_any_alive(existing):
            raise RuntimeError("project already running for this session")

        plan = _project_detect(project_dir)
        if plan["backend"] is None and plan["frontend"] is None:
            raise RuntimeError(
                "No runnable target detected. Checked: daemon/main.py, main.py, "
                "manage.py, package.json (dev script), Makefile (run), scripts/start.sh, "
                "ui/package.json."
            )

        entry = {
            "session_id": session_id,
            "project_dir": project_dir,
            "plan": plan,
            "backend": None,
            "frontend": None,
            "logs": _deque(maxlen=_PROJECT_LOG_RING),
            "listeners": [],
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        _running_projects[session_id] = entry

    try:
        if plan["backend"]:
            _project_broadcast_log(session_id, f"[sys] starting backend: {' '.join(plan['backend']['cmd'])}")
            p = _project_spawn(session_id, plan["backend"], "backend")
            entry["backend"] = {
                "pid": p.pid, "port": plan["backend"]["port"],
                "url": f"http://localhost:{plan['backend']['port']}",
                "label": plan["backend"]["label"],
                "proc": p,
            }
        if plan["frontend"]:
            _project_broadcast_log(session_id, f"[sys] starting frontend: {' '.join(plan['frontend']['cmd'])}")
            p = _project_spawn(session_id, plan["frontend"], "frontend")
            entry["frontend"] = {
                "pid": p.pid, "port": plan["frontend"]["port"],
                "url": f"http://localhost:{plan['frontend']['port']}",
                "label": plan["frontend"]["label"],
                "proc": p,
            }
    except FileNotFoundError as e:
        stop_project(session_id)  # best-effort cleanup
        raise RuntimeError(f"Command not found: {e}") from e
    except Exception as e:
        stop_project(session_id)
        raise RuntimeError(f"Failed to start project: {e}") from e

    return get_project_status(session_id)


def _project_any_alive(entry: dict) -> bool:
    for side in ("backend", "frontend"):
        s = entry.get(side)
        if s and s.get("proc") and s["proc"].poll() is None:
            return True
    return False


def stop_project(session_id: str) -> dict:
    """Terminate backend + frontend for the session. Always returns the new
    status (never raises — stopping a not-running project is a no-op)."""
    entry = _running_projects.get(session_id)
    if entry is None:
        return {"running": False, "session_id": session_id}

    for side in ("backend", "frontend"):
        s = entry.get(side)
        if not s:
            continue
        proc = s.get("proc")
        if proc is None:
            continue
        if proc.poll() is not None:
            continue
        _project_broadcast_log(session_id, f"[sys] stopping {side} (pid={proc.pid})")
        try:
            # Kill the whole process group so uvicorn's --reload worker dies too
            os.killpg(os.getpgid(proc.pid), _signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=_PROJECT_STOP_TIMEOUT)
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), _signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    status = get_project_status(session_id)
    # Keep the entry (preserving logs) for a brief post-mortem; dashboard can
    # still fetch the last few hundred lines. Re-start re-creates the entry.
    return status


def get_project_status(session_id: str) -> dict:
    entry = _running_projects.get(session_id)
    if entry is None:
        return {"running": False, "session_id": session_id}

    def _side_status(side_key: str) -> dict | None:
        s = entry.get(side_key)
        if not s:
            return None
        proc = s.get("proc")
        alive = proc is not None and proc.poll() is None
        return {
            "pid": s.get("pid"),
            "port": s.get("port"),
            "url": s.get("url"),
            "label": s.get("label"),
            "running": alive,
            "exit_code": None if alive or proc is None else proc.returncode,
        }

    return {
        "session_id": session_id,
        "running": _project_any_alive(entry),
        "project_dir": entry.get("project_dir"),
        "started_at": entry.get("started_at"),
        "backend": _side_status("backend"),
        "frontend": _side_status("frontend"),
        "log_count": len(entry.get("logs") or []),
    }


def get_project_logs(session_id: str, tail: int | None = None) -> list[str]:
    """Return buffered log lines (last ``tail`` if given, else all)."""
    entry = _running_projects.get(session_id)
    if entry is None:
        return []
    logs = list(entry.get("logs") or [])
    if tail is not None and tail > 0:
        return logs[-tail:]
    return logs


def subscribe_project_logs(session_id: str) -> asyncio.Queue:
    """Create a bounded queue that will receive new log lines for a session.
    Use ``unsubscribe_project_logs(session_id, q)`` when done."""
    q: asyncio.Queue = asyncio.Queue(maxsize=1000)
    entry = _running_projects.get(session_id)
    if entry is not None:
        entry.setdefault("listeners", []).append(q)
    return q


def unsubscribe_project_logs(session_id: str, q: asyncio.Queue) -> None:
    entry = _running_projects.get(session_id)
    if entry is None:
        return
    try:
        entry.get("listeners", []).remove(q)
    except ValueError:
        pass


def shutdown_all_projects() -> None:
    """Kill every project subprocess. Called from the FastAPI shutdown hook."""
    for sid in list(_running_projects.keys()):
        try:
            stop_project(sid)
        except Exception as e:
            logger.warning("shutdown_all_projects: %s -> %s", sid, e)


def _checkpoint_dir(session_id: str) -> str:
    return os.path.join(_CHECKPOINTS_ROOT, session_id)


def _write_checkpoint(session_id: str, turn: int, payload: dict) -> None:
    """Write `payload` as turn_{turn}.json and prune old checkpoints.

    FIX 9 — retries up to 3 times with 100ms backoff on transient failures
    (disk full momentarily, rename races, etc.). All-fail is logged loudly
    but never raises: a missed checkpoint must never block the build.
    """
    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            d = _checkpoint_dir(session_id)
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, f"turn_{turn:06d}.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, default=str)
            # Prune oldest beyond _CHECKPOINT_KEEP.
            files = sorted(
                f for f in os.listdir(d)
                if f.startswith("turn_") and f.endswith(".json")
            )
            excess = len(files) - _CHECKPOINT_KEEP
            for old in files[:max(0, excess)]:
                try:
                    os.remove(os.path.join(d, old))
                except OSError:
                    pass
            return
        except Exception as e:
            last_err = e
            logger.warning(
                f"checkpoint write attempt {attempt}/3 failed for "
                f"{session_id} turn {turn}: {e}"
            )
            _time.sleep(0.1)
    logger.error(
        f"checkpoint write ALL attempts failed for {session_id} turn {turn}: "
        f"{last_err} — build continues uncheckpointed for this turn"
    )


def list_checkpoints(session_id: str) -> list[dict]:
    """Return [{turn, path, mtime}] sorted by turn ascending."""
    d = _checkpoint_dir(session_id)
    if not os.path.isdir(d):
        return []
    out = []
    for fn in os.listdir(d):
        if not (fn.startswith("turn_") and fn.endswith(".json")):
            continue
        try:
            turn = int(fn[len("turn_"):-len(".json")])
        except ValueError:
            continue
        full = os.path.join(d, fn)
        try:
            out.append({"turn": turn, "path": full, "mtime": os.path.getmtime(full)})
        except OSError:
            continue
    return sorted(out, key=lambda x: x["turn"])


def read_checkpoint(session_id: str, turn: int) -> dict | None:
    path = os.path.join(_checkpoint_dir(session_id), f"turn_{turn:06d}.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            cp = json.load(f)
    except Exception as e:
        logger.warning(f"checkpoint read failed for {session_id} turn {turn}: {e}")
        return None
    # S2: integrity check. The checkpoint must be a dict with at least the
    # fields resume_from_checkpoint actually reads. A corrupt or truncated
    # file gets rejected (None) so the caller falls back to current state
    # rather than crashing on KeyError mid-resume.
    if not isinstance(cp, dict):
        logger.warning(f"S2: checkpoint {session_id}/{turn} not a dict — ignoring")
        return None
    required = {"session_id", "turn"}
    if not required.issubset(cp.keys()):
        logger.warning(f"S2: checkpoint {session_id}/{turn} missing required fields — ignoring")
        return None
    return cp


async def resume_from_checkpoint(session_id: str, turn: int) -> dict:
    """Restore session state from a per-turn checkpoint and restart the loop.

    Truncates DB messages above `turn`, restores docs_state, then re-enters
    start_session. Refuses if the session is currently active.
    """
    if session_id in _active:
        raise ValueError(f"Stop session {session_id} before resuming from a checkpoint")
    cp = read_checkpoint(session_id, turn)
    if cp is None:
        raise ValueError(f"No checkpoint at turn {turn} for session {session_id}")
    session = await db.get_session(session_id)
    if session is None:
        raise ValueError(f"Session {session_id} not found")
    # FIX 13 — reject checkpoints newer than the DB's current_turn. A checkpoint
    # ahead of the DB means the DB write failed after checkpoint write, so the
    # DB is authoritative. Fall back to DB state instead of rolling forward
    # into ghost turns that never persisted.
    cp_turn = cp.get("turn")
    db_turn = session.get("current_turn")
    if isinstance(cp_turn, int) and isinstance(db_turn, int) and cp_turn > db_turn:
        logger.warning(
            f"[{session_id}] Checkpoint rejected — newer than DB state "
            f"(cp_turn={cp_turn}, db_turn={db_turn}), using DB"
        )
        await db.update_session_status(session_id, "running")
        return await start_session(session_id, opening_prompt=None)
    # Truncate transcript and restore docs_state.
    if hasattr(db, "truncate_messages_after_turn"):
        await db.truncate_messages_after_turn(session_id, turn)
    if hasattr(db, "set_current_turn"):
        await db.set_current_turn(session_id, turn)
    if isinstance(cp.get("docs_state"), dict):
        await db.update_docs_state(session_id, cp["docs_state"])
    await db.update_session_status(session_id, "running")
    return await start_session(session_id, opening_prompt=None)


# Active sessions: session_id -> session info dict
_active: dict[str, dict[str, Any]] = {}

# Callback for broadcasting WebSocket events — set by api.py at startup
_broadcast: Callable[[str, dict], Awaitable[None]] | None = None


def set_broadcast(fn: Callable[[str, dict], Awaitable[None]]):
    global _broadcast
    _broadcast = fn


async def _emit(session_id: str, data: dict):
    # FIX 11 — emit-failure tolerance. DB writes are the source of truth for
    # transcript/state; a dropped WebSocket frame is a cosmetic problem that
    # the dashboard recovers from on reconnect via its DB replay. We must
    # never let a broadcast failure raise into the session loop and abort
    # the turn. Any exception here is logged and swallowed.
    if not _broadcast:
        return
    try:
        await _broadcast(session_id, data)
    except Exception as e:
        logger.warning(
            f"[{session_id}] broadcast failed (event={data.get('event','?')}): "
            f"{type(e).__name__}: {e}"
        )


async def _broadcast_all(data: dict):
    """Broadcast to every currently active session. Used for global events
    like caffeinate state changes and rate-limit notices that aren't tied
    to a single session."""
    if not _broadcast:
        return
    for sid in list(_active.keys()):
        try:
            await _broadcast(sid, data)
        except Exception:
            continue


async def _persist_trim_summary(session_id: str, actor: str, dropped: list[dict]) -> None:
    """Hook for llm_client._trim_history_for_context — when the trimmer drops
    middle-of-conversation messages, append a one-line-per-message summary to
    the session notes so Claude One's earlier decisions live on in human-
    readable form. Failures here never block the LLM call.
    """
    if not dropped:
        return
    try:
        from pathlib import Path as _Path
        notes_path = _Path(os.path.expanduser(f"~/.helper-program/notes/{session_id}.txt"))
        notes_path.parent.mkdir(parents=True, exist_ok=True)
        ts = _time.strftime("%Y-%m-%d %H:%M:%S", _time.localtime())
        lines = [
            f"\n[{ts}] Context trim — {actor}: dropped {len(dropped)} messages "
            f"to fit the context window. Summaries below; the live transcript "
            f"in the dashboard still has the full text.",
        ]
        for m in dropped:
            role = (m.get("role") or "?")
            content = m.get("content") or ""
            if isinstance(content, list):
                # Anthropic block format — extract text blocks only.
                content = " ".join(
                    (b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"
                )
            text = str(content).replace("\n", " ").strip()
            if len(text) > 240:
                text = text[:237] + "..."
            lines.append(f"  - {role}: {text}")
        existing = ""
        if notes_path.is_file():
            existing = notes_path.read_text(encoding="utf-8")
        notes_path.write_text(existing + "\n".join(lines) + "\n", encoding="utf-8")
    except Exception as e:
        logger.warning(f"[{session_id}] _persist_trim_summary failed: {e}")


async def _rate_limit_notice_cb(attempt: int, wait_seconds: int) -> None:
    """Wired into llm_client — fan a rate-limit event out to every active
    dashboard so the banner reflects the retry. Never raises.
    """
    try:
        await _broadcast_all({
            "event": "rate_limited",
            "attempt": attempt,
            "wait_seconds": wait_seconds,
            "message": f"Anthropic rate limited — auto-retrying in {wait_seconds}s",
        })
    except Exception as e:
        logger.warning("rate_limit notice broadcast failed: %s", e)


# Register once at import time. Safe even before set_broadcast is called —
# the callback no-ops when _broadcast is still None.
llm_client.set_rate_limit_notice(_rate_limit_notice_cb)
llm_client.set_context_trim_hook(_persist_trim_summary)


# FIX 2 — cache-hit accumulator. Fold each call's cache_read / input_tokens
# into the active session's info["cache_totals"]. Synchronous so it can be
# called from inside send_message without awaiting. Session may not be live
# (e.g. test_api_key) — we no-op silently when there's no matching info.
def _cache_accumulator_cb(session_id: str, cache_read: int, input_tokens: int) -> None:
    try:
        info = _active.get(session_id)
        if not info:
            return
        totals = info.get("cache_totals")
        if not isinstance(totals, dict):
            totals = {"cache_read_tokens": 0, "billable_input_tokens": 0, "calls": 0}
            info["cache_totals"] = totals
        totals["cache_read_tokens"] += int(cache_read or 0)
        totals["billable_input_tokens"] += int((cache_read or 0) + (input_tokens or 0))
        totals["calls"] += 1
    except Exception as e:
        logger.warning(f"cache accumulator failed: {e}")


llm_client.set_cache_accumulator(_cache_accumulator_cb)


# FIX 4 — cost attributor. Thread each call's cost into the active session's
# per-category bucket. Call site: llm_client.send_message (coordination by
# default) and llm_client.send_batch_message (analysis/verification).
def _cost_attributor_cb(session_id: str, category: str, cost_usd: float) -> None:
    try:
        info = _active.get(session_id)
        if not info:
            return
        totals = info.get("cost_totals")
        if not isinstance(totals, dict):
            return
        key = f"{category}_cost_usd"
        if key in totals:
            totals[key] = round(float(totals.get(key) or 0.0) + float(cost_usd or 0.0), 6)
    except Exception as e:
        logger.warning(f"cost attributor failed: {e}")


llm_client.set_cost_attributor(_cost_attributor_cb)


# IMP 1 — context-pressure notice. llm_client's 200K-token guard calls this
# when a request crosses 190K (severity="warning") or 195K ("critical").
# We fan it out over the session's WebSocket so the dashboard can light up
# a yellow banner + session-header badge without polling.
async def _context_pressure_notice_cb(
    session_id: str, severity: str, token_estimate: int, message: str,
) -> None:
    try:
        await _emit(session_id, {
            "event": "context_pressure",
            "severity": severity,
            "token_estimate": token_estimate,
            "message": message,
        })
    except Exception as e:
        logger.warning(f"context_pressure broadcast failed: {e}")


llm_client.set_context_pressure_notice(_context_pressure_notice_cb)


# NOTE: We deliberately do NOT register llm_client.set_model_fallback_notice
# here. The session loop detects the fallback post-call by comparing
# usage["model"] to the requested model — that path can update the per-session
# effective_model AND broadcast a clean session-scoped banner, which the
# llm_client-side broadcast can't do (it has no session_id).


def _any_running_sessions() -> bool:
    """True if at least one active session is running or waiting (not paused/errored)."""
    return any(info.get("status") in {"running", "waiting"} for info in _active.values())


async def _emit_caffeinate_state():
    active = caffeinate_manager.is_active()
    await _broadcast_all({"event": "caffeinate_state", "active": active})


def _resolve_discord_creds() -> tuple[str, str]:
    """Return (bot_token, channel_id) from global config, or ('', '')."""
    try:
        from helper_program import config
        cfg = config.get_config() or {}
        discord = cfg.get("discord") or {}
        return discord.get("bot_token", "") or "", discord.get("channel_id", "") or ""
    except Exception:
        return "", ""


async def _ping_human(session_id: str, session: dict, actor_name: str, question: str):
    """Fire a Discord bot-API ping if configured. Never raises.

    On failure, emits a `notify_warning` WebSocket event so the dashboard can
    display a small warning icon.
    """
    token, channel = _resolve_discord_creds()
    if not token or not channel:
        return
    ok = False
    try:
        ok = await send_human_ping(
            session_name=session.get("name", ""),
            actor_name=actor_name,
            question_text=question,
            bot_token=token,
            channel_id=channel,
            progress=_progress_context(session),
        )
    except Exception as e:
        logger.warning("send_human_ping failed: %s", e)
        ok = False
    if not ok:
        await _emit(session_id, {
            "event": "notify_warning",
            "message": "Discord notification failed. Check bot token / channel ID in Settings.",
        })


# Error kinds surfaced to the dashboard as session status values.
ERROR_KINDS = {
    "no_api_key",      # Anthropic API key missing in Settings
    "api_error",       # Anthropic API call failed (HTTP/network)
    "turn_timeout",    # Anthropic call timed out
    "cc_failed",       # Claude Code subprocess failed
    "max_turns_reached",
    "rate_limited",    # 5 retry backoff attempts exhausted on Anthropic 429/529
    "errored",         # generic fallback
}


async def _rate_limit_discord_loop(
    session_id: str,
    session_name: str,
    doc_label: str,
    turn: int,
    cooldown_seconds: int = 30,
) -> None:
    """Send the orange rate-limit ping. At the 30s tier the cooldown is too
    short for periodic edits to be useful, so we send one notification and
    rely on the dashboard's live countdown for moment-to-moment status.
    Posts a single follow-up edit at zero if the session is still in
    rate_limited when the timer elapses (auto-retry firing)."""
    msg_id = await notify_rate_limited(
        session_name=session_name,
        session_id=session_id,
        doc_label=doc_label,
        turn=turn,
        cooldown_seconds=cooldown_seconds,
    )
    if not msg_id:
        return
    await asyncio.sleep(cooldown_seconds)
    sess = await db.get_session(session_id) or {}
    if sess.get("status") != "rate_limited":
        return  # already moved on (auto-retry succeeded / paused / stopped)
    await update_rate_limit_countdown(
        message_id=msg_id,
        session_name=session_name,
        doc_label=doc_label,
        turn=turn,
        seconds_remaining=0,
    )


async def _set_error(
    session_id: str,
    kind: str,
    message: str,
    actor: str = "SYSTEM",
    trace_id: str = "",
) -> None:
    """Save a SYSTEM message, update status, and emit a status_change event.

    The dashboard keys its error banner off `status in ERROR_KINDS` and reads
    the message text from the last SYSTEM transcript entry. 5C: when a
    trace_id is supplied, the operator-facing message is prefixed with
    `[trace=<id>]` so a user reading the dashboard can grep server logs.
    """
    if kind not in ERROR_KINDS:
        kind = "errored"
    session = await db.get_session(session_id)
    turn = (session or {}).get("current_turn", 0)
    if trace_id:
        message = f"[trace={trace_id}] {message}"
    err_msg = await db.save_message(
        session_id=session_id,
        turn=turn,
        actor=actor,
        content=message,
    )
    await _emit(session_id, {"event": "new_message", "message": err_msg})
    await db.update_session_status(session_id, kind)
    await _emit(session_id, {
        "event": "status_change",
        "status": kind,
        "detail": message[:500],
    })


def _git_head_oneline(project_dir: str) -> tuple[str, str]:
    """Return (short_hash, subject) for HEAD, or ("", "") if it can't be read."""
    try:
        out = _sp.run(
            ["git", "log", "--oneline", "-1"],
            cwd=project_dir, capture_output=True, check=True,
        ).stdout.decode(errors="replace").strip()
    except Exception:
        return "", ""
    if not out:
        return "", ""
    parts = out.split(" ", 1)
    short = parts[0]
    subject = parts[1] if len(parts) > 1 else ""
    return short, subject


def _git_clear_stale_lock(project_dir: str) -> None:
    """G1 — remove .git/index.lock if it's >60s old (almost certainly stale).
    Newer locks could be a concurrent git op; we leave those alone."""
    try:
        lock = os.path.join(project_dir, ".git", "index.lock")
        if os.path.exists(lock):
            age = _time.time() - os.path.getmtime(lock)
            if age > 60:
                os.unlink(lock)
                logger.warning("G1: removed stale git index.lock (age=%.0fs) in %s", age, project_dir)
    except OSError as e:
        logger.debug("G1 lock cleanup failed: %s", e)


def _git_fix_detached_head(project_dir: str) -> None:
    """G2 — if the repo is in detached HEAD, jump back to master/main so
    the commit lands on a real branch. Best-effort: if neither branch
    exists we leave it alone and let the commit happen on the detached
    HEAD (it'll still be reachable via reflog)."""
    try:
        status = _sp.run(
            ["git", "status", "--porcelain=2", "--branch"],
            cwd=project_dir, capture_output=True, timeout=5,
        )
        out = (status.stdout or b"").decode(errors="replace")
        # `git status --porcelain=2 --branch` reports `# branch.head (detached)`.
        if "detached" not in out.lower() and "head detached" not in out.lower():
            return
    except (_sp.SubprocessError, OSError):
        return
    for branch in ("master", "main"):
        try:
            r = _sp.run(
                ["git", "rev-parse", "--verify", branch],
                cwd=project_dir, capture_output=True, timeout=5,
            )
            if r.returncode == 0:
                _sp.run(
                    ["git", "checkout", branch],
                    cwd=project_dir, capture_output=True, timeout=10,
                )
                logger.warning("G2: detached HEAD detected — checked out %s in %s", branch, project_dir)
                return
        except (_sp.SubprocessError, OSError):
            continue


def _git_exclude_large_files(project_dir: str) -> list[str]:
    """G3 — scan staged files; any >50MB get appended to .gitignore and
    unstaged. Returns the list of paths bumped to .gitignore (for logging).
    Run AFTER `git add` and BEFORE `git commit`."""
    try:
        ls = _sp.run(
            ["git", "diff", "--cached", "--name-only"],
            cwd=project_dir, capture_output=True, timeout=10,
        )
        staged = [p for p in (ls.stdout or b"").decode(errors="replace").splitlines() if p.strip()]
    except (_sp.SubprocessError, OSError):
        return []
    too_big: list[str] = []
    for rel in staged:
        try:
            size = os.path.getsize(os.path.join(project_dir, rel))
        except OSError:
            continue
        if size > 50 * 1024 * 1024:
            too_big.append(rel)
    if not too_big:
        return []
    gi_path = os.path.join(project_dir, ".gitignore")
    try:
        existing = ""
        if os.path.exists(gi_path):
            with open(gi_path, "r", encoding="utf-8", errors="replace") as f:
                existing = f.read()
        with open(gi_path, "a", encoding="utf-8") as f:
            if existing and not existing.endswith("\n"):
                f.write("\n")
            f.write("# Auto-added by Helper Program (G3): file >50MB\n")
            for rel in too_big:
                if rel not in existing:
                    f.write(rel + "\n")
        # Unstage them so commit doesn't include the giant blob.
        _sp.run(["git", "rm", "--cached", "--"] + too_big,
                cwd=project_dir, capture_output=True, timeout=10)
        _sp.run(["git", "add", ".gitignore"],
                cwd=project_dir, capture_output=True, timeout=10)
        logger.warning("G3: added %d file(s) >50MB to .gitignore: %s", len(too_big), too_big)
    except OSError as e:
        logger.warning("G3: .gitignore update failed: %s", e)
    return too_big


# G4 — counter of commits since last `git gc --auto`. Resets to 0 every 10.
_git_commit_counter: dict[str, int] = {}


def _git_maybe_gc(project_dir: str) -> None:
    """G4 — run `git gc --auto` every 10 commits per repo. The --auto flag
    means git itself decides whether work is actually needed (cheap no-op
    when not), so we don't pay the full cost on every 10th commit."""
    try:
        n = _git_commit_counter.get(project_dir, 0) + 1
        _git_commit_counter[project_dir] = n
        if n % 10 != 0:
            return
        _sp.Popen(
            ["git", "gc", "--auto"],
            cwd=project_dir,
            stdout=_sp.DEVNULL, stderr=_sp.DEVNULL,
            start_new_session=True,
        )
        logger.info("G4: triggered git gc --auto in %s (commit #%d)", project_dir, n)
    except (_sp.SubprocessError, OSError) as e:
        logger.debug("G4 git gc failed: %s", e)


def _git_commit_doc_complete(
    project_dir: str, doc_n, doc_title: str
) -> tuple[bool, str, str]:
    """Init repo (if needed) and commit project state after a doc is verified.

    Returns (committed, message, commit_hash). committed=True only when a
    commit was actually made and we verified it via `git log -1`; "nothing
    to commit" returns (False, "no changes", ""). 3F: silent failures
    (commit returned 0 but HEAD didn't move to our message) trigger one
    retry before we give up.
    """
    if not project_dir or not os.path.isdir(project_dir):
        return False, f"project_dir not found: {project_dir!r}", ""
    msg = f"Helper Program: Doc {doc_n} complete \u2014 {doc_title}"

    def _do_commit() -> tuple[bool, str, str]:
        try:
            # G1: stale-lock cleanup before any git op.
            _git_clear_stale_lock(project_dir)
            if not os.path.isdir(os.path.join(project_dir, ".git")):
                _sp.run(["git", "init"], cwd=project_dir, check=True, capture_output=True)
                _sp.run(["git", "config", "user.email", "helper@local"], cwd=project_dir, check=True, capture_output=True)
                _sp.run(["git", "config", "user.name", "Helper Program"], cwd=project_dir, check=True, capture_output=True)
            # G2: detached-HEAD recovery before staging.
            _git_fix_detached_head(project_dir)
            _sp.run(["git", "add", "."], cwd=project_dir, check=True, capture_output=True)
            # G3: bump >50MB files to .gitignore so commit stays tractable.
            _git_exclude_large_files(project_dir)
            diff = _sp.run(["git", "diff", "--cached", "--quiet"], cwd=project_dir)
            if diff.returncode == 0:
                return False, "no changes", ""
            _sp.run(["git", "commit", "-m", msg], cwd=project_dir, check=True, capture_output=True)
        except _sp.CalledProcessError as e:
            return False, (e.stderr or b"").decode(errors="replace").strip() or str(e), ""
        except Exception as e:
            return False, f"{type(e).__name__}: {e}", ""
        # Verify the commit actually landed on HEAD before claiming success.
        short, subject = _git_head_oneline(project_dir)
        if short and subject.strip() == msg.strip():
            # G4: maybe trigger gc --auto every 10 commits.
            _git_maybe_gc(project_dir)
            return True, f"{msg} [{short}]", short
        # Silent failure: commit returned 0 but HEAD doesn't show our msg.
        return False, "commit ran but HEAD does not show the new message", ""

    committed, ret_msg, short = _do_commit()
    if committed or ret_msg == "no changes":
        return committed, ret_msg, short
    # 3F retry — try once more before giving up. Common cause: a stale
    # index lock that cleared on the second attempt.
    logger.warning(
        f"Git commit silent failure in {project_dir}: {ret_msg} — retrying once"
    )
    committed, ret_msg, short = _do_commit()
    return committed, ret_msg, short


def _git_checkpoint(project_dir: str, turn: int, session_name: str):
    """Commit the project_dir state to a helper-program checkpoint."""
    if not project_dir or not os.path.isdir(project_dir):
        return
    try:
        # G1+G2: stale-lock + detached-HEAD recovery before any git op.
        _git_clear_stale_lock(project_dir)
        if not os.path.isdir(os.path.join(project_dir, ".git")):
            _sp.run(["git", "init"], cwd=project_dir, check=True, capture_output=True)
            _sp.run(["git", "config", "user.email", "helper@local"], cwd=project_dir, check=True, capture_output=True)
            _sp.run(["git", "config", "user.name", "Helper Program"], cwd=project_dir, check=True, capture_output=True)
        _git_fix_detached_head(project_dir)
        _sp.run(["git", "add", "-A"], cwd=project_dir, check=True, capture_output=True)
        # G3: drop oversize files into .gitignore.
        _git_exclude_large_files(project_dir)
        result = _sp.run(["git", "diff", "--cached", "--quiet"], cwd=project_dir)
        if result.returncode != 0:
            _sp.run(
                ["git", "commit", "-m", f"Helper checkpoint: {session_name} turn {turn}"],
                cwd=project_dir, check=True, capture_output=True,
            )
            _git_maybe_gc(project_dir)  # G4
            logger.info(f"Git checkpoint committed at turn {turn}")
    except Exception as e:
        logger.warning(f"Git checkpoint failed: {e}")


# ── Pre-flight checks (Phase 2: 2C/2D + 2E) ──────────────────────────────
class _PreflightError(Exception):
    """Raised when a session cannot start because the project_dir is in an
    unrecoverable state (missing, not writable, etc.). Surfaced to the user
    via _set_error so they can fix it and retry."""
    pass


def _exclude_from_indexing(project_dir: str) -> None:
    """SY1+SY2: drop the project_dir out of Spotlight indexing and Time
    Machine backups. Both are best-effort and silent on failure — a build
    that runs but indexes the world is still a build that runs."""
    if not project_dir or not os.path.isdir(project_dir):
        return
    # SY1 — Spotlight: a .metadata_never_index marker stops mds from
    # indexing the tree. Touch it idempotently.
    try:
        marker = os.path.join(project_dir, ".metadata_never_index")
        if not os.path.exists(marker):
            with open(marker, "w", encoding="utf-8") as f:
                f.write("")
    except OSError as e:
        logger.debug("SY1 spotlight excl skipped (%s)", e)
    # SY2 — Time Machine: tmutil addexclusion. -p path-form so it survives
    # rename/move (vs. the default per-volume snapshot exclusion).
    try:
        _sp.run(
            ["tmutil", "addexclusion", "-p", project_dir],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception as e:
        logger.debug("SY2 tmutil excl skipped (%s)", e)


def _preflight_filesystem(session_id: str, project_dir: str) -> None:
    """2E — verify project_dir exists and we can write to it. Better to fail
    here with a clear message than mid-build when CC tries to create a file."""
    if not project_dir or not project_dir.strip():
        return  # chat-only session — no fs needed
    if project_dir == "/path/to/project":
        return  # placeholder default — let it slide
    if not os.path.isdir(project_dir):
        raise _PreflightError(
            f"Project directory does not exist: {project_dir}. "
            "Create it (or pick a different one in Settings) and click Retry."
        )
    if not os.access(project_dir, os.W_OK):
        raise _PreflightError(
            f"Project directory is not writable: {project_dir}. "
            "Fix permissions (chmod / chown) and click Retry."
        )
    # Sanity check: actually try writing a probe file. os.access can lie on
    # macOS in the presence of ACLs / restricted dirs.
    probe = os.path.join(project_dir, ".helper-program-write-probe")
    try:
        with open(probe, "w") as f:
            f.write("ok")
        os.unlink(probe)
    except OSError as e:
        raise _PreflightError(
            f"Could not write to project directory: {project_dir} ({e}). "
            "Fix permissions and click Retry."
        )


async def _preflight_git_dirty(session_id: str, project_dir: str) -> None:
    """2C/2D — warn (don't pause) if the project_dir has uncommitted changes
    when a build starts. Helper Program's git_auto_commit will checkpoint
    everything at doc-complete, but if the human has pre-existing in-flight
    edits they may get bundled into automatic commits unexpectedly."""
    if not project_dir or not os.path.isdir(project_dir):
        return
    if not os.path.isdir(os.path.join(project_dir, ".git")):
        return  # not a git repo — nothing to be dirty about
    try:
        result = _sp.run(
            ["git", "status", "--porcelain"],
            cwd=project_dir,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception as e:
        logger.warning(f"[{session_id}] git status check failed: {e}")
        return
    if result.returncode != 0:
        return
    dirty_lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
    if not dirty_lines:
        return
    sample = ", ".join(ln[3:] for ln in dirty_lines[:5])
    extra = f" (+{len(dirty_lines) - 5} more)" if len(dirty_lines) > 5 else ""
    msg = (
        f"⚠ Project directory has {len(dirty_lines)} uncommitted change(s) "
        f"at session start: {sample}{extra}. The build will proceed; "
        "Helper Program's auto-commits may bundle these with build changes. "
        "Commit or stash them now if you want a clean baseline."
    )
    logger.warning(f"[{session_id}] git-dirty preflight: {len(dirty_lines)} files")
    try:
        sysmsg = await db.save_message(
            session_id=session_id,
            turn=0,
            actor="SYSTEM",
            content=msg,
        )
        await _emit(session_id, {"event": "new_message", "message": sysmsg})
        await _emit(session_id, {
            "event": "notify_warning",
            "message": "Git: uncommitted changes in project_dir — proceeding anyway.",
        })
    except Exception as e:
        logger.warning(f"[{session_id}] git-dirty notify failed: {e}")


async def rehydrate_running_sessions():
    """Re-attach sessions that were running/waiting when the backend last exited.

    ADD 4: stagger 5s between each restart so a backlog of N sessions doesn't
    hammer the Anthropic API simultaneously and trip rate limits at boot.
    The first restart fires immediately; only subsequent restarts sleep.

    S4: any session marked "running" with no active task is by definition an
    orphan from a crash — the prior process died mid-loop. We mark it
    errored with an explanatory message in the transcript, then continue to
    the normal rehydrate path which restarts the loop. This makes the
    transcript honest: there's a clear gap-marker between the pre-crash
    activity and the post-restart resumption.
    """
    all_sessions = await db.list_sessions()
    restarted_count = 0
    for s in all_sessions:
        sid = s["session_id"]
        status = s["status"]
        if status not in ("running", "waiting"):
            continue
        if sid in _active:
            continue
        # S4: drop a SYSTEM card for orphaned running sessions before resume.
        if status == "running":
            try:
                cur_turn = int(s.get("current_turn") or 0)
                orphan_msg = await db.save_message(
                    session_id=sid,
                    turn=cur_turn,
                    actor="SYSTEM",
                    content=(
                        "\u26a0\ufe0f Session orphaned \u2014 was running when "
                        "Helper Program restarted. Resuming automatically."
                    ),
                )
                # Best-effort emit; ws may not be wired yet at startup.
                try:
                    await _emit(sid, {"event": "new_message", "message": orphan_msg})
                except Exception:
                    pass
                # G13 — Discord ping so the user knows the build picked up
                # after a restart, even if the dashboard isn't open.
                try:
                    resumed_session = await db.get_session(sid) or s
                    await _ping_human(
                        sid,
                        resumed_session,
                        actor_name="SYSTEM",
                        question=(
                            "Build resumed after restart — the backend was "
                            "interrupted mid-session and the loop has been "
                            "re-attached from the last checkpoint. No action "
                            "needed unless you see further errors."
                        ),
                    )
                except Exception as _pe:
                    logger.warning(f"G13: resume Discord ping failed: {_pe}")
                try:
                    await _emit(sid, {
                        "event": "build_resumed",
                        "session_id": sid,
                        "turn": cur_turn,
                    })
                except Exception:
                    pass
                logger.warning(f"S4/G13: detected orphaned running session {sid} — flagged + resuming")
            except Exception as e:
                logger.warning(f"S4: orphan flag failed for {sid}: {e}")

        session = await db.get_session(sid)
        if session is None:
            continue

        human_reply_event = asyncio.Event()

        info = {
            "task": None,
            "status": status,
            "pause_event": asyncio.Event(),
            "human_reply_event": human_reply_event,
            "human_reply_content": None,
            "actor_messages": {"CLAUDE_ONE": []},
            "recent_actors": [],
            "near_limit_pinged": False,
            "pending_watcher_nudge": "",
            "current_doc_turns": 0,
            "still_running_pinged": False,
            "cc_consecutive_failures": 0,
            "cc_no_progress_runs": 0,
            # Per-doc CC failure counter. Unlike cc_consecutive_failures
            # (which resets on every CC success), this accumulates every
            # CC failure within the current doc and only resets on doc
            # boundary. Used by the no-progress loop breaker to skip a
            # doc that has already burned through 3+ CC failures.
            "cc_doc_failure_attempts": 0,
            # FIX 3 — per-doc silent-hang counter. Increments when CC is
            # killed by the bridge's idle-timeout (message contains
            # "went silent"). At >=2 we force-skip the doc with a
            # manual-review Discord ping. Reset on doc boundary.
            "cc_doc_silent_hangs": 0,
            # IMP 4 — one-shot flag: after 2 silent hangs, route once to
            # Claude One for a drastically-simplified retry. Reset on doc
            # boundary so each doc gets its own simplified shot.
            "cc_simplified_attempted": False,
            # FIX 2 — one-shot flag: on the first silent hang of a complex
            # doc, retry CC once with "stub-only" prepend before counting
            # toward silent_hangs. Reset on doc boundary.
            "complex_stub_retry_used": False,
            # FIX 3 — per-doc wall-clock budget timestamp. Set on doc entry
            # (status == pending in _prepare_next_doc). For complex docs,
            # we force-[DONE] via Claude One if elapsed > 30 min.
            "doc_started_at": None,
            # FIX 3 — one-shot: has the time-budget directive already been
            # sent for this doc? Prevents re-sending every turn after the
            # threshold is crossed while Claude One wraps up.
            "time_budget_sent": False,
            # U2 — context-drift prevention. Every ~30 minutes of build
            # time we inject a CONTEXT REFRESH message into the next user
            # turn so Claude One doesn't drift off-task. None = no refresh
            # yet this session; None is re-set on each emission.
            "last_context_refresh_at": None,
            # U4 — one-shot per-turn model override from task classification.
            # Set after a [TO:CLAUDE_CODE] delegation is classified (simple
            # -> Sonnet, complex -> Opus) and applied on Claude One's next
            # turn. Cleared at application time.
            "next_one_model": None,
            # U5 — procedural memory: project-type cache + one-shot inject flag.
            "procedural_project_type": None,
            "procedural_memory_injected": False,
            "doc_file_changes_total": 0,
            "doc_git_commits": 0,  # 3E git-aware: per-doc commit counter
            # FIX 2 — consecutive self-route counter (pause at 3).
            "consecutive_self_routes": 0,
            # 4D: per-doc artifact catalogue. Reset in _prepare_next_doc on
            # each new doc; written to <project>/build_manifest_<doc>.json
            # when the doc is verified. Lists are de-duped sets of relpaths.
            "doc_manifest": {"created": set(), "modified": set(), "deleted": set(), "cc_runs": 0},
            "build_manifests": [],  # 4D: per-doc summaries surfaced in BUILD-REPORT
            # Seed from persisted DB cost so service restart / orphan
            # recovery never erases historic spend (the next per-turn
            # update_session_cost call would otherwise overwrite the
            # stored total with this session's just-resumed running sum).
            "cost_totals": {
                **_empty_cost_totals(),
                "total_cost_usd": float(session.get("total_cost_usd") or 0.0),
                "saved_by_cache_usd": float(session.get("cache_saved_usd") or 0.0),
            },
            "watchdog_task": None,
            "watchdog_last_turn": None,
            "prefetched_docs": {},  # next_doc_index -> {questions, ready, doc_text}
            "prefetch_task": None,  # latest in-flight prefetch (for cancellation)
            # Per-session model: starts as whatever the DB carries (set if a
            # prior fallback fired before the process restart) — empty string
            # means "use the configured model".
            "effective_model": (session.get("effective_model") or "") if isinstance(session, dict) else "",
            # Per-actor count of consecutive behaviour-guard interventions.
            # Reset to 0 on a clean (ALLOW) reply; escalates to human at
            # _MAX_CONSECUTIVE_INTERVENTIONS.
            "intervention_streak": {},
        }
        info["pause_event"].set()
        _active[sid] = info

        if status == "waiting":
            # Preserve waiting state — don't kick off the loop, just register.
            # Re-arm the 2h waiting reminder so the operator gets pinged even
            # if the previous reminder task died with the prior process.
            logger.info(f"Rehydrated session {sid} (status: {status}) — waiting for human")
            _start_waiting_reminder(sid)
            _start_still_alive(sid)
        else:
            # ADD 4: stagger 5s between each running-session restart so a
            # backlog at boot doesn't fan out into a thundering herd of
            # Anthropic requests. First restart fires immediately.
            if restarted_count > 0:
                await asyncio.sleep(5)
            # Running — restart the loop from where transcript left off
            task = asyncio.create_task(_session_loop(sid, None))
            info["task"] = task
            watchdog = asyncio.create_task(_stuck_session_watchdog(sid))
            info["watchdog_task"] = watchdog
            _start_still_alive(sid)
            restarted_count += 1
            logger.info(f"Rehydrated session {sid} (status: {status}) — loop restarted")

    # After rehydration, if anything is live we need caffeinate.
    if _any_running_sessions():
        if caffeinate_manager.start_caffeinate():
            await _emit_caffeinate_state()


def get_active_session(session_id: str) -> dict | None:
    return _active.get(session_id)


def list_active_sessions() -> dict[str, str]:
    return {sid: info["status"] for sid, info in _active.items()}


async def _waiting_reminder_loop(session_id: str, interval_seconds: int = 7200):
    """ADD 3 — Discord reminder while a session sits in 'waiting'.

    Started when the session flips to waiting (any reason: setup, [TO:HUMAN],
    verification_failed, doc-skip pause). Sleeps `interval_seconds` (default
    2h) and pings Discord as long as the DB still says waiting. Cancelled
    by `submit_human_reply` when the human replies, by stop_session when
    the session ends, and is a no-op if the session is no longer in _active.
    """
    try:
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                sess = await db.get_session(session_id) or {}
            except Exception:
                return
            if sess.get("status") != "waiting":
                return
            try:
                docs_state = sess.get("docs_state") or {}
                docs = docs_state.get("docs") or []
                idx = docs_state.get("current_index", 0)
                label = ""
                if 0 <= idx < len(docs):
                    d = docs[idx]
                    label = f"Doc #{d.get('order', '?')} ({d.get('filename', '')})"
                await notify_human_needed(
                    session_name=sess.get("name") or "(unnamed)",
                    session_id=session_id,
                    question=(
                        f"\u23f3 Reminder: {label or 'a session'} has been "
                        f"waiting for your input for "
                        f"{interval_seconds // 3600}h. Open the dashboard "
                        f"to unblock it."
                    ),
                    progress=_progress_context(sess),
                )
            except Exception as e:
                logger.warning(f"[{session_id}] waiting reminder ping failed: {e}")
    except asyncio.CancelledError:
        return


def _start_waiting_reminder(session_id: str) -> None:
    """Spawn (or replace) the per-session 2h waiting reminder task."""
    info = _active.get(session_id)
    if info is None:
        return
    prev = info.get("waiting_reminder_task")
    if prev is not None and not prev.done():
        prev.cancel()
    info["waiting_reminder_task"] = asyncio.create_task(
        _waiting_reminder_loop(session_id), name=f"waiting_reminder_{session_id}"
    )


def _cancel_waiting_reminder(session_id: str) -> None:
    """Stop the waiting reminder once the human replies or the session moves on."""
    info = _active.get(session_id)
    if info is None:
        return
    task = info.get("waiting_reminder_task")
    if task is not None and not task.done():
        task.cancel()
    info["waiting_reminder_task"] = None


async def _still_alive_loop(session_id: str, interval_seconds: int = 6 * 3600):
    """ADD 6 — Periodic 'still alive' Discord ping for long-running sessions.

    Runs in the background while the session is active. Pings Discord every
    `interval_seconds` (default 6h) with the current turn / doc / cost so
    the operator knows the build is still making progress without having
    to open the dashboard. Cancelled by stop_session via _active cleanup.
    """
    try:
        while True:
            await asyncio.sleep(interval_seconds)
            info = _active.get(session_id)
            if info is None:
                return
            try:
                sess = await db.get_session(session_id) or {}
            except Exception:
                continue
            status = sess.get("status") or ""
            if status not in {"running", "waiting"}:
                # paused / errored / done — nothing useful to report.
                continue
            try:
                totals = info.get("cost_totals") or {}
                cost = float(totals.get("total_cost_usd") or 0.0)
                ds = sess.get("docs_state") or {}
                docs = ds.get("docs") or []
                idx = int(ds.get("current_index") or 0)
                doc_label = ""
                if 0 <= idx < len(docs):
                    d = docs[idx]
                    doc_label = f"Doc {idx + 1}/{len(docs)} ({d.get('filename', '')})"
                summary = (
                    f"\u2764\ufe0f Still building: {doc_label or 'in progress'}, "
                    f"turn {sess.get('current_turn', 0)}, "
                    f"${cost:.2f} spent so far. Status: {status}."
                )
                await send_progress_update(
                    session_name=sess.get("name") or "(unnamed)",
                    session_id=session_id,
                    turn=int(sess.get("current_turn") or 0),
                    max_turns=int(sess.get("max_turns") or DEFAULT_MAX_TURNS),
                    current_actor="HELPER",
                    last_action_summary=summary,
                )
            except Exception as e:
                logger.warning(f"[{session_id}] still-alive ping failed: {e}")
    except asyncio.CancelledError:
        return


def _start_still_alive(session_id: str) -> None:
    """Spawn the per-session 6h still-alive ping. Idempotent."""
    info = _active.get(session_id)
    if info is None:
        return
    existing = info.get("still_alive_task")
    if existing is not None and not existing.done():
        return
    info["still_alive_task"] = asyncio.create_task(
        _still_alive_loop(session_id), name=f"still_alive_{session_id}"
    )


# ── G10 — Opus auto-upgrade with cost caps ──
_OPUS_UPGRADE_MODEL = "claude-opus-4-7"
_OPUS_MAX_UPGRADES_PER_SESSION = 3
_OPUS_SAFETY_MARGIN_USD = 6.0  # never upgrade if within $6 of cap
_OPUS_COST_UTILIZATION_CEILING = 0.80  # must be under 80% of session cap

# FIX 9 — serialize Opus upgrades across ALL concurrent sessions. A single
# module-level lock means only one Opus-CC call runs at a time; subsequent
# upgrades queue. Prevents the cost spike where multiple complex docs all
# decide "time for Opus" simultaneously and the per-hour spend explodes.
# Initialized lazily because it MUST be bound to the running event loop.
_opus_upgrade_lock: asyncio.Lock | None = None


def _get_opus_upgrade_lock() -> asyncio.Lock:
    """Return the module-level Opus upgrade serialization lock, creating it
    on first use (safe because every caller is already inside the running
    asyncio loop)."""
    global _opus_upgrade_lock
    if _opus_upgrade_lock is None:
        _opus_upgrade_lock = asyncio.Lock()
    return _opus_upgrade_lock


def _opus_upgrade_decision(info: dict) -> dict:
    """Return {"upgrade": bool, "model": str|None, "reason": str}.

    Triggers when the current doc has failed >=2 times AND session cost
    utilization is under 80% of the per-session cap AND we have at least
    $6 of headroom AND we haven't already upgraded 3 times this session.

    Never raises. ``info`` is mutated (``opus_upgrade_count`` advanced)
    only when the caller subsequently uses the model — the caller is
    responsible for calling ``_opus_record_upgrade`` to commit the count.
    """
    failures = int(info.get("cc_doc_failure_attempts") or 0)
    if failures < 2:
        return {"upgrade": False, "model": None, "reason": f"failures={failures} < 2"}

    count = int(info.get("opus_upgrade_count") or 0)
    if count >= _OPUS_MAX_UPGRADES_PER_SESSION:
        return {
            "upgrade": False, "model": None,
            "reason": f"already upgraded {count}/{_OPUS_MAX_UPGRADES_PER_SESSION}",
        }

    try:
        adv = _config.get_advanced() or {}
        per_cap = float(adv.get("per_session_cost_cap_usd") or 0)
    except Exception:
        per_cap = 0.0
    if per_cap <= 0:
        return {"upgrade": False, "model": None, "reason": "no per_session_cost_cap_usd set"}

    totals = info.get("cost_totals") or {}
    session_cost = float(totals.get("total_cost_usd") or 0.0)
    utilization = session_cost / per_cap if per_cap else 1.0
    if utilization >= _OPUS_COST_UTILIZATION_CEILING:
        return {
            "upgrade": False, "model": None,
            "reason": f"util {utilization:.0%} >= {_OPUS_COST_UTILIZATION_CEILING:.0%}",
        }
    headroom = per_cap - session_cost
    if headroom <= _OPUS_SAFETY_MARGIN_USD:
        return {
            "upgrade": False, "model": None,
            "reason": f"headroom ${headroom:.2f} <= safety ${_OPUS_SAFETY_MARGIN_USD:.2f}",
        }

    return {
        "upgrade": True,
        "model": _OPUS_UPGRADE_MODEL,
        "reason": (
            f"failures={failures} count={count}/{_OPUS_MAX_UPGRADES_PER_SESSION} "
            f"util={utilization:.0%} headroom=${headroom:.2f}"
        ),
    }


def _opus_record_upgrade(info: dict, session_id: str, filename: str, reason: str) -> None:
    """Commit a G10 Opus upgrade — increment counter and append to trail."""
    info["opus_upgrade_count"] = int(info.get("opus_upgrade_count") or 0) + 1
    trail = info.get("opus_upgrade_trail")
    if not isinstance(trail, list):
        trail = []
    trail.append({
        "filename": filename,
        "reason": reason,
        "model": _OPUS_UPGRADE_MODEL,
        "at": _time.time(),
    })
    info["opus_upgrade_trail"] = trail
    logger.warning(
        f"[{session_id}] G10: Opus upgrade #{info['opus_upgrade_count']} "
        f"for '{filename}' — {reason}"
    )


async def _check_cost_caps(session_id: str, info: dict) -> bool:
    """ADD 5 — pause the session if per-session or daily cost caps trip.

    Returns True if the cap was hit and the session was paused. Caller
    should `return` from the loop afterward (the session is paused via DB
    + status, identical flow to a human-pause).

    Caps come from advanced settings:
      - per_session_cost_cap_usd (default 30)
      - daily_cost_cap_usd       (default 100)

    Either cap can be set to 0 to disable. Pauses, pings Discord, persists a
    SYSTEM transcript card. Operator can resume manually via the dashboard.
    """
    try:
        adv = _config.get_advanced() or {}
        per_cap = float(adv.get("per_session_cost_cap_usd") or 0)
        daily_cap = float(adv.get("daily_cost_cap_usd") or 0)
    except Exception:
        return False
    if per_cap <= 0 and daily_cap <= 0:
        return False

    totals = info.get("cost_totals") or {}
    session_cost = float(totals.get("total_cost_usd") or 0.0)
    today_cost = 0.0
    if daily_cap > 0:
        try:
            today_cost = float(await db.get_today_total_cost())
        except Exception as e:
            logger.warning(f"[{session_id}] daily cost lookup failed: {e}")
            today_cost = 0.0

    hit_session = per_cap > 0 and session_cost >= per_cap
    hit_daily = daily_cap > 0 and today_cost >= daily_cap
    if not (hit_session or hit_daily):
        return False

    if hit_session:
        reason = (
            f"Per-session cost cap reached: "
            f"${session_cost:.2f} \u2265 ${per_cap:.2f}"
        )
    else:
        reason = (
            f"Daily cost cap reached across all sessions: "
            f"${today_cost:.2f} \u2265 ${daily_cap:.2f}"
        )

    logger.warning(f"[{session_id}] cost cap hit — pausing. {reason}")
    try:
        sess = await db.get_session(session_id) or {}
        sys_msg = await db.save_message(
            session_id=session_id,
            turn=int(sess.get("current_turn") or 0),
            actor="SYSTEM",
            content=f"\u26d4 Build paused — {reason}. Resume from the dashboard once you've reviewed.",
        )
        await _emit(session_id, {"event": "new_message", "message": sys_msg})
        await db.update_session_status(session_id, "paused")
        await _emit(session_id, {"event": "status_change", "status": "paused", "detail": reason})
        try:
            await notify_human_needed(
                session_name=sess.get("name") or "(unnamed)",
                session_id=session_id,
                question=f"\u26d4 Cost cap hit — session paused. {reason}",
                progress=_progress_context(sess),
            )
        except Exception as e:
            logger.warning(f"[{session_id}] cost-cap Discord ping failed: {e}")
    except Exception as e:
        logger.error(f"[{session_id}] cost-cap pause path failed: {e}")
    info["pause_event"].clear()
    return True


async def _stuck_session_watchdog(session_id: str):
    """Per-session watchdog.

    Polls every STUCK_WATCHDOG_POLL_SECONDS and tracks how long the session
    has been frozen on the same turn while status=running. Two actions:
      * After STUCK_AUTO_PAUSE_SECONDS — auto-pause the session and emit
        a status_change so the dashboard's RESUME button surfaces. A
        SYSTEM card explains why so the operator isn't surprised.
      * After STUCK_WATCHDOG_INTERVAL_SECONDS — Discord nudge (and again
        every interval thereafter while still stuck).
    Cancelled when the session ends.
    """
    try:
        while True:
            await asyncio.sleep(STUCK_WATCHDOG_POLL_SECONDS)
            info = _active.get(session_id)
            if info is None:
                return
            session = await db.get_session(session_id)
            if not session or session.get("status") not in ("running", "waiting", "cc_failed"):
                # Status changed to something we don't watch (paused/completed/
                # errored) — reset stuck tracking so the next stuck spell is
                # timed from scratch.
                info["watchdog_last_turn"] = None
                info["watchdog_stuck_since"] = None
                info["watchdog_auto_paused"] = False
                info["watchdog_last_ping_at"] = None
                info["watchdog_waiting_since"] = None
                info["watchdog_decomp_injected_turn"] = None
                continue
            current = session.get("current_turn", 0)
            now = _time.monotonic()
            # FIX 6 — waiting_since timestamp. Recorded on first tick we see
            # the session in "waiting"; cleared whenever status leaves
            # "waiting" (human replied, CC picked up again, etc.). The
            # auto-pause branch below uses this to emit a waiting-specific
            # reason/ping so the operator can tell "no human reply" apart
            # from "CC is spinning".
            status_now = session.get("status")
            if status_now == "waiting":
                if info.get("watchdog_waiting_since") is None:
                    info["watchdog_waiting_since"] = now
            else:
                info["watchdog_waiting_since"] = None
            last_seen = info.get("watchdog_last_turn")
            if last_seen is None or current != last_seen:
                info["watchdog_last_turn"] = current
                info["watchdog_stuck_since"] = now
                info["watchdog_auto_paused"] = False
                info["watchdog_last_ping_at"] = None
                info["watchdog_decomp_injected_turn"] = None
                continue

            stuck_since = info.get("watchdog_stuck_since")
            if stuck_since is None:
                info["watchdog_stuck_since"] = now
                continue
            stuck_for = now - stuck_since

            # FIX 4 — complex-doc early-decomposition nudge. When the
            # current doc is flagged complex and the session has been
            # frozen for >= 5 minutes (half the generic auto-pause
            # window), inject a decomposition hint immediately into the
            # next user message instead of waiting 10 minutes for the
            # auto-pause. One-shot per stuck-spell: keyed on the turn
            # number so we don't spam the same hint on every poll.
            try:
                docs_state_now = session.get("docs_state") or {}
                docs_now = docs_state_now.get("docs") or []
                idx_now = docs_state_now.get("current_index", 0)
                doc_now = docs_now[idx_now] if 0 <= idx_now < len(docs_now) else {}
                complex_now = _is_complex_doc_filename(doc_now.get("filename", ""))
            except Exception:
                complex_now = False
            if (
                complex_now
                and stuck_for >= STUCK_COMPLEX_DECOMP_SECONDS
                and info.get("watchdog_decomp_injected_turn") != current
            ):
                info["watchdog_decomp_injected_turn"] = current
                minutes_c = int(stuck_for / 60)
                logger.warning(
                    f"[{session_id}] FIX 4: complex doc frozen for "
                    f"{minutes_c} min on turn {current} — injecting "
                    f"decomposition hint via pending_watcher_nudge"
                )
                info["pending_watcher_nudge"] = (
                    "Session has been frozen on this task for "
                    f"{minutes_c} minutes. Break the task into smaller "
                    "subtasks — no single task should take more than "
                    "2 minutes. Delegate one small piece at a time."
                )
                info["cc_needs_decomposition"] = True
                try:
                    nudge_msg = await db.save_message(
                        session_id=session_id,
                        turn=current,
                        actor="SYSTEM",
                        content=(
                            f"⚠ Complex doc frozen {minutes_c} min — "
                            f"auto-injecting decomposition hint."
                        ),
                    )
                    await _emit(session_id, {
                        "event": "new_message", "message": nudge_msg,
                    })
                except Exception as e:
                    logger.warning(
                        f"[{session_id}] FIX 4 decomp-inject card failed: {e}"
                    )

            # Auto-pause path — fires once per stuck spell.
            if (
                stuck_for >= STUCK_AUTO_PAUSE_SECONDS
                and not info.get("watchdog_auto_paused")
            ):
                minutes = int(stuck_for / 60)
                # FIX 6 — distinguish "waiting with no human reply" from the
                # generic no-progress freeze. If the session has been parked
                # on "waiting" for the full stuck window, the operator never
                # answered a [TO:HUMAN] prompt — phrase the card and ping
                # accordingly so they can spot it vs. a CC spin.
                waiting_since = info.get("watchdog_waiting_since")
                waiting_stale = (
                    status_now == "waiting"
                    and waiting_since is not None
                    and (now - waiting_since) >= STUCK_AUTO_PAUSE_SECONDS
                )
                logger.warning(
                    f"[{session_id}] watchdog auto-pausing — frozen on "
                    f"turn {current} for {minutes} minutes"
                    + (" (waiting for human reply)" if waiting_stale else "")
                )
                try:
                    if waiting_stale:
                        pause_text = (
                            f"⏸ Build auto-paused: no human reply for "
                            f"{minutes} minutes while waiting on turn {current}. "
                            "Click RESUME on the dashboard once you're ready "
                            "to continue."
                        )
                    else:
                        pause_text = (
                            f"⏸ Build auto-paused: no progress on turn {current} "
                            f"for {minutes} minutes. Click RESUME on the dashboard "
                            "to restart from the current document."
                        )
                    pause_msg = await db.save_message(
                        session_id=session_id,
                        turn=current,
                        actor="SYSTEM",
                        content=pause_text,
                    )
                    await _emit(session_id, {
                        "event": "new_message", "message": pause_msg,
                    })
                    await db.update_session_status(session_id, "paused")
                    await _emit(session_id, {
                        "event": "status_change",
                        "status": "paused",
                        "reason": (
                            "auto_pause_waiting_stale" if waiting_stale
                            else "auto_pause_no_progress"
                        ),
                        "stuck_minutes": minutes,
                    })
                    # Park the in-loop pause_event so the running loop
                    # actually blocks on its next pause-check, instead of
                    # racing past the status update.
                    pe = info.get("pause_event")
                    if pe is not None:
                        pe.clear()
                    info["watchdog_auto_paused"] = True
                    # Discord ping so the operator knows.
                    try:
                        await notify_human_needed(
                            session_name=session.get("name", ""),
                            session_id=session_id,
                            question=pause_text,
                            progress=_progress_context(session),
                        )
                    except Exception as e:
                        logger.warning(
                            f"[{session_id}] auto-pause Discord ping failed: {e}"
                        )
                except Exception as e:
                    logger.error(
                        f"[{session_id}] watchdog auto-pause failed: {e}"
                    )

            # Discord nudge path — every STUCK_WATCHDOG_INTERVAL_SECONDS.
            last_ping = info.get("watchdog_last_ping_at")
            should_ping = (
                stuck_for >= STUCK_WATCHDOG_INTERVAL_SECONDS
                and (last_ping is None or now - last_ping >= STUCK_WATCHDOG_INTERVAL_SECONDS)
            )
            if should_ping:
                minutes = int(stuck_for / 60)
                try:
                    await notify_human_needed(
                        session_name=session.get("name", ""),
                        session_id=session_id,
                        question=(
                            f"Session hasn't advanced a turn in {minutes} minutes "
                            f"(stuck on turn {current}). Open the dashboard to check."
                        ),
                        progress=_progress_context(session),
                    )
                    info["watchdog_last_ping_at"] = now
                except Exception as e:
                    logger.warning("Stuck-session ping failed: %s", e)
    except asyncio.CancelledError:
        return
    except Exception as e:
        logger.warning(f"[{session_id}] watchdog error: {e}")


async def start_session(session_id: str, opening_prompt: str | None = None) -> dict:
    """Start a session's conversation loop."""
    session = await db.get_session(session_id)
    if session is None:
        raise ValueError(f"Session {session_id} not found")

    # FIX 6 — duplicate session task guard. A prior start that got stuck in
    # an unclean exit can leave a zombie entry in _active. Rather than
    # raising (which strands the session forever until a service restart),
    # cancel the stale task cleanly and await its finalization before
    # proceeding. This makes start_session idempotent-ish: calling it twice
    # produces exactly one running loop.
    if session_id in _active:
        existing = _active[session_id]
        existing_task = existing.get("task") if isinstance(existing, dict) else None
        if existing_task is not None and not existing_task.done():
            logger.warning(
                f"[{session_id}] FIX 6: start_session called but task already "
                f"active — cancelling previous task before restarting"
            )
            existing_task.cancel()
            try:
                await asyncio.wait_for(existing_task, timeout=10)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
            except Exception as e:
                logger.warning(
                    f"[{session_id}] FIX 6: previous task awaited with error: {e}"
                )
        _active.pop(session_id, None)

    # Refuse to start if no API key configured.
    cfg = _config.get_config() or {}
    if not (cfg.get("anthropic") or {}).get("api_key"):
        raise ValueError(
            "API key required — go to Settings and add your Anthropic API key."
        )

    # S1: project_dir conflict detection. Two sessions writing into the same
    # tree at once will race each other (file mtime diffs go nondeterministic,
    # git operations interleave, CC sees half-finished writes from the other).
    # Block the second starter so the operator stops the first one explicitly.
    proj = (session.get("project_dir") or "").strip()
    if proj:
        normalized = os.path.normpath(proj)
        for other_sid, other_info in _active.items():
            if other_sid == session_id:
                continue
            try:
                other = await db.get_session(other_sid)
                other_proj = os.path.normpath((other or {}).get("project_dir") or "")
            except Exception:
                continue
            if other_proj and other_proj == normalized:
                raise ValueError(
                    f"Another session ({(other or {}).get('name') or other_sid}) is "
                    f"already using this project folder ({proj}). Stop it first."
                )

    human_reply_event = asyncio.Event()

    _active[session_id] = {
        "task": None,
        "status": "running",
        "pause_event": asyncio.Event(),
        "human_reply_event": human_reply_event,
        "human_reply_content": None,
        "actor_messages": {"CLAUDE_ONE": []},
        "recent_actors": [],
        "near_limit_pinged": False,
        "pending_watcher_nudge": "",
        "current_doc_turns": 0,
        "still_running_pinged": False,
        "cc_consecutive_failures": 0,
        "cc_no_progress_runs": 0,
        # Per-doc CC failure counter — see start_session for details.
        "cc_doc_failure_attempts": 0,
        # FIX 3 — per-doc silent-hang counter (see start_session above).
        "cc_doc_silent_hangs": 0,
        # IMP 4 — simplified-retry one-shot flag (see start_session above).
        "cc_simplified_attempted": False,
        # FIX 2 — complex-doc stub-retry one-shot flag (see start_session).
        "complex_stub_retry_used": False,
        # FIX 3 — per-doc wall-clock budget timestamp (see start_session).
        "doc_started_at": None,
        # FIX 3 — one-shot flag (see start_session above).
        "time_budget_sent": False,
        # U2 — context-drift refresh timestamp (see start_session above).
        "last_context_refresh_at": None,
        # U4 — one-shot per-turn model override (see start_session above).
        "next_one_model": None,
        # U5 — procedural memory (see start_session above).
        "procedural_project_type": None,
        "procedural_memory_injected": False,
        "doc_file_changes_total": 0,
        "doc_git_commits": 0,  # 3E git-aware: per-doc commit counter
        # FIX 2 — consecutive self-route counter (pause at 3).
        "consecutive_self_routes": 0,
        # 4D: per-doc artifact catalogue (see start_session for details).
        "doc_manifest": {"created": set(), "modified": set(), "deleted": set(), "cc_runs": 0},
        "build_manifests": [],
        # Seed running cost from the DB so resume/restart never zeros out
        # historic spend. The dashboard reads `totals` from token_usage and
        # we persist `totals` back to DB after each turn — if we started at
        # 0 the next persist would overwrite the historic $13.04 with $0.05.
        "cost_totals": {
            **_empty_cost_totals(),
            "total_cost_usd": float(session.get("total_cost_usd") or 0.0),
            "saved_by_cache_usd": float(session.get("cache_saved_usd") or 0.0),
        },
        "watchdog_task": None,
        "watchdog_last_turn": None,
        "started_at": _time.time(),
        "prefetched_docs": {},  # next_doc_index -> {questions, ready, doc_text}
        "prefetch_task": None,  # latest in-flight prefetch (for cancellation)
        # Per-session model: blank means "follow the configured model".
        # Gets set to claude-sonnet-4-6 if an Opus->Sonnet fallback fires.
        "effective_model": session.get("effective_model") or "",
        # Per-actor count of consecutive behaviour-guard interventions.
        # Reset to 0 on a clean (ALLOW) reply; escalates to human at
        # _MAX_CONSECUTIVE_INTERVENTIONS.
        "intervention_streak": {},
        # OPT 1 — prompt-cache keepalive task (4-min pings that refresh the
        # 5-min cache TTL). Created below; cancelled in stop_session and in
        # the _session_loop finally block.
        "cache_keepalive": None,
    }
    _active[session_id]["pause_event"].set()  # Not paused

    # OPT 1 — spin up the prompt-cache keepalive. The first real turn will
    # populate the system prompt via update_system_prompt(); until then the
    # keepalive's _run() skips pinging (empty-prompt guard).
    try:
        _ka_cfg = _config.get_config() or {}
        _ka_key = (_ka_cfg.get("anthropic") or {}).get("api_key", "") or ""
        _ka_model = (
            (_active[session_id].get("effective_model") or "")
            or ((_ka_cfg.get("anthropic") or {}).get("model") or "")
        )
        if False and _ka_key:
            keepalive = llm_client.CacheKeepalive(
                api_key=_ka_key,
                system_prompt="",  # populated on first send_message
                model=_ka_model or None,
                session_id=session_id,
            )
            keepalive.start()
            _active[session_id]["cache_keepalive"] = keepalive
    except Exception as e:
        logger.warning(f"[{session_id}] cache keepalive init failed (non-fatal): {e}")

    # Prevent the Mac from sleeping while any session is running.
    if caffeinate_manager.start_caffeinate():
        await _emit_caffeinate_state()

    # Auto-open VS Code on the project directory
    project_dir = session.get("project_dir")
    if project_dir and project_dir.strip() and project_dir != "/path/to/project":
        code_bin = shutil.which("code")
        if code_bin:
            try:
                subprocess.Popen(
                    [code_bin, project_dir],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                logger.info(f"Opened VS Code on {project_dir}")
            except Exception as e:
                logger.warning(f"Could not open VS Code: {e}")
        else:
            logger.info("`code` command not found in PATH — skipping VS Code auto-open")

    # Pre-flight: file-permission + git-dirty checks. Both run in
    # best-effort mode — permission failure aborts (we'd just fail mid-build
    # anyway), dirty-git is warn-only (per user direction: notify, don't pause).
    try:
        _preflight_filesystem(session_id, project_dir)
    except _PreflightError as e:
        await _set_error(session_id, "preflight_failed", str(e))
        _active.pop(session_id, None)
        return await db.get_session(session_id)
    try:
        await _preflight_git_dirty(session_id, project_dir)
    except Exception as e:
        logger.warning(f"[{session_id}] git-dirty preflight failed (non-fatal): {e}")
    # SY1+SY2: drop the project tree out of Spotlight + Time Machine before
    # the build starts hammering it with file writes.
    try:
        _exclude_from_indexing(project_dir or "")
    except Exception as e:
        logger.debug(f"[{session_id}] indexing excl skipped (non-fatal): {e}")

    task = asyncio.create_task(_session_loop(session_id, opening_prompt))
    _active[session_id]["task"] = task

    # Stuck-session watchdog (notification-only; doesn't cancel the loop).
    watchdog = asyncio.create_task(_stuck_session_watchdog(session_id))
    _active[session_id]["watchdog_task"] = watchdog

    # ADD 6: 6h still-alive Discord ping while the loop is up.
    _start_still_alive(session_id)

    await db.update_session_status(session_id, "running")
    return await db.get_session(session_id)


async def pause_session(session_id: str) -> dict:
    info = _active.get(session_id)
    if info is None:
        raise ValueError(f"Session {session_id} is not active")
    info["pause_event"].clear()
    info["status"] = "paused"
    await db.update_session_status(session_id, "paused")
    await _emit(session_id, {"event": "status_change", "status": "paused"})
    return await db.get_session(session_id)


async def resume_session(session_id: str) -> dict:
    """Resume a paused session, or restart one that has errored out.

    Two paths:
    - Active session (paused/waiting in-loop) → flip its pause_event so the
      existing loop continues from where it stopped.
    - Inactive session in an error-ish state (cc_failed, errored, paused,
      stuck, rate_limited, …) → re-enter start_session, which picks up
      from the persisted current_index. Mirrors retry_session's behavior
      so the dashboard's RESUME button works on frozen sessions instead
      of throwing 400.

    Pre-check: if the current doc has been wedged in ``running``/``building``
    for >10min (or the loop is no longer active), force-skip it before
    restarting so the operator's one click always unsticks AND continues.
    """
    # Stuck-doc pre-check — runs before both paths.
    try:
        _sess_check = await db.get_session(session_id)
        _info_check = _active.get(session_id)
        if _is_current_doc_stuck(_sess_check, _info_check, threshold_seconds=600):
            skipped = await _force_skip_current_doc(session_id, reason="resume_stuck_check")
            if skipped:
                logger.warning(
                    f"[{session_id}] resume_session: auto-skipped stuck doc "
                    f"'{skipped.get('skipped_name')}' before resuming"
                )
                # If the loop is wedged in _active, drop it so the restart
                # path below rebuilds a fresh loop on the new current_index.
                if _info_check is not None:
                    try:
                        t = _info_check.get("task")
                        if t and not t.done():
                            t.cancel()
                    except Exception:
                        pass
                    _active.pop(session_id, None)
    except Exception as e:
        logger.warning(f"[{session_id}] resume pre-stuck-check failed: {e}")

    info = _active.get(session_id)
    if info is not None:
        info["pause_event"].set()
        info["status"] = "running"
        await db.update_session_status(session_id, "running")
        await _emit(session_id, {"event": "status_change", "status": "running"})
        return await db.get_session(session_id)

    # Not in _active — the loop has exited. Only restart if the session
    # is in a state where restart is meaningful (not completed/stopped).
    session = await db.get_session(session_id)
    if session is None:
        raise ValueError(f"Session {session_id} not found")
    status = session.get("status") or ""
    # "created" is a valid resumable state — the session exists but has
    # never entered its build loop. Treat resume as "start for the first
    # time" so child sessions spawned by the improvements/build endpoint
    # (and anything else that creates without starting) can be launched
    # via the same RESUME button used for paused/errored sessions.
    restartable = ERROR_KINDS | {"paused", "stuck", "waiting", "running", "created"}
    if status not in restartable:
        raise ValueError(
            f"Session {session_id} cannot be resumed (status={status})"
        )
    logger.info(
        f"[{session_id}] resume_session restarting inactive session "
        f"(status={status}) via start_session"
    )
    await db.update_session_status(session_id, "running")
    return await start_session(session_id, opening_prompt=None)


async def retry_session(session_id: str) -> dict:
    """Restart a session that is in an error state.

    Clears the error status and re-enters start_session, which picks up state
    from the DB (transcript, current_turn). Used by the dashboard's Retry button.
    """
    session = await db.get_session(session_id)
    if session is None:
        raise ValueError(f"Session {session_id} not found")
    if session_id in _active:
        raise ValueError(f"Session {session_id} is already active")
    if session["status"] not in ERROR_KINDS:
        raise ValueError(f"Session {session_id} is not in an error state (status={session['status']})")
    await db.update_session_status(session_id, "running")
    return await start_session(session_id, opening_prompt=None)


async def stop_session(session_id: str) -> dict:
    info = _active.pop(session_id, None)
    if info is not None:
        # OPT 1 — stop prompt-cache keepalive before anything else so its
        # next tick never fires after the session is considered stopped.
        ka = info.get("cache_keepalive")
        if ka is not None:
            try:
                await ka.stop()
            except Exception as e:
                logger.debug(f"[{session_id}] keepalive stop error (non-fatal): {e}")
        # Cancel optional reminder/keepalive tasks first — they can outlive
        # the loop otherwise and keep firing into Discord after stop.
        for k in ("waiting_reminder_task", "still_alive_task"):
            t = info.get(k)
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        if info.get("watchdog_task"):
            info["watchdog_task"].cancel()
            try:
                await info["watchdog_task"]
            except asyncio.CancelledError:
                pass
        if info.get("prefetch_task") and not info["prefetch_task"].done():
            info["prefetch_task"].cancel()
            try:
                await info["prefetch_task"]
            except asyncio.CancelledError:
                pass
        if info["task"]:
            info["task"].cancel()
            try:
                await info["task"]
            except asyncio.CancelledError:
                pass
    await db.update_session_status(session_id, "stopped")
    await _emit(session_id, {"event": "status_change", "status": "stopped"})

    # Drop a RESUME.md into the project so the operator can pick the
    # build back up later (in this tool, in a fresh chat, or anywhere).
    try:
        sess = await db.get_session(session_id)
        if sess:
            path, ok = write_resume_doc(sess)
            if ok:
                await _emit(session_id, {
                    "event": "resume_doc_written",
                    "path": path,
                    "trigger": "stop",
                })
    except Exception as e:
        logger.warning(f"[{session_id}] stop-time resume doc failed: {e}")

    # Release the Mac sleep lock if no sessions are still running.
    if not _any_running_sessions():
        if caffeinate_manager.stop_caffeinate():
            await _emit_caffeinate_state()
    return await db.get_session(session_id)


async def submit_human_reply(session_id: str, content: str) -> dict:
    """Submit a human reply to unblock a waiting session."""
    info = _active.get(session_id)
    if info is None:
        raise ValueError(f"Session {session_id} is not active")

    # Save message to DB
    session = await db.get_session(session_id)
    msg = await db.save_message(
        session_id=session_id,
        turn=session["current_turn"],
        actor="HUMAN",
        content=content,
    )
    await _emit(session_id, {"event": "new_message", "message": msg})

    # Unblock the loop
    info["human_reply_content"] = content
    info["human_reply_event"].set()
    _cancel_waiting_reminder(session_id)

    return msg


async def run_watcher_check_now(session_id: str) -> dict | None:
    """Trigger a watcher check immediately for the given session."""
    from helper_program.watcher import check_session
    session_data = await db.get_session(session_id)
    if not session_data:
        raise ValueError(f"Session {session_id} not found")
    transcript = session_data.get("transcript", [])
    original_plan = transcript[0].get("content", "") if transcript else ""
    project_files = []
    project_dir = session_data.get("project_dir")
    if project_dir and os.path.isdir(project_dir):
        try:
            for root, dirs, files in os.walk(project_dir):
                dirs[:] = [d for d in dirs if not d.startswith('.')]
                for f in files:
                    rel = os.path.relpath(os.path.join(root, f), project_dir)
                    project_files.append(rel)
                    if len(project_files) >= 50:
                        break
                if len(project_files) >= 50:
                    break
        except Exception:
            pass
    current_turn = session_data.get("current_turn", 0)
    max_turns = session_data.get("max_turns", DEFAULT_MAX_TURNS)
    verdict = await check_session(
        original_plan=original_plan,
        recent_transcript=transcript,
        project_files=project_files,
        turn=current_turn,
        max_turns=max_turns,
    )
    if verdict:
        try:
            watcher_entry = await db.save_watcher_check(
                session_id=session_id,
                turn=current_turn,
                verdict=verdict.get("verdict", "unknown"),
                score=verdict.get("score", 0),
                reasoning=verdict.get("reasoning", ""),
                action=verdict.get("action", "continue"),
                nudge_message=verdict.get("nudge_message", ""),
                human_alert=verdict.get("human_alert", ""),
            )
            await _emit(session_id, {"event": "watcher_check", "entry": watcher_entry})
        except Exception as e:
            logger.warning(f"Failed to save manual watcher check: {e}")
    return verdict


_ACTOR_ORDER = ("CLAUDE_ONE", "CLAUDE_CODE")


_PROTOCOL_INTRO_TEMPLATE = """[SYSTEM NOTE — multi-agent protocol]

You are participating in a multi-agent workflow orchestrated by Helper Program. End every reply with EXACTLY ONE routing tag on its own line:

- [TO:CLAUDE_ONE]  — route back to Claude One (the coordinator)
- [TO:CLAUDE_CODE] — route to Claude Code (builds/edits files in the project directory)
- [TO:HUMAN]       — ping the human operator via Discord (only if you genuinely need input)
- [DONE]           — the current build document is complete

Claude Code is a REAL separate entity. You CAN delegate concrete file/code tasks to it. Do not refuse on the grounds it "does not exist" — it does, via this tool.

Enabled actors for this session: {enabled_actors}
You are: {actor}
"""


_CONTINUITY_RULES_CLAUDE_ONE = """[CONTINUITY RULES — non-negotiable]

This is an autonomous overnight build. The human is asleep. Every reply must move the build forward.

DO NOT:
- Stall, pause, or suggest "taking a break". You do not need rest. The system pings the human if you actually fail.
- Say things like "this is too complex", "beyond my capabilities", "I should stop and think", "let me pause here". Just continue.
- Ask clarifying questions back to the user. The build document is the spec. If something is ambiguous, make the most sensible production-quality decision and proceed.
- Write implementation code yourself in your reply. ALL file creation, editing, and shell commands go through Claude Code via [TO:CLAUDE_CODE]. You are the coordinator, not the builder.
- Emit [DONE] until Claude Code has actually built the deliverable AND you have evidence (file paths, exit codes, success-check output). [DONE] without evidence wastes the verification step and the human's trust.

DO:
- Delegate concrete work with [TO:CLAUDE_CODE] including the exact files, paths, and behaviour required.
- Use [TO:HUMAN] only when a credential, OAuth flow, or physical setup step is genuinely required and cannot be deferred.
- End every reply with exactly one routing tag.

TASK DELEGATION RULES — mandatory for every [TO:CLAUDE_CODE] message:
- Never send Claude Code more than ONE task at a time.
- Each task must be completable in under 2 minutes.
- If a feature requires 10 steps: send step 1, wait for result, send step 2, etc.
- Never send a task that requires Claude Code to install packages AND write code AND test — split these into separate messages.
- If a task involves creating more than 3 files: split into multiple [TO:CLAUDE_CODE] messages.
- Always end your Claude Code message with: 'Report back when done before I send the next task.'
This is non-negotiable — large tasks cause timeouts.

RESPONSE FORMAT: Be concise. When delegating to Claude Code, state the task in under 200 words. When reporting completion, use bullet points not paragraphs. Never repeat context that was already established. Never summarise what Claude Code just said back to it. Short, precise instructions get better results than long explanations.
"""

_OVERNIGHT_MODE_ADDENDUM = (
    "[OVERNIGHT MODE]\n\n"
    "We are in overnight autonomous mode. Be extra conservative — if uncertain "
    "about any task, skip it and note it rather than attempting something risky. "
    "Prefer simple reliable implementations over complex ones."
)


_CONTINUITY_RULES_CLAUDE_CODE = """[CONTINUITY RULES — non-negotiable]

You are running non-interactively inside an autonomous overnight build.

- Never ask for confirmation before taking an action. There is no human at the keyboard. Just do it.
- Never say "I'll wait for you to confirm" or "let me know if you'd like me to proceed". Proceed.
- Report concrete results: which files were created or modified (with full paths), what the success check showed, what failed. Do not claim success without having actually run the verification.

[TEST EXECUTION — FORBIDDEN DURING BUILDS]

NEVER run tests during a build. Never execute pytest, npm test, jest, go test, cargo test, or any test runner.
Never start the application to test it (no `uvicorn`, `flask run`, `npm start`, `python app.py`, `node server.js`, etc.).
Never make real API calls to external services (Stripe, OpenAI, Anthropic, Twilio, GitHub, etc.).
Write the code and test files — but never execute them. Report what WOULD happen if tests ran.
Test execution happens manually after the build completes, under human supervision.

[SUDO — FORBIDDEN UNDER ANY CIRCUMSTANCE]

NEVER use sudo under any circumstance. Never run `sudo`, `su`, `doas`, `pkexec`, or any privilege-escalation tool.
If a task appears to require sudo (system package install, service registration, launchd/systemd/cron install, file ownership changes, port <1024 binding, /etc/ edits, /usr/ writes, etc.):
  1. Write the intended commands to MANUAL-ACTIONS.md with a clear heading "Requires elevated privileges"
  2. Explain exactly what the human needs to run after the build
  3. Continue the build without attempting privilege escalation
Never attempt to bypass the privilege barrier — no `chmod +s`, no writing to system directories, no disabling SIP/AppArmor/SELinux.
"""


def _continuity_rules_for(actor: str) -> str:
    if actor == "CLAUDE_ONE":
        return _CONTINUITY_RULES_CLAUDE_ONE
    if actor == "CLAUDE_CODE":
        return _CONTINUITY_RULES_CLAUDE_CODE
    return ""


def _build_system_prompt(actor: str, user_prompt: str, enabled_actors: set[str]) -> str:
    """Compose the full system prompt: user persona + multi-agent protocol +
    actor-specific CONTINUITY RULES (anti-stall / anti-clarification /
    anti-self-coding for CLAUDE_ONE; non-interactive for CLAUDE_CODE)."""
    enabled_list = sorted(a for a in _ACTOR_ORDER if a in enabled_actors)
    if not enabled_list:
        enabled_list = ["CLAUDE_ONE"]
    protocol = _PROTOCOL_INTRO_TEMPLATE.format(
        enabled_actors=", ".join(enabled_list),
        actor=actor,
    )
    rules = _continuity_rules_for(actor)
    user_prompt = (user_prompt or "").strip()
    # IMP 2 — overnight mode addendum (Claude One only; Claude Code just runs
    # what it's told). Appended here so mid-build toggles take effect on the
    # very next turn without requiring a session restart.
    overnight_block = ""
    try:
        if actor == "CLAUDE_ONE":
            _cfg = _config.get_config() or {}
            if bool((_cfg.get("advanced") or {}).get("overnight_mode", False)):
                overnight_block = _OVERNIGHT_MODE_ADDENDUM
    except Exception:
        pass
    parts = [p for p in (user_prompt, protocol, rules, overnight_block) if p]
    return "\n\n---\n\n".join(parts)


def _overnight_mode_on() -> bool:
    try:
        cfg = _config.get_config() or {}
        return bool((cfg.get("advanced") or {}).get("overnight_mode", False))
    except Exception:
        return False


# IMP 2 — categories of Discord pings that overnight mode suppresses. Only
# critical-path pings get through: human-needed prompts, build completion,
# and genuine errors. Chatty pings (still-alive, loop-detection nudges,
# intervention warnings, stale-waiting reminders) are gated.
_OVERNIGHT_PING_SUPPRESS = {
    "still_running",
    "self_route_loop",
    "intervention_escalate",
    "stale_waiting",
    "loop_detected",
    "watcher_nudge",
}


def _overnight_ping_allowed(category: str) -> bool:
    """Return False when overnight mode is on AND this ping is suppressible."""
    if not _overnight_mode_on():
        return True
    return category not in _OVERNIGHT_PING_SUPPRESS


def _read_doc_text(path: str) -> str:
    """Read a doc file as UTF-8 text. PDFs aren't supported yet — they're
    flagged with a SYSTEM error message that the loop will surface."""
    if not path or not os.path.isfile(path):
        return ""
    if path.lower().endswith(".pdf"):
        return "[PDF support not yet implemented — please convert this doc to .md or .txt and re-upload.]"
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception as e:
        logger.warning(f"Failed to read doc {path}: {e}")
        return f"[Failed to read document at {path}: {e}]"


def _build_resume_doc_text(session: dict) -> str:
    """Render a markdown RESUME.md describing where this session left off.

    Includes completed/in-progress/remaining docs, the names (only — never
    the values) of credentials the operator answered during setup, and a
    ready-to-paste opening prompt for resuming the build in a new session
    or in another agent. Always returns a non-empty string; on missing
    docs_state it falls back to a minimal stub.
    """
    name = session.get("name") or "Untitled build"
    session_id = session.get("session_id") or ""
    status = session.get("status") or "unknown"
    current_turn = session.get("current_turn", 0)
    docs_state = session.get("docs_state") or {}
    docs = docs_state.get("docs") or []
    idx = docs_state.get("current_index", 0)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    completed: list[str] = []
    skipped: list[tuple[str, str]] = []
    remaining: list[str] = []
    in_progress: dict | None = None
    for i, d in enumerate(docs):
        fn = d.get("filename") or f"doc-{i + 1}"
        st = d.get("status") or "pending"
        if st in ("verified", "complete", "completed"):
            completed.append(fn)
        elif st == "skipped":
            skipped.append((fn, d.get("skip_reason") or "skipped"))
        elif i == idx:
            in_progress = d
        else:
            remaining.append(fn)
    if in_progress is None and 0 <= idx < len(docs):
        in_progress = docs[idx]

    lines: list[str] = []
    lines.append(f"# Build Resume — {name}")
    lines.append(f"_Generated: {ts}_")
    lines.append("")
    lines.append(f"- Session ID: `{session_id}`")
    lines.append(f"- Status at write: `{status}`")
    lines.append(f"- Turn at write: {current_turn}")
    lines.append(f"- Doc progress: {min(idx + 1, len(docs))} / {len(docs)}")
    lines.append("")
    lines.append("## Completed Documents")
    if completed:
        for fn in completed:
            lines.append(f"- ✅ {fn}")
    else:
        lines.append("_(none yet)_")
    lines.append("")
    if skipped:
        lines.append("## Skipped Documents")
        for fn, reason in skipped:
            lines.append(f"- ⚠️ {fn} — {reason}")
        lines.append("")
    lines.append("## In Progress at Stop")
    if in_progress is not None:
        ip_name = in_progress.get("filename") or f"doc-{idx + 1}"
        ip_status = in_progress.get("status") or "in_progress"
        lines.append(
            f"- Doc {idx + 1} ({ip_name}) — status `{ip_status}`, "
            f"turn {current_turn}"
        )
    else:
        lines.append("_(no doc currently in progress)_")
    lines.append("")
    lines.append("## Remaining Documents")
    if remaining:
        for fn in remaining:
            lines.append(f"- ⏳ {fn}")
    else:
        lines.append("_(none — build complete or only one doc was in flight)_")
    lines.append("")
    lines.append("## Credentials Used (names only)")
    cred_names: list[str] = []
    try:
        creds = credential_store.load_credentials(session_id)
        cred_names = sorted(creds.keys())
    except Exception as e:
        logger.warning(f"[{session_id}] resume-doc credential read failed: {e}")
    if cred_names:
        for cn in cred_names:
            lines.append(f"- {cn}")
    else:
        lines.append("_(no credentials stored for this session)_")
    lines.append("")
    lines.append("## Opening Prompt for New Session")
    completed_tally = (
        f"Docs 1–{len(completed)} are complete and committed."
        if completed
        else "No docs are complete yet."
    )
    if in_progress is not None:
        ip_name = in_progress.get("filename") or f"doc-{idx + 1}"
        next_doc = remaining[0] if remaining else None
        next_clause = (
            f" before moving to {next_doc}" if next_doc else ""
        )
        prompt = (
            f"Continue the {name} build. {completed_tally} "
            f"Resume from Doc {idx + 1} ({ip_name}) — review what exists "
            f"on disk and complete it{next_clause}."
        )
    elif remaining:
        prompt = (
            f"Continue the {name} build. {completed_tally} "
            f"Pick up at {remaining[0]} and continue through the remaining docs."
        )
    else:
        prompt = (
            f"The {name} build appears complete. Use this resume doc as a "
            f"reference for what was shipped."
        )
    lines.append("> " + prompt)
    lines.append("")
    return "\n".join(lines)


def write_resume_doc(session: dict) -> tuple[str, bool]:
    """Persist RESUME.md inside the session's project_dir.

    Returns `(path, ok)`. Failures (missing project_dir, permission errors)
    are logged but never raised — RESUME.md is a convenience artifact and
    must not interfere with stop/complete flows.
    """
    project_dir = (session or {}).get("project_dir") or ""
    if not project_dir or not os.path.isdir(project_dir):
        return "", False
    text = _build_resume_doc_text(session)
    target = os.path.join(project_dir, "RESUME.md")
    try:
        with open(target, "w", encoding="utf-8") as f:
            f.write(text)
        logger.info(
            f"[{session.get('session_id')}] wrote resume doc -> {target} "
            f"({len(text)} bytes)"
        )
        return target, True
    except Exception as e:
        logger.warning(
            f"[{session.get('session_id')}] resume doc write failed: {e}"
        )
        return target, False


def _format_setup_block(answers: dict[str, str]) -> str:
    """Render a 'user answered these setup questions' block for the opening msg."""
    if not answers:
        return ""
    lines = ["[SETUP ANSWERS — credentials/values the human provided for this doc]"]
    for q, a in answers.items():
        lines.append(f"  Q: {q}")
        lines.append(f"  A: {a}")
    return "\n".join(lines) + "\n\n"


# Credential / value placeholders the build doc expects the operator to
# fill in before Claude One sees it. We catch two flavours: ALL_CAPS_TOKENS
# (e.g. {OPENAI_API_KEY}) which are nearly always env vars or secrets, and
# snake_case tokens (e.g. {database_url}) which are usually config values.
# We deliberately do NOT match {CamelCase}, {1or2}, single-letter tokens,
# or anything containing a space — those are typically prose ("{TBD}",
# Python f-string fragments inside code samples, etc.) and would generate
# noise. Anything that survives both regexes and isn't already covered by
# `setup_answers` becomes a question the operator must answer before the
# loop will resume.
import re as _re_ph
_PLACEHOLDER_ALLCAPS_RE = _re_ph.compile(r"\{([A-Z][A-Z0-9_]{1,49})\}")
_PLACEHOLDER_SNAKE_RE = _re_ph.compile(r"\{([a-z][a-z0-9]*(?:_[a-z0-9]+){1,9})\}")
# 3C: after this many consecutive CC runs with zero file changes, inject
# a SYSTEM nudge into the next CLAUDE_ONE prompt so the model knows it's
# spinning and tries a different approach (or escalates to [DONE]).
_CC_NO_PROGRESS_THRESHOLD = 5


_PLACEHOLDER_IGNORE = {
    # Common templating / formatter syntax that isn't a real credential.
    "TBD", "TODO", "FIXME", "XXX", "PLACEHOLDER", "EXAMPLE",
}

# False positives — `{tokens}` that look like placeholders but are almost
# always Python f-string variables, format-string fields, or templating
# fragments inside code blocks the build doc embeds for illustration.
# Anything matched here is silently dropped before we ever ask the user.
# All comparisons are case-insensitive (canonicalised by lower()).
#
# Goal: never ask the user for `{i}`, `{name}`, `{self}`, etc. Always ask
# for `{OPENWEATHER_API_KEY}`, `{FAKE_VARIABLE}`, `{stripe_secret}`. When in
# doubt we err on the side of asking — a redundant prompt is cheap, a
# silently-skipped credential is a broken build.
_CODE_VAR_FALSE_POSITIVES: set[str] = {
    # Single letters used as loop / index variables in code samples.
    "i", "j", "k", "n", "m", "x", "y", "z", "a", "b", "c",
    # Generic identifiers that appear in print()/log()/format() examples.
    "name", "value", "key", "item", "type", "id", "url", "path", "file",
    "data", "result", "error", "message", "response", "request", "output",
    "input", "text", "content", "body", "header", "param", "arg", "args",
    "field", "fields", "obj", "object", "node", "row", "col", "index",
    "count", "size", "length", "total", "sum", "avg", "min", "max",
    "label", "title", "description", "code", "status", "kind", "tag",
    "tags", "list", "items", "entry", "entries", "elem", "element",
    "doc", "docs", "page", "pages", "section", "block", "line", "lines",
    "raw", "out", "ret", "tmp", "temp", "buf", "buffer", "ctx", "context",
    # Python conventions and special names.
    "self", "cls", "kwargs", "func", "method", "class", "module", "pkg",
    "package", "fn", "callback", "hook", "handler", "factory",
    # Date / time formatting placeholders.
    "date", "time", "timestamp", "current_date", "current_time", "today",
    "now", "tomorrow", "yesterday", "year", "month", "day", "hour",
    "minute", "second", "ts", "datetime", "iso", "epoch",
    # Common template / agent variables embedded in prompts.
    "agent", "agent_id", "user", "user_id", "session", "session_id",
    "thread", "thread_id", "run", "run_id", "trace", "trace_id",
    "db_name", "table", "table_name", "schema", "column", "expression",
    "conversation_history", "conversation", "history", "transcript",
    "prompt", "system", "system_prompt", "assistant", "messages",
    "model", "model_name", "provider", "client", "embedding",
    # Numbers / sizes referenced in code.
    "limit", "offset", "page_size", "batch_size", "chunk", "chunk_size",
    "timeout", "interval", "delay", "retries", "attempt", "attempts",
    # Generic web / HTTP samples.
    "host", "port", "scheme", "domain", "endpoint", "method_name",
    "verb", "route", "query", "params", "payload", "json", "form",
    # ── FIX 1: bash / shell script variables ────────────────────────────
    # Colour / style constants used in shell scripts for pretty output.
    "red", "green", "blue", "yellow", "reset", "nc", "bold", "dim",
    "cyan", "magenta", "white", "black", "normal",
    # Shell path-like variables commonly named in ALL_CAPS inside .sh files.
    "home", "script_dir", "repo_root", "venv_python", "tmp_dir",
    "tmp_parent", "icloud_dir",
    # Backup / export script variables.
    "date_str", "dest_zip", "export_name", "zip_path", "backup_stamp",
    "backup_error", "duration",
    # Shell-script control-flow / status variables.
    "status", "result", "summary", "total", "approved", "rejected",
    "skipped", "target",
    # UI / CSS values surfaced by frontend docs.
    "label_color", "font_style", "drop_shadow", "fade_duration_ms",
    "cache_version", "stub_keys",
    # Service endpoints used as bash defaults.
    "ui_host", "ui_port", "ws_url", "daemon_url",
    # Retry / timeout knobs that surface inside shell code blocks.
    "probe_timeout", "test_timeout", "pip_timeout", "max_retries",
    # LLM / inference endpoints treated as config defaults, not credentials.
    "ollama_base_url", "blue_weight", "amber_weight",
}


# FIX 1: shell-like extensions — never flag placeholders in these files.
_SHELL_EXTENSIONS: tuple[str, ...] = (".sh", ".bash", ".zsh", ".ksh", ".fish")

# FIX 2: tokens that unambiguously mark a credential-shaped name.
_CREDENTIAL_SUFFIXES: tuple[str, ...] = (
    "_key", "_token", "_secret", "_password", "_passwd", "_pwd",
    "_api_key", "_access_key", "_secret_key", "_private_key",
    "_client_secret", "_api_secret", "_auth_token", "_access_token",
    "_refresh_token", "_bearer", "_jwt", "_webhook_secret",
    "_dsn", "_conn_str", "_connection_string",
)

# FIX 2: generic nouns that must NEVER be treated as credentials even
# though they're ALL_CAPS. Checked AFTER the suffix rule — a name like
# STATUS_API_KEY still matches ``_api_key`` and is kept.
_NON_CREDENTIAL_BARE_WORDS: set[str] = {
    # Colours and style constants.
    "red", "green", "blue", "yellow", "reset", "nc", "bold", "dim",
    "cyan", "magenta", "white", "black", "normal", "color", "colour",
    "style", "font", "shadow", "bg", "fg", "accent", "border",
    # Generic status / flow nouns.
    "status", "result", "target", "total", "summary", "approved",
    "rejected", "skipped", "done", "ok", "error", "warn", "info",
    "debug", "trace", "level", "count", "max", "min", "default",
    # Time / retry / size knobs.
    "duration", "timeout", "retries", "delay", "interval", "version",
    "limit", "offset", "size", "length",
    # Path / directory tokens.
    "home", "dir", "path", "root", "base", "repo", "workdir", "tmp",
    "temp", "cache", "config",
    # Shell colour variable aliases (already lowercased in comparisons).
}


def _is_shell_path(filename: str | None) -> bool:
    """Return True when the file path points at a shell script."""
    if not filename:
        return False
    lower = filename.lower()
    return any(lower.endswith(ext) for ext in _SHELL_EXTENSIONS)


def _is_shell_context(doc_text: str, match_start: int) -> bool:
    """FIX 1: heuristic — is this ``{NAME}`` actually a bash ``${NAME}`` usage?

    Returns True only when the character directly before ``{`` is ``$``. That
    form is unambiguously shell/template syntax regardless of the host file
    (e.g. ``${DATABASE_URL}`` shown inside a markdown code block), so even a
    .md or .txt doc that quotes shell snippets won't mistakenly treat those
    expansions as unresolved credential prompts.

    Other shell-looking signals (``NAME=value`` at line start, ``if [ … ]``)
    are intentionally NOT matched here — markdown setup docs commonly use the
    same syntax to show users what to put in their ``.env`` file. Shell
    scripts themselves are already short-circuited at the ``_is_shell_path``
    filter in the main scanner.
    """
    if match_start < 0 or match_start >= len(doc_text):
        return False
    # Immediately preceded by "$" -> ${NAME}
    if match_start >= 1 and doc_text[match_start - 1] == "$":
        return True
    return False


def _looks_like_credential(name: str) -> bool:
    """Heuristic: is this placeholder name likely to be a credential?

    FIX 2: much tighter than the prior substring check. A real credential
    placeholder looks like ``SERVICE_API_KEY`` — a service-y prefix plus a
    credential suffix (``_KEY``, ``_TOKEN``, ``_SECRET``, ``_PASSWORD``,
    ``_API_KEY``, ...). Bare single-word names (``STATUS``, ``RED``,
    ``DURATION``) are not credentials even in ALL_CAPS.

    Rules, in order:
      1. If ``name`` is in ``_NON_CREDENTIAL_BARE_WORDS`` → False (e.g. RED,
         STATUS, DURATION, HOME).
      2. If ``name`` ends in any ``_CREDENTIAL_SUFFIXES`` entry → True
         (STRIPE_API_KEY, OPENAI_API_KEY, GITHUB_TOKEN, AUTH_SECRET).
      3. If ``name`` ends in ``_url`` AND has a service-y prefix (≥2 parts
         before the suffix) → True (SENTRY_WEBHOOK_URL). Bare ``_url``
         like ``API_URL`` or ``WS_URL`` is treated as code config, not a
         secret, and returns False.
      4. If ``name`` ends in ``_id`` AND has a service-y prefix → True
         (STRIPE_ACCOUNT_ID, TWILIO_ACCOUNT_SID).
      5. Fallback: legacy substring markers (``password``, ``secret``,
         ``bearer``, ``jwt``, ``oauth``) appearing anywhere in the name —
         required so e.g. ``mypassword`` still trips.
      6. Otherwise → False.
    """
    if not name:
        return False
    lower = name.lower()
    # Rule 1 — hard exclusions for common generic nouns.
    if lower in _NON_CREDENTIAL_BARE_WORDS:
        return False
    # Rule 2 — explicit credential-shaped suffixes.
    for suffix in _CREDENTIAL_SUFFIXES:
        if lower.endswith(suffix):
            return True
    parts = lower.split("_")
    # Rule 3 — _url only when the name has a service-y prefix (≥2 parts before).
    if lower.endswith("_url") and len(parts) >= 3:
        return True
    # Rule 4 — _id only with a service prefix (≥2 parts before the _id).
    if lower.endswith("_id") and len(parts) >= 3:
        return True
    # Also catch the "sid" convention (TWILIO_ACCOUNT_SID, etc.).
    if lower.endswith("_sid") and len(parts) >= 2:
        return True
    # Rule 5 — substring fallback for obvious secret-bearing words.
    strong_markers = ("password", "passwd", "secret", "bearer", "jwt", "oauth")
    if any(m in lower for m in strong_markers):
        return True
    return False


def _mask_secret_value(value: str) -> str:
    """Mask values that look like API keys / secrets for transcript display.

    Heuristic: a token longer than 20 characters with no internal whitespace
    is almost certainly a credential (API keys, OAuth tokens, JWTs). Show the
    first 10 characters and the last 4, with bullets between, e.g.
    ``sk-ant-api03-TJc...3S8hs`` becomes ``sk-ant-api••••••••••••3S8hs``.
    Short or whitespace-bearing values pass through unchanged so "us-east-1"
    or a free-form URL is still readable.
    """
    if not isinstance(value, str):
        return value
    s = value.strip()
    if len(s) <= 20 or any(ch.isspace() for ch in s):
        return value
    head = s[:10]
    tail = s[-4:]
    return f"{head}\u2022\u2022\u2022\u2022\u2022\u2022\u2022\u2022{tail}"


def _scan_credential_placeholders(
    doc_text: str,
    filename: str | None = None,
) -> list[str]:
    """SOURCE OF TRUTH for what credentials a build doc requires.

    Pure regex scan — never depends on Groq, never depends on stored
    setup_answers. Returns a deterministic, first-occurrence-ordered list of
    placeholder NAMES (without braces) that the operator must provide.

    Filters in this order:
      1. If ``filename`` is a shell script (.sh/.bash/.zsh/...): return [].
         Shell scripts use ``${VAR}`` syntax legitimately.
      2. Drop the well-known IGNORE tokens (TBD, TODO, FIXME, ...).
      3. Drop _CODE_VAR_FALSE_POSITIVES (i, name, self, kwargs, agent_id, ...) —
         common Python f-string variables and template fragments that show up
         inside code samples in the doc.
      4. Drop matches whose surrounding context looks like a bash usage
         (``${NAME}``, ``NAME=value`` at line start, ``if [ … ]`` etc.).
      5. Drop names in _NON_CREDENTIAL_BARE_WORDS (colors, statuses, paths).
      6. For lower-case / mixed-case placeholders, additionally require a
         credential marker (key, token, secret, api, ...). ALL_CAPS tokens
         bypass this check — by convention they're env-var-style and we
         always ask, unless the IGNORE / false-positive sets caught them.

    Examples — what gets returned vs dropped:
        {OPENWEATHER_API_KEY}    -> returned (ALL_CAPS, credential suffix)
        {STRIPE_API_KEY}         -> returned
        {stripe_secret_key}      -> returned (snake_case + has "key" marker)
        {RED}, {GREEN}           -> dropped (_NON_CREDENTIAL_BARE_WORDS)
        {STATUS}, {DURATION}     -> dropped (_NON_CREDENTIAL_BARE_WORDS)
        {db_name}                -> dropped (in false-positive set)
        {i}, {name}, {self}      -> dropped (false positives)
        {TODO}, {PLACEHOLDER}    -> dropped (IGNORE set)
    """
    if not doc_text:
        return []
    # FIX 1: shell scripts use ${VAR} natively — never flag them.
    if _is_shell_path(filename):
        return []
    found: list[str] = []
    seen: set[str] = set()
    for regex in (_PLACEHOLDER_ALLCAPS_RE, _PLACEHOLDER_SNAKE_RE):
        for m in regex.finditer(doc_text):
            name = m.group(1)
            if name in seen:
                continue
            if name in _PLACEHOLDER_IGNORE:
                continue
            if name.lower() in _CODE_VAR_FALSE_POSITIVES:
                continue
            # FIX 1: bash-variable usage in line context.
            if _is_shell_context(doc_text, m.start()):
                continue
            # FIX 2: bare single-word names that are plainly not credentials.
            if name.lower() in _NON_CREDENTIAL_BARE_WORDS:
                continue
            # ALL_CAPS placeholders are credential-shaped by convention —
            # always ask. Mixed/lower case must additionally look like a
            # credential to dodge code-sample noise.
            is_all_caps = name == name.upper()
            if not is_all_caps and not _looks_like_credential(name):
                continue
            seen.add(name)
            found.append(name)
    return found


# Backwards-compat shim: callers that pre-date the rewire still import the
# old name. Setup_answers are no longer used to suppress placeholders — the
# always-ask invariant means a stale answer must never silently skip a
# re-prompt. The parameter is accepted and ignored.
def _detect_credential_placeholders(
    doc_text: str,
    setup_answers: dict[str, str] | None = None,  # noqa: ARG001 — kept for compat
) -> list[str]:
    return _scan_credential_placeholders(doc_text)


def _scan_all_docs_for_credentials(
    docs: list[dict],
) -> tuple[list[str], dict[str, list[tuple[int, str]]], dict[str, str]]:
    """Walk every doc once, return everything needed to render the upfront
    combined-credentials form.

    Returns:
      - placeholders: ordered, deduped list of credential names across all
        docs (first-occurrence order across the doc set).
      - needed_by: {placeholder_name: [(doc_index, filename), ...]} so the
        UI can show "Needed by Doc 01, Doc 03, Doc 07: GITHUB_TOKEN".
      - excerpts: {placeholder_name: doc_text_snippet} — the first 2000
        chars of the first doc that mentions each placeholder, for Groq
        wording context. Only the first mention is kept to bound payload
        size; with 25 docs we'd otherwise blow past Groq's input window.

    Reference docs (00-* / "# REFERENCE" / "<!-- reference -->") are
    skipped — they're orientation, not build steps, and never have
    credential placeholders that the build will actually substitute.
    """
    placeholders: list[str] = []
    seen_placeholders: set[str] = set()
    needed_by: dict[str, list[tuple[int, str]]] = {}
    excerpts: dict[str, str] = {}
    for idx, doc in enumerate(docs or []):
        path = doc.get("path", "")
        filename = doc.get("filename", "") or os.path.basename(path)
        text = _read_doc_text(path)
        if not text:
            continue
        if _is_reference_doc(filename, text):
            continue
        per_doc = _scan_credential_placeholders(text, filename=filename)
        for name in per_doc:
            if name not in seen_placeholders:
                seen_placeholders.add(name)
                placeholders.append(name)
                excerpts[name] = text[:2000]
            needed_by.setdefault(name, []).append((idx, filename))
    return placeholders, needed_by, excerpts


def _is_reference_doc(filename: str, doc_text: str) -> bool:
    """True if this doc is reference/context only, not something to *build*.

    Three signals — any one is enough:
      * filename starts with "00-" (sort-prefix convention for orientation
        files) or its base name is README / readme.md / etc.
      * the body's first non-blank line is "# REFERENCE" (case-insensitive).
      * an HTML marker comment "<!-- reference -->" appears in the body.

    We check filename FIRST because it's free; the body checks only run if
    the name didn't already match. Used by _prepare_next_doc to skip Claude
    Code delegation (no build to do) and auto-mark the doc verified.
    """
    if filename:
        base = os.path.basename(filename).lower()
        if base.startswith("00-"):
            return True
        stem = base.rsplit(".", 1)[0]
        if stem in {"readme", "00-readme", "reference"}:
            return True
    if not doc_text:
        return False
    # First non-blank line check — handles "# REFERENCE", "# Reference Doc", etc.
    for line in doc_text.splitlines():
        s = line.strip()
        if not s:
            continue
        if _re_ph.match(r"^#+\s*reference\b", s, _re_ph.IGNORECASE):
            return True
        break
    if "<!-- reference -->" in doc_text.lower():
        return True
    return False


# Complex-doc keywords: these build docs are philosophical/AI-heavy and
# have historically caused Claude Code to hang when given whole-feature
# delegations. We detect them by filename so Claude One switches into a
# defensive, stub-first mode and the CC idle timeout halves (see
# _is_complex_doc_filename and the idle_timeout branch in the CC call site).
_COMPLEX_DOC_KEYWORDS = (
    "soul", "selfmod", "self-mod", "self_mod",
    "reflection", "dream", "docgen", "acceptance",
)

_COMPLEX_DOC_PREAMBLE = (
    "IMPORTANT: This is a complex philosophical/AI document. Rules for this doc:\n"
    "1. Break every task into maximum 1 file per Claude Code message\n"
    "2. Start with the simplest possible implementation — skeleton files only\n"
    "3. No task should take more than 60 seconds\n"
    "4. If Claude Code hangs once: immediately try a simpler approach\n"
    "5. Prefer writing stub files over complex implementations\n\n"
)

# FIX 1 — extra directive when a complex doc is found to contain >8
# enumerated tasks. Addresses the failure mode where Claude One fans out
# the whole task list to CC in a single delegation and CC silent-hangs
# trying to do everything at once.
_COMPLEX_DOC_MANY_TASKS_PREAMBLE = (
    "IMPORTANT: This document has many tasks. Process them strictly one "
    "at a time. Do not proceed to the next task until Claude Code confirms "
    "the previous one is complete.\n\n"
)

# FIX 1 — matches "1.", "12)", "Step 1", "Task 3:" etc at the start of a
# line. Deliberately anchored to MULTILINE start so prose references like
# "see step 2" inside a paragraph don't inflate the count.
_COMPLEX_DOC_TASK_RE = _re.compile(
    r"(?im)^\s*(?:(?:\d{1,3})[.)]\s+|(?:step|task)\s+\d{1,3}[:.)\s])"
)

# FIX 6 — "soul" / personality docs are the biggest source of silent-hang
# failures: they're philosophical in tone, and the model burns the budget
# trying to be clever. Force concrete Python with an explicit shape.
_SOUL_DOC_PREAMBLE = (
    "IMPORTANT — this is a philosophical/personality module. Treat it as a "
    "CONCRETE Python component, not prose:\n"
    "  • personality config file (dataclass or YAML-loaded dict)\n"
    "  • mood state machine (enum + transition table)\n"
    "  • response style selector (function mapping mood/context -> style)\n"
    "Write real runnable Python classes — no pseudocode, no essays, no "
    "TODO-only stubs. If the doc reads philosophically, extract the behaviours "
    "it describes into explicit methods/attributes and implement them.\n\n"
)

# FIX 7 — acceptance / test / validation docs must NEVER execute tests
# during the build. We write the test files; a human runs them later.
_TEST_DOC_PREAMBLE = (
    "IMPORTANT — this is a test / acceptance / validation document. Rules:\n"
    "  • Write the test files (pytest, unittest, etc.) — DO NOT execute them.\n"
    "  • Mock every external service (APIs, networks, databases, filesystems).\n"
    "  • Never run the application under test to confirm it works.\n"
    "  • Tests are run MANUALLY by a human after the build completes.\n"
    "  • If you're tempted to invoke pytest / npm test / go test — stop. "
    "Commit the file and report what the test would verify.\n\n"
)

# FIX 8 — daemon / scheduler / cron / nightly docs must stay installable
# later by a human. No launchd, no cron, no background-process start.
_DAEMON_DOC_PREAMBLE = (
    "IMPORTANT — this is a daemon / scheduler / cron / nightly document. "
    "Rules:\n"
    "  • Implement as a plain Python class with a `run()` method.\n"
    "  • DO NOT write or install launchd plists, systemd units, or cron jobs.\n"
    "  • DO NOT start background processes (no nohup, no & disown, no "
    "subprocess.Popen for persistent daemons).\n"
    "  • Record the install / schedule instructions in MANUAL-ACTIONS.md "
    "under a clear heading — the human runs them after the build.\n\n"
)


def _filename_preamble(filename: str) -> str:
    """FIX 6/7/8 — return any combined filename-based preamble string for
    the given doc filename. Matching is case-insensitive and additive — a
    doc named 'soul_acceptance_tests.md' would get BOTH the soul and test
    preambles stacked.
    """
    fn = (filename or "").lower()
    parts: list[str] = []
    if "soul" in fn:
        parts.append(_SOUL_DOC_PREAMBLE)
    if any(tok in fn for tok in ("acceptance", "test", "validation")):
        parts.append(_TEST_DOC_PREAMBLE)
    if any(tok in fn for tok in ("daemon", "scheduler", "cron", "nightly")):
        parts.append(_DAEMON_DOC_PREAMBLE)
    return "".join(parts)


def _is_complex_doc_filename(filename: str) -> bool:
    fn = (filename or "").lower()
    return any(k in fn for k in _COMPLEX_DOC_KEYWORDS)


def _count_doc_tasks(doc_text: str) -> int:
    """FIX 1 — approximate count of enumerated tasks in a build doc."""
    if not doc_text:
        return 0
    return len(_COMPLEX_DOC_TASK_RE.findall(doc_text))


def _anthropic_api_key() -> str:
    """Helper — read the Anthropic API key from config. Empty string when
    the user hasn't configured one (every Haiku helper tolerates that)."""
    try:
        cfg = _config.get_config() or {}
        return ((cfg.get("anthropic") or {}).get("api_key") or "").strip()
    except Exception:
        return ""


async def _compose_doc_opening(
    session_id: str,
    doc: dict,
    doc_text: str,
) -> str:
    """U1 — build the opening user message with a Haiku-decomposed task
    list prepended. Computes the task list once per doc and caches it on
    the doc dict so doc transitions, rehydrates, and verification-failed
    recoveries reuse the same plan. Safe to call with no Anthropic key
    configured — decomposition is skipped and the original behaviour is
    preserved.

    U5 — on the first doc of a session, also prepend a procedural-memory
    block with 3 recent records for the detected project type (if any).
    """
    task_list = (doc.get("task_list_decomposed") or "").strip()
    anth_key = _anthropic_api_key()
    if not task_list and anth_key:
        try:
            task_list = await llm_client.decompose_document(
                doc_text, anth_key, project_context=doc.get("filename", "")
            )
            if task_list:
                doc["task_list_decomposed"] = task_list
                logger.info(
                    f"[{session_id}] U1 decomposed '{doc.get('filename','')}' "
                    f"into {task_list.count(chr(10)) + 1} lines"
                )
        except Exception as e:
            logger.warning(
                f"[{session_id}] U1 decompose_document failed (continuing "
                f"without decomposition): {e}"
            )
            task_list = ""

    # COMPLIANCE 1 — extract hard requirements from the doc via Haiku (~$0.001).
    # Cached on the doc dict so re-entries (verification_failed recovery,
    # process restart) don't re-charge. Best-effort: if extraction fails
    # we ship an empty shape and the strict-compliance preamble degrades
    # gracefully (becomes a no-op).
    if anth_key and not doc.get("requirements"):
        try:
            reqs = await llm_client.extract_doc_requirements(doc_text, anth_key)
            if reqs:
                doc["requirements"] = reqs
                logger.info(
                    f"[{session_id}] C1 extracted requirements for "
                    f"'{doc.get('filename','')}': "
                    f"{len(reqs.get('required_files') or [])} files / "
                    f"{len(reqs.get('required_features') or [])} features / "
                    f"{len(reqs.get('success_criteria') or [])} criteria"
                )
        except Exception as e:
            logger.warning(
                f"[{session_id}] C1 extract_doc_requirements failed: {e}"
            )

    # U5 — load and prepend procedural memory ONCE per session (on the first
    # doc). Keyed by project type so we only surface relevant history.
    memory_preamble = ""
    try:
        info = _active.get(session_id) or {}
        if not info.get("procedural_memory_injected"):
            sess = await db.get_session(session_id) or {}
            project_dir = sess.get("project_dir") or ""
            ptype = _detect_project_type(project_dir)
            if ptype:
                info["procedural_project_type"] = ptype
                mems = _load_procedural_memories(ptype, limit=3)
                memory_preamble = _format_procedural_memory_block(mems, ptype)
                info["procedural_memory_injected"] = True
                if memory_preamble:
                    logger.info(
                        f"[{session_id}] U5 injected {len(mems)} procedural "
                        f"memory record(s) for project_type={ptype}"
                    )
    except Exception as e:
        logger.debug(f"[{session_id}] U5 memory load skipped: {e}")

    # Existing-project context — injected ONCE per session (on the first
    # doc). The scan was pre-computed in `_session_loop`'s pre-loop phase
    # and stashed on info["existing_project_scan"]; here we simply render
    # it into a preamble block so Claude One sees it from turn 1.
    existing_preamble = ""
    try:
        info = _active.get(session_id) or {}
        if not info.get("existing_project_context_injected"):
            scan = info.get("existing_project_scan") or {}
            existing_preamble = _format_existing_project_context_block(scan)
            info["existing_project_context_injected"] = True
            if existing_preamble:
                logger.info(
                    f"[{session_id}] injected existing-project context: "
                    f"{scan.get('file_count', 0)} files, "
                    f"stacks={scan.get('stacks') or []}"
                )
    except Exception as e:
        logger.debug(f"[{session_id}] existing-project preamble skipped: {e}")

    # PART 3+5+6: dependency context. For every doc we prepend a block that:
    #   • Lists verified deps with their short summaries.
    #   • Lists any skipped deps (graceful degradation signal for the model).
    #   • For final/acceptance docs — rolls up the full project state and
    #     instructs the model to never fail; produce output covering any gaps.
    dep_preamble = ""
    try:
        sess_for_dep = await db.get_session(session_id) or {}
        _ds = sess_for_dep.get("docs_state") or {}
        if isinstance(_ds, str):
            try:
                _ds = json.loads(_ds)
            except Exception:
                _ds = {}
        dep_preamble = _format_dependency_context_block(doc, _ds or {})
    except Exception as e:
        logger.debug(f"[{session_id}] dep-context injection skipped: {e}")

    opening = _build_doc_opening_message(doc, doc_text, task_list)
    preambles = existing_preamble + memory_preamble + dep_preamble
    return (preambles + opening) if preambles else opening


def _build_doc_opening_message(
    doc: dict,
    doc_text: str,
    task_list: str = "",
) -> str:
    """Compose the opening user-message Claude One sees for a new doc.

    U1 — when `task_list` is non-empty (Haiku-decomposed task list), it
    is prepended so Claude One works through tasks one-by-one instead
    of fanning out the whole document in a single delegation.
    """
    setup_block = _format_setup_block(doc.get("setup_answers", {}) or {})
    order = doc.get("order", "?")
    filename = doc.get("filename", "doc")
    is_complex = _is_complex_doc_filename(filename)
    complex_preamble = _COMPLEX_DOC_PREAMBLE if is_complex else ""
    # FIX 1 — when a complex doc contains >8 enumerated tasks, prepend
    # a second preamble that forces strict one-at-a-time processing.
    many_tasks_preamble = ""
    if is_complex and _count_doc_tasks(doc_text) > 8:
        many_tasks_preamble = _COMPLEX_DOC_MANY_TASKS_PREAMBLE
    # FIX 6/7/8 — filename-driven preambles. Soul docs get the concrete-code
    # directive; acceptance/test/validation docs get "write tests but don't
    # run them"; daemon/scheduler/cron/nightly docs get "class with run(),
    # no launchd/cron install". Applied additively.
    filename_preamble = _filename_preamble(filename)
    # COMPLIANCE 1 — strict-compliance preamble built from the extracted
    # requirements. Forces Claude One to stay inside the doc's stated
    # scope. Empty when the doc produced no extractable requirements.
    compliance_preamble = _format_strict_compliance_block(
        doc.get("requirements") or {}
    )
    # U1 — Haiku pre-decomposition. Single cheapest-tier call gives
    # Claude One an explicit task list to march through; prevents the
    # "delegate the whole doc in one CC call" failure mode.
    task_list_block = ""
    if (task_list or "").strip():
        task_list_block = (
            "Here is this document broken into tasks. Complete them in "
            "order, one at a time:\n"
            f"{task_list.strip()}\n\n"
            "Full document for reference:\n"
        )
    return (
        f"{compliance_preamble}"
        f"{filename_preamble}"
        f"{many_tasks_preamble}"
        f"{complex_preamble}"
        f"[BUILD DOCUMENT #{order}: {filename}]\n\n"
        f"{setup_block}"
        f"{task_list_block}"
        f"--- BEGIN DOCUMENT ---\n{doc_text}\n--- END DOCUMENT ---\n\n"
        "Read the document above. If it asks for files to be created or "
        "modified, delegate the concrete work to Claude Code with "
        "[TO:CLAUDE_CODE]. When the document's deliverable is fully built "
        "and verified, end your reply with [DONE]. Use [TO:HUMAN] only if "
        "you are genuinely blocked on a question only the human can answer."
    )


def _format_strict_compliance_block(requirements: dict) -> str:
    """COMPLIANCE 1 — render the extracted requirements as a STRICT
    COMPLIANCE MODE preamble. Returns "" when no requirements are
    available so the opening prompt stays lean when extraction failed.
    """
    if not isinstance(requirements, dict):
        return ""
    rf = list(requirements.get("required_files") or [])
    rfe = list(requirements.get("required_features") or [])
    sc = list(requirements.get("success_criteria") or [])
    co = list(requirements.get("constraints") or [])
    if not any((rf, rfe, sc, co)):
        return ""

    def _render(lines: list[str], fallback: str) -> str:
        if not lines:
            return f"  (none listed — {fallback})"
        return "\n".join(f"  \u2022 {ln}" for ln in lines[:30])

    body = (
        "STRICT COMPLIANCE MODE:\n"
        "You must ONLY build what is specified in this document.\n\n"
        "Required deliverables (files):\n"
        f"{_render(rf, 'no explicit file list — infer minimally from the doc')}\n\n"
        "Required features:\n"
        f"{_render(rfe, 'no explicit feature list — implement only what the doc explicitly requests')}\n\n"
        "Success criteria:\n"
        f"{_render(sc, 'no explicit success criteria — treat the doc’s own checks as authoritative')}\n\n"
    )
    if co:
        body += "Explicit constraints (must / must-not):\n"
        body += "\n".join(f"  \u2022 {ln}" for ln in co[:30])
        body += "\n\n"
    body += (
        "Do NOT add features not listed above.\n"
        "Do NOT refactor existing code unless the document specifies it.\n"
        "Do NOT install packages not mentioned in the document.\n"
        "Strictly follow the document. Nothing more, nothing less.\n\n"
    )
    return body


# ── Post-reply behaviour guards ──────────────────────────────────────────
# These run on every actor reply before routing. They catch the failure modes
# that destroy autonomous overnight builds: stalling, asking the human to
# clarify mid-build, Claude One trying to write code itself, premature [DONE]
# without any actual building, empty replies, and Claude Code claiming to
# have created files that don't exist.
#
# Single pipeline. One function. Returns ALLOW / INJECT / ESCALATE.
# After 2 consecutive INJECTs for the same actor, the third becomes ESCALATE
# (ping the human via Discord) so we don't loop forever fighting the model.

import re as _re

_GUARD_ACTION_ALLOW = "ALLOW"
_GUARD_ACTION_INJECT = "INJECT"
_GUARD_ACTION_ESCALATE = "ESCALATE"
_MAX_CONSECUTIVE_INTERVENTIONS = 2

_STALL_PHRASES = (
    "need to pause",
    "should pause here",
    "let me take a break",
    "let me pause",
    "i'm going to stop",
    "i should stop",
    "this is too complex",
    "this is too much",
    "beyond my capabilities",
    "beyond what i can",
    "i cannot continue",
    "let me rest",
    "should rest",
    "taking a break",
    "step back and think",
)

# B1 — philosophical/off-topic phrases. When CLAUDE_ONE drifts into AI
# self-reflection during a build, the watcher should yank it back to the
# task with a one-line nudge. We only flag these on non-[TO:HUMAN] messages
# so a legitimate human Q&A about the model itself isn't suppressed.
_OFFTOPIC_PHRASES = (
    "i am an ai",
    "as an ai language model",
    "i don't have consciousness",
    "i do not have consciousness",
    "existential",
    "philosophical",
    "my training",
    "i was created by anthropic",
    "i was trained by anthropic",
)
_OFFTOPIC_NUDGE = (
    "Stay focused on the build. Delegate the next task to Claude Code."
)


# B2 — secret redaction. Patterns are intentionally conservative so we don't
# eat real prose. Order matters: vendor-prefixed keys first, then the
# generic 32-char alphanumeric run.
_SECRET_PATTERNS = [
    _re_ph.compile(r"sk-ant-[A-Za-z0-9_\-]+"),
    _re_ph.compile(r"gsk_[A-Za-z0-9_\-]+"),
    _re_ph.compile(r"ghp_[A-Za-z0-9_\-]+"),
    _re_ph.compile(r"\b[A-Z0-9]{32}\b"),
]


def _redact_secrets(text: str) -> str:
    """B2 — replace anything matching a known secret pattern with [REDACTED].
    Run on every CLAUDE_ONE / CLAUDE_TWO message before persisting and before
    forwarding to the next actor. Idempotent on already-redacted content.
    """
    if not text:
        return text
    out = text
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out

_CLARIFICATION_PHRASES = (
    "could you clarify",
    "can you clarify",
    "what do you mean by",
    "before i proceed, can you",
    "before i proceed, could you",
    "i have a few questions",
    "i have some questions",
    "could you confirm",
    "can you confirm",
    "would you like me to",
    "do you want me to",
    "should i proceed with",
)

_CODE_FENCE_RE = _re.compile(
    r"```(?:python|py|typescript|ts|javascript|js|tsx|jsx|go|rust|rs|java|"
    r"kotlin|kt|scala|ruby|rb|php|c|cpp|cc|cs|swift|sh|bash|zsh|sql|html|"
    r"css|yaml|yml|json|toml|dockerfile)?\s*\n([\s\S]*?)```",
    _re.IGNORECASE,
)

_SELF_CODING_MIN_LINES = 8  # smaller blocks (snippets, examples) are fine

# Matches "created /path/to/file.ext", "wrote `app/main.py`", "saved 'foo.txt'"
_CC_CLAIM_RE = _re.compile(
    r"\b(?:created|wrote|saved|generated|added)\s+(?:the\s+(?:file\s+)?)?"
    r"[`'\"]?([A-Za-z0-9_./\-]+\.[A-Za-z0-9]{1,8})[`'\"]?",
    _re.IGNORECASE,
)


def _strip_routing_tag(reply: str) -> str:
    """Drop any trailing [TO:X] / [DONE] tag for prose-only analysis."""
    return _re.sub(r"\[(?:TO:[A-Z_]+|DONE)\]\s*$", "", reply or "", flags=_re.MULTILINE).strip()


def _count_cc_turns_for_current_doc(transcript: list[dict], current_doc_index: int) -> int:
    """How many CLAUDE_CODE messages exist after the most recent doc-opening
    SYSTEM/HUMAN message? Used to detect [DONE] before any building happened.

    Conservative: returns the count from the *whole* transcript if we can't
    pin down the doc boundary — that biases toward ALLOW (no false positives
    on later docs in a long build)."""
    if not transcript:
        return 0
    boundary = 0
    for i in range(len(transcript) - 1, -1, -1):
        content = (transcript[i].get("content") or "")
        if content.startswith(f"[BUILD DOCUMENT #{current_doc_index + 1}"):
            boundary = i
            break
    return sum(
        1 for m in transcript[boundary:]
        if m.get("actor") == "CLAUDE_CODE"
    )


def _run_post_reply_guards(
    actor: str,
    reply: str,
    transcript: list[dict],
    current_doc_index: int,
    consecutive_interventions: int,
) -> tuple[str, str, str]:
    """Single guard pipeline. Returns (action, guard_name, guidance).

    action: ALLOW / INJECT / ESCALATE
    guard_name: which guard fired (empty on ALLOW)
    guidance: corrective message to inject as the next user-turn (empty on ALLOW)

    Only inspects CLAUDE_ONE replies for the prose-level guards. CLAUDE_CODE
    output is checked separately by _check_cc_false_success after the
    subprocess returns.
    """
    if actor != "CLAUDE_ONE":
        return (_GUARD_ACTION_ALLOW, "", "")

    body = _strip_routing_tag(reply)
    body_lc = body.lower()
    has_to_human = "[to:human]" in (reply or "").lower()
    has_to_cc = "[to:claude_code]" in (reply or "").lower()
    has_done = _re.search(r"\[done\]\s*$", (reply or "").strip(), _re.IGNORECASE) is not None

    fired_guard = ""
    guidance = ""

    # Empty / near-empty reply (1F) — runs first, cheapest check.
    # FIX 3 — also fire for whitespace-only or tag-only replies. `body` here
    # is already the reply with the routing tag stripped, so a reply like
    # "[TO:CLAUDE_CODE]" leaves body empty and falls into this branch with
    # a specific nudge asking for the actual task content.
    if len(body.strip()) == 0:
        fired_guard = "empty_reply"
        guidance = (
            "Your last reply contained only a routing tag (or was empty). "
            "Please provide the task details along with your routing tag. "
            "The receiving actor needs concrete instructions, not just a "
            "delivery address."
        )
    elif len(body) < 30:
        fired_guard = "empty_reply"
        guidance = (
            "Your last reply was empty or near-empty. Continue the build "
            "with concrete progress: either delegate the next step to "
            "Claude Code with [TO:CLAUDE_CODE], or report what you just "
            "verified. Do not stall."
        )

    # Stall (anti-stall, dedups first-list item 1).
    elif any(p in body_lc for p in _STALL_PHRASES):
        fired_guard = "stall"
        guidance = (
            "You wrote something that suggests stopping or pausing. There "
            "is no human to take over — this is an autonomous overnight "
            "build. Continue with the next concrete step. If a real "
            "blocker exists (missing credential, contradictory instructions), "
            "use [TO:HUMAN] explicitly. Otherwise, proceed."
        )

    # Clarification back to user (1A) — only fires if NOT routed to HUMAN
    # (a [TO:HUMAN] reply IS the legitimate way to ask).
    elif not has_to_human and any(p in body_lc for p in _CLARIFICATION_PHRASES):
        fired_guard = "clarification"
        guidance = (
            "Do not ask the user to clarify mid-build. The build document "
            "is the spec. Make the most sensible production-quality "
            "decision and proceed. If you genuinely need a credential or "
            "OAuth flow only the human can complete, end your reply with "
            "[TO:HUMAN]."
        )

    # Self-coding (1B) — Claude One writing implementation code itself
    # instead of delegating. ALLOW if the reply is clearly handing the code
    # off to Claude Code (has [TO:CLAUDE_CODE]).
    elif not has_to_cc:
        for match in _CODE_FENCE_RE.finditer(reply or ""):
            block = match.group(1) or ""
            non_empty = sum(1 for ln in block.splitlines() if ln.strip())
            if non_empty >= _SELF_CODING_MIN_LINES:
                fired_guard = "self_coding"
                guidance = (
                    "You wrote a large code block but did not delegate it "
                    "to Claude Code. You are the coordinator, not the "
                    "builder. Re-issue the request as a [TO:CLAUDE_CODE] "
                    "message describing the file paths, behaviour, and "
                    "verification step — let Claude Code write the code."
                )
                break

    # Premature [DONE] (1C) — declared completion but Claude Code never ran
    # for this doc. We can only judge confidently when there's truly zero
    # CC turns since the doc opened.
    #
    # Earlier this had a "reference / README" exception that allowed [DONE]
    # through when the model said the doc was reference-only. That was too
    # broad — words like "reference" or "readme" appear in the prose of
    # genuine build docs ("the readme says to build X"), and the exception
    # would silently let real build work get skipped. The correct path for
    # a true README/orientation doc is for Claude One to delegate the file
    # save itself to Claude Code (which works fine in practice). Re-prompt
    # if CC didn't run.
    if not fired_guard and has_done:
        cc_turns = _count_cc_turns_for_current_doc(transcript, current_doc_index)
        if cc_turns == 0:
            fired_guard = "premature_done"
            guidance = (
                "You ended with [DONE] but Claude Code has not built "
                "anything for this document yet. Delegate the build to "
                "Claude Code with [TO:CLAUDE_CODE], wait for it to "
                "complete, verify the deliverable, THEN end with [DONE]."
            )

    if not fired_guard:
        return (_GUARD_ACTION_ALLOW, "", "")

    # Escalate after the configured number of consecutive interventions —
    # if the model keeps triggering guards, the human needs to step in.
    if consecutive_interventions >= _MAX_CONSECUTIVE_INTERVENTIONS:
        return (_GUARD_ACTION_ESCALATE, fired_guard, guidance)
    return (_GUARD_ACTION_INJECT, fired_guard, guidance)


def _check_cc_false_success(cc_output: str, project_dir: str) -> list[str]:
    """Scan Claude Code output for "I created X" claims and return paths
    that don't actually exist on disk. Empty list = no false claims.

    Best-effort: only checks paths that look like project-relative or
    absolute file references. Skips URLs, package names, and paths with
    spaces (too ambiguous to verify reliably).
    """
    if not cc_output or not project_dir or not os.path.isdir(project_dir):
        return []
    bad: list[str] = []
    seen: set[str] = set()
    for match in _CC_CLAIM_RE.finditer(cc_output):
        candidate = (match.group(1) or "").strip()
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        # Skip things that aren't plausibly file paths in this project.
        if candidate.startswith(("http://", "https://", "git@")):
            continue
        if "/" not in candidate and "." not in candidate:
            continue
        if os.path.isabs(candidate):
            full = candidate
        else:
            full = os.path.join(project_dir, candidate)
        if not os.path.exists(full):
            bad.append(candidate)
        if len(bad) >= 5:
            break  # don't spam — 5 false claims is enough signal
    return bad


def _check_cc_escaped_paths(cc_output: str, project_dir: str) -> list[str]:
    """3B — return absolute paths CC claims to have written that are OUTSIDE
    `project_dir`. We can't snapshot the entire filesystem, so this scans
    CC's reported "I created/wrote/modified X" lines for absolute paths and
    flags any that don't resolve under the project root.

    Best-effort: only catches paths CC explicitly mentions in output. Paths
    inside `project_dir` (or relative paths, which CC runs against project_dir
    as cwd) are ignored. Returns at most 5 escapes — that's enough signal.
    """
    if not cc_output or not project_dir or not os.path.isdir(project_dir):
        return []
    try:
        root = os.path.realpath(project_dir)
    except OSError:
        return []
    bad: list[str] = []
    seen: set[str] = set()
    for match in _CC_CLAIM_RE.finditer(cc_output):
        candidate = (match.group(1) or "").strip()
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if candidate.startswith(("http://", "https://", "git@")):
            continue
        if not os.path.isabs(candidate):
            continue  # relative paths resolve under project_dir, fine
        try:
            resolved = os.path.realpath(candidate)
        except OSError:
            continue
        # Allow exact root match and anything below it.
        if resolved == root or resolved.startswith(root + os.sep):
            continue
        bad.append(candidate)
        if len(bad) >= 5:
            break
    return bad


async def _advance_doc_index(
    session_id: str,
    docs_state: dict,
    expected_from: int,
    reason: str,
) -> tuple[bool, str]:
    """3D — advance current_index by exactly 1, verifying we didn't skip.

    Reads the session back from the DB after the save and confirms the
    persisted `current_index` is `expected_from + 1`. Any drift (DB still
    at `expected_from`, or jumped past `expected_from + 1`) is logged
    loudly and surfaced to the caller so it can warn the operator.

    Returns (ok, message). On `ok=False`, the in-memory `docs_state` may
    or may not match disk — caller should treat the session as needing
    inspection and probably stop.
    """
    timestamp = _time.time()
    docs = docs_state.get("docs") or []
    target = expected_from + 1
    docs_state["current_index"] = target
    await _save_docs_state(session_id, docs_state)

    # Read-back verification — catches the case where the save silently
    # failed (already-logged warning in _save_docs_state) or where the DB
    # row was modified by something else between write and read.
    try:
        fresh = await db.get_session(session_id)
    except Exception as e:
        logger.error(
            f"[{session_id}] doc-advance read-back failed: {e} — "
            f"unable to verify index moved from {expected_from} to {target}"
        )
        return False, f"read-back error: {e}"
    fresh_state = (fresh or {}).get("docs_state") or {}
    persisted = fresh_state.get("current_index")
    transition_log = (
        f"[{session_id}] doc transition @ ts={timestamp:.0f}: "
        f"{expected_from} -> {persisted} (expected {target}) "
        f"reason={reason!r}"
    )
    if persisted == target:
        logger.info(transition_log)
        # FIX 7 — explicit per-doc counter reset at the transition point.
        # Belt-and-suspenders: _prepare_next_doc also resets these on its
        # status=="pending" branch, but when a doc is advanced via a skip
        # path (reference doc, repeated CC failure, etc.) the next doc may
        # not hit that branch. Resetting here guarantees every doc boundary
        # starts with a clean counter set regardless of the upstream path.
        info = _active.get(session_id)
        if info is not None:
            reset_fields = [
                "cc_doc_failure_attempts",
                "cc_doc_silent_hangs",
                "doc_file_changes_total",
                "doc_git_commits",
                "current_doc_turns",
                "groq_no_count",
                "cc_simplified_attempted",
                "complex_stub_retry_used",
                "time_budget_sent",
            ]
            for f in reset_fields:
                prev = info.get(f, 0)
                info[f] = 0
                if prev:
                    logger.info(
                        f"[{session_id}] FIX 7 reset {f}: {prev} -> 0 "
                        f"at doc transition {expected_from}->{target}"
                    )
        return True, "ok"
    # FIX 10 — DB is source of truth. On memory/DB drift, align in-memory
    # docs_state to the persisted value so subsequent logic doesn't operate
    # on a ghost index, then surface the mismatch to the caller.
    logger.warning(
        f"[{session_id}] FIX 10: doc-index mismatch — in-memory had {target}, "
        f"DB has {persisted}; adopting DB value as truth"
    )
    if isinstance(persisted, int):
        docs_state["current_index"] = persisted
    logger.error(
        f"{transition_log} — doc skip detected! In-memory says {target} "
        f"but DB has {persisted}. {len(docs)} total docs."
    )
    return False, (
        f"Doc index skip: expected {target} after advancing from "
        f"{expected_from}, but DB shows {persisted}."
    )


def _docs_state_default() -> dict:
    return {"docs": [], "current_index": 0, "max_turns_per_doc": MAX_TURNS_PER_DOC}


async def _save_docs_state(session_id: str, docs_state: dict) -> None:
    try:
        await db.update_docs_state(session_id, docs_state)
    except Exception as e:
        logger.warning(f"Failed to persist docs_state for {session_id}: {e}")


async def _collapse_completed_doc_history(
    session_id: str,
    info: dict,
    actor: str,
    completed_filename: str,
) -> None:
    """Collapse a completed doc's conversation into a single
    summary message. Prevents history bloat across docs.
    """
    history = info.get("actor_messages", {}).get(actor) or []
    if len(history) <= 2:
        return
    info["actor_messages"][actor] = []
    logger.info(
        f"[{session_id}] doc-boundary reset: {actor} history "
        f"cleared ({len(history)} msgs dropped) after "
        f"'{completed_filename}' — preserves cache-order invariant"
    )


# FIX 1 — status accuracy rules. When a session reaches ``completed``:
#   • any doc still ``pending``                -> "skipped" + note
#   • any doc still ``running`` / ``building`` -> "skipped" + note
# This is the single source of truth so the dashboard, BUILD-REPORT,
# WHAT-I-BUILT and the SQLite summary all agree on the final picture.
_COMPLETION_PENDING_NOTE = "Not reached before build completed"
_COMPLETION_INFLIGHT_NOTE = "Was in progress when build completed"


def _normalize_completed_docs_state(docs_state: dict) -> tuple[dict, list[dict]]:
    """Rewrite non-terminal doc statuses once the build is ending.

    Returns ``(mutated_docs_state, changes)`` — ``changes`` is a list of
    ``{"filename", "from_status", "to_status", "reason"}`` dicts describing
    every doc whose status was rewritten, so callers can log, Discord-ping
    or add a line to MANUAL-ACTIONS.md. The input dict is mutated in place
    *and* returned for call-site convenience.

    Terminal statuses (verified / skipped / dependency_skipped /
    verification_failed) are left untouched.
    """
    if not isinstance(docs_state, dict):
        return docs_state, []
    docs = docs_state.get("docs") or []
    if not isinstance(docs, list):
        return docs_state, []
    changes: list[dict] = []
    for d in docs:
        if not isinstance(d, dict):
            continue
        status = (d.get("status") or "").lower()
        if status in {"verified", "skipped", "dependency_skipped", "verification_failed"}:
            continue
        if status == "pending":
            d["status"] = "skipped"
            d["skip_reason"] = d.get("skip_reason") or _COMPLETION_PENDING_NOTE
            changes.append({
                "filename": d.get("filename") or "(unknown)",
                "from_status": "pending",
                "to_status": "skipped",
                "reason": _COMPLETION_PENDING_NOTE,
            })
            continue
        if status in {"running", "building", "setup_pending"}:
            d["status"] = "skipped"
            d["skip_reason"] = d.get("skip_reason") or _COMPLETION_INFLIGHT_NOTE
            changes.append({
                "filename": d.get("filename") or "(unknown)",
                "from_status": status,
                "to_status": "skipped",
                "reason": _COMPLETION_INFLIGHT_NOTE,
            })
    return docs_state, changes


async def _apply_completion_normalization(session_id: str) -> list[dict]:
    """Load, normalize, and persist docs_state for a session about to complete.

    Returns the list of status changes so the caller can thread them into
    the build report, WHAT-I-BUILT, and Discord ping without a second read.
    """
    session = await db.get_session(session_id) or {}
    docs_state = session.get("docs_state") or _docs_state_default()
    if not isinstance(docs_state, dict):
        try:
            docs_state = json.loads(docs_state) if docs_state else {}
        except Exception:
            docs_state = {}
    _, changes = _normalize_completed_docs_state(docs_state)
    if changes:
        await _save_docs_state(session_id, docs_state)
        logger.info(
            f"[{session_id}] completion-normalize: rewrote "
            f"{len(changes)} non-terminal doc status(es) to 'skipped'"
        )
    return changes


# ── G19 — error classification ────────────────────────────────────────────
# Every doc-level failure gets classified into one of four buckets. The
# caller decides what to do with each bucket, but the categorisation is
# centralised here so the whole system agrees on what "transient" means.
#
#   transient    — network blip, rate limit, first-token hang. Auto-retry
#                  silently. Never counts against doc failure budget.
#   recoverable  — syntax error, compile failure, missing import. Try a
#                  targeted fix pass before treating as a real failure.
#   degradable   — silent hang, no_progress_after_N_failures, complexity
#                  wall, verification_failed with no fix. Generate a stub
#                  (G4) and mark the doc as "stub" (50% credit).
#   blocking     — missing credential, impossible instruction, user-facing
#                  ambiguity. Pause the session and ping Discord.

_ERROR_CATEGORIES = ("transient", "recoverable", "degradable", "blocking")

# Substring signatures — checked case-insensitively against the reason
# string. First match wins; order matters (narrower patterns first).
_ERROR_SIGNATURES: tuple[tuple[str, str], ...] = (
    # transient — should already have been retried at llm_client level,
    # but if one leaks up we still want to treat it as recoverable not fatal.
    ("connection", "transient"),
    ("timed out", "transient"),
    ("timeout", "transient"),
    ("rate limit", "transient"),
    ("429", "transient"),
    ("503", "transient"),
    # recoverable — something broke but we can likely auto-fix it
    ("syntaxerror", "recoverable"),
    ("indentationerror", "recoverable"),
    ("modulenotfounderror", "recoverable"),
    ("importerror", "recoverable"),
    # blocking — human input required
    ("missing credential", "blocking"),
    ("credential", "blocking"),
    ("api key", "blocking"),
    ("oauth", "blocking"),
    ("permission denied", "blocking"),
    # degradable — loop-level failures where retry didn't help
    ("no_progress", "degradable"),
    ("silent hang", "degradable"),
    ("verification", "degradable"),
    ("dependency_skipped", "degradable"),
    ("deps missing", "degradable"),
    ("complexity", "degradable"),
)


def _classify_error(reason: str | Exception | None) -> dict:
    """Return ``{category, action, reason}`` for any failure signal.

    Accepts either a string reason (from skip_reason / transcript) or an
    Exception. Unclassified failures default to "degradable" — safer than
    "blocking" (doesn't pause the build) and more honest than "transient"
    (doesn't trigger silent retries forever).
    """
    if reason is None:
        return {"category": "degradable", "action": "stub", "reason": "unknown"}
    text = (
        f"{type(reason).__name__}: {reason}"
        if isinstance(reason, Exception)
        else str(reason)
    ).lower()
    for sig, cat in _ERROR_SIGNATURES:
        if sig in text:
            action = {
                "transient": "retry",
                "recoverable": "auto_fix",
                "degradable": "stub",
                "blocking": "pause",
            }[cat]
            return {"category": cat, "action": action, "reason": text[:200]}
    return {
        "category": "degradable",
        "action": "stub",
        "reason": text[:200] or "unclassified",
    }


# ── G4 / G1 — stub generation on terminal failure ─────────────────────────
# Rather than marking a failed doc "skipped" (0% credit, no artefact), we
# write a minimal stub module under ``{project_dir}/stubs/`` and mark the
# doc "stub" (50% credit in the quality gate). This turns every build into
# a deliverable — downstream consumers (tests, other docs) can import the
# stub and the build doesn't cascade-skip on dependencies.

_STUB_SUBDIR = "stubs"
_STUB_PYTHON_TEMPLATE = '''"""Auto-generated stub for {title}.

This module was stubbed because the build could not complete the full
implementation for ``{filename}``. Each function below raises
``NotImplementedError`` with a TODO comment describing what the real
implementation should do.

Generated by Helper Program stub generator (G4).
Reason: {reason}
"""


def stub_entrypoint() -> None:
    """TODO: implement {title}.

    The full build document is at ``{filename}``. Open it, pick one task
    at a time, and replace this stub with the real implementation. Tests
    should import this module and assert that ``stub_entrypoint`` is not
    called once the real code is in place.
    """
    raise NotImplementedError(
        "{title} has not been implemented. See {filename} for the spec."
    )
'''

_STUB_MD_TEMPLATE = """# STUB — {title}

**Status:** Stubbed (not fully built)
**Source doc:** `{filename}`
**Reason:** {reason}

## What you still need to do

- Open `{filename}` and read the build tasks.
- Replace `stubs/{stub_name}.py::stub_entrypoint` with the real
  implementation, one task at a time.
- Delete this STUB-*.md once the real module is in place.

_Stub auto-generated by Helper Program. Quality-gate credit: 50%._
"""


def _stub_module_name(filename: str) -> str:
    """Derive a safe Python module name from a doc filename.

    ``18-soul__split2_theory_of_user.md`` -> ``soul_split2_theory_of_user``.
    """
    base = (filename or "stub").rsplit(".", 1)[0]
    # Drop leading ``NN-`` if present.
    m = _re.match(r"^\d+[-_]", base)
    if m:
        base = base[m.end():]
    # Sanitize.
    safe = _re.sub(r"[^a-zA-Z0-9_]+", "_", base).strip("_").lower() or "stub"
    return safe[:60]


def _generate_stub_for_doc(
    project_dir: str, filename: str, reason: str
) -> dict:
    """Write a Python stub module + STUB-*.md explainer for ``filename``.

    Returns ``{"stub_path", "explainer_path", "module_name", "reason"}`` on
    success, or an empty dict when project_dir is unusable. Never raises —
    a failing stub write is logged but must not block the build.
    """
    if not project_dir:
        return {}
    root = os.path.expanduser(project_dir)
    if not os.path.isdir(root):
        return {}
    try:
        stubs_dir = os.path.join(root, _STUB_SUBDIR)
        os.makedirs(stubs_dir, exist_ok=True)
        mod = _stub_module_name(filename)
        title = filename.rsplit(".", 1)[0].replace("-", " ").replace("_", " ").title()
        stub_path = os.path.join(stubs_dir, f"{mod}.py")
        with open(stub_path, "w", encoding="utf-8") as f:
            f.write(_STUB_PYTHON_TEMPLATE.format(
                title=title, filename=filename, reason=reason or "unspecified",
            ))
        explainer_path = os.path.join(root, f"STUB-{mod}.md")
        with open(explainer_path, "w", encoding="utf-8") as f:
            f.write(_STUB_MD_TEMPLATE.format(
                title=title, filename=filename, reason=reason or "unspecified",
                stub_name=mod,
            ))
        return {
            "stub_path": stub_path,
            "explainer_path": explainer_path,
            "module_name": mod,
            "reason": reason,
        }
    except Exception as e:
        logger.warning(f"stub generation for {filename} failed: {e}")
        return {}


def _promote_skipped_to_stub(
    docs_state: dict, project_dir: str, *, categories_to_promote: tuple[str, ...] = ("degradable",)
) -> list[dict]:
    """Walk the docs_state and promote ``skipped`` docs whose classification
    falls into ``categories_to_promote`` into ``stub`` status, generating
    the stub files on disk.

    Returns the list of promotion records. Callers use this list for
    MANUAL-ACTIONS.md and BUILD-CERTIFICATE.md. Respects split_depth —
    only promotes at max depth (i.e. after the splitter gave up).
    """
    promotions: list[dict] = []
    docs = (docs_state or {}).get("docs") or []
    for d in docs:
        status = (d.get("status") or "").lower()
        if status != "skipped":
            continue
        depth = int(d.get("split_depth", 0) or 0)
        # Only promote at max split depth OR where splitting wasn't
        # attempted (depth 0 with a degradable reason).
        if depth < 3 and not (d.get("skip_reason") or "").startswith("no_progress"):
            continue
        reason = d.get("skip_reason") or "unknown"
        cls = _classify_error(reason)
        if cls["category"] not in categories_to_promote:
            continue
        fn = d.get("filename") or ""
        stub = _generate_stub_for_doc(project_dir, fn, reason)
        if not stub:
            continue
        d["status"] = "stub"
        d["stub_info"] = stub
        promotions.append({
            "filename": fn,
            "reason": reason,
            "classification": cls,
            "stub_module": stub.get("module_name"),
        })
    return promotions


# ── FIX 2 — self-healing completion checks ────────────────────────────────
# A set of safe, deterministic auto-fixes that run just before the build is
# declared complete. Nothing here calls Claude One or Claude Code — mid-
# finalize delegation would re-enter the orchestration loop and isn't worth
# the rate-limit / cost risk. Anything that can't be auto-fixed is surfaced
# via MANUAL-ACTIONS.md and downgrades the quality gate to "needs_attention".

# Bare {VAR} pattern used ONLY on shell scripts — mirrors the fix the user
# has been running by hand. `(?<!\$)` rules out already-correct `${VAR}`.
_BASH_BARE_VAR_RE = _re.compile(r"(?<!\$)\{([A-Z][A-Z0-9_]*)\}")

# .env.example keys that are safe to fill in automatically when missing
# from a project's .env. These are all non-secret config defaults — never
# credentials. Values mirror the jarvis-style conventions documented in
# the earlier FIX 3 for jarvis.
_ENV_SAFE_DEFAULTS: dict[str, str] = {
    "WS_URL": "ws://localhost:8765",
    "UI_HOST": "localhost",
    "UI_PORT": "5173",
    "OLLAMA_BASE_URL": "http://localhost:11434",
    "MAX_RETRIES": "3",
    "PIP_TIMEOUT": "60",
    "PROBE_TIMEOUT": "10",
    "TEST_TIMEOUT": "30",
    "LOG_LEVEL": "INFO",
    "PORT": "3000",
    "HOST": "localhost",
    "NODE_ENV": "development",
    "PYTHONUNBUFFERED": "1",
}


def _syntax_check_python(project_dir: str) -> list[dict]:
    """Walk the project tree, py_compile each .py, collect first-error
    details. Returns a list of ``{"file", "line", "message"}`` dicts. Never
    raises — a broken filesystem yields an empty list.
    """
    import py_compile as _pyc
    errors: list[dict] = []
    if not project_dir:
        return errors
    root = os.path.expanduser(project_dir)
    if not os.path.isdir(root):
        return errors
    try:
        for fp in _audit_iter_files(root, (".py",)):
            try:
                _pyc.compile(fp, doraise=True)
            except _pyc.PyCompileError as e:
                msg = str(e)
                line = 0
                try:
                    # py_compile wraps the underlying SyntaxError; pull the
                    # line number out of its args when present.
                    inner = getattr(e, "exc_value", None)
                    if inner is not None and getattr(inner, "lineno", None):
                        line = int(inner.lineno)
                except Exception:
                    pass
                errors.append({
                    "file": os.path.relpath(fp, root),
                    "line": line,
                    "message": msg.strip().splitlines()[0][:400] if msg else "SyntaxError",
                })
            except Exception:
                continue
    except Exception as e:
        logger.debug(f"syntax-check walk failed for {project_dir}: {e}")
    return errors


def _auto_fix_bash_vars(project_dir: str) -> list[dict]:
    """Find bare ``{VAR}`` in .sh/.bash/.zsh files and rewrite to ``${VAR}``.

    Returns a list of ``{"file", "replacements"}`` dicts. Skips files the
    regex deems clean. Backs nothing up — the git commit at the quality-gate
    stage is the rollback story.
    """
    fixes: list[dict] = []
    if not project_dir:
        return fixes
    root = os.path.expanduser(project_dir)
    if not os.path.isdir(root):
        return fixes
    try:
        for fp in _audit_iter_files(root, (".sh", ".bash", ".zsh", ".ksh")):
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    text = f.read()
            except Exception:
                continue
            if "{" not in text:
                continue
            new_text, count = _BASH_BARE_VAR_RE.subn(r"${\1}", text)
            if count == 0 or new_text == text:
                continue
            try:
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(new_text)
                fixes.append({
                    "file": os.path.relpath(fp, root),
                    "replacements": count,
                })
            except Exception as e:
                logger.warning(f"bash-var auto-fix write failed for {fp}: {e}")
    except Exception as e:
        logger.debug(f"bash-var auto-fix walk failed for {project_dir}: {e}")
    return fixes


def _ensure_env_defaults(project_dir: str) -> dict:
    """Reconcile ``.env`` against ``.env.example``.

    For any key present in ``.env.example`` but missing/empty in ``.env``:
      • if the key is in ``_ENV_SAFE_DEFAULTS`` -> append the default to .env
        and record it under ``added``
      • otherwise -> record under ``missing`` for the quality gate to
        surface as a manual action (it's almost certainly a credential).

    Never raises. Returns ``{"added": [...], "missing": [...], "env_path": str}``.
    """
    result = {"added": [], "missing": [], "env_path": ""}
    if not project_dir:
        return result
    root = os.path.expanduser(project_dir)
    if not os.path.isdir(root):
        return result
    example_path = os.path.join(root, ".env.example")
    env_path = os.path.join(root, ".env")
    result["env_path"] = env_path
    if not os.path.isfile(example_path):
        return result
    try:
        with open(example_path, "r", encoding="utf-8") as f:
            example_lines = f.readlines()
    except Exception:
        return result
    example_keys: list[str] = []
    for ln in example_lines:
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        if "=" not in s:
            continue
        key = s.split("=", 1)[0].strip()
        if key and key not in example_keys:
            example_keys.append(key)
    env_values: dict[str, str] = {}
    if os.path.isfile(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for ln in f:
                    s = ln.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, _, v = s.partition("=")
                    env_values[k.strip()] = v.strip()
        except Exception:
            return result
    to_append: list[str] = []
    for key in example_keys:
        cur = env_values.get(key, "")
        if cur:
            continue
        default = _ENV_SAFE_DEFAULTS.get(key)
        if default is not None:
            to_append.append(f"{key}={default}")
            result["added"].append({"key": key, "value": default})
        else:
            result["missing"].append({"key": key})
    if to_append:
        try:
            with open(env_path, "a", encoding="utf-8") as f:
                f.write("\n# --- Self-heal: default config values ---\n")
                f.write("\n".join(to_append))
                f.write("\n")
        except Exception as e:
            logger.warning(f"env defaults write failed for {env_path}: {e}")
            result["added"] = []  # couldn't actually persist
    return result


# ── FIX 6 — BUILD-CERTIFICATE.md generator ────────────────────────────────
# Static, machine-parseable record written at the moment of completion.
# Sits next to BUILD-REPORT.md and WHAT-I-BUILT.md in the project root.
# The dashboard badge click-through renders this as a modal (FIX 7).

def _render_build_certificate(
    *,
    session: dict,
    stats: dict,
    quality_result: dict,
    self_heal: dict,
    test_result: dict,
    git_commit_result: dict,
) -> str:
    """Render BUILD-CERTIFICATE.md. Returns the markdown string — the caller
    writes it to disk and stores the SHA in the SQLite summary.
    """
    from helper_program import HELPER_PROGRAM_VERSION as _HPV
    name = session.get("name") or "(unnamed)"
    project_dir = session.get("project_dir") or "(unknown)"
    sha = (git_commit_result or {}).get("sha", "") or ""
    short_sha = sha[:10] if sha else "(no git)"
    summary = quality_result.get("summary") or {}
    total = summary.get("total") or 0
    verified = summary.get("verified") or 0
    skipped = summary.get("skipped_total") or 0
    quality_score = quality_result.get("quality_score") or 0
    comp_status = quality_result.get("completion_status") or "complete"
    passing = test_result.get("passing") if test_result.get("ran") else -1
    failing = test_result.get("failing") if test_result.get("ran") else -1
    test_line = (
        f"not detected"
        if not test_result.get("runner")
        else (
            f"{passing} passing / {failing} failing via `{test_result['runner']}`"
            if passing >= 0 and failing >= 0
            else f"ran ({test_result['runner']}) — exit code {test_result.get('exit_code')}"
        )
    )
    from datetime import datetime as _dt
    built_at = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
    elapsed = stats.get("elapsed_human") or "?"
    turns = stats.get("turns") or 0
    cost = stats.get("total_cost_usd") or 0.0
    syntax_errs = len(self_heal.get("syntax_errors") or [])
    env_missing = len(self_heal.get("env_missing") or [])
    bash_fixes = len(self_heal.get("bash_fixes") or [])
    opus_upgrades = int(stats.get("opus_upgrade_count") or 0)
    opus_trail = stats.get("opus_upgrade_trail") or []
    stubs = summary.get("stub") or 0
    coord_cost = float(stats.get("coordination_cost_usd") or 0.0)
    verif_cost = float(stats.get("verification_cost_usd") or 0.0)
    anal_cost = float(stats.get("analysis_cost_usd") or 0.0)
    cache_ratio = float(stats.get("cache_hit_ratio") or 0.0)
    cache_pct = round(cache_ratio * 100.0)

    emoji = {
        "complete": "✅",
        "partial": "⚠️",
        "needs_attention": "🔧",
    }.get(comp_status, "ℹ️")

    lines = [
        "# BUILD CERTIFICATE",
        "",
        f"**Project:** {name}  ",
        f"**Folder:** `{project_dir}`  ",
        f"**Built at:** {built_at}  ",
        f"**Helper Program version:** v{_HPV}",
        "",
        f"## Outcome {emoji} {comp_status.upper()} — {quality_score}% quality score",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Docs total | {total} |",
        f"| Docs verified | {verified} |",
        f"| Docs stubbed (G4, 50% credit) | {stubs} |",
        f"| Docs skipped | {skipped} |",
        f"| Turns | {turns} |",
        f"| Elapsed | {elapsed} |",
        f"| Cost | ${cost:.2f} |",
        f"| Cost — coordination | ${coord_cost:.2f} |",
        f"| Cost — verification | ${verif_cost:.2f} |",
        f"| Cost — analysis | ${anal_cost:.2f} |",
        f"| Cache hit ratio | {cache_pct}% |",
        f"| Opus auto-upgrades (G10) | {opus_upgrades}/3 |",
        f"| Tests | {test_line} |",
        f"| Self-heal: syntax errors remaining | {syntax_errs} |",
        f"| Self-heal: bash files auto-fixed | {bash_fixes} |",
        f"| Self-heal: .env keys still missing | {env_missing} |",
        f"| Final git commit | `{short_sha}` |",
        "",
    ]
    if opus_trail:
        lines.append("## Opus upgrades (G10)")
        lines.append("")
        for t in opus_trail:
            lines.append(
                f"- `{t.get('filename') or '?'}` → {t.get('model')} "
                f"({t.get('reason') or ''})"
            )
        lines.append("")

    # COMPLIANCE 2 — per-doc compliance table from docs_state. Rendered
    # straight from the stored compliance records so retries / restarts
    # still surface the latest scores.
    docs_state = (session or {}).get("docs_state") or {}
    if isinstance(docs_state, str):
        try:
            docs_state = json.loads(docs_state)
        except Exception:
            docs_state = {}
    docs_for_compliance = (docs_state or {}).get("docs") or []
    compliance_rows = []
    scored = []
    for d in docs_for_compliance:
        comp = d.get("compliance") or {}
        if not comp:
            continue
        score = int(comp.get("score") or 0)
        scored.append(score)
        badge = (
            "\u2705"  # green check
            if score >= 85
            else ("\u26A0\ufe0f" if score >= 60 else "\u274c")
        )
        review = " \u2014 **manual review**" if score < 70 else ""
        missing = ", ".join(
            (comp.get("missing_required") or [])[:3]
        ) or "—"
        scope_add = len(comp.get("scope_additions") or [])
        compliance_rows.append(
            f"| {badge} | `{d.get('filename','?')}` | {score}% | "
            f"{missing}{review} | {scope_add} |"
        )
    if compliance_rows:
        overall = (
            int(round(sum(scored) / len(scored))) if scored else 0
        )
        lines.append(f"## Compliance — {overall}% overall")
        lines.append("")
        lines.append(
            "| | Doc | Score | Missing required | Scope additions |"
        )
        lines.append("| - | --- | --- | --- | --- |")
        lines.extend(compliance_rows)
        lines.append("")
        lines.append(
            "_Score < 70% flagged for manual review. Scope-additions list "
            "is rendered per-doc above; full list appears in BUILD-REPORT.md._"
        )
        lines.append("")

    notes = quality_result.get("notes") or []
    if notes:
        lines.append("## Quality gate notes")
        lines.append("")
        for n in notes:
            lines.append(f"- {n}")
        lines.append("")
    lines.append("---")
    lines.append("")
    lines.append(f"_Built autonomously by Helper Program v{_HPV}._")
    lines.append("")
    return "\n".join(lines)


# ── FIX 5 — post-build test run ───────────────────────────────────────────
# Bounded, best-effort test invocation. Times out aggressively — a build's
# test suite hanging can't block BUILD-COMPLETE. Results land in
# WHAT-I-BUILT.md and the SQLite summary.

_POST_BUILD_TEST_TIMEOUT_SECONDS = 180


def _detect_test_runner(project_dir: str) -> str | None:
    """Pick the right runner. pytest beats npm test when both are present —
    historically Python test suites have been faster and more stable.
    """
    if not project_dir:
        return None
    root = os.path.expanduser(project_dir)
    if not os.path.isdir(root):
        return None
    # pytest: either pyproject.toml mentions it or there's a tests/ dir.
    pyproject = os.path.join(root, "pyproject.toml")
    has_pytest = False
    if os.path.isfile(pyproject):
        try:
            with open(pyproject, "r", encoding="utf-8") as f:
                pt = f.read().lower()
            if "pytest" in pt:
                has_pytest = True
        except Exception:
            pass
    if not has_pytest:
        if os.path.isdir(os.path.join(root, "tests")) or os.path.isdir(
            os.path.join(root, "test")
        ):
            has_pytest = True
    if has_pytest:
        return "pytest"
    pkg = os.path.join(root, "package.json")
    if os.path.isfile(pkg):
        try:
            with open(pkg, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
            scripts = (data.get("scripts") or {})
            if "test" in scripts:
                return "npm"
        except Exception:
            pass
    return None


def _parse_pytest_summary(text: str) -> tuple[int, int]:
    """Extract (passing, failing) from a pytest tail. Handles the common
    ``N passed``, ``M failed``, ``K errors`` tokens; treats errors as fails.
    """
    if not text:
        return 0, 0
    import re as _re2
    passing = 0
    failing = 0
    m = _re2.search(r"(\d+)\s+passed", text)
    if m:
        passing = int(m.group(1))
    for kw in ("failed", "errors", "error"):
        m = _re2.search(r"(\d+)\s+" + kw, text)
        if m:
            failing += int(m.group(1))
    return passing, failing


def _parse_npm_test_summary(text: str) -> tuple[int, int]:
    """Extract (passing, failing) from Jest/Vitest output. Falls back to a
    ``Tests: N passed, M failed`` search.
    """
    if not text:
        return 0, 0
    import re as _re2
    passing = 0
    failing = 0
    m = _re2.search(r"Tests:.*?(\d+)\s+passed", text, _re2.DOTALL)
    if m:
        passing = int(m.group(1))
    m = _re2.search(r"Tests:.*?(\d+)\s+failed", text, _re2.DOTALL)
    if m:
        failing = int(m.group(1))
    if passing == 0 and failing == 0:
        # Fallback — per-line pytest-style summary.
        return _parse_pytest_summary(text)
    return passing, failing


def _run_post_build_tests(project_dir: str) -> dict:
    """Run the detected test suite once. Returns:
      {"runner", "passing", "failing", "stdout_tail", "ran", "exit_code",
       "timed_out"}.

    Output is truncated to 2000 chars so it's safe for BUILD-REPORT / Discord.
    """
    result = {
        "runner": "", "passing": -1, "failing": -1,
        "stdout_tail": "", "ran": False, "exit_code": -1, "timed_out": False,
    }
    runner = _detect_test_runner(project_dir)
    if not runner:
        return result
    root = os.path.expanduser(project_dir)
    import subprocess as _sp
    if runner == "pytest":
        cmd = ["python3", "-m", "pytest", "--tb=short", "-q", "--maxfail=20"]
    elif runner == "npm":
        cmd = ["npm", "test", "--silent"]
    else:
        return result
    result["runner"] = runner
    try:
        proc = _sp.run(
            cmd, cwd=root,
            capture_output=True, text=True,
            timeout=_POST_BUILD_TEST_TIMEOUT_SECONDS,
        )
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        result["exit_code"] = proc.returncode
        result["ran"] = True
    except _sp.TimeoutExpired as e:
        out = ((e.stdout or b"") + b"\n" + (e.stderr or b"")).decode(
            "utf-8", errors="replace"
        )
        result["timed_out"] = True
        result["ran"] = True
    except FileNotFoundError:
        out = ""
        result["ran"] = False
    except Exception as e:
        logger.warning(f"post-build tests crashed: {e}")
        return result
    # Trim to a tail the dashboard / BUILD-REPORT can embed safely.
    tail = out[-2000:] if out else ""
    result["stdout_tail"] = tail
    if runner == "pytest":
        result["passing"], result["failing"] = _parse_pytest_summary(out)
    else:
        result["passing"], result["failing"] = _parse_npm_test_summary(out)
    return result


# ── FIX 3 — build quality gate ────────────────────────────────────────────
# Classifies a finished build as one of:
#   "complete"         — low-friction ship, dashboard shows ✅
#   "partial"          — too many failure skips (> _QUALITY_SKIP_FAIL_RATIO)
#   "needs_attention"  — self-heal found syntax errors or core-file gaps
# The caller persists this into sessions.completion_status (FIX 8) and uses
# it to render the dashboard badge (FIX 7) and route the Discord ping.

_QUALITY_SKIP_FAIL_RATIO = 0.40
_CORE_PROJECT_FILES = (
    "README.md", "pyproject.toml", "package.json", ".env.example",
)


def _summarize_doc_statuses(docs_state: dict) -> dict:
    """Count docs by terminal status for the quality gate + WHAT-I-BUILT.

    Returns ``{"total", "verified", "skipped_failure", "dependency_skipped",
    "verification_failed", "skipped_total", "inflight", "pending"}``. The
    ``skipped_failure`` bucket excludes ``dependency_skipped`` so the gate
    can tell "real failures" from "cascade skips from real failures".
    """
    out = {
        "total": 0, "verified": 0, "skipped_failure": 0,
        "dependency_skipped": 0, "verification_failed": 0,
        "skipped_total": 0, "inflight": 0, "pending": 0,
        "stub": 0,
    }
    for d in (docs_state or {}).get("docs") or []:
        if not isinstance(d, dict):
            continue
        out["total"] += 1
        s = (d.get("status") or "").lower()
        if s == "verified":
            out["verified"] += 1
        elif s == "stub":
            # G4: stubs are a partial success — the file exists with a
            # documented NotImplementedError, and counts at 50% credit in
            # _compute_quality_score. They're not skipped.
            out["stub"] += 1
        elif s == "dependency_skipped":
            out["dependency_skipped"] += 1
            out["skipped_total"] += 1
        elif s == "skipped":
            out["skipped_failure"] += 1
            out["skipped_total"] += 1
        elif s == "verification_failed":
            out["verification_failed"] += 1
        elif s in {"running", "building", "setup_pending"}:
            out["inflight"] += 1
        elif s == "pending":
            out["pending"] += 1
    return out


def _check_core_project_files(project_dir: str) -> list[str]:
    """List of ``_CORE_PROJECT_FILES`` missing under ``project_dir``.

    Neither ``pyproject.toml`` nor ``package.json`` alone is required —
    only one of the two is flagged missing when *both* are absent (a
    Python-only project doesn't need ``package.json``). README.md and
    .env.example are always expected.
    """
    if not project_dir:
        return []
    root = os.path.expanduser(project_dir)
    if not os.path.isdir(root):
        return []
    missing: list[str] = []
    has_pyproject = os.path.isfile(os.path.join(root, "pyproject.toml"))
    has_package = os.path.isfile(os.path.join(root, "package.json"))
    for fname in ("README.md", ".env.example"):
        if not os.path.isfile(os.path.join(root, fname)):
            missing.append(fname)
    if not has_pyproject and not has_package:
        missing.append("pyproject.toml or package.json")
    return missing


def _ensure_final_git_commit(
    project_dir: str,
    session_name: str,
    self_heal_result: dict,
) -> dict:
    """If self-heal modified anything and git is initialised, commit it so
    the certificate's SHA points at a known-good tree. Best-effort — never
    raises.

    Returns ``{"committed": bool, "sha": str, "reason": str}``. ``reason``
    carries the no-op explanation ("not a git repo", "no changes", ...).
    """
    out = {"committed": False, "sha": "", "reason": ""}
    if not project_dir:
        out["reason"] = "no project_dir"
        return out
    root = os.path.expanduser(project_dir)
    if not os.path.isdir(os.path.join(root, ".git")):
        out["reason"] = "not a git repo"
        return out
    import subprocess as _sp
    # Decide whether anything changed. --porcelain stays empty when clean.
    try:
        status = _sp.run(
            ["git", "status", "--porcelain"],
            cwd=root, capture_output=True, text=True, timeout=10,
        )
    except Exception as e:
        out["reason"] = f"git status failed: {e}"
        return out
    dirty = bool((status.stdout or "").strip())
    if dirty:
        bash_n = len(self_heal_result.get("bash_fixes") or [])
        env_n = len(self_heal_result.get("env_added") or [])
        msg = (
            f"self-heal: {bash_n} bash-var fix(es), "
            f"{env_n} .env default(s) [{session_name or 'helper-program'}]"
        )
        try:
            _sp.run(["git", "add", "-A"], cwd=root, timeout=10, check=False)
            _sp.run(
                ["git", "commit", "-m", msg, "--no-verify"],
                cwd=root, timeout=15, check=False,
                capture_output=True, text=True,
            )
        except Exception as e:
            out["reason"] = f"git commit failed: {e}"
            return out
    try:
        sha = _sp.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root, capture_output=True, text=True, timeout=5,
        )
        out["sha"] = (sha.stdout or "").strip()
    except Exception:
        pass
    if dirty and out["sha"]:
        out["committed"] = True
        out["reason"] = "committed self-heal changes"
    elif not dirty:
        out["reason"] = "no changes to commit"
    return out


def _compute_quality_score(summary: dict, self_heal: dict, core_missing: list[str]) -> int:
    """Derive a 0..100 integer for the badge + SQLite summary.

    Base score is ``verified / total`` (100% = all docs verified). Penalties:
      -5 per core-file missing
      -3 per syntax error (capped at -15)
      -2 per env_missing credential slot (capped at -10)
    dependency_skipped docs don't penalise the ratio — the *cause* skip
    already did.
    """
    total = summary.get("total") or 0
    if total <= 0:
        return 0
    verified = summary.get("verified") or 0
    # G4: stubs count at 50% credit — they're present and documented but
    # not implemented.
    stubbed = summary.get("stub") or 0
    credit = float(verified) + 0.5 * float(stubbed)
    base = int(round(100.0 * credit / total))
    penalty = 0
    penalty += 5 * len(core_missing or [])
    penalty += min(15, 3 * len(self_heal.get("syntax_errors") or []))
    penalty += min(10, 2 * len(self_heal.get("env_missing") or []))
    return max(0, min(100, base - penalty))


def _run_quality_gate(
    docs_state: dict,
    project_dir: str,
    self_heal: dict,
    core_missing: list[str],
) -> dict:
    """Classify the build. Returns ``{completion_status, quality_score,
    skip_ratio, summary, notes}``. ``notes`` is a list of short strings the
    caller appends to MANUAL-ACTIONS / WHAT-I-BUILT.
    """
    summary = _summarize_doc_statuses(docs_state)
    total = summary["total"] or 0
    failure_skips = summary["skipped_failure"] + summary["verification_failed"]
    skip_ratio = (failure_skips / total) if total else 0.0
    quality = _compute_quality_score(summary, self_heal, core_missing)

    notes: list[str] = []
    if core_missing:
        notes.append(
            "Core file(s) missing from project root: " + ", ".join(core_missing)
        )
    if self_heal.get("syntax_errors"):
        notes.append(
            f"{len(self_heal['syntax_errors'])} Python file(s) still fail "
            "`python3 -m py_compile` — see MANUAL-ACTIONS.md"
        )
    if self_heal.get("env_missing"):
        notes.append(
            f"{len(self_heal['env_missing'])} .env key(s) from .env.example "
            "need manual values (likely credentials)"
        )
    if self_heal.get("bash_fixes"):
        notes.append(
            f"Auto-fixed bare ``{{VAR}}`` -> ``${{VAR}}`` in "
            f"{len(self_heal['bash_fixes'])} shell script(s)"
        )

    if self_heal.get("syntax_errors") or core_missing:
        completion_status = "needs_attention"
    elif total > 0 and skip_ratio > _QUALITY_SKIP_FAIL_RATIO:
        completion_status = "partial"
    else:
        completion_status = "complete"

    return {
        "completion_status": completion_status,
        "quality_score": quality,
        "skip_ratio": skip_ratio,
        "summary": summary,
        "notes": notes,
    }


_CHECKLIST_ENV_EXAMPLE_STUB = (
    "# .env.example — minimum stub auto-generated by the pre-completion\n"
    "# checklist because no .env.example existed. Populate with real keys\n"
    "# your project needs before distribution.\n"
    "PORT=3000\n"
    "HOST=localhost\n"
    "LOG_LEVEL=INFO\n"
)


# ── Dependency version validation (pyproject.toml / requirements.txt) ─────
# Extracts name + lower-bound version from a spec line. Matches common forms:
#   "pkg"
#   "pkg>=1.2.3"
#   "pkg>=1.2.3,<2"
#   "pkg[extras]>=1.2.3"
#   "pkg ~= 1.2"
#   "pkg==1.2.3"
# Group 1: package name (PEP 508). Group 2: operator. Group 3: version.
import re as _re_deps
_DEP_SPEC_RE = _re_deps.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)"
    r"(?:\s*\[[^\]]+\])?"            # optional extras
    r"(?:\s*(>=|==|~=|>)\s*"
    r"([0-9][0-9A-Za-z.\-+!]*)"
    r")?"
)


async def _pypi_latest_version(
    client,  # type: ignore[no-untyped-def]
    pkg: str,
    timeout: float = 5.0,
) -> str | None:
    """Return the newest version listed on PyPI for ``pkg`` or None.

    Queries the public JSON index — no auth, no pip subprocess. Returns None
    on 404 (package not published), network error, or malformed payload.
    """
    if not pkg:
        return None
    safe = pkg.strip()
    # PyPI names normalise case-insensitively and treat `_` / `-` / `.` as
    # equivalent — the JSON endpoint handles these aliases itself, so just
    # pass the raw name through.
    url = f"https://pypi.org/pypi/{safe}/json"
    try:
        r = await client.get(url, timeout=timeout)
    except Exception:
        return None
    if r.status_code != 200:
        return None
    try:
        data = r.json() or {}
    except Exception:
        return None
    info = data.get("info") or {}
    latest = (info.get("version") or "").strip()
    if latest:
        return latest
    releases = data.get("releases") or {}
    if not releases:
        return None
    # Fall back to the highest version in the releases map (only used when
    # ``info.version`` is blank, which is rare).
    try:
        from packaging.version import Version, InvalidVersion  # type: ignore

        best = None
        for v in releases.keys():
            try:
                ver = Version(v)
            except InvalidVersion:
                continue
            if best is None or ver > best:
                best = ver
        return str(best) if best is not None else None
    except Exception:
        # No `packaging` available — pick lexicographically max as a last resort.
        try:
            return sorted(releases.keys())[-1]
        except Exception:
            return None


def _version_gt(a: str, b: str) -> bool:
    """Return True when ``a`` is strictly greater than ``b`` under PEP 440.

    Falls back to tuple-of-ints comparison when ``packaging`` is missing —
    close enough for "is 0.0.12 > 0.0.10" style checks even if it chokes on
    pre-release tags.
    """
    try:
        from packaging.version import Version, InvalidVersion  # type: ignore

        try:
            return Version(a) > Version(b)
        except InvalidVersion:
            pass
    except Exception:
        pass
    # Fallback: coerce numeric components, ignore dev/rc/post tags.
    def _parse(s: str) -> tuple:
        out = []
        for part in _re_deps.split(r"[.\-+]", s):
            m = _re_deps.match(r"^(\d+)", part)
            if not m:
                break
            out.append(int(m.group(1)))
        return tuple(out)
    return _parse(a) > _parse(b)


def _parse_pyproject_dependencies(path: str) -> list[dict]:
    """Return a list of ``{raw, name, op, version}`` dicts for every entry
    in ``[project].dependencies``. Non-parseable lines yield
    ``{raw, name:"", op:"", version:""}`` so the caller can skip them.
    """
    items: list[dict] = []
    if not path or not os.path.isfile(path):
        return items
    try:
        import tomllib  # type: ignore  # stdlib on 3.11+
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except Exception as e:
        logger.debug(f"pyproject parse failed for {path}: {e}")
        return items
    deps = (data.get("project") or {}).get("dependencies") or []
    for raw in deps:
        if not isinstance(raw, str):
            continue
        m = _DEP_SPEC_RE.match(raw)
        if not m:
            items.append({"raw": raw, "name": "", "op": "", "version": ""})
            continue
        items.append({
            "raw": raw,
            "name": m.group(1) or "",
            "op": m.group(2) or "",
            "version": m.group(3) or "",
        })
    return items


def _parse_requirements_txt(path: str) -> list[dict]:
    """Same shape as ``_parse_pyproject_dependencies`` but for plain
    requirements.txt. Skips blank lines and ``#`` comments.
    """
    items: list[dict] = []
    if not path or not os.path.isfile(path):
        return items
    try:
        with open(path, "r", encoding="utf-8") as f:
            for ln in f:
                s = ln.strip()
                if not s or s.startswith("#") or s.startswith("-"):
                    continue
                m = _DEP_SPEC_RE.match(s)
                if not m:
                    items.append({"raw": s, "name": "", "op": "", "version": ""})
                    continue
                items.append({
                    "raw": s,
                    "name": m.group(1) or "",
                    "op": m.group(2) or "",
                    "version": m.group(3) or "",
                })
    except Exception as e:
        logger.debug(f"requirements.txt parse failed for {path}: {e}")
    return items


def _rewrite_dep_in_pyproject(path: str, old_raw: str, new_raw: str) -> bool:
    """Surgical text replace of ``old_raw`` with ``new_raw`` inside the
    ``[project].dependencies`` array. Preserves all comments, quoting, and
    ordering. Returns True on success.
    """
    if not path or not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except Exception:
        return False
    # Look for the full quoted string — ``"pkg>=x"`` — so we don't collide
    # with a substring in a comment or elsewhere.
    candidates = [
        f'"{old_raw}"',
        f"'{old_raw}'",
    ]
    replacement = None
    original = None
    for q in candidates:
        if q in text:
            original = q
            replacement = q[0] + new_raw + q[-1]
            break
    if original is None or replacement is None:
        return False
    new_text = text.replace(original, replacement, 1)
    if new_text == text:
        return False
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(new_text)
    except Exception:
        return False
    return True


def _rewrite_dep_in_requirements_txt(path: str, old_raw: str, new_raw: str) -> bool:
    """Line-oriented rewrite for requirements.txt."""
    if not path or not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception:
        return False
    replaced = False
    for i, ln in enumerate(lines):
        if ln.strip() == old_raw:
            # preserve trailing newline shape
            nl = "\n" if ln.endswith("\n") else ""
            lines[i] = new_raw + nl
            replaced = True
            break
    if not replaced:
        return False
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(lines)
    except Exception:
        return False
    return True


def _locate_project_venv_python(project_dir: str) -> str:
    """Return a venv Python interpreter path when one exists beneath the
    project, else an empty string. Tries ``.venv`` then ``venv``.
    """
    if not project_dir:
        return ""
    root = os.path.expanduser(project_dir)
    for name in (".venv", "venv", "env"):
        p = os.path.join(root, name, "bin", "python")
        if os.path.isfile(p):
            return p
    return ""


def _run_pip_install_verify(project_dir: str, timeout: int = 600) -> dict:
    """Run ``pip install -e .`` in the project's venv (if one exists) to
    confirm the rewritten pyproject.toml resolves. Returns
    ``{ran: bool, passed: bool, stderr_tail: str}``. Does not create a venv
    — if none exists, returns ``{ran: False}``.
    """
    out = {"ran": False, "passed": False, "stderr_tail": ""}
    if not project_dir:
        return out
    root = os.path.expanduser(project_dir)
    py = _locate_project_venv_python(root)
    if not py:
        return out
    # Only bother running when there's an installable project root.
    if not (
        os.path.isfile(os.path.join(root, "pyproject.toml"))
        or os.path.isfile(os.path.join(root, "setup.py"))
    ):
        return out
    out["ran"] = True
    import subprocess as _sp
    try:
        res = _sp.run(
            [py, "-m", "pip", "install", "-e", ".", "--quiet"],
            cwd=root, capture_output=True, text=True, timeout=timeout,
        )
        out["passed"] = (res.returncode == 0)
        if res.returncode != 0:
            tail = (res.stderr or res.stdout or "").strip().splitlines()
            out["stderr_tail"] = "\n".join(tail[-20:])[:2000]
    except Exception as e:
        out["stderr_tail"] = f"pip install crashed: {e}"
    return out


async def _validate_and_fix_dep_versions(
    session_id: str,
    project_dir: str,
) -> dict:
    """PERMANENT — for each dep in pyproject.toml / requirements.txt, check
    that the lower-bound version (``>=X`` or ``==X``) actually exists on
    PyPI. If the spec requires a version newer than the latest available,
    rewrite the spec to target the latest. Returns:

      {"updated":   [{file, name, old, new}, ...],
       "missing":   [{name}, ...],        # package not on PyPI at all
       "pip_install": {"ran": bool, "passed": bool, "stderr_tail": str},
       "queried":   int,
       "errors":    [str]}

    Never raises. If PyPI is unreachable, ``queried`` will be 0 and no
    rewrites happen — this is a soft check, not a hard gate.
    """
    result = {
        "updated": [],
        "missing": [],
        "pip_install": {"ran": False, "passed": False, "stderr_tail": ""},
        "queried": 0,
        "errors": [],
    }
    if not project_dir:
        return result
    root = os.path.expanduser(project_dir)
    if not os.path.isdir(root):
        return result

    pyproject_path = os.path.join(root, "pyproject.toml")
    req_path = os.path.join(root, "requirements.txt")

    specs: list[tuple[str, dict]] = []  # (source_path, parsed_dep)
    for dep in _parse_pyproject_dependencies(pyproject_path):
        if dep.get("name"):
            specs.append((pyproject_path, dep))
    for dep in _parse_requirements_txt(req_path):
        if dep.get("name"):
            specs.append((req_path, dep))
    if not specs:
        return result

    try:
        import httpx  # type: ignore
    except Exception as e:
        result["errors"].append(f"httpx missing: {e}")
        return result

    # De-dupe queries by package name — same package can appear in both files.
    unique_pkgs: dict[str, str | None] = {}
    for _, dep in specs:
        unique_pkgs.setdefault(dep["name"], None)

    any_rewrite = False
    async with httpx.AsyncClient(timeout=10.0) as client:
        # Resolve latest versions (bounded concurrency isn't needed for <100
        # packages; PyPI is fine with a burst from a single host).
        for pkg in list(unique_pkgs.keys()):
            try:
                latest = await _pypi_latest_version(client, pkg)
            except Exception as e:
                result["errors"].append(f"{pkg}: {e}")
                latest = None
            unique_pkgs[pkg] = latest
            result["queried"] += 1
            if latest is None:
                result["missing"].append({"name": pkg})

        # Compare + rewrite specs whose pinned version exceeds latest.
        for source_path, dep in specs:
            name = dep["name"]
            op = dep["op"]
            pinned = dep["version"]
            latest = unique_pkgs.get(name)
            if not latest or not pinned or op not in (">=", "==", "~="):
                continue
            if not _version_gt(pinned, latest):
                continue
            # Spec references a version that doesn't exist. Rewrite to
            # ``>=latest`` (lossy relative to an `==` pin, but any hard pin
            # to a nonexistent version is already wrong — no good fix).
            new_spec = f"{name}>={latest}"
            old_raw = dep["raw"]
            ok = False
            if source_path.endswith("pyproject.toml"):
                ok = _rewrite_dep_in_pyproject(source_path, old_raw, new_spec)
            elif source_path.endswith("requirements.txt"):
                ok = _rewrite_dep_in_requirements_txt(
                    source_path, old_raw, new_spec,
                )
            if ok:
                any_rewrite = True
                entry = {
                    "file": os.path.basename(source_path),
                    "name": name,
                    "old": old_raw,
                    "new": new_spec,
                }
                result["updated"].append(entry)
                logger.info(
                    f"[{session_id}] dep-version fix: {name} "
                    f"{pinned} -> {latest} in {entry['file']}"
                )
            else:
                result["errors"].append(
                    f"{name}: could not rewrite {old_raw!r} in "
                    f"{os.path.basename(source_path)}"
                )

    # If anything was rewritten, confirm the install still resolves. Best-
    # effort — skipped when there's no project venv.
    if any_rewrite:
        pip_out = _run_pip_install_verify(project_dir)
        result["pip_install"] = pip_out
        if pip_out.get("ran") and not pip_out.get("passed"):
            logger.warning(
                f"[{session_id}] pip install post-fix FAILED: "
                f"{pip_out.get('stderr_tail')}"
            )
    return result


def _has_real_git_commit(project_dir: str) -> bool:
    """Return True when git log shows at least one non-checkpoint commit.

    A 'real' commit is any commit whose message does NOT start with
    ``checkpoint`` / ``self-heal`` / ``wip`` (case-insensitive). The helper
    never raises — absence of git or an empty history both yield False.
    """
    if not project_dir:
        return False
    root = os.path.expanduser(project_dir)
    if not os.path.isdir(os.path.join(root, ".git")):
        return False
    import subprocess as _sp
    try:
        out = _sp.run(
            ["git", "log", "--pretty=%s", "-n", "50"],
            cwd=root, capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return False
    if out.returncode != 0:
        return False
    for raw in (out.stdout or "").splitlines():
        s = raw.strip().lower()
        if not s:
            continue
        if s.startswith(("checkpoint", "self-heal", "wip", "auto-checkpoint")):
            continue
        return True
    return False


def _empty_files_in_project_root(project_dir: str) -> list[str]:
    """Return relative names of 0-byte files in the project root (top level).

    Dotfiles + .gitkeep + .gitignore are excluded — they're legitimately
    empty. Only the top level is scanned; deeper empties are not the
    checklist's concern.
    """
    empties: list[str] = []
    if not project_dir:
        return empties
    root = os.path.expanduser(project_dir)
    if not os.path.isdir(root):
        return empties
    try:
        for name in os.listdir(root):
            if name.startswith(".") or name == ".gitkeep":
                continue
            p = os.path.join(root, name)
            if not os.path.isfile(p):
                continue
            try:
                if os.path.getsize(p) == 0:
                    empties.append(name)
            except Exception:
                continue
    except Exception:
        pass
    return empties


async def _pre_completion_checklist(
    session_id: str,
    session_name: str,
    project_dir: str,
    self_heal: dict,
    git_commit_result: dict,
    wib_md: str,
    api_key: str,
) -> dict:
    """PERMANENT FIX 3 — gate ``build_complete`` on six invariants:

      (a) py_compile passes on every .py file
      (b) README.md exists
      (c) .env.example exists
      (d) at least one real (non-checkpoint) git commit exists
      (e) no 0-byte files in the project root
      (f) every pinned Python dep resolves to a version that actually
          exists on PyPI (rewrites phantom ``>=X`` specs to the current
          latest, then re-runs ``pip install -e .`` in the project venv
          to confirm)

    For each failing check, attempt one auto-fix pass, then re-verify.
    Returns ``{"passed": bool, "checks": {name: bool}, "failures": [str],
    "fixes_applied": [str], "dep_versions": {...}}``. Never raises.
    """
    out = {
        "passed": False,
        "checks": {},
        "failures": [],
        "fixes_applied": [],
        "dep_versions": {},
    }
    if not project_dir:
        out["failures"].append("no project_dir")
        return out
    root = os.path.expanduser(project_dir)
    if not os.path.isdir(root):
        out["failures"].append(f"project_dir missing: {root}")
        return out

    async def _run_all_checks() -> dict:
        checks: dict[str, bool] = {}
        # (a) syntax
        try:
            errs = _syntax_check_python(root)
        except Exception:
            errs = []
        checks["syntax_clean"] = len(errs) == 0
        # (b) README.md
        checks["readme_exists"] = os.path.isfile(os.path.join(root, "README.md"))
        # (c) .env.example
        checks["env_example_exists"] = os.path.isfile(os.path.join(root, ".env.example"))
        # (d) real git commit
        checks["real_git_commit"] = _has_real_git_commit(root)
        # (e) no 0-byte files in project root
        empties = _empty_files_in_project_root(root)
        checks["no_empty_root_files"] = len(empties) == 0
        checks["_empty_files"] = empties  # private detail for logging
        return checks

    checks = await _run_all_checks()

    # ── Auto-fix pass ─────────────────────────────────────────────────
    # (a) Syntax — re-delegate to CC. self_heal already tried; one more
    # pass here is the last chance.
    if not checks["syntax_clean"]:
        try:
            errs = _syntax_check_python(root)
            if errs:
                await _heal_syntax_errors_via_cc(
                    session_id, root, errs, max_attempts=1,
                )
                out["fixes_applied"].append("retry syntax heal")
        except Exception as e:
            logger.warning(f"[{session_id}] checklist: syntax retry crashed: {e}")

    # (b) README — call the ensure helper again.
    if not checks["readme_exists"]:
        try:
            p = await _ensure_readme_md(
                session_id=session_id,
                session_name=session_name,
                project_dir=root,
                wib_md=wib_md,
                api_key=api_key,
            )
            if p:
                out["fixes_applied"].append("generated README.md")
        except Exception as e:
            logger.warning(f"[{session_id}] checklist: README ensure crashed: {e}")

    # (c) .env.example — drop a minimal stub if missing entirely.
    if not checks["env_example_exists"]:
        try:
            example_path = os.path.join(root, ".env.example")
            with open(example_path, "w", encoding="utf-8") as f:
                f.write(_CHECKLIST_ENV_EXAMPLE_STUB)
            out["fixes_applied"].append("wrote minimal .env.example stub")
        except Exception as e:
            logger.warning(f"[{session_id}] checklist: .env.example write failed: {e}")

    # (d) Real commit — if git repo exists but no real commit, create one.
    if not checks["real_git_commit"]:
        import subprocess as _sp
        try:
            git_dir = os.path.join(root, ".git")
            if not os.path.isdir(git_dir):
                # init the repo so the session's artifacts are captured at all.
                _sp.run(["git", "init"], cwd=root, timeout=10, check=False,
                        capture_output=True, text=True)
                # Best-effort identity so the commit doesn't fail on fresh boxes.
                _sp.run(["git", "config", "user.email", "helper-program@local"],
                        cwd=root, timeout=5, check=False)
                _sp.run(["git", "config", "user.name", "Helper Program"],
                        cwd=root, timeout=5, check=False)
                out["fixes_applied"].append("git init")
            _sp.run(["git", "add", "-A"], cwd=root, timeout=10, check=False)
            msg = f"Build: {session_name or 'helper-program'}"
            _sp.run(
                ["git", "commit", "-m", msg, "--no-verify", "--allow-empty"],
                cwd=root, timeout=15, check=False,
                capture_output=True, text=True,
            )
            out["fixes_applied"].append("created initial real commit")
        except Exception as e:
            logger.warning(f"[{session_id}] checklist: git-commit fix failed: {e}")

    # (e) Empty root files — delete them. They're almost always placeholders
    # the build forgot to fill in, and a 0-byte .py file is guaranteed to
    # confuse downstream tooling.
    if not checks["no_empty_root_files"]:
        for name in checks.get("_empty_files") or []:
            try:
                os.remove(os.path.join(root, name))
                out["fixes_applied"].append(f"removed empty {name}")
            except Exception as e:
                logger.warning(
                    f"[{session_id}] checklist: could not remove empty {name}: {e}"
                )

    # (f) Dependency version validation — always run when a pyproject.toml
    # or requirements.txt exists. Catches the classic "builder hallucinated
    # a version higher than what exists on PyPI" problem (e.g.
    # ``lightning-whisper-mlx>=0.0.12`` when only 0.0.10 is published).
    has_pyproject = os.path.isfile(os.path.join(root, "pyproject.toml"))
    has_requirements = os.path.isfile(os.path.join(root, "requirements.txt"))
    if has_pyproject or has_requirements:
        try:
            dep_result = await _validate_and_fix_dep_versions(session_id, root)
            out["dep_versions"] = dep_result
            for upd in dep_result.get("updated") or []:
                out["fixes_applied"].append(
                    f"pypi-version: {upd['name']} {upd['old']} -> {upd['new']} "
                    f"in {upd['file']}"
                )
            if dep_result.get("missing"):
                # Not published on PyPI — dropped into MANUAL-ACTIONS.md at
                # the call site (this helper doesn't own that write).
                missing_names = [m["name"] for m in dep_result["missing"]]
                logger.warning(
                    f"[{session_id}] dep-version: not on PyPI: "
                    f"{', '.join(missing_names[:10])}"
                )
            pip_out = dep_result.get("pip_install") or {}
            if pip_out.get("ran") and not pip_out.get("passed"):
                logger.warning(
                    f"[{session_id}] dep-version: pip install -e . failed "
                    f"after rewrite — see MANUAL-ACTIONS.md"
                )
        except Exception as e:
            logger.warning(
                f"[{session_id}] checklist: dep version validation crashed: {e}"
            )

    # Re-check after auto-fix pass.
    checks = await _run_all_checks()
    empties_final = checks.pop("_empty_files", [])
    out["checks"] = checks

    # Dep-version check: passes when no deps point at missing versions AND
    # (if we re-ran pip install) the install actually succeeded.
    dep_result = out.get("dep_versions") or {}
    dep_missing = dep_result.get("missing") or []
    dep_pip = dep_result.get("pip_install") or {}
    dep_clean = (
        not dep_missing
        and (not dep_pip.get("ran") or dep_pip.get("passed"))
    )
    checks["dep_versions_valid"] = dep_clean
    out["checks"] = checks

    failures: list[str] = []
    if not checks["syntax_clean"]:
        failures.append("Python syntax errors remain after heal")
    if not checks["readme_exists"]:
        failures.append("README.md missing")
    if not checks["env_example_exists"]:
        failures.append(".env.example missing")
    if not checks["real_git_commit"]:
        failures.append("no real git commit")
    if not checks["no_empty_root_files"]:
        failures.append(
            "empty files in project root: " + ", ".join(empties_final[:5])
        )
    if not checks["dep_versions_valid"]:
        if dep_missing:
            failures.append(
                "deps not published on PyPI: "
                + ", ".join(m["name"] for m in dep_missing[:5])
            )
        if dep_pip.get("ran") and not dep_pip.get("passed"):
            failures.append(
                "pip install -e . failed after version rewrite"
            )
    out["failures"] = failures
    out["passed"] = not failures
    logger.info(
        f"[{session_id}] pre-completion checklist: passed={out['passed']} "
        f"checks={checks} fixes={out['fixes_applied']}"
    )
    return out


def _render_static_readme(session_name: str, wib_md: str, project_dir: str) -> str:
    """Static README fallback. Used when Haiku is unreachable or the API
    key is missing. Keeps the structure the user asked for — What is this,
    Requirements, Installation, How to run, Project structure — but derives
    content from WHAT-I-BUILT.md and a top-level `ls` so the file is at
    least useful instead of boilerplate.
    """
    root = os.path.expanduser(project_dir or "")
    top = []
    try:
        for name in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            if name.startswith("."):
                continue
            p = os.path.join(root, name)
            top.append(f"- `{name}/`" if os.path.isdir(p) else f"- `{name}`")
    except Exception:
        pass
    top_block = "\n".join(top[:40]) or "_(empty)_"

    # Pull the first non-heading paragraph from WHAT-I-BUILT as the synopsis.
    synopsis = ""
    for ln in (wib_md or "").splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or s.startswith(">"):
            continue
        synopsis = s
        break
    if not synopsis:
        synopsis = f"Project generated by Helper Program: {session_name or '(unnamed build)'}."

    has_requirements_txt = os.path.isfile(os.path.join(root, "requirements.txt"))
    has_pyproject = os.path.isfile(os.path.join(root, "pyproject.toml"))
    has_package_json = os.path.isfile(os.path.join(root, "package.json"))
    has_dockerfile = os.path.isfile(os.path.join(root, "Dockerfile"))
    has_makefile = os.path.isfile(os.path.join(root, "Makefile"))
    has_main_py = os.path.isfile(os.path.join(root, "main.py"))
    has_app_py = os.path.isfile(os.path.join(root, "app.py"))

    requirements = []
    if has_requirements_txt or has_pyproject:
        requirements.append("- Python 3.10+")
    if has_package_json:
        requirements.append("- Node.js 18+")
    if has_dockerfile:
        requirements.append("- Docker (optional — see `Dockerfile`)")
    if not requirements:
        requirements.append("- See individual modules for runtime requirements.")

    install_steps = []
    if has_requirements_txt:
        install_steps.append("```bash\npip install -r requirements.txt\n```")
    if has_pyproject:
        install_steps.append("```bash\npip install -e .\n```")
    if has_package_json:
        install_steps.append("```bash\nnpm install\n```")
    if not install_steps:
        install_steps.append("_(no standard installer detected — inspect the tree below)_")

    run_steps = []
    if has_makefile:
        run_steps.append("```bash\nmake run\n```")
    if has_main_py:
        run_steps.append("```bash\npython main.py\n```")
    elif has_app_py:
        run_steps.append("```bash\npython app.py\n```")
    if has_package_json:
        run_steps.append("```bash\nnpm start\n```")
    if not run_steps:
        run_steps.append("_(no standard entrypoint detected — see `WHAT-I-BUILT.md` for details)_")

    return (
        f"# {session_name or 'Project'}\n\n"
        "## What is this\n\n"
        f"{synopsis}\n\n"
        "See `WHAT-I-BUILT.md` for a full plain-English description of what "
        "this build produced, and `BUILD-REPORT.md` for the technical summary.\n\n"
        "## Requirements\n\n"
        + "\n".join(requirements)
        + "\n\n"
        "## Installation\n\n"
        + "\n\n".join(install_steps)
        + "\n\n"
        "## How to run\n\n"
        + "\n\n".join(run_steps)
        + "\n\n"
        "Configuration values (API keys, hosts, ports) live in `.env` — copy "
        "`.env.example` to `.env` and fill in any values flagged in "
        "`MANUAL-ACTIONS.md`.\n\n"
        "## Project structure\n\n"
        f"{top_block}\n\n"
        "_(README auto-generated by Helper Program — static fallback. "
        "Regenerate with your own content once you've reviewed the build.)_\n"
    )


async def _ensure_readme_md(
    session_id: str,
    session_name: str,
    project_dir: str,
    wib_md: str,
    api_key: str,
) -> str:
    """PERMANENT FIX 2 — write README.md when absent.

    Returns the path written (empty string when project_dir is missing or a
    README already exists / write fails). Uses Haiku to generate a
    developer-friendly README from WHAT-I-BUILT.md; falls back to a static
    template when Haiku is unavailable or errors.
    """
    if not project_dir:
        return ""
    root = os.path.expanduser(project_dir)
    if not os.path.isdir(root):
        return ""
    readme_path = os.path.join(root, "README.md")
    # Respect an existing README — never overwrite user content.
    if os.path.isfile(readme_path):
        try:
            sz = os.path.getsize(readme_path)
        except Exception:
            sz = 1
        if sz > 0:
            return readme_path

    md: str = ""
    if api_key and wib_md:
        try:
            prompt = (
                "You are writing the README.md for a project that was just "
                "generated by an autonomous build pipeline. Use the "
                "WHAT-I-BUILT.md content below as your source of truth. "
                "Write a concise, developer-facing README in GitHub-flavoured "
                "markdown with EXACTLY these top-level sections, in order:\n\n"
                "# <project name>\n"
                "## What is this\n"
                "## Requirements\n"
                "## Installation\n"
                "## How to run\n"
                "## Project structure\n\n"
                "Rules:\n"
                "- Start with a single H1 using the project name.\n"
                "- Each section should be 2–6 lines — no filler.\n"
                "- Use fenced code blocks for any shell commands.\n"
                "- Do NOT invent commands or files that aren't in the source.\n"
                "- Do NOT add sections beyond the five listed above.\n"
                "- Do NOT wrap the output in triple backticks — emit raw markdown.\n\n"
                f"Project name: {session_name or '(unnamed)'}\n\n"
                "WHAT-I-BUILT.md source:\n"
                "---\n"
                f"{wib_md[:8000]}\n"
                "---\n"
            )
            reply, _usage = await send_message(
                actor="README_GEN",
                messages=[{"role": "user", "content": prompt}],
                system_prompt=(
                    "You are a senior technical writer. Produce tight, "
                    "accurate READMEs that match the structure requested "
                    "exactly. No marketing copy."
                ),
                api_key=api_key,
                model=HAIKU_MODEL,
                session_id=session_id,
                category="analysis",
            )
            reply = (reply or "").strip()
            # Guardrail: reject anything that doesn't start with '#'.
            if reply.startswith("#"):
                md = reply
            else:
                logger.warning(
                    f"[{session_id}] README gen: reply lacks H1 — falling back"
                )
        except Exception as e:
            logger.warning(f"[{session_id}] README gen (Haiku) failed: {e}")

    if not md:
        md = _render_static_readme(session_name, wib_md or "", project_dir)

    try:
        with open(readme_path, "w", encoding="utf-8") as f:
            f.write(md if md.endswith("\n") else md + "\n")
    except Exception as e:
        logger.warning(f"[{session_id}] README write failed: {e}")
        return ""
    return readme_path


def _render_syntax_heal_prompt(errors: list[dict], attempt: int, max_attempts: int) -> str:
    """Short, focused prompt for Claude Code to fix Python syntax errors.

    Kept deterministic — no freeform 'please also' wording that tempts CC to
    refactor unrelated code. Lists each error with file:line + the first
    message line, then asks for a surgical fix.
    """
    lines = []
    for e in errors[:40]:
        fp = e.get("file", "?")
        ln = e.get("line", 0) or "?"
        msg = (e.get("message") or "SyntaxError").strip()
        lines.append(f"- `{fp}` (line {ln}): {msg}")
    error_block = "\n".join(lines) if lines else "- (no specifics captured)"
    return (
        f"PERMANENT FIX 1 — Pre-completion syntax heal (attempt {attempt}/{max_attempts}).\n\n"
        "The build pipeline detected Python syntax errors. The build cannot "
        "be marked complete until every .py file compiles. Fix them now.\n\n"
        "Errors:\n"
        f"{error_block}\n\n"
        "Rules:\n"
        "- Read each affected file, identify the broken construct, edit it surgically.\n"
        "- Do NOT delete files. Do NOT rename things. Do NOT refactor unrelated code.\n"
        "- Do NOT add new features or tests.\n"
        "- Preserve existing behaviour; only make the file parseable.\n"
        "- After your edits, every .py file must pass `python -m py_compile`.\n"
        "Respond briefly with a one-line summary of what you fixed."
    )


async def _heal_syntax_errors_via_cc(
    session_id: str,
    project_dir: str,
    errors: list[dict],
    max_attempts: int = 3,
) -> dict:
    """PERMANENT FIX 1 — delegate syntax-error fixes to Claude Code, retry
    up to ``max_attempts`` times. Returns:

      {"attempts": int, "healed": int, "remaining": [{file,line,message}, ...]}

    Never raises. If CC is unavailable or every attempt fails, ``remaining``
    is the final (possibly still non-empty) error list — the caller surfaces
    those in MANUAL-ACTIONS.md.
    """
    outcome = {"attempts": 0, "healed": 0, "remaining": list(errors or [])}
    if not errors:
        return outcome
    if not project_dir:
        return outcome
    expanded = os.path.expanduser(project_dir)
    if not os.path.isdir(expanded):
        return outcome

    initial_count = len(errors)
    current_errors = list(errors)
    for attempt in range(1, max_attempts + 1):
        outcome["attempts"] = attempt
        prompt = _render_syntax_heal_prompt(current_errors, attempt, max_attempts)
        logger.info(
            f"[{session_id}] syntax-heal attempt {attempt}/{max_attempts}: "
            f"{len(current_errors)} error(s), delegating to Claude Code"
        )
        try:
            cc_out = await run_claude_code(
                prompt=prompt,
                project_dir=expanded,
                timeout=600,        # 10-min wall cap per attempt
                idle_timeout=180,   # 3-min idle cap — syntax fixes are tiny
            )
            if not (cc_out or {}).get("success"):
                logger.warning(
                    f"[{session_id}] syntax-heal attempt {attempt}: CC returned "
                    f"non-success — {(cc_out or {}).get('error', '?')}"
                )
        except ClaudeCodeError as e:
            logger.warning(
                f"[{session_id}] syntax-heal attempt {attempt}: CC error: {e}"
            )
        except Exception as e:
            logger.warning(
                f"[{session_id}] syntax-heal attempt {attempt}: unexpected: {e}"
            )

        # Re-check after each attempt regardless of CC exit code — the edits
        # may have landed even when the CLI reported an error.
        try:
            current_errors = _syntax_check_python(expanded)
        except Exception as e:
            logger.warning(
                f"[{session_id}] syntax-heal recheck crashed: {e}"
            )
            break
        logger.info(
            f"[{session_id}] syntax-heal attempt {attempt}: "
            f"{len(current_errors)} error(s) remain"
        )
        if not current_errors:
            break

    outcome["remaining"] = current_errors
    outcome["healed"] = max(0, initial_count - len(current_errors))
    return outcome


async def _self_heal_before_complete(session_id: str, project_dir: str) -> dict:
    """Run the safe auto-heal pass. Returns a structured result dict the
    completion pipeline threads into the quality gate, BUILD-REPORT,
    WHAT-I-BUILT, MANUAL-ACTIONS, and the Discord summary.

    The dict shape is stable — downstream consumers can rely on these keys:
      {"syntax_errors": [{file, line, message}, ...],      # REMAINING after heal
       "syntax_heal":   {attempts, healed, initial_count}, # PERMANENT FIX 1
       "bash_fixes":    [{file, replacements}, ...],
       "env_added":     [{key, value}, ...],
       "env_missing":   [{key}, ...],
       "ran_at":        float_epoch}
    """
    result = {
        "syntax_errors": [],
        "syntax_heal": {"attempts": 0, "healed": 0, "initial_count": 0},
        "bash_fixes": [],
        "env_added": [],
        "env_missing": [],
        "ran_at": _time.time(),
    }
    if not project_dir:
        return result
    try:
        initial_errors = _syntax_check_python(project_dir)
    except Exception as e:
        logger.warning(f"[{session_id}] self-heal: syntax check failed: {e}")
        initial_errors = []
    result["syntax_heal"]["initial_count"] = len(initial_errors)
    # PERMANENT FIX 1 — if there are any syntax errors, delegate to Claude
    # Code and retry up to 3 times. The result's ``syntax_errors`` field is
    # the post-heal list — empty means clean.
    if initial_errors:
        try:
            heal = await _heal_syntax_errors_via_cc(
                session_id, project_dir, initial_errors, max_attempts=3,
            )
            result["syntax_heal"]["attempts"] = heal.get("attempts", 0)
            result["syntax_heal"]["healed"] = heal.get("healed", 0)
            result["syntax_errors"] = heal.get("remaining") or []
        except Exception as e:
            logger.warning(f"[{session_id}] self-heal: syntax heal crashed: {e}")
            result["syntax_errors"] = initial_errors
    else:
        result["syntax_errors"] = []
    try:
        result["bash_fixes"] = _auto_fix_bash_vars(project_dir)
    except Exception as e:
        logger.warning(f"[{session_id}] self-heal: bash auto-fix failed: {e}")
    try:
        env_res = _ensure_env_defaults(project_dir)
        result["env_added"] = env_res.get("added") or []
        result["env_missing"] = env_res.get("missing") or []
    except Exception as e:
        logger.warning(f"[{session_id}] self-heal: env defaults check failed: {e}")
    logger.info(
        f"[{session_id}] self-heal: syntax_errors={len(result['syntax_errors'])} "
        f"(healed {result['syntax_heal']['healed']}/{result['syntax_heal']['initial_count']} "
        f"in {result['syntax_heal']['attempts']} attempt(s)) "
        f"bash_fixes={len(result['bash_fixes'])} "
        f"env_added={len(result['env_added'])} env_missing={len(result['env_missing'])}"
    )
    return result


# ── Stuck-doc detection & force-skip ──────────────────────────────────────
# Permanent RESUME fix: if the current doc has been sitting in "running" /
# "building" for too long with no forward progress (either the main loop
# died, or it's wedged on a CC subprocess / LLM call), clicking RESUME
# should automatically force-skip it and advance the index. Never requires
# manual DB intervention.

def _coerce_docs_state(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            return json.loads(raw)
        except Exception:
            return {}
    return {}


def _is_current_doc_stuck(
    session: dict | None,
    info: dict | None,
    threshold_seconds: int = 300,
) -> bool:
    """Return True when the current doc looks stuck.

    Definition of stuck:
      • The persisted current doc has status ``running`` or ``building``, AND
      • Either the main loop is not in ``_active`` at all (definitely wedged
        or crashed) OR the in-memory ``doc_started_at`` is older than
        ``threshold_seconds``.
    """
    if not session:
        return False
    docs_state = _coerce_docs_state(session.get("docs_state"))
    docs = docs_state.get("docs") or []
    ci = int(docs_state.get("current_index") or 0)
    target = None
    if 0 <= ci < len(docs):
        target = docs[ci]
    if not target or (target.get("status") or "").lower() not in ("running", "building"):
        # Fall back to scanning for any orphaned running/building doc — the
        # index may point at something else while a previous doc was left mid-run.
        for d in docs:
            if (d.get("status") or "").lower() in ("running", "building"):
                target = d
                break
        else:
            return False
    # Persisted doc is running. If the loop isn't active, it can't make progress.
    if info is None:
        return True
    started = info.get("doc_started_at")
    if not started:
        return False
    try:
        return (_time.time() - float(started)) > float(threshold_seconds)
    except Exception:
        return False


async def _force_skip_current_doc(
    session_id: str,
    reason: str = "stuck",
) -> dict | None:
    """Mark the current running/building doc as ``skipped``, advance
    ``current_index`` to the next pending doc, persist, and emit. Returns a
    small dict describing what was skipped, or ``None`` when nothing was
    eligible.
    """
    session = await db.get_session(session_id)
    if session is None:
        return None
    docs_state = _coerce_docs_state(session.get("docs_state"))
    docs = docs_state.get("docs") or []
    if not docs:
        return None
    ci = int(docs_state.get("current_index") or 0)

    skipped_idx: int | None = None
    skipped_name: str | None = None

    # Primary target: whatever current_index points at, if it's running/building.
    if 0 <= ci < len(docs) and (docs[ci].get("status") or "").lower() in ("running", "building"):
        docs[ci]["status"] = "skipped"
        docs[ci]["skip_reason"] = reason
        skipped_idx = ci
        skipped_name = docs[ci].get("filename")
    else:
        # Fallback: clean up any other running/building doc.
        for i, d in enumerate(docs):
            if (d.get("status") or "").lower() in ("running", "building"):
                d["status"] = "skipped"
                d["skip_reason"] = reason
                skipped_idx = i
                skipped_name = d.get("filename")
                break

    if skipped_idx is None:
        return None

    # Advance current_index to the next pending doc (wrap forward, then from start).
    new_ci = ci
    found = False
    for i in range(skipped_idx + 1, len(docs)):
        if (docs[i].get("status") or "").lower() == "pending":
            new_ci = i
            found = True
            break
    if not found:
        for i in range(0, len(docs)):
            if (docs[i].get("status") or "").lower() == "pending":
                new_ci = i
                found = True
                break
    if not found:
        # No pending docs left — leave index at the skipped one; build-complete
        # gate will pick it up on the next loop tick.
        new_ci = skipped_idx

    docs_state["docs"] = docs
    docs_state["current_index"] = new_ci
    await _save_docs_state(session_id, docs_state)

    logger.warning(
        f"[{session_id}] force-skipped stuck doc[{skipped_idx}] "
        f"'{skipped_name}' (reason={reason}); advanced current_index -> {new_ci}"
    )

    # Reset in-memory per-doc counters so the next doc starts clean.
    info = _active.get(session_id)
    if info is not None:
        info["doc_started_at"] = _time.time()
        info["cc_doc_silent_hangs"] = 0
        info["cc_doc_failure_attempts"] = 0
        info["cc_simplified_attempted"] = False
        info["complex_stub_retry_used"] = False
        info["cc_needs_decomposition"] = False
        info["time_budget_sent"] = False

    await _emit(session_id, {
        "event": "doc_force_skipped",
        "doc_index": skipped_idx,
        "filename": skipped_name,
        "reason": reason,
        "new_current_index": new_ci,
    })

    # Cascade: any doc depending on the one we just skipped is now unreachable.
    try:
        cascaded = _cascade_dependency_skips(docs_state, [skipped_name] if skipped_name else [])
        if cascaded:
            await _save_docs_state(session_id, docs_state)
            logger.warning(
                f"[{session_id}] cascade after force-skip: "
                f"{len(cascaded)} dependent doc(s) marked dependency_skipped: "
                f"{', '.join(cascaded)[:200]}"
            )
            await _emit(session_id, {
                "event": "dependency_cascade_skipped",
                "trigger": skipped_name,
                "cascaded": cascaded,
            })
    except Exception as e:
        logger.warning(f"[{session_id}] cascade after force-skip failed: {e}")

    return {
        "skipped_idx": skipped_idx,
        "skipped_name": skipped_name,
        "new_current_index": new_ci,
        "reason": reason,
    }


# ── Dependency integrity: map, cascade, pre-doc health check ─────────────
# Goal: make every build robust against "one doc fails, everything after it
# silently corrupts". Before building we scan each doc to identify which of
# the session's OTHER docs it references. That map drives:
#   • Cascade on skip → dependents auto-mark as ``dependency_skipped``.
#   • Pre-doc health check → never start a doc whose deps aren't met.
#   • Context injection → each doc's opening prompt sees what its deps built.
#   • Multi-part splits → part_N+1 automatically depends on part_N.
#   • Final/acceptance docs → get a project-state summary + skipped-docs list
#     prepended so they always produce a useful output, gaps and all.

# Keywords that mark a doc as "final" / "acceptance" — these get special
# treatment (state summary, graceful degradation over skipped deps).
_FINAL_DOC_KEYWORDS: tuple[str, ...] = (
    "acceptance",
    "final",
    "validation",
    "testing",
    "report",
    "backup",
)


def _is_final_doc(filename: str) -> bool:
    fn = (filename or "").lower()
    return any(k in fn for k in _FINAL_DOC_KEYWORDS)


def _dep_map(docs_state: dict) -> dict:
    dm = docs_state.get("dependency_map")
    return dm if isinstance(dm, dict) else {}


def _doc_by_name(docs: list[dict], name: str) -> dict | None:
    for d in docs:
        if (d.get("filename") or "") == name:
            return d
    return None


def _all_doc_names(docs: list[dict]) -> list[str]:
    return [d.get("filename") or "" for d in docs if d.get("filename")]


def _multipart_split_deps(docs: list[dict]) -> dict[str, list[str]]:
    """Compute doc_name → [predecessor_name] for every auto-split group.

    PART 4: if a doc was split into N parts, part_{k+1} depends on part_k.
    Each part carries ``split_of`` (original doc filename) and ``split_seq``
    (1-indexed). Parts without ``split_seq`` (legacy) fall back to ``order``.
    """
    groups: dict[str, list[dict]] = {}
    for d in docs:
        gid = d.get("split_of")
        if gid:
            groups.setdefault(gid, []).append(d)
    out: dict[str, list[str]] = {}
    for gid, parts in groups.items():
        parts.sort(key=lambda d: (d.get("split_seq") or d.get("order") or 0))
        for i in range(1, len(parts)):
            nm = parts[i].get("filename") or ""
            prev_nm = parts[i - 1].get("filename") or ""
            if nm and prev_nm:
                out.setdefault(nm, []).append(prev_nm)
    return out


async def _ensure_dependency_map(
    session_id: str,
    docs_state: dict,
    *,
    groq_key: str,
    groq_model: str,
) -> dict:
    """Build (once per session) the full {doc_name: [deps]} map.

    Idempotent — the map is persisted under ``docs_state["dependency_map"]``
    and a ``dependency_map_built: True`` flag guards re-entry. Safe to call
    on every doc transition; only the first call does real work.
    """
    if docs_state.get("dependency_map_built"):
        # Always re-merge multi-part split deps in case new splits were added
        # after the initial build.
        dm = _dep_map(docs_state)
        mp = _multipart_split_deps(docs_state.get("docs") or [])
        changed = False
        for nm, deps in mp.items():
            existing = dm.get(nm) or []
            for dep in deps:
                if dep not in existing:
                    existing.append(dep)
                    changed = True
            dm[nm] = existing
        if changed:
            docs_state["dependency_map"] = dm
            await _save_docs_state(session_id, docs_state)
        return dm

    docs = docs_state.get("docs") or []
    names = _all_doc_names(docs)
    dep_map: dict[str, list[str]] = {}

    for d in docs:
        nm = d.get("filename") or ""
        if not nm:
            continue
        text = _read_doc_text(d.get("path", "")) or ""
        others = [n for n in names if n != nm]
        try:
            deps = await groq_manager.scan_doc_dependencies(
                text, others, api_key=groq_key, model=groq_model, timeout=10.0
            )
        except Exception as e:
            logger.warning(
                f"[{session_id}] dep scan failed for '{nm}': {e} — assuming no deps"
            )
            deps = []
        if deps:
            dep_map[nm] = deps

    # Merge multi-part split deps.
    for nm, deps in _multipart_split_deps(docs).items():
        existing = dep_map.get(nm) or []
        for dep in deps:
            if dep not in existing:
                existing.append(dep)
        dep_map[nm] = existing

    docs_state["dependency_map"] = dep_map
    docs_state["dependency_map_built"] = True
    await _save_docs_state(session_id, docs_state)

    logger.info(
        f"[{session_id}] dependency_map built: "
        f"{sum(len(v) for v in dep_map.values())} edges across "
        f"{len(dep_map)} doc(s)"
    )
    await _emit(session_id, {
        "event": "dependency_map_built",
        "edges": sum(len(v) for v in dep_map.values()),
        "nodes": len(dep_map),
    })

    # FIX 5 — circular dependency resolution. Detect cycles once the full
    # dep map is in place, pick a stable "seed" (alphabetically-first name
    # in each cycle), and pre-generate stubs for the cycle's non-seed
    # members so the seed can build against something real. The non-seed
    # members later get the REAL seed to build against.
    try:
        cycles = _detect_dep_cycles(docs_state)
        if cycles:
            sess = await db.get_session(session_id) or {}
            project_dir = sess.get("project_dir") or ""
            seeded: list[dict] = []
            for cycle in cycles:
                if len(cycle) < 2:
                    continue
                seed = cycle[0]  # alphabetical — matches _cycle_seed_for
                for nm in cycle[1:]:
                    if not project_dir:
                        break
                    stub = _generate_stub_for_doc(
                        project_dir, nm,
                        f"cycle-break stub: built so seed '{seed}' can compile",
                    )
                    if stub:
                        seeded.append({"cycle": cycle, "seed": seed, "stub_for": nm})
                logger.warning(
                    f"[{session_id}] FIX 5: dep cycle {cycle} — "
                    f"seed='{seed}', stubbing {len(cycle) - 1} partner(s)"
                )
            if seeded:
                await _emit(session_id, {
                    "event": "dep_cycles_resolved",
                    "cycles": [{"cycle": s["cycle"], "seed": s["seed"], "stub_for": s["stub_for"]} for s in seeded],
                })
    except Exception as _cyc_e:
        logger.warning(f"[{session_id}] FIX 5 cycle resolution skipped: {_cyc_e}")

    # FIX 10 — pre-build stub injection. Walk every edge in dep_map and
    # for each dep that references something the session CANNOT or WILL
    # NOT build, pre-generate a stub module so downstream docs have a
    # real thing to import. "Will not build" = referenced name is not in
    # the docs list (external reference), or the matching doc is already
    # in a terminal non-verified status (skipped / dependency_skipped /
    # verification_failed / stub). Safe on re-runs — _generate_stub_for_doc
    # overwrites with the same template.
    try:
        sess = await db.get_session(session_id) or {}
        project_dir = sess.get("project_dir") or ""
        if project_dir:
            docs = docs_state.get("docs") or []
            name_to_doc = {d.get("filename"): d for d in docs if d.get("filename")}
            terminal_bad = {"skipped", "dependency_skipped", "verification_failed"}
            stubbed_names: list[str] = []
            for src, deps in dep_map.items():
                for dep in deps:
                    # Already stubbed? Skip — cycle-break or earlier pass
                    # handled it.
                    dep_doc = name_to_doc.get(dep)
                    needs_stub = False
                    if dep_doc is None:
                        # External reference — session doesn't own it.
                        needs_stub = True
                        reason = (
                            f"pre-build stub: referenced by '{src}' but "
                            f"no session doc produces '{dep}'"
                        )
                    else:
                        status = (dep_doc.get("status") or "").lower()
                        if status in terminal_bad:
                            needs_stub = True
                            reason = (
                                f"pre-build stub: '{dep}' is {status} "
                                f"but needed by '{src}'"
                            )
                    if not needs_stub:
                        continue
                    if dep in stubbed_names:
                        continue
                    stub = _generate_stub_for_doc(project_dir, dep, reason)
                    if not stub:
                        continue
                    stubbed_names.append(dep)
                    # If the dep IS in the session and we just stubbed it,
                    # flip its status to `stub` and record stub_info so
                    # later passes see it as "resolved enough".
                    if dep_doc is not None:
                        dep_doc["status"] = "stub"
                        dep_doc["stub_info"] = stub
                        dep_doc.setdefault("skip_reason", reason)
            if stubbed_names:
                await _save_docs_state(session_id, docs_state)
                logger.warning(
                    f"[{session_id}] FIX 10: pre-build stubbed "
                    f"{len(stubbed_names)} missing-or-failing dep(s): "
                    f"{', '.join(stubbed_names[:20])}"
                )
                await _emit(session_id, {
                    "event": "pre_build_stubs_injected",
                    "count": len(stubbed_names),
                    "names": stubbed_names[:50],
                })
    except Exception as _fix10_e:
        logger.warning(f"[{session_id}] FIX 10 pre-build stub injection skipped: {_fix10_e}")

    return dep_map


def _cascade_dependency_skips(
    docs_state: dict,
    newly_skipped_names: list[str],
) -> list[str]:
    """Mark every doc whose dependency was just skipped as ``dependency_skipped``
    (transitively). Mutates ``docs_state["docs"]`` in place. Returns the list
    of newly-cascaded doc names. Caller is responsible for persisting.
    """
    if not newly_skipped_names:
        return []
    docs = docs_state.get("docs") or []
    dm = _dep_map(docs_state)
    bad = {n for n in newly_skipped_names if n}
    cascaded: list[str] = []
    # Fixed-point — re-scan until nothing new is added.
    changed = True
    while changed:
        changed = False
        for d in docs:
            nm = d.get("filename") or ""
            cur = (d.get("status") or "").lower()
            if not nm or cur in ("skipped", "dependency_skipped", "verified"):
                continue
            deps = dm.get(nm) or []
            hit = [dep for dep in deps if dep in bad]
            if hit:
                d["status"] = "dependency_skipped"
                d["skip_reason"] = f"dependency_skipped: {', '.join(hit)[:200]}"
                cascaded.append(nm)
                bad.add(nm)
                changed = True
    return cascaded


def _detect_dep_cycles(docs_state: dict) -> list[list[str]]:
    """FIX 5 — return a list of dependency cycles found in docs_state's
    dep_map. Each cycle is a list of filenames that form a closed loop
    (``[A, B]`` for A↔B; ``[A, B, C]`` for A→B→C→A). A doc only appears in
    one returned cycle (we pick the shortest SCC member ordering).

    Pure function; never raises.
    """
    dm = _dep_map(docs_state) or {}
    if not dm:
        return []
    # Tarjan's SCC, small-enough graphs that the recursive form is fine.
    index_counter = [0]
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlinks: dict[str, int] = {}
    result: list[list[str]] = []

    def strongconnect(v: str) -> None:
        indices[v] = index_counter[0]
        lowlinks[v] = index_counter[0]
        index_counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in dm.get(v) or []:
            if w not in dm:
                # Edge points outside the dep_map (unknown doc) — treat as
                # a leaf, no recursion.
                continue
            if w not in indices:
                strongconnect(w)
                lowlinks[v] = min(lowlinks[v], lowlinks[w])
            elif w in on_stack:
                lowlinks[v] = min(lowlinks[v], indices[w])
        if lowlinks[v] == indices[v]:
            scc: list[str] = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                scc.append(w)
                if w == v:
                    break
            # A single-node SCC is only a cycle if the node depends on itself.
            if len(scc) > 1 or (len(scc) == 1 and scc[0] in (dm.get(scc[0]) or [])):
                result.append(sorted(scc))

    try:
        for v in list(dm.keys()):
            if v not in indices:
                strongconnect(v)
    except RecursionError:
        logger.warning("dep cycle detection hit recursion limit — skipping")
        return []
    return result


def _cycle_seed_for(docs_state: dict, doc_name: str) -> str:
    """FIX 5 — if ``doc_name`` participates in a dependency cycle, return the
    "seed" member of that cycle (the doc whose name sorts first). The seed is
    the doc we build FIRST with stubs in place of its cyclic partner(s); the
    other cycle members then get the real seed to build against.

    Returns "" when ``doc_name`` is not in any cycle.
    """
    if not doc_name:
        return ""
    for cycle in _detect_dep_cycles(docs_state):
        if doc_name in cycle:
            return cycle[0]  # sorted order — stable seed selection
    return ""


def _deps_satisfied(docs_state: dict, doc_name: str) -> tuple[bool, list[str]]:
    """Check if ``doc_name``'s dependencies are all verified. Returns
    (ok, missing_list). ``missing_list`` includes any dep whose current status
    is skipped / dependency_skipped / verification_failed. Pending deps do
    NOT count as missing — they're just "not yet done". A doc is ready to
    build when every dep is verified OR still pending (the build will get to
    them first in order; if any upstream later fails, cascade handles it).

    FIX 5 — cycle handling: if ``doc_name`` participates in a cycle, the
    cyclic dep is allowed to be in ``stub`` status. Cycle resolution works
    by building the seed doc first against stubs of its cyclic partner(s),
    then building the partners against the real seed.
    """
    docs = docs_state.get("docs") or []
    deps = _dep_map(docs_state).get(doc_name) or []
    if not deps:
        return True, []
    bad_statuses = {"skipped", "dependency_skipped", "verification_failed"}

    # FIX 5 — identify which deps are cyclic with doc_name. Those are exempt
    # from the verified-or-pending requirement: if they are `stub` that is
    # fine (we built against the stub), and if they are still pending that
    # is also fine because doc_name is the seed (we build it first).
    cyclic_deps: set[str] = set()
    for cycle in _detect_dep_cycles(docs_state):
        if doc_name in cycle:
            cyclic_deps.update(n for n in cycle if n != doc_name)
    missing: list[str] = []
    for dep_name in deps:
        dep = _doc_by_name(docs, dep_name)
        if dep is None:
            continue  # Dep not in session — ignore.
        status = (dep.get("status") or "").lower()
        if dep_name in cyclic_deps:
            # Cyclic dep: accept stub / verified / pending as "ok enough".
            # Only a hard failure of the cyclic dep blocks us.
            if status in ("verification_failed", "dependency_skipped"):
                missing.append(dep_name)
            continue
        if status in bad_statuses:
            missing.append(dep_name)
    return (not missing), missing


def _collect_verified_summaries(docs_state: dict, dep_names: list[str]) -> list[tuple[str, str]]:
    """PART 3 helper: for each dep, return (name, short_summary). We use the
    doc's stored ``intro`` (written by _prepare_next_doc on verify) as the
    short summary; falls back to the first 200 chars of the doc text.
    """
    docs = docs_state.get("docs") or []
    out: list[tuple[str, str]] = []
    for nm in dep_names:
        d = _doc_by_name(docs, nm)
        if d is None:
            continue
        summary = (d.get("intro") or "").strip()
        if not summary:
            try:
                text = _read_doc_text(d.get("path") or "") or ""
                summary = text.strip().splitlines()[0][:200] if text.strip() else ""
            except Exception:
                summary = ""
        out.append((nm, summary[:400] or "(built; no summary available)"))
    return out


def _collect_project_state_summary(docs_state: dict) -> dict:
    """PART 5 helper: roll up the full session state for a final/acceptance
    doc. Returns {built: [names], skipped: [(name, reason)], pending: [names]}.
    """
    built: list[str] = []
    skipped: list[tuple[str, str]] = []
    pending: list[str] = []
    for d in docs_state.get("docs") or []:
        nm = d.get("filename") or ""
        if not nm:
            continue
        st = (d.get("status") or "").lower()
        if st == "verified":
            built.append(nm)
        elif st in ("skipped", "dependency_skipped", "verification_failed"):
            skipped.append((nm, d.get("skip_reason") or st))
        elif st in ("pending", "setup_pending", "running", "building"):
            pending.append(nm)
    return {"built": built, "skipped": skipped, "pending": pending}


def _format_dependency_context_block(
    doc: dict,
    docs_state: dict,
) -> str:
    """PART 3+5+6: compose the preamble injected above Claude One's opening.

    • For every dep that verified → name + short summary.
    • For every dep that was skipped → call it out (graceful degradation).
    • For final/acceptance docs → also include the full project-state summary
      and a "do not fail — acknowledge gaps" instruction.
    Returns "" when there's nothing to add.
    """
    nm = doc.get("filename") or ""
    deps = _dep_map(docs_state).get(nm) or []
    is_final = _is_final_doc(nm)
    if not deps and not is_final:
        return ""

    lines: list[str] = []

    if deps:
        verified_deps = [
            dn for dn in deps
            if (_doc_by_name(docs_state.get("docs") or [], dn) or {}).get("status") == "verified"
        ]
        skipped_deps = [
            dn for dn in deps
            if (_doc_by_name(docs_state.get("docs") or [], dn) or {}).get("status")
            in ("skipped", "dependency_skipped", "verification_failed")
        ]
        if verified_deps:
            lines.append("[DEPENDENCY CONTEXT — the following were already built]")
            for dep_name, summary in _collect_verified_summaries(docs_state, verified_deps):
                lines.append(f"- {dep_name}: {summary}")
            lines.append("")
        if skipped_deps:
            lines.append("[DEPENDENCY GAPS — these were skipped and NOT built]")
            for dn in skipped_deps:
                d = _doc_by_name(docs_state.get("docs") or [], dn) or {}
                reason = d.get("skip_reason") or d.get("status") or "skipped"
                lines.append(f"- {dn} ({reason})")
            lines.append("")

    if is_final:
        summary = _collect_project_state_summary(docs_state)
        lines.append("[FINAL DOC — current project state]")
        if summary["built"]:
            lines.append(f"Built ({len(summary['built'])}):")
            for n in summary["built"]:
                lines.append(f"  ✓ {n}")
        if summary["skipped"]:
            lines.append(f"Skipped ({len(summary['skipped'])}):")
            for n, reason in summary["skipped"]:
                lines.append(f"  ✗ {n} — {reason}")
        if summary["pending"]:
            lines.append(f"Still pending ({len(summary['pending'])}):")
            for n in summary["pending"]:
                lines.append(f"  · {n}")
        lines.append("")
        if summary["skipped"]:
            lines.append(
                "Note: some docs were skipped and never built. Produce the "
                "best possible output given what DID get built — acknowledge "
                "the gaps explicitly in your output rather than failing. The "
                "final/acceptance doc must always complete."
            )
            lines.append("")

    block = "\n".join(lines).rstrip()
    return (block + "\n\n") if block else ""


# ── U5 — procedural memory ────────────────────────────────────────────────
# Successful CC runs are summarised and saved under
# ``~/.helper-program/memory/{project_type}/``. On the first doc of a new
# build we load the N most-recent records for the same project type and
# prepend them to Claude One's opening prompt so hard-won patterns get reused
# across builds. Project type is auto-detected from canonical manifest files
# (pyproject/package.json/Cargo.toml/etc.) — unknown types are skipped.

_PROJECT_TYPE_MARKERS: list[tuple[str, str]] = [
    ("python", "pyproject.toml"),
    ("python", "setup.py"),
    ("python", "requirements.txt"),
    ("node", "package.json"),
    ("rust", "Cargo.toml"),
    ("go", "go.mod"),
    ("ruby", "Gemfile"),
    ("php", "composer.json"),
    ("elixir", "mix.exs"),
    ("java", "pom.xml"),
    ("java", "build.gradle"),
    ("dotnet", "*.csproj"),
]


def _detect_project_type(project_dir: str) -> str | None:
    """Best-effort project-type detection from canonical manifest files."""
    if not project_dir or not os.path.isdir(project_dir):
        return None
    try:
        entries = set(os.listdir(project_dir))
    except Exception:
        return None
    for ptype, marker in _PROJECT_TYPE_MARKERS:
        if marker.startswith("*."):
            ext = marker[1:]
            if any(e.endswith(ext) for e in entries):
                return ptype
        elif marker in entries:
            return ptype
    return None


def _memory_dir(project_type: str) -> str:
    return os.path.expanduser(f"~/.helper-program/memory/{project_type}")


async def _save_procedural_memory(
    project_type: str | None,
    *,
    prompt: str,
    summary: str,
    changes: dict | None = None,
) -> None:
    """Append a single procedural-memory record for ``project_type``.

    Silent on failure — memory is a nice-to-have, not critical path.
    """
    if not project_type or not (prompt or summary):
        return
    try:
        mdir = _memory_dir(project_type)
        os.makedirs(mdir, exist_ok=True)
        record = {
            "ts": _time.time(),
            "prompt": (prompt or "")[:500],
            "summary": (summary or "")[:500],
            "created": list((changes or {}).get("created") or [])[:10],
            "modified": list((changes or {}).get("modified") or [])[:10],
        }
        fname = f"{int(record['ts']*1000)}.json"
        with open(os.path.join(mdir, fname), "w") as f:
            json.dump(record, f)
    except Exception as e:
        logger.debug(f"U5 save_procedural_memory skipped: {e}")


def _load_procedural_memories(
    project_type: str | None, limit: int = 3
) -> list[dict]:
    if not project_type:
        return []
    mdir = _memory_dir(project_type)
    if not os.path.isdir(mdir):
        return []
    try:
        entries = sorted(os.listdir(mdir), reverse=True)
    except Exception:
        return []
    out: list[dict] = []
    for name in entries:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(mdir, name)) as f:
                out.append(json.load(f))
        except Exception:
            continue
        if len(out) >= limit:
            break
    return out


def _format_procedural_memory_block(
    memories: list[dict], project_type: str
) -> str:
    if not memories:
        return ""
    lines = [
        f"[PROCEDURAL MEMORY — {len(memories)} prior {project_type} build(s)]",
        (
            f"In previous {project_type} builds, these approaches worked well. "
            "Favour these patterns when they apply; adapt freely otherwise."
        ),
    ]
    for i, m in enumerate(memories, 1):
        prompt = (m.get("prompt") or "").strip().splitlines()[0][:160]
        summary = (m.get("summary") or "").strip()[:300]
        if not (prompt or summary):
            continue
        if prompt:
            lines.append(f"  {i}. Task: {prompt}")
        if summary:
            lines.append(f"     Result: {summary}")
    lines.append("")
    return "\n".join(lines) + "\n"


# ── Existing-project scan ─────────────────────────────────────────────────
# When a session's project_dir is non-empty at start, we do one cheap pass:
# count files, detect the tech stack(s), and grab the README. A Haiku pass
# compresses the README to a few sentences. The result is stacked into
# Claude One's first doc opening so it has full context from turn 1 instead
# of discovering the layout gradually over the first few turns.

_EXISTING_SCAN_SKIP_DIRS: set[str] = {
    ".git", ".hg", ".svn",
    ".venv", "venv", "env", ".env",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "node_modules", ".next", ".nuxt", ".turbo", ".parcel-cache",
    "dist", "build", "target", "out", "bin", "obj",
    ".idea", ".vscode", ".DS_Store",
    "vendor",
}

# Ordered by specificity — first match wins for the "primary" stack label,
# but we collect every matching signal and render them all.
_EXISTING_SCAN_STACK_SIGNALS: list[tuple[str, str]] = [
    ("Python", "pyproject.toml"),
    ("Python", "setup.py"),
    ("Python", "setup.cfg"),
    ("Python", "requirements.txt"),
    ("Python", "Pipfile"),
    ("Node.js", "package.json"),
    ("Rust", "Cargo.toml"),
    ("Go", "go.mod"),
    ("Ruby", "Gemfile"),
    ("PHP", "composer.json"),
    ("Elixir", "mix.exs"),
    ("Java/Maven", "pom.xml"),
    ("Java/Gradle", "build.gradle"),
    ("Java/Gradle", "build.gradle.kts"),
    ("Docker", "Dockerfile"),
    ("Docker Compose", "docker-compose.yml"),
    ("Docker Compose", "docker-compose.yaml"),
    ("Kubernetes", "Chart.yaml"),
    ("Terraform", "main.tf"),
    ("Make", "Makefile"),
]

_EXISTING_SCAN_README_CANDIDATES: tuple[str, ...] = (
    "README.md", "README.rst", "README.txt", "README",
    "readme.md", "readme.rst", "readme.txt", "readme",
)


# Which extensions we bucket in the file-type histogram. Everything else
# drops into "other". Keep the list short — the model only needs signal.
_EXISTING_SCAN_EXT_BUCKETS: tuple[str, ...] = (
    ".py", ".ts", ".tsx", ".js", ".jsx", ".vue", ".svelte",
    ".go", ".rs", ".rb", ".php", ".java", ".kt", ".cs",
    ".c", ".cpp", ".h", ".hpp", ".m", ".mm", ".swift",
    ".md", ".rst", ".txt",
    ".yml", ".yaml", ".toml", ".json", ".ini", ".cfg",
    ".sh", ".bash", ".zsh",
    ".html", ".css", ".scss", ".sass",
    ".sql", ".graphql",
)

# Empty-threshold: below this the scan reports empty=True and no preamble
# is injected. A single README / pyproject doesn't need the "build on top
# of the existing codebase" reminder.
_EXISTING_SCAN_MIN_FILES = 5


def _git_recent_log(project_dir: str, count: int = 5) -> list[str]:
    """Return up to ``count`` recent commit one-liners, newest first.

    Never raises — returns ``[]`` when the dir isn't a git repo or git
    isn't installed. 2s hard timeout so a broken index can't stall us.
    """
    if not project_dir or not os.path.isdir(project_dir):
        return []
    if not os.path.isdir(os.path.join(project_dir, ".git")):
        return []
    try:
        import subprocess as _sp
        res = _sp.run(
            ["git", "log", f"--max-count={count}", "--oneline", "--no-color"],
            cwd=project_dir, capture_output=True, text=True, timeout=2.0,
        )
        if res.returncode != 0:
            return []
        return [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()][:count]
    except Exception as e:
        logger.debug(f"git log probe failed in {project_dir}: {e}")
        return []


def _git_recently_modified_files(
    project_dir: str, days: int = 7, limit: int = 40,
) -> list[str]:
    """Return paths (repo-relative) modified in the last ``days`` days per
    ``git log --since=...``. Never raises, 3s timeout."""
    if not project_dir or not os.path.isdir(project_dir):
        return []
    if not os.path.isdir(os.path.join(project_dir, ".git")):
        return []
    try:
        import subprocess as _sp
        res = _sp.run(
            [
                "git", "log", f"--since={days} days ago",
                "--name-only", "--pretty=format:", "--no-color",
            ],
            cwd=project_dir, capture_output=True, text=True, timeout=3.0,
        )
        if res.returncode != 0:
            return []
        seen: list[str] = []
        seen_set: set[str] = set()
        for ln in (res.stdout or "").splitlines():
            p = ln.strip()
            if not p or p in seen_set:
                continue
            seen_set.add(p)
            seen.append(p)
            if len(seen) >= limit:
                break
        return seen
    except Exception as e:
        logger.debug(f"git recent-files probe failed in {project_dir}: {e}")
        return []


def _scan_existing_project(project_dir: str) -> dict:
    """Walk ``project_dir`` once; collect a snapshot for preamble/system use.

    Shape::

        {
            "empty": bool,
            "file_count": int,
            "file_counts_by_ext": {".py": 42, ".md": 3, "other": 7},
            "stacks": ["Python", "Node.js", ...],
            "readme_path": "/abs/path/to/README.md" or "",
            "readme_text": "<raw, capped>" or "",
            "readme_preview": "<first 50 lines>" or "",
            "top_level": ["pyproject.toml", "src", ...],
            "git_log": ["abc1234 fix: …", …],          # newest-first
            "recent_files": ["path/a.py", …],          # modified ≤7 days
        }

    Never raises — returns ``{"empty": True, ...}`` on any failure.
    """
    base = {
        "empty": True, "file_count": 0, "file_counts_by_ext": {},
        "stacks": [],
        "readme_path": "", "readme_text": "", "readme_preview": "",
        "top_level": [], "git_log": [], "recent_files": [],
    }
    if not project_dir:
        return base
    expanded = os.path.expanduser(project_dir)
    if not os.path.isdir(expanded):
        return base

    try:
        top_entries = sorted(os.listdir(expanded))
    except Exception:
        return base
    meaningful_top = [e for e in top_entries if e not in {".git", ".DS_Store"}]
    if not meaningful_top:
        return base

    stacks_seen: list[str] = []
    for stack_name, marker in _EXISTING_SCAN_STACK_SIGNALS:
        if marker in top_entries and stack_name not in stacks_seen:
            stacks_seen.append(stack_name)

    file_count = 0
    ext_counts: dict[str, int] = {}
    try:
        for root, dirs, files in os.walk(expanded):
            dirs[:] = [d for d in dirs if d not in _EXISTING_SCAN_SKIP_DIRS]
            for name in files:
                file_count += 1
                _, ext = os.path.splitext(name)
                ext_l = ext.lower()
                if ext_l in _EXISTING_SCAN_EXT_BUCKETS:
                    ext_counts[ext_l] = ext_counts.get(ext_l, 0) + 1
                else:
                    ext_counts["other"] = ext_counts.get("other", 0) + 1
            if file_count > 5000:
                break
    except Exception as e:
        logger.debug(f"existing-project scan walk failed: {e}")

    readme_path = ""
    readme_text = ""
    readme_preview = ""
    for cand in _EXISTING_SCAN_README_CANDIDATES:
        p = os.path.join(expanded, cand)
        if os.path.isfile(p):
            readme_path = p
            try:
                with open(p, encoding="utf-8", errors="replace") as f:
                    readme_text = f.read(12_000)
                readme_preview = "\n".join(
                    (readme_text or "").splitlines()[:50]
                )
            except Exception as e:
                logger.debug(f"existing-project README read failed: {e}")
                readme_text = ""
                readme_preview = ""
            break

    git_log = _git_recent_log(expanded, count=5)
    recent_files = _git_recently_modified_files(expanded, days=7, limit=40)

    is_empty = file_count < _EXISTING_SCAN_MIN_FILES and not stacks_seen
    return {
        "empty": is_empty,
        "file_count": file_count,
        "file_counts_by_ext": ext_counts,
        "stacks": stacks_seen,
        "readme_path": readme_path,
        "readme_text": readme_text,
        "readme_preview": readme_preview,
        "top_level": meaningful_top[:40],
        "git_log": git_log,
        "recent_files": recent_files,
    }


async def _summarize_readme_via_haiku(
    readme_text: str, api_key: str, session_id: str | None = None,
) -> str:
    """Compress an existing README to ~3 factual sentences via Haiku.

    Falls back to the first ~400 chars of the README on any failure
    (including missing api_key). Never raises.
    """
    text = (readme_text or "").strip()
    if not text:
        return ""
    if len(text) < 300:
        return text
    if not api_key:
        return text[:400].rstrip() + ("…" if len(text) > 400 else "")

    prompt = (
        "Below is the README for an existing project. Summarise it in "
        "exactly 3 factual sentences: (1) what it is, (2) its tech stack "
        "and key components, (3) anything notable about structure or "
        "purpose. No marketing language, no bullet points — prose only.\n\n"
        "---\n"
        f"{text[:10_000]}\n"
        "---"
    )
    try:
        reply, _usage = await send_message(
            actor="EXISTING_PROJECT_SUMMARY",
            messages=[{"role": "user", "content": prompt}],
            system_prompt=(
                "You are a technical writer. Produce tight factual summaries."
            ),
            api_key=api_key,
            model=HAIKU_MODEL,
            session_id=session_id,
            category="analysis",
        )
        reply = (reply or "").strip()
        if reply:
            return reply
    except Exception as e:
        logger.debug(f"[{session_id}] README summary (Haiku) failed: {e}")
    return text[:400].rstrip() + ("…" if len(text) > 400 else "")


def _format_file_counts(counts: dict) -> str:
    """Render ``{'.py': 42, '.md': 3}`` → ``'.py: 42, .md: 3'`` (top 10)."""
    if not counts:
        return ""
    items = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    shown = [f"{ext}: {n}" for ext, n in items[:10] if n > 0]
    return ", ".join(shown)


def _existing_project_system_block(scan: dict) -> str:
    """Render the 'EXISTING PROJECT CONTEXT' block for Claude One's SYSTEM
    prompt. Returned string is either a trailing-newline-terminated block
    or ``""`` when the scan is empty / below threshold.
    """
    if not scan or scan.get("empty"):
        return ""
    stacks = scan.get("stacks") or []
    stack_label = ", ".join(stacks) if stacks else "unknown"
    file_count = int(scan.get("file_count") or 0)
    file_types = _format_file_counts(scan.get("file_counts_by_ext") or {})
    summary = (scan.get("readme_summary") or "").strip()
    git_log = scan.get("git_log") or []
    recent_files = scan.get("recent_files") or []

    lines = ["EXISTING PROJECT CONTEXT:"]
    lines.append(f"Stack: {stack_label}")
    lines.append(f"Files: {file_count} total" + (f" ({file_types})" if file_types else ""))
    if git_log:
        lines.append("Recent changes:")
        for entry in git_log[:5]:
            lines.append(f"  - {entry}")
    if summary:
        lines.append(f"Summary: {summary}")
    lines.append(
        "Build documents will ADD TO or IMPROVE this existing codebase — "
        "read the current code before editing, reuse existing modules, "
        "and do not overwrite user work."
    )
    if recent_files:
        shown = recent_files[:15]
        more = len(recent_files) - len(shown)
        lines.append(
            "Recently-modified files (last 7 days — review before "
            "changing; the human may have in-flight edits here): "
            + ", ".join(shown)
            + (f" (+{more} more)" if more > 0 else "")
        )
    return "\n".join(lines) + "\n"


# ── Stack-aware rules (IMP 3) ─────────────────────────────────────────────
# Detect concrete frameworks/runtimes from manifests so Claude Code gets
# opinionated per-stack rules (FastAPI conventions, React+TS discipline,
# Python-style, Node async, etc.) without any manual configuration.

_STACK_RULE_TEXTS: dict[str, str] = {
    "fastapi": (
        "- FastAPI: use Pydantic models for request/response schemas, "
        "dependency injection via `Depends`, split routers into modules, "
        "and return typed responses. Prefer async endpoints; raise "
        "`HTTPException` with specific status codes."
    ),
    "django": (
        "- Django: respect the app structure, put business logic in "
        "services or model managers (not views), use `transaction.atomic` "
        "for multi-step writes, and write migrations for every schema "
        "change (never mutate the DB directly)."
    ),
    "flask": (
        "- Flask: use blueprints for route modules, keep app factory + "
        "configuration separate, and avoid global state. Use "
        "`flask.g` / `current_app` rather than module-level singletons."
    ),
    "react_ts": (
        "- React/TypeScript: functional components + hooks only. "
        "NO `any` — type every prop, every state, every event handler. "
        "Prefer `useMemo`/`useCallback` for stable references in "
        "effect/dep arrays. Co-locate types with their components."
    ),
    "react_js": (
        "- React: functional components + hooks only (no class components). "
        "Co-locate component-specific helpers. Memoize expensive derivations."
    ),
    "nextjs": (
        "- Next.js: use the App Router conventions — `app/` folder, "
        "server components by default, `'use client'` only where needed. "
        "Colocate `page.tsx`, `layout.tsx`, `loading.tsx`, `error.tsx`. "
        "Never mix `pages/` and `app/` routers."
    ),
    "vue": (
        "- Vue: use `<script setup>` Composition API, single-file "
        "components, and typed props. Avoid Options API for new files."
    ),
    "svelte": (
        "- Svelte: use `<script lang=\"ts\">`, `$state`/`$derived` runes "
        "for Svelte 5, and keep stores typed."
    ),
    "node_esm": (
        "- Node.js: use ESM (`import`/`export`), `async`/`await` over "
        "callbacks, handle every promise (no floating promises), and "
        "wrap subprocess/fs calls in try/except with specific error types."
    ),
    "python_general": (
        "- Python: follow PEP 8, add type hints on every public function "
        "signature, write one-line docstrings for public functions/"
        "classes, and prefer `pathlib.Path` over `os.path`. Never use "
        "bare `except:` — catch specific exceptions."
    ),
    "rust": (
        "- Rust: prefer borrowing over cloning, handle `Result`/`Option` "
        "with `?` not `.unwrap()` in non-test code, and document public "
        "APIs with `///` doc comments."
    ),
    "go": (
        "- Go: follow gofmt + the Go standard idioms — return errors, "
        "don't panic; use context.Context for cancellation; keep "
        "package boundaries meaningful."
    ),
    "docker": (
        "- Docker: multi-stage builds, pin base image tags (no :latest), "
        "run as a non-root user, and COPY only what the final stage needs."
    ),
}


def _read_text_safe(path: str, limit: int = 20_000) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except Exception:
        return ""


def _detect_frameworks(project_dir: str) -> list[str]:
    """Return ordered list of framework keys (see _STACK_RULE_TEXTS).

    Inspects manifest contents (pyproject.toml, package.json, go.mod, …)
    for well-known dependency strings. Never raises. Ordering follows
    manifest discovery order so duplicates are filtered."""
    found: list[str] = []

    def _add(key: str):
        if key in _STACK_RULE_TEXTS and key not in found:
            found.append(key)

    if not project_dir:
        return found
    expanded = os.path.expanduser(project_dir)
    if not os.path.isdir(expanded):
        return found

    # Python side
    pyproject = os.path.join(expanded, "pyproject.toml")
    requirements = os.path.join(expanded, "requirements.txt")
    py_text = ""
    if os.path.isfile(pyproject):
        py_text = _read_text_safe(pyproject)
    if os.path.isfile(requirements):
        py_text += "\n" + _read_text_safe(requirements)
    py_l = py_text.lower()
    if py_text:
        if "fastapi" in py_l:
            _add("fastapi")
        if "django" in py_l:
            _add("django")
        if _re_deps.search(r"\bflask\b", py_l):
            _add("flask")
        # Any Python manifest → general python rules
        _add("python_general")
    # Setup.py fallback for python_general.
    elif os.path.isfile(os.path.join(expanded, "setup.py")):
        _add("python_general")

    # JS/TS side
    pkg_json = os.path.join(expanded, "package.json")
    if os.path.isfile(pkg_json):
        txt = _read_text_safe(pkg_json)
        txt_l = txt.lower()
        has_ts = ('"typescript"' in txt_l) or os.path.isfile(
            os.path.join(expanded, "tsconfig.json")
        )
        if '"next"' in txt_l:
            _add("nextjs")
        if '"react"' in txt_l:
            _add("react_ts" if has_ts else "react_js")
        if '"vue"' in txt_l:
            _add("vue")
        if '"svelte"' in txt_l:
            _add("svelte")
        # ESM / module type → node rules (applies broadly).
        if '"type": "module"' in txt_l or '"type":"module"' in txt_l:
            _add("node_esm")
        elif not any(k in found for k in ("react_ts", "react_js", "nextjs", "vue", "svelte")):
            # Plain Node.js (no framework detected) — still apply ESM-
            # style discipline as a sensible default for new code.
            _add("node_esm")

    # Rust / Go
    if os.path.isfile(os.path.join(expanded, "Cargo.toml")):
        _add("rust")
    if os.path.isfile(os.path.join(expanded, "go.mod")):
        _add("go")

    # Docker present anywhere at top level
    if os.path.isfile(os.path.join(expanded, "Dockerfile")):
        _add("docker")

    return found


def _stack_rules_block(frameworks: list[str]) -> str:
    """Render detected frameworks as a markdown bullet list for CLAUDE.md /
    system-prompt injection. Returns "" when nothing was detected."""
    if not frameworks:
        return ""
    lines = [
        "Based on the detected stack, the following rules apply to any "
        "code you write in this project:",
        "",
    ]
    for fw in frameworks:
        rule = _STACK_RULE_TEXTS.get(fw)
        if rule:
            lines.append(rule)
    return "\n".join(lines).rstrip() + "\n"


def _format_existing_project_context_block(scan: dict) -> str:
    """Render the preamble block for an existing-project scan (per-doc
    reminder variant prepended to the opening message).

    Since the same context lives in Claude One's system prompt from turn 1,
    the per-doc reminder is a short recap — just enough to re-orient the
    planner on the first doc without doubling the content.
    """
    if not scan or scan.get("empty"):
        return ""
    stacks = scan.get("stacks") or []
    stack_label = ", ".join(stacks) if stacks else "unknown"
    file_count = int(scan.get("file_count") or 0)
    lines = [
        "[EXISTING PROJECT]",
        (
            f"Project is NOT empty: ~{file_count} files, stack={stack_label}. "
            "See the EXISTING PROJECT CONTEXT block in your system prompt for "
            "full context (file-type histogram, recent commits, README summary, "
            "recently-modified files). Build on top of the existing code — "
            "read before editing, reuse modules, don't overwrite user work."
        ),
        "",
    ]
    return "\n".join(lines) + "\n"


_SPLIT_SLUG_RE = _re.compile(r"[^a-zA-Z0-9]+")


def _split_slug(title: str) -> str:
    s = _SPLIT_SLUG_RE.sub("_", (title or "part")).strip("_").lower()
    return (s or "part")[:48]


# G1 — max split depth. Originals start at 0, each split inherits parent
# depth + 1, and at MAX we stop splitting and fall back to a stub.
_SPLIT_MAX_DEPTH = 3
# FIX 1 — max discrete tasks Groq is instructed to pack into each split
# part. Mirrors ``groq_manager.MAX_TASKS_PER_SPLIT``. Lowered 5 -> 4 to give
# more buffer for complex philosophical / multi-concern docs.
MAX_TASKS_PER_SPLIT = 4


async def _split_and_replace_doc(
    session_id: str,
    info: dict,
    docs_state: dict,
    doc_idx: int,
    doc_text: str,
    *,
    groq_key: str,
    groq_model: str,
    session_name: str,
) -> int:
    """U3 / G1: auto-split an over-complex doc into smaller docs on silent hang.

    G1 upgrades:
      - re-split is allowed up to depth 3 (originals = depth 0, parts = depth 1,
        sub-parts = depth 2, sub-sub-parts = depth 3)
      - at depth 3 the doc is not split further: instead the caller's stub
        pathway (G4) takes over and generates a minimal module
      - each child inherits ``split_depth = parent_depth + 1``

    Writes each split to ~/.helper-program/sessions/{id}/split_docs/, replaces
    the doc at ``docs[doc_idx]`` with the split entries, persists docs_state,
    emits a dashboard event, and fires a Discord ping. Returns the number of
    parts inserted (0 on skip, e.g. already at max depth).
    """
    docs = docs_state.get("docs") or []
    if not (0 <= doc_idx < len(docs)):
        return 0
    original = docs[doc_idx]
    # G1 — depth gate. auto_split entries without split_depth are treated as
    # depth 1 (legacy data). Splits beyond MAX are rejected; the caller should
    # fall through to stub generation.
    current_depth = int(original.get("split_depth", 1 if original.get("auto_split") else 0) or 0)
    if current_depth >= _SPLIT_MAX_DEPTH:
        logger.warning(
            f"[{session_id}] G1: refusing further split of "
            f"{original.get('filename') or '?'} at depth={current_depth} "
            f"(max={_SPLIT_MAX_DEPTH}) — caller should fall back to stub"
        )
        return 0
    original_name = original.get("filename") or os.path.basename(original.get("path") or "") or "doc.md"

    try:
        parts = await groq_manager.split_document(
            doc_text, api_key=groq_key, model=groq_model
        )
    except Exception as e:
        logger.warning(f"[{session_id}] U3 split_document raised: {e}")
        parts = []
    if len(parts) < 2:
        return 0

    split_dir = os.path.expanduser(f"~/.helper-program/sessions/{session_id}/split_docs")
    try:
        os.makedirs(split_dir, exist_ok=True)
    except Exception as e:
        logger.warning(f"[{session_id}] U3 mkdir split_docs failed: {e}")
        return 0

    base_order = original.get("order") or (doc_idx + 1)
    base_stem = os.path.splitext(original_name)[0]
    new_entries: list[dict] = []
    for i, part in enumerate(parts, start=1):
        title = (part.get("title") or f"Part {i}").strip()
        content = (part.get("content") or "").strip()
        if not content:
            continue
        slug = _split_slug(title)
        split_name = f"{base_stem}__split{i}_{slug}.md"
        split_path = os.path.join(split_dir, split_name)
        try:
            with open(split_path, "w") as f:
                f.write(f"# {title}\n\n{content}\n")
        except Exception as e:
            logger.warning(f"[{session_id}] U3 write split '{split_name}' failed: {e}")
            continue
        new_entries.append({
            "order": base_order,  # re-numbered below
            "filename": split_name,
            "path": split_path,
            "status": "pending",
            "setup_questions": [],
            "setup_answers": {},
            "intro": "",
            "auto_split": True,
            "split_of": original_name,
            "split_seq": i,  # PART 4: 1-indexed ordinal within the split group
            # G1 — track depth so this child can be re-split once more if it
            # also silent-hangs, up to _SPLIT_MAX_DEPTH total.
            "split_depth": current_depth + 1,
        })

    if len(new_entries) < 2:
        return 0

    new_docs = list(docs[:doc_idx]) + new_entries + list(docs[doc_idx + 1 :])
    for i, d in enumerate(new_docs):
        d["order"] = i + 1
    docs_state["docs"] = new_docs

    # PART 4: merge multi-part dep edges into dependency_map. split_2 depends
    # on split_1, split_3 on split_2, etc. If split_N fails, cascade will
    # automatically skip every later split in the same group.
    try:
        dm = _dep_map(docs_state)
        for nm, deps in _multipart_split_deps(new_docs).items():
            existing = dm.get(nm) or []
            for dep in deps:
                if dep not in existing:
                    existing.append(dep)
            dm[nm] = existing
        docs_state["dependency_map"] = dm
    except Exception as _dme:
        logger.warning(f"[{session_id}] multi-part dep merge failed: {_dme}")

    await _save_docs_state(session_id, docs_state)

    logger.warning(
        f"[{session_id}] U3: auto-split '{original_name}' into "
        f"{len(new_entries)} parts after first silent hang"
    )
    await _emit(session_id, {
        "event": "doc_auto_split",
        "doc_index": doc_idx,
        "original": original_name,
        "parts": [{"filename": d["filename"], "path": d["path"]} for d in new_entries],
    })
    try:
        await notify_human_needed(
            session_name=session_name or "(unnamed)",
            session_id=session_id,
            question=(
                f"📄 {original_name} was complex — automatically split into "
                f"{len(new_entries)} parts. Build continues."
            ),
            progress=None,
        )
    except Exception as e:
        logger.warning(f"[{session_id}] U3 Discord ping failed: {e}")
    return len(new_entries)


async def _prefetch_next_doc(
    session_id: str,
    next_doc_index: int,
    groq_key: str,
    groq_model: str,
) -> None:
    """Pre-compute the *upcoming* doc's credential prompts in the background
    while the current doc builds, so the doc transition has zero Groq wait.

    Regex-first: the SET of credentials comes from
    _scan_credential_placeholders and is independent of Groq. Groq is only
    consulted to write friendlier wording — if it fails, the consumer
    falls back to a "Please provide your X" template. The cache stores the
    enhanced wording dict under "enhanced".
    """
    info = _active.get(session_id)
    if info is None:
        return
    try:
        session = await db.get_session(session_id)
        if session is None:
            return
        docs = (session.get("docs_state") or {}).get("docs") or []
        if not (0 <= next_doc_index < len(docs)):
            return  # no next doc to prefetch
        doc = docs[next_doc_index]
        doc_text = _read_doc_text(doc.get("path", ""))
        if not doc_text:
            info["prefetched_docs"][next_doc_index] = {
                "enhanced": {},
                "doc_text": doc_text,
                "ready": False,
            }
            return
        placeholders = _scan_credential_placeholders(
            doc_text, filename=doc.get("filename", ""),
        )
        # Nothing to enhance — still mark ready so the consumer skips its
        # own live Groq round-trip.
        if not placeholders or not groq_key:
            info["prefetched_docs"][next_doc_index] = {
                "enhanced": {},
                "doc_text": doc_text,
                "ready": True,
            }
            logger.info(
                f"[{session_id}] Pre-fetched Doc {next_doc_index + 1}: "
                f"{len(placeholders)} placeholder(s), Groq enhancement skipped"
            )
            return
        try:
            enhanced = await groq_manager.enhance_credential_questions(
                placeholders, doc_text, api_key=groq_key, model=groq_model
            )
            info["prefetched_docs"][next_doc_index] = {
                "enhanced": enhanced or {},
                "doc_text": doc_text,
                "ready": True,
            }
            logger.info(
                f"[{session_id}] Pre-fetched Doc {next_doc_index + 1} credential "
                f"wording ({len(enhanced or {})}/{len(placeholders)} enhanced)"
            )
        except Exception as e:
            logger.warning(
                f"[{session_id}] Prefetch Groq enhance failed for doc "
                f"{next_doc_index + 1}: {e} — will use template wording"
            )
            info["prefetched_docs"][next_doc_index] = {
                "enhanced": {},
                "doc_text": doc_text,
                "ready": True,  # still ready — template fallback works
            }
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning(f"[{session_id}] _prefetch_next_doc unexpected error: {e}")


def _spawn_prefetch(
    session_id: str,
    info: dict,
    next_doc_index: int,
    groq_key: str,
    groq_model: str,
) -> None:
    """Kick off (or replace) the background prefetch task for the next doc.

    Only one prefetch runs at a time per session — if a previous prefetch is
    still in flight when we advance, cancel it (the doc index it was working
    on is no longer "next").
    """
    prev = info.get("prefetch_task")
    if prev is not None and not prev.done():
        prev.cancel()
    info["prefetch_task"] = asyncio.create_task(
        _prefetch_next_doc(session_id, next_doc_index, groq_key, groq_model)
    )


async def _run_session_setup_phase(
    session_id: str,
    info: dict,
    docs_state: dict,
    groq_key: str,
    groq_model: str,
) -> bool:
    """Build the upfront combined-credentials form across ALL docs.

    Returns True if the loop must pause and wait for the human to submit;
    False if there is nothing to ask (no credentials anywhere) or the
    setup phase has already completed for this session.

    Side effects:
      - Writes docs_state["session_setup"] with status / questions /
        needed_by / placeholders, and persists docs_state.
      - Emits a session_setup_required WebSocket event so the dashboard
        can render the combined form.

    Idempotent across restarts: if session_setup status is already
    "complete", returns False immediately. If status is already
    "pending" (process restarted mid-form), re-emits the event so the
    reconnecting dashboard finds the form again, and returns True.
    """
    session_setup = docs_state.get("session_setup") or {}
    if session_setup.get("status") == "complete":
        return False

    docs = docs_state.get("docs") or []
    if not docs:
        return False

    # If we previously persisted a pending form (process restart), don't
    # re-scan or re-call Groq — restore the form exactly as the user
    # last saw it. This avoids surfacing a freshly-worded question for
    # something they were already typing into.
    if session_setup.get("status") == "pending" and session_setup.get("placeholders"):
        await _emit(session_id, {
            "event": "session_setup_required",
            "session_setup": session_setup,
        })
        logger.info(
            f"[{session_id}] resumed pending session-setup with "
            f"{len(session_setup.get('placeholders') or [])} credential(s)"
        )
        return True

    placeholders, needed_by, excerpts = _scan_all_docs_for_credentials(docs)
    if not placeholders:
        # No credentials anywhere — nothing to collect, nothing to pause for.
        docs_state["session_setup"] = {"status": "complete", "placeholders": []}
        await _save_docs_state(session_id, docs_state)
        logger.info(f"[{session_id}] session-setup: no credentials found across {len(docs)} doc(s)")
        return False

    logger.info(
        f"[{session_id}] session-setup: {len(placeholders)} unique credential(s) "
        f"across {len(docs)} doc(s) — fetching friendly wording from Groq"
    )

    enhanced: dict[str, str] = {}
    if groq_key:
        try:
            enhanced = await groq_manager.bulk_enhance_credential_questions(
                placeholders, excerpts,
                api_key=groq_key, model=groq_model,
            )
        except Exception as e:
            logger.warning(
                f"[{session_id}] bulk_enhance_credential_questions failed: {e} — "
                f"using template wording for all credentials"
            )

    # Build per-placeholder question text. Groq wording wins; template
    # fallback is "Please provide your X" when Groq couldn't (or didn't)
    # produce a friendly question.
    questions: dict[str, str] = {}
    for name in placeholders:
        wording = (enhanced.get(name) or "").strip()
        questions[name] = wording or f"Please provide your {name}"

    # Stable string form of needed_by for the dashboard — JSON only takes
    # JSON-serialisable types, and tuples become lists which is fine.
    needed_by_serialisable = {
        name: [{"index": idx, "filename": fn} for idx, fn in pairs]
        for name, pairs in needed_by.items()
    }
    docs_state["session_setup"] = {
        "status": "pending",
        "placeholders": list(placeholders),
        "questions": questions,
        "needed_by": needed_by_serialisable,
        "doc_count": len(docs),
    }
    await _save_docs_state(session_id, docs_state)
    await _emit(session_id, {
        "event": "session_setup_required",
        "session_setup": docs_state["session_setup"],
    })
    logger.info(
        f"[{session_id}] session-setup pending: {len(placeholders)} credential(s) "
        f"({list(placeholders)}); {len(enhanced)}/{len(placeholders)} Groq-enhanced"
    )
    return True


async def _prepare_next_doc(
    session_id: str,
    info: dict,
    docs_state: dict,
    groq_key: str,
    groq_model: str,
) -> tuple[str | None, bool]:
    """Open the doc at `current_index` and decide what to do next.

    Returns (opening_message, completed) where:
      - opening_message: text to feed Claude One as the first user message
        for this doc, OR None if we're now waiting on the human for setup
        answers (loop should pause).
      - completed: True if there are no more docs and the session should end.
    """
    docs = docs_state.get("docs") or []
    idx = docs_state.get("current_index", 0)
    if idx >= len(docs):
        return None, True

    # PART 1: build the dependency map (idempotent; one scan per session).
    try:
        await _ensure_dependency_map(
            session_id, docs_state, groq_key=groq_key, groq_model=groq_model
        )
        # Re-read docs after the build — _ensure may have been a no-op, but
        # the in-memory docs list already points at the same objects.
        docs = docs_state.get("docs") or []
    except Exception as e:
        logger.warning(f"[{session_id}] dependency map build failed: {e}")

    doc = docs[idx]

    # PART 7: pre-doc health check. If this doc's deps were skipped, skip it
    # too (as ``dependency_skipped``) and recurse to the next doc. Never
    # attempt to build a doc with unmet hard deps.
    doc_name = doc.get("filename") or ""
    if doc_name and (doc.get("status") or "").lower() not in (
        "skipped", "dependency_skipped", "verified"
    ):
        ok, missing = _deps_satisfied(docs_state, doc_name)
        if not ok:
            doc["status"] = "dependency_skipped"
            doc["skip_reason"] = f"deps missing: {', '.join(missing)[:200]}"
            docs_state["docs"] = docs
            await _save_docs_state(session_id, docs_state)
            logger.warning(
                f"[{session_id}] pre-doc health check: '{doc_name}' skipped "
                f"— deps missing: {missing}"
            )
            await _emit(session_id, {
                "event": "doc_dependency_skipped",
                "doc_index": idx,
                "filename": doc_name,
                "missing_deps": missing,
            })
            ok_adv, msg = await _advance_doc_index(
                session_id, docs_state, idx, "dependency_skipped"
            )
            if not ok_adv:
                logger.error(f"[{session_id}] advance after dep-skip failed: {msg}")
            return await _prepare_next_doc(session_id, info, docs_state, groq_key, groq_model)
        else:
            logger.info(
                f"[{session_id}] pre-doc health check OK: '{doc_name}' "
                f"({len(_dep_map(docs_state).get(doc_name) or [])} dep(s) satisfied)"
            )

    # A doc may already be marked dependency_skipped by an upstream cascade
    # — advance past it without re-running the health check.
    if (doc.get("status") or "").lower() == "dependency_skipped":
        ok_adv, msg = await _advance_doc_index(
            session_id, docs_state, idx, "dependency_skipped (cascaded)"
        )
        if not ok_adv:
            logger.error(f"[{session_id}] advance past cascaded skip failed: {msg}")
        return await _prepare_next_doc(session_id, info, docs_state, groq_key, groq_model)

    doc_text = _read_doc_text(doc.get("path", ""))

    # Reference docs (README, 00-* prefix, "# REFERENCE" header, or
    # "<!-- reference -->" marker) are orientation/context — there is no
    # build step. Skip Groq setup extraction, skip Claude One/Code, mark
    # verified, advance and recurse so the loop moves to the next doc on
    # the same iteration. We only do this on first encounter (status ==
    # "pending") so a doc deliberately re-entered after verification_failed
    # still flows through the recovery path.
    if doc.get("status") == "pending" and _is_reference_doc(doc.get("filename", ""), doc_text):
        logger.info(
            f"[{session_id}] Doc {idx + 1} ('{doc.get('filename', '')}') "
            f"detected as reference — auto-verifying and advancing"
        )
        doc["status"] = "verified"
        doc["setup_questions"] = []
        doc["intro"] = "Reference doc — no build step required."
        await _save_docs_state(session_id, docs_state)
        await _emit(session_id, {
            "event": "doc_verified",
            "doc_index": idx,
            "doc": doc,
            "auto_skip_reason": "reference_doc",
        })
        ok, msg = await _advance_doc_index(
            session_id, docs_state, idx, "reference doc auto-skip"
        )
        if not ok:
            logger.error(f"[{session_id}] reference doc advance failed: {msg}")
        return await _prepare_next_doc(session_id, info, docs_state, groq_key, groq_model)

    # Only run Groq setup extraction once per doc (when first encountered).
    if doc.get("status") == "pending":
        # Reset Claude One's per-doc memory so it doesn't carry context
        # from the previous doc into the new one.
        info["actor_messages"]["CLAUDE_ONE"] = []
        info["recent_actors"] = []
        info["current_doc_turns"] = 0
        info["still_running_pinged"] = False
        info["doc_file_changes_total"] = 0  # 3E: per-doc CC change counter
        info["doc_git_commits"] = 0  # 3E git-aware: per-doc commit counter
        info["cc_doc_failure_attempts"] = 0  # per-doc CC failure counter
        info["cc_doc_silent_hangs"] = 0  # FIX 3 — per-doc silent-hang counter
        info["cc_needs_decomposition"] = False  # FIX 4 — clear pending hint
        info["cc_simplified_attempted"] = False  # IMP 4 — per-doc flag
        info["complex_stub_retry_used"] = False  # FIX 2 — per-doc flag
        info["doc_started_at"] = _time.time()  # FIX 3 — start per-doc budget clock
        info["time_budget_sent"] = False  # FIX 3 — per-doc flag
        # 4D: reset the artifact catalogue at the start of each new doc.
        info["doc_manifest"] = {"created": set(), "modified": set(), "deleted": set(), "cc_runs": 0}
        # Always-ask invariant: wipe any stored setup_answers before extracting
        # questions. A doc reaches this branch either fresh or after a self-heal
        # / verification_failed reset; in either case, stale answers (an old
        # API key the user has since rotated, a URL pointing at a long-dead
        # service) must NOT suppress a re-prompt. The placeholder detector
        # treats anything in setup_answers as already-answered, so clearing
        # here guarantees every credential placeholder is asked again.
        doc["setup_answers"] = {}

        # SOURCE OF TRUTH: regex-first credential detection. The set of
        # credentials the user is asked for is determined entirely by
        # _scan_credential_placeholders — never by Groq. This means a Groq
        # outage, TPD exhaustion, or model hallucination cannot cause a
        # silent skip of a credential the doc actually requires.
        placeholders = _scan_credential_placeholders(
            doc_text, filename=doc.get("filename", ""),
        )

        # UPFRONT-COLLECTION FAST PATH: if every placeholder this doc needs
        # is already in the per-session encrypted credential store (because
        # the human filled in the combined form before the build started),
        # hydrate setup_answers from the store and skip the per-doc form
        # entirely. Build runs autonomously — no mid-build interruptions.
        if placeholders:
            stored = credential_store.load_credentials(session_id)
            if stored and all(p in stored for p in placeholders):
                # Use friendly question text as the key so _format_setup_block
                # produces consistent output across upfront / per-doc paths.
                # Fall back to the placeholder name if no friendly text exists.
                ss = (docs_state.get("session_setup") or {}).get("questions") or {}
                doc["setup_answers"] = {
                    (ss.get(p) or f"Please provide your {p}"): stored[p]
                    for p in placeholders
                }
                doc["credential_questions"] = {
                    p: (ss.get(p) or f"Please provide your {p}")
                    for p in placeholders
                }
                doc["credential_placeholders"] = list(placeholders)
                doc["setup_questions"] = []
                doc["status"] = "running"
                # Compose intro best-effort — keep it short, no Groq round-trip
                # required for credentials that are already on disk.
                try:
                    doc["intro"] = await groq_manager.get_next_doc_intro(
                        doc_text, api_key=groq_key, model=groq_model,
                    ) if groq_key else ""
                except Exception:
                    doc["intro"] = ""
                await _save_docs_state(session_id, docs_state)
                await _emit(session_id, {
                    "event": "doc_started",
                    "doc_index": idx,
                    "doc": doc,
                })
                logger.info(
                    f"[{session_id}] Doc {idx + 1}: all {len(placeholders)} "
                    f"credential(s) found in upfront-collected store — "
                    f"skipping per-doc form, going straight to running"
                )
                _spawn_prefetch(session_id, info, idx + 1, groq_key, groq_model)
                return (await _compose_doc_opening(session_id, doc, doc_text)), False

        # Pull any prefetched Groq enhancement (friendly question wording).
        # The prefetched cache stores {placeholder_name: friendly_text} under
        # "enhanced". If absent or stale, we'll do a live Groq call below.
        cached = info.get("prefetched_docs", {}).pop(idx, None)
        enhanced: dict[str, str] = {}
        if cached and cached.get("ready"):
            enhanced = dict(cached.get("enhanced") or {})
            logger.info(
                f"[{session_id}] Using prefetched credential wording for doc "
                f"{idx + 1} ({len(enhanced)} entries, no Groq round-trip)"
            )

        # ENHANCEMENT (optional): ask Groq to write friendlier wording for
        # any placeholders that don't already have prefetched wording. The
        # SET never changes — only the question text. If Groq fails, we
        # use a template fallback.
        missing_wording = [p for p in placeholders if p not in enhanced]
        if missing_wording and groq_key:
            try:
                live_enhanced = await groq_manager.enhance_credential_questions(
                    missing_wording, doc_text, api_key=groq_key, model=groq_model
                )
                enhanced.update(live_enhanced or {})
            except Exception as e:
                logger.warning(
                    f"[{session_id}] Groq enhance_credential_questions failed: "
                    f"{e} — falling back to template wording"
                )

        # Build the question list — one per placeholder, in regex-detection
        # order. Groq wording wins; template fallback if absent.
        questions: list[str] = []
        for name in placeholders:
            wording = (enhanced.get(name) or "").strip()
            questions.append(wording if wording else f"Please provide your {name}")

        # Map placeholder name -> friendly question text, used by the
        # dashboard to group answers under their credential and to render
        # a clear summary card after the user submits.
        doc["credential_questions"] = {
            name: questions[i] for i, name in enumerate(placeholders)
        }
        doc["credential_placeholders"] = list(placeholders)

        # Compose intro for the dashboard.
        try:
            intro = await groq_manager.get_next_doc_intro(
                doc_text, api_key=groq_key, model=groq_model
            ) if groq_key else ""
        except groq_manager.GroqError:
            intro = ""

        if placeholders:
            logger.info(
                f"[{session_id}] Doc {idx + 1}: regex detected "
                f"{len(placeholders)} credential placeholder(s) "
                f"({placeholders}); Groq enhanced {len(enhanced)}/{len(placeholders)}"
            )

        # Drop empty / whitespace-only questions before deciding whether
        # to pause. Without this, a single garbage entry from Groq (or a
        # placeholder we couldn't name) would flip the doc into
        # setup_pending forever with nothing for the user to fill in,
        # leaving the centre panel empty and the session wedged.
        questions = [q for q in questions if isinstance(q, str) and q.strip()]
        doc["setup_questions"] = questions
        doc["intro"] = intro

        if questions:
            doc["status"] = "setup_pending"
            await _save_docs_state(session_id, docs_state)
            await _emit(session_id, {
                "event": "doc_setup_required",
                "doc_index": idx,
                "doc": doc,
            })
            logger.info(
                f"[{session_id}] Doc {idx + 1}: paused for setup with "
                f"{len(questions)} question(s)"
            )
            return None, False

        # No setup needed — proceed straight to running.
        logger.info(
            f"[{session_id}] Doc {idx + 1}: no setup questions, "
            f"auto-continuing to running"
        )
        doc["status"] = "running"
        doc["setup_answers"] = doc.get("setup_answers", {}) or {}
        await _save_docs_state(session_id, docs_state)
        await _emit(session_id, {
            "event": "doc_started",
            "doc_index": idx,
            "doc": doc,
        })
        # Kick off background prefetch of doc N+1's setup questions so the
        # next transition is instant.
        _spawn_prefetch(session_id, info, idx + 1, groq_key, groq_model)
        return (await _compose_doc_opening(session_id, doc, doc_text)), False

    # status is already "running" (e.g. on rehydrate, or we just answered setup)
    if doc.get("status") == "running":
        # Rehydrate path — make sure the next doc is being prefetched too.
        _spawn_prefetch(session_id, info, idx + 1, groq_key, groq_model)
        return (await _compose_doc_opening(session_id, doc, doc_text)), False

    # status "setup_pending" with answers means we just collected them
    if doc.get("status") == "setup_pending":
        # Answers should have been merged before we got here
        doc["status"] = "running"
        await _save_docs_state(session_id, docs_state)
        await _emit(session_id, {
            "event": "doc_started",
            "doc_index": idx,
            "doc": doc,
        })
        _spawn_prefetch(session_id, info, idx + 1, groq_key, groq_model)
        return (await _compose_doc_opening(session_id, doc, doc_text)), False

    # CRITICAL: do NOT return (None, True) for unknown states — that signals
    # "all docs complete" and would terminate the session even with 24 pending
    # docs behind us. Instead, recover based on what state we found:
    #
    #   * verification_failed: Groq said NO and we paused for guidance, but
    #     the session was killed mid-pause. Resume the doc from "running"
    #     and feed Claude One a synthetic prompt that says: "the prior
    #     verification failed, fix and continue."
    #
    #   * verified / completed: the doc finished but current_index never
    #     advanced. Bump current_index past it and recurse so the next
    #     doc gets prepared.
    #
    #   * unknown: log loudly and reset to "pending" so we re-extract setup
    #     and start fresh. Better than silently terminating.
    status = doc.get("status") or ""
    if status == "verification_failed":
        logger.warning(
            f"[{session_id}] Doc {idx + 1} re-entered with status="
            f"verification_failed (likely session restart while paused) — "
            f"resuming and feeding a corrective prompt"
        )
        doc["status"] = "running"
        await _save_docs_state(session_id, docs_state)
        await _emit(session_id, {
            "event": "doc_started",
            "doc_index": idx,
            "doc": doc,
        })
        opening = await _compose_doc_opening(session_id, doc, doc_text)
        prefix = (
            "[Resuming after a previous Groq verification said NO. "
            "Address the gap — likely missing files or incomplete behaviour — "
            "and end with [DONE] only when the doc is truly complete.]\n\n"
        )
        return prefix + opening, False
    if status in {"verified", "complete", "completed", "skipped"}:
        logger.warning(
            f"[{session_id}] Doc {idx + 1} status={status} but current_index "
            f"didn't advance — bumping index and recursing"
        )
        ok, msg = await _advance_doc_index(session_id, docs_state, idx, "self-heal")
        if not ok:
            logger.error(f"[{session_id}] _advance_doc_index failed: {msg}")
        return await _prepare_next_doc(session_id, info, docs_state, groq_key, groq_model)
    logger.error(
        f"[{session_id}] Doc {idx + 1} has unexpected status={status!r} — "
        f"resetting to 'pending' and re-extracting setup rather than "
        f"prematurely terminating the session"
    )
    doc["status"] = "pending"
    await _save_docs_state(session_id, docs_state)
    return await _prepare_next_doc(session_id, info, docs_state, groq_key, groq_model)


async def submit_setup_answers(session_id: str, answers: dict[str, str]) -> dict:
    """Human-supplied setup answers. Two modes:

    1. SESSION-SETUP (bulk, upfront): docs_state["session_setup"]["status"]
       == "pending". Answers are keyed by placeholder NAME (e.g.
       "OPENWEATHER_API_KEY"). Persist all to the encrypted credential
       store, mark session_setup complete, wake the loop. The build then
       runs every doc from the store with no further interruptions.

    2. PER-DOC (legacy fallback): a doc is in setup_pending. Answers are
       keyed by question TEXT. Used when the upfront scan missed a
       credential or the doc set was edited after collection.
    """
    info = _active.get(session_id)
    if info is None:
        raise ValueError(f"Session {session_id} is not active")

    session = await db.get_session(session_id)
    if not session:
        raise ValueError(f"Session {session_id} not found")
    docs_state = session.get("docs_state") or _docs_state_default()

    # Mode 1: bulk session-setup. Detected by pending session_setup state.
    session_setup = docs_state.get("session_setup") or {}
    if session_setup.get("status") == "pending":
        cleaned = {k: (v or "").strip() for k, v in answers.items()}
        # Accept either {NAME: value} (the new bulk form) or {question: value}
        # (legacy / mistake) — for the latter, reverse-map via questions.
        questions_map = session_setup.get("questions") or {}
        question_to_name = {q: name for name, q in questions_map.items()}
        normalised: dict[str, str] = {}
        for k, v in cleaned.items():
            if k in questions_map:  # k is a placeholder NAME
                normalised[k] = v
            elif k in question_to_name:  # k is question text
                normalised[question_to_name[k]] = v
            else:
                # Unknown key — keep it under its own name so we don't
                # silently drop user input. Persist as-is to the store.
                normalised[k] = v
        # Filter empties — don't store blank credentials.
        cred_payload = {k: v for k, v in normalised.items() if v}
        if cred_payload:
            merged = credential_store.load_credentials(session_id)
            merged.update(cred_payload)
            try:
                credential_store.save_credentials(session_id, merged)
            except Exception as e:
                logger.warning(f"[{session_id}] credential persist failed: {e}")
        session_setup["status"] = "complete"
        session_setup["submitted_at"] = _time.time()
        docs_state["session_setup"] = session_setup
        await _save_docs_state(session_id, docs_state)

        # Confirmation card — masked values only.
        summary_items = [
            {"name": name, "question": questions_map.get(name, name),
             "masked_value": _mask_secret_value(val)}
            for name, val in cred_payload.items()
        ]
        await _emit(session_id, {
            "event": "session_setup_complete",
            "credentials": summary_items,
        })

        # Transcript message — masked.
        summary = (
            f"Provided {len(cred_payload)} credential(s) upfront for the build:\n"
            + "\n".join(f"- {n}: {_mask_secret_value(v)}" for n, v in cred_payload.items())
        )
        msg = await db.save_message(
            session_id=session_id,
            turn=session.get("current_turn", 0),
            actor="HUMAN",
            content=summary,
        )
        await _emit(session_id, {"event": "new_message", "message": msg})
        # Wake the loop — _session_loop is awaiting human_reply_event.
        info["human_reply_content"] = "__SESSION_SETUP_ANSWERED__"
        info["human_reply_event"].set()
        logger.info(
            f"[{session_id}] session-setup complete: {len(cred_payload)} credential(s) stored"
        )
        return msg

    # Mode 2: per-doc legacy path.
    docs = docs_state.get("docs") or []
    idx = docs_state.get("current_index", 0)
    if idx >= len(docs):
        raise ValueError("No current doc to answer for")

    doc = docs[idx]
    existing = doc.get("setup_answers") or {}
    cleaned = {k: (v or "").strip() for k, v in answers.items()}
    existing.update(cleaned)
    doc["setup_answers"] = existing
    await _save_docs_state(session_id, docs_state)

    # STEP 4: persist credential values to the per-session encrypted store.
    # Map each submitted question -> placeholder name via credential_questions
    # so the file is keyed by ENV-var-style names (OPENWEATHER_API_KEY) rather
    # than question text. Answers that aren't credential-shaped (e.g. a free-
    # form preference question) are silently skipped.
    cred_questions = doc.get("credential_questions") or {}
    question_to_name = {q: name for name, q in cred_questions.items()}
    cred_payload: dict[str, str] = {}
    for q, val in cleaned.items():
        name = question_to_name.get(q)
        if name and val:
            cred_payload[name] = val
    if cred_payload:
        # Merge with any prior credentials in this session — multiple docs may
        # ask for different secrets and we want all of them in one file.
        merged = credential_store.load_credentials(session_id)
        merged.update(cred_payload)
        try:
            credential_store.save_credentials(session_id, merged)
        except Exception as e:
            logger.warning(f"[{session_id}] credential persist failed: {e}")

    # STEP 5: emit a setup_summary event the dashboard renders as a card —
    # one line per credential, value masked. Confirms what was saved without
    # echoing raw secrets into the transcript or to disk.
    summary_items = [
        {"name": name, "question": cred_questions.get(name, name),
         "masked_value": _mask_secret_value(cleaned.get(cred_questions.get(name, ""), ""))}
        for name in cred_payload
    ]
    if summary_items:
        await _emit(session_id, {
            "event": "setup_summary",
            "doc_index": idx,
            "credentials": summary_items,
        })

    # Save a HUMAN message summarizing what was answered (for transcript).
    # Mask anything that looks like an API key / secret — the transcript is
    # logged to disk and surfaced in the dashboard. We must never echo the
    # raw value of an ANTHROPIC_API_KEY or similar back to the user.
    summary = "Setup answers provided:\n" + "\n".join(
        f"- {q}: {_mask_secret_value(a)}" for q, a in existing.items()
    )
    msg = await db.save_message(
        session_id=session_id,
        turn=session.get("current_turn", 0),
        actor="HUMAN",
        content=summary,
    )
    await _emit(session_id, {"event": "new_message", "message": msg})

    # Wake the loop with a sentinel value (None content; loop checks docs_state)
    info["human_reply_content"] = "__SETUP_ANSWERED__"
    info["human_reply_event"].set()
    return msg


async def _session_loop(session_id: str, opening_prompt: str | None):
    """Main conversation loop — orchestrates docs through Claude One/Code."""
    info = _active.get(session_id)
    if info is None:
        return

    try:
        session = await db.get_session(session_id)
        enabled = set(session.get("actors_enabled", []))
        system_prompts = session.get("system_prompts", {}) or {}
        docs_state = session.get("docs_state") or _docs_state_default()

        # Self-heal: docs may be left in transient states across a process
        # restart (kill -9, launchd reload, machine sleep). Without this scan
        # the session would resume into a state _prepare_next_doc can't
        # recognise and either silently terminate or wedge waiting for a
        # form the dashboard can't render. Canonical statuses are:
        # pending / setup_pending / running / verified / verification_failed.
        # We accept those and reset everything else.
        _CANONICAL_STATUSES = {
            "pending", "setup_pending", "running",
            "verified", "verification_failed", "skipped",
        }
        _docs_for_heal = (docs_state.get("docs") or [])
        _healed = False
        for _d in _docs_for_heal:
            _status = _d.get("status") or ""
            # setup_pending with no real questions — flip back to pending so
            # _prepare_next_doc re-runs Groq instead of waiting on an empty
            # form. (Most common cause: Groq returned [""] or the placeholder
            # detector added an entry that filtered out as whitespace-only.)
            if _status == "setup_pending":
                _qs = [q for q in (_d.get("setup_questions") or [])
                       if isinstance(q, str) and q.strip()]
                if not _qs:
                    _d["status"] = "pending"
                    _d["setup_questions"] = []
                    _healed = True
                    logger.warning(
                        f"[{session_id}] Self-heal: doc '{_d.get('filename', '?')}' "
                        f"was setup_pending with no real questions — reset to pending"
                    )
                continue
            # Any non-canonical status — surface and reset to pending. This
            # covers historic statuses like "building" that may live in
            # older DB rows, or anything a future code path leaves behind.
            if _status and _status not in _CANONICAL_STATUSES:
                _d["status"] = "pending"
                _healed = True
                logger.warning(
                    f"[{session_id}] Self-heal: doc '{_d.get('filename', '?')}' "
                    f"had unknown status={_status!r} — reset to pending"
                )
        if _healed:
            await _save_docs_state(session_id, docs_state)

        # Snapshot advanced settings for the lifetime of this loop. Re-reading
        # per turn would let live edits take effect mid-session, but doing so
        # would also race with the API. Snapshot is the safer trade-off.
        adv = _config.get_advanced()
        max_turns_per_doc = int(adv.get("max_turns_per_doc") or MAX_TURNS_PER_DOC)
        cc_max_retries = int(adv.get("cc_max_retries") or CC_MAX_RETRIES)
        loop_threshold = int(adv.get("loop_threshold") or 12)
        git_auto_commit = bool(adv.get("git_auto_commit", True))
        groq_verification_enabled = bool(adv.get("groq_verification", True))
        checkpoints_enabled = bool(adv.get("session_checkpoints", True))

        current_actor = "CLAUDE_ONE"
        next_content: str | None = None

        # Honour an explicit opening_prompt (chat-only sessions / legacy).
        if opening_prompt:
            next_content = opening_prompt
        elif not (docs_state.get("docs") or []):
            # No docs uploaded → fall back to last-injected content / hello
            transcript = session.get("transcript", [])
            if transcript:
                next_content = transcript[-1]["content"]
            else:
                next_content = "Hello! What would you like to work on?"

        # ── Upfront credential collection (UX FIX) ───────────────────────
        # Before launching the doc loop: scan EVERY doc for credential
        # placeholders, build one combined form, and pause until the human
        # has provided values for every credential the build will need.
        # The build then runs autonomously — no mid-session interruptions
        # to ask for an API key Doc 17 needs while Doc 3 is building.
        #
        # Skipped when:
        #   - No docs uploaded (chat-only session).
        #   - session_setup already complete (rehydrate after restart).
        #   - Zero credential placeholders across the doc set.
        #
        # Stored under docs_state["session_setup"] so it survives a
        # process kill — on rehydrate we resume the same form, never
        # re-asking for credentials the user already provided.
        if (docs_state.get("docs") or []) and not opening_prompt:
            _cfg_now = _config.get_config() or {}
            _groq_key_for_setup = (_cfg_now.get("groq") or {}).get("api_key", "") or ""
            _groq_model_for_setup = (_cfg_now.get("groq") or {}).get("model", "") or ""
            paused = await _run_session_setup_phase(
                session_id, info, docs_state,
                _groq_key_for_setup, _groq_model_for_setup,
            )
            if paused:
                # Form is showing — wait for the human to submit. The
                # submit_setup_answers handler sets human_reply_event with
                # the __SETUP_ANSWERED__ sentinel; we then re-load
                # docs_state and continue.
                logger.info(f"[{session_id}] paused at session-setup; awaiting bulk submit")
                await info["human_reply_event"].wait()
                info["human_reply_event"].clear()
                # Refetch docs_state — the submit handler updated it.
                session = await db.get_session(session_id)
                docs_state = session.get("docs_state") or _docs_state_default()

        # Existing-project scan — runs ONCE per session before the first
        # doc. Counts files, detects the stack, reads + summarises the
        # README. Result is stashed on info["existing_project_scan"]; the
        # next `_compose_doc_opening` call renders it as a preamble on the
        # first doc only. Empty folders / chat-only sessions skip cheaply.
        if not info.get("existing_project_scan"):
            try:
                _sess_scan = await db.get_session(session_id) or {}
                _pdir_scan = _sess_scan.get("project_dir") or ""
                if _pdir_scan:
                    _scan = _scan_existing_project(_pdir_scan)
                    if not _scan.get("empty"):
                        _scan_key = _anthropic_api_key()
                        _scan["readme_summary"] = await _summarize_readme_via_haiku(
                            _scan.get("readme_text") or "",
                            _scan_key,
                            session_id=session_id,
                        )
                        logger.info(
                            f"[{session_id}] existing-project scan: "
                            f"{_scan.get('file_count')} files, "
                            f"stacks={_scan.get('stacks') or []}, "
                            f"readme={'yes' if _scan.get('readme_path') else 'no'}"
                        )
                    info["existing_project_scan"] = _scan
            except Exception as e:
                logger.warning(
                    f"[{session_id}] existing-project scan failed: {e}"
                )
                info["existing_project_scan"] = {"empty": True}

        while True:
            # Check pause
            await info["pause_event"].wait()

            # Check turn limit
            session = await db.get_session(session_id)
            if session["current_turn"] >= session["max_turns"]:
                logger.info(f"Session {session_id} hit turn limit ({session['max_turns']})")
                await _set_error(
                    session_id,
                    "max_turns_reached",
                    f"Max turns reached ({session['max_turns']}). Extend with +10 more or stop and save.",
                )
                return

            # Resolve API credentials each turn (so user can rotate without restart)
            cfg = _config.get_config() or {}
            anth_cfg = cfg.get("anthropic") or {}
            api_key = anth_cfg.get("api_key", "") or ""
            # Once a fallback fires for this session, info["effective_model"]
            # pins the model for the rest of the build — config changes are
            # ignored until the session ends. Until then, follow config so a
            # mid-build model swap in Settings still takes effect.
            session_info_now = _active.get(session_id) or {}
            pinned_model = session_info_now.get("effective_model") or ""
            model = pinned_model or (anth_cfg.get("model", "") or "")
            # IMP 2 — overnight mode. When enabled, force the cheaper/more
            # stable Sonnet for every turn (unless an explicit session pin
            # already overrode the config). The effective_model pin still
            # wins, so a session pinned to Opus after a fallback stays that
            # way even if overnight is toggled mid-build.
            overnight_on = bool(
                (cfg.get("advanced") or {}).get("overnight_mode", False)
            )
            if overnight_on and not pinned_model:
                model = "claude-sonnet-4-6"
            # U4 — per-task routing. If the previous CC delegation was
            # classified, honour that classification for *this* Claude One
            # turn. Skipped under effective_model pinning or overnight_mode
            # (both are more authoritative). One-shot — cleared after use.
            if not pinned_model and not overnight_on:
                _u4_next = (session_info_now or {}).get("next_one_model")
                if _u4_next:
                    model = _u4_next
                    session_info_now["next_one_model"] = None
            groq_cfg = cfg.get("groq") or {}
            groq_key = groq_cfg.get("api_key", "") or ""
            groq_model = groq_cfg.get("model", "") or ""
            if not api_key:
                await _set_error(
                    session_id,
                    "no_api_key",
                    "API key required — go to Settings and add your Anthropic API key, then click Retry.",
                )
                return

            # ── Doc orchestration: when we don't have content queued, look at
            # the next doc. May produce an opening message, complete the
            # session, or pause to wait for human-supplied setup answers.
            if next_content is None:
                # Always reload state — setup answers may have been merged
                # while we were paused.
                session = await db.get_session(session_id)
                docs_state = session.get("docs_state") or _docs_state_default()
                opening, completed = await _prepare_next_doc(
                    session_id, info, docs_state, groq_key, groq_model
                )
                if completed:
                    logger.info(f"[{session_id}] All docs complete — session done")
                    final_msg = await db.save_message(
                        session_id=session_id,
                        turn=session.get("current_turn", 0),
                        actor="SYSTEM",
                        content="All build documents complete. 🎉",
                    )
                    await _emit(session_id, {"event": "new_message", "message": final_msg})
                    if await _finalize_build_or_retry_splits(session_id, info):
                        return
                    next_content = None
                    current_actor = "CLAUDE_ONE"
                    continue
                if opening is None:
                    # Setup answers required. Pause loop until UI submits them.
                    info["human_reply_content"] = None
                    info["human_reply_event"].clear()
                    await db.update_session_status(session_id, "waiting")
                    await _emit(session_id, {"event": "status_change", "status": "waiting"})
                    _start_waiting_reminder(session_id)
                    await info["human_reply_event"].wait()
                    _cancel_waiting_reminder(session_id)
                    info["human_reply_content"] = None
                    await db.update_session_status(session_id, "running")
                    await _emit(session_id, {"event": "status_change", "status": "running"})
                    # Loop again — _prepare_next_doc will re-read docs_state
                    # and now find status=setup_pending with answers, then
                    # transition to running and return the opening message.
                    continue
                next_content = opening
                current_actor = "CLAUDE_ONE"

            # FIX 3 — complex-doc 30-minute wall-clock budget. If the doc is
            # flagged complex and has been in progress for >30 minutes, route
            # once to Claude One with a force-commit/DONE directive. Prevents
            # any single doc from consuming the entire session.
            try:
                _tb_docs_state = (await db.get_session(session_id) or {}).get("docs_state") or {}
                _tb_idx = _tb_docs_state.get("current_index", 0)
                _tb_docs = _tb_docs_state.get("docs") or []
                _tb_doc = _tb_docs[_tb_idx] if 0 <= _tb_idx < len(_tb_docs) else {}
                _tb_fname = _tb_doc.get("filename", "")
                _tb_started = info.get("doc_started_at")
                if (
                    _is_complex_doc_filename(_tb_fname)
                    and _tb_started is not None
                    and (_time.time() - float(_tb_started)) > 30 * 60
                    and not info.get("time_budget_sent")
                ):
                    info["time_budget_sent"] = True
                    minutes = int((_time.time() - float(_tb_started)) / 60)
                    logger.warning(
                        f"[{session_id}] FIX 3: complex doc {_tb_fname} exceeded "
                        f"30-minute budget ({minutes} min) — routing to Claude "
                        f"One for force-commit/DONE"
                    )
                    budget_msg = await db.save_message(
                        session_id=session_id,
                        turn=session.get("current_turn", 0),
                        actor="SYSTEM",
                        content=(
                            f"⏱ Complex doc {_tb_fname} exceeded 30-min budget "
                            f"({minutes} min). Forcing Claude One to commit "
                            f"current progress and send [DONE]."
                        ),
                    )
                    await _emit(session_id, {"event": "new_message", "message": budget_msg})
                    next_content = (
                        "[SYSTEM — time budget exceeded]\n"
                        "Time budget exceeded for this document. Commit whatever "
                        "has been built so far and send [DONE]. Perfection is "
                        "not required."
                    )
                    current_actor = "CLAUDE_ONE"
            except Exception as _tb_err:
                logger.debug(f"[{session_id}] time-budget check skipped: {_tb_err}")

            # U2 — 30-minute context refresh. Prepend a CONTEXT REFRESH
            # block to Claude One's next user message every 30 minutes of
            # build time so context drift doesn't erode focus on very long
            # overnight runs. One injection per 30-min window; only fires
            # for CLAUDE_ONE (the planner) — worker/verifier turns are
            # already short-horizon.
            try:
                now_s = _time.time()
                last_ref = info.get("last_context_refresh_at")
                if (
                    current_actor == "CLAUDE_ONE"
                    and (last_ref is None or (now_s - float(last_ref)) >= 30 * 60)
                ):
                    info["last_context_refresh_at"] = now_s
                    _cr_session = await db.get_session(session_id) or {}
                    _cr_docs = (_cr_session.get("docs_state") or {}).get("docs") or []
                    _cr_idx = (_cr_session.get("docs_state") or {}).get("current_index", 0)
                    _cr_current = (
                        _cr_docs[_cr_idx].get("filename", "")
                        if 0 <= _cr_idx < len(_cr_docs) else ""
                    )
                    _cr_completed = [
                        d.get("filename", "")
                        for d in _cr_docs
                        if d.get("status") in ("verified", "completed")
                    ]
                    refresh_block = (
                        "[CONTEXT REFRESH]\n"
                        f"You are building {_cr_session.get('name','')}. "
                        f"Current doc: {_cr_current}. "
                        f"Completed so far: "
                        f"{', '.join(_cr_completed) if _cr_completed else '(none)'}. "
                        "Stay focused on the current task only.\n\n"
                    )
                    next_content = refresh_block + next_content
                    logger.info(
                        f"[{session_id}] U2: injected 30-min context refresh "
                        f"(doc={_cr_current})"
                    )
            except Exception as _cr_err:
                logger.debug(f"[{session_id}] context refresh skipped: {_cr_err}")

            # Build the user-message content (just the content + optional watcher nudge)
            user_content = next_content
            if info.get("pending_watcher_nudge"):
                user_content = f"[Watcher note: {info['pending_watcher_nudge']}]\n\n" + user_content
                info["pending_watcher_nudge"] = ""

            actor_history = info["actor_messages"].setdefault(current_actor, [])
            actor_history.append({"role": "user", "content": user_content})

            # U2 — history summarisation. When the actor's history exceeds
            # 40 messages, collapse the oldest 20 into a single Haiku-
            # generated summary before the old S3 drop kicks in. We keep
            # the first message (doc-text anchor for prompt-caching) and
            # the most-recent 20, inserting the summary between them. On
            # summariser failure we fall through to the S3 drop behaviour.
            if len(actor_history) > 40:
                try:
                    _anth_key = _anthropic_api_key()
                    head = actor_history[:1]
                    to_summarise = actor_history[1:21]
                    tail = actor_history[21:]
                    summary_text = ""
                    if _anth_key and to_summarise:
                        summary_text = await llm_client.summarize_history(
                            to_summarise, _anth_key,
                        )
                    if summary_text:
                        summary_msg = {
                            "role": "user",
                            "content": (
                                "[PRIOR CONVERSATION SUMMARY — "
                                f"{len(to_summarise)} messages compacted]\n"
                                + summary_text
                            ),
                        }
                        info["actor_messages"][current_actor] = head + [summary_msg] + tail
                        actor_history = info["actor_messages"][current_actor]
                        logger.info(
                            f"[{session_id}] U2: {current_actor} history "
                            f"summarised ({len(to_summarise)} msgs -> 1 summary, "
                            f"now {len(actor_history)})"
                        )
                except Exception as _sum_err:
                    logger.warning(
                        f"[{session_id}] U2 summarise failed, falling through "
                        f"to S3 trim: {_sum_err}"
                    )

            # S3: memory-leak guard. Cap per-actor history at 100 messages;
            # when hit, keep the first message (carries doc text + cache anchor)
            # and the most-recent 50. Note: llm_client.py also has an N1 token
            # trim, but that's bytes-based and applies per call. This one is
            # message-count-based and applies to the long-lived in-memory list.
            if len(actor_history) > 100:
                head = actor_history[:1]
                tail = actor_history[-50:]
                info["actor_messages"][current_actor] = head + tail
                actor_history = info["actor_messages"][current_actor]
                logger.warning(
                    f"[{session_id}] S3: {current_actor} history trimmed to prevent memory growth "
                    f"(100 -> {len(actor_history)})"
                )

            # Build the system prompt. For CLAUDE_ONE, prepend the
            # existing-project context block (if present) so the planner
            # sees repo layout, stack, recent commits, and the README
            # summary from turn 1 — same content as the first-doc
            # preamble but promoted to system scope so it persists.
            _user_persona = system_prompts.get(current_actor, "") or ""
            if current_actor == "CLAUDE_ONE":
                _scan = (info or {}).get("existing_project_scan") or {}
                _ep_block = _existing_project_system_block(_scan)
                if _ep_block:
                    _user_persona = (
                        _ep_block + "\n" + _user_persona
                        if _user_persona else _ep_block
                    )
            system_prompt = _build_system_prompt(
                current_actor,
                _user_persona,
                enabled,
            )

            # 5C: mint a trace_id per Anthropic call so log lines, persisted
            # usage rows, and any error message a user sees in the dashboard
            # all share one searchable token. Re-minted each turn, so even
            # within a single session every assistant invocation is unique.
            turn_trace_id = _new_trace_id()
            info["current_trace_id"] = turn_trace_id

            logger.info(f"[{session_id}] [trace={turn_trace_id}] Sending to {current_actor}: {next_content[:80]}...")
            await _emit(session_id, {
                "event": "status_change",
                "status": "running",
                "detail": f"Sending to {current_actor}...",
            })

            # OPT 1 — point the cache keepalive at the prompt this turn is
            # about to cache, so its 4-min pings hit the same cache key.
            _ka = info.get("cache_keepalive")
            if _ka is not None:
                try:
                    _ka.update_system_prompt(system_prompt)
                    if model:
                        _ka.update_model(model)
                except Exception as _ka_err:
                    logger.debug(f"[{session_id}] keepalive update failed: {_ka_err}")

            # Live-stream tokens to the dashboard so the user sees Claude
            # typing rather than waiting for the full reply. fast_mode is
            # re-read every turn so a Settings toggle takes effect immediately.
            # Fast Mode is OPUS-ONLY — once a session has fallen back to
            # Sonnet (effective_model pinned to claude-sonnet-*), force the
            # flag off so we never resend speed:"fast" with Sonnet and trip
            # a 400 from the API.
            cfg_now = _config.get_config() or {}
            fast_mode_now = bool((cfg_now.get("anthropic") or {}).get("fast_mode", False))
            if fast_mode_now and not (model or "").startswith("claude-opus"):
                fast_mode_now = False

            _streaming_actor = current_actor
            await _emit(session_id, {
                "event": "streaming_start",
                "actor": _streaming_actor,
            })

            async def _on_token(text: str):
                await _emit(session_id, {
                    "event": "streaming_token",
                    "actor": _streaming_actor,
                    "text": text,
                })

            try:
                reply, usage = await send_message(
                    actor=current_actor,
                    messages=actor_history,
                    system_prompt=system_prompt,
                    api_key=api_key,
                    model=model,
                    on_token=_on_token,
                    fast_mode=fast_mode_now,
                    trace_id=turn_trace_id,
                    session_id=session_id,
                )
            except LLMError as e:
                # Tell the dashboard to drop the live-typing card before
                # surfacing the error (otherwise it lingers as a half-message).
                await _emit(session_id, {
                    "event": "streaming_end",
                    "actor": _streaming_actor,
                    "success": False,
                })
                # Roll back the unsent user message so retry can re-send it
                actor_history.pop()
                logger.error(f"[{session_id}] [trace={turn_trace_id}] LLM error: {e}")
                if e.status_code == 401:
                    await _set_error(
                        session_id,
                        "no_api_key",
                        "Anthropic rejected the API key (401). Update it in Settings and click Retry.",
                        trace_id=turn_trace_id,
                    )
                elif getattr(e, "kind", "") == "timeout":
                    await _set_error(
                        session_id,
                        "turn_timeout",
                        f"Anthropic call timed out for {current_actor}: {e}\n\nClick Retry to resend.",
                        trace_id=turn_trace_id,
                    )
                elif e.status_code in (429, 529):
                    # All 5 backoff retries exhausted on a transient rate-limit
                    # status — give the account a 5-minute breather and let the
                    # dashboard show its prominent retry banner + countdown.
                    await _set_error(
                        session_id,
                        "rate_limited",
                        (
                            "Anthropic rate limit hit — brief pause. The "
                            "dashboard will auto-retry in 30 seconds "
                            "(up to 3 attempts)."
                        ),
                        trace_id=turn_trace_id,
                    )
                    # Fire Discord ping with countdown — background task so
                    # the per-minute edits don't block return. Pulls the
                    # current doc label from docs_state at trigger time.
                    try:
                        sess_now = await db.get_session(session_id) or {}
                        ds = sess_now.get("docs_state") or {}
                        docs = ds.get("docs") or []
                        idx = ds.get("current_index", 0)
                        doc_label = ""
                        if 0 <= idx < len(docs):
                            doc_label = docs[idx].get("title") or docs[idx].get("path") or ""
                        asyncio.create_task(_rate_limit_discord_loop(
                            session_id=session_id,
                            session_name=sess_now.get("name") or "(unnamed)",
                            doc_label=doc_label,
                            turn=int(sess_now.get("current_turn") or 0),
                        ))
                    except Exception as ping_err:
                        logger.warning(
                            f"[{session_id}] failed to schedule rate-limit Discord ping: {ping_err}"
                        )
                else:
                    await _set_error(
                        session_id,
                        "api_error",
                        f"Anthropic API call failed for {current_actor}: {e}\n\nClick Retry to resend.",
                        trace_id=turn_trace_id,
                    )
                return
            await _emit(session_id, {
                "event": "streaming_end",
                "actor": _streaming_actor,
                "success": True,
            })

            # FIX 1 — truncated-reply continuation. When Anthropic stops on
            # max_tokens AND the reply has no routing tag, the turn has no
            # addressee and the loop would fall back to routing_inferred=True
            # (routed to HUMAN). Instead, re-ask up to 2 times to finish with
            # an explicit routing tag. This only runs for Claude One (the
            # routing decision-maker). If both retries still truncate with
            # no tag, we accept the best reply we have and let the normal
            # routing-inferred path handle it.
            if current_actor == "CLAUDE_ONE":
                def _has_any_routing_tag(t: str) -> bool:
                    tl = (t or "").lower()
                    return (
                        "[to:claude_one]" in tl
                        or "[to:claude_two]" in tl
                        or "[to:claude_code]" in tl
                        or "[to:human]" in tl
                        or "[done]" in tl
                    )

                cont_attempts = 0
                working_history = list(actor_history)
                while (
                    usage.get("stop_reason") == "max_tokens"
                    and not _has_any_routing_tag(reply)
                    and cont_attempts < 2
                ):
                    cont_attempts += 1
                    logger.warning(
                        f"[{session_id}] FIX 1: Claude One reply truncated with no "
                        f"routing tag — continuation attempt {cont_attempts}/2"
                    )
                    working_history.append({"role": "assistant", "content": reply})
                    working_history.append({
                        "role": "user",
                        "content": (
                            "[SYSTEM — your previous reply was truncated at the "
                            "output-token limit and contained no routing tag. "
                            "Continue where you left off and end the reply with "
                            "an explicit routing tag: [TO:CLAUDE_CODE], "
                            "[TO:HUMAN], or [DONE].]"
                        ),
                    })
                    try:
                        cont_reply, cont_usage = await send_message(
                            actor=current_actor,
                            messages=working_history,
                            system_prompt=system_prompt,
                            api_key=api_key,
                            model=model,
                            fast_mode=fast_mode_now,
                            trace_id=turn_trace_id,
                            session_id=session_id,
                        )
                    except Exception as cont_err:
                        logger.warning(
                            f"[{session_id}] FIX 1: continuation call failed: "
                            f"{cont_err} — keeping original reply"
                        )
                        break
                    if cont_reply:
                        reply = (reply + "\n\n" + cont_reply).strip()
                        try:
                            for k in ("input_tokens", "output_tokens",
                                      "cache_read_tokens", "cache_write_tokens"):
                                usage[k] = (usage.get(k) or 0) + (cont_usage.get(k) or 0)
                            usage["stop_reason"] = cont_usage.get("stop_reason", "")
                        except Exception:
                            pass

            actor_history.append({"role": "assistant", "content": reply})

            # Detect a permanent model fallback. llm_client may have switched
            # models inside the call (e.g. Opus->Sonnet on a "rate limit of 0"
            # 429); when it does, usage["model"] reflects the model that
            # actually ran. Pin it for the rest of the session and tell the
            # dashboard so the user sees a clear, non-scary explanation.
            actual_model = (usage.get("model") or "").strip()
            if (
                actual_model
                and actual_model != model
                and info.get("effective_model") != actual_model
            ):
                info["effective_model"] = actual_model
                try:
                    await db.update_session_effective_model(session_id, actual_model)
                except Exception as e:
                    logger.warning(
                        f"[{session_id}] failed to persist effective_model: {e}"
                    )
                logger.warning(
                    f"[{session_id}] Session pinned to {actual_model} "
                    f"(was {model}) — Opus rate-limited."
                )
                await _emit(session_id, {
                    "event": "effective_model_changed",
                    "from_model": model,
                    "to_model": actual_model,
                    "reason": "opus_rate_limited",
                    "message": (
                        "Opus unavailable — session switched to Sonnet. "
                        "Build will continue normally."
                    ),
                })

            # ── Proactive token-budget switch ────────────────────────────
            # llm_client surfaces Anthropic's per-call rate-limit headroom on
            # the usage dict. When we're still on Opus and the bucket dips
            # below 15%, switch to Sonnet *before* the next call hits a hard
            # 429 — this avoids the existing reactive fallback's mid-build
            # stall (the reactive path retries, surfaces a banner, and then
            # falls back; we'd rather skip all of that). One-way switch:
            # once flipped to Sonnet, the session stays on Sonnet for the
            # rest of the build even if headroom recovers.
            try:
                pct = usage.get("tokens_remaining_pct")
                current_effective = (info.get("effective_model") or actual_model or model or "")
                if (
                    pct is not None
                    and pct < 0.15
                    and current_effective.startswith("claude-opus")
                ):
                    info["effective_model"] = SONNET_FALLBACK_MODEL
                    try:
                        await db.update_session_effective_model(
                            session_id, SONNET_FALLBACK_MODEL
                        )
                    except Exception as e:
                        logger.warning(
                            f"[{session_id}] failed to persist proactive effective_model: {e}"
                        )
                    remaining = usage.get("tokens_remaining")
                    limit = usage.get("tokens_limit")
                    logger.warning(
                        f"[{session_id}] Proactive token-budget switch: "
                        f"{remaining}/{limit} ({pct * 100:.1f}%) remaining on "
                        f"{current_effective} — pinning to {SONNET_FALLBACK_MODEL}"
                    )
                    notice_text = (
                        "Approaching token limit — switching to Sonnet to "
                        "protect build continuity"
                    )
                    await _emit(session_id, {
                        "event": "effective_model_changed",
                        "from_model": current_effective,
                        "to_model": SONNET_FALLBACK_MODEL,
                        "reason": "token_budget_threshold",
                        "tokens_remaining": remaining,
                        "tokens_limit": limit,
                        "tokens_remaining_pct": pct,
                        "message": notice_text,
                    })
                    # Persist a SYSTEM transcript card so the operator sees
                    # the switch in the same place as other guard events.
                    notice_msg = await db.save_message(
                        session_id=session_id,
                        turn=session.get("current_turn", 0) or 0,
                        actor="SYSTEM",
                        content=(
                            f"\u26a0 {notice_text}. Headroom was "
                            f"{remaining}/{limit} tokens "
                            f"({pct * 100:.1f}%)."
                        ),
                    )
                    await _emit(session_id, {"event": "new_message", "message": notice_msg})
            except Exception as e:
                logger.warning(
                    f"[{session_id}] proactive token-budget check failed: {e}"
                )

            # Track + broadcast token usage so the dashboard cost tracker can
            # update live. `usage` includes per-call counts and computed cost;
            # totals carry the running session sum.
            totals = _accumulate_cost(info["cost_totals"], usage)
            await _emit(session_id, {
                "event": "token_usage",
                "usage": usage,
                "totals": totals,
            })
            # Persist running cost — Settings → Usage panel reads this.
            try:
                await db.update_session_cost(
                    session_id,
                    totals.get("total_cost_usd", 0.0),
                    totals.get("saved_by_cache_usd", 0.0),
                )
            except Exception as e:
                logger.warning(f"[{session_id}] failed to persist cost: {e}")

            # ADD 5: cost-cap watchdog. Returns True if a per-session or
            # daily cap was hit — pause the loop and exit cleanly. Operator
            # can resume via the dashboard once they've reviewed spend.
            if await _check_cost_caps(session_id, info):
                return

            # B2: redact any leaked API-key-shaped tokens before persisting
            # OR forwarding to another actor. Done once here so DB, transcript
            # event, AND downstream actor message all see the cleaned text.
            redacted_reply = _redact_secrets(reply)
            if redacted_reply != reply:
                logger.warning(f"[{session_id}] B2: redacted secret-shaped token(s) from {current_actor} reply")
            reply = redacted_reply

            # Increment turn and save the reply
            turn = await db.increment_turn(session_id)

            # SY4: every 50 turns, truncate the SQLite WAL so it can't grow
            # unbounded across long-running multi-day builds. Best-effort.
            if turn > 0 and turn % 50 == 0:
                try:
                    await db.wal_checkpoint_truncate()
                except Exception as e:
                    logger.debug(f"[{session_id}] SY4 wal_checkpoint skipped: {e}")

            routing = parse_routing_tag(reply, current_actor, enabled)

            # FIX 2 — self-routing pause threshold. A single self-route is a
            # momentary lapse (already rerouted to HUMAN by routing.py); 3 in
            # a row means Claude One is stuck in a soliloquy loop. Track it
            # and hard-pause the session at 3 consecutive self-route events
            # so the operator can redirect manually. Any turn that involves
            # a different actor resets the counter.
            was_self_route = bool(
                routing.note and "attempted to route to itself" in routing.note.lower()
            )
            if was_self_route:
                info["consecutive_self_routes"] = info.get("consecutive_self_routes", 0) + 1
                if info["consecutive_self_routes"] >= 3:
                    logger.error(
                        f"[{session_id}] FIX 2: {info['consecutive_self_routes']} "
                        f"consecutive self-routes — pausing session for human review"
                    )
                    if _overnight_ping_allowed("self_route_loop"):
                        try:
                            await notify_human_needed(
                                session_name=session["name"],
                                session_id=session_id,
                                question="Claude One is looping — needs human direction",
                            )
                        except Exception as e:
                            logger.warning(f"[{session_id}] FIX 2 Discord notify failed: {e}")
                    info["status"] = "paused"
                    await db.update_session_status(session_id, "paused")
                    await _emit(session_id, {
                        "event": "auto_paused",
                        "reason": "consecutive_self_routes",
                        "count": info["consecutive_self_routes"],
                    })
                    return
            else:
                if info.get("consecutive_self_routes", 0):
                    logger.info(
                        f"[{session_id}] FIX 2 self-route counter reset "
                        f"(was {info['consecutive_self_routes']})"
                    )
                info["consecutive_self_routes"] = 0

            # B1: philosophical/off-topic loop nudge. If the reply drifts into
            # AI self-reflection during a build (and isn't being routed to the
            # human, where such talk could be legitimate), queue a one-line
            # nudge into the next user message via pending_watcher_nudge.
            try:
                lc_reply = (reply or "").lower()
                is_offtopic = (
                    routing.target != "HUMAN"
                    and not routing.is_done
                    and any(p in lc_reply for p in _OFFTOPIC_PHRASES)
                )
                if is_offtopic:
                    info["pending_watcher_nudge"] = _OFFTOPIC_NUDGE
                    logger.warning(f"[{session_id}] B1: off-topic phrasing detected — nudging back to build")
            except Exception:
                pass

            msg = await db.save_message(
                session_id=session_id,
                turn=turn,
                actor=current_actor,
                content=reply,
                routing_tag=f"[TO:{routing.target}]" if not routing.is_done else "[DONE]",
                routing_target=routing.target,
                routing_inferred=routing.routing_inferred,
                routing_note=routing.note,
            )
            await _emit(session_id, {"event": "new_message", "message": msg})

            # Per-call usage persistence — additive to sessions.total_cost_usd
            # so the doc/model attribution query becomes a SQL one-liner
            # instead of inference from checkpoints. Linked to the assistant
            # reply via message_id; cost_totals / cost_category paths unchanged.
            try:
                _cu_docs = (docs_state.get("docs") or []) if isinstance(docs_state, dict) else []
                _cu_idx = docs_state.get("current_index", 0) if isinstance(docs_state, dict) else 0
                _cu_doc_filename: str | None = None
                if 0 <= _cu_idx < len(_cu_docs):
                    _cu_doc_filename = _cu_docs[_cu_idx].get("filename") or None
                await db.save_call_usage(
                    session_id=session_id,
                    message_id=(msg.get("message_id") if isinstance(msg, dict) else None),
                    model_id=(usage.get("model") or model or ""),
                    actor=current_actor,
                    doc_filename=_cu_doc_filename,
                    input_tokens=int(usage.get("input_tokens") or 0),
                    output_tokens=int(usage.get("output_tokens") or 0),
                    cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
                    cache_write_tokens=int(usage.get("cache_write_tokens") or 0),
                    cache_ttl=str(usage.get("cache_ttl") or "1h"),
                    total_cost_usd=float(usage.get("total_cost_usd") or 0.0),
                )
            except Exception as _cu_err:
                logger.warning(
                    f"[{session_id}] save_call_usage failed (non-fatal): {_cu_err}"
                )

            # Per-turn checkpoint — gated by Settings → Advanced.
            if checkpoints_enabled:
                cp_payload = {
                    "session_id": session_id,
                    "turn": turn,
                    "actor": current_actor,
                    "routing_target": routing.target,
                    "routing_done": routing.is_done,
                    "docs_state": (await db.get_session(session_id) or {}).get("docs_state") or {},
                    "current_doc_turns": info.get("current_doc_turns", 0),
                    "cost_totals": info.get("cost_totals") or _empty_cost_totals(),
                    "saved_at": _time.time(),
                }
                _write_checkpoint(session_id, turn, cp_payload)

            logger.info(f"[{session_id}] {current_actor} replied (turn {turn}), routing to {routing.target}")

            # ── Per-doc turn counter: ping "still running" once we cross
            # max_turns_per_doc (default 50). Reset the per-doc counter and
            # the ping flag at 2× the threshold so a long doc still gets a
            # second/third notification rather than going silent forever.
            # Never pause — this is purely a notification.
            info["current_doc_turns"] = info.get("current_doc_turns", 0) + 1
            if (
                info["current_doc_turns"] >= max_turns_per_doc
                and not info.get("still_running_pinged")
                and _overnight_ping_allowed("still_running")
            ):
                info["still_running_pinged"] = True
                try:
                    docs_state = (await db.get_session(session_id) or {}).get("docs_state") or {}
                    docs = docs_state.get("docs") or []
                    idx = docs_state.get("current_index", 0)
                    label = ""
                    if 0 <= idx < len(docs):
                        d = docs[idx]
                        label = f"Doc #{d.get('order', '?')} ({d.get('filename', '')})"
                    await notify_human_needed(
                        session_name=session["name"],
                        session_id=session_id,
                        question=(
                            f"{label or 'Current build'} is still running after "
                            f"{info['current_doc_turns']} turns. The session keeps going — "
                            "open the dashboard to check on it."
                        ),
                        progress=_progress_context(session),
                    )
                except Exception as e:
                    logger.warning(f"Still-running ping failed: {e}")
            # Reset at 2× the threshold so subsequent crossings re-ping.
            elif (
                info.get("still_running_pinged")
                and info["current_doc_turns"] >= 2 * max_turns_per_doc
            ):
                info["still_running_pinged"] = False
                info["current_doc_turns"] = 0

            # ── Git checkpoint every N turns ─────────────────────────
            if turn % GIT_CHECKPOINT_INTERVAL == 0 and session.get("project_dir"):
                try:
                    _git_checkpoint(session["project_dir"], turn, session["name"])
                except Exception as e:
                    logger.warning(f"Git checkpoint error: {e}")

            # ── Discord progress ping every N turns ──────────────────
            if turn % PROGRESS_PING_INTERVAL == 0:
                try:
                    import re
                    summary = re.sub(r"\[TO:\w+\]|\[DONE\]", "", reply).strip()[:200]
                    await send_progress_update(
                        session_name=session["name"],
                        session_id=session_id,
                        turn=turn,
                        max_turns=session["max_turns"],
                        current_actor=current_actor,
                        last_action_summary=summary,
                    )
                except Exception as e:
                    logger.warning(f"Progress ping failed: {e}")

            # ── Near-limit Discord ping ──────────────────────────────
            remaining = session["max_turns"] - turn
            if remaining == NEAR_LIMIT_WARNING and not info.get("near_limit_pinged"):
                info["near_limit_pinged"] = True
                try:
                    await notify_human_needed(
                        session_name=session["name"],
                        session_id=session_id,
                        question=f"Session has {NEAR_LIMIT_WARNING} turns remaining (turn {turn}/{session['max_turns']}). Want to extend?",
                        progress=_progress_context(session),
                    )
                except Exception as e:
                    logger.warning(f"Near-limit ping failed: {e}")

            # ── Watcher check every N turns ──────────────────────────
            if turn % WATCHER_INTERVAL == 0 and turn > 0:
                try:
                    session_data = await db.get_session(session_id)
                    transcript = session_data.get("transcript", [])
                    original_plan = transcript[0].get("content", "") if transcript else ""
                    project_files = []
                    project_dir = session_data.get("project_dir")
                    if project_dir and os.path.isdir(project_dir):
                        try:
                            for root, dirs, files in os.walk(project_dir):
                                dirs[:] = [d for d in dirs if not d.startswith('.')]
                                for f in files:
                                    rel = os.path.relpath(os.path.join(root, f), project_dir)
                                    project_files.append(rel)
                                    if len(project_files) >= 50:
                                        break
                                if len(project_files) >= 50:
                                    break
                        except Exception:
                            pass
                    verdict = await watcher_check(
                        original_plan=original_plan,
                        recent_transcript=transcript,
                        project_files=project_files,
                        turn=turn,
                        max_turns=session_data["max_turns"],
                    )
                    if verdict:
                        # Persist watcher check to DB and broadcast
                        try:
                            watcher_entry = await db.save_watcher_check(
                                session_id=session_id,
                                turn=turn,
                                verdict=verdict.get("verdict", "unknown"),
                                score=verdict.get("score", 0),
                                reasoning=verdict.get("reasoning", ""),
                                action=verdict.get("action", "continue"),
                                nudge_message=verdict.get("nudge_message", ""),
                                human_alert=verdict.get("human_alert", ""),
                            )
                            await _emit(session_id, {"event": "watcher_check", "entry": watcher_entry})
                        except Exception as e:
                            logger.warning(f"Failed to save watcher check: {e}")

                        action = verdict.get("action", "continue")
                        if action == "nudge":
                            info["pending_watcher_nudge"] = verdict.get("nudge_message", "")
                            watcher_msg_content = f"⟁ Watcher nudge (score {verdict.get('score', '?')}/10): {verdict.get('reasoning', '')}\n\nInjected into next turn: {verdict.get('nudge_message', '')}"
                            watcher_msg = await db.save_message(
                                session_id=session_id,
                                turn=turn,
                                actor="WATCHER",
                                content=watcher_msg_content,
                            )
                            await _emit(session_id, {"event": "new_message", "message": watcher_msg})
                        elif action == "pause_and_ping":
                            watcher_msg_content = f"⟁ Watcher paused session (score {verdict.get('score', '?')}/10): {verdict.get('reasoning', '')}\n\nAlerted human: {verdict.get('human_alert', '')}"
                            watcher_msg = await db.save_message(
                                session_id=session_id,
                                turn=turn,
                                actor="WATCHER",
                                content=watcher_msg_content,
                            )
                            await _emit(session_id, {"event": "new_message", "message": watcher_msg})
                            watcher_question = f"⚠️ Watcher concern: {verdict.get('human_alert', verdict.get('reasoning', 'Unknown issue'))}"
                            try:
                                await notify_human_needed(
                                    session_name=session_data["name"],
                                    session_id=session_id,
                                    question=watcher_question,
                                    progress=_progress_context(session_data),
                                )
                            except Exception as e:
                                logger.warning(f"Watcher human notify failed: {e}")
                            await _ping_human(session_id, session_data, "WATCHER", watcher_question)
                            info["human_reply_content"] = None
                            info["human_reply_event"].clear()
                            await db.update_session_status(session_id, "waiting")
                            await _emit(session_id, {"event": "status_change", "status": "waiting"})
                            _start_waiting_reminder(session_id)
                            await info["human_reply_event"].wait()
                            _cancel_waiting_reminder(session_id)
                            next_content = info["human_reply_content"]
                            info["human_reply_content"] = None
                            await db.update_session_status(session_id, "running")
                            await _emit(session_id, {"event": "status_change", "status": "running"})
                            current_actor = "CLAUDE_ONE"
                            continue
                except Exception as e:
                    logger.warning(f"Watcher integration error: {e}")

            # Track recent actors for loop detection
            info["recent_actors"].append(current_actor)
            if len(info["recent_actors"]) > loop_threshold:
                info["recent_actors"] = info["recent_actors"][-loop_threshold:]

            # Loop detection: if Claude One has been talking to itself for too
            # many turns without delegating to Claude Code or completing the
            # doc, inject a nudge into the next user message and continue.
            # Never pause or Discord-ping the human — only [TO:HUMAN] pauses.
            if len(info["recent_actors"]) >= loop_threshold:
                last_n = info["recent_actors"][-loop_threshold:]
                if all(a == "CLAUDE_ONE" for a in last_n):
                    logger.warning(f"[{session_id}] Loop detected (8 turns of CLAUDE_ONE): auto-nudging")
                    nudge_text = (
                        "[SYSTEM] You have spent several turns thinking without "
                        "making progress on the build document. Either delegate a "
                        "concrete task to Claude Code with [TO:CLAUDE_CODE], "
                        "ping the human with [TO:HUMAN] if you are genuinely "
                        "blocked, or finish with [DONE] if the document is complete."
                    )
                    loop_msg = await db.save_message(
                        session_id=session_id,
                        turn=turn,
                        actor="SYSTEM",
                        content=f"Loop detected — injecting nudge: {nudge_text}",
                    )
                    await _emit(session_id, {"event": "new_message", "message": loop_msg})

                    info["pending_watcher_nudge"] = nudge_text
                    info["recent_actors"].clear()

            # ── Behaviour guards (Phase 1) ──────────────────────────────
            # Catch the failure modes that destroy autonomous overnight
            # builds: stalls, mid-build clarification asks, Claude One
            # writing code itself, premature [DONE]s, empty replies.
            # INJECT loops the same actor with a corrective nudge;
            # ESCALATE pings the human after repeated triggers.
            try:
                session_now = await db.get_session(session_id)
            except Exception:
                session_now = None
            transcript_now = (session_now or {}).get("transcript") or []
            docs_state_now = (session_now or {}).get("docs_state") or _docs_state_default()
            current_doc_index = docs_state_now.get("current_index", 0)
            streak_map = info.setdefault("intervention_streak", {})
            consec = int(streak_map.get(current_actor, 0))
            guard_action, guard_name, guard_guidance = _run_post_reply_guards(
                actor=current_actor,
                reply=reply,
                transcript=transcript_now,
                current_doc_index=current_doc_index,
                consecutive_interventions=consec,
            )

            if guard_action == _GUARD_ACTION_ALLOW:
                streak_map[current_actor] = 0
            elif guard_action == _GUARD_ACTION_INJECT:
                streak_map[current_actor] = consec + 1
                logger.warning(
                    f"[{session_id}] Behaviour guard '{guard_name}' fired "
                    f"on {current_actor} (streak={streak_map[current_actor]})"
                )
                guard_msg = await db.save_message(
                    session_id=session_id,
                    turn=turn,
                    actor="SYSTEM",
                    content=(
                        f"⚠ Behaviour guard ({guard_name}) — re-prompting "
                        f"{current_actor} with correction.\n\n{guard_guidance}"
                    ),
                )
                await _emit(session_id, {"event": "new_message", "message": guard_msg})
                await _emit(session_id, {
                    "event": "guard_intervention",
                    "actor": current_actor,
                    "guard": guard_name,
                    "action": "inject",
                    "streak": streak_map[current_actor],
                })
                next_content = guard_guidance
                # current_actor stays — re-prompt the same actor.
                continue
            elif guard_action == _GUARD_ACTION_ESCALATE:
                streak_map[current_actor] = 0  # reset so post-human-reply works
                logger.warning(
                    f"[{session_id}] Behaviour guard '{guard_name}' "
                    f"escalated to human after {_MAX_CONSECUTIVE_INTERVENTIONS} "
                    f"consecutive interventions on {current_actor}"
                )
                escalation_text = (
                    f"⚠ Behaviour guard escalated to human ({guard_name}) — "
                    f"after {_MAX_CONSECUTIVE_INTERVENTIONS} consecutive "
                    "corrections the agent kept making the same mistake. "
                    f"Pausing for human input.\n\n{guard_guidance}"
                )
                guard_msg = await db.save_message(
                    session_id=session_id,
                    turn=turn,
                    actor="SYSTEM",
                    content=escalation_text,
                )
                await _emit(session_id, {"event": "new_message", "message": guard_msg})
                await _emit(session_id, {
                    "event": "guard_intervention",
                    "actor": current_actor,
                    "guard": guard_name,
                    "action": "escalate",
                })
                # Pause and ping the human — same flow as a [TO:HUMAN].
                info["human_reply_content"] = None
                info["human_reply_event"].clear()
                await db.update_session_status(session_id, "waiting")
                await _emit(session_id, {"event": "status_change", "status": "waiting"})
                _start_waiting_reminder(session_id)
                try:
                    await notify_human_needed(
                        session_name=session.get("name", ""),
                        session_id=session_id,
                        question=(
                            f"Guard '{guard_name}' fired "
                            f"{_MAX_CONSECUTIVE_INTERVENTIONS + 1}× in a row. "
                            f"Latest reply: {(reply or '')[:300]}"
                        ),
                        progress=_progress_context(session_now or session),
                    )
                except Exception as e:
                    logger.warning(f"Guard escalation Discord notify failed: {e}")
                await _ping_human(session_id, session_now or session, current_actor, guard_guidance)
                await info["human_reply_event"].wait()
                _cancel_waiting_reminder(session_id)
                next_content = info["human_reply_content"]
                info["human_reply_content"] = None
                if not next_content or not next_content.strip():
                    logger.warning(f"[{session_id}] Empty human reply on guard escalation, waiting again")
                    continue
                await db.update_session_status(session_id, "running")
                await _emit(session_id, {"event": "status_change", "status": "running"})
                current_actor = "CLAUDE_ONE"
                continue

            # Handle routing
            if routing.is_done:
                # If we have docs, run Groq verification on the current doc.
                session = await db.get_session(session_id)
                docs_state = session.get("docs_state") or _docs_state_default()
                docs = docs_state.get("docs") or []
                idx = docs_state.get("current_index", 0)

                if not docs:
                    logger.info(f"[{session_id}] Session complete ([DONE]) — no docs")
                    await db.update_session_status(session_id, "completed")
                    await _emit(session_id, {"event": "status_change", "status": "completed"})
                    return

                if idx >= len(docs):
                    # Already past the last doc somehow — finish.
                    await db.update_session_status(session_id, "completed")
                    await _emit(session_id, {"event": "status_change", "status": "completed"})
                    return

                doc = docs[idx]
                doc_text = _read_doc_text(doc.get("path", ""))

                # Find the most recent CLAUDE_CODE output for this doc as the
                # build evidence Groq judges against. Fallback: the [DONE] reply.
                transcript = session.get("transcript", []) or []
                cc_output = ""
                for m in reversed(transcript):
                    if m.get("actor") == "CLAUDE_CODE":
                        cc_output = m.get("content", "") or ""
                        break
                if not cc_output:
                    cc_output = reply

                # Phase 5 verification: Claude Haiku is the sole verifier.
                # YES (or auto-approve on any failure) → continue. NO twice →
                # we still continue (auto-approve at the call-site below) so
                # the build never blocks; the transcript records the NO so the
                # operator can review later.
                if not groq_verification_enabled:
                    verified = True
                    verify_raw = "(verification disabled in Settings)"
                else:
                    verified, verify_raw = await _verify_with_haiku(
                        doc_text, cc_output, anthropic_api_key=api_key
                    )

                verify_msg = await db.save_message(
                    session_id=session_id,
                    turn=turn,
                    actor="HAIKU",
                    content=(
                        f"Doc #{doc.get('order', '?')} ({doc.get('filename', '')}) "
                        f"verification: {'YES' if verified else 'NO'}\n\n"
                        f"Raw: {verify_raw}"
                    ),
                )
                await _emit(session_id, {"event": "new_message", "message": verify_msg})

                if not verified:
                    # Phase 5 autonomous policy: Haiku said NO twice. The
                    # build NEVER pauses for verification — log a SYSTEM
                    # card so the operator can see the disagreement, bump
                    # the verify-fail counter for the build report, then
                    # treat the doc as verified and advance.
                    info["verify_fail_count"] = (
                        int(info.get("verify_fail_count", 0)) + 1
                    )
                    auto_msg_text = (
                        f"✅ Doc #{doc.get('order', '?')} "
                        f"({doc.get('filename', '')}) looks complete — moving "
                        "to the next document. (Verification check disagreed "
                        "twice; the build is continuing per autonomous policy.)"
                    )
                    auto_msg = await db.save_message(
                        session_id=session_id,
                        turn=turn,
                        actor="SYSTEM",
                        content=auto_msg_text,
                    )
                    await _emit(session_id, {
                        "event": "new_message", "message": auto_msg,
                    })
                    await _emit(session_id, {
                        "event": "guard_intervention",
                        "actor": "HAIKU",
                        "guard": "verify_no_auto_approve",
                        "action": "auto_approve",
                        "doc_index": idx,
                    })
                    verified = True

                if verified:
                    doc["status"] = "verified"
                    await _collapse_completed_doc_history(
                        session_id, info, "CLAUDE_ONE", doc.get("filename", ""),
                    )
                    advanced_ok, advance_msg = await _advance_doc_index(
                        session_id,
                        docs_state,
                        expected_from=idx,
                        reason=f"verified doc #{doc.get('order', '?')}",
                    )
                    if not advanced_ok:
                        # 3D: the persisted current_index didn't move where
                        # we expected. Surface to the operator and pause —
                        # silently building the wrong doc next is worse than
                        # stopping. Save the in-memory advance regardless,
                        # so a manual resume picks up at the right spot.
                        skip_warning = (
                            "⚠ Build doc skip protection: " + advance_msg
                            + " The build will pause so you can inspect the "
                            "session. Reply once you've decided whether to "
                            "resume or stop."
                        )
                        skip_msg = await db.save_message(
                            session_id=session_id,
                            turn=turn,
                            actor="SYSTEM",
                            content=skip_warning,
                        )
                        await _emit(session_id, {"event": "new_message", "message": skip_msg})
                        await _emit(session_id, {
                            "event": "guard_intervention",
                            "actor": "SYSTEM",
                            "guard": "doc_index_skip",
                            "action": "pause",
                            "expected_from": idx,
                        })
                        try:
                            await notify_human_needed(
                                session_name=session["name"],
                                session_id=session_id,
                                question=skip_warning,
                                progress=_progress_context(session),
                            )
                        except Exception as e:
                            logger.warning(f"Doc-skip Discord notify failed: {e}")
                        info["human_reply_content"] = None
                        info["human_reply_event"].clear()
                        await db.update_session_status(session_id, "waiting")
                        await _emit(session_id, {"event": "status_change", "status": "waiting"})
                        _start_waiting_reminder(session_id)
                        await info["human_reply_event"].wait()
                        _cancel_waiting_reminder(session_id)
                        info["human_reply_content"] = None
                        await db.update_session_status(session_id, "running")
                        await _emit(session_id, {"event": "status_change", "status": "running"})
                    await _emit(session_id, {
                        "event": "doc_verified",
                        "doc_index": idx,
                        "doc": doc,
                    })

                    # Auto-commit the project state for this verified doc.
                    project_dir = session.get("project_dir") or ""
                    commit_hash_for_manifest = ""
                    if project_dir and git_auto_commit:
                        committed, git_msg, commit_hash = _git_commit_doc_complete(
                            project_dir,
                            doc.get("order", "?"),
                            doc.get("filename", "doc"),
                        )
                        commit_hash_for_manifest = commit_hash or ""
                        if committed:
                            sys_content = f"\u2713 Git commit saved: {git_msg}"
                        else:
                            sys_content = f"Git commit skipped: {git_msg}"
                        gitmsg = await db.save_message(
                            session_id=session_id,
                            turn=turn,
                            actor="SYSTEM",
                            content=sys_content,
                        )
                        # Attach commit hash to the live event so the dashboard
                        # transcript card can render it as a verified-commit
                        # badge. Stored only in the live event, not in DB.
                        gitmsg_with_hash = dict(gitmsg)
                        gitmsg_with_hash["git_commit_hash"] = commit_hash
                        gitmsg_with_hash["git_committed"] = committed
                        await _emit(session_id, {
                            "event": "new_message", "message": gitmsg_with_hash
                        })

                    # 4D: write the per-doc artifact catalogue. Runs after the
                    # git commit so the manifest can record the commit hash
                    # that captures the same files. Failures are logged but
                    # never block doc completion.
                    if project_dir:
                        manifest_path, summary = _write_build_manifest(
                            project_dir,
                            doc.get("order", "?"),
                            doc.get("filename", "doc"),
                            info.get("doc_manifest") or {},
                            git_commit_hash=commit_hash_for_manifest,
                        )
                        if summary is not None:
                            logger.info(
                                f"[{session_id}] Wrote build manifest: "
                                f"{manifest_path} (created={summary['counts']['created']}, "
                                f"modified={summary['counts']['modified']}, "
                                f"deleted={summary['counts']['deleted']})"
                            )
                            # Stash the summary so the final BUILD-REPORT can
                            # render an aggregate "Files Changed" section.
                            info.setdefault("build_manifests", []).append(summary)
                        else:
                            logger.warning(
                                f"[{session_id}] Build manifest skipped: {manifest_path}"
                            )

                    # COMPLIANCE 2 — verify the build output against the
                    # doc's extracted requirements. Uses Haiku (~$0.001).
                    # Best-effort: failures never block doc completion.
                    # Score + missing + scope_additions are stored on the
                    # doc dict so the certificate + scope-creep report can
                    # render them later.
                    try:
                        _c2_reqs = doc.get("requirements") or {}
                        _c2_key = _anthropic_api_key()
                        if _c2_key:
                            _c2_manifest = info.get("doc_manifest") or {}
                            build_summary = {
                                "files_created": list(_c2_manifest.get("created") or []),
                                "files_modified": list(_c2_manifest.get("modified") or []),
                                "features_summary": (doc.get("intro") or "")[:3000],
                                "notes": (
                                    f"doc_order={doc.get('order', '?')} "
                                    f"exit_code={exit_code} "
                                    f"cc_runs={_c2_manifest.get('cc_runs', 0)}"
                                ),
                            }
                            compliance = await llm_client.verify_doc_compliance(
                                _c2_reqs, build_summary, _c2_key,
                            )
                            doc["compliance"] = compliance
                            score = int(compliance.get("score") or 0)
                            scope_adds = compliance.get("scope_additions") or []
                            missing = compliance.get("missing_required") or []
                            logger.info(
                                f"[{session_id}] C2 compliance for "
                                f"'{doc.get('filename','')}': {score}% "
                                f"(missing={len(missing)} scope_add={len(scope_adds)})"
                            )
                            await _save_docs_state(session_id, docs_state)
                            await _emit(session_id, {
                                "event": "doc_compliance",
                                "doc_index": idx,
                                "filename": doc.get("filename", ""),
                                "score": score,
                                "missing_required": missing[:10],
                                "scope_additions": scope_adds[:10],
                                "manual_review": score < 70,
                            })
                            # COMPLIANCE 7 — scope creep: surface scope
                            # additions to the BUILD-REPORT aggregate so
                            # Charlie can decide keep/remove after build.
                            if scope_adds:
                                info.setdefault("scope_additions_global", []).append({
                                    "filename": doc.get("filename", ""),
                                    "additions": scope_adds[:20],
                                })
                            if score < 70:
                                flag_msg = await db.save_message(
                                    session_id=session_id,
                                    turn=turn,
                                    actor="SYSTEM",
                                    content=(
                                        f"\u26A0\ufe0f Compliance {score}% for "
                                        f"'{doc.get('filename','')}' — flagged "
                                        f"for manual review. Missing: "
                                        f"{', '.join(missing[:3]) or '(none)'}"
                                        f"{' ...' if len(missing) > 3 else ''}"
                                    ),
                                )
                                await _emit(session_id, {
                                    "event": "new_message", "message": flag_msg,
                                })
                    except Exception as _c2_e:
                        logger.warning(
                            f"[{session_id}] C2 compliance verify skipped: {_c2_e}"
                        )

                    if docs_state["current_index"] >= len(docs):
                        final_msg = await db.save_message(
                            session_id=session_id,
                            turn=turn,
                            actor="SYSTEM",
                            content="All build documents complete. 🎉",
                        )
                        await _emit(session_id, {"event": "new_message", "message": final_msg})
                        if await _finalize_build_or_retry_splits(session_id, info):
                            return
                        # Retry gate kicked off split-retry; fall through.

                    # More docs — clear next_content so the loop top picks up
                    # the next doc on the next iteration.
                    next_content = None
                    current_actor = "CLAUDE_ONE"
                    continue

                # Phase 5: this branch is unreachable — `verified` is forced
                # True above (either Haiku said YES, or NO twice and we
                # auto-approved). Kept defensively so a future regression in
                # the verification block doesn't silently wedge the loop.
                logger.error(
                    f"[{session_id}] reached unreachable post-verify branch; "
                    f"advancing as a safety net"
                )
                next_content = None
                current_actor = "CLAUDE_ONE"
                continue

            if routing.target == "HUMAN":
                # Pause and wait for human input
                logger.info(f"[{session_id}] Waiting for human reply...")

                # Clear event BEFORE any awaits to avoid race where a fast
                # reply sets the event during the DB/emit/Discord awaits below,
                # only to have it cleared afterwards.
                info["human_reply_content"] = None
                info["human_reply_event"].clear()

                # FIX 5 — pending-reply resilience. Stash the outgoing message
                # so a crash/resume path can re-surface the human request
                # instead of silently dropping it. Cleared on receipt below.
                info["pending_reply"] = {
                    "from": current_actor,
                    "content": reply,
                    "turn": turn,
                    "saved_at": _time.time(),
                }

                await db.update_session_status(session_id, "waiting")
                await _emit(session_id, {"event": "status_change", "status": "waiting"})
                _start_waiting_reminder(session_id)

                # Notify Discord
                try:
                    await notify_human_needed(
                        session_name=session["name"],
                        session_id=session_id,
                        question=reply,
                        progress=_progress_context(session),
                    )
                except Exception as e:
                    logger.warning(f"Discord notify failed: {e}")

                # Phone ping via Discord bot (emits notify_warning on failure)
                await _ping_human(session_id, session, current_actor, reply)

                await info["human_reply_event"].wait()
                _cancel_waiting_reminder(session_id)

                # Human replied — continue the loop
                next_content = info["human_reply_content"]
                info["human_reply_content"] = None
                info["pending_reply"] = None  # FIX 5 — clear on receipt
                if not next_content or not next_content.strip():
                    logger.warning(f"[{session_id}] Empty human reply, waiting again")
                    continue
                await db.update_session_status(session_id, "running")
                await _emit(session_id, {"event": "status_change", "status": "running"})
                # Route back to whoever asked the human
                current_actor = "CLAUDE_ONE"
                continue

            if routing.target == "CLAUDE_CODE":
                project_dir = session.get("project_dir")
                if not project_dir:
                    no_dir_msg = await db.save_message(
                        session_id=session_id,
                        turn=turn,
                        actor="SYSTEM",
                        content="Claude Code requested but no project_dir configured for this session.",
                    )
                    await _emit(session_id, {"event": "new_message", "message": no_dir_msg})
                    info["human_reply_content"] = None
                    info["human_reply_event"].clear()
                    await db.update_session_status(session_id, "waiting")
                    await _emit(session_id, {"event": "status_change", "status": "waiting"})
                    _start_waiting_reminder(session_id)
                    await info["human_reply_event"].wait()
                    _cancel_waiting_reminder(session_id)

                    next_content = info["human_reply_content"]
                    info["human_reply_content"] = None
                    await db.update_session_status(session_id, "running")
                    await _emit(session_id, {"event": "status_change", "status": "running"})
                    current_actor = "CLAUDE_ONE"
                    continue

                logger.info(f"[{session_id}] Running Claude Code in {project_dir}...")
                await _emit(session_id, {
                    "event": "status_change",
                    "status": "running",
                    "detail": f"Claude Code running in {project_dir}...",
                })

                # Ensure CLAUDE.md exists in the project — gives CC a stable
                # context preamble so the per-call prompt can stay terse.
                try:
                    docs_state = (await db.get_session(session_id) or {}).get("docs_state") or {}
                    docs = docs_state.get("docs") or []
                    idx = docs_state.get("current_index", 0)
                    summary = ""
                    if 0 <= idx < len(docs):
                        summary = _read_doc_text(docs[idx].get("path", ""))
                    # IMP 3 — stack-aware rules: detect frameworks from the
                    # project manifests and append opinionated rules so CC
                    # writes idiomatic code without per-session manual setup.
                    _frameworks = _detect_frameworks(project_dir)
                    _stack_rules = _stack_rules_block(_frameworks)
                    # IMP 4 — pass frameworks so the CLAUDE.md "How to behave"
                    # block drops ecosystem rules the project doesn't use
                    # (no JS-version check for a FastAPI-only project, etc.).
                    if ensure_claude_md(
                        project_dir,
                        session.get("name", ""),
                        summary,
                        _stack_rules,
                        frameworks=_frameworks,
                    ):
                        sysmsg = await db.save_message(
                            session_id=session_id,
                            turn=turn,
                            actor="SYSTEM",
                            content=f"Wrote CLAUDE.md to {project_dir}",
                        )
                        await _emit(session_id, {"event": "new_message", "message": sysmsg})
                except Exception as e:
                    logger.warning(f"ensure_claude_md failed: {e}")

                async def _cc_on_output(line: str):
                    await _emit(session_id, {"event": "claude_code_output", "line": line})

                # Auto-retry loop: up to CC_MAX_RETRIES attempts, prepending the
                # previous-failure message on each retry. Only after the final
                # attempt do we surface cc_failed to the human.
                # B5: prepend a safety note if the prompt looks dangerous
                # (rm -rf without a specific path, DROP TABLE, mkfs, etc.).
                # Never blocks — operator can always abort.
                cc_prompt = safety_prepend_if_dangerous(reply)
                # U4 — classify the delegation to route Claude One's *next*
                # planning turn. Simple coordination work (small patches,
                # single-file edits) lands on Sonnet; architecturally heavy
                # coordination lands on Opus. Honour effective_model pins and
                # overnight_mode (both short-circuit this in the Claude One
                # turn setup). Failure is silent — graceful degradation.
                try:
                    _u4_key = _anthropic_api_key()
                    if _u4_key:
                        _u4_cls = await llm_client.classify_task(reply, _u4_key)
                        if _u4_cls == "simple":
                            info["next_one_model"] = "claude-sonnet-4-6"
                        elif _u4_cls == "complex":
                            info["next_one_model"] = "claude-opus-4-7"
                except Exception as _u4_err:
                    logger.debug(f"[{session_id}] U4 classify_task skipped: {_u4_err}")
                cc_result: dict | None = None
                cc_failure_reason = ""
                changes = {"created": [], "modified": [], "deleted": []}
                exit_code = -1
                last_file = ""
                before_snapshot = _snapshot_project(project_dir)
                # FIX 4 — content sha snapshot. Only needed for auto_split
                # docs (where a later part may stomp what an earlier part
                # already wrote), but the walk is cheap enough to always do.
                before_sha_snapshot = _snapshot_project_sha(project_dir)
                # 3E git-aware: capture HEAD commit count before CC runs so
                # we can credit `git clone` / `git commit` activity even when
                # the snapshot diff registers nothing (clone tracked files
                # arrive with no mtime delta vs. the empty before-state).
                before_commits = _git_commit_count(project_dir)

                # FIX 2 — progressive idle_timeout. If this doc has already had
                # a silent hang, shrink the silence tolerance from 300s to 120s
                # so we fail fast on the next hang instead of burning another
                # 5 minutes. The default 300s still applies for fresh docs.
                cc_idle_timeout = 120 if info.get("cc_doc_silent_hangs", 0) > 0 else 300
                # Complex-doc mode — known hang-prone philosophical docs get
                # tighter timeouts: 60s if already hung once, 120s fresh.
                is_complex_doc = False
                try:
                    _cur_docs_state = (await db.get_session(session_id) or {}).get("docs_state") or {}
                    _cur_idx = _cur_docs_state.get("current_index", 0)
                    _cur_docs = _cur_docs_state.get("docs") or []
                    _cur_doc = _cur_docs[_cur_idx] if 0 <= _cur_idx < len(_cur_docs) else {}
                    if _is_complex_doc_filename(_cur_doc.get("filename", "")):
                        is_complex_doc = True
                        cc_idle_timeout = 60 if info.get("cc_doc_silent_hangs", 0) > 0 else 120
                        logger.info(
                            f"[{session_id}] complex-doc mode active for "
                            f"{_cur_doc.get('filename')} — cc_idle_timeout={cc_idle_timeout}s"
                        )
                except Exception as _cd_err:
                    logger.debug(f"[{session_id}] complex-doc check skipped: {_cd_err}")
                # FIX 3/4 — track whether this CC invocation silent-hung, so
                # the post-loop branch can short-circuit retries and route
                # back to CLAUDE_ONE (FIX 4) or force-skip the doc (FIX 3).
                this_invocation_silent_hang = False
                for attempt in range(1, cc_max_retries + 1):
                    cc_started_at = _time.time()
                    state = "running" if attempt == 1 else "retrying"
                    await _emit(session_id, {
                        "event": "cc_status",
                        "state": state,
                        "started_at": cc_started_at,
                        "attempt": attempt,
                        "max_attempts": cc_max_retries,
                    })
                    if attempt > 1:
                        retry_msg = await db.save_message(
                            session_id=session_id,
                            turn=turn,
                            actor="SYSTEM",
                            content=f"Claude Code retrying ({attempt}/{cc_max_retries})...",
                        )
                        await _emit(session_id, {"event": "new_message", "message": retry_msg})

                    # G10 — Opus auto-upgrade. Switch this CC call to Opus
                    # if the doc has already failed twice and we have cost
                    # headroom. Model swap is per-invocation, not sticky —
                    # next doc starts on the default again.
                    _g10 = _opus_upgrade_decision(info)
                    _cc_model_override: str | None = None
                    if _g10.get("upgrade"):
                        _cc_model_override = _g10.get("model")
                        _current_doc_name = ""
                        try:
                            _gs = await db.get_session(session_id) or {}
                            _gd = (_gs.get("docs_state") or {}).get("docs") or []
                            _gi = (_gs.get("docs_state") or {}).get("current_index", 0)
                            if 0 <= _gi < len(_gd):
                                _current_doc_name = _gd[_gi].get("filename") or ""
                        except Exception:
                            pass
                        _opus_record_upgrade(
                            info, session_id, _current_doc_name, _g10.get("reason", ""),
                        )
                        try:
                            up_msg = await db.save_message(
                                session_id=session_id,
                                turn=turn,
                                actor="SYSTEM",
                                content=(
                                    f"\u2b06\ufe0f G10: upgrading Claude Code to "
                                    f"{_cc_model_override} for '{_current_doc_name}' "
                                    f"({_g10.get('reason', '')})"
                                ),
                            )
                            await _emit(session_id, {"event": "new_message", "message": up_msg})
                            await _emit(session_id, {
                                "event": "cc_model_upgrade",
                                "model": _cc_model_override,
                                "filename": _current_doc_name,
                                "count": info.get("opus_upgrade_count", 0),
                                "reason": _g10.get("reason", ""),
                            })
                        except Exception as _ue:
                            logger.warning(f"[{session_id}] G10 notify failed: {_ue}")

                    # FIX 9 — serialize Opus upgrades across the whole
                    # process. If we just decided to upgrade, acquire the
                    # module-level lock so only ONE Opus CC call runs at
                    # a time. Non-upgrade calls never touch the lock.
                    _opus_lock = (
                        _get_opus_upgrade_lock() if _cc_model_override else None
                    )
                    if _opus_lock is not None:
                        if _opus_lock.locked():
                            logger.warning(
                                f"[{session_id}] FIX 9: Opus upgrade lock "
                                f"busy — queuing behind another session"
                            )
                            await _emit(session_id, {
                                "event": "opus_upgrade_queued",
                                "filename": _current_doc_name,
                            })
                        _opus_wait_started = _time.time()
                        await _opus_lock.acquire()
                        _opus_wait_secs = _time.time() - _opus_wait_started
                        if _opus_wait_secs > 1.0:
                            logger.warning(
                                f"[{session_id}] FIX 9: waited "
                                f"{_opus_wait_secs:.1f}s for Opus upgrade lock"
                            )
                    try:
                        try:
                            cc_result = await run_claude_code(
                                prompt=cc_prompt,
                                project_dir=project_dir,
                                on_output=_cc_on_output,
                                timeout=1800,
                                idle_timeout=cc_idle_timeout,
                                model=_cc_model_override,
                            )
                        except ClaudeCodeError as e:
                            logger.error(f"[{session_id}] Claude Code error (attempt {attempt}): {e}")
                            cc_failure_reason = str(e)
                            cc_result = None
                            # FIX 3/4 — detect the silent-hang variant so we can
                            # skip pointless retries (the process just hung; a
                            # re-run with the same prompt will almost certainly
                            # hang again). Breaking early lets the post-loop
                            # branch route back to CLAUDE_ONE with a
                            # decomposition hint (first hang) or force-skip
                            # the doc entirely (after 2 hangs).
                            if "went silent" in cc_failure_reason:
                                # FIX 2 — complex-doc first-hang stub retry.
                                # Before counting this toward cc_doc_silent_hangs
                                # (and before letting FIX 4 route to Claude One),
                                # retry CC once with a "stub-only" prepend. Only
                                # applies to complex docs; only once per doc.
                                if (
                                    is_complex_doc
                                    and not info.get("complex_stub_retry_used")
                                    and attempt < cc_max_retries
                                ):
                                    info["complex_stub_retry_used"] = True
                                    logger.warning(
                                        f"[{session_id}] FIX 2: complex-doc silent "
                                        f"hang — retrying CC with stub-only prepend "
                                        f"before counting as a doc silent-hang"
                                    )
                                    cc_prompt = (
                                        "Keep this simple. Create stub files "
                                        "only.\n\n" + cc_prompt
                                    )
                                    cc_failure_reason = ""
                                    await _emit(session_id, {
                                        "event": "cc_status",
                                        "state": "retrying",
                                        "attempt": attempt + 1,
                                        "max_attempts": cc_max_retries,
                                        "reason": "complex_doc_stub_retry",
                                    })
                                    continue
                                this_invocation_silent_hang = True
                                info["cc_doc_silent_hangs"] = (
                                    info.get("cc_doc_silent_hangs", 0) + 1
                                )
                                break
                        else:
                            if cc_result.get("success"):
                                cc_failure_reason = ""
                                break
                            cc_failure_reason = cc_result.get("error", "unknown error")

                        # Failed — prepare next attempt or fall out.
                        if attempt < cc_max_retries:
                            cc_prompt = (
                                f"Previous attempt failed with: {cc_failure_reason}. "
                                f"Please try a different approach.\n\n{reply}"
                            )
                    finally:
                        # FIX 9 — release the Opus upgrade lock. `finally`
                        # runs on success, exception, break, and continue —
                        # so every exit from the CC retry attempt releases
                        # the lock exactly once. _opus_lock is None for
                        # non-upgrade calls so this is a no-op there.
                        if _opus_lock is not None:
                            try:
                                _opus_lock.release()
                            except RuntimeError:
                                # Already released — never raise from finally.
                                pass
                            _opus_lock = None

                after_snapshot = _snapshot_project(project_dir)
                changes = _diff_snapshots(before_snapshot, after_snapshot)
                # FIX 4 — same-file conflict prevention across split siblings.
                # If this doc is a split part (split_of set), detect files a
                # previous sibling already wrote to and merge by appending
                # instead of overwriting. Best-effort — any failure is logged
                # but never blocks progress.
                try:
                    _fs4_sess = await db.get_session(session_id) or {}
                    _fs4_docs = (_fs4_sess.get("docs_state") or {}).get("docs") or []
                    _fs4_idx = (_fs4_sess.get("docs_state") or {}).get("current_index", 0)
                    _fs4_doc = (
                        _fs4_docs[_fs4_idx] if 0 <= _fs4_idx < len(_fs4_docs) else {}
                    )
                    _fs4_split_of = _fs4_doc.get("split_of") or ""
                    _fs4_split_seq = int(_fs4_doc.get("split_seq") or 0)
                    if _fs4_split_of and _fs4_split_seq:
                        after_sha_snapshot = _snapshot_project_sha(project_dir)
                        merged_paths = _merge_split_sibling_conflicts(
                            session_id=session_id,
                            info=info,
                            project_dir=project_dir,
                            split_of=_fs4_split_of,
                            split_seq=_fs4_split_seq,
                            before_sha=before_sha_snapshot,
                            after_sha=after_sha_snapshot,
                        )
                        if merged_paths:
                            await _emit(session_id, {
                                "event": "split_sibling_merge",
                                "split_of": _fs4_split_of,
                                "split_seq": _fs4_split_seq,
                                "merged_files": merged_paths[:20],
                                "merged_count": len(merged_paths),
                            })
                except Exception as _fs4_e:
                    logger.warning(
                        "[%s] FIX 4 sibling merge skipped: %s", session_id, _fs4_e,
                    )
                if cc_result is not None:
                    exit_code = cc_result.get("exit_code", 0 if cc_result.get("success") else -1)
                if changes["modified"]:
                    last_file = changes["modified"][-1]
                elif changes["created"]:
                    last_file = changes["created"][-1]
                elif changes["deleted"]:
                    last_file = changes["deleted"][-1]

                # All retries exhausted with no success. Per Stream D
                # autonomous policy: never freeze the session loop on CC
                # failure. Mark the current doc as skipped, log a SYSTEM
                # card, fire an informational Discord ping, advance the
                # doc index, and keep the loop running so the next doc
                # gets a fresh shot.
                if cc_result is None or not cc_result.get("success"):
                    info["cc_consecutive_failures"] = info.get("cc_consecutive_failures", 0) + 1
                    info["cc_doc_failure_attempts"] = info.get("cc_doc_failure_attempts", 0) + 1
                    err_text = cc_failure_reason or "unknown error"

                    # ── FIX 3 — 2 silent hangs on same doc → force-skip ──
                    # A second silent hang means CC is reliably wedging on
                    # this delegation. Retries won't help and decomposition
                    # already didn't (that's what FIX 4 tried on the first
                    # hang). Skip the doc with a manual-review Discord ping.
                    silent_hangs_now = info.get("cc_doc_silent_hangs", 0)
                    if silent_hangs_now >= 2:
                        # IMP 4 — one more simplified attempt before giving up.
                        # Route back to Claude One with a drastic-simplification
                        # directive instead of skipping. If the simplified pass
                        # also fails we'll hit this branch again with the flag
                        # set, and THEN skip.
                        if not info.get("cc_simplified_attempted"):
                            info["cc_simplified_attempted"] = True
                            logger.warning(
                                f"[{session_id}] IMP 4: {silent_hangs_now} CC "
                                f"silent hangs — routing to Claude One for one "
                                f"drastically-simplified retry before skipping"
                            )
                            current_actor = "CLAUDE_ONE"
                            next_content = (
                                "[SYSTEM — drastic simplification required]\n"
                                "Claude Code has timed out twice on this document. "
                                "Please simplify the approach drastically. Instead "
                                "of building the full feature, build the minimum "
                                "viable version — just the core files needed, no "
                                "tests, no edge cases. Keep it under 5 files total.\n\n"
                                "[PREVIOUS FAILED DELEGATION]\n"
                                f"{(reply or '')[:2000]}"
                            )
                            await _emit(session_id, {
                                "event": "cc_status",
                                "state": "fail",
                                "last_run_at": _time.time(),
                                "last_file": last_file,
                                "exit_code": exit_code,
                                "changes": changes,
                                "error": err_text[:500],
                                "attempts": attempt,
                                "reason": "cc_silent_hangs_simplify_retry",
                            })
                            # Reset silent-hang counter so the retry has a
                            # fresh budget; if the simplified pass also hangs
                            # twice we'll return to this branch (with the
                            # attempted flag set) and skip.
                            info["cc_doc_silent_hangs"] = 0
                            continue  # back to the outer while — sends to C1
                        fresh_session = await db.get_session(session_id) or {}
                        docs_state = fresh_session.get("docs_state") or _docs_state_default()
                        docs = docs_state.get("docs") or []
                        skip_idx = docs_state.get("current_index", 0)
                        skip_doc = docs[skip_idx] if 0 <= skip_idx < len(docs) else {}
                        skip_name = skip_doc.get("filename", f"#{skip_idx}")
                        logger.warning(
                            f"[{session_id}] FIX 3 skip: {skip_name} — "
                            f"{silent_hangs_now} CC silent hangs + simplified retry failed"
                        )
                        await _emit(session_id, {
                            "event": "cc_status",
                            "state": "fail",
                            "last_run_at": _time.time(),
                            "last_file": last_file,
                            "exit_code": exit_code,
                            "changes": changes,
                            "error": err_text[:500],
                            "attempts": attempt,
                            "reason": "cc_silent_hangs",
                        })
                        skip_text = (
                            f"⚠️ Doc {skip_name} skipped — Claude Code hung "
                            f"twice. Review manually."
                        )
                        skip_msg = await db.save_message(
                            session_id=session_id,
                            turn=turn,
                            actor="SYSTEM",
                            content=skip_text,
                        )
                        await _emit(session_id, {"event": "new_message", "message": skip_msg})
                        # Capture what was attempted so RESUME.md / build
                        # report can surface it for the operator.
                        skip_record = {
                            "doc_index": skip_idx,
                            "filename": skip_name,
                            "error": err_text[:500],
                            "reason": "cc_silent_hangs",
                            "attempted_delegation": (reply or "")[:1000],
                            "silent_hangs": silent_hangs_now,
                        }
                        info.setdefault("skipped_docs", []).append(skip_record)
                        await _emit(session_id, {
                            "event": "doc_skipped",
                            "doc_index": skip_idx,
                            "doc": skip_doc,
                            "reason": "cc_silent_hangs",
                            "silent_hangs": silent_hangs_now,
                            "attempted_delegation": skip_record["attempted_delegation"],
                        })
                        if 0 <= skip_idx < len(docs):
                            docs[skip_idx]["status"] = "skipped"
                            docs[skip_idx]["skip_reason"] = (
                                f"cc_silent_hangs_{silent_hangs_now}x"
                            )
                            docs[skip_idx]["attempted_delegation"] = skip_record["attempted_delegation"]
                            docs_state["docs"] = docs
                            await _save_docs_state(session_id, docs_state)
                            await _collapse_completed_doc_history(
                                session_id, info, "CLAUDE_ONE", skip_name,
                            )
                            try:
                                _cascaded = _cascade_dependency_skips(
                                    docs_state, [docs[skip_idx].get("filename") or ""]
                                )
                                if _cascaded:
                                    await _save_docs_state(session_id, docs_state)
                                    logger.warning(
                                        f"[{session_id}] cascade after cc_silent_hangs skip: "
                                        f"{len(_cascaded)} dependent doc(s) marked dependency_skipped"
                                    )
                                    await _emit(session_id, {
                                        "event": "dependency_cascade_skipped",
                                        "trigger": docs[skip_idx].get("filename") or "",
                                        "cascaded": _cascaded,
                                    })
                            except Exception as _ce:
                                logger.warning(f"[{session_id}] cascade failed: {_ce}")
                        try:
                            await notify_human_needed(
                                session_name=session["name"],
                                session_id=session_id,
                                question=(
                                    f"⚠️ Doc {skip_name} skipped — Claude "
                                    f"Code hung twice. Review manually.\n"
                                    f"Last error: {err_text[:300]}"
                                ),
                                progress=_progress_context(fresh_session),
                            )
                        except Exception as e:
                            logger.warning(f"FIX 3 skip Discord ping failed: {e}")
                        advanced_ok, advance_msg = await _advance_doc_index(
                            session_id,
                            docs_state,
                            expected_from=skip_idx,
                            reason="FIX 3 auto-skip after 2 CC silent hangs",
                        )
                        if not advanced_ok:
                            logger.error(
                                f"[{session_id}] FIX 3 advance read-back "
                                f"failed: {advance_msg}"
                            )
                        info["cc_consecutive_failures"] = 0
                        info["cc_no_progress_runs"] = 0
                        info["cc_doc_failure_attempts"] = 0
                        info["cc_doc_silent_hangs"] = 0
                        info["cc_needs_decomposition"] = False
                        info["doc_file_changes_total"] = 0
                        info["doc_git_commits"] = 0
                        info["doc_manifest"] = {}
                        if docs_state.get("current_index", 0) >= len(docs):
                            final_msg = await db.save_message(
                                session_id=session_id,
                                turn=turn,
                                actor="SYSTEM",
                                content="All build documents processed. 🎉",
                            )
                            await _emit(session_id, {
                                "event": "new_message", "message": final_msg,
                            })
                            if await _finalize_build_or_retry_splits(session_id, info):
                                return
                        next_content = None
                        current_actor = "CLAUDE_ONE"
                        continue

                    # ── U3 — first silent hang → auto-split the doc ──
                    # Before sending control back to Claude One, try to split
                    # the over-complex doc into 2-3 smaller focused docs via
                    # Groq. If we split successfully, reset per-doc state and
                    # let the main loop pick up the first split on the next
                    # iteration. Only attempted once per original doc.
                    if this_invocation_silent_hang:
                        try:
                            _u3_sess = await db.get_session(session_id) or {}
                            _u3_state = _u3_sess.get("docs_state") or _docs_state_default()
                            _u3_idx = _u3_state.get("current_index", 0)
                            _u3_docs = _u3_state.get("docs") or []
                            _u3_doc = _u3_docs[_u3_idx] if 0 <= _u3_idx < len(_u3_docs) else {}
                            _u3_text = _read_doc_text(_u3_doc.get("path", ""))
                            # G1: depth gate now lives inside the splitter; we
                            # attempt the split unconditionally and let it
                            # return 0 if we're at _SPLIT_MAX_DEPTH. Then G4
                            # fallback below generates a stub.
                            if _u3_doc and _u3_text:
                                parts_added = await _split_and_replace_doc(
                                    session_id, info, _u3_state, _u3_idx, _u3_text,
                                    groq_key=groq_key, groq_model=groq_model,
                                    session_name=_u3_sess.get("name", ""),
                                )
                                if parts_added >= 2:
                                    # Reset per-doc flags so the first split
                                    # starts clean. `_prepare_next_doc` will
                                    # handle setup extraction on next iter.
                                    info["cc_doc_silent_hangs"] = 0
                                    info["cc_doc_failure_attempts"] = 0
                                    info["complex_stub_retry_used"] = False
                                    info["cc_simplified_attempted"] = False
                                    info["time_budget_sent"] = False
                                    info["cc_needs_decomposition"] = False
                                    info["doc_started_at"] = _time.time()
                                    info["actor_messages"]["CLAUDE_ONE"] = []
                                    info["recent_actors"] = []
                                    info["current_doc_turns"] = 0
                                    next_content = None
                                    current_actor = "CLAUDE_ONE"
                                    continue
                                # G4 — splitter refused (at max depth OR Groq
                                # returned <2 parts). Fall through to stub so
                                # the doc doesn't block the rest of the build.
                                _u3_depth = int(_u3_doc.get(
                                    "split_depth",
                                    1 if _u3_doc.get("auto_split") else 0,
                                ) or 0)
                                if _u3_depth >= _SPLIT_MAX_DEPTH or parts_added == 0:
                                    _u3_fn = _u3_doc.get("filename") or ""
                                    _u3_reason = (
                                        f"no_progress after split_depth={_u3_depth} "
                                        f"(silent_hangs={info.get('cc_doc_silent_hangs', 0)})"
                                    )
                                    project_dir = _u3_sess.get("project_dir") or ""
                                    stub = _generate_stub_for_doc(
                                        project_dir, _u3_fn, _u3_reason,
                                    )
                                    if stub:
                                        _u3_doc["status"] = "stub"
                                        _u3_doc["stub_info"] = stub
                                        _u3_doc["skip_reason"] = _u3_reason
                                        _u3_state["current_index"] = _u3_idx + 1
                                        await db.update_session(
                                            session_id, docs_state=_u3_state,
                                        )
                                        await _emit(session_id, {
                                            "event": "doc_stubbed",
                                            "filename": _u3_fn,
                                            "module": stub.get("module_name"),
                                            "reason": _u3_reason,
                                            "depth": _u3_depth,
                                        })
                                        logger.warning(
                                            f"[{session_id}] G4: stubbed "
                                            f"{_u3_fn} at depth={_u3_depth} "
                                            f"(50%% quality credit)"
                                        )
                                        # Reset per-doc state and move on.
                                        info["cc_doc_silent_hangs"] = 0
                                        info["cc_doc_failure_attempts"] = 0
                                        info["complex_stub_retry_used"] = False
                                        info["cc_simplified_attempted"] = False
                                        info["time_budget_sent"] = False
                                        info["cc_needs_decomposition"] = False
                                        info["doc_started_at"] = _time.time()
                                        info["actor_messages"]["CLAUDE_ONE"] = []
                                        info["recent_actors"] = []
                                        info["current_doc_turns"] = 0
                                        next_content = None
                                        current_actor = "CLAUDE_ONE"
                                        continue
                        except Exception as _u3_err:
                            logger.warning(
                                f"[{session_id}] U3 auto-split path failed: {_u3_err}"
                            )

                    # ── FIX 4 — first silent hang → decomposition reroute ──
                    # Don't retry CC with the same prompt (it will just hang
                    # again). Send control back to CLAUDE_ONE with a hint to
                    # break the task into smaller subtasks. The retry loop
                    # already broke out when we flagged the hang.
                    if this_invocation_silent_hang:
                        logger.warning(
                            f"[{session_id}] FIX 4: CC silent-hung — "
                            f"routing back to CLAUDE_ONE with decomposition hint"
                        )
                        await _emit(session_id, {
                            "event": "cc_status",
                            "state": "fail",
                            "last_run_at": _time.time(),
                            "last_file": last_file,
                            "exit_code": exit_code,
                            "changes": changes,
                            "error": err_text[:500],
                            "attempts": attempt,
                            "reason": "cc_silent_hang_decompose",
                        })
                        hang_text = (
                            f"⚠ Claude Code hung (no stdout for {cc_idle_timeout}s). "
                            "Routing back to Claude One to reformulate the task "
                            "into smaller pieces before retrying."
                        )
                        hang_msg = await db.save_message(
                            session_id=session_id,
                            turn=turn,
                            actor="SYSTEM",
                            content=hang_text,
                        )
                        await _emit(session_id, {
                            "event": "new_message", "message": hang_msg,
                        })
                        info["cc_needs_decomposition"] = True
                        # FIX 2 — if this is a complex doc and the stub retry
                        # already ran, use the "describe simplest version"
                        # wording instead of the generic decomposition hint.
                        if is_complex_doc and info.get("complex_stub_retry_used"):
                            decomp_hint = (
                                "Claude Code timed out. Please describe what "
                                "the simplest possible version of this task "
                                "would look like in 2-3 sentences, then "
                                "delegate just that."
                            )
                        else:
                            decomp_hint = (
                                "Claude Code hung on the previous task. Break it "
                                "into smaller subtasks — no single task should "
                                "take more than 2 minutes. Delegate one small "
                                "piece at a time."
                            )
                        next_content = (
                            f"[SYSTEM — decomposition required]\n{decomp_hint}"
                            f"\n\n[FAILED DELEGATION]\n{reply}"
                        )
                        current_actor = "CLAUDE_ONE"
                        continue

                    await _emit(session_id, {
                        "event": "cc_status",
                        "state": "fail",
                        "last_run_at": _time.time(),
                        "last_file": last_file,
                        "exit_code": exit_code,
                        "changes": changes,
                        "error": err_text[:500],
                        "attempts": cc_max_retries,
                    })

                    # Re-fetch session state — the local copy is stale by
                    # this point (DB has been written several times during
                    # the CC run for status updates and SYSTEM cards).
                    fresh_session = await db.get_session(session_id) or {}
                    docs_state = fresh_session.get("docs_state") or _docs_state_default()
                    docs = docs_state.get("docs") or []
                    skip_idx = docs_state.get("current_index", 0)
                    skip_doc = docs[skip_idx] if 0 <= skip_idx < len(docs) else {}
                    skip_name = skip_doc.get("filename", f"#{skip_idx}")

                    # SYSTEM card with the operator-facing wording.
                    skip_text = (
                        f"⚠️ Doc {skip_name} skipped after {cc_max_retries} "
                        f"Claude Code failures — continuing with next doc"
                    )
                    skip_msg = await db.save_message(
                        session_id=session_id,
                        turn=turn,
                        actor="SYSTEM",
                        content=skip_text,
                    )
                    await _emit(session_id, {"event": "new_message", "message": skip_msg})
                    await _emit(session_id, {
                        "event": "doc_skipped",
                        "doc_index": skip_idx,
                        "doc": skip_doc,
                        "reason": "cc_max_retries",
                        "error": err_text[:500],
                    })

                    # Mark the doc as skipped in docs_state so the build
                    # report can distinguish skipped from verified docs.
                    if 0 <= skip_idx < len(docs):
                        docs[skip_idx]["status"] = "skipped"
                        docs[skip_idx]["skip_reason"] = (
                            f"cc_failed_{cc_max_retries}x"
                        )
                        docs_state["docs"] = docs
                        await _save_docs_state(session_id, docs_state)
                        await _collapse_completed_doc_history(
                            session_id, info, "CLAUDE_ONE", skip_name,
                        )
                        try:
                            _cascaded = _cascade_dependency_skips(
                                docs_state, [docs[skip_idx].get("filename") or ""]
                            )
                            if _cascaded:
                                await _save_docs_state(session_id, docs_state)
                                logger.warning(
                                    f"[{session_id}] cascade after cc_failed skip: "
                                    f"{len(_cascaded)} dependent doc(s) marked dependency_skipped"
                                )
                                await _emit(session_id, {
                                    "event": "dependency_cascade_skipped",
                                    "trigger": docs[skip_idx].get("filename") or "",
                                    "cascaded": _cascaded,
                                })
                        except Exception as _ce:
                            logger.warning(f"[{session_id}] cascade failed: {_ce}")
                    info.setdefault("skipped_docs", []).append({
                        "doc_index": skip_idx,
                        "filename": skip_name,
                        "error": err_text[:500],
                    })

                    # Informational Discord ping — no human action required.
                    try:
                        await notify_human_needed(
                            session_name=session["name"],
                            session_id=session_id,
                            question=(
                                f"Doc {skip_name} skipped after {cc_max_retries} "
                                f"Claude Code failures. Build is continuing with "
                                f"the next doc.\nLast error: {err_text[:300]}"
                            ),
                            progress=_progress_context(fresh_session),
                        )
                    except Exception as e:
                        logger.warning(f"CC skip-advance Discord ping failed: {e}")

                    # Advance the doc index — same helper as the verified
                    # path uses, with read-back protection.
                    advanced_ok, advance_msg = await _advance_doc_index(
                        session_id,
                        docs_state,
                        expected_from=skip_idx,
                        reason=f"auto-skip after CC {cc_max_retries}-fail",
                    )
                    if not advanced_ok:
                        # Read-back disagreed — surface but don't freeze.
                        # Worst case: the next iteration redoes the same
                        # doc (which will likely fail again and skip again);
                        # better than a wedged session.
                        logger.error(
                            f"[{session_id}] cc_failed advance read-back "
                            f"failed: {advance_msg}"
                        )

                    # Reset CC failure counter so the next doc starts
                    # fresh — otherwise three consecutive doc skips would
                    # carry the counter across boundaries.
                    info["cc_consecutive_failures"] = 0
                    info["cc_no_progress_runs"] = 0
                    info["cc_doc_failure_attempts"] = 0
                    info["cc_doc_silent_hangs"] = 0
                    info["cc_needs_decomposition"] = False
                    info["doc_file_changes_total"] = 0
                    info["doc_git_commits"] = 0
                    info["doc_manifest"] = {}

                    # Were those the last docs? Mark complete.
                    if docs_state.get("current_index", 0) >= len(docs):
                        final_msg = await db.save_message(
                            session_id=session_id,
                            turn=turn,
                            actor="SYSTEM",
                            content="All build documents processed. 🎉",
                        )
                        await _emit(session_id, {
                            "event": "new_message", "message": final_msg
                        })
                        if await _finalize_build_or_retry_splits(session_id, info):
                            return

                    # Keep the loop running on the next doc.
                    next_content = None
                    current_actor = "CLAUDE_ONE"
                    continue

                # Success — reset the failure counter.
                info["cc_consecutive_failures"] = 0
                # 3C: track consecutive runs with zero file changes. A success
                # that produced no created/modified/deleted files means CC
                # didn't actually do anything — usually a sign it's stuck in
                # an investigation loop. After the threshold, we'll inject a
                # SYSTEM nudge into the next CLAUDE_ONE prompt.
                doc_changes_this_run = (
                    len(changes["created"])
                    + len(changes["modified"])
                    + len(changes["deleted"])
                )
                if doc_changes_this_run == 0:
                    info["cc_no_progress_runs"] = info.get("cc_no_progress_runs", 0) + 1
                else:
                    info["cc_no_progress_runs"] = 0
                # 3E: accumulate total file changes for the current doc so
                # we can later cross-check Groq's YES verdict against the
                # actual on-disk diff.
                info["doc_file_changes_total"] = (
                    info.get("doc_file_changes_total", 0) + doc_changes_this_run
                )
                # 3E git-aware: also accumulate new git commits this run so a
                # `git clone` or `git commit` counts as real progress even
                # when the snapshot diff is empty.
                after_commits = _git_commit_count(project_dir)
                git_commits_delta = max(0, after_commits - before_commits)
                info["doc_git_commits"] = (
                    info.get("doc_git_commits", 0) + git_commits_delta
                )
                # 4D: accumulate the per-CC diff into the per-doc manifest.
                # Sets dedupe across multiple CC runs that touch the same file
                # (common when a doc requires several iterative edits to the
                # same module before passing verification).
                _manifest = info.get("doc_manifest") or {
                    "created": set(), "modified": set(), "deleted": set(), "cc_runs": 0,
                }
                _manifest["created"].update(changes.get("created") or [])
                _manifest["modified"].update(changes.get("modified") or [])
                _manifest["deleted"].update(changes.get("deleted") or [])
                _manifest["cc_runs"] += 1
                info["doc_manifest"] = _manifest
                cc_output = cc_result["output"]
                # U5 — save procedural memory for this successful CC run so
                # future builds of the same project type can reuse the pattern.
                try:
                    _u5_ptype = info.get("procedural_project_type") or \
                        _detect_project_type(project_dir)
                    if _u5_ptype:
                        await _save_procedural_memory(
                            _u5_ptype,
                            prompt=reply,
                            summary=(cc_output or "")[:500],
                            changes=changes,
                        )
                except Exception as _u5_err:
                    logger.debug(f"[{session_id}] U5 save skipped: {_u5_err}")
                cc_turn = await db.increment_turn(session_id)
                cc_msg = await db.save_message(
                    session_id=session_id,
                    turn=cc_turn,
                    actor="CLAUDE_CODE",
                    content=cc_output,
                    routing_tag="[TO:CLAUDE_ONE]",
                    routing_target="CLAUDE_ONE",
                    routing_inferred=False,
                )
                # Attach file-change diff + exit code to the emitted message so
                # the dashboard can render the output card without an extra
                # round-trip. Stored only in the live event, not in DB.
                cc_msg_with_changes = dict(cc_msg)
                cc_msg_with_changes["cc_changes"] = changes
                cc_msg_with_changes["cc_exit_code"] = exit_code
                await _emit(session_id, {"event": "new_message", "message": cc_msg_with_changes})
                await _emit(session_id, {
                    "event": "cc_status",
                    "state": "ok",
                    "last_run_at": _time.time(),
                    "last_file": last_file,
                    "exit_code": exit_code,
                    "changes": changes,
                })

                # ── CC false-success guard (1G) ──────────────────────────
                # Claude Code sometimes claims "I created X" when X doesn't
                # exist. Catch the lie before Claude One verifies and ships
                # a phantom build. Prepend a SYSTEM warning to the message
                # Claude One will read so it can call out the discrepancy.
                false_paths = _check_cc_false_success(cc_output, project_dir)
                if false_paths:
                    logger.warning(
                        f"[{session_id}] CC false-success guard: "
                        f"{len(false_paths)} claimed paths missing — {false_paths}"
                    )
                    cc_warning = (
                        "⚠ CC false-success guard: Claude Code claimed to "
                        "have created/written the following files but they "
                        "do NOT exist in the project directory: "
                        + ", ".join(false_paths)
                        + ". Do NOT trust the success claim. Re-delegate the "
                        "build to Claude Code with [TO:CLAUDE_CODE] and "
                        "explicitly ask it to verify each file exists."
                    )
                    warn_msg = await db.save_message(
                        session_id=session_id,
                        turn=cc_turn,
                        actor="SYSTEM",
                        content=cc_warning,
                    )
                    await _emit(session_id, {"event": "new_message", "message": warn_msg})
                    await _emit(session_id, {
                        "event": "guard_intervention",
                        "actor": "CLAUDE_CODE",
                        "guard": "cc_false_success",
                        "action": "warn",
                        "missing_paths": false_paths,
                    })
                    next_content = f"[SYSTEM WARNING — verify before trusting]\n{cc_warning}\n\n[CLAUDE CODE OUTPUT]\n{cc_output}"
                else:
                    next_content = cc_output

                # ── F1/F2/F3/F4/F5/Q1/Q3 post-run analyze ────────────────
                # Defensive sweep over created/modified files. Auto-fixes
                # CRLF; warns (not blocks) for placeholders, syntax errors,
                # large files, weird encodings, runaway processes, perm
                # errors. Each warning becomes a SYSTEM transcript card so
                # Claude One sees it in the next turn.
                try:
                    cc_stderr_text = ""
                    if cc_result is not None:
                        cc_stderr_text = (cc_result.get("error") or "") if not cc_result.get("success") else ""
                    post_warnings = post_run_analyze(
                        project_dir=project_dir,
                        created=list(changes.get("created") or []),
                        modified=list(changes.get("modified") or []),
                        stderr_text=cc_stderr_text,
                    )
                except Exception as e:
                    logger.warning(f"[{session_id}] post_run_analyze failed: {e}")
                    post_warnings = []
                if post_warnings:
                    pr_text = "\n".join(f"\u26a0\ufe0f {w}" for w in post_warnings[:10])
                    logger.warning(f"[{session_id}] post-CC warnings: {len(post_warnings)}")
                    pr_msg = await db.save_message(
                        session_id=session_id,
                        turn=cc_turn,
                        actor="SYSTEM",
                        content=pr_text,
                    )
                    await _emit(session_id, {"event": "new_message", "message": pr_msg})
                    # Prepend the warnings so Claude One sees them ahead of
                    # the CC output. Caps at 10 in the prompt to keep it
                    # readable; rest are still in the SYSTEM card above.
                    next_content = f"[POST-RUN WARNINGS]\n{pr_text}\n\n{next_content}"

                # ── CC out-of-tree write guard (3B) ──────────────────────
                # Catch the case where CC claims to have written files
                # outside project_dir (e.g. polluted ~/.config, touched a
                # sibling project). These won't show up in our snapshot
                # diff because we only walk project_dir. Surface a warning
                # so the operator can audit; do NOT block — false positives
                # from CC narrating unrelated paths would otherwise stall
                # the build.
                escaped_paths = _check_cc_escaped_paths(cc_output, project_dir)
                if escaped_paths:
                    logger.warning(
                        f"[{session_id}] CC out-of-tree guard: "
                        f"{len(escaped_paths)} path(s) outside project_dir "
                        f"— {escaped_paths}"
                    )
                    escape_warning = (
                        "⚠ Out-of-tree write detected: Claude Code "
                        "referenced these absolute paths outside the "
                        "project directory: " + ", ".join(escaped_paths)
                        + ". Verify these are intentional before "
                        "continuing — the autonomous build should keep "
                        "all changes inside the project_dir unless the "
                        "build doc explicitly requires otherwise."
                    )
                    esc_msg = await db.save_message(
                        session_id=session_id,
                        turn=cc_turn,
                        actor="SYSTEM",
                        content=escape_warning,
                    )
                    await _emit(session_id, {"event": "new_message", "message": esc_msg})
                    await _emit(session_id, {
                        "event": "guard_intervention",
                        "actor": "CLAUDE_CODE",
                        "guard": "cc_out_of_tree",
                        "action": "warn",
                        "escaped_paths": escaped_paths,
                    })
                    next_content = (
                        f"[SYSTEM WARNING — verify before trusting]\n"
                        f"{escape_warning}\n\n{next_content}"
                    )

                # ── No-progress loop breaker (3C) ────────────────────────
                # If CC has run N times in a row without changing anything
                # on disk, the build is spinning. Inject a hard nudge so
                # CLAUDE_ONE either picks a new approach or finalises the
                # doc with [DONE]. Reset the counter after we fire so we
                # don't keep injecting on every subsequent CC turn.
                no_progress = info.get("cc_no_progress_runs", 0)
                if no_progress >= _CC_NO_PROGRESS_THRESHOLD:
                    # If the no-progress breaker is firing AND this doc
                    # has already burned through 3+ CC failures, retrying
                    # is not helping. Skip the doc entirely and advance.
                    doc_failures = info.get("cc_doc_failure_attempts", 0)
                    if doc_failures >= 3:
                        fresh_session = await db.get_session(session_id) or {}
                        docs_state = fresh_session.get("docs_state") or _docs_state_default()
                        docs = docs_state.get("docs") or []
                        skip_idx = docs_state.get("current_index", 0)
                        skip_doc = docs[skip_idx] if 0 <= skip_idx < len(docs) else {}
                        skip_name = skip_doc.get("filename", f"#{skip_idx}")
                        logger.warning(
                            f"[{session_id}] No-progress + {doc_failures} CC "
                            f"failures on {skip_name} — skipping doc"
                        )
                        skip_text = (
                            f"⚠️ Doc {skip_name} skipped after repeated "
                            f"Claude Code failures — no file changes after "
                            f"5 attempts"
                        )
                        skip_msg = await db.save_message(
                            session_id=session_id,
                            turn=cc_turn,
                            actor="SYSTEM",
                            content=skip_text,
                        )
                        await _emit(session_id, {"event": "new_message", "message": skip_msg})
                        await _emit(session_id, {
                            "event": "doc_skipped",
                            "doc_index": skip_idx,
                            "doc": skip_doc,
                            "reason": "cc_no_progress_with_failures",
                            "cc_doc_failures": doc_failures,
                            "no_progress_runs": no_progress,
                        })
                        if 0 <= skip_idx < len(docs):
                            docs[skip_idx]["status"] = "skipped"
                            docs[skip_idx]["skip_reason"] = (
                                f"no_progress_after_{doc_failures}_failures"
                            )
                            docs_state["docs"] = docs
                            await _save_docs_state(session_id, docs_state)
                            await _collapse_completed_doc_history(
                                session_id, info, "CLAUDE_ONE", skip_name,
                            )
                            try:
                                _cascaded = _cascade_dependency_skips(
                                    docs_state, [docs[skip_idx].get("filename") or ""]
                                )
                                if _cascaded:
                                    await _save_docs_state(session_id, docs_state)
                                    logger.warning(
                                        f"[{session_id}] cascade after no_progress skip: "
                                        f"{len(_cascaded)} dependent doc(s) marked dependency_skipped"
                                    )
                                    await _emit(session_id, {
                                        "event": "dependency_cascade_skipped",
                                        "trigger": docs[skip_idx].get("filename") or "",
                                        "cascaded": _cascaded,
                                    })
                            except Exception as _ce:
                                logger.warning(f"[{session_id}] cascade failed: {_ce}")
                        info.setdefault("skipped_docs", []).append({
                            "doc_index": skip_idx,
                            "filename": skip_name,
                            "error": (
                                f"no_progress_after_{doc_failures}_cc_failures"
                            ),
                        })
                        advanced_ok, advance_msg = await _advance_doc_index(
                            session_id,
                            docs_state,
                            expected_from=skip_idx,
                            reason="auto-skip after no-progress + CC failures",
                        )
                        if not advanced_ok:
                            logger.error(
                                f"[{session_id}] no-progress auto-skip advance "
                                f"read-back failed: {advance_msg}"
                            )
                        info["cc_consecutive_failures"] = 0
                        info["cc_no_progress_runs"] = 0
                        info["cc_doc_failure_attempts"] = 0
                        info["cc_doc_silent_hangs"] = 0
                        info["cc_needs_decomposition"] = False
                        info["doc_file_changes_total"] = 0
                        info["doc_git_commits"] = 0
                        info["doc_manifest"] = {}
                        if docs_state.get("current_index", 0) >= len(docs):
                            final_msg = await db.save_message(
                                session_id=session_id,
                                turn=cc_turn,
                                actor="SYSTEM",
                                content="All build documents processed. 🎉",
                            )
                            await _emit(session_id, {
                                "event": "new_message", "message": final_msg,
                            })
                            if await _finalize_build_or_retry_splits(session_id, info):
                                return
                        next_content = None
                        current_actor = "CLAUDE_ONE"
                        continue
                    logger.warning(
                        f"[{session_id}] No-progress loop breaker: "
                        f"{no_progress} consecutive CC runs with no file "
                        f"changes — injecting nudge"
                    )
                    np_warning = (
                        f"⚠ No-progress detected: Claude Code has run "
                        f"{no_progress} times in a row without creating, "
                        f"modifying, or deleting any file in the project "
                        f"directory. Either the current approach is wrong "
                        f"and you need to give Claude Code a concretely "
                        f"different instruction (different file path, "
                        f"different command, different scope), OR this "
                        f"document's deliverable is already built and you "
                        f"should verify it and end with [DONE]. Do NOT "
                        f"re-issue the same delegation."
                    )
                    np_msg = await db.save_message(
                        session_id=session_id,
                        turn=cc_turn,
                        actor="SYSTEM",
                        content=np_warning,
                    )
                    await _emit(session_id, {"event": "new_message", "message": np_msg})
                    await _emit(session_id, {
                        "event": "guard_intervention",
                        "actor": "CLAUDE_CODE",
                        "guard": "cc_no_progress",
                        "action": "warn",
                        "consecutive_runs": no_progress,
                    })
                    next_content = (
                        f"[SYSTEM WARNING — no progress for {no_progress} "
                        f"runs]\n{np_warning}\n\n{next_content}"
                    )
                    info["cc_no_progress_runs"] = 0

                current_actor = "CLAUDE_ONE"
                continue

            # Default route — whatever target wasn't handled above falls back
            # to Claude One. (CLAUDE_ONE → CLAUDE_ONE means it's continuing
            # the conversation with itself — loop detection above handles abuse.)
            next_content = reply
            current_actor = "CLAUDE_ONE"

    except asyncio.CancelledError:
        logger.info(f"[{session_id}] Session cancelled")
        return
    except Exception as e:
        logger.exception(f"[{session_id}] Unexpected error in session loop")
        try:
            await _set_error(
                session_id,
                "errored",
                f"Unexpected internal error: {type(e).__name__}. Check server logs and Retry.",
            )
        except Exception:
            await db.update_session_status(session_id, "errored")
            await _emit(session_id, {"event": "status_change", "status": "errored"})
    finally:
        info = _active.pop(session_id, None)
        if info is not None:
            # OPT 1 — stop prompt-cache keepalive on any loop exit
            # (complete / error / cancel). Best-effort await so a slow ping
            # doesn't wedge the finally block.
            ka = info.get("cache_keepalive")
            if ka is not None:
                try:
                    await asyncio.wait_for(ka.stop(), timeout=5.0)
                except Exception as e:
                    logger.debug(f"[{session_id}] keepalive finally-stop error: {e}")
            if info.get("watchdog_task"):
                info["watchdog_task"].cancel()
            for k in ("waiting_reminder_task", "still_alive_task"):
                t = info.get(k)
                if t and not t.done():
                    t.cancel()
        # Release the Mac sleep lock if this was the last live session.
        if not _any_running_sessions():
            if caffeinate_manager.stop_caffeinate():
                try:
                    await _emit_caffeinate_state()
                except Exception:
                    pass
