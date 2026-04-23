"""Groq-powered session watcher — checks sessions for drift, loops, and trouble."""

import json
import logging
import os

import httpx
from dotenv import load_dotenv
from pathlib import Path

logger = logging.getLogger(__name__)

load_dotenv(Path.home() / ".helper-program" / ".env")

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = "llama-3.3-70b-versatile"
WATCHER_INTERVAL = 10  # turns between checks

WATCHER_SYSTEM_PROMPT = """You are a watchful supervisor for a multi-agent AI build system called Helper Program. Your job is to look at the original build plan and the recent conversation between Claude One (coordinator), Claude Two (specialist), Claude Code (file writer), and the human, and judge whether the build is on track.

Look for these specific failure modes:
1. LOOPING — same task being attempted repeatedly without progress
2. DRIFT — work happening that's NOT in the original plan
3. STALLING — multiple turns with no actual file changes or concrete output
4. CONFUSION — Claude One asking Claude Code the same thing multiple times with slight variations
5. HALLUCINATION — Claude One claiming files were created that don't exist
6. IGNORING INSTRUCTIONS — Claude One trying to write code itself instead of delegating to Claude Code

Respond with a JSON object exactly in this format, no other text:
{
  "verdict": "on_track" | "minor_concern" | "off_track",
  "score": <integer 1-10, where 10 is perfect>,
  "reasoning": "<one sentence>",
  "action": "continue" | "nudge" | "pause_and_ping",
  "nudge_message": "<message to inject as system note, only if action=nudge, else empty>",
  "human_alert": "<message to send to human via Discord, only if action=pause_and_ping, else empty>"
}

Default to "continue" unless you see a real problem. False positives waste the human's time. Be honest but conservative."""


class WatcherError(Exception):
    pass


async def check_session(
    original_plan: str,
    recent_transcript: list[dict],
    project_files: list[str],
    turn: int,
    max_turns: int,
) -> dict | None:
    """Ask Groq to evaluate session health. Returns verdict dict or None on failure."""
    if not GROQ_API_KEY:
        logger.warning("GROQ_API_KEY not set, skipping watcher check")
        return None

    # Format transcript compactly
    transcript_text = "\n\n".join(
        f"[{m.get('actor', '?')} turn {m.get('turn', '?')}]: {m.get('content', '')[:500]}"
        for m in recent_transcript[-12:]  # last 12 messages = ~6 exchanges
    )
    files_text = "\n".join(project_files[:30]) if project_files else "(none)"

    user_prompt = f"""ORIGINAL PLAN (truncated):
{original_plan[:2000]}

PROJECT FILES PRESENT:
{files_text}

RECENT CONVERSATION (last 12 messages):
{transcript_text}

PROGRESS: Turn {turn} of {max_turns}.

Evaluate. Respond with the JSON object."""

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                GROQ_URL,
                headers={
                    "Authorization": f"Bearer {GROQ_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": GROQ_MODEL,
                    "messages": [
                        {"role": "system", "content": WATCHER_SYSTEM_PROMPT},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": 0.2,
                    "max_tokens": 600,
                    "response_format": {"type": "json_object"},
                },
            )
            response.raise_for_status()
            data = response.json()
            content = data["choices"][0]["message"]["content"]
            result = json.loads(content)
            logger.info(
                "Watcher: verdict=%s score=%s action=%s",
                result.get("verdict"),
                result.get("score"),
                result.get("action"),
            )
            return result
    except Exception as e:
        logger.warning(f"Watcher check failed: {e}")
        return None
