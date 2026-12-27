from __future__ import annotations

import asyncio
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Literal

import pycountry
from cachetools import TTLCache

ConversionKind = Literal["currency", "measurement"]
UnitCategory = Literal["length", "speed", "time", "temperature", "mass", "volume"]

_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_FRACTION = re.compile(
    r"(?:(?P<whole>\d+)\s+)?(?P<num>\d+)\s*/\s*(?P<den>\d+)"
    r"|(?P<mixed>\d*)\s*(?P<vulgar>[¼½¾⅓⅔⅕⅖⅗⅘⅙⅚⅛⅜⅝⅞])"
)
_CURRENCY_SYMBOLS = {
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "¥": "JPY",
    "₹": "INR",
    "₽": "RUB",
    "₩": "KRW",
    "₺": "TRY",
    "₫": "VND",
    "₪": "ILS",
    "₴": "UAH",
    "฿": "THB",
    "₱": "PHP",
    "₦": "NGN",
    "₡": "CRC",
    "₲": "PYG",
}
_ROBUX_ALIASES = frozenset({"robux", "rbx", "robucks"})
_VBUCKS_ALIASES = frozenset({"vbucks", "vbuck"})
_CRYPTO_IDS = {
    "BTC": "bitcoin",
    "LTC": "litecoin",
    "ETH": "ethereum",
    "DOGE": "dogecoin",
    "TRUMP": "official-trump",
}
_CRYPTO_ALIASES = {
    "bitcoin": "BTC",
    "btc": "BTC",
    "xbt": "BTC",
    "litecoin": "LTC",
    "ltc": "LTC",
    "ethereum": "ETH",
    "ether": "ETH",
    "eth": "ETH",
    "dogecoin": "DOGE",
    "doge": "DOGE",
    "trump": "TRUMP",
    "officialtrump": "TRUMP",
}
# These are common stock symbols. Keeping the list explicit avoids treating
# measurement abbreviations such as ``m`` or ``lb`` as stock tickers.
_STOCK_ALIASES = {
    "tsla": "TSLA",
    "tesla": "TSLA",
    "aapl": "AAPL",
    "apple": "AAPL",
    "msft": "MSFT",
    "microsoft": "MSFT",
    "nvda": "NVDA",
    "nvidia": "NVDA",
    "amzn": "AMZN",
    "amazon": "AMZN",
    "googl": "GOOGL",
    "google": "GOOGL",
    "meta": "META",
    "spy": "SPY",
    "qqq": "QQQ",
    "gme": "GME",
    "amc": "AMC",
}
# These are retail-value estimates. Virtual-currency prices vary by region,
# platform, and package, so results involving either currency are approximate.
ROBUX_PER_USD = 80.0
VBUCKS_PER_USD = 800.0 / 8.99
# Roblox's current standard DevEx rate for Earned Robux.
DEVEX_USD_PER_ROBUX = 0.0038
# Currency rates are slow-moving and can be reused across command invocations.
_CURRENCY_RATE_CACHE: TTLCache[str, dict[str, float]] = TTLCache[str, dict[str, float]](
    maxsize=64, ttl=12 * 60 * 60
)
_MARKET_PRICE_CACHE: TTLCache[str, float] = TTLCache[str, float](
    maxsize=128, ttl=12 * 60 * 60
)


def _normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def _build_currency_aliases() -> dict[str, str]:
    # Symbols are handled before normalization; normalizing them all yields "".
    aliases: dict[str, str] = {}
    for currency in pycountry.currencies:
        code = getattr(currency, "alpha_3", None)
        name = getattr(currency, "name", None)
        if not isinstance(code, str) or not isinstance(name, str):
            continue
        aliases[_normalize(code)] = code
        aliases[_normalize(name)] = code

        # pycountry generally stores the singular display name, while users
        # commonly ask for a plural form such as "Argentine pesos". Add the
        # common plural alongside the canonical name without changing names
        # whose final word is not a currency unit.
        final_word = name.casefold().split()[-1]
        pluralizable = {
            "cent",
            "dollar",
            "dinar",
            "dirham",
            "dong",
            "euro",
            "franc",
            "gourde",
            "guarani",
            "krona",
            "krone",
            "lek",
            "lira",
            "metical",
            "naira",
            "peso",
            "pound",
            "real",
            "riyal",
            "ruble",
            "rupee",
            "shilling",
            "sol",
            "som",
            "taka",
            "tenge",
            "won",
            "yen",
            "yuan",
        }
        if final_word in pluralizable:
            aliases[_normalize(f"{name}s")] = code
        elif final_word.endswith("s"):
            aliases[_normalize(name[:-1])] = code

    aliases.update(
        {
            "buck": "USD",
            "bucks": "USD",
            "dollar": "USD",
            "dollars": "USD",
            "usdollar": "USD",
            "usdollars": "USD",
            "pound": "GBP",
            "pounds": "GBP",
            "sterling": "GBP",
            "syrianlira": "SYP",
            "syrianliras": "SYP",
            "quid": "GBP",
            "euro": "EUR",
            "euros": "EUR",
            "yen": "JPY",
            "yuan": "CNY",
            "renminbi": "CNY",
            "rupee": "INR",
            "rupees": "INR",
            "rubles": "RUB",
            "ruble": "RUB",
            "won": "KRW",
            "franc": "CHF",
            "francs": "CHF",
            "peso": "MXN",
            "pesos": "MXN",
            # "Argentine" is the canonical country adjective in pycountry,
            # but "Argentinian pesos" is a common user-facing spelling.
            "argentinianpeso": "ARS",
            "argentinianpesos": "ARS",
        }
    )
    aliases.update(
        {
            _normalize(alias): code
            for alias, code in {**_CRYPTO_ALIASES, **_STOCK_ALIASES}.items()
        }
    )
    return aliases


CURRENCY_ALIASES = _build_currency_aliases()


@dataclass(frozen=True, slots=True)
class Unit:
    category: UnitCategory
    factor: float
    label: str

    def label_for(self, amount: float) -> str:
        if abs(amount) > 1 and self.label.endswith((" cup", "fathom", "furlong")):
            return self.label + "s"
        return self.label


UNIT_ALIASES: dict[str, tuple[Unit, ...]] = {}


def _unit_key(value: str) -> str:
    # Keep m/s distinct from ms, and µm (also typed μm or um) distinct from m.
    return _normalize(value.casefold().replace("μ", "u").replace("/", "per"))


def _unit_candidates(value: str | None) -> tuple[Unit, ...]:
    if not value:
        return ()
    return UNIT_ALIASES.get(_unit_key(value), ())


def _matching_units(
    sources: tuple[Unit, ...], targets: tuple[Unit, ...]
) -> tuple[Unit, Unit] | None:
    for source in sources:
        for target in targets:
            if source.category == target.category:
                return source, target
    return None


def _register_unit(
    category: UnitCategory,
    factor: float,
    label: str,
    *names: str,
) -> None:
    definition = Unit(category, factor, label)
    for key in {_unit_key(name) for name in (label, *names)}:
        UNIT_ALIASES[key] = (*UNIT_ALIASES.get(key, ()), definition)


_register_unit(
    "length", 1e-9, "nm", "nanometer", "nanometers", "nanometre", "nanometres"
)
_register_unit(
    "length",
    1e-6,
    "µm",
    "micron",
    "microns",
    "micrometer",
    "micrometers",
    "micrometre",
    "micrometres",
)
_register_unit(
    "length",
    0.001,
    "mm",
    "millimeter",
    "millimeters",
    "millimetre",
    "millimetres",
)
_register_unit(
    "length", 0.01, "cm", "centimeter", "centimeters", "centimetre", "centimetres"
)
_register_unit(
    "length", 0.1, "dm", "decimeter", "decimeters", "decimetre", "decimetres"
)
_register_unit("length", 1.0, "m", "meter", "meters", "metre", "metres")
_register_unit(
    "length", 1000.0, "km", "kms", "kilometer", "kilometers", "kilometre", "kilometres"
)
_register_unit("length", 0.0254, "in", "inch", "inches")
_register_unit("length", 0.3048, "ft", "foot", "feet")
_register_unit("length", 0.9144, "yd", "yds", "yard", "yards")
_register_unit("length", 1.8288, "fathom", "fathoms")
_register_unit("length", 201.168, "furlong", "furlongs")
_register_unit("length", 1609.344, "mi", "mile", "miles")
_register_unit("length", 1852.0, "nmi", "nautical mile", "nautical miles")
_register_unit("length", 9_460_730_472_580_800.0, "ly", "light year", "light years")

_register_unit("time", 0.001, "ms", "millisecond", "milliseconds")
_register_unit("time", 1.0, "s", "sec", "secs", "second", "seconds")
_register_unit("time", 60.0, "min", "m", "mins", "minute", "minutes")
_register_unit("time", 3600.0, "h", "hr", "hrs", "hour", "hours")
_register_unit("time", 86400.0, "day", "d", "days")
_register_unit("time", 604800.0, "week", "w", "weeks")
_register_unit("time", 2592000.0, "month", "mo", "months")
_register_unit("time", 31536000.0, "year", "yr", "years")
_register_unit("temperature", 1.0, "°C", "c", "°c", "celsius")
_register_unit("temperature", 1.0, "°F", "f", "°f", "fahrenheit")
_register_unit("temperature", 1.0, "K", "k", "kelvin")
_register_unit("mass", 0.001, "mg", "milligram", "milligrams")
_register_unit("mass", 1.0, "g", "gram", "grams")
_register_unit("mass", 1000.0, "kg", "kilogram", "kilograms")
_register_unit("mass", 28.349523125, "oz", "ounce", "ounces")
_register_unit("mass", 453.59237, "lb", "lbs", "pound", "pounds")
_register_unit("mass", 6350.29318, "st", "stone", "stones")
_register_unit("mass", 1_000_000.0, "t", "tonne", "tonnes", "metric ton", "metric tons")
_register_unit("mass", 907_184.74, "ton", "tons", "short ton", "short tons")


class ConversionError(ValueError):
    """A conversion was recognized but could not be completed."""


def _unit_for(value: str, category: UnitCategory) -> Unit:
    for unit in _unit_candidates(value):
        if unit.category == category:
            return unit
    raise ConversionError(f"Unsupported {category} unit: {value}")


def _register_speed(length: str, duration: str, label: str, *names: str) -> None:
    """Reuse the distance and time units for both 'km/hr' and 'kilometres per hour'."""
    distance = _unit_for(length, "length")
    time = _unit_for(duration, "time")
    lengths = [name for name, units in UNIT_ALIASES.items() if distance in units]
    times = [name for name, units in UNIT_ALIASES.items() if time in units]
    _register_unit(
        "speed",
        distance.factor / time.factor,
        label,
        *names,
        *(f"{left}/{right}" for left in lengths for right in times),
    )


_register_speed("m", "s", "m/s", "mps")
_register_speed("km", "h", "km/h", "kmh", "kph", "kmph")
_register_speed("mi", "h", "mph")
_register_speed("nmi", "h", "kn", "kt", "kts", "knot", "knots")
_register_speed("ft", "s", "ft/s", "fps")
_register_speed("cm", "s", "cm/s")
_register_speed("km", "s", "km/s")
_register_speed("mi", "s", "mi/s")


# Volume factors are in millilitres. Unqualified measures are US customary.
# An ounce alone is a mass; volume requires an explicit fluid ounce.
_register_unit(
    "volume", 1.0, "mL", "milliliter", "milliliters", "millilitre", "millilitres", "cc"
)
_register_unit(
    "volume", 10.0, "cL", "centiliter", "centiliters", "centilitre", "centilitres"
)
_register_unit(
    "volume", 100.0, "dL", "deciliter", "deciliters", "decilitre", "decilitres"
)
_register_unit(
    "volume", 1000.0, "L", "liter", "liters", "litre", "litres", "ltr", "ltrs"
)


def _register_cooking_unit(
    label: str,
    *names: str,
    us: int,
    imperial: int | None = None,
    metric: int | None = None,
) -> None:
    """Use subdivisions per gallon for US and imperial, mL for metric."""
    aliases = (label, *names)
    _register_unit(
        "volume",
        3785.411784 / us,
        f"US {label}",
        *aliases,
        *(f"US {name}" for name in names),
    )
    if imperial:
        _register_unit(
            "volume",
            4546.09 / imperial,
            f"UK {label}",
            *(
                f"{prefix} {name}"
                for prefix in ("UK", "imperial", "imp")
                for name in aliases
            ),
        )
    if metric:
        _register_unit(
            "volume", metric, f"metric {label}", *(f"metric {name}" for name in names)
        )


_register_cooking_unit("tsp", "tsps", "teaspoon", "teaspoons", us=768, metric=5)
_register_cooking_unit(
    "tbsp", "tbs", "tbsps", "tablespoon", "tablespoons", us=256, metric=15
)
_register_cooking_unit(
    "fl oz",
    "fl ozs",
    "fl ounce",
    "fl ounces",
    "fluid oz",
    "fluid ounce",
    "fluid ounces",
    us=128,
    imperial=160,
)
_register_cooking_unit("cup", "cups", us=16, imperial=16, metric=250)
_register_cooking_unit("pt", "pts", "pint", "pints", us=8, imperial=8)
_register_cooking_unit("qt", "qts", "quart", "quarts", us=4, imperial=4)
_register_cooking_unit("gal", "gals", "gallon", "gallons", us=1, imperial=1)


@dataclass(frozen=True, slots=True)
class ConversionRequest:
    amount: float
    source: str
    target: str
    kind: ConversionKind
    source_label: str
    devex: bool = False


def _currency_code(value: str | None) -> str | None:
    if not value:
        return None
    if value in _CURRENCY_SYMBOLS:
        return _CURRENCY_SYMBOLS[value]
    normalized = _normalize(value)
    if (
        normalized.startswith(("old", "new"))
        and CURRENCY_ALIASES.get(normalized[3:]) == "SYP"
    ):
        return "old SYP" if normalized.startswith("old") else "SYP"
    if normalized in _ROBUX_ALIASES:
        return "ROBUX"
    if normalized in _VBUCKS_ALIASES:
        return "VBUCKS"
    return CURRENCY_ALIASES.get(normalized)


def _market_kind(code: str) -> Literal["crypto", "stock"] | None:
    if code in _CRYPTO_IDS:
        return "crypto"
    if code in set(_STOCK_ALIASES.values()):
        return "stock"
    return None


def _default_temperature_target(value: str | None) -> str | None:
    """Return the implicit Celsius/Fahrenheit counterpart for a bare value."""

    if not value:
        return None
    normalized = _normalize(value)
    if normalized in {"f", "fahrenheit"}:
        return "celsius"
    if normalized in {"c", "celsius"}:
        return "fahrenheit"
    return None


def _split_expression(rest: str) -> tuple[str | None, str | None]:
    rest = rest.strip()
    if not rest:
        return None, None
    # "in" is both a separator and the abbreviation for inches.
    keyword = re.search(r"\b(?:to|into|as)\b", rest, re.IGNORECASE)
    if not keyword:
        keyword = re.search(r"(?<=\s)in(?=\s)", rest, re.IGNORECASE)
    if keyword:
        left = rest[: keyword.start()].strip()
        right = rest[keyword.end() :].strip()
        return left or None, right or None

    if _currency_code(rest) or _unit_candidates(rest):
        return None, rest
    parts = rest.split()
    if len(parts) < 2:
        return None, parts[0] if parts else None
    for i in range(1, min(len(parts), 6)):
        left, right = " ".join(parts[:i]), " ".join(parts[i:])
        if (_currency_code(left) and _currency_code(right)) or (
            _unit_candidates(left) and _unit_candidates(right)
        ):
            return left, right
    return parts[0], " ".join(parts[1:])


def _parse_height(expression: str) -> ConversionRequest | None:
    match = re.fullmatch(
        rf"\s*({_NUMBER})\s*['′]\s*({_NUMBER})\s*(?:[\"″]|in(?:ches)?)?\s*(?:to|into|in|as)?\s*([A-Za-z]+)\s*",
        expression,
        re.IGNORECASE,
    )
    if not match:
        return None
    feet = float(match.group(1))
    inches = float(match.group(2))
    target = match.group(3)
    target_units = _unit_candidates(target)
    length_targets = [unit for unit in target_units if unit.category == "length"]
    if not length_targets:
        return None
    return ConversionRequest(
        amount=feet * 0.3048 + inches * 0.0254,
        source="m",
        target=target,
        kind="measurement",
        source_label=f"{feet:g}′{inches:g}″",
    )


def parse_conversion_expression(expression: str) -> ConversionRequest | None:
    """Parse a currency or measurement expression without touching media URLs."""

    expression = expression.strip()
    if (
        not expression
        or "http://" in expression.casefold()
        or "https://" in expression.casefold()
    ):
        return None
    height = _parse_height(expression)
    if height:
        return height

    # Accept thousands separators only in properly grouped amounts.
    expression = re.sub(
        r"(?<![\d,.])\d{1,3}(?:,\d{3})+(?![\d,])",
        lambda match: match[0].replace(",", ""),
        expression,
        count=1,
    )
    if "," in expression:
        return None
    # Accept both "1 1/2 cups" and "1½ cups", preserving the recipe quantity.
    fraction = _FRACTION.match(expression)
    if fraction:
        if fraction["vulgar"]:
            amount = float(fraction["mixed"] or 0) + unicodedata.numeric(
                fraction["vulgar"]
            )
        else:
            denominator = float(fraction["den"])
            if not denominator or not math.isfinite(denominator):
                return None
            amount = (
                float(fraction["whole"] or 0) + float(fraction["num"]) / denominator
            )
        symbol = None
        rest = expression[fraction.end() :].strip()
    else:
        amount_match = re.match(
            rf"(?P<symbol>[$€£¥₹₽₩₺₫₪₴฿₱₦₡₲])?\s*(?P<amount>{_NUMBER})(?P<rest>.*)$",
            expression,
        )
        if not amount_match:
            return None
        amount = float(amount_match.group("amount"))
        symbol = amount_match.group("symbol")
        rest = amount_match.group("rest").strip()
    if not math.isfinite(amount):
        return None
    if symbol:
        # With a currency symbol, "in" in "$22 in euros" can't mean inches.
        rest = re.sub(r"^in\s+", "", rest, flags=re.IGNORECASE)
    source_raw, target_raw = _split_expression(rest)
    # A compact temperature such as ``100f`` (or ``100 f``) has no explicit
    # destination.  Make the common Fahrenheit/Celsius pair a useful default;
    # Kelvin and all other destinations still require an explicit target such
    # as ``100f to kelvin``.
    if source_raw is None and target_raw is not None:
        implicit_target = _default_temperature_target(target_raw)
        if implicit_target is not None:
            source_raw, target_raw = target_raw, implicit_target
    devex = False
    if target_raw:
        target_parts = target_raw.split()
        if any(_normalize(part) == "devex" for part in target_parts):
            devex = True
            target_parts = [
                part for part in target_parts if _normalize(part) != "devex"
            ]
            target_raw = " ".join(target_parts) or "robux"
    inferred_source = _currency_code(symbol)
    if inferred_source and source_raw is None:
        source_raw = inferred_source

    target_currency = _currency_code(target_raw)
    source_currency = _currency_code(source_raw)
    source_units = _unit_candidates(source_raw)
    target_units = _unit_candidates(target_raw)

    # "cup to pounds" is a recipe, not a Cuban peso exchange. Explicit
    # currency codes (CUP to GBP) still work in either direction.
    if (
        source_units
        and target_units
        and any(
            {a.category, b.category} == {"mass", "volume"}
            for a in source_units
            for b in target_units
        )
        and "CUP" not in (source_raw, target_raw)
    ):
        return None

    # A bare asset expression such as ``1btc`` or ``100 robux`` is a request
    # to value that asset in USD. Keep explicit ``to`` expressions unchanged.
    if target_currency and source_raw is None:
        if devex and target_currency == "ROBUX":
            source_currency = target_currency
        else:
            source_currency, target_currency = target_currency, "USD"

    if target_currency and source_currency and not fraction:
        return ConversionRequest(
            amount=amount,
            source=source_currency,
            target=target_currency,
            kind="currency",
            source_label=source_raw or source_currency,
            devex=devex,
        )

    pair = _matching_units(source_units, target_units)
    if pair is None:
        return None
    source_unit, target_unit = pair
    quantity = fraction[0] if fraction else _format_number(amount, source_unit)
    return ConversionRequest(
        amount=amount,
        source=source_raw or source_unit.label,
        target=target_raw or target_unit.label,
        kind="measurement",
        source_label=f"{quantity} {source_unit.label_for(amount)}",
    )


def _format_number(value: float, unit: Unit | None = None) -> str:
    if not math.isfinite(value):
        raise ConversionError("That number is too large.")
    if 0 < abs(value) < 0.000001:
        return f"{value:.6g}"
    if abs(value - round(value)) < 1e-9:
        return f"{int(round(value)):,}"
    # Keep small recipe fractions like 1 tbsp = 0.0625 cup useful.
    small = 1 if unit and unit.category in {"volume", "speed"} else 0.01
    if 0 < abs(value) < small:
        return f"{value:,.6f}".rstrip("0").rstrip(".")
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def _temperature_to_celsius(value: float, label: str) -> float:
    normalized = _normalize(label)
    if normalized in {"f", "fahrenheit"}:
        return (value - 32.0) * 5.0 / 9.0
    if normalized in {"k", "kelvin"}:
        return value - 273.15
    return value


def _celsius_to_temperature(value: float, label: str) -> float:
    normalized = _normalize(label)
    if normalized in {"f", "fahrenheit"}:
        return value * 9.0 / 5.0 + 32.0
    if normalized in {"k", "kelvin"}:
        return value + 273.15
    return value


async def _currency_rates(ctx: Any, base: str) -> dict[str, float]:
    try:
        return dict(_CURRENCY_RATE_CACHE[base])
    except KeyError:
        pass

    try:
        async with asyncio.timeout(10):
            async with ctx.session.get(
                f"https://open.er-api.com/v6/latest/{base}"
            ) as response:
                if response.status != 200:
                    raise ConversionError("The currency rate service is unavailable.")
                data = await response.json(content_type=None)
    except ConversionError:
        raise
    except Exception as error:
        raise ConversionError("The currency rate service is unavailable.") from error

    if not isinstance(data, dict) or data.get("result") != "success":
        raise ConversionError("The currency rate service is unavailable.")
    rates = data.get("rates")
    if not isinstance(rates, dict):
        raise ConversionError("The currency rate service returned no rates.")
    parsed = {
        str(code): float(rate)
        for code, rate in rates.items()
        if isinstance(code, str)
        and type(rate) in (int, float)
        and math.isfinite(rate)
        and rate > 0
    }
    parsed[base] = 1.0
    _CURRENCY_RATE_CACHE[base] = parsed
    return parsed


async def _market_json(
    ctx: Any,
    url: str,
    *,
    params: dict[str, str] | None = None,
) -> Any:
    try:
        async with asyncio.timeout(10):
            async with ctx.session.get(
                url,
                params=params,
                headers={"User-Agent": "Fishie currency converter"},
            ) as response:
                if response.status != 200:
                    raise ConversionError("The market price service is unavailable.")
                return await response.json(content_type=None)
    except ConversionError:
        raise
    except Exception as error:
        raise ConversionError("The market price service is unavailable.") from error


async def _market_price_usd(ctx: Any, code: str) -> float:
    cache_key = f"market:{code}"
    try:
        return _MARKET_PRICE_CACHE[cache_key]
    except KeyError:
        pass

    market_kind = _market_kind(code)
    if market_kind == "crypto":
        coin_id = _CRYPTO_IDS[code]
        data = await _market_json(
            ctx,
            "https://api.coingecko.com/api/v3/simple/price",
            params={"ids": coin_id, "vs_currencies": "usd"},
        )
        value = data.get(coin_id, {}).get("usd") if isinstance(data, dict) else None
    elif market_kind == "stock":
        if not re.fullmatch(r"[A-Z]{1,5}", code):
            raise ConversionError(f"Unsupported stock symbol: {code}")
        data = await _market_json(
            ctx,
            f"https://query1.finance.yahoo.com/v8/finance/chart/{code}",
            params={"range": "1d", "interval": "1d"},
        )
        try:
            meta = data["chart"]["result"][0]["meta"]
            value = meta.get("regularMarketPrice") or meta.get("chartPreviousClose")
        except (KeyError, IndexError, TypeError):
            value = None
    else:
        raise ConversionError(f"Unsupported market asset: {code}")

    if value is None or isinstance(value, bool):
        raise ConversionError(f"No USD price was found for {code}.")
    try:
        price = float(str(value))
    except (TypeError, ValueError) as error:
        raise ConversionError(f"No USD price was found for {code}.") from error
    if not math.isfinite(price) or price <= 0:
        raise ConversionError(f"No USD price was found for {code}.")
    _MARKET_PRICE_CACHE[cache_key] = price
    return price


async def _to_usd(ctx: Any, amount: float, currency: str) -> float:
    if currency == "USD":
        return amount
    if currency == "ROBUX":
        return amount / ROBUX_PER_USD
    if currency == "VBUCKS":
        return amount / VBUCKS_PER_USD
    if _market_kind(currency) is not None:
        return amount * await _market_price_usd(ctx, currency)
    if currency == "old SYP":
        amount /= 100
        currency = "SYP"
    rates = await _currency_rates(ctx, "USD")
    usd_rate = rates.get(currency)
    if usd_rate is None:
        raise ConversionError(f"Unsupported currency: {currency}")
    return amount / usd_rate


async def _from_usd(ctx: Any, amount: float, currency: str) -> float:
    if currency == "USD":
        return amount
    if currency == "ROBUX":
        return amount * ROBUX_PER_USD
    if currency == "VBUCKS":
        return amount * VBUCKS_PER_USD
    if _market_kind(currency) is not None:
        return amount / await _market_price_usd(ctx, currency)
    rates = await _currency_rates(ctx, "USD")
    target_rate = rates.get("SYP" if currency == "old SYP" else currency)
    if target_rate is None:
        raise ConversionError(f"Unsupported currency: {currency}")
    return amount * target_rate * (100 if currency == "old SYP" else 1)


async def convert_request(ctx: Any, request: ConversionRequest) -> str:
    if request.kind == "currency":
        source = request.source
        target = request.target
        if source == target and not request.devex:
            value = f"{_format_number(request.amount)} {source}"
            return f"{value} = {value}"
        if {source, target} == {"old SYP", "SYP"}:
            converted = (
                request.amount * 100 if source == "SYP" else request.amount / 100
            )
            return f"{_format_number(request.amount)} {source} = {_format_number(converted)} {target}"
        usd = await _to_usd(ctx, request.amount, source)
        if request.devex:
            if target != "ROBUX":
                raise ConversionError("DevEx can only be calculated from Robux.")
            robux = usd * ROBUX_PER_USD
            converted = robux * DEVEX_USD_PER_ROBUX
            if source == "ROBUX":
                return (
                    f"{_format_number(request.amount)} ROBUX → "
                    f"${_format_number(converted)} DevEx"
                )
            return (
                f"{_format_number(request.amount)} {source} → "
                f"{_format_number(robux)} ROBUX → "
                f"${_format_number(converted)} DevEx"
            )

        converted = await _from_usd(ctx, usd, target)
        separator = (
            "≈"
            if {source, target} & {"ROBUX", "VBUCKS", "SYP", "old SYP"}
            or _market_kind(source) is not None
            or _market_kind(target) is not None
            else "="
        )
        return (
            f"{_format_number(request.amount)} {source} {separator} "
            f"{_format_number(converted)} {target}"
        )

    pair = _matching_units(
        _unit_candidates(request.source), _unit_candidates(request.target)
    )
    if pair is None:
        raise ConversionError("Those units cannot be converted to each other.")
    source_unit, target_unit = pair

    if source_unit.category == "temperature":
        converted = _celsius_to_temperature(
            _temperature_to_celsius(request.amount, request.source), target_unit.label
        )
    else:
        converted = request.amount * source_unit.factor / target_unit.factor
    return f"{request.source_label} = {_format_number(converted, target_unit)} {target_unit.label_for(converted)}"


def conversion_candidate(expression: str) -> bool:
    """Return whether an expression looks like a value conversion."""

    if "http://" in expression.casefold() or "https://" in expression.casefold():
        return False
    return bool(
        _FRACTION.match(expression.lstrip())
        or re.match(rf"^\s*(?:[$€£¥₹₽₩₺₫₪₴฿₱₦₡₲]\s*)?{_NUMBER}", expression)
    )
