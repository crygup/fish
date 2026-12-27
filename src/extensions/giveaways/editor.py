"""Host-only setup. Nothing is published or funded until the preview is accepted."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord import ui

from utils.views import AuthorView

from .views import duration, giveaway_embed, link

if TYPE_CHECKING:
    from core import Fishie
    from extensions.context import GuildContext
    from services.giveaway_service import GiveawayService


async def notice(interaction: discord.Interaction, message: str) -> None:
    send = (
        interaction.followup.send
        if interaction.response.is_done()
        else interaction.response.send_message
    )
    await send(message, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class Fields(ui.Modal):
    """Native modal fields shared by the draft and server defaults."""

    def __init__(self, title: str, values: dict):
        super().__init__(title=title, timeout=300)
        self.values = values
        self.inputs: dict[str, Any] = {}

    def field(self, key: str, label: str, item: Any) -> None:
        self.inputs[key] = item
        self.add_item(ui.Label(text=label, component=item))

    def text(
        self,
        key: str,
        label: str,
        hint: str = "",
        *,
        required: bool = False,
        size: int = 64,
    ) -> None:
        value = self.values.get(key) or ""
        if key.endswith("_seconds") and isinstance(value, int):
            value = duration(value)
        self.field(
            key,
            label,
            ui.TextInput(
                default=str(value) or None,
                placeholder=hint or None,
                required=required,
                max_length=size,
                style=discord.TextStyle.paragraph
                if key == "description"
                else discord.TextStyle.short,
            ),
        )

    def flag(self, key: str, label: str) -> None:
        self.field(key, label, ui.Checkbox(default=bool(self.values.get(key))))

    def roles(self, key: str, label: str, *, many: bool = False) -> None:
        ids = self.values.get(key)
        self.field(
            key,
            label,
            ui.RoleSelect(
                required=False,
                min_values=0,
                max_values=10 if many else 1,
                default_values=[
                    discord.Object(id=r) for r in (ids if many else [ids]) if r
                ]
                if ids
                else [],
            ),
        )

    def channel(self, key: str, label: str, *, required: bool = False) -> None:
        value = self.values.get(key)
        self.field(
            key,
            label,
            ui.ChannelSelect(
                required=required,
                min_values=int(required),
                channel_types=[discord.ChannelType.text, discord.ChannelType.news],
                default_values=[discord.Object(id=value)] if value else [],
            ),
        )

    def read(self) -> dict:
        values = {}
        for key, item in self.inputs.items():
            if isinstance(item, ui.TextInput):
                values[key] = item.value.strip()
                if key in {
                    "min_account_days",
                    "min_member_days",
                    "min_entries",
                    "max_entries",
                    "min_xp",
                    "coins",
                }:
                    values[key] = values[key] or 0
            elif isinstance(item, ui.Checkbox):
                values[key] = item.value
            else:
                # Discord can return raw snowflakes for unresolved selections.
                ids = [int(getattr(value, "id", value)) for value in item.values]
                values[key] = next(iter(ids), None) if item.max_values == 1 else ids
        return values

    async def on_error(
        self, interaction: discord.Interaction[Fishie], error: Exception
    ) -> None:
        if isinstance(error, ValueError):
            await notice(interaction, str(error))
        else:
            await notice(interaction, "I couldn't save these changes. Try again.")
            await interaction.client.log_error(error, interaction=interaction)


class SettingsModal(Fields):
    def __init__(self, service: GiveawayService, settings: dict):
        super().__init__("Giveaway settings", settings)
        self.service = service
        self.roles("host_role_id", "Host role (in addition to Manage Server)")
        self.channel("channel_id", "Default giveaway channel")
        self.channel("log_channel_id", "Log channel")
        self.text(
            "claim_seconds", "Default claim window", "24h · leave blank for no deadline"
        )
        self.flag("dm_winners", "DM winners by default")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.service.configure(interaction.user, **self.read())
        await notice(interaction, "Giveaway settings saved.")


SECTIONS = {
    "basics": "Prize and duration",
    "schedule": "Channel and schedule",
    "roles": "Roles and age requirements",
    "limits": "Entry limits and XP",
    "bonus": "Bonus tickets",
    "rewards": "Rewards and claims",
    "template": "Save as template",
}


class DraftModal(Fields):
    def __init__(self, panel: Draft, section: str):
        form = panel.form
        super().__init__(SECTIONS[section], {**form, **form["config"]})
        self.panel = panel
        self.revision = panel.revision
        self.section = section
        if section == "basics":
            self.text(
                "prize",
                "Prize",
                "Portal 2 or a Steam store link",
                required=True,
                size=150,
            )
            self.text(
                "duration",
                "Duration or end time",
                "2d, 3h30m, tomorrow at 5pm",
                required=True,
            )
            if not panel.live and not self.values.get("drop"):
                self.text(
                    "winner_count", "Number of winners", "1–20", required=True, size=2
                )
            self.text("description", "Description", size=1000)
            self.text("image_url", "Image URL", "https://…", size=1024)
        elif section == "schedule":
            self.channel("channel_id", "Post in", required=True)
            self.text(
                "start", "Start time", "Tomorrow at 5pm · leave blank to start now"
            )
            self.text(
                "repeat_seconds", "Repeat every", "7d · leave blank for one giveaway"
            )
            self.roles("ping_role_id", "Mention a role when it starts")
            self.flag("drop", "Drop: first eligible entrant wins")
        elif section == "roles":
            self.roles("required_roles", "Required roles", many=True)
            self.flag("require_all", "Require all selected roles instead of any")
            self.roles("excluded_roles", "Excluded roles", many=True)
            self.text("min_account_days", "Minimum account age in days")
            self.text("min_member_days", "Minimum time in this server in days")
        elif section == "limits":
            if not self.values.get("drop"):
                self.text("min_entries", "Minimum entrants to draw")
                self.text("max_entries", "Maximum entrants")
            self.text("min_xp", "Minimum XP")
            self.flag("exclude_previous", "Exclude previous winners")
        elif section == "bonus":
            self.roles("selected_roles", "Roles to change", many=True)
            self.text(
                "extra",
                "Extra tickets for each selected role",
                "1–100 · 0 to remove the bonus",
                required=True,
                size=3,
            )
        elif section == "rewards":
            self.text("coins", "Coins per winner (from your balance)")
            self.roles("winner_role_id", "Winner role")
            self.text("role_seconds", "Role duration", "7d · leave blank for permanent")
            self.text(
                "claim_seconds",
                "Claim window",
                "24h · leave blank for automatic claims",
            )
            self.flag("dm_winners", "DM winners")
        elif section == "template":
            self.text(
                "name",
                "Template name",
                "An existing name replaces that template",
                required=True,
                size=50,
            )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        panel = self.panel
        if not await panel.interaction_check(interaction):
            return
        if panel.is_finished() or panel.revision != self.revision:
            await notice(interaction, "This draft changed. Reopen the editor.")
            return
        fields = self.read()
        if self.section == "template":
            await interaction.response.defer(ephemeral=True, thinking=True)
            form = {**panel.form, "start": ""}
            await panel.service.save_template(interaction.user, fields["name"], form)
            await notice(interaction, "Template saved.")
            return
        config = panel.form["config"].copy()
        form = {**panel.form, "config": config}
        if self.section == "bonus":
            if not fields["selected_roles"] or not fields["extra"].isdecimal():
                raise ValueError(
                    "Select at least one role and a number of bonus tickets."
                )
            bonus = config.get("bonus_roles", {}).copy()
            for role in fields["selected_roles"]:
                if extra := int(fields["extra"]):
                    bonus[str(role)] = extra
                else:
                    bonus.pop(str(role), None)
            config["bonus_roles"] = bonus
        else:
            if (
                not panel.live
                and "prize" in fields
                and fields["prize"] != form["prize"]
                and config.get("steam_url")
            ):
                del config["steam_url"]
                if fields["image_url"] == form.get("image_url"):
                    fields["image_url"] = ""
            for key, value in fields.items():
                if key in {
                    "prize",
                    "duration",
                    "description",
                    "image_url",
                    "winner_count",
                    "start",
                    "channel_id",
                }:
                    form[key] = value
                else:
                    config[key] = value
            if config.get("drop"):
                form["winner_count"] = 1
                config.update(min_entries=0, max_entries=0, bonus_roles={})
        await panel.preview(interaction, form)


class Draft(AuthorView):
    def __init__(
        self,
        ctx: GuildContext,
        service: GiveawayService,
        form: dict,
        existing: dict | None = None,
    ):
        super().__init__(ctx, timeout=600)
        self.service = service
        self.form = form
        self.existing = existing
        self.revision = 0
        self.busy = False
        self.live = bool(existing and existing["status"] == "active")
        self.publish.label = "Save changes" if existing else "Publish"
        self.publish.disabled = True
        self.refresh_options()

    def refresh_options(self) -> None:
        self.options.options = [
            discord.SelectOption(label=label, value=key)
            for key, label in SECTIONS.items()
            if not (self.form["config"].get("drop") and key == "bonus")
            and (not self.live or key == "basics")
            and (key != "template" or not self.existing and not self.publish.disabled)
        ]

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False
        if self.busy or self.is_finished():
            await notice(interaction, "This draft is busy or has expired.")
            return False
        return True

    async def preview(self, interaction: discord.Interaction, form: dict) -> None:
        self.busy = True
        try:
            first = self.message is None
            await interaction.response.defer(ephemeral=first, thinking=first)
            try:
                data: dict = await self.service.preview(
                    interaction.user, form, existing=self.existing
                )
            except ValueError as exc:
                if not first:
                    await notice(interaction, f"No changes made. {exc}")
                    return
                self.form = form
                self.message = await interaction.edit_original_response(
                    content=f"{exc}\nUse the menu to correct your draft.",
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            self.revision += 1
            if self.existing:
                for key in ("id", "host_id", "entry_count"):
                    data[key] = self.existing[key]
            config = data["config"]
            self.form = {
                **form,
                "start": data["starts_at"].isoformat()
                if data["status"] == "scheduled"
                else "",
                "prize": data["prize"],
                "description": data.get("description"),
                "image_url": data.get("image_url"),
                "winner_count": data["winner_count"],
                "config": config,
            }
            self.publish.disabled = False
            self.refresh_options()
            notes = [f"**Preview** · <#{data['channel_id']}>"]
            if role := config.get("ping_role_id"):
                notes.append(f"Notify <@&{role}>")
            if config.get("dm_winners"):
                notes.append("DM winners")
            if config.get("coins") and not self.live:
                total = config["coins"] * data["winner_count"]
                notes.append(f"Reserves **{total:,} Coins** from your balance")
            self.message = await interaction.edit_original_response(
                content=" · ".join(notes),
                embed=giveaway_embed(data, self.ctx.embedcolor),
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        finally:
            self.busy = False

    @ui.select(placeholder="Edit giveaway…", row=0)
    async def options(
        self, interaction: discord.Interaction, select: ui.Select
    ) -> None:
        await interaction.response.send_modal(DraftModal(self, select.values[0]))

    @ui.button(label="Publish", style=discord.ButtonStyle.success, row=1)
    async def publish(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        if button.disabled:
            await notice(interaction, "Review a valid preview before publishing.")
            return
        self.busy = True
        try:
            await interaction.response.defer()
            if self.existing:
                data = await self.service.edit(
                    interaction.user, self.existing["id"], self.form
                )
                action = "Updated"
            else:
                data = await self.service.create(interaction.user, self.form)
                action = {
                    "scheduled": "Scheduled",
                    "cancelled": "Could not publish",
                }.get(data["status"], "Created")
        except ValueError as exc:
            await notice(interaction, str(exc))
            return
        finally:
            self.busy = False
        self.stop()
        await interaction.edit_original_response(
            content=f"{action} [giveaway #{data['id']}]({link(data)}) in <#{data['channel_id']}>.",
            view=None,
            embed=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @ui.button(label="Discard", row=1)
    async def discard(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        self.stop()
        await interaction.response.edit_message(
            content="Draft discarded.", view=None, embed=None
        )
