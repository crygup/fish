"""Shared helpers and views for player-versus-player Coin games.

The normal game views are intentionally kept separate from this module.  A
pending duel can therefore collect bids and consent before a game controller
escrows any Coins, which also makes cancelling a challenge side-effect free.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import wraps
from inspect import isawaitable
from typing import TYPE_CHECKING, Any, Awaitable, Callable, TypeVar, cast

import discord
from discord.ext import commands

from services.economy.games import MAX_WAGER_PAYOUT
from services.economy.wallet import (
    EVERYTHING_AMOUNT,
    BalanceOverflow,
    CoinAmountError,
    InsufficientFunds,
    InvalidAmount,
    parse_coin_amount,
)

if TYPE_CHECKING:
    from core import Fishie
    from extensions.context import Context

    from .connectfour import ConnectFourChallengeView, ConnectFourGame
    from .tictactoe import TicTacToeChallengeView, TicTacToeGame


DUEL_MIN_BID = 10
ACCOUNT_AGE = timedelta(days=31)

Starter = TypeVar("Starter", bound=Callable[..., Awaitable[None]])


def guard_game_start(start: Starter) -> Starter:
    """Share a per-player startup guard across the text and app entry points."""
    starting: set[tuple[int, int]] = set()

    @wraps(start)
    async def guarded(cog: Any, ctx: Context, *args: Any, **kwargs: Any) -> None:
        key = (id(cog), ctx.author.id)
        if key in starting:
            await ctx.send(
                "That game is already starting.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        starting.add(key)
        try:
            await start(cog, ctx, *args, **kwargs)
        finally:
            starting.discard(key)

    return cast(Starter, guarded)


def account_is_old_enough(
    user: discord.abc.User, *, now: datetime | None = None
) -> bool:
    """Return whether *user* has had a Discord account for at least 31 days."""

    created_at = getattr(user, "created_at", None)
    if not isinstance(created_at, datetime):
        return False
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    current = now or discord.utils.utcnow()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current - created_at >= ACCOUNT_AGE


def account_age_message(user: discord.abc.User) -> str:
    """Return a consistent, actionable account-age rejection message."""

    created_at = getattr(user, "created_at", None)
    if isinstance(created_at, datetime):
        timestamp = int(created_at.timestamp() + ACCOUNT_AGE.total_seconds())
        return (
            f"{user.mention} cannot join this duel yet; their account must be at "
            f"least 31 days old (available <t:{timestamp}:R>)."
        )
    return f"{user.mention} cannot join this duel because their account age is unavailable."


async def parse_duel_arguments(
    ctx: Context, arguments: tuple[object, ...]
) -> tuple[discord.abc.User | None, int | None]:
    """Parse a text-command duel's target and bid in either order.

    ``commands.UserConverter`` handles mentions, IDs, usernames, and display
    names.  Only one user and one integer are accepted, making malformed input
    fail before a challenge is sent.
    """

    target: discord.abc.User | None = None
    amount: int | None = None
    amount_tokens: list[str] = []
    converter = commands.UserConverter()
    for raw in arguments:
        # Hybrid command children pass an already-converted User while text
        # commands pass strings.  Preserve the converted object rather than
        # trying to feed its repr back through UserConverter.
        if isinstance(raw, discord.abc.User):
            if target is not None:
                raise commands.BadArgument("Give only one player to challenge.")
            target = raw
            continue
        value = str(raw).strip()
        if not value:
            continue
        # Keep the amount tokens together so spaced forms such as
        # ``1 hundred thousand`` survive Discord's text tokenisation.  User
        # mentions/IDs are still resolved eagerly below, preserving the
        # dynamic ``<user> <bid>`` and ``<bid> <user>`` ordering.
        try:
            number = parse_coin_amount(value)
        except CoinAmountError:
            number = None
        # Discord snowflake IDs are much larger than any practical bid. Try
        # resolving those numeric tokens as users before treating them as a
        # Coin amount, so ``ttt 123456789012345678 @user`` remains dynamic.
        if isinstance(number, int) and number >= 1_000_000_000_000:
            try:
                converted = await converter.convert(ctx, value)
            except commands.BadArgument:
                converted = None
            if converted is not None:
                if target is not None:
                    raise commands.BadArgument("Give only one player to challenge.")
                target = converted
                continue
        if number is not None:
            amount_tokens.append(value)
            continue
        if target is not None:
            amount_tokens.append(value)
            continue
        try:
            target = await converter.convert(ctx, value)
        except commands.BadArgument:
            amount_tokens.append(value)

    if amount_tokens:
        expression = " ".join(amount_tokens)
        try:
            parsed = parse_coin_amount(expression)
        except CoinAmountError as exc:
            # If this was not an amount, preserve the old useful user lookup
            # error rather than exposing an implementation parsing detail.
            raise commands.BadArgument(
                f"I couldn't find a player matching `{expression}`."
            ) from exc
        if parsed == EVERYTHING_AMOUNT:
            currency = getattr(getattr(ctx, "bot", None), "currency", None)
            get_wallet = getattr(currency, "get_wallet", None)
            if not callable(get_wallet):
                raise commands.BadArgument("Your wallet is unavailable right now.")
            wallet = await cast(Callable[[int], Awaitable[Any]], get_wallet)(
                ctx.author.id
            )
            amount = int(getattr(wallet, "balance", 0) or 0)
            if amount < DUEL_MIN_BID:
                raise commands.BadArgument(
                    f"You need at least {DUEL_MIN_BID:,} Coins to bid everything."
                )
            prompt = getattr(ctx, "prompt", None)
            if not callable(prompt):
                raise commands.BadArgument("I couldn't confirm that bid.")
            confirmed = await cast(Callable[..., Awaitable[Any]], prompt)(
                "Are you sure you want to bid everything?",
                confirm_label="Yes",
                cancel_label="No",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            if confirmed is None:
                raise commands.BadArgument("Bid cancelled.")
        else:
            amount = int(parsed)
    return target, amount


@dataclass(slots=True)
class DuelBid:
    user_id: int
    amount: int
    confirmed: bool = False


ReadyCallback = Callable[[discord.Interaction, tuple[int, int]], Awaitable[None]]
ChallengeCallback = Callable[[discord.Interaction], Awaitable[None]]
ChoiceCallback = Callable[[discord.Interaction, dict[int, str]], Awaitable[None]]
ExpireCallback = Callable[[], Awaitable[None] | None]


async def check_opponent(
    interaction: discord.Interaction, opponent: discord.abc.User
) -> bool:
    if interaction.user.id == opponent.id:
        return True
    await interaction.response.send_message(
        "Only the challenged user can answer this invitation.", ephemeral=True
    )
    return False


class DuelChallengeView(discord.ui.View):
    """Simple accept/decline prompt for an un-wagered player duel."""

    def __init__(
        self,
        ctx: Context,
        challenger: discord.abc.User,
        opponent: discord.abc.User,
        *,
        game_name: str,
        on_accept: ChallengeCallback,
    ) -> None:
        super().__init__(timeout=60)
        self.ctx = ctx
        self.challenger = challenger
        self.opponent = opponent
        self.game_name = game_name
        self.on_accept = on_accept
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await check_opponent(interaction, self.opponent)

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.success)
    async def accept(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        await self.on_accept(interaction)
        self.stop()

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.danger)
    async def decline(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        await interaction.response.edit_message(
            content=f"## {self.game_name}\nChallenge declined.",
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.stop()

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(
                    content=f"## {self.game_name}\nChallenge expired.",
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass


class DuelChoiceView(discord.ui.LayoutView):
    """Collect one choice from each participant, then resolve the duel."""

    def __init__(
        self,
        challenger: discord.abc.User,
        opponent: discord.abc.User,
        *,
        game_name: str,
        choices: tuple[str, ...],
        on_resolve: ChoiceCallback,
        accent_color: discord.Colour | int | None = None,
        on_expire: ExpireCallback | None = None,
    ) -> None:
        super().__init__(timeout=120)
        self.challenger = challenger
        self.opponent = opponent
        self.game_name = game_name
        self.on_resolve = on_resolve
        self.on_expire = on_expire
        self.wager_ids: dict[int, int] = {}
        self.resolved = False
        self.selections: dict[int, str] = {}
        self.message: discord.Message | None = None
        self.status = discord.ui.TextDisplay(self.render())
        buttons: list[discord.ui.Button] = []
        for value in choices:
            button = discord.ui.Button(
                label=value.title(), style=discord.ButtonStyle.secondary
            )

            async def callback(
                interaction: discord.Interaction, selected: str = value
            ) -> None:
                await self._choose(interaction, selected)

            button.callback = callback
            buttons.append(button)
        self.buttons = buttons
        self.container = discord.ui.Container(
            self.status,
            discord.ui.ActionRow(*buttons),
            accent_color=accent_color,
        )
        self.add_item(self.container)

    def render(self) -> str:
        def state(user: discord.abc.User) -> str:
            return (
                "Locked in their answer!"
                if user.id in self.selections
                else "thinking..."
            )

        return (
            f"## {self.game_name}\n"
            f"{self.challenger.mention}: **{state(self.challenger)}**\n"
            f"{self.opponent.mention}: **{state(self.opponent)}**"
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id in {self.challenger.id, self.opponent.id}:
            if interaction.user.id in self.selections:
                await interaction.response.send_message(
                    "You already chose for this round.", ephemeral=True
                )
                return False
            return True
        await interaction.response.send_message(
            "This player duel is not for you.", ephemeral=True
        )
        return False

    async def _choose(self, interaction: discord.Interaction, choice: str) -> None:
        if self.resolved or interaction.user.id in self.selections:
            return
        self.selections[interaction.user.id] = choice
        if len(self.selections) < 2:
            self.status.content = self.render()
            await interaction.response.edit_message(
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        self.resolved = True
        self.stop()
        for button in self.buttons:
            button.disabled = True
        try:
            await interaction.response.defer()
        finally:
            await self.on_resolve(interaction, dict(self.selections))

    async def on_timeout(self) -> None:
        if self.resolved:
            return
        self.resolved = True
        if self.on_expire is not None:
            result = self.on_expire()
            if isawaitable(result):
                await result
        for button in self.buttons:
            button.disabled = True
        self.status.content = f"## {self.game_name}\nDuel timed out."
        if self.message is not None:
            try:
                await self.message.edit(
                    view=self, allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.HTTPException:
                pass


class DuelBidModal(discord.ui.Modal, title="Place your bid"):
    amount = discord.ui.TextInput(
        label="Coin bid",
        placeholder="10 or more",
        min_length=1,
        max_length=20,
        required=True,
    )

    def __init__(self, view: "DuelBidView", user_id: int):
        super().__init__()
        self.view_ref = view
        self.user_id = user_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            parsed = parse_coin_amount(str(self.amount.value))
            if parsed == EVERYTHING_AMOUNT:
                raise CoinAmountError(
                    "Use a numeric bid here; use the command with `everything` "
                    "to confirm bidding your full wallet."
                )
            amount = int(parsed)
        except CoinAmountError as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return
        await self.view_ref.set_bid(interaction, self.user_id, amount)


class DuelBidView(discord.ui.LayoutView):
    """Collect per-player bids and explicit consent from both participants."""

    _active: dict[tuple[int, int, int], "DuelBidView"] = {}

    def __init__(
        self,
        ctx: Context,
        challenger: discord.abc.User,
        opponent: discord.abc.User,
        *,
        game_name: str,
        challenger_bid: int,
        on_ready: ReadyCallback,
    ) -> None:
        super().__init__(timeout=120)
        self.ctx = ctx
        self.challenger = challenger
        self.opponent = opponent
        self.game_name = game_name
        self.on_ready = on_ready
        self.message: discord.Message | None = None
        # Bids remain editable until both players have confirmed.  A player
        # may confirm first, but changing either bid before the second
        # confirmation must make the round require consent again.
        self.confirmation_started = False
        self.bids: dict[int, DuelBid] = {
            challenger.id: DuelBid(challenger.id, challenger_bid)
        }
        first_id, second_id = sorted((int(challenger.id), int(opponent.id)))
        self.key = (ctx.channel.id, first_id, second_id)
        self._updating = False
        self._revision = 0
        self.status = discord.ui.TextDisplay(self.content())
        self.place = discord.ui.Button(
            label="Place bid", style=discord.ButtonStyle.secondary
        )
        self.match = discord.ui.Button(
            label="Match bid", style=discord.ButtonStyle.secondary
        )
        self.confirm = discord.ui.Button(
            label="Confirm", style=discord.ButtonStyle.success, disabled=True
        )
        self.cancel = discord.ui.Button(
            label="Cancel", style=discord.ButtonStyle.danger
        )
        self.place.callback = self._place
        self.match.callback = self._match
        self.confirm.callback = self._confirm
        self.cancel.callback = self._cancel
        self.container = discord.ui.Container(
            self.status,
            discord.ui.ActionRow(self.place, self.match),
            discord.ui.ActionRow(self.confirm, self.cancel),
            accent_color=getattr(ctx.bot, "embedcolor", None),
        )
        self.add_item(self.container)

    async def open(self, interaction: discord.Interaction | None = None) -> None:
        if interaction is None:
            self.message = await self.ctx.send(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        else:
            self.message = interaction.message
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        previous = self._active.get(self.key)
        if previous is not None:
            previous.stop()
        self._active[self.key] = self

    def stop(self) -> None:
        if self._active.get(self.key) is self:
            self._active.pop(self.key)
        super().stop()

    def _can_update(self) -> bool:
        return (
            self._active.get(self.key) is self
            and not self._updating
            and not self.confirmation_started
            and not self.is_finished()
        )

    def content(self) -> str:
        challenger = self.bids.get(self.challenger.id)
        opponent = self.bids.get(self.opponent.id)
        left = f"{challenger.amount:,} Coins" if challenger else "not set"
        right = f"{opponent.amount:,} Coins" if opponent else "not set"
        # A custom bid is valid on its own; the two players do not have to
        # enter the same amount.  Each player's bid is escrowed separately
        # and the game controller settles the resulting pool.
        ready = challenger is not None and opponent is not None
        note = " Both players must confirm." if ready else ""

        # Keep the consent state visible on the prompt itself.  This is
        # deliberately an emoji prefix rather than a colour/style change so
        # it remains clear for users with colour-blindness and when the
        # Components V2 view is rendered in compact clients.
        challenger_status = "🟢" if challenger and challenger.confirmed else "🔴"
        opponent_status = "🟢" if opponent and opponent.confirmed else "🔴"
        return (
            f"## {self.game_name} · Bid\n"
            f"{challenger_status} {self.challenger.mention}: **{left}**\n"
            f"{opponent_status} {self.opponent.mention}: **{right}**\n"
            "Place a bid or match the challenger's bid."
            f"{note}"
        )

    def _refresh(self) -> None:
        self.status.content = self.content()
        challenger = self.bids.get(self.challenger.id)
        opponent = self.bids.get(self.opponent.id)
        # Keep Confirm available for any two placed bids, including custom
        # amounts that differ from the challenger's original bid.
        ready = challenger is not None and opponent is not None
        self.confirm.disabled = not ready

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id in {self.challenger.id, self.opponent.id}:
            return True
        await interaction.response.send_message(
            "This duel bid prompt is not for you.", ephemeral=True
        )
        return False

    async def _publish(self, interaction: discord.Interaction | None) -> bool:
        self._refresh()
        self._updating = True
        published = False
        try:
            if interaction is not None:
                await interaction.response.edit_message(
                    view=self, allowed_mentions=discord.AllowedMentions.none()
                )
            elif self.message is not None:
                await self.message.edit(
                    view=self, allowed_mentions=discord.AllowedMentions.none()
                )
            else:
                return False
            published = True
            return not self.is_finished()
        except discord.HTTPException:
            return False
        finally:
            self._updating = False
            # An ambiguous edit must never leave a fundable, unseen bid.
            if not published:
                self.stop()

    async def set_bid(
        self, interaction: discord.Interaction, user_id: int, amount: int
    ) -> None:
        if amount < DUEL_MIN_BID:
            await interaction.response.send_message(
                f"Bids must be at least {DUEL_MIN_BID:,} Coins.", ephemeral=True
            )
            return
        if interaction.user.id != user_id or not await self._change_bid(
            user_id, amount, interaction
        ):
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "This bid couldn't be updated.", ephemeral=True
                )

    async def _change_bid(
        self, user_id: int, amount: int, interaction: discord.Interaction | None
    ) -> bool:
        if (
            not self._can_update()
            or amount < DUEL_MIN_BID
            or user_id not in {self.challenger.id, self.opponent.id}
        ):
            return False
        for bid in self.bids.values():
            bid.confirmed = False
        self.bids[user_id] = DuelBid(user_id, amount)
        # Bind Match and Confirm to the amounts shown when they were clicked.
        self._revision += 1
        self.match.custom_id = f"match:{self.id}:{self._revision}"
        self.confirm.custom_id = f"confirm:{self.id}:{self._revision}"
        return await self._publish(interaction)

    async def set_bid_from_command(self, user_id: int, amount: int) -> bool:
        return await self._change_bid(user_id, amount, None)

    async def _place(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(DuelBidModal(self, interaction.user.id))

    async def _match(self, interaction: discord.Interaction) -> None:
        if (interaction.data or {}).get("custom_id") != self.match.custom_id:
            await interaction.response.send_message("The bids changed.", ephemeral=True)
            return
        challenger = self.bids[self.challenger.id]
        await self.set_bid(interaction, interaction.user.id, challenger.amount)

    async def _confirm(self, interaction: discord.Interaction) -> None:
        if (
            not self._can_update()
            or (interaction.data or {}).get("custom_id") != self.confirm.custom_id
        ):
            await interaction.response.send_message(
                "Check the latest bids.", ephemeral=True
            )
            return
        challenger = self.bids.get(self.challenger.id)
        opponent = self.bids.get(self.opponent.id)
        bid = self.bids.get(interaction.user.id)
        if bid is None:
            await interaction.response.send_message(
                "Place a bid before confirming.", ephemeral=True
            )
            return
        if challenger is None or opponent is None:
            await interaction.response.send_message(
                "Both players must place a bid before confirming.", ephemeral=True
            )
            return
        if challenger.amount + opponent.amount > MAX_WAGER_PAYOUT:
            await interaction.response.send_message(
                "The combined bids exceed the payout limit.", ephemeral=True
            )
            return
        bid.confirmed = True
        if not all(bid.confirmed for bid in self.bids.values()):
            await self._publish(interaction)
            return
        self.confirmation_started = True
        self.stop()
        await self.on_ready(interaction, (challenger.amount, opponent.amount))

    async def _cancel(self, interaction: discord.Interaction) -> None:
        if not self._can_update():
            await interaction.response.send_message(
                "Check the latest bids.", ephemeral=True
            )
            return
        self.stop()
        self.place.disabled = True
        self.match.disabled = True
        self.confirm.disabled = True
        self.cancel.disabled = True
        self.status.content = f"## {self.game_name} · Cancelled"
        await interaction.response.edit_message(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )

    async def on_timeout(self) -> None:
        if self._active.get(self.key) is not self:
            return
        self.stop()
        self.place.disabled = True
        self.match.disabled = True
        self.confirm.disabled = True
        self.cancel.disabled = True
        self.status.content = f"## {self.game_name} · Bid expired"
        if self.message is not None:
            try:
                await self.message.edit(
                    view=self, allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.HTTPException:
                pass

    @classmethod
    def active_for(cls, channel_id: int, user_id: int) -> "DuelBidView | None":
        for key, view in cls._active.items():
            if key[0] == channel_id and user_id in key[1:]:
                return view
        return None


async def open_board_bid(
    challenge: ConnectFourChallengeView | TicTacToeChallengeView,
    interaction: discord.Interaction,
    game_name: str,
) -> bool:
    """Replace a wagered invitation only after Discord accepts the bid view."""
    if challenge.challenger_bid is None:
        return False

    async def on_ready(ready: discord.Interaction, stakes: tuple[int, int]) -> None:
        try:
            await challenge.controller.start_user_game(
                challenge.ctx, challenge.opponent, interaction=ready, stakes=stakes
            )
        except InsufficientFunds:
            message = "Both players need enough Coins to cover their bids."
        except (InvalidAmount, BalanceOverflow, ValueError) as exc:
            message = str(exc)
        except Exception:
            challenge.controller.bot.logger.exception(
                "Failed to start wagered %s duel", game_name
            )
            message = "I couldn't start that wagered game. Please try again."
        else:
            return
        if ready.response.is_done():
            await ready.followup.send(message, ephemeral=True)
        else:
            await ready.response.send_message(message, ephemeral=True)

    bid_view = DuelBidView(
        challenge.ctx,
        challenge.ctx.author,
        challenge.opponent,
        game_name=game_name,
        challenger_bid=challenge.challenger_bid,
        on_ready=on_ready,
    )
    await bid_view.open(interaction)
    challenge.stop()
    return True


@asynccontextmanager
async def board_start[T: ConnectFourGame | TicTacToeGame](
    game: T,
    source: str,
    settle: Callable[[T, int | None], Awaitable[None]],
    remove: Callable[[T], None],
) -> AsyncIterator[None]:
    """Fund a registered board and return both bids if startup fails."""
    try:
        if game.wager_stakes:
            game.wager_ids = await game.controller.bot.currency.open_duel(
                game.wager_stakes, source=source
            )
        yield
    except (Exception, asyncio.CancelledError):
        if game.view is not None:
            game.view.stop()
            game.view = None
        try:
            if game.wager_ids:
                await settle(game, None)
        finally:
            remove(game)
        raise


class DuelBoardController:
    """Common wager validation and Discord delivery for the two board games."""

    bot: Fishie

    def _board_stakes(
        self, player_ids: tuple[int, int], stakes: tuple[int, int] | None
    ) -> tuple[dict[int, int], int]:
        if stakes is None:
            return {}, 0
        if len(stakes) != 2 or any(int(stake) <= 0 for stake in stakes):
            raise ValueError("Player wagers must be positive.")
        checker = getattr(
            getattr(self.bot, "db_cache", None), "user_currency_tracking_enabled", None
        )
        if callable(checker) and not all(checker(player) for player in player_ids):
            raise ValueError(
                "Both players must have currency tracking enabled to place a bid."
            )
        # Older boards also retain the challenger's stake as a single value.
        return {
            int(player_ids[0]): int(stakes[0]),
            int(player_ids[1]): int(stakes[1]),
        }, int(stakes[0])

    async def _send_or_edit(
        self,
        ctx: Context,
        game: ConnectFourGame | TicTacToeGame,
        view: discord.ui.LayoutView,
        interaction: discord.Interaction | None,
    ) -> None:
        if interaction is None:
            game.message = await ctx.send(
                view=view, allowed_mentions=discord.AllowedMentions.none()
            )
        else:
            game.message = await self._edit_interaction_view(interaction, view)

    async def _edit_interaction_view(
        self,
        interaction: discord.Interaction,
        view: discord.ui.LayoutView,
    ) -> discord.Message | None:
        """Edit a component response whether or not it was deferred."""

        if not interaction.response.is_done():
            await interaction.response.edit_message(
                view=view, allowed_mentions=discord.AllowedMentions.none()
            )
            return interaction.message
        if interaction.message is not None:
            return await interaction.message.edit(
                view=view, allowed_mentions=discord.AllowedMentions.none()
            )
        return await interaction.edit_original_response(
            view=view, allowed_mentions=discord.AllowedMentions.none()
        )
