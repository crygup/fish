"""Consensual one-to-one Pet Points relationships in the Fun cog."""

from __future__ import annotations

import re
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

import asyncpg
import discord
import emoji
from discord.ext import commands

from utils.paginator import LayoutPager
from utils.views import MessageCard

from . import pet_bond, pet_panel

if TYPE_CHECKING:
    from core import Fishie
    from extensions.context import Context


PET_TYPES = {"dog": "🐶", "cat": "🐱", "bunny": "🐰", "fox": "🦊"}
POINT_EMOJIS = {"star": "⭐", "heart": "❤️", "paw": "🐾", "bone": "🦴", "treat": "🍪"}
TAKEN = "One of you already has a pet or an owner."


class CustomChoice(discord.ui.Modal):
    def __init__(self, picker: PetPrompt, label: str):
        super().__init__(title=f"Custom {label}", timeout=90)
        self.picker = picker
        self.entry = discord.ui.TextInput(
            label=label.capitalize(), max_length=32 if label == "pet type" else 64
        )
        self.add_item(self.entry)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.picker.choose(interaction, self.entry.value.strip())


async def _reply(
    ctx: Context, body: str, *, title: str = "Pet Points", footer: str = ""
) -> None:
    await ctx.send(
        view=MessageCard(ctx, title, body, footer=footer),
        allowed_mentions=discord.AllowedMentions.none(),
    )


class PetPrompt(MessageCard):
    """Wait for one authorized choice. The command replaces this card in place."""

    def __init__(
        self,
        ctx: Context,
        title: str,
        body: str,
        *,
        recipient: discord.User | None = None,
    ):
        super().__init__(ctx, title, body, timeout=120)
        self.ctx = ctx
        self.recipient = recipient
        self.value: str | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if (
            not self.is_finished()
            and interaction.user.id == (self.recipient or self.ctx.author).id
        ):
            return True
        message = (
            "This choice is no longer available."
            if self.is_finished()
            else "Only the invited user can respond."
            if self.recipient
            else "Only the person who ran this command can choose."
        )
        await interaction.response.send_message(
            view=MessageCard(self.ctx, "Pet Points", message),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return False

    async def choose(self, interaction: discord.Interaction, value: str) -> None:
        # A custom modal can arrive after the picker has expired or been answered.
        if not await self.interaction_check(interaction):
            return
        self.value = value
        self.stop()
        await interaction.response.defer()

    async def _show(self, row: discord.ui.ActionRow) -> str | None:
        self.container.add_item(row)
        mentions = discord.AllowedMentions.none()
        if self.recipient:
            mentions.users = [self.recipient]
        await self.ctx.send(view=self, allowed_mentions=mentions)
        if await self.wait():
            await _reply(self.ctx, "This request expired. Nothing changed.")
            return None
        return self.value

    async def pick(self, label: str, presets: dict[str, str]) -> str | None:
        menu = discord.ui.Select(
            placeholder=f"Choose a {label}",
            options=[
                discord.SelectOption(label=name.title(), value=name, emoji=icon)
                for name, icon in presets.items()
            ]
            + [discord.SelectOption(label="Custom", value="custom")],
        )

        async def select(interaction: discord.Interaction) -> None:
            value = menu.values[0]
            if value == "custom":
                await interaction.response.send_modal(CustomChoice(self, label))
            else:
                await self.choose(interaction, value)

        menu.callback = select
        return await self._show(discord.ui.ActionRow(menu))

    async def confirm(self, *, ending: bool = False) -> bool:
        yes = discord.ui.Button(
            label="End pairing" if ending else "Yes",
            style=discord.ButtonStyle.danger if ending else discord.ButtonStyle.success,
        )
        no = discord.ui.Button(
            label="Cancel" if ending else "No",
            style=discord.ButtonStyle.secondary
            if ending
            else discord.ButtonStyle.danger,
        )

        async def accept(interaction: discord.Interaction) -> None:
            await self.choose(interaction, "yes")

        async def decline(interaction: discord.Interaction) -> None:
            await self.choose(interaction, "no")

        yes.callback = accept
        no.callback = decline
        result = await self._show(discord.ui.ActionRow(yes, no))
        if result == "no":
            await _reply(
                self.ctx,
                "Your pairing hasn't changed." if ending else "Invitation declined.",
            )
        return result == "yes"


def _pet_type(value: str) -> str:
    value = " ".join(value.split())
    if value.casefold() in PET_TYPES:
        return value.title()
    if value.casefold().startswith("custom "):
        value = value[7:]
    if value.casefold() == "custom" or not re.fullmatch(r"[\w][\w '’-]{0,31}", value):
        raise commands.BadArgument(
            "Give your custom pet type a name of 1–32 characters, like `red panda`."
        )
    return value


def _point_emoji(ctx: Context, value: str) -> str:
    preset = POINT_EMOJIS.get(value.casefold())
    if preset:
        return preset
    if len(value) <= 64 and emoji.is_emoji(value):
        return value
    match = re.fullmatch(r"<a?:[a-zA-Z0-9_~]+:(\d{15,20})>", value)
    if match:
        custom = ctx.bot.get_emoji(int(match[1]))
        if custom and custom.is_usable():
            return str(custom)
    raise commands.BadArgument(
        "Choose one emoji, or send a custom Discord emoji Fishie can use."
    )


def _pet_command(ctx: Context, subcommand: str) -> str:
    if ctx.interaction is not None:
        return f"/pet-points {subcommand}"
    return f"{ctx.clean_prefix}pet {subcommand}"


async def _pair(ctx: Context) -> asyncpg.Record:
    pair = await ctx.bot.pool.fetchrow(
        """SELECT p.*, requester_id AS owner_id, recipient_id AS pet_id,
                  (SELECT COALESCE(sum(delta),0) FROM social_pet_points WHERE pair_id=p.id) AS points
           FROM social_pets p
           WHERE ended_at IS NULL AND members @> $1::bigint""",
        ctx.author.id,
    )
    if pair is None:
        raise commands.BadArgument(
            f"You don't have a pet or an owner. Use `{_pet_command(ctx, 'ask')}` to invite someone."
        )
    return pair


class PetHistory:
    """Load one page at a time, keeping new awards out of an open paginator."""

    def __init__(
        self, ctx: Context, pair: asyncpg.Record, count: int, latest: datetime
    ):
        self.ctx = ctx
        self.pair = pair
        self.latest = latest
        self.pages = (count + 4) // 5
        self.entries: list[str] = []

    def get_max_pages(self) -> int:
        return self.pages

    async def prepare_page(self, page: int) -> bool:
        rows = await self.ctx.bot.pool.fetch(
            """SELECT delta, reason, created_at FROM social_pet_points
               WHERE pair_id=$1 AND created_at <= $2 AND EXISTS (
                   SELECT FROM social_pets WHERE id=$1 AND ended_at IS NULL
               )
               ORDER BY created_at DESC, message_id DESC LIMIT 5 OFFSET $3""",
            self.pair["id"],
            self.latest,
            page * 5,
        )
        self.entries = []
        for row in rows:
            stamp = discord.utils.format_dt(row["created_at"], "f")
            line = f"**{row['delta']:+,}** {self.pair['emoji']} · {stamp}"
            if row["reason"]:
                line += "\n" + discord.utils.escape_markdown(row["reason"])
            self.entries.append(line)
        return bool(rows)

    def format_page(self, page_number: int) -> list[discord.ui.Item[Any]]:
        return [
            discord.ui.TextDisplay(f"## Pet Points · <@{self.pair['pet_id']}>"),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                "\n\n".join(self.entries) or "No point changes yet."
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                f"-# Page {page_number + 1}/{self.pages} · Owner: <@{self.pair['owner_id']}>"
            ),
        ]


class PetCommands:
    bot: Fishie

    @cast(Any, commands.hybrid_group)(
        name="pet",
        aliases=("petpoints", "pet-points"),
        invoke_without_command=True,
        extras={"notice_title": "Pet Points"},
    )
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def pet(
        self,
        ctx: Context,
        user: discord.User = commands.param(default=None),
        *,
        pet_type: str = "",
    ) -> None:
        """Show your bond and daily activities or invite someone to be your pet."""
        if user is not None:
            await self._invite_pet(ctx, user, pet_type)
        else:
            await self._show_pet(ctx)

    @pet.command(name="points", aliases=("balance",))
    async def pet_points(self, ctx: Context) -> None:
        """Show the current Pet Points balance for your pair."""
        await self._show_pet(ctx)

    async def _show_pet(self, ctx: Context, mode: str = "profile") -> None:
        view = await pet_panel.dashboard(ctx, await _pair(ctx), mode)
        await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())

    @pet.command(name="profile", aliases=("bond",))
    async def pet_profile(self, ctx: Context) -> None:
        """See your shared bond level, Pet Points, streak and activities."""
        await self._show_pet(ctx)

    @pet.command(name="daily")
    async def pet_daily(self, ctx: Context) -> None:
        """See today's activities and when they reset."""
        await self._show_pet(ctx, "daily")

    @pet.command(name="walk")
    async def pet_walk(self, ctx: Context) -> None:
        """Start or finish a walk together for daily Bond XP and Coins."""
        await self._show_pet(ctx, "walk")

    @pet.command(name="feed")
    async def pet_feed(self, ctx: Context) -> None:
        """Choose a free meal for your pet once per day."""
        await self._show_pet(ctx, "feed")

    @pet.command(name="cuddle")
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def pet_cuddle(self, ctx: Context) -> None:
        """Ask your pet or owner for a cuddle."""
        await self._show_pet(ctx, "cuddle")

    @pet.command(name="ask", aliases=("invite", "request"))
    @commands.cooldown(1, 15, commands.BucketType.user)
    @discord.app_commands.describe(
        user="Who should receive the invitation?",
        pet_type="Pick a type, enter a custom name, or leave blank for the menu.",
    )
    async def pet_ask(
        self, ctx: Context, user: discord.User, *, pet_type: str = ""
    ) -> None:
        """Invite a user as a dog, cat, bunny, fox, or custom pet."""
        await self._invite_pet(ctx, user, pet_type)

    @pet_ask.autocomplete("pet_type")
    async def pet_type_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[discord.app_commands.Choice[str]]:
        return [
            discord.app_commands.Choice(name=name.title(), value=name)
            for name in (*PET_TYPES, "custom")
            if current.casefold() in name
        ]

    async def _invite_pet(
        self, ctx: Context, user: discord.User, pet_type: str
    ) -> None:
        if user.id == ctx.author.id or user.bot:
            raise commands.BadArgument("Choose another person, not yourself or a bot.")
        if ctx.guild is None:
            raise commands.BadArgument(
                "Send the invitation in a server channel you can both see."
            )
        if await self.bot.pool.fetchval(
            """SELECT EXISTS(SELECT FROM social_pets
               WHERE ended_at IS NULL AND (members @> $1::bigint OR members @> $2::bigint))""",
            ctx.author.id,
            user.id,
        ):
            raise commands.BadArgument(TAKEN)
        if not pet_type or pet_type.casefold() == "custom":
            choice = await PetPrompt(
                ctx, "Pet Points", f"Choose a pet type for {user.mention}."
            ).pick("pet type", PET_TYPES)
            if choice is None:
                return
            pet_type = choice
        kind = _pet_type(pet_type)
        display = discord.utils.escape_markdown(
            kind.lower() if kind.lower() in PET_TYPES else kind
        )
        invitation = PetPrompt(
            ctx,
            "Pet invitation",
            f"{user.mention}, do you want to be {ctx.author.mention}'s **{display}**?",
            recipient=user,
        )
        if not await invitation.confirm():
            return
        # Two simultaneous upserts can deadlock on the cross-role exclusion
        # constraint. Lock both users in the same order, only after acceptance.
        try:
            async with self.bot.pool.acquire() as conn, conn.transaction():
                for member_id in sorted((ctx.author.id, user.id)):
                    await conn.execute("SELECT pg_advisory_xact_lock($1)", member_id)
                created = await conn.fetchval(
                    """INSERT INTO social_pets(requester_id, recipient_id, pet_type)
                       VALUES ($1, $2, $3)
                       ON CONFLICT (requester_id, recipient_id) DO UPDATE SET
                           ended_at=NULL, created_at=clock_timestamp(), pet_type=EXCLUDED.pet_type
                       WHERE social_pets.ended_at IS NOT NULL
                       RETURNING id""",
                    ctx.author.id,
                    user.id,
                    kind,
                )
        except asyncpg.ExclusionViolationError:
            raise commands.BadArgument(TAKEN) from None
        if created is None:
            raise commands.BadArgument(TAKEN)
        await _reply(
            ctx,
            f"{user.mention}, you're now {ctx.author.mention}'s **{display}**!",
            title="Invitation accepted",
            footer=f"Check your points with `{_pet_command(ctx, 'points')}`.",
        )

    @pet.command(name="hide")
    async def pet_hide(self, ctx: Context) -> None:
        """Hide your pet or owner from both user profiles."""
        await self._set_pet_visibility(ctx, hidden=True)

    @pet.command(name="show", aliases=("unhide",))
    async def pet_show(self, ctx: Context) -> None:
        """Allow the pairing to appear on profiles if both people agree."""
        await self._set_pet_visibility(ctx, hidden=False)

    async def _set_pet_visibility(self, ctx: Context, *, hidden: bool) -> None:
        await self.bot.pool.execute(
            """INSERT INTO social_user_settings (user_id, pet_status_hidden)
               VALUES ($1, $2)
               ON CONFLICT (user_id) DO UPDATE SET
                   pet_status_hidden = EXCLUDED.pet_status_hidden, updated_at = now()""",
            ctx.author.id,
            hidden,
        )
        await _reply(
            ctx,
            "Your pet status is hidden on both profiles."
            if hidden
            else "Your pet status is visible unless the other person has hidden it.",
        )

    @pet.command(name="leave", aliases=("release", "stop"))
    async def pet_leave(self, ctx: Context) -> None:
        """End your pairing and keep your bond, points and history for a reunion."""
        pair = await _pair(ctx)
        other = (
            pair["pet_id"] if ctx.author.id == pair["owner_id"] else pair["owner_id"]
        )
        prompt = PetPrompt(
            ctx,
            "End pairing?",
            f"End your pairing with <@{other}>? Your bond, rewards, points and history will be saved if you pair up again.",
        )
        if not await prompt.confirm(ending=True):
            return
        ended = await self.bot.pool.fetchval(
            """UPDATE social_pets SET ended_at=clock_timestamp(), walk_started_by=NULL,
                      walk_started_at=NULL, walk_route=NULL, walk_event=NULL
               WHERE id=$1 AND members @> $2::bigint AND created_at=$3
                 AND ended_at IS NULL RETURNING id""",
            pair["id"],
            ctx.author.id,
            pair["created_at"],
        )
        await _reply(
            ctx,
            "Your pairing has ended. Your bond, rewards, points and history are saved."
            if ended
            else "That pairing already ended.",
        )

    @pet.command(name="emoji")
    @discord.app_commands.describe(
        symbol="Choose a preset or enter one emoji. Leave blank for the menu."
    )
    async def pet_emoji(self, ctx: Context, *, symbol: str = "") -> None:
        """Choose a shared point emoji from presets, Unicode or a Discord emoji."""
        pair = await _pair(ctx)
        if not symbol:
            choice = await PetPrompt(
                ctx, "Point emoji", f"Choose a shared emoji. Currently: {pair['emoji']}"
            ).pick("point emoji", POINT_EMOJIS)
            if choice is None:
                return
            symbol = choice
        icon = _point_emoji(ctx, symbol)
        updated = await self.bot.pool.fetchval(
            """UPDATE social_pets SET emoji=$1
               WHERE id=$2 AND members @> $3::bigint AND created_at=$4
                 AND ended_at IS NULL RETURNING id""",
            icon,
            pair["id"],
            ctx.author.id,
            pair["created_at"],
        )
        if not updated:
            raise commands.BadArgument("That pairing has ended.")
        await _reply(ctx, f"Your Pet Points now use {icon}.")

    @pet_emoji.autocomplete("symbol")
    async def pet_emoji_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[discord.app_commands.Choice[str]]:
        return [
            discord.app_commands.Choice(name=f"{icon} {name.title()}", value=name)
            for name, icon in POINT_EMOJIS.items()
            if current.casefold() in name
        ]

    @pet.command(name="award", aliases=("give", "add"))
    @discord.app_commands.describe(
        amount="How many points to award.",
        reason="Optional note for the point history.",
    )
    async def pet_award(self, ctx: Context, amount: int, *, reason: str = "") -> None:
        """Award your pet points, optionally including a reason."""
        await self._change_points(ctx, amount, reason, deduct=False)

    @pet.command(name="deduct", aliases=("take", "subtract"))
    @discord.app_commands.describe(
        amount="How many points to deduct.",
        reason="Optional note for the point history.",
    )
    async def pet_deduct(self, ctx: Context, amount: int, *, reason: str = "") -> None:
        """Deduct points from your pet, optionally including a reason."""
        await self._change_points(ctx, amount, reason, deduct=True)

    async def _change_points(
        self, ctx: Context, amount: int, reason: str, *, deduct: bool
    ) -> None:
        if not 1 <= amount <= 2_147_483_647:
            raise commands.BadArgument(
                "Enter a positive whole number up to 2,147,483,647."
            )
        reason = " ".join(reason.split())
        if len(reason) > 200:
            raise commands.BadArgument("Keep the reason to 200 characters or fewer.")
        delta = -amount if deduct else amount
        async with self.bot.pool.acquire() as conn, conn.transaction():
            pair = await conn.fetchrow(
                """SELECT id, recipient_id, emoji FROM social_pets
                   WHERE ended_at IS NULL AND members @> $1::bigint AND requester_id=$1 FOR UPDATE""",
                ctx.author.id,
            )
            if pair is None:
                raise commands.BadArgument(
                    "Only an owner can award or deduct points from their pet."
                )
            inserted = await conn.fetchval(
                """INSERT INTO social_pet_points(message_id, pair_id, delta, reason)
                   VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING RETURNING message_id""",
                ctx.message.id,
                pair["id"],
                delta,
                reason or None,
            )
            if not inserted:
                raise commands.BadArgument(
                    "That message already changed points. Send a new message to adjust them."
                )
            balance = await conn.fetchval(
                "SELECT sum(delta) FROM social_pet_points WHERE pair_id=$1", pair["id"]
            )
        await _reply(
            ctx,
            f"<@{pair['recipient_id']}> **{delta:+,}** {pair['emoji']} · Balance: **{balance:,}** {pair['emoji']}",
            footer=discord.utils.escape_markdown(reason),
        )

    @pet.command(name="history", aliases=("log", "logs"))
    async def pet_history(self, ctx: Context) -> None:
        """Show your pair's point changes, dates and optional reasons."""
        pair = await _pair(ctx)
        stats = await self.bot.pool.fetchrow(
            "SELECT count(*) AS total, max(created_at) AS latest FROM social_pet_points WHERE pair_id=$1",
            pair["id"],
        )
        if not stats or not stats["total"]:
            await _reply(ctx, "No point changes yet.", title="Pet Points history")
            return
        history = PetHistory(ctx, pair, stats["total"], stats["latest"])
        await LayoutPager(history, ctx=ctx, controls_inside=True).start()

    @pet.command(name="rewards")
    async def pet_rewards(self, ctx: Context) -> None:
        """Browse custom rewards and request one with your Pet Points."""
        await self._show_pet(ctx, "rewards")

    @pet.group(name="reward", invoke_without_command=True)
    async def pet_reward(self, ctx: Context) -> None:
        """Manage the rewards your pet can request."""
        await self._show_pet(ctx, "rewards")

    @pet_reward.command(name="add")
    @discord.app_commands.describe(
        cost="Price in Pet Points.",
        name="What your pet can redeem, up to 80 characters.",
    )
    async def pet_reward_add(self, ctx: Context, cost: int, *, name: str) -> None:
        """Create a reward for your pet."""
        result = await pet_bond.change_reward(
            self.bot, await _pair(ctx), ctx.author.id, name, cost
        )
        await _reply(ctx, result, title="Pet rewards")

    @pet_reward.command(name="remove", aliases=("delete",))
    @discord.app_commands.describe(reward="Name or ID of a reward to remove.")
    async def pet_reward_remove(self, ctx: Context, *, reward: str) -> None:
        """Remove a reward without affecting past redemptions."""
        result = await pet_bond.change_reward(
            self.bot, await _pair(ctx), ctx.author.id, reward, None
        )
        await _reply(ctx, result, title="Pet rewards")

    @pet.command(name="redeem")
    @commands.cooldown(1, 15, commands.BucketType.user)
    @discord.app_commands.describe(
        reward="Reward name or ID. Omit to browse your rewards."
    )
    async def pet_redeem(self, ctx: Context, *, reward: str = "") -> None:
        """Ask your owner to approve a reward and spend your Pet Points."""
        view = await pet_panel.rewards(ctx, await _pair(ctx), reward)
        await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())

    @pet_redeem.autocomplete("reward")
    @pet_reward_remove.autocomplete("reward")
    async def pet_reward_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[discord.app_commands.Choice[str]]:
        pair_id = await self.bot.pool.fetchval(
            "SELECT id FROM social_pets WHERE ended_at IS NULL AND members @> $1::bigint",
            interaction.user.id,
        )
        if pair_id is None:
            return []
        rows = await pet_bond.rewards(self.bot, pair_id)
        return [
            discord.app_commands.Choice(
                name=f"#{r['id']} · {r['cost']:,} · {r['name']}"[:100],
                value=str(r["id"]),
            )
            for r in rows
            if current.casefold() in f"#{r['id']} {r['name']}".casefold()
        ]
