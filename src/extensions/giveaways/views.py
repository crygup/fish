"""The public post and private, restart-safe giveaway controls."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import discord
from discord.utils import format_dt

from services.giveaway_inputs import duration
from utils.formats import plural

if TYPE_CHECKING:
    from core import Fishie
    from extensions.giveaways import Giveaways
    from services.giveaway_service import GiveawayService


def link(data: dict) -> str:
    if data.get("message_id"):
        return "https://discord.com/channels/{guild_id}/{channel_id}/{message_id}".format_map(
            data
        )
    return f"https://crygup.com/dashboard?giveaway={data['id']}"


def requirements(config: dict) -> str:
    lines = []
    if roles := config.get("required_roles"):
        mode = "all of" if config.get("require_all") else "one of"
        lines.append(f"Requires {mode}: " + " ".join(f"<@&{r}>" for r in roles))
    if roles := config.get("excluded_roles"):
        lines.append("Excluded: " + " ".join(f"<@&{r}>" for r in roles))
    if days := config.get("min_account_days"):
        lines.append(f"Account at least {plural(days):day} old")
    if days := config.get("min_member_days"):
        lines.append(f"Server member for at least {plural(days):day}")
    if xp := config.get("min_xp"):
        lines.append(f"At least {xp:,} Fishie XP")
    if config.get("exclude_previous"):
        lines.append("Previous winners cannot enter")
    return "\n".join(lines)


def giveaway_embed(data: dict, color: int) -> discord.Embed:
    config = data["config"]
    status = data["status"]
    label = "First-come drop" if config.get("drop") else "Giveaway"
    embed = discord.Embed(
        title=data["prize"],
        description=data.get("description") or None,
        url=config.get("steam_url") or None,
        color=discord.Color.dark_grey() if status == "cancelled" else color,
    )
    embed.set_author(name=f"{label} · {status.title()}")
    if image := data.get("image_url"):
        embed.set_image(url=image)
    if data.get("id"):
        embed.set_footer(text=f"{label} #{data['id']}")

    def field(name: str, text: str, *, inline: bool = False) -> None:
        if text:
            embed.add_field(name=name, value=text, inline=inline)

    if status == "scheduled":
        field("Starts", format_dt(data["starts_at"], "F"))
    if status in {"scheduled", "active"}:
        ends = data["ends_at"]
        field("Ends", f"{format_dt(ends, 'F')} · {format_dt(ends, 'R')}")
    field("Hosted by", f"<@{data['host_id']}>", inline=True)
    count = f"{data.get('entry_count', 0):,}"
    if maximum := config.get("max_entries"):
        count += f" / {maximum:,}"
    field("Entrants", count, inline=True)
    field("Winners", str(data["winner_count"]), inline=True)

    if winners := data.get("winners"):
        claimed = data.get("claimed", [])
        field(
            "Draw results",
            " · ".join(
                f"<@{winner}>"
                + (" ✓" if config.get("claim_seconds") and winner in claimed else "")
                for winner in winners
            ),
        )
        if (deadline := data.get("claim_until")) and set(winners).difference(claimed):
            field(
                "Claim by", f"{format_dt(deadline, 'F')} · {format_dt(deadline, 'R')}"
            )
    elif status == "ended":
        field("Draw results", "No winners.")

    rewards = []
    if coins := config.get("coins"):
        rewards.append(f"{coins:,} Coins per winner")
    if role := config.get("winner_role_id"):
        period = duration(config.get("role_seconds") or 0)
        rewards.append(f"<@&{role}>" + (f" for {period}" if period else ""))
    if status in {"active", "scheduled"} and (claim := config.get("claim_seconds")):
        rewards.append(f"Claim within {duration(claim)} of winning")
    field("Rewards", "\n".join(rewards))
    if status in {"active", "scheduled"}:
        field("Who can enter", requirements(config))
        if bonus := config.get("bonus_roles"):
            field(
                "Bonus tickets",
                " · ".join(f"<@&{role}> +{n}" for role, n in bonus.items()),
            )
        if config.get("drop"):
            field("How to win", "The first eligible member to enter wins.")
        elif (minimum := config.get("min_entries")) and minimum > 1:
            field("Minimum to draw", f"{minimum:,} entrants")
    if status in {"active", "scheduled"} and (repeat := config.get("repeat_seconds")):
        field("Repeats", f"Every {duration(repeat)}")
    return embed


class GiveawayButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"giveaway:(?P<id>[0-9]+):(?P<action>enter|details|leave|claim)",
):
    """Reconstruct controls from the post, without a view per running giveaway."""

    def __init__(self, giveaway_id: int, action: str):
        self.giveaway_id = giveaway_id
        self.action = action
        super().__init__(
            discord.ui.Button(
                label=action.title(),
                custom_id=f"giveaway:{giveaway_id}:{action}",
                style=discord.ButtonStyle.success
                if action in {"enter", "claim"}
                else discord.ButtonStyle.secondary,
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["id"]), match["action"])

    async def callback(self, interaction: discord.Interaction[Fishie]) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        cog = cast("Giveaways | None", interaction.client.get_cog("Giveaways"))
        member = interaction.user
        view = None
        embed = None
        try:
            if not cog or not isinstance(member, discord.Member):
                raise ValueError("This giveaway is unavailable.")
            service = cog.service
            if self.action == "leave":
                await service.leave(member, self.giveaway_id)
                text = "You left this giveaway."
            elif self.action == "claim":
                await service.claim(member, self.giveaway_id)
                text = "Prize claimed!"
            else:
                if self.action == "enter":
                    await service.enter(member, self.giveaway_id)
                data = await service.info(member, self.giveaway_id)
                text, view = personal_status(data, member.id)
                if self.action == "details":
                    embed = giveaway_embed(data, service.bot.embedcolor)
        except ValueError as exc:
            text = str(exc)
        except Exception as exc:
            text = "I couldn't check your giveaway. Use Details to check your entry."
            await interaction.client.log_error(exc, interaction=interaction)
        await interaction.edit_original_response(
            content=text,
            view=view,
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )


def personal_status(data: dict, user_id: int) -> tuple[str, discord.ui.View | None]:
    if user_id in data.get("winners", []):
        if user_id not in data.get("claimed", []) and data.get("claim_until"):
            view = discord.ui.View(timeout=None)
            view.add_item(GiveawayButton(data["id"], "claim"))
            return f"You won! Claim by {format_dt(data['claim_until'], 'F')}.", view
        return "You won!", None
    if data["status"] != "active":
        return f"This giveaway is {data['status']}.", None
    if data.get("entered"):
        view = discord.ui.View(timeout=None)
        view.add_item(GiveawayButton(data["id"], "leave"))
        text = f"You're entered with {plural(data['entries']):ticket}."
        if reason := data.get("reason"):
            text += f"\n{reason}"
        return text, view
    if reason := data.get("reason"):
        return reason, None
    return f"You're eligible to enter. [Go to giveaway]({link(data)})", None


def card(service: GiveawayService, data: dict) -> dict:
    view = discord.ui.View(timeout=None)
    if data["status"] == "active":
        view.add_item(GiveawayButton(data["id"], "enter"))
    elif data.get("claim_until") and set(data["winners"]).difference(data["claimed"]):
        view.add_item(GiveawayButton(data["id"], "claim"))
    view.add_item(GiveawayButton(data["id"], "details"))
    view.add_item(
        discord.ui.Button(
            label="View on web",
            url=f"https://crygup.com/dashboard?giveaway={data['id']}",
        )
    )
    return {"embed": giveaway_embed(data, service.bot.embedcolor), "view": view}
