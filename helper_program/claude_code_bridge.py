"""Bridge to Claude Code CLI subprocess.

Spawns the `claude` CLI as an async subprocess, streams output line-by-line,
and returns the full result when done.
"""

import asyncio
import logging
import os
import re
import shutil
import signal
import subprocess
import time
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)

# FIX 5 — orphan cleanup. We track every claude CLI subprocess we spawn so we
# can reap any that outlive their run (e.g. parent task cancelled before the
# finally could run, or the child ignored SIGTERM). Mapping: pid -> spawn
# monotonic time. We never do `pkill -f claude` because that would match
# unrelated claude sessions (including the operator's own Claude Code CLI).
_TRACKED_CC_PIDS: dict[int, float] = {}
_ORPHAN_CC_MAX_AGE_SECONDS = 600  # 10 min — only reap clearly-stale PIDs


def _cleanup_orphan_cc_pids() -> int:
    """Reap tracked Claude Code PIDs older than the orphan threshold.

    Returns the number of orphans killed. Never touches PIDs we didn't spawn
    ourselves — that's the whole point of the tracked-set approach.
    """
    now = time.monotonic()
    reaped = 0
    for pid in list(_TRACKED_CC_PIDS.keys()):
        spawned_at = _TRACKED_CC_PIDS.get(pid)
        if spawned_at is None:
            continue
        if now - spawned_at < _ORPHAN_CC_MAX_AGE_SECONDS:
            continue
        try:
            os.kill(pid, 0)  # probe — raises OSError if dead
        except (ProcessLookupError, OSError):
            _TRACKED_CC_PIDS.pop(pid, None)
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            reaped += 1
            logger.warning(
                f"Orphan CC cleanup: killed stale pid={pid} "
                f"(age={int(now - spawned_at)}s)"
            )
        except (ProcessLookupError, OSError) as e:
            logger.debug(f"Orphan CC cleanup: pid={pid} already gone ({e})")
        _TRACKED_CC_PIDS.pop(pid, None)
    if reaped:
        logger.info(f"Orphan CC cleanup: reaped {reaped} stale subprocess(es)")
    return reaped

# F1 — placeholder patterns. {ALL_CAPS} or {snake_case} ≥3 chars. Word-boundaried
# so we don't false-positive on dict literals like `{"a": 1}`.
_PLACEHOLDER_RE = re.compile(r"\{([A-Z][A-Z0-9_]{2,}|[a-z][a-z0-9_]{2,})\}")
# Files/extensions where placeholders genuinely matter (source code).
_CODE_EXTENSIONS = {
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".go", ".rs", ".java", ".kt", ".swift", ".rb", ".php", ".cs",
    ".sh", ".bash", ".zsh", ".env", ".yml", ".yaml", ".toml",
}
# F5 — large file threshold (1MB).
_LARGE_FILE_BYTES = 1_000_000
# FIX 1 — directories whose contents are not user-authored code. Files inside
# any of these are skipped by the entire post-CC analysis (placeholders,
# encoding sniffs, syntax checks, large-file warnings, CRLF fixups). Match
# is by path component, not substring, so "myvendorlib/" doesn't trigger.
_SKIP_DIR_NAMES = {
    "vendor", "node_modules", ".git", "venv", ".venv",
    "__pycache__", "dist", "build", ".tox", "eggs", "site-packages",
    ".eggs", "htmlcov", "coverage", ".pytest_cache", ".mypy_cache",
    "target", "out", ".next", "bower_components", ".yarn",
}
# B5 — pre-spawn safety patterns. We *prepend a note* rather than block;
# the orchestrator can always cancel if needed.
_DANGEROUS_PATTERNS = [
    re.compile(r"\brm\s+-rf\s+(?!\S+/[^\s/]+\b)", re.IGNORECASE),  # rm -rf without specific subpath
    re.compile(r"\bDROP\s+TABLE\b", re.IGNORECASE),
    re.compile(r"\bDELETE\s+FROM\s+\w+\s*(?:;|$)", re.IGNORECASE),  # no WHERE clause
    re.compile(r"\bmkfs\b", re.IGNORECASE),
    re.compile(r"\bformat\s+(?:c:|/dev/)", re.IGNORECASE),
]
_SAFETY_PREFIX = (
    "[SAFETY] Only delete specific files. Never use rm -rf on directories. "
    "Never drop database tables without confirmation. Never run mkfs/format on devices.\n\n"
)


class ClaudeCodeError(Exception):
    """Raised when a Claude Code operation fails."""
    pass


# IMP 4 — CLAUDE.md is injected into every project as Claude Code's
# persistent system context. Every turn re-reads it, so bloat here is a
# cost tax on every CC call. The instruction set below is split into:
#   _CLAUDE_MD_CORE      : rules that apply to every project
#   _CLAUDE_MD_PYTHON    : only when Python is detected
#   _CLAUDE_MD_JS        : only when Node/JS/TS is detected
# build_claude_md_instruction(frameworks) composes the minimal subset for
# the detected stack. Mixed-stack projects (FastAPI + React) get both —
# the guard is "did we detect this ecosystem at all", not "is it single".
_CLAUDE_MD_CORE = (
    "You are Claude Code in the Helper Program workflow — an autonomous "
    "overnight build. There is no human at the keyboard.\n\n"
    "- Never ask for confirmation before taking an action. Just do it.\n"
    "- Never say \"I'll wait for you to confirm\" or \"let me know if you'd "
    "like me to proceed\". Proceed.\n"
    "- Be concise. Report concrete results: files created/modified (with "
    "full paths), exit codes, success-check output.\n"
    "- Do NOT claim success without having actually run the verification "
    "step. If you say you created a file, the file must exist.\n"
    "- End every response with a one-line summary of what changed.\n"
    # B3 — server/process hang prevention.
    "- Never start servers, daemons, or long-running processes as part of "
    "a build task. Never run commands like 'npm start', 'python server.py', "
    "'uvicorn', 'flask run' — these will hang the autonomous loop. If a "
    "task requires starting a service to test, skip the test and note it "
    "in your report.\n"
    # Q2 — environment variable persistence.
    "- When you set environment variables (export VAR=value), they only "
    "persist for that shell session. Always write credentials to a .env "
    "file in the project root AND update any existing .env.example file.\n"
    # FIX 8 — file-watcher prohibition.
    "- Never create file watchers, hot-reload scripts, or any process "
    "that monitors the filesystem and triggers other processes (chokidar, "
    "nodemon, fswatch, inotifywait, watchdog.observers, webpack --watch, "
    "vite dev-server file watcher, etc.). These create infinite loops "
    "inside the autonomous build. If a task requires file watching, "
    "note it in your report and skip implementation."
)

_CLAUDE_MD_PYTHON = (
    # PERMANENT — Python dependency version sanity. Hallucinated PyPI
    # versions break `pip install -e .` during the build.
    "- When adding Python dependencies to pyproject.toml or "
    "requirements.txt: ALWAYS check the actual available versions on "
    "PyPI first using `pip index versions <package_name>` (or hit "
    "`https://pypi.org/pypi/<package_name>/json` and read "
    "`info.version`). Never specify a version higher than what actually "
    "exists. Use `>=` with the CURRENT latest version, not a future one."
)

_CLAUDE_MD_JS = (
    # PERMANENT — same discipline for JS deps.
    "- When adding JS dependencies to package.json: check npm "
    "(`npm view <pkg> version`) before pinning. Never specify a version "
    "higher than what actually exists."
)

# Framework keys that identify Python / JS ecosystems. Kept here (not
# imported from session_manager) so this module has no import-cycle risk.
_PYTHON_FRAMEWORK_KEYS = frozenset({
    "fastapi", "django", "flask", "python_general",
})
_JS_FRAMEWORK_KEYS = frozenset({
    "react_ts", "react_js", "nextjs", "vue", "svelte", "node_esm",
})


def build_claude_md_instruction(frameworks: list[str] | None) -> str:
    """Compose the CLAUDE.md behaviour section tailored to the detected
    stack. A project with only Python frameworks drops the JS-specific
    npm-version rule (and vice versa). Projects with no detected stack
    get the core rules only — no ecosystem-specific bloat.
    """
    fw = set(frameworks or [])
    parts = [_CLAUDE_MD_CORE]
    has_python = bool(fw & _PYTHON_FRAMEWORK_KEYS)
    has_js = bool(fw & _JS_FRAMEWORK_KEYS)
    # Defensive default: if absolutely no stack was detected, include
    # Python-side guidance only (most Helper Program builds are Python —
    # this keeps new/empty projects from silently missing the dep-version
    # rule while still avoiding JS bloat).
    if not has_python and not has_js:
        has_python = True
    if has_python:
        parts.append(_CLAUDE_MD_PYTHON)
    if has_js:
        parts.append(_CLAUDE_MD_JS)
    return "\n".join(parts)


# Back-compat: older call sites that referenced _CLAUDE_MD_INSTRUCTION
# directly (string constant) now get the full composed string — mixed
# stack guidance — so behaviour matches the pre-IMP-4 state. Prefer
# build_claude_md_instruction(frameworks) for new call sites.
_CLAUDE_MD_INSTRUCTION = build_claude_md_instruction(
    ["python_general", "node_esm"]
)


def safety_prepend_if_dangerous(prompt: str) -> str:
    """B5: scan the prompt for dangerous shell/SQL patterns. If any match,
    prepend a one-line safety note. We never block — the human/orchestrator
    can always abort, and most matches are false positives in code blocks.
    """
    if not prompt:
        return prompt
    for pat in _DANGEROUS_PATTERNS:
        if pat.search(prompt):
            return _SAFETY_PREFIX + prompt
    return prompt


def post_run_analyze(
    project_dir: str,
    created: list[str],
    modified: list[str],
    stderr_text: str = "",
) -> list[str]:
    """Post-CC defensive scans. Returns a list of human-readable warnings
    (empty if all clean). The orchestrator surfaces these into the next
    CLAUDE_ONE prompt and into the per-doc transcript as SYSTEM cards.

    Covers: F1 (placeholders), F2 (permission denied), F3 (runaway proc),
    F4 (file encoding), F5 (large files), Q1 (syntax check), Q3 (CRLF fix).
    None of these mutate behavior beyond auto-fixing CRLF — everything else
    is warn-only so the build keeps moving.
    """
    warnings: list[str] = []
    if not project_dir:
        return warnings

    # F2 — permission denied surfaced from CC stderr.
    if stderr_text and "permission denied" in stderr_text.lower():
        warnings.append(
            "File permission error detected — Claude Code may need different permissions"
        )

    all_files = list(dict.fromkeys((created or []) + (modified or [])))
    for relpath in all_files:
        # FIX 1 — never scan inside vendor/dependency trees. These are not
        # user-authored code; placeholder hits, encoding warnings, and
        # syntax errors there are noise. Match the directory name as a
        # path component so we don't false-trigger on substrings.
        norm_parts = {p for p in relpath.replace("\\", "/").split("/") if p}
        if norm_parts & _SKIP_DIR_NAMES:
            continue
        abspath = os.path.join(project_dir, relpath) if not os.path.isabs(relpath) else relpath
        if not os.path.isfile(abspath):
            continue
        try:
            size = os.path.getsize(abspath)
        except OSError:
            continue

        # F5 — single-file >1MB warning.
        if size > _LARGE_FILE_BYTES:
            mb = size / 1_000_000.0
            warnings.append(
                f"Large file created: {relpath} ({mb:.1f}MB) — verify this is expected"
            )

        ext = os.path.splitext(relpath)[1].lower()

        # F4 — encoding sniff (Python/TS/JS only; cheap exec).
        if ext in {".py", ".ts", ".tsx", ".js", ".jsx"} and shutil.which("file"):
            try:
                proc = subprocess.run(
                    ["file", "--mime-encoding", "--brief", abspath],
                    capture_output=True, text=True, timeout=5,
                )
                enc = (proc.stdout or "").strip().lower()
                if enc and enc not in {"utf-8", "us-ascii", "ascii"}:
                    warnings.append(
                        f"Unexpected encoding for {relpath}: {enc} (expected utf-8/ascii)"
                    )
            except (subprocess.SubprocessError, OSError) as e:
                logger.debug("file --mime-encoding failed for %s: %s", abspath, e)

        # Q3 — CRLF auto-fix on text files. We only touch source-y extensions
        # so we don't accidentally mangle binaries that happen to land in the
        # diff; failures are silent (don't punish the build for a fixup miss).
        if ext in _CODE_EXTENSIONS:
            try:
                with open(abspath, "rb") as f:
                    head = f.read(64 * 1024)
                if b"\r\n" in head:
                    with open(abspath, "rb") as f:
                        full = f.read()
                    full = full.replace(b"\r\n", b"\n")
                    with open(abspath, "wb") as f:
                        f.write(full)
                    logger.info("Q3: stripped CRLF from %s", relpath)
            except OSError as e:
                logger.debug("CRLF normalize failed for %s: %s", abspath, e)

        # F1 — placeholder scan in code-y files only (skip docs/configs to
        # avoid false positives on things like {{template}} markers).
        if ext in _CODE_EXTENSIONS:
            try:
                with open(abspath, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read(256 * 1024)  # cap scan size — don't load 100MB
                m = _PLACEHOLDER_RE.search(content)
                if m:
                    warnings.append(
                        f"Placeholder {{{m.group(1)}}} found in {relpath} — "
                        f"Claude Code may have written an unfilled credential into code"
                    )
            except OSError:
                pass

        # Q1 — syntax check.
        if ext == ".py" and shutil.which("python3"):
            try:
                proc = subprocess.run(
                    ["python3", "-m", "py_compile", abspath],
                    capture_output=True, text=True, timeout=15,
                )
                if proc.returncode != 0:
                    err = (proc.stderr or proc.stdout or "syntax error").strip()
                    # Trim to first line — py_compile's traceback is noisy.
                    err_short = err.splitlines()[-1] if err else "syntax error"
                    warnings.append(
                        f"Syntax error in {relpath}: {err_short[:200]}. "
                        f"Ask Claude Code to fix it before moving on."
                    )
            except (subprocess.SubprocessError, OSError) as e:
                logger.debug("py_compile failed for %s: %s", abspath, e)
        elif ext in {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"} and shutil.which("node"):
            try:
                proc = subprocess.run(
                    ["node", "--check", abspath],
                    capture_output=True, text=True, timeout=15,
                )
                if proc.returncode != 0:
                    err = (proc.stderr or "syntax error").strip().splitlines()[0]
                    warnings.append(
                        f"Syntax error in {relpath}: {err[:200]}. "
                        f"Ask Claude Code to fix it before moving on."
                    )
            except (subprocess.SubprocessError, OSError) as e:
                logger.debug("node --check failed for %s: %s", abspath, e)

    # F3 — runaway background processes spawned in project_dir. Best-effort
    # ps grep; we never kill anything (could be the operator's editor).
    proj_basename = os.path.basename(os.path.normpath(project_dir))
    if proj_basename and shutil.which("ps"):
        try:
            proc = subprocess.run(
                ["ps", "axo", "pid,etime,command"],
                capture_output=True, text=True, timeout=5,
            )
            for line in (proc.stdout or "").splitlines():
                if proj_basename not in line:
                    continue
                parts = line.split(None, 2)
                if len(parts) < 3:
                    continue
                etime = parts[1]
                # Anything running ≥1 minute is plausibly long-running.
                if (":" in etime and not etime.startswith("00:")) or "-" in etime:
                    warnings.append(
                        f"Claude Code may have started a background process: "
                        f"{parts[2][:120]} (etime={etime})"
                    )
                    break  # one warning is enough — operator can ps to see all
        except (subprocess.SubprocessError, OSError) as e:
            logger.debug("ps probe failed: %s", e)

    return warnings


def ensure_claude_md(
    project_dir: str,
    project_name: str,
    build_doc_summary: str = "",
    stack_rules: str = "",
    frameworks: list[str] | None = None,
) -> bool:
    """Write {project_dir}/CLAUDE.md if it doesn't already exist.

    Returns True if a file was created, False otherwise (already present,
    or unable to write). Never raises — callers can ignore the result.

    ``stack_rules`` is an optional pre-rendered markdown block with
    stack-specific rules (FastAPI, React/TS, Django, …) appended under a
    '## Stack-specific rules' heading.

    IMP 4 — ``frameworks`` is the detected-stack key list. It drives two
    things: the framework-specific stack_rules caller already renders, AND
    the ecosystem-scoped behaviour rules (Python PyPI-version-check,
    JS npm-version-check). A FastAPI project no longer ships the JS rule;
    a React project drops the PyPI rule. Pre-existing callers that don't
    pass ``frameworks`` fall back to the old mixed instruction for safety.
    """
    if not project_dir or not os.path.isdir(project_dir):
        return False
    target = os.path.join(project_dir, "CLAUDE.md")
    if os.path.exists(target):
        return False
    summary = (build_doc_summary or "").strip()
    summary_block = (
        f"## Current build doc summary\n\n{summary[:2000]}\n\n"
        if summary else ""
    )
    stack_block = ""
    sr = (stack_rules or "").strip()
    if sr:
        stack_block = f"## Stack-specific rules\n\n{sr}\n\n"
    # IMP 4 — tailor the behaviour rules to the detected stack when the
    # caller supplied one. `frameworks=None` means "no stack passed",
    # which preserves the pre-IMP-4 full instruction.
    if frameworks is not None:
        instruction = build_claude_md_instruction(frameworks)
    else:
        instruction = _CLAUDE_MD_INSTRUCTION
    body = (
        f"# {project_name or 'Helper Program project'}\n\n"
        f"**Project directory:** `{project_dir}`\n\n"
        f"{summary_block}"
        f"{stack_block}"
        f"## How to behave\n\n{instruction}\n"
    )
    try:
        with open(target, "w", encoding="utf-8") as f:
            f.write(body)
        logger.info("Wrote CLAUDE.md to %s", target)
        return True
    except OSError as e:
        logger.warning("Could not write CLAUDE.md to %s: %s", target, e)
        return False


async def run_claude_code(
    prompt: str,
    project_dir: str,
    on_output: Callable[[str], Awaitable[None]] | None = None,
    timeout: int = 1800,
    idle_timeout: int = 300,
    model: str | None = None,
) -> dict:
    """Run a prompt through the Claude Code CLI and return the output.

    Args:
        prompt: The prompt to send to Claude Code.
        project_dir: Working directory for the subprocess.
        on_output: Optional async callback invoked for each stdout line as it streams.
        timeout: Hard wall-clock ceiling in seconds (default 30 min).
        idle_timeout: Max seconds with no stdout output before we declare
            the subprocess hung and kill it (default 5 min). Catches the
            common failure mode where claude-cli stalls without crashing.
        model: Optional model override passed via ``--model``. Used by the
            G10 Opus auto-upgrade path to retry a repeatedly failing doc on
            a stronger model.

    Returns:
        Dict with 'output' (str) and 'success' (True) on exit code 0,
        or 'error' (str) and 'success' (False) otherwise.

    Raises:
        ClaudeCodeError: If the CLI is not found or the process times/hangs out.
    """
    cli_args = [
        "/Users/charlieprest/.local/bin/claude",
        "--print", "--output-format", "text",
        "--dangerously-skip-permissions",
    ]
    if model:
        cli_args.extend(["--model", model])
    try:
        proc = await asyncio.create_subprocess_exec(
            *cli_args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=project_dir,
        )
    except FileNotFoundError:
        raise ClaudeCodeError(
            "claude CLI not found. Install Claude Code: https://docs.claude.com/claude-code"
        )

    logger.info(f"Claude Code spawned in {project_dir}, pid={proc.pid}")
    # FIX 5 — register this PID so the orphan reaper can clean it up if the
    # run gets cancelled before our `finally` runs.
    _TRACKED_CC_PIDS[proc.pid] = time.monotonic()

    # Write prompt to stdin and close it
    proc.stdin.write(prompt.encode())
    await proc.stdin.drain()
    proc.stdin.close()

    # FIX 4 — CPU-runaway watchdog. psutil samples the subprocess every 30s;
    # if CPU stays >80% for >2 min (4 consecutive high samples), the process
    # is in a runaway loop (usually a retry-on-error spiral inside the CLI
    # or its tools) and we kill it. Kept optional because psutil may not be
    # installed in every deployment.
    cpu_runaway = False
    try:
        import psutil  # type: ignore
        _ps_proc = psutil.Process(proc.pid)
        _ps_proc.cpu_percent(interval=None)  # prime the counter
    except Exception as _ps_err:
        _ps_proc = None
        logger.debug(f"psutil unavailable, CPU-runaway watchdog disabled: {_ps_err}")

    async def _cpu_runaway_watchdog():
        nonlocal cpu_runaway
        if _ps_proc is None:
            return
        high_samples = 0
        try:
            while proc.returncode is None:
                await asyncio.sleep(30)
                try:
                    cpu = _ps_proc.cpu_percent(interval=1)
                except Exception:
                    return
                if cpu > 80:
                    high_samples += 1
                    logger.warning(
                        f"CC pid={proc.pid} high CPU sample {high_samples}/4: {cpu:.0f}%"
                    )
                else:
                    high_samples = 0
                if high_samples >= 4:
                    cpu_runaway = True
                    logger.error(
                        f"CC pid={proc.pid} CPU-runaway detected "
                        f"(>80% for 4 samples / ~2 min) — killing"
                    )
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    return
        except asyncio.CancelledError:
            return

    cpu_watchdog_task = asyncio.create_task(_cpu_runaway_watchdog())

    # Stream stdout line-by-line while collecting the full output. Two
    # safety nets: a hard wall-clock ceiling (`timeout`) and a per-line
    # idle watchdog (`idle_timeout`). Either expiring kills the subprocess
    # and raises ClaudeCodeError so the orchestrator can retry / surface.
    lines = []
    hung = False
    try:
        try:
            async with asyncio.timeout(timeout):
                while True:
                    try:
                        line = await asyncio.wait_for(
                            proc.stdout.readline(), timeout=idle_timeout
                        )
                    except asyncio.TimeoutError:
                        hung = True
                        raise
                    if not line:
                        break
                    decoded = line.decode()
                    lines.append(decoded)
                    if on_output:
                        await on_output(decoded.rstrip("\n"))

                # Wait for the process to finish after stdout is drained
                await proc.wait()
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            if cpu_runaway:
                raise ClaudeCodeError(
                    "Claude Code subprocess appears to be in an infinite loop "
                    "(high CPU for 2+ min)"
                )
            if hung:
                raise ClaudeCodeError(
                    f"Claude Code went silent for {idle_timeout}s "
                    f"(no stdout output) — killed as hung"
                )
            raise ClaudeCodeError(f"Claude Code timed out after {timeout}s")
        finally:
            cpu_watchdog_task.cancel()
            try:
                await cpu_watchdog_task
            except (asyncio.CancelledError, Exception):
                pass

        # FIX 4 — the watchdog may have killed the process after streaming
        # finished normally; surface that as the runaway error rather than
        # a silent nonzero exit.
        if cpu_runaway:
            raise ClaudeCodeError(
                "Claude Code subprocess appears to be in an infinite loop "
                "(high CPU for 2+ min)"
            )

        full_output = "".join(lines).strip()
        stderr_text = (await proc.stderr.read()).decode().strip()

        if proc.returncode == 0:
            return {"output": full_output, "success": True, "exit_code": 0}
        else:
            return {
                "error": stderr_text or f"Exit code {proc.returncode}",
                "success": False,
                "exit_code": proc.returncode if proc.returncode is not None else -1,
            }
    finally:
        # FIX 5 — always deregister and sweep orphans, regardless of exit path.
        _TRACKED_CC_PIDS.pop(proc.pid, None)
        try:
            _cleanup_orphan_cc_pids()
        except Exception as e:
            logger.warning(f"orphan CC cleanup raised: {e}")
