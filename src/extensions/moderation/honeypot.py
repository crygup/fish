from __future__ import annotations

import re
from functools import partial
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from core import Cog, is_operational_guild
from core.handoff import is_legacy_instance
from core.honeypots import (
    HoneypotChannel,
    HoneypotError,
    Warning,
    can_manage,
    get_honeypots,
    save_honeypot,
)
from utils import AuthorLayoutView

if TYPE_CHECKING:
    from extensions.context import GuildContext


class WarningEditor(discord.ui.Modal):
    def __init__(self, panel: HoneypotPanel, plain: bool):
        super().__init__(
            title="Text-only warning" if plain else "Honeypot warning", timeout=300
        )
        self.panel = panel
        self.revision = panel.revision
        self.plain = plain
        warning = panel.warning

        def field(
            label: str, value: str, length: int, multiline: bool = False
        ) -> discord.ui.TextInput:
            item = discord.ui.TextInput(
                default=value[:length],
                required=plain,
                max_length=length,
                style=discord.TextStyle.paragraph
                if multiline
                else discord.TextStyle.short,
            )
            self.add_item(discord.ui.Label(text=label, component=item))
            return item

        self.content = field(
            "Warning text" if plain else "Text above the embed",
            warning.content or (warning.body if plain else ""),
            2000,
            True,
        )
        if not plain:
            self.heading = field("Embed title", warning.title, 256)
            self.body = field("Embed description", warning.body, 4000, True)
            color = f"#{warning.color:06X}" if warning.color is not None else ""
            self.color = field("Embed color (#RRGGBB)", color, 7)
            self.footer = field("Embed footer", warning.footer, 2048)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        panel = self.panel
        if not await panel.interaction_check(interaction):
            return
        if panel.is_finished() or self.revision != panel.revision:
            await interaction.response.send_message(
                "The selection changed. Open the editor again.", ephemeral=True
            )
            return
        try:
            if self.plain:
                warning = Warning(self.content.value.strip(), "", "")
            else:
                color = self.color.value.strip()
                if color and not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
                    raise HoneypotError(
                        "Use a hex color like #FF8800 or leave the color blank."
                    )
                warning = Warning(
                    self.content.value.strip(),
                    self.heading.value.strip(),
                    self.body.value.strip(),
                    int(color.lstrip("#"), 16) if color else None,
                    self.footer.value.strip(),
                )
            warning.payload(panel.ctx.bot)
        except HoneypotError as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return
        panel.warning = warning
        if panel.mode == "manage":
            panel.mode = "edit"
        await panel.refresh(interaction)


class HoneypotPanel(AuthorLayoutView):
    def __init__(
        self,
        ctx: GuildContext,
        rows: dict[int, HoneypotChannel],
        mode: str = "manage",
        source: int | None = None,
        destination: int | None = None,
    ):
        super().__init__(ctx, timeout=300)
        self.guild = ctx.guild
        self.rows = rows
        self.revision = 0
        self.busy = False
        self.page = 0
        self.reset(mode, source, destination)
        self.render()

    def reset(
        self,
        mode: str = "manage",
        source: int | None = None,
        destination: int | None = None,
    ) -> None:
        if source is not None and source not in self.rows:
            raise HoneypotError("That channel isn't a honeypot.")
        if not self.rows and mode in {"move", "remove"}:
            raise HoneypotError("No honeypots are enabled in this server.")
        self.mode = mode if self.rows else "add"
        if not source and self.mode != "add" and len(self.rows) == 1:
            source = next(iter(self.rows))
        self.selected = self.rows.get(source) if source else None
        self.warning = self.selected.warning if self.selected else Warning()
        self.destination = destination
        self.page = list(self.rows).index(source) // 25 if source else 0

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False
        if self.busy:
            await interaction.response.send_message(
                "A change is already in progress.", ephemeral=True
            )
            return False
        if (
            interaction.guild_id != self.guild.id
            or not isinstance(interaction.user, discord.Member)
            or not can_manage(interaction.user)
        ):
            await interaction.response.send_message(
                "You need Manage Channels and Ban Members in this server.",
                ephemeral=True,
            )
            return False
        return True

    def render(self, notice: str = "") -> None:
        self.revision += 1
        self.clear_items()
        ui = discord.ui
        style = discord.ButtonStyle
        items: list[discord.ui.Item[Any]] = [ui.TextDisplay("## Honeypots")]
        if notice:
            items.append(ui.TextDisplay(notice))
        items.append(
            ui.TextDisplay(
                "Posting in an enabled channel **immediately bans** the sender. Bots and members with Ban Members or Manage Server are exempt."
            )
        )

        def button(
            key: str, label: str, color: discord.ButtonStyle = style.secondary
        ) -> discord.ui.Button:
            b = ui.Button(label=label, style=color)
            b.callback = partial(self.click, key)
            return b

        if self.mode != "add" and not self.selected:
            ids = list(self.rows)
            items.append(
                ui.TextDisplay(
                    f"**{len(ids)} enabled**\n"
                    + " · ".join(
                        f"<#{i}>" for i in ids[25 * self.page : 25 * self.page + 25]
                    )
                )
            )
            select = ui.Select(
                placeholder="Choose a honeypot",
                options=[
                    discord.SelectOption(
                        label=f"#{getattr(self.guild.get_channel(i), 'name', i)}"[:100],
                        value=str(i),
                        description=str(i),
                    )
                    for i in ids[25 * self.page : 25 * self.page + 25]
                ],
            )
            select.callback = partial(self.select_source, select)
            items.append(ui.ActionRow(select))
            controls = [button("add", "Add channel", style.primary)]
            if self.page:
                controls.append(button("previous", "Previous"))
            if (self.page + 1) * 25 < len(ids):
                controls.append(button("next", "Next"))
            items.append(ui.ActionRow(*controls))
        else:
            if self.selected:
                items.append(
                    ui.TextDisplay(f"**Enabled in** <#{self.selected.channel_id}>")
                )
            if self.mode in {"add", "move"}:
                picker = ui.ChannelSelect(
                    placeholder="Choose a destination",
                    channel_types=[discord.ChannelType.text],
                )
                picker.callback = partial(self.select_destination, picker)
                items.append(ui.ActionRow(picker))
                items.append(
                    ui.ActionRow(
                        button("current", "Use this channel"),
                        button("new", "Create new channel"),
                    )
                )
                if self.destination is not None:
                    target = (
                        f"<#{self.destination}>"
                        if self.destination
                        else "a new #honeypot channel"
                    )
                    items.append(ui.TextDisplay(f"**Destination:** {target}"))

            if self.mode != "remove":
                kind = (
                    ("Text + embed" if self.warning.content else "Embed")
                    if self.warning.embedded
                    else "Text only"
                )
                items.append(ui.TextDisplay(f"**Warning:** {kind}"))
                items.append(
                    ui.ActionRow(
                        button("preview", "Preview"),
                        button("custom", "Edit warning"),
                        button("plain", "Text only"),
                    )
                )
            actions = []
            if self.mode == "manage":
                actions.extend(
                    [
                        button("add", "Add channel", style.primary),
                        button("move", "Move"),
                        button("remove", "Disable", style.danger),
                    ]
                )
            elif self.mode == "remove":
                items.append(
                    ui.TextDisplay(
                        "Disable protection here and remove the warning? The channel will stay."
                    )
                )
                actions.append(button("save", "Confirm disable", style.danger))
            elif self.mode == "edit":
                actions.append(button("save", "Save warning", style.success))
            elif self.destination is not None:
                actions.append(
                    button(
                        "save",
                        "Confirm move" if self.mode == "move" else "Enable honeypot",
                        style.danger,
                    )
                )
            if self.rows and (self.mode != "manage" or len(self.rows) > 1):
                actions.append(
                    button(
                        "back", "All channels" if self.mode == "manage" else "Cancel"
                    )
                )
            if actions:
                items.append(ui.ActionRow(*actions))
        self.add_item(ui.Container(*items, accent_color=self.ctx.bot.embedcolor))

    async def refresh(self, interaction: discord.Interaction, notice: str = "") -> None:
        self.render(notice)
        if interaction.response.is_done():
            await interaction.edit_original_response(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        else:
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )

    async def select_source(
        self, select: discord.ui.Select, interaction: discord.Interaction
    ) -> None:
        self.reset(self.mode, int(select.values[0]), self.destination)
        await self.refresh(interaction)

    async def select_destination(
        self, picker: discord.ui.ChannelSelect, interaction: discord.Interaction
    ) -> None:
        self.destination = picker.values[0].id
        await self.refresh(interaction)

    async def click(self, action: str, interaction: discord.Interaction) -> None:
        if action in {"custom", "plain"}:
            await interaction.response.send_modal(
                WarningEditor(self, action == "plain")
            )
            return
        if action == "preview":
            await interaction.response.send_message(
                **self.warning.payload(self.ctx.bot),
                suppress_embeds=not self.warning.embedded,
                ephemeral=True,
            )
            return
        if action == "save":
            await self.save(interaction)
            return
        if action in {"next", "previous"}:
            self.page += 1 if action == "next" else -1
        elif action == "back":
            self.reset()
        elif action == "add":
            self.reset("add")
        elif action in {"move", "remove"}:
            self.mode = action
        elif action == "new":
            self.destination = 0
        elif action == "current":
            if not isinstance(self.ctx.channel, discord.TextChannel):
                await interaction.response.send_message(
                    "Choose a server text channel.", ephemeral=True
                )
                return
            self.destination = self.ctx.channel.id
        await self.refresh(interaction)

    async def save(self, interaction: discord.Interaction) -> None:
        assert isinstance(interaction.user, discord.Member)
        self.busy = True
        try:
            await interaction.response.defer()
            target = None
            if self.mode != "remove":
                dest = (
                    self.selected.channel_id
                    if self.mode == "edit" and self.selected
                    else self.destination
                )
                if dest is None or self.mode not in {"edit", "move", "add"}:
                    raise HoneypotError("Choose a destination first.")
                if (
                    self.mode == "move"
                    and self.selected
                    and dest == self.selected.channel_id
                ):
                    raise HoneypotError("Choose a different destination.")
                if dest == 0:
                    if not can_manage(self.guild.me):
                        raise HoneypotError("I need Manage Channels and Ban Members.")
                    try:
                        new = await self.guild.create_text_channel(
                            name="honeypot",
                            reason=f"Honeypot requested by {interaction.user}",
                        )
                    except discord.HTTPException:
                        raise HoneypotError(
                            "I couldn't create a text channel here."
                        ) from None
                    self.destination = new.id
                    target = new
                else:
                    target = self.guild.get_channel(dest)
                if not isinstance(target, discord.TextChannel):
                    raise HoneypotError("Choose an existing text channel.")
            notice = await save_honeypot(
                self.ctx.bot, interaction.user, self.selected, target, self.warning
            )
            self.rows = await get_honeypots(self.ctx.bot, self.guild.id)
            self.reset(source=target.id if target and target.id in self.rows else None)
            await self.refresh(interaction, notice)
        except HoneypotError as error:
            await interaction.followup.send(str(error), ephemeral=True)
        finally:
            self.busy = False


async def honeypot_panel(
    ctx: GuildContext,
    action: str = "manage",
    channel: discord.TextChannel | None = None,
    destination: discord.TextChannel | None = None,
) -> HoneypotPanel:
    if not can_manage(ctx.author):
        raise commands.MissingPermissions(["manage_channels", "ban_members"])
    mode = {
        "setup": "add",
        "edit": "manage",
        "list": "manage",
        "delete": "remove",
        "disable": "remove",
    }.get(action, action)
    if mode not in {"manage", "add", "move", "remove"}:
        raise commands.BadArgument("Choose setup, list, edit, move, or disable.")
    if mode == "add":
        if channel and destination:
            raise commands.BadArgument("Choose only one channel to add.")
        channel, destination = None, channel or destination
    elif destination and mode != "move":
        raise commands.BadArgument(
            "Destination is only used when adding or moving a honeypot."
        )
    rows = await get_honeypots(ctx.bot, ctx.guild.id)
    try:
        return HoneypotPanel(
            ctx,
            rows,
            mode,
            channel.id if channel else None,
            destination.id if destination else None,
        )
    except HoneypotError as error:
        raise commands.BadArgument(str(error)) from error


async def show_honeypots(
    ctx: GuildContext,
    action: str = "manage",
    channel: discord.TextChannel | None = None,
    destination: discord.TextChannel | None = None,
) -> None:
    view = await honeypot_panel(ctx, action, channel, destination)
    view.message = await ctx.send(
        view=view,
        allowed_mentions=discord.AllowedMentions.none(),
        ephemeral=ctx.interaction is not None,
    )


class Honeypot(Cog):
    """Manage channels that automatically ban spam accounts."""

    @commands.group(
        name="honeypot", aliases=("honey-pot",), invoke_without_command=True
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_channels=True, ban_members=True)
    async def honeypot(self, ctx: GuildContext) -> None:
        """Manage honeypots and preview their warnings."""
        await show_honeypots(ctx)

    @honeypot.command(name="list")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_channels=True, ban_members=True)
    async def honeypot_list(self, ctx: GuildContext) -> None:
        """List the server's honeypot channels."""
        await show_honeypots(ctx)

    @honeypot.command(name="add", aliases=("setup", "create"))
    @commands.guild_only()
    @commands.has_guild_permissions(manage_channels=True, ban_members=True)
    async def honeypot_add(
        self, ctx: GuildContext, channel: discord.TextChannel | None = None
    ) -> None:
        """Set up a new honeypot without replacing any others."""
        await show_honeypots(ctx, "add", channel)

    @honeypot.command(name="edit", aliases=("warning", "message"))
    @commands.guild_only()
    @commands.has_guild_permissions(manage_channels=True, ban_members=True)
    async def honeypot_edit(
        self, ctx: GuildContext, channel: discord.TextChannel | None = None
    ) -> None:
        """Change a honeypot's text, embed, or both."""
        await show_honeypots(ctx, "edit", channel)

    @honeypot.command(name="move")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_channels=True, ban_members=True)
    async def honeypot_move(
        self,
        ctx: GuildContext,
        channel: discord.TextChannel | None = None,
        destination: discord.TextChannel | None = None,
    ) -> None:
        """Move a honeypot and its warning to another channel."""
        await show_honeypots(ctx, "move", channel, destination)

    @honeypot.command(name="remove", aliases=("delete", "disable"))
    @commands.guild_only()
    @commands.has_guild_permissions(manage_channels=True, ban_members=True)
    async def honeypot_remove(
        self, ctx: GuildContext, channel: discord.TextChannel | None = None
    ) -> None:
        """Disable one honeypot without deleting the channel."""
        await show_honeypots(ctx, "remove", channel)

    @commands.Cog.listener("on_guild_channel_delete")
    async def honeypot_channel_deleted(self, channel: discord.abc.GuildChannel) -> None:
        if is_legacy_instance(
            self.bot
        ) or channel.id not in self.bot.cached_honeypots.get(channel.guild.id, ()):
            return
        await self.bot.pool.execute(
            "DELETE FROM honeypot_channels WHERE guild_id=$1 AND channel_id=$2",
            channel.guild.id,
            channel.id,
        )
        self.bot.cached_honeypots.get(channel.guild.id, set()).discard(channel.id)

    @commands.Cog.listener("on_message")
    async def honeypot_on_message(self, message: discord.Message) -> None:
        if (
            is_legacy_instance(self.bot)
            or not message.guild
            or is_operational_guild(message)
            or message.author.bot
        ):
            return
        if message.channel.id not in self.bot.cached_honeypots.get(
            message.guild.id, ()
        ):
            return
        if not isinstance(message.author, discord.Member):
            return
        permissions = message.author.guild_permissions
        if permissions.ban_members or permissions.manage_guild:
            return
        # A stale cache after a removal or server-data deletion must never ban.
        if not await self.bot.pool.fetchval(
            "SELECT 1 FROM honeypot_channels WHERE guild_id=$1 AND channel_id=$2",
            message.guild.id,
            message.channel.id,
        ):
            return
        try:
            await message.guild.ban(
                message.author,
                reason="Honeypot ban.",
                delete_message_seconds=604800,
            )
        except discord.HTTPException:
            pass
