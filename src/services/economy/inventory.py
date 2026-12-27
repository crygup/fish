from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Any

from services.click_reef import profile as reef

from .wallet import (
    MAX_COIN_BALANCE,
    BalanceOverflow,
    CurrencyError,
    InsufficientFunds,
    InvalidAmount,
    Wallet,
    WalletService,
    _wallet,
)


class TitleAlreadyOwned(CurrencyError):
    """Raised when a user already owns an active title."""


class TitleNotOwned(CurrencyError):
    """Raised when a user selects a title they do not currently own."""


class ColorAlreadyOwned(CurrencyError):
    """Raised when a user already owns an active colour."""


class ColorNotOwned(CurrencyError):
    """Raised when a user selects a colour they do not currently own."""


class RacingEmojiAlreadyOwned(CurrencyError):
    """Raised when a user already owns an active racing emoji."""


class RacingEmojiNotOwned(CurrencyError):
    """Raised when a user selects a racing emoji they do not own."""


class RingNotOwned(CurrencyError):
    """Raised when a user selects a ring they do not own."""


class RingEquipped(CurrencyError):
    """Raised when a user tries to sell a currently equipped ring."""


@dataclass(frozen=True, slots=True)
class TitleSale:
    """Result of selling one owned title."""

    title_key: str
    text: str
    refund_amount: int
    wallet_balance: int

    def __getitem__(self, key: str) -> Any:
        if key == "wallet_balance":
            return self.wallet_balance
        if key == "refund_amount":
            return self.refund_amount
        if key == "title_key":
            return self.title_key
        if key == "text":
            return self.text
        raise KeyError(key)


@dataclass(frozen=True, slots=True)
class ColorSale:
    """Result of selling one owned colour."""

    color_key: str
    hex_value: str
    refund_amount: int
    wallet_balance: int

    def __getitem__(self, key: str) -> Any:
        if key == "wallet_balance":
            return self.wallet_balance
        if key == "refund_amount":
            return self.refund_amount
        if key == "color_key":
            return self.color_key
        if key == "hex_value":
            return self.hex_value
        raise KeyError(key)


@dataclass(frozen=True, slots=True)
class RacingEmojiSale:
    """Result of selling one owned racing emoji."""

    emoji_key: str
    display: str
    refund_amount: int
    wallet_balance: int

    def __getitem__(self, key: str) -> Any:
        if key == "emoji_key":
            return self.emoji_key
        if key == "display":
            return self.display
        if key == "refund_amount":
            return self.refund_amount
        if key == "wallet_balance":
            return self.wallet_balance
        raise KeyError(key)


@dataclass(frozen=True, slots=True)
class RingTransfer:
    """One ring unit transferred between two inventories."""

    sender_id: int
    recipient_id: int
    ring_key: str
    recipient_quantity: int
    recipient_equipped_count: int


@dataclass(frozen=True, slots=True)
class RingSale:
    """Result of selling one owned ring unit."""

    ring_key: str
    display: str
    refund_amount: int
    wallet_balance: int
    remaining_quantity: int

    def __getitem__(self, key: str) -> Any:
        if key == "ring_key":
            return self.ring_key
        if key == "display":
            return self.display
        if key == "refund_amount":
            return self.refund_amount
        if key == "wallet_balance":
            return self.wallet_balance
        if key in {"remaining_quantity", "quantity"}:
            return self.remaining_quantity
        raise KeyError(key)


async def _apply_inventory_change(
    connection: Any,
    wallet: Wallet,
    amount: int,
    *,
    source: str,
    reference_key: str,
) -> Wallet:
    """Apply a signed purchase or refund in the caller's locked transaction."""
    if not amount:
        # A one-Coin purchase sells for zero; the ledger forbids zero entries.
        return wallet
    if amount > MAX_COIN_BALANCE - wallet.balance:
        raise BalanceOverflow("This refund would exceed the wallet limit.")
    row = await connection.fetchrow(
        """UPDATE currency_wallets
           SET balance = balance + $2, updated_at = now()
           WHERE user_id = $1
           RETURNING user_id, balance""",
        wallet.user_id,
        amount,
    )
    if row is None:  # pragma: no cover - the wallet is locked.
        raise BalanceOverflow("This refund could not be applied.")
    await connection.execute(
        """INSERT INTO currency_transactions(user_id, amount, source, reference_key)
           VALUES ($1, $2, $3, $4)""",
        wallet.user_id,
        amount,
        source,
        reference_key,
    )
    return _wallet(row)


class Inventory(WalletService):
    """Purchases, sales and equipped profile items."""

    async def purchase_title(
        self,
        user_id: int,
        title_key: str,
        text: str,
        price: int,
    ) -> Wallet:
        """Debit Coins and grant a title in one transaction."""

        await self._flush_click_rewards(int(user_id))
        title_key = str(title_key).strip()
        text = str(text).strip()
        if not title_key or not text:
            raise ValueError("A title key and display text are required.")
        if price <= 0:
            raise InvalidAmount("A title price must be positive.")
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                await reef.lock_player(connection, int(user_id))
                wallet = await self._locked_wallet(connection, int(user_id))
                existing = await connection.fetchrow(
                    """
                    SELECT active
                    FROM user_titles
                    WHERE user_id = $1 AND title_key = $2
                    FOR UPDATE
                    """,
                    int(user_id),
                    title_key,
                )
                if existing is not None and bool(existing["active"]):
                    raise TitleAlreadyOwned(title_key)
                if wallet.balance < price:
                    raise InsufficientFunds(wallet.balance, price)
                has_equipped = bool(
                    await connection.fetchval(
                        """
                        SELECT EXISTS(
                            SELECT 1
                            FROM user_titles
                            WHERE user_id = $1 AND active AND equipped
                        ) OR EXISTS(
                            SELECT 1
                            FROM click_reefs
                            WHERE user_id = $1 AND state ? 'profile_title'
                        )
                        """,
                        int(user_id),
                    )
                )
                wallet = await _apply_inventory_change(
                    connection,
                    wallet,
                    -int(price),
                    source="title_purchase",
                    reference_key=f"title:{wallet.user_id}:{title_key}:{secrets.token_hex(12)}",
                )
                await connection.execute(
                    """
                    INSERT INTO user_titles(
                        user_id, title_key, text, purchase_price, active, equipped
                    ) VALUES ($1, $2, $3, $4, TRUE, $5)
                    ON CONFLICT (user_id, title_key) DO UPDATE SET
                        text = EXCLUDED.text,
                        purchase_price = EXCLUDED.purchase_price,
                        active = TRUE,
                        equipped = CASE
                            WHEN user_titles.equipped THEN TRUE
                            ELSE EXCLUDED.equipped
                        END,
                        purchased_at = now()
                    """,
                    int(user_id),
                    title_key,
                    text,
                    int(price),
                    not has_equipped,
                )
                return wallet

    async def owned_titles(self, user_id: int) -> list[Any]:
        """Return purchased titles, newest first."""

        return list(
            await self.pool.fetch(
                """
                SELECT user_id, title_key, text, purchase_price, active,
                       equipped, purchased_at
                FROM user_titles
                WHERE user_id = $1 AND active
                ORDER BY purchased_at DESC, title_key ASC
                """,
                int(user_id),
            )
        )

    async def equip_title(self, user_id: int, title_key: str) -> Any:
        """Equip one owned title and unequip the user's previous title."""

        await self._flush_click_rewards(int(user_id))
        title_key = str(title_key).strip()
        if not title_key:
            raise TitleNotOwned(title_key)
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                # Both kinds of title share one slot. Failure to validate the
                # new title rolls back any change to the previous selection.
                await reef.lock_player(connection, int(user_id))
                await connection.execute(
                    """
                    UPDATE user_titles
                    SET equipped = FALSE
                    WHERE user_id = $1 AND active AND equipped
                    """,
                    int(user_id),
                )
                if title_key.startswith(reef.PREFIX):
                    text = await reef.equip(connection, int(user_id), title_key)
                    if not text:
                        raise TitleNotOwned(title_key)
                    return {"title_key": title_key, "text": text, "equipped": True}
                await reef.unequip(connection, int(user_id))
                equipped = await connection.fetchrow(
                    """
                    UPDATE user_titles
                    SET equipped = TRUE
                    WHERE user_id = $1 AND title_key = $2 AND active
                    RETURNING user_id, title_key, text, purchase_price, active,
                              equipped, purchased_at
                    """,
                    int(user_id),
                    title_key,
                )
                if equipped is None:
                    raise TitleNotOwned(title_key)
                return equipped

    async def unequip_title(self, user_id: int) -> bool:
        """Unequip the user's current title, if one is equipped."""

        await self._flush_click_rewards(int(user_id))
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                await reef.lock_player(connection, int(user_id))
                cleared_reef = await reef.unequip(connection, int(user_id))
                row = await connection.fetchrow(
                    """
                    UPDATE user_titles
                    SET equipped = FALSE
                    WHERE user_id = $1 AND active AND equipped
                    RETURNING title_key
                    """,
                    int(user_id),
                )
                return cleared_reef or row is not None

    async def sell_title(self, user_id: int, title_key: str) -> TitleSale:
        """Deactivate one owned title and refund half its purchase price."""

        await self._flush_click_rewards(int(user_id))
        title_key = str(title_key).strip()
        if not title_key:
            raise TitleNotOwned(title_key)
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                await reef.lock_player(connection, int(user_id))
                title = await connection.fetchrow(
                    """
                    SELECT title_key, text, purchase_price, active, equipped
                    FROM user_titles
                    WHERE user_id = $1 AND title_key = $2 AND active
                    FOR UPDATE
                    """,
                    int(user_id),
                    title_key,
                )
                if title is None:
                    raise TitleNotOwned(title_key)
                purchase_price = int(title["purchase_price"])
                refund_amount = purchase_price // 2
                updated = await connection.fetchrow(
                    """
                    UPDATE user_titles
                    SET active = FALSE, equipped = FALSE
                    WHERE user_id = $1 AND title_key = $2 AND active
                    RETURNING title_key, text, purchase_price
                    """,
                    int(user_id),
                    title_key,
                )
                if updated is None:  # pragma: no cover - row is locked above.
                    raise TitleNotOwned(title_key)
                wallet = await self._locked_wallet(connection, int(user_id))
                wallet = await _apply_inventory_change(
                    connection,
                    wallet,
                    refund_amount,
                    source="title_sale",
                    reference_key=f"title-sale:{wallet.user_id}:{title_key}:{secrets.token_hex(12)}",
                )
                return TitleSale(
                    title_key=str(updated["title_key"]),
                    text=str(updated["text"]),
                    refund_amount=refund_amount,
                    wallet_balance=wallet.balance,
                )

    async def purchase_color(
        self,
        user_id: int,
        color_key: str,
        hex_value: str,
        price: int,
    ) -> Wallet:
        """Debit Coins and grant a profile colour atomically.

        ``color_key`` is a stable catalog key (``normal``, ``white``,
        ``black``, or ``custom``); the resolved hex value is stored on the
        ownership row so custom colours remain stable if catalog defaults are
        later changed.
        """

        await self._flush_click_rewards(int(user_id))
        color_key = str(color_key).strip()
        hex_value = str(hex_value).strip().upper()
        if not color_key or not hex_value:
            raise ValueError("A colour key and hex value are required.")
        if price <= 0:
            raise InvalidAmount("A colour price must be positive.")
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                offer = await connection.fetchrow(
                    "SELECT enabled, price, hex_value FROM color_catalog WHERE color_key = $1 FOR SHARE",
                    color_key,
                )
                if offer is None or not offer["enabled"]:
                    raise InvalidAmount("That colour is not currently available.")
                if offer["price"] != price:
                    raise InvalidAmount(
                        "That colour's price changed. Please try again."
                    )
                if color_key != "custom":
                    hex_value = offer["hex_value"]
                wallet = await self._locked_wallet(connection, int(user_id))
                existing = await connection.fetchrow(
                    """
                    SELECT active
                    FROM user_colors
                    WHERE user_id = $1 AND color_key = $2
                    FOR UPDATE
                    """,
                    int(user_id),
                    color_key,
                )
                if existing is not None and bool(existing["active"]):
                    raise ColorAlreadyOwned(color_key)
                if wallet.balance < price:
                    raise InsufficientFunds(wallet.balance, price)
                has_equipped = bool(
                    await connection.fetchval(
                        """
                        SELECT EXISTS(
                            SELECT 1
                            FROM user_colors
                            WHERE user_id = $1 AND active AND equipped
                        )
                        """,
                        int(user_id),
                    )
                )
                wallet = await _apply_inventory_change(
                    connection,
                    wallet,
                    -int(price),
                    source="color_purchase",
                    reference_key=f"color:{wallet.user_id}:{color_key}:{secrets.token_hex(12)}",
                )
                await connection.execute(
                    """
                    INSERT INTO user_colors(
                        user_id, color_key, hex_value, purchase_price,
                        active, equipped
                    ) VALUES ($1, $2, $3, $4, TRUE, $5)
                    ON CONFLICT (user_id, color_key) DO UPDATE SET
                        hex_value = EXCLUDED.hex_value,
                        purchase_price = EXCLUDED.purchase_price,
                        active = TRUE,
                        equipped = CASE
                            WHEN user_colors.equipped THEN TRUE
                            ELSE EXCLUDED.equipped
                        END,
                        purchased_at = now()
                    """,
                    int(user_id),
                    color_key,
                    hex_value,
                    int(price),
                    not has_equipped,
                )
                return wallet

    async def purchase_custom_color(
        self, user_id: int, hex_value: str, price: int = 25_000
    ) -> Wallet:
        """Purchase the user's custom colour using the catalog custom key."""

        return await self.purchase_color(user_id, "custom", hex_value, price)

    async def owned_colors(self, user_id: int) -> list[Any]:
        """Return all active colours owned by a user, newest first."""

        return list(
            await self.pool.fetch(
                """
                SELECT user_id, color_key, hex_value, purchase_price,
                       active, equipped, purchased_at
                FROM user_colors
                WHERE user_id = $1 AND active
                ORDER BY purchased_at DESC, color_key ASC
                """,
                int(user_id),
            )
        )

    async def equip_color(
        self, user_id: int, color_key: str, hex_value: str | None = None
    ) -> Any:
        """Equip one owned colour and optionally update a custom colour."""

        await self._flush_click_rewards(int(user_id))
        color_key = str(color_key).strip()
        if not color_key:
            raise ColorNotOwned(color_key)
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                color = await connection.fetchrow(
                    """
                    SELECT user_id, color_key, hex_value, purchase_price,
                           active, equipped, purchased_at
                    FROM user_colors
                    WHERE user_id = $1 AND color_key = $2 AND active
                    FOR UPDATE
                    """,
                    int(user_id),
                    color_key,
                )
                if color is None:
                    raise ColorNotOwned(color_key)
                if hex_value is not None:
                    hex_value = str(hex_value).strip().upper()
                    await connection.execute(
                        """
                        UPDATE user_colors
                        SET hex_value = $3
                        WHERE user_id = $1 AND color_key = $2 AND active
                        """,
                        int(user_id),
                        color_key,
                        hex_value,
                    )
                await connection.execute(
                    """
                    UPDATE user_colors
                    SET equipped = FALSE
                    WHERE user_id = $1 AND active AND equipped
                    """,
                    int(user_id),
                )
                equipped = await connection.fetchrow(
                    """
                    UPDATE user_colors
                    SET equipped = TRUE
                    WHERE user_id = $1 AND color_key = $2 AND active
                    RETURNING user_id, color_key, hex_value, purchase_price,
                              active, equipped, purchased_at
                    """,
                    int(user_id),
                    color_key,
                )
                if equipped is None:  # pragma: no cover - row is locked above.
                    raise ColorNotOwned(color_key)
                return equipped

    async def unequip_color(self, user_id: int) -> bool:
        """Unequip the user's current colour, if one is equipped."""

        await self._flush_click_rewards(int(user_id))
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    UPDATE user_colors
                    SET equipped = FALSE
                    WHERE user_id = $1 AND active AND equipped
                    RETURNING color_key
                    """,
                    int(user_id),
                )
                return row is not None

    async def sell_color(self, user_id: int, color_key: str) -> ColorSale:
        """Deactivate one owned colour and refund half its purchase price."""

        await self._flush_click_rewards(int(user_id))
        color_key = str(color_key).strip()
        if not color_key:
            raise ColorNotOwned(color_key)
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                color = await connection.fetchrow(
                    """
                    SELECT color_key, hex_value, purchase_price, active, equipped
                    FROM user_colors
                    WHERE user_id = $1 AND color_key = $2 AND active
                    FOR UPDATE
                    """,
                    int(user_id),
                    color_key,
                )
                if color is None:
                    raise ColorNotOwned(color_key)
                purchase_price = int(color["purchase_price"])
                refund_amount = purchase_price // 2
                updated = await connection.fetchrow(
                    """
                    UPDATE user_colors
                    SET active = FALSE, equipped = FALSE
                    WHERE user_id = $1 AND color_key = $2 AND active
                    RETURNING color_key, hex_value, purchase_price
                    """,
                    int(user_id),
                    color_key,
                )
                if updated is None:  # pragma: no cover - row is locked above.
                    raise ColorNotOwned(color_key)
                wallet = await self._locked_wallet(connection, int(user_id))
                wallet = await _apply_inventory_change(
                    connection,
                    wallet,
                    refund_amount,
                    source="color_sale",
                    reference_key=f"color-sale:{wallet.user_id}:{color_key}:{secrets.token_hex(12)}",
                )
                return ColorSale(
                    color_key=str(updated["color_key"]),
                    hex_value=str(updated["hex_value"]),
                    refund_amount=refund_amount,
                    wallet_balance=wallet.balance,
                )

    async def purchase_racing_emoji(
        self,
        user_id: int,
        emoji_key: str,
        emoji_name: str,
        emoji_id: int | None,
        unicode: bool,
        animated: bool,
        display: str,
        category: str,
        price: int,
        guild_id: int | None = None,
    ) -> Wallet:
        """Purchase a racing emoji and make it active atomically.

        Racing emojis are user-defined (including arbitrary Unicode and
        server custom emojis), so unlike badges they do not have a finite
        catalog row.  ``emoji_key`` is the stable identity supplied by the
        command: the exact Unicode sequence for Unicode emojis or
        ``custom:<emoji id>`` for custom emojis.
        """

        await self._flush_click_rewards(int(user_id))
        values = {
            "emoji_key": str(emoji_key).strip(),
            "emoji_name": str(emoji_name).strip(),
            "display": str(display).strip(),
            "category": str(category).strip(),
        }
        if not all(values.values()):
            raise ValueError("A racing emoji identity and display are required.")
        if price <= 0:
            raise InvalidAmount("A racing emoji price must be positive.")
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                wallet = await self._locked_wallet(connection, int(user_id))
                existing = await connection.fetchrow(
                    """
                    SELECT active
                    FROM user_racing_emojis
                    WHERE user_id = $1 AND emoji_key = $2
                    FOR UPDATE
                    """,
                    int(user_id),
                    values["emoji_key"],
                )
                if existing is not None and bool(existing["active"]):
                    raise RacingEmojiAlreadyOwned(values["emoji_key"])
                if wallet.balance < price:
                    raise InsufficientFunds(wallet.balance, price)
                wallet = await _apply_inventory_change(
                    connection,
                    wallet,
                    -int(price),
                    source="racing_emoji_purchase",
                    reference_key=f"racing-emoji:{wallet.user_id}:{values['emoji_key']}:{secrets.token_hex(12)}",
                )
                has_equipped = bool(
                    await connection.fetchval(
                        """
                        SELECT EXISTS(
                            SELECT 1
                            FROM user_racing_emojis
                            WHERE user_id = $1 AND active AND equipped
                        )
                        """,
                        int(user_id),
                    )
                )
                await connection.execute(
                    """
                    INSERT INTO user_racing_emojis(
                        user_id, emoji_key, emoji_name, emoji_id, unicode,
                        animated, display, category, purchase_price,
                        purchase_guild_id, active, equipped
                    ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,TRUE,$11)
                    ON CONFLICT (user_id, emoji_key) DO UPDATE SET
                        emoji_name = EXCLUDED.emoji_name,
                        emoji_id = EXCLUDED.emoji_id,
                        unicode = EXCLUDED.unicode,
                        animated = EXCLUDED.animated,
                        display = EXCLUDED.display,
                        category = EXCLUDED.category,
                        purchase_price = EXCLUDED.purchase_price,
                        purchase_guild_id = EXCLUDED.purchase_guild_id,
                        active = TRUE,
                        equipped = CASE
                            WHEN user_racing_emojis.equipped THEN TRUE
                            ELSE EXCLUDED.equipped
                        END,
                        purchased_at = now()
                    """,
                    int(user_id),
                    values["emoji_key"],
                    values["emoji_name"],
                    emoji_id,
                    bool(unicode),
                    bool(animated),
                    values["display"],
                    values["category"],
                    int(price),
                    guild_id,
                    not has_equipped,
                )
                return wallet

    async def ring_catalog(self, *, enabled_only: bool = False) -> list[Any]:
        """Return rings in the shop catalog, ordered by price then name."""

        where = "WHERE enabled" if enabled_only else ""
        return list(
            await self.pool.fetch(f"""
                SELECT ring_key, display_name, emoji_name, emoji_id, unicode,
                       animated, display, price, enabled, created_at
                FROM ring_catalog
                {where}
                ORDER BY price DESC, display_name ASC
                """)
        )

    async def purchase_ring(self, user_id: int, ring_key: str, price: int) -> Wallet:
        """Debit Coins and add one unit to a stackable ring inventory."""

        await self._flush_click_rewards(int(user_id))
        ring_key = str(ring_key).strip()
        if not ring_key:
            raise RingNotOwned(ring_key)
        if int(price) <= 0:
            raise InvalidAmount("A ring price must be positive.")
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                catalog = await connection.fetchrow(
                    """
                    SELECT ring_key, price, enabled
                    FROM ring_catalog
                    WHERE ring_key = $1
                    FOR SHARE
                    """,
                    ring_key,
                )
                if catalog is None or not bool(catalog["enabled"]):
                    raise RingNotOwned(ring_key)
                catalog_price = int(catalog["price"])
                if catalog_price != int(price):
                    # Never trust a stale command-side price when debiting a
                    # wallet. The database catalog is authoritative.
                    price = catalog_price
                wallet = await self._locked_wallet(connection, int(user_id))
                if wallet.balance < int(price):
                    raise InsufficientFunds(wallet.balance, int(price))
                wallet = await _apply_inventory_change(
                    connection,
                    wallet,
                    -int(price),
                    source="ring_purchase",
                    reference_key=f"ring:{wallet.user_id}:{ring_key}:{secrets.token_hex(12)}",
                )
                await connection.execute(
                    """
                    INSERT INTO user_rings(
                        user_id, ring_key, quantity, equipped_count
                    ) VALUES ($1, $2, 1, 0)
                    ON CONFLICT (user_id, ring_key) DO UPDATE SET
                        quantity = user_rings.quantity + 1,
                        updated_at = now()
                    """,
                    int(user_id),
                    ring_key,
                )
                return wallet

    async def owned_rings(self, user_id: int) -> list[Any]:
        """Return a user's positive ring stacks with catalog metadata."""

        return list(
            await self.pool.fetch(
                """
                SELECT rings.user_id, rings.ring_key, rings.quantity,
                       rings.equipped_count, rings.purchased_at, rings.updated_at,
                       catalog.display_name, catalog.emoji_name, catalog.emoji_id,
                       catalog.unicode, catalog.animated, catalog.display,
                       catalog.price, catalog.enabled
                FROM user_rings AS rings
                JOIN ring_catalog AS catalog USING (ring_key)
                WHERE rings.user_id = $1 AND rings.quantity > 0
                ORDER BY rings.updated_at DESC, catalog.display_name ASC
                """,
                int(user_id),
            )
        )

    async def sell_ring(self, user_id: int, ring_key: str) -> RingSale:
        """Sell one owned ring unit for half its purchase price.

        A ring that is currently equipped cannot be sold.  This also covers
        the ring automatically equipped for a marriage, which must remain in
        the user's inventory until the marriage ends.
        """

        await self._flush_click_rewards(int(user_id))
        ring_key = str(ring_key).strip()
        if not ring_key:
            raise RingNotOwned(ring_key)
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                ring = await connection.fetchrow(
                    """
                    SELECT rings.ring_key, catalog.display, rings.quantity,
                           rings.equipped_count, catalog.price
                    FROM user_rings AS rings
                    JOIN ring_catalog AS catalog USING (ring_key)
                    WHERE rings.user_id = $1 AND rings.ring_key = $2
                      AND rings.quantity > 0
                    FOR UPDATE
                    """,
                    int(user_id),
                    ring_key,
                )
                if ring is None:
                    raise RingNotOwned(ring_key)
                if int(ring["equipped_count"] or 0) > 0:
                    raise RingEquipped(ring_key)
                refund_amount = int(ring["price"]) // 2
                updated = await connection.fetchrow(
                    """
                    UPDATE user_rings
                    SET quantity = quantity - 1, updated_at = now()
                    WHERE user_id = $1 AND ring_key = $2
                      AND quantity > 0 AND equipped_count = 0
                    RETURNING ring_key, quantity
                    """,
                    int(user_id),
                    ring_key,
                )
                if updated is None:  # pragma: no cover - row is locked above.
                    raise RingEquipped(ring_key)
                wallet = await self._locked_wallet(connection, int(user_id))
                wallet = await _apply_inventory_change(
                    connection,
                    wallet,
                    refund_amount,
                    source="ring_sale",
                    reference_key=f"ring-sale:{wallet.user_id}:{ring_key}:{secrets.token_hex(12)}",
                )
                return RingSale(
                    ring_key=str(updated["ring_key"]),
                    display=str(ring["display"]),
                    refund_amount=refund_amount,
                    wallet_balance=wallet.balance,
                    remaining_quantity=int(updated["quantity"]),
                )

    async def equip_ring(self, user_id: int, ring_key: str) -> Any:
        """Equip one unit of an owned ring stack.

        Marriage eligibility is a social rule and is deliberately checked at
        the command/service boundary before this inventory mutation. Keeping
        this operation generic lets proposal acceptance equip the transferred
        ring in the same transaction as the marriage update.
        """

        await self._flush_click_rewards(int(user_id))
        ring_key = str(ring_key).strip()
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                owned = await connection.fetchrow(
                    """
                    SELECT quantity
                    FROM user_rings
                    WHERE user_id = $1 AND ring_key = $2 AND quantity > 0
                    FOR UPDATE
                    """,
                    int(user_id),
                    ring_key,
                )
                if owned is None:
                    raise RingNotOwned(ring_key)
                await connection.execute(
                    """
                    UPDATE user_rings
                    SET equipped_count = 0, updated_at = now()
                    WHERE user_id = $1 AND equipped_count > 0
                    """,
                    int(user_id),
                )
                equipped = await connection.fetchrow(
                    """
                    UPDATE user_rings
                    SET equipped_count = 1, updated_at = now()
                    WHERE user_id = $1 AND ring_key = $2 AND quantity > 0
                    RETURNING user_id, ring_key, quantity, equipped_count,
                              purchased_at, updated_at
                    """,
                    int(user_id),
                    ring_key,
                )
                if equipped is None:  # pragma: no cover - row is locked above.
                    raise RingNotOwned(ring_key)
                return equipped

    async def unequip_ring(self, user_id: int) -> bool:
        """Unequip a user's current ring without changing ownership."""

        async with self.pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    UPDATE user_rings
                    SET equipped_count = 0, updated_at = now()
                    WHERE user_id = $1 AND equipped_count > 0
                    RETURNING ring_key
                    """,
                    int(user_id),
                )
                return row is not None

    async def transfer_ring(
        self,
        sender_id: int,
        recipient_id: int,
        ring_key: str,
        *,
        equip_recipient: bool = True,
    ) -> RingTransfer:
        """Atomically transfer one ring unit, optionally equipping it.

        Proposal acceptance uses this after confirming that the sender owns at
        least two rings overall. The database locks inventories in stable user
        order so simultaneous proposals cannot duplicate a ring.
        """

        sender_id = int(sender_id)
        recipient_id = int(recipient_id)
        ring_key = str(ring_key).strip()
        if sender_id == recipient_id or not ring_key:
            raise RingNotOwned(ring_key)
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                # Wallet rows are guaranteed before inserting a recipient's
                # first inventory row. Locking in ID order prevents deadlocks.
                for user_id in sorted((sender_id, recipient_id)):
                    await self._locked_wallet(connection, user_id)
                sender = await connection.fetchrow(
                    """
                    SELECT quantity, equipped_count
                    FROM user_rings
                    WHERE user_id = $1 AND ring_key = $2 AND quantity > 0
                    FOR UPDATE
                    """,
                    sender_id,
                    ring_key,
                )
                if sender is None:
                    raise RingNotOwned(ring_key)
                new_sender_quantity = int(sender["quantity"]) - 1
                new_sender_equipped = min(
                    int(sender["equipped_count"]), new_sender_quantity
                )
                await connection.execute(
                    """
                    UPDATE user_rings
                    SET quantity = $3, equipped_count = $4, updated_at = now()
                    WHERE user_id = $1 AND ring_key = $2
                    """,
                    sender_id,
                    ring_key,
                    new_sender_quantity,
                    new_sender_equipped,
                )
                if equip_recipient:
                    await connection.execute(
                        """
                        UPDATE user_rings
                        SET equipped_count = 0, updated_at = now()
                        WHERE user_id = $1 AND equipped_count > 0
                        """,
                        recipient_id,
                    )
                recipient = await connection.fetchrow(
                    """
                    INSERT INTO user_rings(
                        user_id, ring_key, quantity, equipped_count
                    ) VALUES ($1, $2, 1, $3)
                    ON CONFLICT (user_id, ring_key) DO UPDATE SET
                        quantity = user_rings.quantity + 1,
                        equipped_count = CASE
                            WHEN $3 > 0 THEN 1
                            ELSE user_rings.equipped_count
                        END,
                        updated_at = now()
                    RETURNING quantity, equipped_count
                    """,
                    recipient_id,
                    ring_key,
                    1 if equip_recipient else 0,
                )
                return RingTransfer(
                    sender_id=sender_id,
                    recipient_id=recipient_id,
                    ring_key=ring_key,
                    recipient_quantity=int(recipient["quantity"]),
                    recipient_equipped_count=int(recipient["equipped_count"]),
                )

    async def owned_racing_emojis(self, user_id: int) -> list[Any]:
        """Return all active racing emojis owned by a user."""

        return list(
            await self.pool.fetch(
                """
                SELECT user_id, emoji_key, emoji_name, emoji_id, unicode,
                       animated, display, category, purchase_price,
                       purchase_guild_id, active, equipped, purchased_at
                FROM user_racing_emojis
                WHERE user_id = $1 AND active
                ORDER BY purchased_at DESC, emoji_key ASC
                """,
                int(user_id),
            )
        )

    async def equipped_racing_emoji(self, user_id: int) -> Any | None:
        """Return a user's equipped racing emoji, if they have one."""

        return await self.pool.fetchrow(
            """
            SELECT user_id, emoji_key, emoji_name, emoji_id, unicode,
                   animated, display, category, purchase_price,
                   purchase_guild_id, active, equipped, purchased_at
            FROM user_racing_emojis
            WHERE user_id = $1 AND active AND equipped
            LIMIT 1
            """,
            int(user_id),
        )

    async def equip_racing_emoji(self, user_id: int, emoji_key: str) -> Any:
        """Equip one owned racing emoji and unequip the previous one."""

        await self._flush_click_rewards(int(user_id))
        emoji_key = str(emoji_key).strip()
        if not emoji_key:
            raise RacingEmojiNotOwned(emoji_key)
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                owned = await connection.fetchrow(
                    """
                    SELECT user_id, emoji_key, emoji_name, emoji_id, unicode,
                           animated, display, category, purchase_price,
                           purchase_guild_id, active, equipped, purchased_at
                    FROM user_racing_emojis
                    WHERE user_id = $1 AND emoji_key = $2 AND active
                    FOR UPDATE
                    """,
                    int(user_id),
                    emoji_key,
                )
                if owned is None:
                    raise RacingEmojiNotOwned(emoji_key)
                await connection.execute(
                    """
                    UPDATE user_racing_emojis
                    SET equipped = FALSE
                    WHERE user_id = $1 AND active AND equipped
                    """,
                    int(user_id),
                )
                equipped = await connection.fetchrow(
                    """
                    UPDATE user_racing_emojis
                    SET equipped = TRUE
                    WHERE user_id = $1 AND emoji_key = $2 AND active
                    RETURNING user_id, emoji_key, emoji_name, emoji_id, unicode,
                              animated, display, category, purchase_price,
                              purchase_guild_id, active, equipped, purchased_at
                    """,
                    int(user_id),
                    emoji_key,
                )
                if equipped is None:  # pragma: no cover - row locked above.
                    raise RacingEmojiNotOwned(emoji_key)
                return equipped

    async def unequip_racing_emoji(self, user_id: int) -> bool:
        """Unequip a user's current racing emoji, if one is equipped."""

        async with self.pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    UPDATE user_racing_emojis
                    SET equipped = FALSE
                    WHERE user_id = $1 AND active AND equipped
                    RETURNING emoji_key
                    """,
                    int(user_id),
                )
                return row is not None

    async def sell_racing_emoji(self, user_id: int, emoji_key: str) -> RacingEmojiSale:
        """Deactivate one racing emoji and refund half its purchase price."""

        await self._flush_click_rewards(int(user_id))
        emoji_key = str(emoji_key).strip()
        if not emoji_key:
            raise RacingEmojiNotOwned(emoji_key)
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    SELECT emoji_key, display, purchase_price
                    FROM user_racing_emojis
                    WHERE user_id = $1 AND emoji_key = $2 AND active
                    FOR UPDATE
                    """,
                    int(user_id),
                    emoji_key,
                )
                if row is None:
                    raise RacingEmojiNotOwned(emoji_key)
                purchase_price = int(row["purchase_price"])
                refund_amount = purchase_price // 2
                updated = await connection.fetchrow(
                    """
                    UPDATE user_racing_emojis
                    SET active = FALSE, equipped = FALSE
                    WHERE user_id = $1 AND emoji_key = $2 AND active
                    RETURNING emoji_key, display
                    """,
                    int(user_id),
                    emoji_key,
                )
                if updated is None:  # pragma: no cover - row is locked above.
                    raise RacingEmojiNotOwned(emoji_key)
                wallet = await self._locked_wallet(connection, int(user_id))
                wallet = await _apply_inventory_change(
                    connection,
                    wallet,
                    refund_amount,
                    source="racing_emoji_sale",
                    reference_key=f"racing-emoji-sale:{wallet.user_id}:{emoji_key}:{secrets.token_hex(12)}",
                )
                return RacingEmojiSale(
                    emoji_key=str(updated["emoji_key"]),
                    display=str(updated["display"]),
                    refund_amount=refund_amount,
                    wallet_balance=wallet.balance,
                )
