"""Routing tag parser for inter-actor message routing."""

import re
from typing import NamedTuple

# Matches [TO:TARGET] or [TO: TARGET] (case-insensitive, tolerant of whitespace)
_TAG_RE = re.compile(r"\[TO:\s*([A-Z_]+)\s*\]", re.IGNORECASE)
_DONE_RE = re.compile(r"\[DONE\]", re.IGNORECASE)

VALID_TARGETS = {"CLAUDE_ONE", "CLAUDE_TWO", "CLAUDE_CODE", "HUMAN"}


class RoutingResult(NamedTuple):
    target: str  # normalised uppercase target e.g. "CLAUDE_TWO"
    is_done: bool
    routing_inferred: bool
    note: str  # explanation if routing was inferred or target disabled


def parse_routing_tag(
    text: str,
    sender: str,
    enabled_actors: set[str] | None = None,
) -> RoutingResult:
    """Parse a routing tag from message text.

    Args:
        text: The message text to parse.
        sender: The actor who sent the message (used as fallback).
        enabled_actors: Set of enabled actor names. If None, all are enabled.

    Returns:
        RoutingResult with target, done flag, inferred flag, and note.
    """
    # B4: tolerate combined tags like "[DONE] [TO:HUMAN]" or
    # "[TO:CLAUDE_CODE][DONE]". When BOTH appear, prefer [TO:X] (the model
    # is delegating, not finished). [DONE] anywhere in the message — not
    # just on the last line — counts as done. Whitespace-tolerant via the
    # existing regex flags.
    has_done = bool(_DONE_RE.search(text))
    match = _TAG_RE.search(text)
    if has_done and match is None:
        return RoutingResult(target="HUMAN", is_done=True, routing_inferred=False, note="")

    if not match:
        return RoutingResult(
            target=sender.upper(),
            is_done=False,
            routing_inferred=True,
            note=f"No routing tag found; defaulting to sender ({sender})",
        )

    target = match.group(1).upper().strip()

    if target not in VALID_TARGETS:
        return RoutingResult(
            target=sender.upper(),
            is_done=False,
            routing_inferred=True,
            note=f"Unknown target '{target}'; defaulting to sender ({sender})",
        )

    if target == sender.upper():
        human_name = sender.replace("_", " ").title()
        return RoutingResult(
            target="HUMAN",
            is_done=False,
            routing_inferred=True,
            note=f"{human_name} attempted to route to itself. Routing to human instead.",
        )

    if enabled_actors is not None and target not in enabled_actors:
        return RoutingResult(
            target="HUMAN",
            is_done=False,
            routing_inferred=True,
            note=f"Target '{target}' is disabled; routing to HUMAN for manual handling",
        )

    return RoutingResult(target=target, is_done=False, routing_inferred=False, note="")
