from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Annotated, Literal

import discord
from discord import app_commands
from discord.ext import commands
from discord.utils import escape_markdown, format_dt

from core import Cog
from services.giveaway_service import GiveawayService
from utils.formats import plural
from utils.time import ShortTime, UserFriendlyTime
from utils.views import AuthorView

from .editor import Draft, DraftModal, SettingsModal, notice
from .views import GiveawayButton, duration, giveaway_embed, link, personal_status

if TYPE_CHECKING:
    from core import Fishie
    from extensions.context import GuildContext


TARGET = "Giveaway ID, post ID, or Discord message link"
SILENT = discord.AllowedMentions.none()


class GiveawayTime(commands.Converter[str]):
    """Consume only the reminder phrase, leaving winner count and prize to discord.py."""

    async def convert(self, ctx: GuildContext, argument: str) -> str:
        if ctx.interaction or ShortTime.compiled.fullmatch(argument.lower()):
            return argument
        view = ctx.view
        remaining = view.buffer[view.previous :]
        if not remaining.startswith(argument) or ShortTime.discord_fmt.fullmatch(
            argument
        ):
            return argument  # A quoted duration, or a Discord timestamp.
        parsed = await UserFriendlyTime().convert(ctx, remaining)
        if not remaining.endswith(parsed.arg):
            raise commands.BadArgument("Put the duration before the prize.")
        view.index = len(view.buffer) - len(parsed.arg)
        return parsed.dt.isoformat()


def target(ctx: GuildContext, value: str) -> str:
    if value:
        return value
    if (
        not ctx.interaction
        and ctx.message.reference
        and ctx.message.reference.message_id
    ):
        return str(ctx.message.reference.message_id)
    raise commands.BadArgument(
        "Give a giveaway ID or message link, or reply to its post."
    )


async def checked[T](operation: Awaitable[T]) -> T:
    try:
        return await operation
    except ValueError as exc:
        raise commands.BadArgument(str(exc)) from exc


async def private(
    ctx: GuildContext,
    label: str,
    open_panel: Callable[[discord.Interaction], Awaitable[None]],
) -> None:
    """Prefix commands need a button interaction to open a modal or private response."""
    if ctx.interaction:
        await checked(open_panel(ctx.interaction))
        return
    view = AuthorView(ctx, timeout=180)
    button = discord.ui.Button(label=label, style=discord.ButtonStyle.primary)

    async def open_button(interaction: discord.Interaction) -> None:
        try:
            await open_panel(interaction)
        except ValueError as exc:
            await notice(interaction, str(exc))

    button.callback = open_button
    view.add_item(button)
    view.message = await ctx.send(view=view, allowed_mentions=SILENT)


class Pages(AuthorView):
    """Even prefix listings can include giveaways from private channels."""

    def __init__(
        self, ctx: GuildContext, title: str, lines: list[str], per_page: int = 10
    ):
        super().__init__(ctx, timeout=180)
        self.title = title
        self.pages = [
            "\n".join(lines[i : i + per_page]) for i in range(0, len(lines), per_page)
        ]
        self.page = 0

    def embed(self) -> discord.Embed:
        self.prev.disabled = self.page == 0
        self.next.disabled = self.page == len(self.pages) - 1
        embed = discord.Embed(
            title=self.title,
            description=self.pages[self.page],
            color=self.ctx.embedcolor,
        )
        if len(self.pages) > 1:
            embed.set_footer(text=f"Page {self.page + 1} of {len(self.pages)}")
        return embed

    async def show(self, interaction: discord.Interaction) -> None:
        self.message = await interaction.edit_original_response(
            embed=self.embed(),
            view=self if len(self.pages) > 1 else None,
            allowed_mentions=SILENT,
        )

    @discord.ui.button(label="Previous")
    async def prev(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.page = max(0, self.page - 1)
        await interaction.response.edit_message(
            embed=self.embed(), view=self, allowed_mentions=SILENT
        )

    @discord.ui.button(label="Next")
    async def next(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.page = min(len(self.pages) - 1, self.page + 1)
        await interaction.response.edit_message(
            embed=self.embed(), view=self, allowed_mentions=SILENT
        )


class Giveaways(Cog):
    """Host giveaways and drops, check entries and claim prizes."""

    emoji = discord.PartialEmoji(name="🎉")

    def __init__(self, bot: Fishie):
        self.bot = bot
        self.service = GiveawayService(bot)

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(GiveawayButton)
        await self.service.start()

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(GiveawayButton)
        await self.service.stop()

    async def cog_check(self, ctx: commands.Context) -> bool:
        if not ctx.guild:
            raise commands.NoPrivateMessage()
        return True

    @commands.hybrid_group(name="giveaway", aliases=("gw",))
    @commands.guild_only()
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def giveaway(self, ctx: GuildContext) -> None:
        """Browse, host or manage giveaways in this server.

        For text commands you can reply to a giveaway post instead of typing its ID.
        """
        await self._listing(ctx, active=True)

    async def _listing(self, ctx: GuildContext, *, active: bool) -> None:
        title = "Open giveaways" if active else "Giveaway history"

        async def show(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            rows = await self.service.listing(
                interaction.user, active=active, limit=100
            )
            if not rows:
                await notice(
                    interaction,
                    "No open giveaways." if active else "No past giveaways.",
                )
                return
            lines = []
            for row in rows:
                when = row["status"].title()
                if row["status"] == "active":
                    when = f"Ends {format_dt(row['ends_at'], 'R')}"
                elif row["status"] == "scheduled":
                    when = f"Starts {format_dt(row['starts_at'], 'R')}"
                name = escape_markdown(row["prize"].replace("\n", " ")[:90])
                lines.append(
                    f"[#{row['id']}]({link(row)}) **{name}** · <#{row['channel_id']}>\n"
                    f"{when} · {plural(row['entry_count']):entrant}"
                )
            await Pages(ctx, title, lines, per_page=8).show(interaction)

        await private(ctx, title, show)

    @giveaway.command(name="list")
    async def giveaway_list(self, ctx: GuildContext) -> None:
        """List open giveaways, including scheduled giveaways for hosts."""
        await self._listing(ctx, active=True)

    @giveaway.command(name="history")
    async def history(self, ctx: GuildContext) -> None:
        """Browse past giveaways, including cancelled ones."""
        await self._listing(ctx, active=False)

    @giveaway.command(name="info", aliases=("details",))
    @app_commands.describe(giveaway=TARGET)
    async def info(self, ctx: GuildContext, giveaway: str = "") -> None:
        """Privately check your eligibility, tickets or prize."""
        giveaway = target(ctx, giveaway)

        async def show(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            data = await self.service.info(interaction.user, giveaway)
            text, view = personal_status(data, interaction.user.id)
            await interaction.edit_original_response(
                content=text,
                view=view,
                embed=giveaway_embed(data, ctx.embedcolor),
                allowed_mentions=SILENT,
            )

        await private(ctx, "Giveaway details", show)

    @giveaway.command(name="entries", aliases=("entrants",))
    @app_commands.describe(giveaway=TARGET)
    async def entries(self, ctx: GuildContext, giveaway: str = "") -> None:
        """Privately inspect entrants and their tickets as a host."""
        giveaway = target(ctx, giveaway)

        async def show(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            entries = await self.service.entries(interaction.user, giveaway)
            if not entries:
                await notice(interaction, "No one has entered yet.")
                return
            lines = [
                f"<@{row['user_id']}> · {plural(row['weight']):ticket} · {format_dt(row['entered_at'], 'R')}"
                for row in entries
            ]
            await Pages(ctx, f"Entrants · {len(lines):,}", lines, per_page=20).show(
                interaction
            )

        await private(ctx, "View entrants", show)

    @giveaway.command(name="create")
    @app_commands.describe(
        channel="Where to post (defaults to the configured or current channel)",
        prize="Prize or Steam store URL to prefill",
    )
    async def create(
        self,
        ctx: GuildContext,
        channel: discord.TextChannel | None = None,
        *,
        prize: str = "",
    ) -> None:
        """Build a giveaway, add optional rules and review the post before publishing."""
        if len(prize) > 150:
            raise commands.BadArgument("Use up to 150 characters for the prize.")
        settings = await checked(self.service.settings(ctx.author))
        form = {
            "channel_id": channel.id
            if channel
            else settings.get("channel_id") or ctx.channel.id,
            "duration": "1d",
            "prize": prize,
            "winner_count": 1,
            "config": {},
        }
        await self._draft(ctx, form)

    async def _draft(
        self, ctx: GuildContext, form: dict, existing: dict | None = None
    ) -> None:
        async def open_modal(interaction: discord.Interaction) -> None:
            panel = Draft(ctx, self.service, form, existing)
            await interaction.response.send_modal(DraftModal(panel, "basics"))

        await private(
            ctx, "Edit giveaway" if existing else "Create giveaway", open_modal
        )

    async def _quick(
        self,
        ctx: GuildContext,
        time: str,
        winners: int,
        prize: str,
        *,
        drop: bool = False,
    ) -> None:
        await ctx.defer(ephemeral=True)
        settings = await checked(self.service.settings(ctx.author))
        form = {
            "channel_id": settings.get("channel_id") or ctx.channel.id,
            "duration": time,
            "winner_count": winners,
            "prize": prize,
            "config": {"drop": drop},
        }
        row = await checked(
            self.service.create(ctx.author, form, now=ctx.message.created_at)
        )
        action = {"scheduled": "Queued", "cancelled": "Could not publish"}.get(
            row["status"], "Started"
        )
        await ctx.send(
            f"{action} [giveaway #{row['id']}]({link(row)}) in <#{row['channel_id']}>.",
            ephemeral=True,
            allowed_mentions=SILENT,
        )

    @giveaway.command(name="start")
    @app_commands.describe(
        duration="Time like 2d or tomorrow at 6pm",
        winners="Number of winners (1–20)",
        prize="Prize or Steam store URL",
    )
    async def start(
        self,
        ctx: GuildContext,
        duration: Annotated[str, GiveawayTime],
        winners: int,
        *,
        prize: str,
    ) -> None:
        """Start immediately, e.g. `fish giveaway start 2d 2 Portal 2`.

        Reminder times also work: `fish gw start tomorrow at 6pm 2 Portal 2`.
        """
        await self._quick(ctx, duration, winners, prize)

    @giveaway.command(name="drop")
    @app_commands.describe(
        duration="Time until the drop expires", prize="Prize or Steam store URL"
    )
    async def drop(
        self, ctx: GuildContext, duration: Annotated[str, GiveawayTime], *, prize: str
    ) -> None:
        """First eligible entrant wins, e.g. `fish giveaway drop 10m Portal 2`."""
        await self._quick(ctx, duration, 1, prize, drop=True)

    @giveaway.command(name="edit")
    @app_commands.describe(giveaway=TARGET)
    async def edit(self, ctx: GuildContext, giveaway: str = "") -> None:
        """Preview edits to a scheduled or active giveaway."""
        await checked(self.service.require_host(ctx.author))
        row = await checked(self.service.get(ctx.author, target(ctx, giveaway)))
        if row["status"] not in {"scheduled", "active"}:
            raise commands.BadArgument("This giveaway is closed.")
        if row["status"] == "scheduled" and row["host_id"] != ctx.author.id:
            raise commands.BadArgument(
                "Only the original host can edit a scheduled giveaway."
            )
        form = {
            key: row.get(key)
            for key in (
                "channel_id",
                "prize",
                "winner_count",
                "description",
                "image_url",
                "config",
            )
        }
        form["duration"] = row["ends_at"].isoformat()
        if row["status"] == "scheduled":
            form["start"] = row["starts_at"].isoformat()
            form["duration"] = duration(
                round((row["ends_at"] - row["starts_at"]).total_seconds())
            )
        await self._draft(ctx, form, row)

    async def _manage(
        self, ctx: GuildContext, giveaway: str, action: str, winner: str = "all"
    ) -> None:
        await checked(self.service.require_host(ctx.author))
        row = await checked(self.service.get(ctx.author, target(ctx, giveaway)))
        key = row["id"]
        user_id = None
        if action == "reroll":
            if row["status"] != "ended" or not row["winners"]:
                raise commands.BadArgument("Choose an ended giveaway with winners.")
            if winner.casefold() != "all":
                value = winner.strip("<@!> ")
                if (
                    not value.isdecimal()
                    or len(value) > 20
                    or int(value) not in row["winners"]
                ):
                    raise commands.BadArgument(
                        "Choose a winner by mention or ID, or use all."
                    )
                user_id = int(value)
            selected = f"<@{user_id}>" if user_id else "all eligible winners"
            prompt = f"Reroll {selected} in giveaway #{key}?"
        elif action == "end":
            if row["status"] != "active":
                raise commands.BadArgument("Choose an active giveaway to end.")
            prompt = f"Close entries and draw winners now for giveaway #{key}?"
        else:
            if row["status"] not in {"scheduled", "active"}:
                raise commands.BadArgument("This giveaway is already closed.")
            prompt = f"Cancel giveaway #{key} without drawing winners?"
        if row["config"].get("repeat_seconds") and action != "reroll":
            prompt += (
                " This stops future repeats."
                if action == "cancel"
                else " The next giveaway will still run."
            )
        if not await ctx.prompt(
            prompt,
            confirm_label=action.title(),
            cancel_label="Go back",
            ephemeral=True,
            allowed_mentions=SILENT,
        ):
            return
        member = ctx.guild.get_member(ctx.author.id)
        if not member:
            raise commands.BadArgument("I couldn't verify your server permissions.")
        if action == "reroll":
            updated = await checked(self.service.reroll(member, key, user_id))
            result = "Rerolled"
        elif action == "end":
            updated = await checked(self.service.end(member, key))
            result = "Ended"
        else:
            updated = await checked(self.service.cancel(member, key))
            result = "Cancelled"
        await ctx.send(
            f"{result} [giveaway #{key}]({link(updated)}).",
            ephemeral=True,
            allowed_mentions=SILENT,
        )

    @giveaway.command(name="end")
    @app_commands.describe(giveaway=TARGET)
    async def end(self, ctx: GuildContext, giveaway: str = "") -> None:
        """Close a giveaway early and draw winners."""
        await self._manage(ctx, giveaway, "end")

    @giveaway.command(name="cancel")
    @app_commands.describe(giveaway=TARGET)
    async def cancel(self, ctx: GuildContext, giveaway: str = "") -> None:
        """Cancel an open or scheduled giveaway without drawing winners."""
        await self._manage(ctx, giveaway, "cancel")

    @giveaway.command(name="reroll")
    @app_commands.describe(
        giveaway=TARGET, winner="A winner's mention or ID, or all eligible winners"
    )
    async def reroll(
        self, ctx: GuildContext, giveaway: str = "", winner: str = "all"
    ) -> None:
        """Replace one winner or all eligible winners of an ended giveaway."""
        if giveaway.startswith("<@") and not ctx.interaction and ctx.message.reference:
            giveaway, winner = "", giveaway
        await self._manage(ctx, giveaway, "reroll", winner)

    @info.autocomplete("giveaway")
    @entries.autocomplete("giveaway")
    @edit.autocomplete("giveaway")
    @end.autocomplete("giveaway")
    @cancel.autocomplete("giveaway")
    @reroll.autocomplete("giveaway")
    async def giveaway_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not isinstance(interaction.user, discord.Member) or not interaction.command:
            return []
        action = interaction.command.name
        active = None if action in {"info", "entries"} else action != "reroll"
        try:
            if action != "info":
                await self.service.require_host(interaction.user)
            rows = await self.service.listing(
                interaction.user, active=active, limit=100
            )
        except ValueError:
            return []
        choices = []
        for row in rows:
            if action == "reroll" and (row["status"] != "ended" or not row["winners"]):
                continue
            if row["status"] == "scheduled" and (
                action == "end"
                or action == "edit"
                and row["host_id"] != interaction.user.id
            ):
                continue
            name = f"#{row['id']} · {row['status'].title()} · {row['prize']}"
            if current.casefold() in name.casefold():
                choices.append(
                    app_commands.Choice(name=name[:100], value=str(row["id"]))
                )
        return choices[:25]

    @giveaway.command(name="settings")
    @commands.has_guild_permissions(manage_guild=True)
    async def settings(self, ctx: GuildContext) -> None:
        """Choose the host role, giveaway and log channels, and claim and DM defaults."""

        async def open_modal(interaction: discord.Interaction) -> None:
            values = await self.service.settings(interaction.user)
            await interaction.response.send_modal(SettingsModal(self.service, values))

        await private(ctx, "Giveaway settings", open_modal)

    @giveaway.command(name="templates", aliases=("template",))
    @app_commands.describe(
        action="List, reuse or delete a saved template", name="Template name"
    )
    async def templates(
        self,
        ctx: GuildContext,
        action: Literal["list", "use", "delete"] = "list",
        *,
        name: str = "",
    ) -> None:
        """Manage this server's saved templates. Save one from a new giveaway preview."""
        templates = await checked(self.service.templates(ctx.author))
        if action == "list":
            if not templates:
                await ctx.send(
                    "No templates yet. Choose **Save as template** in a giveaway preview.",
                    ephemeral=True,
                )
                return

            async def show(interaction: discord.Interaction) -> None:
                await interaction.response.defer(ephemeral=True, thinking=True)
                await self.service.require_host(interaction.user)
                lines = [escape_markdown(key) for key in templates]
                await Pages(ctx, "Giveaway templates", lines).show(interaction)

            await private(ctx, "View templates", show)
            return
        if name not in templates:
            raise commands.BadArgument("Choose a name from `fish giveaway templates`.")
        if action == "use":
            await self._draft(ctx, templates[name])
            return
        if await ctx.prompt(
            f"Delete the **{escape_markdown(name)}** template?",
            confirm_label="Delete",
            ephemeral=True,
            allowed_mentions=SILENT,
        ):
            member = ctx.guild.get_member(ctx.author.id)
            if member:
                await checked(self.service.delete_template(member, name))
                await ctx.send("Template deleted.", ephemeral=True)

    @templates.autocomplete("name")
    async def template_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not isinstance(interaction.user, discord.Member):
            return []
        try:
            templates = await self.service.templates(interaction.user)
        except ValueError:
            return []
        return [
            app_commands.Choice(name=name, value=name)
            for name in templates
            if current.casefold() in name.casefold()
        ][:25]


async def setup(bot: Fishie) -> None:
    await bot.add_cog(Giveaways(bot))
