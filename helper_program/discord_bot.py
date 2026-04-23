"""Discord bot integration for Helper Program.

Posts a message when a session routes [TO:HUMAN], and listens for replies
to route back into the waiting session via session_manager.submit_human_reply.

Credentials are read from ~/.helper-program/config.yaml (the same file the
Settings panel writes to). No .env file is consulted.
"""

import asyncio
import logging
from typing import Awaitable, Callable

import discord
from discord import ui, ButtonStyle, Interaction, TextStyle

from helper_program import config as _config
from helper_program.groq_manager import simplify_for_human

logger = logging.getLogger(__name__)

# Resolved at startup from config.yaml — see _load_creds().
_TOKEN: str | None = None
_CHANNEL_ID: int | None = None
DISCORD_USER_ID: str | None = None  # Optional @-mention target

# Bot client — only created if credentials are present
_client: discord.Client | None = None
_channel: discord.TextChannel | None = None
_ready_event: asyncio.Event = asyncio.Event()

# In-memory map: discord message_id -> session_id
_message_to_session: dict[int, str] = {}

# Callback: async (session_id, content) -> None — set by api.py
_reply_callback: Callable[[str, str], Awaitable[None]] | None = None

# 4C: Discord bot health monitor — discord.py's gateway handles transient
# reconnects internally, so this watchdog only fires when the gateway truly
# stayed down across a check interval (auth fail, hard close, OOM-killed
# session). We re-attempt start() from scratch in that case and escalate
# after _HEALTH_FAILURE_THRESHOLD consecutive failures so the failure shows
# up in operator-visible logs (not just discord.py's internal warnings).
_HEALTH_CHECK_INTERVAL_S = 30 * 60  # every 30 minutes
_HEALTH_FAILURE_THRESHOLD = 3
_health_failures: int = 0
_health_task: asyncio.Task | None = None


def set_reply_callback(fn: Callable[[str, str], Awaitable[None]]):
    global _reply_callback
    _reply_callback = fn


def _load_creds() -> tuple[str, int | None, str | None]:
    """Pull (bot_token, channel_id, user_id) from config.yaml. None on missing."""
    cfg = _config.get_config() or {}
    discord_cfg = cfg.get("discord") or {}
    token = (discord_cfg.get("bot_token") or "").strip()
    channel_raw = str(discord_cfg.get("channel_id") or "").strip()
    user_raw = str(discord_cfg.get("user_id") or "").strip()
    try:
        channel_id = int(channel_raw) if channel_raw else None
    except ValueError:
        channel_id = None
        logger.warning("Discord channel_id %r is not an integer — ignoring", channel_raw)
    return token, channel_id, (user_raw or None)


def _is_configured() -> bool:
    return bool(_TOKEN and _CHANNEL_ID)


# ---------------------------------------------------------------------------
# Interactive Views
# ---------------------------------------------------------------------------

class QuickReplyModal(ui.Modal, title="Reply to Helper Program"):
    def __init__(self, session_id: str, question: str):
        super().__init__()
        self.session_id = session_id
        self.reply_input = ui.TextInput(
            label="Your reply",
            style=TextStyle.paragraph,
            placeholder="Type your reply here...",
            required=True,
            max_length=2000,
        )
        self.add_item(self.reply_input)

    async def on_submit(self, interaction: Interaction):
        from helper_program import session_manager
        try:
            await session_manager.submit_human_reply(self.session_id, str(self.reply_input.value))
            await interaction.response.send_message("\u2705 Reply sent. Session resuming.", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"Failed to send reply: {e}", ephemeral=True)


class HumanReplyView(ui.View):
    def __init__(self, session_id: str, session_name: str, question: str):
        super().__init__(timeout=None)
        self.session_id = session_id
        self.session_name = session_name
        self.question = question
        self.add_item(ui.Button(
            label="Open Dashboard",
            style=ButtonStyle.link,
            url=f"http://127.0.0.1:7777/?session={session_id}",
            emoji="\U0001f517",
        ))

    @ui.button(label="Quick Reply", style=ButtonStyle.primary, emoji="\U0001f4e5")
    async def quick_reply(self, interaction: Interaction, button: ui.Button):
        modal = QuickReplyModal(self.session_id, self.question)
        await interaction.response.send_modal(modal)

    @ui.button(label="Pause", style=ButtonStyle.secondary, emoji="\u23f8")
    async def pause_btn(self, interaction: Interaction, button: ui.Button):
        from helper_program import session_manager
        try:
            await session_manager.pause_session(self.session_id)
            await interaction.response.send_message("\u23f8 Session paused.", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"Couldn't pause: {e}", ephemeral=True)

    @ui.button(label="Stop", style=ButtonStyle.danger, emoji="\u23f9")
    async def stop_btn(self, interaction: Interaction, button: ui.Button):
        from helper_program import session_manager
        try:
            await session_manager.stop_session(self.session_id)
            await interaction.response.send_message("\u23f9 Session stopped.", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"Couldn't stop: {e}", ephemeral=True)


class ProgressView(ui.View):
    def __init__(self, session_id: str):
        super().__init__(timeout=None)
        self.session_id = session_id
        self.add_item(ui.Button(
            label="Open",
            style=ButtonStyle.link,
            url=f"http://127.0.0.1:7777/?session={session_id}",
            emoji="\U0001f517",
        ))

    @ui.button(label="Pause", style=ButtonStyle.secondary, emoji="\u23f8")
    async def pause_btn(self, interaction: Interaction, button: ui.Button):
        from helper_program import session_manager
        try:
            await session_manager.pause_session(self.session_id)
            await interaction.response.send_message("\u23f8 Paused.", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"Couldn't pause: {e}", ephemeral=True)

    @ui.button(label="Stop", style=ButtonStyle.danger, emoji="\u23f9")
    async def stop_btn(self, interaction: Interaction, button: ui.Button):
        from helper_program import session_manager
        try:
            await session_manager.stop_session(self.session_id)
            await interaction.response.send_message("\u23f9 Stopped.", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"Couldn't stop: {e}", ephemeral=True)


# ---------------------------------------------------------------------------
# Bot startup
# ---------------------------------------------------------------------------

async def start_bot() -> None:
    """Start the Discord bot as a background asyncio task. Returns once ready (or on failure)."""
    global _client, _channel, _TOKEN, _CHANNEL_ID, DISCORD_USER_ID
    _TOKEN, _CHANNEL_ID, DISCORD_USER_ID = _load_creds()

    if not _is_configured():
        logger.warning("Discord bot disabled — no bot_token/channel_id in ~/.helper-program/config.yaml. Add them via Settings.")
        return

    intents = discord.Intents.default()
    intents.message_content = True
    _client = discord.Client(intents=intents)

    @_client.event
    async def on_ready():
        global _channel
        logger.info("Discord bot connected as %s", _client.user)
        try:
            _channel = _client.get_channel(_CHANNEL_ID) or await _client.fetch_channel(_CHANNEL_ID)
            logger.info("Discord bot watching channel: #%s (%s)", _channel.name, _CHANNEL_ID)
        except Exception as e:
            logger.error("Discord bot could not fetch channel %s: %s", _CHANNEL_ID, e)
        _ready_event.set()

    @_client.event
    async def on_message(message: discord.Message):
        # Ignore own messages
        if message.author == _client.user:
            return
        # Only care about replies to our ping messages
        if not message.reference or not message.reference.message_id:
            return
        ref_id = message.reference.message_id
        session_id = _message_to_session.get(ref_id)
        if not session_id:
            return
        if not _reply_callback:
            logger.warning("Discord reply received but no reply_callback set")
            return
        content = message.content.strip()
        if not content:
            return
        logger.info("Discord reply for session %s: %s", session_id, content[:80])
        try:
            await _reply_callback(session_id, content)
            await message.add_reaction("\u2705")  # checkmark
        except Exception as e:
            logger.error("Failed to submit Discord reply for session %s: %s", session_id, e)
            try:
                await message.add_reaction("\u274c")  # X mark
            except Exception:
                pass

    # Start the bot in the background — don't block the caller
    async def _run():
        try:
            await _client.start(_TOKEN)
        except Exception as e:
            logger.error("Discord bot failed to start: %s", e)
            _ready_event.set()  # Unblock anyone waiting

    asyncio.create_task(_run())

    # Wait up to 15 seconds for the bot to be ready
    try:
        await asyncio.wait_for(_ready_event.wait(), timeout=15)
    except asyncio.TimeoutError:
        logger.warning("Discord bot did not become ready within 15s — continuing without it")

    # 4C: kick off the health-monitor watchdog (idempotent — won't double-start).
    _start_health_monitor()


def _start_health_monitor() -> None:
    """Spawn the 30-minute Discord-health watchdog if it isn't already running."""
    global _health_task
    if _health_task is not None and not _health_task.done():
        return
    _health_task = asyncio.create_task(_health_monitor_loop())


async def _health_monitor_loop() -> None:
    """Every 30 min, verify the gateway is connected; reconnect if not."""
    global _health_failures, _client, _ready_event
    while True:
        try:
            await asyncio.sleep(_HEALTH_CHECK_INTERVAL_S)
        except asyncio.CancelledError:
            return

        if not _is_configured():
            # Credentials were never set or got removed — nothing to monitor.
            continue

        healthy = (
            _client is not None
            and not _client.is_closed()
            and _client.is_ready()
        )
        if healthy:
            if _health_failures > 0:
                logger.info("Discord bot health restored after %d failed check(s)", _health_failures)
            _health_failures = 0
            continue

        _health_failures += 1
        logger.warning(
            "Discord bot health check failed (consecutive failures=%d): "
            "client=%s closed=%s ready=%s",
            _health_failures,
            _client is not None,
            _client.is_closed() if _client else "n/a",
            _client.is_ready() if _client else "n/a",
        )

        # Try to bring it back. If a previous client is hung, close it and
        # build a fresh one — discord.Client objects are not safely re-startable
        # once .close() has been called, so we always recreate.
        try:
            if _client is not None:
                try:
                    await _client.close()
                except Exception:
                    pass
            _client = None
            _ready_event = asyncio.Event()
            await start_bot()
        except Exception as e:
            logger.error("Discord bot reconnect attempt failed: %s", e)

        if _health_failures >= _HEALTH_FAILURE_THRESHOLD:
            # Escalate — operator-visible log line so the watchdog failure
            # surfaces in launchd's stderr file, not just runtime warnings.
            logger.error(
                "Discord bot has failed %d consecutive health checks "
                "(~%d minutes offline). Manual intervention may be required: "
                "check ~/.helper-program/config.yaml credentials and network.",
                _health_failures,
                _health_failures * (_HEALTH_CHECK_INTERVAL_S // 60),
            )


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

async def notify_human_needed(
    session_name: str,
    session_id: str,
    question: str,
    urgency: str = "normal",
    progress: dict | None = None,
) -> str | None:
    """Post a human-friendly embed when a session needs human input.

    Runs the raw question through Groq first to get a phone-readable summary;
    keeps the original text tucked into a spoiler block so the technical
    detail is still one tap away.

    `progress` (optional) — {doc_index, doc_total, turn, max_turns}. When
    supplied, renders as a "Progress" field so the human can see how far
    along the build is without opening the dashboard.

    Returns the posted message ID as a string, or None on failure.
    """
    if not _is_configured() or _channel is None:
        return None

    mention = f"<@{DISCORD_USER_ID}>" if DISCORD_USER_ID else None

    # Map our 2-value urgency argument onto simplify's 4-value space.
    hint = "error" if urgency == "high" else "needs_input"
    simplified = await simplify_for_human(
        question,
        session_name=session_name or "",
        urgency_hint=hint,
        progress=progress,
    )
    emoji = simplified["emoji"]
    summary = simplified["summary"]
    action = simplified["action"]
    location = simplified["location"]
    progress_line = simplified.get("progress", "")
    color_by_urgency = {
        "complete":     0x2F7A3A,
        "needs_input":  0xE8A86B,
        "question":     0xE8A86B,
        "error":        0xE86C4D,
    }
    color = color_by_urgency.get(simplified["urgency"], 0xE8A86B)

    raw_trimmed = (question or "").strip()[:900]
    spoiler_block = f"\n\n||Technical details: {raw_trimmed}||" if raw_trimmed else ""

    embed = discord.Embed(
        title=f"{emoji} {summary}",
        description=f"**Session:** {session_name or '(unnamed)'}" + spoiler_block,
        color=color,
    )
    embed.add_field(name="What to do", value=action[:1024], inline=False)
    embed.add_field(name="Where", value=location[:1024], inline=False)
    if progress_line:
        embed.add_field(name="Progress", value=progress_line[:1024], inline=False)
    embed.set_footer(text="Helper Program \u2022 tap to open dashboard")

    view = HumanReplyView(session_id, session_name, question)

    try:
        msg = await _channel.send(content=mention, embed=embed, view=view)
        _message_to_session[msg.id] = session_id
        logger.info("Discord ping sent for session %s, message_id=%s", session_id, msg.id)
        return str(msg.id)
    except Exception as e:
        logger.error("Failed to send Discord ping for session %s: %s", session_id, e)
        return None


class RateLimitView(ui.View):
    """Buttons attached to the rate-limit ping. Interactions are handled via
    the bot's existing gateway connection — no public HTTP endpoint or ngrok
    tunnel is required, because discord.py's gateway is what receives the
    component_interaction events."""

    def __init__(self, session_id: str):
        super().__init__(timeout=None)
        self.session_id = session_id
        self.add_item(ui.Button(
            label="Open Dashboard",
            style=ButtonStyle.link,
            url=f"http://127.0.0.1:7777/?session={session_id}",
            emoji="\U0001f517",
        ))

    @ui.button(label="Retry Now", style=ButtonStyle.success, emoji="\u25b6")
    async def retry_btn(self, interaction: Interaction, button: ui.Button):
        from helper_program import session_manager
        try:
            await session_manager.retry_session(self.session_id)
            await interaction.response.send_message(
                "\u25b6 Retry triggered — session resuming.", ephemeral=True
            )
        except Exception as e:
            await interaction.response.send_message(
                f"Couldn't retry: {e}", ephemeral=True
            )

    @ui.button(label="Pause Build", style=ButtonStyle.secondary, emoji="\u23f8")
    async def pause_btn(self, interaction: Interaction, button: ui.Button):
        from helper_program import session_manager
        try:
            await session_manager.pause_session(self.session_id)
            await interaction.response.send_message(
                "\u23f8 Build paused — auto-retry cancelled.", ephemeral=True
            )
        except Exception as e:
            await interaction.response.send_message(
                f"Couldn't pause: {e}", ephemeral=True
            )


def _format_cooldown(seconds: int) -> str:
    """Render a cooldown duration in the most natural unit."""
    if seconds < 60:
        unit = "second" if seconds == 1 else "seconds"
        return f"{seconds} {unit}"
    minutes = seconds // 60
    unit = "minute" if minutes == 1 else "minutes"
    return f"{minutes} {unit}"


async def notify_rate_limited(
    session_name: str,
    session_id: str,
    doc_label: str = "",
    turn: int = 0,
    cooldown_seconds: int = 30,
) -> str | None:
    """Post the orange rate-limit ping with retry/pause buttons.

    Returns the Discord message_id (as str) so the caller can later edit it
    via update_rate_limit_countdown(). None on failure / no Discord config.
    """
    if not _is_configured() or _channel is None:
        return None

    mention = f"<@{DISCORD_USER_ID}>" if DISCORD_USER_ID else None

    embed = discord.Embed(
        title="\u23f1 Rate Limited \u2014 Auto-retrying",
        description=(
            f"**Session:** {session_name or '(unnamed)'}\n"
            f"**Doc:** {doc_label or 'n/a'} \u00b7 **Turn:** {turn}\n\n"
            f"The build will auto-retry in **{_format_cooldown(cooldown_seconds)}**. "
            f"No action needed unless it fails 3 times."
        ),
        color=0xE8A86B,  # orange — same hue family as the dashboard banner
    )
    embed.set_footer(text="Helper Program \u2022 Anthropic 429/529 backoff exhausted")

    view = RateLimitView(session_id)

    try:
        msg = await _channel.send(content=mention, embed=embed, view=view)
        logger.info(
            "Rate-limit Discord ping sent for session %s, message_id=%s",
            session_id, msg.id,
        )
        return str(msg.id)
    except Exception as e:
        logger.error("Failed to send rate-limit ping for session %s: %s", session_id, e)
        return None


async def update_rate_limit_countdown(
    message_id: str,
    session_name: str,
    doc_label: str,
    turn: int,
    seconds_remaining: int,
) -> bool:
    """Edit a previously-sent rate-limit ping to update the countdown.

    Uses the channel.fetch_message + edit pattern (not raw PATCH /channels/.../
    messages/{id}); discord.py's HTTP layer issues the PATCH for us and keeps
    the View attached.
    """
    if not _is_configured() or _channel is None or not message_id:
        return False
    try:
        msg = await _channel.fetch_message(int(message_id))
    except Exception as e:
        logger.warning(
            "Could not fetch rate-limit ping %s for edit: %s", message_id, e
        )
        return False

    if seconds_remaining <= 0:
        title = "\U0001f504 Rate Limited \u2014 Retrying now"
        body_tail = "Auto-retry firing now\u2026"
    else:
        title = "\u23f1 Rate Limited \u2014 Auto-retrying"
        body_tail = f"\u23f1 Retrying in **{_format_cooldown(seconds_remaining)}**\u2026"

    embed = discord.Embed(
        title=title,
        description=(
            f"**Session:** {session_name or '(unnamed)'}\n"
            f"**Doc:** {doc_label or 'n/a'} \u00b7 **Turn:** {turn}\n\n"
            f"{body_tail}"
        ),
        color=0xE8A86B,
    )
    embed.set_footer(text="Helper Program \u2022 Anthropic 429/529 backoff exhausted")

    try:
        await msg.edit(embed=embed)
        return True
    except Exception as e:
        logger.warning("Failed to edit rate-limit ping %s: %s", message_id, e)
        return False


async def send_progress_update(
    session_name: str,
    session_id: str,
    turn: int,
    max_turns: int,
    current_actor: str,
    last_action_summary: str,
) -> bool:
    """Post a progress embed to the Discord channel. Never raises."""
    if not _is_configured() or _channel is None:
        return False

    embed = discord.Embed(
        title=f"\U0001f4ca {session_name}",
        color=0x4DE3FF,
    )
    embed.add_field(name="Progress", value=f"Turn {turn} of {max_turns}", inline=True)
    embed.add_field(name="Current actor", value=current_actor, inline=True)
    embed.add_field(name="Last action", value=last_action_summary[:300] or "(empty)", inline=False)

    view = ProgressView(session_id)

    try:
        await _channel.send(embed=embed, view=view)
        logger.info("Progress update sent for session %s at turn %d", session_id, turn)
        return True
    except Exception as e:
        logger.error("Failed to send progress update for session %s: %s", session_id, e)
        return False
