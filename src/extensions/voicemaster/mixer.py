from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from .audio import EFFECTS, LIMITS, Mix

if TYPE_CHECKING:
    from . import VoiceMaster, VoicePlayer


def parse_mix(text: str) -> dict[str, str]:
    tokens = text.replace("=", " ").split()
    if len(tokens) % 2:
        raise commands.BadArgument("Use pairs like `pitch 2 speed 1.15 volume 70`.")
    pairs = {key.lower(): value for key, value in zip(tokens[::2], tokens[1::2])}
    if any(key not in LIMITS and key != "effect" for key in pairs):
        raise commands.BadArgument("Use volume, pitch, speed, tone or effect.")
    return pairs


_HINTS = {
    "volume": "Volume (%)",
    "pitch": "Pitch (semitones)",
    "speed": "Playback speed (×)",
    "tone": "Tone (warm to bright)",
}


class MixInput(discord.ui.Modal):
    def __init__(self, panel: MixerView, key: str):
        super().__init__(title=_HINTS[key], timeout=120)
        self.panel = panel
        self.key = key
        low, high = LIMITS[key]
        self.number = discord.ui.TextInput(
            label=f"Enter a number from {low:g} to {high:g}",
            default=f"{getattr(panel.player.mix, key):g}",
            max_length=12,
        )
        self.add_item(self.number)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        # Membership, the DJ and even the connected session can change while typing.
        if not await self.panel.interaction_check(interaction):
            return
        try:
            mix = self.panel.player.mix.change(**{self.key: self.number.value})
        except commands.BadArgument as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await self.panel.apply(interaction, mix)


class MixerView(discord.ui.LayoutView):
    def __init__(self, cog: VoiceMaster, player: VoicePlayer):
        super().__init__(timeout=900)
        self.cog = cog
        self.player = player
        self.message: discord.Message | None = None
        self.display = discord.ui.TextDisplay(self.content())
        row = discord.ui.ActionRow()
        for key in LIMITS:
            button = discord.ui.Button(label=key.title(), custom_id=f"mix:{key}")
            button.callback = self.adjust
            row.add_item(button)
        reset = discord.ui.Button(label="Reset", style=discord.ButtonStyle.danger)
        reset.callback = self.reset
        row.add_item(reset)
        self.effects = discord.ui.Select(
            placeholder="Choose a sound effect",
            options=[discord.SelectOption(label=e.title(), value=e) for e in EFFECTS],
        )
        self.effects.callback = self.effect
        self.add_item(
            discord.ui.Container(
                self.display,
                discord.ui.Separator(),
                row,
                discord.ui.ActionRow(self.effects),
                accent_color=cog.bot.embedcolor,
            )
        )

    def content(self) -> str:
        return f"## Live mixer\n{self.player.mix.summary()}\n-# Tone: −10 warm to +10 bright · Applies to this voice session"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        try:
            if (
                self.is_finished()
                or self.player.panel is not self
                or self.cog.mixer_player(interaction.guild, interaction.user)
                is not self.player
            ):
                raise commands.BadArgument(
                    "This panel expired. Open `voicemaster mixer` again."
                )
        except commands.BadArgument as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return False
        return True

    async def adjust(self, interaction: discord.Interaction) -> None:
        key = str((interaction.data or {}).get("custom_id")).split(":")[-1]
        await interaction.response.send_modal(MixInput(self, key))

    async def effect(self, interaction: discord.Interaction) -> None:
        await self.apply(
            interaction, self.player.mix.change(effect=self.effects.values[0])
        )

    async def reset(self, interaction: discord.Interaction) -> None:
        await self.apply(interaction, Mix())

    async def apply(self, interaction: discord.Interaction, mix: Mix) -> None:
        self.player.apply_mix(mix)
        self.display.content = self.content()
        await interaction.response.edit_message(view=self)

    async def refresh(self) -> None:
        if self.message is not None:
            self.display.content = self.content()
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                self.stop()
                if self.player.panel is self:
                    self.player.panel = None

    async def close(self) -> None:
        self.stop()
        if self.player.panel is self:
            self.player.panel = None
        for item in self.walk_children():
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        await self.refresh()

    async def on_timeout(self) -> None:
        await self.close()
