"""Pet dashboard and short-lived controls. A walk itself lives in PostgreSQL."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TYPE_CHECKING

import asyncpg
import discord
from discord.ext import commands

from core.currency import next_claim_reset
from utils.views import MessageCard

from . import pet_bond as bond

if TYPE_CHECKING:
    from extensions.context import Context

Choice = Callable[[str], Awaitable[MessageCard]]


class Panel(MessageCard):
    def __init__(
        self,
        ctx: Context,
        title: str,
        body: str,
        *,
        target: int | None = None,
        footer: str = "",
    ):
        super().__init__(ctx, title, body, footer=footer, timeout=300)
        self.ctx = ctx
        self.target = target or ctx.author.id
        self.lock = asyncio.Lock()
        self.day = discord.utils.utcnow().date()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.target:
            return True
        await interaction.response.send_message(
            view=MessageCard(
                self.ctx, "Pet Points", "This choice is for someone else."
            ),
            ephemeral=True,
        )
        return False

    async def _choose(
        self, interaction: discord.Interaction, callback: Choice, value: str
    ) -> None:
        await interaction.response.defer()
        async with self.lock:
            if self.is_finished():
                return
            try:
                if self.day != discord.utils.utcnow().date():
                    raise commands.BadArgument(
                        "It's a new day. Open your pet profile again."
                    )
                card = await callback(value)
            except commands.BadArgument as error:
                await interaction.followup.send(
                    view=MessageCard(self.ctx, "Pet Points", str(error)),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            self.stop()
            if isinstance(card, Panel):
                self.ctx.bot.service_state.bind_view(card, self.ctx.command)
            await interaction.edit_original_response(
                view=card, allowed_mentions=discord.AllowedMentions.none()
            )

    def buttons(self, options: list[tuple[str, str]], callback: Choice) -> None:
        row = discord.ui.ActionRow()
        for value, label in options:
            button = discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.danger
                if value == "no"
                else discord.ButtonStyle.success
                if value == "yes"
                else discord.ButtonStyle.primary,
            )

            async def click(interaction: discord.Interaction, key: str = value) -> None:
                await self._choose(interaction, callback, key)

            button.callback = click
            row.add_item(button)
        self.container.add_item(row)

    def menu(
        self, placeholder: str, options: list[discord.SelectOption], callback: Choice
    ) -> None:
        select = discord.ui.Select(placeholder=placeholder, options=options)

        async def choose(interaction: discord.Interaction) -> None:
            await self._choose(interaction, callback, select.values[0])

        select.callback = choose
        self.container.add_item(discord.ui.ActionRow(select))


async def dashboard(
    ctx: Context, pair: asyncpg.Record, mode: str = "profile"
) -> MessageCard:
    today = discord.utils.utcnow().date()
    level, title, progress, needed = bond.bond(pair["bond_xp"])
    owner, pet = pair["requester_id"], pair["recipient_id"]
    is_owner = ctx.author.id == owner
    if mode == "walk":
        return walk(ctx, pair)
    if mode == "feed":
        return feed(ctx, pair)
    if mode == "cuddle":
        return cuddle(ctx, pair)
    if mode == "rewards":
        return await rewards(ctx, pair)

    streak = (
        pair["daily_streak"]
        if bond.last_active(pair) >= today - timedelta(days=1)
        else 0
    )
    kind = discord.utils.escape_markdown(pair["pet_type"])
    bar = 10 if level == 100 else progress * 10 // needed
    xp = "Max level" if level == 100 else f"{progress:,}/{needed:,} XP"
    lines = [
        f"**Owner:** <@{owner}> · **Pet:** <@{pet}> ({kind})",
        f"**Pet Points:** {pair['points']:,} {pair['emoji']}",
        f"\n💗 **Bond level {level} · {title}**",
        f"`{'█' * bar}{'░' * (10 - bar)}` {xp}",
        f"🔥 {streak:,}-day streak · 🐾 Walks: {pair['walks']:,}",
        "\n**Today**",
    ]
    for action, (col, amount) in bond.ACTIVITIES.items():
        state = "✅" if pair[col] == today else "▫️"
        text = f"{state} {action.title()} · +{amount} Bond XP"
        if action == "walk" and bond.pending_walk(pair, today):
            text += " · In progress"
        lines.append(text)
    panel = Panel(
        ctx,
        "Daily activities" if mode == "daily" else "Pet profile",
        "\n".join(lines),
        footer=f"Together since {discord.utils.format_dt(pair['created_at'], 'D')} · Resets {discord.utils.format_dt(next_claim_reset('daily'), 'R')}",
    )
    options = [("walk", "Walk")]
    if is_owner and pair["fed_on"] != today:
        options.append(("feed", "Feed"))
    if pair["cuddled_on"] != today:
        options.append(("cuddle", "Cuddle"))
    options.append(("rewards", "Rewards"))

    async def open_panel(action: str) -> MessageCard:
        return await dashboard(ctx, await refresh(ctx, pair), action)

    panel.buttons(options, open_panel)
    return panel


async def refresh(ctx: Context, pair: asyncpg.Record) -> asyncpg.Record:
    current = await ctx.bot.pool.fetchrow(
        """SELECT p.*, (SELECT COALESCE(sum(delta),0) FROM social_pet_points WHERE pair_id=p.id) AS points
           FROM social_pets p WHERE id=$1 AND created_at=$2 AND ended_at IS NULL""",
        pair["id"],
        pair["created_at"],
    )
    if not current:
        raise commands.BadArgument("That pairing has ended.")
    return current


def feed(ctx: Context, pair: asyncpg.Record) -> MessageCard:
    if ctx.author.id != pair["requester_id"]:
        raise commands.BadArgument("Only the owner can feed their pet.")
    if pair["fed_on"] == discord.utils.utcnow().date():
        raise commands.BadArgument("Your pet has already eaten today.")
    panel = Panel(ctx, "Mealtime", f"Pick a free meal for <@{pair['recipient_id']}>.")

    async def serve(meal: str) -> MessageCard:
        result = await bond.complete(ctx.bot, pair, "feed", ctx.author.id, panel.day)
        return MessageCard(
            ctx,
            "Mealtime",
            f"<@{ctx.author.id}> served <@{pair['recipient_id']}> **{meal}**.\n\n{result}",
        )

    panel.buttons(
        [(food, food) for food in ("🍗 Chicken", "🐟 Fish", "🥕 Carrots")], serve
    )
    return panel


def cuddle(ctx: Context, pair: asyncpg.Record) -> MessageCard:
    if ctx.guild is None:
        raise commands.BadArgument("Ask in a server channel you can both see.")
    if pair["cuddled_on"] == discord.utils.utcnow().date():
        raise commands.BadArgument("You've already cuddled today.")
    other = (
        pair["recipient_id"]
        if ctx.author.id == pair["requester_id"]
        else pair["requester_id"]
    )
    panel = Panel(
        ctx,
        "Cuddle?",
        f"<@{other}>, would you like to cuddle with <@{ctx.author.id}>?",
        target=other,
    )

    async def respond(answer: str) -> MessageCard:
        if answer == "no":
            return MessageCard(ctx, "Cuddle", "Maybe another time.")
        result = await bond.complete(ctx.bot, pair, "cuddle", other, panel.day)
        return MessageCard(
            ctx,
            "Cuddle",
            f"<@{other}> and <@{ctx.author.id}> curled up together.\n\n{result}",
        )

    panel.buttons([("yes", "Cuddle"), ("no", "No thanks")], respond)
    return panel


def walk(ctx: Context, pair: asyncpg.Record) -> MessageCard:
    today = discord.utils.utcnow().date()
    if bond.pending_walk(pair, today):
        return encounter(ctx, pair)
    level = bond.bond(pair["bond_xp"])[0]
    options = [
        discord.SelectOption(label=route, value=route, emoji=icon)
        for route, (icon, required, *_) in bond.ROUTES.items()
        if required <= level
    ]
    locked = [
        f"{route} at level {required}"
        for route, (_, required, *_) in bond.ROUTES.items()
        if required > level
    ]
    reward = (
        "Today's rewards are claimed. This walk is just for fun."
        if pair["walked_on"] == today
        else f"💗 +{bond.ACTIVITIES['walk'][1]} Bond XP · 🪙 Up to {bond.WALK_COINS} Coins each"
    )
    panel = Panel(
        ctx,
        "🐾 Time for a walk",
        f"Pick a destination. Your partner can finish the walk before the daily reset.\n\n{reward}",
        footer=" · ".join(locked),
    )

    async def start(route: str) -> MessageCard:
        pending = await bond.start_walk(ctx.bot, pair, ctx.author.id, route)
        return encounter(ctx, pending)

    panel.menu("Choose a destination", options, start)
    return panel


def encounter(ctx: Context, pair: asyncpg.Record) -> MessageCard:
    route = pair["walk_route"]
    icon, _, *events = bond.ROUTES[route]
    found = events[pair["walk_event"]]
    starter = pair["walk_started_by"]
    other = (
        pair["recipient_id"]
        if starter == pair["requester_id"]
        else pair["requester_id"]
    )
    resume = "/pet-points walk" if ctx.interaction else f"{ctx.clean_prefix}pet walk"
    panel = Panel(
        ctx,
        f"{icon} {route} walk",
        f"<@{starter}> spotted **{found}** on your walk. <@{other}>, what should you do?",
        target=other,
        footer=f"Resume with `{resume}` before {discord.utils.format_dt(next_claim_reset('daily'), 't')}.",
    )

    async def finish(choice: str) -> MessageCard:
        result = await bond.complete(ctx.bot, pair, "walk", other, panel.day)
        story = {
            "look": f"You stopped for a closer look at {found} and found a shortcut home.",
            "photo": f"You took a photo together with {found} in the background.",
            "go": "You took the long way home and watched the clouds drift by.",
        }[choice]
        return MessageCard(
            ctx, f"{icon} Walk complete · {route}", f"{story}\n\n{result}"
        )

    panel.buttons(
        [("look", "Investigate"), ("photo", "Take a photo"), ("go", "Keep walking")],
        finish,
    )
    return panel


async def rewards(ctx: Context, pair: asyncpg.Record, query: str = "") -> MessageCard:
    rows = await bond.rewards(ctx.bot, pair["id"])
    is_owner = ctx.author.id == pair["requester_id"]
    emoji = pair["emoji"]
    if query:
        return approval(ctx, pair, bond.find_reward(rows, query))
    if not rows:
        add = (
            "/pet-points reward add"
            if ctx.interaction
            else f"{ctx.clean_prefix}pet reward add"
        )
        return MessageCard(
            ctx,
            "Pet rewards",
            f"No rewards yet. The owner can create one with `{add}`.",
        )
    lines = [f"**Balance:** {pair['points']:,} {emoji}\n"]
    for row in rows:
        # Leave room for all 25 rewards even with a long custom emoji or Markdown.
        name = discord.utils.escape_markdown(row["name"])
        if len(name) > 90:
            name = name[:89].rstrip("\\") + "…"
        lines.append(f"**#{row['id']}** · {name} · **{row['cost']:,}** points")
    panel = Panel(ctx, "Pet rewards", "\n".join(lines))
    if not is_owner:

        async def select(value: str) -> MessageCard:
            reward = bond.find_reward(rows, value)
            confirm = Panel(
                ctx,
                "Redeem reward?",
                f"**{discord.utils.escape_markdown(reward['name'])}** · {reward['cost']:,} {emoji}",
                footer="Your owner will need to approve this request.",
            )

            async def submit(answer: str) -> MessageCard:
                if answer == "no":
                    return await rewards(ctx, await refresh(ctx, pair))
                current = await refresh(ctx, pair)
                return await rewards(ctx, current, value)

            confirm.buttons([("yes", "Redeem"), ("no", "Back")], submit)
            return confirm

        panel.menu(
            "Choose a reward",
            [
                discord.SelectOption(
                    label=row["name"],
                    description=f"{row['cost']:,} points",
                    value=str(row["id"]),
                )
                for row in rows
            ],
            select,
        )
    return panel


def approval(ctx: Context, pair: asyncpg.Record, reward: asyncpg.Record) -> MessageCard:
    if ctx.author.id != pair["recipient_id"]:
        raise commands.BadArgument("Only the pet can request a reward.")
    if ctx.guild is None:
        raise commands.BadArgument(
            "Request the reward in a server channel you can both see."
        )
    cost = reward["cost"]
    if cost > pair["points"]:
        raise commands.BadArgument(
            f"You need {cost - pair['points']:,} more {pair['emoji']} for this reward."
        )
    owner = pair["requester_id"]
    name = discord.utils.escape_markdown(reward["name"])
    panel = Panel(
        ctx,
        "Reward request",
        f"<@{owner}>, approve <@{ctx.author.id}>'s request for **{name}**?\n\n"
        f"**{cost:,}** {pair['emoji']} · Balance after approval: **{pair['points'] - cost:,}** {pair['emoji']}",
        target=owner,
        footer="Approve within 5 minutes. No points are spent if this expires.",
    )

    async def decide(answer: str) -> MessageCard:
        if answer == "no":
            return MessageCard(
                ctx, "Reward declined", f"**{name}** · No points were spent."
            )
        result = await bond.redeem(ctx.bot, pair, reward, owner, ctx.message.id)
        return MessageCard(ctx, "Reward approved", result)

    panel.buttons([("yes", "Approve"), ("no", "Decline")], decide)
    return panel
