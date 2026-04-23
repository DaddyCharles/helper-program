"""Groq-powered opening prompt generator for Helper Program."""

import os
import json
import logging
from pathlib import Path

import httpx
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

load_dotenv(Path.home() / ".helper-program" / ".env")

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = "llama-3.3-70b-versatile"

BUILDER_SYSTEM_PROMPT = """You are a prompt engineer for Helper Program, an autonomous multi-agent build system. Given a plain-language project description, write a structured opening prompt that Claude One (the coordinator) can execute autonomously.

The opening prompt must:
1. Open with a clear goal statement ("You are building X. The final deliverable is Y.")
2. Break the work into 3-8 numbered PHASES with clear boundaries
3. Use [TO:CLAUDE_CODE] tags when file/code work must be delegated to Claude Code
4. Use [TO:HUMAN] tags at natural checkpoints where human decisions are valuable (architecture choices, go/no-go moments)
5. Include file-level acceptance criteria ("Phase 1 is done when X file exists with Y structure")
6. End with "[TO:CLAUDE_CODE] Begin Phase 1."

Rules:
- Claude One must NEVER write code itself — all implementation goes through [TO:CLAUDE_CODE]
- Human checkpoints should be rare (1-3 total) — autonomous operation is the goal
- Be specific about file paths and expected contents
- Include "after each phase, commit the changes with git" as a standard instruction
- Keep phases bounded — each phase should be completable in 3-8 turns
- You may choose the tech stack that best fits the project. The user is non-technical and trusts your judgment. Default to Python for scripts/automation, HTML+CSS+JS for web pages, and whatever the user explicitly mentioned if they did.

Respond with a JSON object in this exact format, no other text:
{
  "opening_prompt": "<the full structured prompt, as Claude One will see it>",
  "estimated_turns": <integer — your realistic estimate of how many turns this will take>,
  "phases": ["<phase 1 short name>", "<phase 2 short name>", ...]
}"""


async def generate_prompt(
    project_description: str,
    tech_stack: str = "",
    success_criteria: str = "",
    constraints: str = "",
) -> dict | None:
    """Ask Groq to generate a structured opening prompt."""
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY not set in ~/.helper-program/.env")

    user_prompt = f"""PROJECT DESCRIPTION:
{project_description}

TECH STACK:
{tech_stack or '(not specified)'}

SUCCESS CRITERIA:
{success_criteria or '(not specified)'}

CONSTRAINTS:
{constraints or '(not specified)'}

Generate the structured opening prompt for Helper Program."""

    try:
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(
                GROQ_URL,
                headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
                json={
                    "model": GROQ_MODEL,
                    "messages": [
                        {"role": "system", "content": BUILDER_SYSTEM_PROMPT},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": 0.4,
                    "max_tokens": 3000,
                    "response_format": {"type": "json_object"},
                },
            )
            response.raise_for_status()
            data = response.json()
            content = data["choices"][0]["message"]["content"]
            result = json.loads(content)
            logger.info(
                "Prompt builder: generated %s-turn plan with %d phases",
                result.get("estimated_turns"),
                len(result.get("phases", [])),
            )
            return result
    except Exception as e:
        logger.error(f"Prompt builder failed: {e}")
        raise
