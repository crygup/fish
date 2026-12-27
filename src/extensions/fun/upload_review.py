"""Shared reviewer permissions and persistent controls for library uploads."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Literal

import discord
from discord.ext import commands

from utils.downloads import is_discord_media_url

from .library_uploads import safe_text

if TYPE_CHECKING:
    from core import Fishie
    from extensions.context import Context

REVIEW_GUILD_ID = 939497177821110272
REVIEW_MODERATOR_ROLE_ID = 1538971877563703427


def is_library_response(message: discord.Message, kind: str) -> bool:
    """Recognize a Fishie library response, including Components V2 text."""

    marker = f"fishie {kind}"
    values = [str(getattr(message, "content", "") or "")]
    for embed in getattr(message, "embeds", ()):
        values.extend(
            str(getattr(embed, attribute, "") or "")
            for attribute in ("title", "description")
        )
        footer = getattr(embed, "footer", None)
        values.append(str(getattr(footer, "text", "") or ""))
    for component in getattr(message, "components", ()):
        try:
            values.append(str(component.to_dict()))
        except (AttributeError, TypeError):
            values.append(str(component))
    return marker in " ".join(values).casefold()


class UploadReviewMixin:
    bot: Fishie

    @staticmethod
    def _message_discord_media_url(message: object) -> str | None:
        """Get a Discord-hosted file URL from attachments or an embed image."""

        for attachment in getattr(message, "attachments", ()) or ():
            url = str(getattr(attachment, "url", "") or "")
            if url and is_discord_media_url(url):
                return url
        for embed in getattr(message, "embeds", ()) or ():
            image = getattr(embed, "image", None)
            for attribute in ("url", "proxy_url"):
                url = str(getattr(image, attribute, "") or "")
                if url and is_discord_media_url(url):
                    return url
        return None

    async def _can_review(self, interaction: discord.Interaction) -> bool:
        user = interaction.user
        if self._is_bot_owner(user.id):
            return True
        guild = interaction.guild
        if guild is None:
            return False
        member = user if isinstance(user, discord.Member) else guild.get_member(user.id)
        if member is None:
            return False
        if guild.id == REVIEW_GUILD_ID and any(
            getattr(role, "id", None) == REVIEW_MODERATOR_ROLE_ID
            for role in getattr(member, "roles", ())
        ):
            return True
        return bool(member.guild_permissions.manage_guild)

    async def _uploader_has_protected_role(self, user_id: int) -> bool | None:
        """Return whether an uploader has the protected uploader role.

        ``None`` means the role could not be verified.  Review controls fail
        closed in that case so a temporary Discord/API failure cannot be used
        to block a protected uploader.
        """

        guild = self.bot.get_guild(REVIEW_GUILD_ID)
        if guild is None:
            try:
                guild = await self.bot.fetch_guild(REVIEW_GUILD_ID)
            except (discord.Forbidden, discord.HTTPException, discord.NotFound):
                return None
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.NotFound:
                return False
            except (discord.Forbidden, discord.HTTPException):
                return None
        return any(
            getattr(role, "id", None) == REVIEW_MODERATOR_ROLE_ID
            for role in getattr(member, "roles", ())
        )

    def _is_bot_owner(self, user_id: int) -> bool:
        return user_id == int(self.bot.config["ids"]["owner_id"])

    async def _reply_message(self, ctx: Context) -> discord.Message | None:
        """Fetch the message explicitly replied to, without scanning history."""

        current = getattr(ctx, "message", None)
        reference = getattr(current, "reference", None)
        message_id = getattr(reference, "message_id", None)
        if message_id is None:
            return None

        replied = getattr(reference, "resolved", None)
        if isinstance(replied, discord.Message):
            return replied
        try:
            fetched = await ctx.fetch_message(message_id)
        except (discord.HTTPException, discord.NotFound, AttributeError):
            return None
        return fetched if isinstance(fetched, discord.Message) else None

    async def _dm_uploader(
        self, user_id: int, text: str, *, kind: Literal["post", "video"]
    ) -> None:
        try:
            user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
            await user.send(text, allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.HTTPException, discord.NotFound):
            self.bot.logger.info("Could not DM %s uploader %s", kind, user_id)


class UploadDenyModal(discord.ui.Modal):
    placeholder: str

    def __init__(self, view: UploadReviewView) -> None:
        super().__init__()
        self.view_ref = view
        self.reason = discord.ui.TextInput(
            label="Reason",
            placeholder=self.placeholder,
            required=False,
            max_length=1_000,
            style=discord.TextStyle.paragraph,
        )
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        view = self.view_ref
        if not await view.interaction_check(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        reason = str(self.reason.value).strip() or "No reason was provided."
        result = await view.deny_upload(interaction, reason, block=False)
        if result:
            await view.mark_denied(
                f"❌ {view.kind.title()} denied.\nReason: {safe_text(reason)}"
            )
        await interaction.followup.send(
            (
                f"The {view.kind} was denied and the uploader was notified."
                if result
                else "That submission has already been reviewed."
            ),
            ephemeral=True,
        )
        view.stop()


class UploadReviewView(discord.ui.View, ABC):
    """Persistent controls. Each library supplies its own moderation actions."""

    kind: str
    deny_modal: type[UploadDenyModal]

    @abstractmethod
    async def approve_upload(self, interaction: discord.Interaction) -> int | None: ...

    @abstractmethod
    async def deny_upload(
        self, interaction: discord.Interaction, reason: str, *, block: bool
    ) -> bool: ...

    def __init__(
        self,
        cog: UploadReviewMixin,
        upload_id: int,
        *,
        block_disabled: bool = False,
    ) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.upload_id = upload_id
        self.review_message: discord.Message | None = None
        self.approve_button = discord.ui.Button(
            label="Approve",
            style=discord.ButtonStyle.success,
            custom_id=f"fishie:{self.kind}:{upload_id}:approve",
        )
        self.deny_button = discord.ui.Button(
            label="Deny",
            style=discord.ButtonStyle.danger,
            custom_id=f"fishie:{self.kind}:{upload_id}:deny",
        )
        self.block_button = discord.ui.Button(
            label="Block User",
            style=discord.ButtonStyle.danger,
            custom_id=f"fishie:{self.kind}:{upload_id}:block",
            disabled=block_disabled,
        )
        self.approve_button.callback = self.approve
        self.deny_button.callback = self.deny
        self.block_button.callback = self.block
        self.add_item(self.approve_button)
        self.add_item(self.deny_button)
        self.add_item(self.block_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if await self.cog._can_review(interaction):
            return True
        await interaction.response.send_message(
            "Only Fishie reviewers can use these controls.", ephemeral=True
        )
        return False

    def disable_all(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True

    async def mark_denied(self, text: str) -> None:
        """Leave the review record visible while disabling its controls."""

        self.disable_all()
        if self.review_message is None:
            return
        try:
            await self.review_message.edit(
                content=text,
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException, discord.NotFound):
            self.cog.bot.logger.warning(
                "Could not update denied %s review message %s",
                self.kind,
                self.upload_id,
                exc_info=True,
            )

    async def approve(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        self.review_message = interaction.message
        try:
            approved = await self.approve_upload(interaction)
        except commands.BadArgument as error:
            await interaction.followup.send(str(error), ephemeral=True)
            return
        self.disable_all()
        if approved is not None:
            text = f"{self.kind.title()} approved and added to the Fishie {self.kind} library."
            if interaction.message is not None:
                await interaction.message.edit(
                    content=f"✅ {text}",
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.followup.send(
                "That submission has already been reviewed.", ephemeral=True
            )
        self.stop()

    async def deny(self, interaction: discord.Interaction) -> None:
        self.review_message = interaction.message
        await interaction.response.send_modal(self.deny_modal(self))

    async def block(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        self.review_message = interaction.message
        reason = f"The uploader has been blocked from submitting {self.kind}s."
        try:
            denied = await self.deny_upload(interaction, reason, block=True)
        except commands.BadArgument as error:
            await interaction.followup.send(str(error), ephemeral=True)
            return
        if denied:
            await self.mark_denied(f"🚫 {self.kind.title()} denied. {reason}")
        else:
            await interaction.followup.send(
                "That submission has already been reviewed.", ephemeral=True
            )
        self.stop()
