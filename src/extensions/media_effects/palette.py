"""Compact image palettes with optional color details and downloads."""

from __future__ import annotations

import colorsys
import json
from io import BytesIO
from typing import TYPE_CHECKING

import discord
from discord import ui

from utils.hosted_media import media_footer

from .processing import AverageColor, EffectResult

if TYPE_CHECKING:
    from extensions.context import Context


class PaletteView(ui.LayoutView):
    def __init__(self, ctx: Context, colors: list[AverageColor], palette: EffectResult):
        super().__init__(timeout=300)
        self.author_id = ctx.author.id
        rows = []
        data = []
        gpl = ["GIMP Palette", "Name: Fishie", "#"]
        for color in colors:
            r, g, b = color.rgb
            code = "#%02X%02X%02X" % color.rgb
            hue, lightness, saturation = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
            hsl = (
                round(hue * 360) % 360,
                round(saturation * 100),
                round(lightness * 100),
            )
            rows.append(
                f"**{code}** · {color.percentage:.1f}%\n-# RGB {r}, {g}, {b} · HSL {hsl[0]}°, {hsl[1]}%, {hsl[2]}%"
            )
            data.append(
                dict(
                    hex=code,
                    rgb=color.rgb,
                    hsl=hsl,
                    percentage=round(color.percentage, 2),
                )
            )
            gpl.append(f"{r:3} {g:3} {b:3} {code}")
        self.details = "\n".join(rows)
        self.files = {
            "palette.json": json.dumps(data, indent=2),
            "palette.gpl": "\n".join(gpl) + "\n",
        }
        details = ui.Button(label="Color details")
        details.callback = self.show_details
        export = ui.Button(label="Export palette")
        export.callback = self.export
        self.add_item(
            ui.Container(
                ui.TextDisplay("**Image palette**"),
                ui.MediaGallery(
                    discord.MediaGalleryItem("attachment://" + palette.filename)
                ),
                ui.TextDisplay(media_footer(ctx, len(palette.data))),
                ui.ActionRow(details, export),
                accent_color=ctx.embed_color,
            )
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id:
            return True
        await interaction.response.send_message(
            "Run average-colors to use your own palette.", ephemeral=True
        )
        return False

    async def export(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            files=[
                discord.File(BytesIO(value.encode()), filename=name)
                for name, value in self.files.items()
            ],
            ephemeral=True,
        )

    async def show_details(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(self.details, ephemeral=True)
