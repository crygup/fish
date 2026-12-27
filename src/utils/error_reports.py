"""Formatting and delivery of redacted Discord error reports."""

from __future__ import annotations

import re
import traceback
from collections.abc import Callable
from io import BytesIO
from typing import TYPE_CHECKING, Any

import discord

if TYPE_CHECKING:
    from core import Fishie


# Leave space for the heading, author and invocation within the component limit.
ERROR_COMPONENT_CHUNK = 2_200
ERROR_INVOCATION_LIMIT = 700
_ERROR_URL_QUERY_RE = re.compile(r"(?i)(https?://[^\s<>\"']+)\?[^\s<>\"']*")
_ERROR_WEBHOOK_RE = re.compile(
    r"(?i)(https?://(?:[\w-]+\.)?discord(?:app)?\.com/api/"
    r"(?:v\d+/)?webhooks/\d+/)[^\s/<>\"'?#]+"
)
_ERROR_AUTH_RE = re.compile(
    r"(?i)(\b(?:authorization|x-api-key|api[_-]?key|(?:access[_-]?|refresh[_-]?)?token|"
    r"(?:client[_-]?)?secret|password)[\"']?\s*[:=,]\s*)"
    r"(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|"
    r"(?:bearer\s+|bot\s+|basic\s+)?[^\s,;<>\"'}\)]+)"
)


def _error_code_block(value: str) -> str:
    return f"```text\n{value.replace('```', '`\u200b``')}\n```"


def redact_error_text(value: object, redact: Callable[[str], str]) -> str:
    """Remove configured secrets and common bearer data from diagnostics."""
    text = redact(str(value))
    text = _ERROR_WEBHOOK_RE.sub(r"\1[REDACTED]", text)
    text = _ERROR_URL_QUERY_RE.sub(r"\1?[REDACTED]", text)
    return _ERROR_AUTH_RE.sub(r"\1[REDACTED]", text)


def _error_inline(value: object, redact: Callable[[str], str]) -> str:
    text = redact_error_text(value, redact)
    text = discord.utils.escape_markdown(text)
    text = discord.utils.escape_mentions(text)
    return text


def _error_user_name(user: object | None) -> str | None:
    if user is None:
        return None
    return str(
        getattr(user, "display_name", None)
        or getattr(user, "global_name", None)
        or getattr(user, "name", None)
        or user
    )


def _interaction_invocation(
    interaction: discord.Interaction | None,
    command_name: str | None = None,
) -> str | None:
    if interaction is None:
        return None
    data = interaction.data
    if not isinstance(data, dict):
        return f"/{command_name}" if command_name else None

    def render_options(options: object) -> str:
        if not isinstance(options, list):
            return ""
        parts: list[str] = []
        for option in options:
            if not isinstance(option, dict) or not option.get("name"):
                continue
            name = str(option["name"])
            nested = render_options(option.get("options"))
            if nested:
                parts.append(f"{name} {nested}")
            elif "value" in option:
                parts.append(f"{name}=[REDACTED]")
            else:
                parts.append(name)
        return " ".join(parts)

    name = command_name or str(data.get("name") or "unknown")
    options = render_options(data.get("options"))
    invocation = f"/{name}" + (f" {options}" if options else "")
    custom_id = data.get("custom_id")
    if custom_id:
        invocation += " [component]"
    return invocation


def _source(
    context: Any,
    interaction: discord.Interaction | None,
    event: str | None,
    command: str | None,
) -> str:
    if event:
        return f"Event: {event}"
    if interaction is not None:
        name = "Component interaction" if context is not None else "Interaction"
    elif context is not None:
        name = "Text command"
    else:
        return "Background task"
    return f"{name} ({command})" if command else name


def _error_invocation_details(
    *,
    context: Any | None = None,
    interaction: discord.Interaction | None = None,
    event: str | None = None,
    event_args: tuple[Any, ...] = (),
) -> tuple[str, str | None, str | None, str | None, str | None]:
    """Return source, author, subject, ID, and invocation text for an error."""
    interaction = interaction or getattr(context, "interaction", None)
    command = getattr(getattr(context, "command", None), "qualified_name", None)
    message = getattr(context, "message", None)
    author = getattr(context, "author", None)
    subject: object | None = None
    invocation: str | None = None

    if message is not None:
        invocation = str(command or "Text command")
    if interaction is not None:
        author = author or getattr(interaction, "user", None)
        invocation = invocation or _interaction_invocation(interaction, command)

    source = _source(context, interaction, event, command)
    for argument in event_args:
        if isinstance(argument, discord.Message):
            author = author or argument.author
            continue
        if isinstance(argument, discord.Interaction):
            author = author or argument.user
            if invocation is None:
                invocation = _interaction_invocation(argument)
            continue
        if isinstance(argument, (discord.Member, discord.User)):
            subject = subject or argument

    author_name = _error_user_name(author)
    subject_name = _error_user_name(subject)
    author_id = str(getattr(author, "id", "")) if author is not None else None
    return source, author_name, subject_name, author_id, invocation


async def send_report(
    bot: Fishie,
    error: BaseException,
    *,
    context: Any | None = None,
    interaction: discord.Interaction | None = None,
    event: str | None = None,
    event_args: tuple[Any, ...] = (),
) -> None:
    excinfo = "".join(
        traceback.format_exception(type(error), error, error.__traceback__, chain=True)
    )

    excinfo = redact_error_text(excinfo, bot.redact)
    source, author_name, subject_name, author_id, invocation = (
        _error_invocation_details(
            context=context,
            interaction=interaction,
            event=event,
            event_args=event_args,
        )
    )
    source = _error_inline(source, bot.redact)
    author_text = (
        f"{_error_inline(author_name, bot.redact)} (`{author_id}`)"
        if author_name and author_id
        else "Unavailable"
    )
    subject_text = _error_inline(subject_name, bot.redact) if subject_name else None
    invocation = discord.utils.escape_mentions(
        redact_error_text(invocation or "Unavailable", bot.redact)
    )
    if len(invocation) > ERROR_INVOCATION_LIMIT:
        invocation = invocation[: ERROR_INVOCATION_LIMIT - 1].rstrip() + "…"

    # Keep the subprocess/FFmpeg cause visible at the end of long tracebacks.
    tail = excinfo[-ERROR_COMPONENT_CHUNK:]
    include_traceback_file = len(excinfo) > ERROR_COMPONENT_CHUNK
    children: list[discord.ui.Item] = [
        discord.ui.TextDisplay("## Fishie error report"),
        discord.ui.TextDisplay(
            "\n".join(
                [
                    f"**Source:** {source}",
                    f"**Author:** {author_text}",
                    *([f"**Subject:** {subject_text}"] if subject_text else []),
                ]
            )
        ),
        discord.ui.Separator(),
        discord.ui.TextDisplay(f"### Invocation\n{_error_code_block(invocation)}"),
        discord.ui.Separator(),
    ]
    children.append(
        discord.ui.TextDisplay("### Full error\n" + _error_code_block(tail))
    )
    if include_traceback_file:
        children.append(
            discord.ui.TextDisplay(
                "-# The complete traceback is attached as `large.txt`."
            )
        )

    view = discord.ui.LayoutView(timeout=None)
    view.add_item(
        discord.ui.Container(*children, accent_color=discord.Color.red().value)
    )

    webhook = bot.error_logs
    if webhook is None:
        bot.logger.error("Error webhook is not initialized; cannot send report")
        return

    mentions = discord.AllowedMentions.none()
    try:
        try:
            await webhook.send(view=view, allowed_mentions=mentions)
        except discord.HTTPException:
            bot.logger.exception("Failed to send component error report")
            fallback = (
                "Fishie error report (plain fallback)\n"
                f"Source: {source}\nAuthor: {author_text}\nInvocation: {invocation}"
            )
            await webhook.send(content=fallback[:1900], allowed_mentions=mentions)
            include_traceback_file = True
        if include_traceback_file:
            await webhook.send(
                content="Full Fishie traceback attached as `large.txt`.",
                file=discord.File(BytesIO(excinfo.encode()), "large.txt"),
                allowed_mentions=mentions,
            )
    except Exception:
        bot.logger.exception("Failed to deliver error report")
