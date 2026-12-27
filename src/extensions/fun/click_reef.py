"""Click Reef's Discord controls. All game decisions are made by ReefService."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from secrets import token_hex
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import aiohttp
import discord
from discord import app_commands, ui
from discord.ext import commands

from core import Cog
from services.click_reef import ReefError, ReefService, seasons
from services.click_reef.world import START as EXPLORE_AT

if TYPE_CHECKING:
    from core import Fishie
    from extensions.context import Context


SECTIONS = {
    "home": "My reef",
    "shop": "Shop",
    "research": "Research",
    "explore": "Explore",
    "builds": "Builds",
    "skills": "Skills",
    "mastery": "Mastery",
    "rebirth": "Rebirth",
    "ascension": "Ascension",
    "challenges": "Challenges",
    "daily": "Daily goals",
    "achievements": "Achievements",
    "cosmetics": "Cosmetics",
    "projects": "Server projects",
    "stats": "Stats",
    "leaderboard": "Leaderboard",
    "weekly": "Weekly leaderboard",
}
RANKINGS = {
    "lifetime": "Lifetime clicks",
    "taps": "Manual clicks",
    "best_rate": "Peak clicks per second",
    "rebirths": "Rebirths",
    "ascensions": "Ascensions",
    "fastest": "Fastest rebirth",
}
WEEKLY = {
    "weekly_clicks": "Clicks earned",
    "weekly_taps": "Manual clicks",
    "weekly_discoveries": "New creatures",
    "weekly_expeditions": "Expeditions",
    "weekly_festival": "Festival points",
    "weekly_fastest": "Fastest rebirth",
    "weekly_contributions": "Project contributions",
}
CATALOGS = {"shop", "research", "skills", "mastery", "challenges"}
PAGE_SIZE = 5
MENTIONS = discord.AllowedMentions.none()
Style = discord.ButtonStyle


def _number(value: float) -> str:
    if value >= 1_000_000:
        for n, label in ((15, "Q"), (12, "T"), (9, "B"), (6, "M")):
            if value >= 10**n:
                return f"{value / 10**n:.3f}".rstrip("0").rstrip(".") + label
    return f"{value:,.2f}".rstrip("0").rstrip(".") if value % 1 else f"{int(value):,}"


def _count(value: int, unit: str = "click") -> str:
    return f"{_number(value)} {unit}{'' if value == 1 else 's'}"


def _production(data: dict[str, Any]) -> list[str]:
    rates = []
    if data["power"] > 1 and data.get("challenge") != "idle":
        rates.append(f"{_number(data['power'])}/tap")
    if data["rate"] > 0:
        rates.append(f"{_number(data['rate'])}/sec")
    return rates


def _duration(seconds: float) -> str:
    hours, seconds = divmod(int(seconds), 3600)
    minutes, seconds = divmod(seconds, 60)
    return (
        " ".join(
            f"{v}{u}" for v, u in ((hours, "h"), (minutes, "m"), (seconds, "s")) if v
        )
        or "0s"
    )


def _name(user: discord.User | discord.Member) -> str:
    return discord.utils.escape_markdown(
        discord.utils.escape_mentions(user.display_name)
    )


def _stats(data: dict[str, Any]) -> str:
    lines = [
        f"**{_count(data['balance'])}**",
        f"**This run:** {_number(data['earned'])}",
        f"**Lifetime:** {_number(data['lifetime'])}",
        f"**Manual clicks:** {_number(data['taps'])}",
    ]
    if data["best_rate"]:
        lines.append(f"**Peak production:** {_number(data['best_rate'])}/sec")
    if data["rate"] and data.get("capacity"):
        lines.append(f"**Offline time:** {_duration(data['capacity'])}")
    if data["rebirths"]:
        lines.append(f"**Rebirths:** {_number(data['rebirths'])}")
    if data["ascensions"]:
        lines.append(f"**Ascensions:** {_number(data['ascensions'])}")
    if fastest := data.get("fastest"):
        lines.append(f"**Fastest rebirth:** {_duration(fastest)}")
    if data.get("points"):
        lines.append(f"**Skill points:** {_number(data['points'])}")
    if data.get("effects"):
        lines.append(data["effects"])
    return "\n".join(lines)


async def _check(
    bot: Fishie, actor: discord.User | discord.Member, source: Any, section: str
) -> None:
    """Controls, slash options and text subcommands share the current restrictions."""
    path = "click" if section == "home" else f"click {section}"
    command = bot.get_command(path)
    if not command or not command.enabled or actor.bot:
        raise commands.CheckFailure("This action isn't available.")
    await bot._check_command_disabled(
        cast(
            Any,
            SimpleNamespace(
                author=actor,
                guild=source.guild,
                channel=source.channel,
                command=command,
                interaction=None,
            ),
        )
    )


@dataclass(frozen=True)
class Confirmation:
    action: str
    target: str
    quantity: int
    description: str
    respec: bool = False


class ReefPanel(ui.LayoutView):
    """A player's short-lived view; never use the poster's ID for another player."""

    def __init__(
        self,
        bot: Fishie,
        owner: discord.User | discord.Member,
        guild_id: int | None,
        section: str = "home",
        *,
        private: bool = False,
        target: discord.User | discord.Member | None = None,
    ) -> None:
        super().__init__(timeout=3600)
        self.bot = bot
        self.owner = owner
        self.guild_id = guild_id
        self.private = private
        self.section = section
        self.target = target or owner
        self.privacy_subjects = tuple(
            ("user", uid) for uid in dict.fromkeys((owner.id, self.target.id))
        )
        self.service = ReefService(bot)
        self.lock = asyncio.Lock()
        self.data: dict[str, Any] = {}
        self.ranking: list[dict[str, Any]] = []
        self.metric = "weekly_clicks" if section == "weekly" else "lifetime"
        self.local = False
        self.menu_open = False
        self.submenu = ""
        self.page = 0
        self.quantity = 1
        self.challenge = ""
        self.respec = False
        self.confirm: Confirmation | None = None
        self._tap_queued = False
        self._dirty = False
        self._last_edit = 0.0
        self._refresh_needed = False
        self._controls: dict[tuple[Any, ...], str] = {}
        self._previous: dict[tuple[Any, ...], str] = {}
        self._box = ui.Container()
        self.add_item(self._box)

    @property
    def gated(self) -> bool:
        return not self.private and (
            not self.bot.db_cache.user_game_history_is_public(self.owner.id)
            or not self.data.get("public", True)
        )

    async def load(self) -> None:
        if self.gated:
            self.data = {}
        elif self.section in {"leaderboard", "weekly"}:
            self.ranking = await self.service.leaderboard(
                self.metric, self.owner.id, self.guild_id if self.local else None
            )
            self.data = {}
        elif self.section == "stats" and self.target.id != self.owner.id:
            try:
                self.data = await self.service.stats(self.target.id, self.owner.id)
            except ReefError as exc:
                if not self.data:
                    raise
                # The player may have hidden or deleted their stats since the
                # panel first opened. Remove the old numbers on refresh.
                self.data = {"stats_unavailable": str(exc)}
        else:
            self.data = await self.service.play(
                self.owner.id, self.guild_id, section=self.section
            )

    def _control_id(self, action: str, *details: Any) -> str:
        # Keep the same Discord ID while the action is still on screen. Never
        # reuse an old purchase/confirmation after its price or save changes.
        key = (action, self.section, *details)
        if action in {"tap", "collect"}:
            key = (action,)
        elif action not in {
            "open",
            "menu",
            "page",
            "submenu",
            "refresh",
            "ranking",
            "quantity",
        }:
            key += (self.data.get("revision"), self.confirm)
        custom_id = self._previous.get(key) or token_hex(16)
        self._controls[key] = custom_id
        return custom_id

    def _button(
        self,
        label: str,
        action: str,
        target: str = "",
        quantity: int = 1,
        *,
        style: Style = Style.secondary,
        disabled: bool = False,
    ) -> ui.Button:
        revision = self.data.get("revision")
        custom_id = (
            None if disabled else self._control_id(action, target, quantity, label)
        )
        button = ui.Button(
            label=label, style=style, disabled=disabled, custom_id=custom_id
        )

        async def press(interaction: discord.Interaction) -> None:
            await self._handle(
                interaction, action, target, quantity, revision, custom_id
            )

        button.callback = press
        return button

    def _select(
        self,
        placeholder: str,
        action: str,
        values: dict[str, str],
        selected: str = "",
        descriptions: dict[str, str] | None = None,
    ) -> ui.ActionRow:
        revision = self.data.get("revision")
        custom_id = self._control_id(
            action, placeholder, tuple(values.items()), selected
        )
        menu = ui.Select(
            custom_id=custom_id,
            placeholder=placeholder,
            options=[
                discord.SelectOption(
                    label=label,
                    value=key,
                    default=key == selected,
                    description=descriptions.get(key) if descriptions else None,
                )
                for key, label in values.items()
            ],
        )

        async def choose(interaction: discord.Interaction) -> None:
            if menu.values and menu.values[0] in values:
                await self._handle(
                    interaction,
                    action,
                    menu.values[0],
                    revision=revision,
                    custom_id=custom_id,
                )

        menu.callback = choose
        return ui.ActionRow(menu)

    def _options(
        self, prompt: str, action: str, items: list[dict[str, Any]]
    ) -> ui.ActionRow:
        return self._select(
            prompt,
            action,
            {item["id"]: item["name"] for item in items},
            next((item["id"] for item in items if item.get("status") == "active"), ""),
            {item["id"]: item["description"] for item in items},
        )

    def _encounter(self, box: ui.Container, event: dict[str, Any]) -> None:
        choices = event["choices"]
        if len(choices) > 1:
            box.add_item(
                self._select(f"{event['name']} · Choose a reward", "encounter", choices)
            )
        else:
            target, label = next(iter(choices.items()))
            box.add_item(
                ui.Section(
                    f"**{event['name']}** · {event['detail']}",
                    accessory=self._button(
                        label, "encounter", target, style=Style.success
                    ),
                )
            )

    def _home(self, box: ui.Container, row: ui.ActionRow) -> None:
        d = self.data
        body = f"**{_count(d['balance'])}**"
        for item in d["challenges"]:
            if item["status"] == "active":
                body += f"\n{item['name']}: {item['reason']}"
        if d.get("auto_rebirth"):
            body += f"\nAuto rebirth at {_count(d['auto_rebirth'])}"
        if d["pin"]:
            body += f"\n-# {d['pin']}"
        box.add_item(ui.TextDisplay(body))
        row.add_item(self._button("Shop", "open", "shop"))
        if d["rate"]:
            row.add_item(self._button("Collect", "collect"))
        if d["reward"]:
            row.add_item(
                self._button("Rebirth", "open", "rebirth", style=Style.success)
            )
        row.add_item(self._button("Close" if self.menu_open else "Menu", "menu"))
        if self.menu_open and not d.get("encounter"):
            pages = {
                key: label
                for key, label in SECTIONS.items()
                if key not in {"home", "shop", "weekly"}
                and (self.guild_id or key != "projects")
                and (key != "explore" or d["world"]["unlocked"])
                and (key != "builds" or d["builds"])
                and (key not in {"skills", "mastery"} or d["rebirths"])
                and (key != "ascension" or d["rebirths"] >= 10)
            }
            box.add_item(self._select("Choose a page", "open", pages, ""))

    def _purchase(self, item: dict[str, Any]) -> ui.Button:
        section = self.section
        status = item["status"]
        key = item["id"]
        if status in {"owned", "maxed"}:
            return self._button(
                "Done" if status == "owned" else "Maxed",
                "none",
                disabled=True,
            )
        if section == "challenges":
            if status == "active":
                return self._button("Abandon", "abandon", key, style=Style.danger)
            return self._button("Choose", "choose", key)
        cost = item["cost"]
        if section == "research" and key == "autobuy" and not cost:
            return self._button(
                "Turn off" if status == "active" else "Turn on", "research", key
            )
        quantity = 1
        if section == "shop" and self.data["bulk"]:
            quantity = self.quantity
            if quantity == 10:
                cost = item["ten_cost"]
            if quantity == -1:
                cost = item["max_cost"]
            if not cost:
                label = (
                    "Under 10 left"
                    if quantity == 10
                    else f"Need {_number(item['cost'])}"
                )
                return self._button(label, "none", disabled=True)
        skill = section in {"skills", "mastery"}
        funds = self.data[
            "points" if skill else "pearls" if section == "ascension" else "balance"
        ]
        action = {
            "shop": "buy",
            "skills": "skill",
            "research": "research",
            "mastery": "mastery",
            "ascension": "blessing",
        }[section]
        if item.get("kind") == "Project":
            action = "project"
        verb = "Invest" if skill else "Buy"
        if quantity == -1:
            verb += f" {item['max_qty']}"
        return self._button(
            f"{verb} · {_number(cost)}",
            action,
            key,
            quantity,
            style=Style.primary,
            disabled=cost > funds,
        )

    def _offline_time(self, box: ui.Container, row: ui.ActionRow) -> None:
        d = self.data
        current = _duration(d["capacity"])
        row.add_item(self._button("Shop", "submenu"))
        if d["challenge"] in {"shallow", "perfect"}:
            box.add_item(ui.TextDisplay(f"**{current}** during this challenge"))
        elif upgrade := d["offline_upgrade"]:
            cost = upgrade["cost"]
            box.add_item(
                ui.Section(
                    f"**{current} → {_duration(upgrade['capacity'])}**\n-# Kept after rebirth",
                    accessory=self._button(
                        f"Buy · {_number(cost)}",
                        "buy_offline",
                        str(upgrade["level"]),
                        style=Style.primary,
                        disabled=cost > d["balance"],
                    ),
                )
            )
        else:
            box.add_item(ui.TextDisplay(f"**{current}** · Maxed"))

    def _catalog(self, box: ui.Container, row: ui.ActionRow, footer: list[str]) -> None:
        d, section = self.data, self.section
        items = d[section]
        if section == "shop":
            row.add_item(self._button("Offline time", "submenu", "offline"))
        elif section in {"skills", "mastery"}:
            if not d["rebirths"] or (section == "skills" and d["challenge"] == "iron"):
                message = (
                    f"Rebirth to unlock {section}."
                    if not d["rebirths"]
                    else "Skills are disabled during Iron Reef."
                )
                box.add_item(ui.TextDisplay(message))
                return
            box.add_item(
                ui.TextDisplay(
                    f"{_count(d['points'], 'skill point')} · "
                    + (
                        "Permanent · +5% base per rank"
                        if section == "mastery"
                        else "Bonuses per rank"
                    )
                )
            )
        elif section == "challenges":
            if not d["challenge"]:
                box.add_item(
                    ui.TextDisplay("Choose a challenge for your next rebirth.")
                )
        if not items:
            box.add_item(ui.TextDisplay("No new upgrades yet."))
            return
        # A preview belongs on the last page, never on a page of its own.
        count = len(items)
        if (
            section in {"shop", "research"}
            and items
            and items[-1]["status"] == "locked"
        ):
            count -= 1
        pages = max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
        self.page = min(self.page, pages - 1)
        start = self.page * PAGE_SIZE
        stop = None if self.page == pages - 1 else start + PAGE_SIZE
        for item in items[start:stop]:
            if item["status"] == "locked":
                box.add_item(
                    ui.TextDisplay(f"-# **{item['name']}** · {item['reason']}")
                )
                continue
            suffix = ""
            if section in {"shop", "skills", "mastery"}:
                suffix = f" · Lv. {item['level']}" if item["level"] else ""
                if section == "skills":
                    suffix += f" · {item['kind']}"
            if section == "challenges" and item["status"] != "owned":
                suffix = f" · +{_count(item['points'], 'point')}"
            body = f"**{item['name']}**{suffix}"
            if item.get("description"):
                body += f"\n{item['description']}"
            if item.get("reason") and item["status"] not in {"available", "owned"}:
                body += f"\n-# {item['reason']}"
            box.add_item(ui.Section(body, accessory=self._purchase(item)))
        if pages > 1:
            row.add_item(self._button("Previous", "page", str((self.page - 1) % pages)))
            row.add_item(self._button("Next", "page", str((self.page + 1) % pages)))
            footer.append(f"Page {self.page + 1}/{pages}")
        if section == "shop" and d["bulk"] and not d.get("encounter"):
            box.add_item(
                self._select(
                    "Quantity",
                    "quantity",
                    {"1": "Buy one", "10": "Buy 10", "-1": "Buy max"},
                    str(self.quantity),
                )
            )

    def _slice(self, row: ui.ActionRow, items: list[Any], size: int = 20) -> list[Any]:
        pages = max(1, (len(items) + size - 1) // size)
        self.page = min(self.page, pages - 1)
        if pages > 1:
            row.add_item(self._button("Previous", "page", str((self.page - 1) % pages)))
            row.add_item(self._button("Next", "page", str((self.page + 1) % pages)))
        return items[self.page * size : (self.page + 1) * size]

    def _group_menu(
        self, box: ui.Container, row: ui.ActionRow, groups: dict[str, Any], action: str
    ) -> None:
        if self.submenu in groups:
            group = groups[self.submenu]
            box.add_item(ui.TextDisplay(f"**{group['name']}**\n{group['description']}"))
            if group["options"]:
                items = self._slice(row, group["options"])
                box.add_item(self._options("Choose an option", action, items))
            row.add_item(self._button("Back", "submenu"))
        elif groups:
            titles = {k: g["name"] for k, g in groups.items()}
            box.add_item(
                self._select(
                    "Choose an activity" if action == "explore" else "Choose a build",
                    "submenu",
                    titles,
                    descriptions={k: g["description"][:100] for k, g in groups.items()}
                    if action == "build"
                    else None,
                )
            )

    def _explore(self, box: ui.Container, row: ui.ActionRow) -> None:
        world = self.data["world"]
        if not world["unlocked"]:
            box.add_item(
                ui.TextDisplay(f"Earn {EXPLORE_AT:,} lifetime clicks to explore.")
            )
            return
        if not self.submenu:
            lines = [
                f"**{world['area']}** · {world['area_count']}/{world['area_total']} creatures",
                f"{world['companion']} · {world['bonus']}",
            ]
            for trip in (world["trip"], world["second"]):
                if trip:
                    due = "Ready" if trip["ready"] else f"<t:{trip['ends']}:R>"
                    lines.append(f"{trip['name']} · {trip['area']} · {due}")
            box.add_item(ui.TextDisplay("\n".join(lines)))
        self._group_menu(box, row, world["groups"], "explore")
        if self.submenu in {"", "expeditions"} and (world["trip"] or world["second"]):
            row.add_item(self._button("Refresh", "refresh"))

    def _builds(self, box: ui.Container, row: ui.ActionRow) -> None:
        groups = self.data["builds"]
        if not groups:
            box.add_item(ui.TextDisplay("Upgrade your generators to unlock builds."))
        self._group_menu(box, row, groups, "build")

    def _achievements(
        self, box: ui.Container, row: ui.ActionRow, footer: list[str]
    ) -> None:
        goals = self.data["achievements"]
        groups = dict.fromkeys(g["group"] for g in goals)
        category = self.submenu if self.submenu in groups else "Classics"
        selected = [g for g in goals if g["group"] == category]
        count = sum(g["status"] == "owned" for g in selected)
        box.add_item(
            self._select("Category", "category", {g: g for g in groups}, category)
        )
        for item in self._slice(row, selected, 4):
            rewards = []
            if item["title"]:
                rewards.append(
                    "Title"
                    if item["title"] == item["name"]
                    else f"Title: {item['title']}"
                )
            if item["badge"]:
                rewards.append("Profile badge")
            text = f"**{item['name']}**"
            if rewards:
                text += " · " + " · ".join(rewards)
            text += f"\n-# {item['description']}"
            if item["status"] == "owned":
                box.add_item(ui.TextDisplay(text))
            else:
                pinned = item["pinned"]
                box.add_item(
                    ui.Section(
                        text,
                        accessory=self._button(
                            "Unpin" if pinned else "Pin",
                            "pin",
                            "" if pinned else item["id"],
                        ),
                    )
                )
        footer.append(
            f"{count}/{len(selected)} earned · Page {self.page + 1}/{(len(selected) + 3) // 4}"
        )

    def _cosmetics(self, box: ui.Container, row: ui.ActionRow) -> None:
        d = self.data
        colors = {v["id"]: v["name"] for v in d["cosmetics"] if v["status"] != "locked"}
        box.add_item(
            ui.TextDisplay(f"**{d['title'] or 'No title'}** · {colors[d['equipped']]}")
        )
        if d["titles"]:
            options = self._slice(row, list(d["titles"].items()))
            box.add_item(
                self._select(
                    "Reef title",
                    "title",
                    {"none": "No title", **dict(options)},
                    d["title_id"] or "none",
                )
            )
        if len(colors) > 1:
            box.add_item(self._select("Reef color", "equip", colors, d["equipped"]))
        row.add_item(self._button("Achievements", "open", "achievements"))

    def _ascension(self, box: ui.Container, row: ui.ActionRow) -> None:
        d = self.data
        info = d["ascend"]
        if self.submenu == "blessings":
            box.add_item(ui.TextDisplay(f"**{_count(d['pearls'], 'Pearl')}**"))
            for item in self._slice(row, d["ascension"], 4):
                box.add_item(
                    ui.Section(
                        f"**{item['name']}**\n{item['description']}",
                        accessory=self._purchase(item),
                    )
                )
            row.add_item(self._button("Back", "submenu"))
            return
        if d["rebirths"] < 10:
            box.add_item(ui.TextDisplay(f"Rebirths · {d['rebirths']}/10"))
            return
        lines = [
            f"**{_count(d['pearls'], 'Pearl')}** · {_count(d['ascensions'], 'ascension')}",
            f"{_number(info['earned'])}/{_count(info['goal'])} since last ascension",
        ]
        if info["dust"]:
            lines.append(f"Stardust · {info['dust'] // 86400}/5 extra Pearls")
        if d["challenge"]:
            lines.append("Finish your challenge first.")
        elif not d["reward"]:
            lines.append("Earn 500K this run.")
        box.add_item(ui.TextDisplay("\n".join(lines)))
        if "starters" in d:
            box.add_item(
                self._select("Next starter", "starter", d["starters"], d["starter"])
            )
        row.add_item(
            self._button(
                f"Ascend · +{info['reward']}" if info["reward"] else "Ascend",
                "ascend_prompt",
                style=Style.primary,
                disabled=not info["reward"],
            )
        )
        row.add_item(self._button("Blessings", "submenu", "blessings"))

    def _carryover(self) -> str:
        refund = (
            f"Refund {_count(self.data['refund'], 'skill point')}. "
            if self.respec
            else ""
        )
        if self.challenge:
            return refund + "Challenge rules apply to starters."
        keeps = self.data["respec_keeps" if self.respec else "keeps"]
        return f"{refund}Start with: {keeps}."

    def _rebirth(self, box: ui.Container, row: ui.ActionRow) -> None:
        d = self.data
        selected = next((x for x in d["challenges"] if x["id"] == self.challenge), None)
        body = [f"**{_count(d['earned'])}** earned this run"]
        if d["challenge"]:
            body.append("Finish or abandon your challenge first.")
        elif d["reward"]:
            reward = f"**+{_count(d['reward'], 'skill point')}**"
            if d["record_bonus"]:
                reward += f" ({d['record_bonus']:,} from first clears)"
            if d["next_reward"]:
                reward += f" · Next at {_count(d['next_reward'])}"
            body.append(reward)
        else:
            body.append(f"Rebirth unlocks at {_count(d['next_reward'])}.")
        if selected:
            body.append(f"\n**{selected['name']}**\n{selected['description']}")
        if d["reward"]:
            body.append("\nResets your balance, tap upgrades, generators and research.")
            body.append(self._carryover())
        box.add_item(ui.TextDisplay("\n".join(body)))
        row.add_item(
            self._button(
                "Rebirth", "reset", style=Style.primary, disabled=not d["reward"]
            )
        )
        row.add_item(
            self._button(
                "Clear challenge" if selected else "Challenges",
                "choose" if selected else "open",
                "" if selected else "challenges",
            )
        )
        if d["rebirths"] >= 10:
            row.add_item(self._button("Ascension", "open", "ascension"))
        if d["refund"] and d["reward"]:
            row.add_item(
                self._button(
                    "Refund skills: On" if self.respec else "Refund skills: Off",
                    "respec",
                )
            )

    def _projects(self, box: ui.Container, row: ui.ActionRow) -> None:
        d = self.data
        project = d.get("project")
        if not project:
            box.add_item(ui.TextDisplay("Server projects aren't available here."))
            return
        funds = min(project["needed"], int(d["balance"]))
        week = d.get("week")
        if self.submenu == "aquarium" and week and week["aquarium_pages"]:
            pages = week["aquarium_pages"]
            entries = self._slice(row, pages, 1)
            box.add_item(
                ui.TextDisplay(
                    f"**Aquarium** · {week['stocked']} species\n{entries[0]}"
                )
            )
            row.add_item(self._button("Back", "submenu"))
            return
        lines = [
            f"**{project['name']}** · {_number(project['progress'])}/{_count(project['goal'])}",
            f"You gave {_number(project['contributed'])} · Balance: {_number(d['balance'])}",
        ]
        if project["completed"]:
            lines.append(f"-# {project['completed']} built · {project['benefit']}")
        if week:
            lines.extend(
                (f"\n**This week** · Ends <t:{week['ends']}:R>", *week["lines"])
            )
            if d.get("server_boost"):
                lines.append(f"-# +5% tap power until <t:{week['boost_until']}:t>")
        box.add_item(ui.TextDisplay("\n".join(lines)))
        if funds:
            giving = self.submenu == "give"
            row.add_item(self._button("Close" if giving else "Give", "submenu", "give"))
            if giving:
                options = {str(n): _count(n) for n in (100, 1_000, 10_000) if n < funds}
                options[str(funds)] = f"Max · {_count(funds)}"
                box.add_item(self._select("Choose an amount", "amount", options))
        if week and week["actions"] and self.submenu != "give":
            box.add_item(self._select("Server action", "contribute", week["actions"]))
        if week and week["aquarium_pages"]:
            row.add_item(self._button("Aquarium", "submenu", "aquarium"))
        row.add_item(self._button("Contributors", "open", "weekly"))
        row.add_item(self._button("Refresh", "refresh"))

    def _leaderboard(
        self, box: ui.Container, controls: ui.ActionRow, footer: list[str]
    ) -> None:
        lines = []
        for rank, row in enumerate(self.ranking, start=1):
            value = row["value"]
            shown = (
                _duration(value)
                if self.metric in {"fastest", "weekly_fastest"}
                else _number(value)
            )
            lines.append(f"**{rank}.** <@{row['user_id']}> · {shown}")
        box.add_item(ui.TextDisplay("\n".join(lines) or "No scores yet."))
        weekly = self.section == "weekly"
        controls.add_item(
            self._button(
                "All time" if weekly else "Weekly",
                "open",
                "leaderboard" if weekly else "weekly",
            )
        )
        controls.add_item(self._button("Close" if self.menu_open else "Filter", "menu"))
        controls.add_item(self._button("Refresh", "refresh"))
        scopes = {"global": "Global"}
        if self.guild_id:
            scopes["guild"] = "This server"
        selected = f"{'guild' if self.local else 'global'}:{self.metric}"
        festival = weekly and (
            self.metric == "weekly_festival"
            or seasons.active(
                int(time.time()), self.bot.user.created_at if self.bot.user else None
            )
        )
        options = {
            f"{scope}:{metric}": f"{label} · {name}"
            for scope, label in scopes.items()
            for metric, name in (WEEKLY if weekly else RANKINGS).items()
            if metric != "weekly_festival" or festival
        }
        if self.menu_open:
            box.add_item(self._select("Rank by", "ranking", options, selected))
        else:
            footer.append(options[selected])

    def render(self, *, opening: bool = False) -> None:
        # Clearing the LayoutView detaches buttons while Discord is still
        # displaying them. Keep the root attached until the edit is registered.
        box = self._box
        box.clear_items()
        self._previous, self._controls = self._controls, {}
        d = self.data
        # Leave time to collect a full window without a second command.
        self.timeout = max(3600, d.get("capacity", 0) + 900)
        box.accent_color = self.bot.embedcolor
        if self.gated:
            box.add_item(
                ui.ActionRow(
                    self._button("Play privately", "private", style=Style.primary)
                )
            )
            return
        cosmetic = next(
            (x for x in d.get("cosmetics", []) if x["status"] == "active"), None
        )
        if cosmetic and cosmetic.get("color"):
            box.accent_color = int(cosmetic["color"].lstrip("#"), 16)
        if self.confirm:
            box.add_item(ui.TextDisplay(f"## Confirm\n{self.confirm.description}"))
            box.add_item(
                ui.ActionRow(
                    self._button("Confirm", "confirm", style=Style.danger),
                    self._button("Cancel", "cancel"),
                )
            )
            return
        page = self.section
        offline = page == "shop" and self.submenu == "offline"
        title = "Click Reef" if page == "home" else SECTIONS[page]
        if offline:
            title = "Offline time"
        if page in {"home", "stats"}:
            title += f" · {_name(self.owner if page == 'home' else self.target)}"
        if page == "home" and d.get("champion"):
            title += " · Weekly Champion"
        elif page == "home" and d.get("title"):
            title += f" · {d['title']}"
        if page in {"shop", "research"}:
            title += f"\n**{_count(d['balance'])}**"
        box.add_item(ui.TextDisplay(f"## {title}"))
        row = ui.ActionRow()
        footer: list[str] = []
        if page in {"home", "shop"} and d.get("challenge") != "idle":
            row.add_item(self._button("Click", "tap", style=Style.primary))
        if page != "home":
            row.add_item(self._button("My reef", "open", "home"))

        if page == "home":
            self._home(box, row)
        elif offline:
            self._offline_time(box, row)
        elif page in CATALOGS:
            self._catalog(box, row, footer)
        elif page == "explore":
            self._explore(box, row)
        elif page == "builds":
            self._builds(box, row)
        elif page == "rebirth":
            self._rebirth(box, row)
        elif page == "ascension":
            self._ascension(box, row)
        elif page == "cosmetics":
            self._cosmetics(box, row)
        elif page == "achievements":
            self._achievements(box, row, footer)
        elif page == "daily":
            box.add_item(ui.TextDisplay("\n".join([d["daily"], *d["season"]])))
        elif page == "projects":
            self._projects(box, row)
        elif page in {"leaderboard", "weekly"}:
            self._leaderboard(box, row, footer)
        elif page == "stats":
            box.add_item(ui.TextDisplay(d.get("stats_unavailable") or _stats(d)))
            row.add_item(self._button("Refresh", "refresh"))

        if page in {"home", "shop"} and (event := d.get("encounter")):
            self._encounter(box, event)
        box.add_item(row)
        if page in {"home", "stats", "shop", "research"} and "rate" in d:
            footer.extend(_production(d))
        notice = d.get("notice", "")
        if notice and not notice.startswith("+"):
            footer.append(notice)
        elif opening and page == "home" and not notice and d.get("offline"):
            footer.append(f"{_count(d['offline'])} while away")
        if footer:
            box.add_item(ui.TextDisplay("-# " + " · ".join(footer)))

    def _prompt(self, action: str, target: str, quantity: int) -> Confirmation:
        d = self.data
        if action == "give":
            return Confirmation(
                "contribute",
                target,
                quantity,
                f"Give **{quantity:,} {'click' if quantity == 1 else 'clicks'}** to **{d['project']['name']}**?",
            )
        if action == "abandon":
            return Confirmation(
                "challenge", "abandon", 1, "End this challenge without its reward?"
            )
        if action == "project":
            item = next(x for x in d["research"] if x["id"] == target)
            return Confirmation(
                "research",
                target,
                1,
                f"Choose **{item['name']}** for **{item['cost']:,} clicks**?\n"
                "Uses one project slot until rebirth.",
            )
        details = [
            f"Rebirth for **{_count(d['reward'], 'skill point')}**?",
            "Resets your balance, tap upgrades, generators and research.",
            self._carryover(),
        ]
        if self.challenge:
            selected = next(x for x in d["challenges"] if x["id"] == self.challenge)
            details.append(
                f"Challenge: **{selected['name']}** · {selected['description']}"
            )
        return Confirmation(
            "rebirth", self.challenge, 1, "\n".join(details), self.respec
        )

    async def _change(
        self,
        interaction: discord.Interaction,
        action: str,
        target: str,
        quantity: int,
        revision: int | None,
    ) -> None:
        # Local controls (including Menu and confirmations) also use the one
        # chance to respond. Taps and claims are settled in one transaction.
        if self.data.get("encounter") and action not in {"tap", "encounter"}:
            await self.load()
        if action == "menu":
            self.menu_open = not self.menu_open
            return
        self.menu_open = False
        if action in {"submenu", "category"}:
            self.page = 0
            self.submenu = (
                "" if action == "submenu" and self.submenu == target else target
            )
            if self.section in {"shop", "explore", "projects"}:
                await self.load()
            return
        if action == "ascend_prompt":
            reward = self.data["ascend"]["reward"]
            self.confirm = Confirmation(
                "ascend",
                "",
                1,
                f"Ascend for **{_count(reward, 'Pearl')}**?\n"
                "Resets this run, skills and unspent skill points.\n"
                "Keep mastery, offline time, collections, achievements and blessings.",
            )
            return
        if action == "title" and target == "none":
            target = ""
        if action == "amount":
            self.confirm = self._prompt("give", self.data["project"]["id"], int(target))
            return
        if action in {"build", "explore"}:
            groups = (
                self.data["builds"]
                if action == "build"
                else self.data["world"]["groups"]
            )
            group = groups.get(self.submenu, {})
            selected = next(
                (o for o in group.get("options", ()) if o["id"] == target), None
            )
            if not selected:
                raise ReefError("Choose an option again.")
            if selected.get("confirm"):
                self.confirm = Confirmation(action, target, 1, selected["confirm"])
                return
        if action == "cancel":
            self.confirm = None
            return
        if action in {"reset", "project", "abandon", "give"}:
            self.confirm = self._prompt(action, target, quantity)
            return
        if action == "respec":
            self.respec = not self.respec
            return
        if action in {
            "open",
            "refresh",
            "page",
            "ranking",
            "quantity",
            "choose",
        }:
            if action == "open":
                if target == "weekly":
                    self.local = self.section == "projects" or (
                        self.section == "leaderboard" and self.local
                    )
                    self.metric = (
                        "weekly_contributions"
                        if self.section == "projects"
                        else "weekly_clicks"
                    )
                elif target == "leaderboard":
                    self.metric = "lifetime"
                    if self.section != "weekly":
                        self.local = False
                self.submenu = ""
                self.section = target
                self.page = 0
                self.target = self.owner
                self.respec = False
                self.challenge = ""
            elif action == "choose":
                self.challenge = target
                self.section = "rebirth"
            elif action == "page":
                self.page = int(target)
            elif action == "quantity":
                self.quantity = int(target)
            elif action == "ranking":
                scope, _, metric = target.partition(":")
                if metric not in (
                    WEEKLY if self.section == "weekly" else RANKINGS
                ) or scope not in {"global", "guild"}:
                    raise ReefError("Choose a leaderboard.")
                self.local = scope == "guild" and self.guild_id is not None
                self.metric = metric
            await self.load()
            return
        respec = False
        if action == "confirm":
            prompt = self.confirm
            if not prompt:
                return
            self.confirm = None
            action, target = prompt.action, prompt.target
            quantity, respec = prompt.quantity, prompt.respec
            if action == "rebirth" and target:
                await _check(self.bot, interaction.user, interaction, "challenges")
        runs = self.data.get("rebirths", 0)
        self.data = await self.service.play(
            self.owner.id,
            self.guild_id,
            action,
            target=target,
            quantity=quantity,
            respec=respec,
            revision=revision,
            interaction_id=interaction.id,
            section=self.section,
        )
        if self.section not in {"shop", "achievements", "ascension"}:
            self.submenu = ""
            if self.section in {"explore", "builds", "projects"}:
                self.page = 0
        if self.data.get("rebirths", 0) > runs:
            self.submenu = ""
            self.challenge = ""
            self.respec = False
            self.section = "home"
            self.page = 0
            self.quantity = 1

    async def _personal(self, interaction: discord.Interaction, action: str) -> None:
        owner = interaction.user.id == self.owner.id
        page = self.section if owner else "home"
        await _check(self.bot, interaction.user, interaction, page)
        panel = ReefPanel(
            self.bot,
            interaction.user,
            self.guild_id,
            page,
            private=True,
            target=self.target if owner else None,
        )
        await panel.load()
        if action == "tap":
            await panel._change(interaction, action, "", 1, panel.data["revision"])
        panel.render(opening=True)
        self.bot.service_state.bind_view(panel, self.bot.get_command("click"))
        await interaction.edit_original_response(view=panel, allowed_mentions=MENTIONS)

    async def _draw(self, interaction: discord.Interaction) -> None:
        if self.is_finished():
            return
        self._refresh_needed = True
        self.render()
        try:
            await interaction.edit_original_response(
                view=self, allowed_mentions=MENTIONS
            )
        except (discord.HTTPException, aiohttp.ClientError, OSError) as exc:
            # Only retry delivery, never the game action. An expired webhook
            # can still leave an editable public message behind.
            if self.private or not interaction.message:
                raise
            if (
                isinstance(exc, discord.HTTPException)
                and exc.status < 500
                and exc.code not in {10015, 10062, 50027}
            ):
                raise
            await interaction.message.edit(view=self, allowed_mentions=MENTIONS)
        self._refresh_needed = False
        self._last_edit = asyncio.get_running_loop().time()
        self._dirty = False

    async def _handle(
        self,
        interaction: discord.Interaction,
        action: str,
        target: str,
        quantity: int = 1,
        revision: int | None = None,
        custom_id: str | None = None,
    ) -> None:
        personal = (
            self.owner.id != interaction.user.id or self.gated or action == "private"
        )
        try:
            if personal:
                await interaction.response.defer(ephemeral=True, thinking=True)
                await self._personal(interaction, action)
                return
            # Join the queue in arrival order, but acknowledge immediately even
            # behind a slow edit. A faster acknowledgement must not jump the queue.
            ack = asyncio.create_task(interaction.response.defer())
            async with self.lock:
                await ack
                if self.is_finished() or action == "none" or not custom_id:
                    return
                if self._refresh_needed or custom_id not in self._controls.values():
                    # The old message is still visible. Repair it without replaying
                    # a stale purchase or confirming a different transaction.
                    await self._draw(interaction)
                    return
                if action in {"tap", "collect"}:
                    revision = self.data["revision"]
                page = (
                    target
                    if action == "open"
                    else "rebirth"
                    if action == "choose"
                    else self.section
                )
                await _check(self.bot, interaction.user, interaction, page)
                had_encounter = bool(self.data.get("encounter"))
                previous = (
                    self.section,
                    self.target,
                    self.page,
                    self.quantity,
                    self.metric,
                    self.local,
                )
                try:
                    await self._change(interaction, action, target, quantity, revision)
                except (ReefError, commands.CheckFailure):
                    # A second panel might have spent clicks or started a new run.
                    # Refresh, but never silently replay the rejected purchase.
                    (
                        self.section,
                        self.target,
                        self.page,
                        self.quantity,
                        self.metric,
                        self.local,
                    ) = previous
                    self.confirm = None
                    self.challenge = ""
                    self.respec = False
                    await self.load()
                    await self._draw(interaction)
                    raise
                self._dirty = True
                # Never batch an encounter into the next tap's redraw.
                if action != "tap" or had_encounter or self.data.get("encounter"):
                    await self._draw(interaction)
                    return
                if self._tap_queued:
                    return
                self._tap_queued = True
            # Settle every tap immediately. Only Discord message edits are batched.
            try:
                delay = self._last_edit + 0.7 - asyncio.get_running_loop().time()
                if delay > 0:
                    await asyncio.sleep(delay)
                async with self.lock:
                    if self._dirty:
                        await self._draw(interaction)
            finally:
                self._tap_queued = False
        except (commands.CheckFailure, ReefError) as exc:
            if personal:
                await interaction.edit_original_response(
                    content=str(exc), allowed_mentions=MENTIONS
                )
            else:
                await interaction.followup.send(
                    str(exc), ephemeral=True, allowed_mentions=MENTIONS
                )
        except discord.NotFound as exc:
            if not personal and exc.code == 10008:  # The panel itself was deleted.
                self.stop()

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: ui.Item
    ) -> None:
        try:
            await interaction.followup.send(
                "Press a button to refresh your reef."
                if self._refresh_needed
                else "Couldn't update your reef. Try again.",
                ephemeral=True,
                allowed_mentions=MENTIONS,
            )
        finally:
            await self.bot.log_error(error, interaction=interaction)


async def open_reef(
    ctx: Context,
    section: str = "home",
    user: discord.User | discord.Member | None = None,
) -> None:
    bot, player = ctx.bot, ctx.author
    private = not bot.db_cache.user_game_history_is_public(player.id)
    if user is not None:
        section = "stats"
    try:
        await _check(bot, player, ctx, section)
        panel = ReefPanel(
            bot,
            player,
            ctx.guild.id if ctx.guild else None,
            section,
            private=(private and ctx.interaction is not None)
            or isinstance(ctx.channel, discord.DMChannel),
            target=user,
        )
        await panel.load()
        if panel.gated and ctx.interaction:
            private = panel.private = True
        panel.render(opening=True)
        await ctx.send(view=panel, allowed_mentions=MENTIONS, ephemeral=private)
    except (commands.CheckFailure, ReefError) as exc:
        await ctx.send(str(exc), ephemeral=True, allowed_mentions=MENTIONS)


def _route(section: str = "") -> dict[str, str]:
    return {
        "help_category": "Games",
        "slash_path": "click",
        "slash_usage": "/click" + (f" section:{section}" if section else ""),
    }


class ClickReefCommands(Cog):
    @app_commands.command(name="click", extras={"help_category": "Games"})
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        section="Where to start.", user="Open another player's stats."
    )
    @app_commands.choices(
        section=[
            app_commands.Choice(name=label, value=key)
            for key, label in SECTIONS.items()
        ]
    )
    async def click_reef_app(
        self,
        interaction: discord.Interaction[Fishie],
        section: str = "home",
        user: discord.User | None = None,
    ) -> None:
        """Click, upgrade and automate your reef."""
        ctx = cast("Context", await self.bot.get_context(interaction))
        await open_reef(ctx, section, user)

    @commands.group(
        name="click",
        aliases=("clickreef", "clicks"),
        invoke_without_command=True,
        extras=_route(),
    )
    async def click(self, ctx: Context) -> None:
        """Click, upgrade and automate your reef."""
        await open_reef(ctx)

    @click.command(name="shop", aliases=("store",), extras=_route("shop"))
    async def click_shop(self, ctx: Context) -> None:
        """Upgrade clicks and buy generators."""
        await open_reef(ctx, "shop")

    @click.command(name="research", extras=_route("research"))
    async def click_research(self, ctx: Context) -> None:
        """Unlock new upgrades and workshop projects."""
        await open_reef(ctx, "research")

    @click.command(
        name="explore",
        aliases=("creatures", "expeditions", "areas", "artifacts", "restoration"),
        extras=_route("explore"),
    )
    async def click_explore(self, ctx: Context) -> None:
        """Travel, choose a companion or start an expedition."""
        await open_reef(ctx, "explore")

    @click.command(
        name="builds",
        aliases=("build", "evolve", "automation", "presets"),
        extras=_route("builds"),
    )
    async def click_builds(self, ctx: Context) -> None:
        """Evolve generators and customize your build."""
        await open_reef(ctx, "builds")

    @click.command(name="skills", extras=_route("skills"))
    async def click_skills(self, ctx: Context) -> None:
        """Upgrade skills that carry across rebirths."""
        await open_reef(ctx, "skills")

    @click.command(name="mastery", extras=_route("mastery"))
    async def click_mastery(self, ctx: Context) -> None:
        """Permanently improve generators."""
        await open_reef(ctx, "mastery")

    @click.command(
        name="ascension", aliases=("ascend", "pearls"), extras=_route("ascension")
    )
    async def click_ascension(self, ctx: Context) -> None:
        """Ascend and spend Pearls on blessings."""
        await open_reef(ctx, "ascension")

    @click.command(name="rebirth", aliases=("prestige",), extras=_route("rebirth"))
    async def click_rebirth(self, ctx: Context) -> None:
        """Preview your rebirth and skill points."""
        await open_reef(ctx, "rebirth")

    @click.command(
        name="challenges", aliases=("challenge",), extras=_route("challenges")
    )
    async def click_challenges(self, ctx: Context) -> None:
        """Choose a challenge for your next rebirth."""
        await open_reef(ctx, "challenges")

    @click.command(name="daily", aliases=("events",), extras=_route("daily"))
    async def click_daily(self, ctx: Context) -> None:
        """Check today's goal and seasonal events."""
        await open_reef(ctx, "daily")

    @click.command(
        name="achievements", aliases=("awards",), extras=_route("achievements")
    )
    async def click_achievements(self, ctx: Context) -> None:
        """View achievements or pin a goal."""
        await open_reef(ctx, "achievements")

    @click.command(name="cosmetics", aliases=("titles",), extras=_route("cosmetics"))
    async def click_cosmetics(self, ctx: Context) -> None:
        """Choose your title and reef color."""
        await open_reef(ctx, "cosmetics")

    @click.command(
        name="projects",
        aliases=("project", "raids", "aquarium"),
        extras=_route("projects"),
    )
    async def click_projects(self, ctx: Context) -> None:
        """Join raids, fill the aquarium and build server projects."""
        await open_reef(ctx, "projects")

    @click.command(name="stats", extras=_route("stats"))
    async def click_stats(self, ctx: Context, user: discord.User | None = None) -> None:
        """View a player's Click Reef stats."""
        await open_reef(ctx, "stats", user)

    @click.command(
        name="leaderboard", aliases=("top", "lb"), extras=_route("leaderboard")
    )
    async def click_leaderboard(self, ctx: Context) -> None:
        """Compare Click Reef scores globally or in this server."""
        await open_reef(ctx, "leaderboard")

    @click.command(name="weekly", extras=_route("weekly"))
    async def click_weekly(self, ctx: Context) -> None:
        """Compare scores for this week."""
        await open_reef(ctx, "weekly")
