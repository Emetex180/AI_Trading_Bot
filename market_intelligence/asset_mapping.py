"""Asset → currencies/entities/keywords mapping and news association.

Pure data + pure functions, no I/O (architecture §7). Keyed by registry
``Asset.name`` — broker-symbol suffixes are the existing symbol resolver's
problem, not this module's. An article matches an asset when:

* the asset name itself appears as a token in the text (``EURUSD``, ``US500``…), or
* any of the asset's asset-specific keywords appears (``gold``, ``nikkei``,
  ``dax``, ``euro``, ``yen``…).

Keyword-only matching is deliberate: typical headlines (\"Gold rallies on Fed
decision\") carry no currency code token, and the mapped keywords are
asset-distinctive by construction. A bare currency mention with no
asset-specific keyword matches nothing. Association is heuristic evidence
for later analysis — never a gate on anything.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class AssetMap:
    currencies: tuple[str, ...]
    keywords: tuple[str, ...]          # matched case-insensitively, substring
    queries: tuple[str, ...] = ()      # provider search terms (service use)


ASSET_MAP: dict[str, AssetMap] = {
    "USTEC": AssetMap(("USD",), ("nasdaq", "tech stocks", "mega-cap tech"),
                      ("Nasdaq", "US tech stocks")),
    "US500": AssetMap(("USD",), ("s&p 500", "s&p500", "wall street", "u.s. stocks", "us stocks"),
                      ("S&P 500", "US stocks")),
    "US30": AssetMap(("USD",), ("dow jones", "dow industrial"),
                     ("Dow Jones", "US stocks")),
    "GER40": AssetMap(("EUR",), ("dax", "german stocks", "frankfurt"),
                      ("DAX", "German stocks")),
    "UK100": AssetMap(("GBP",), ("ftse 100", "ftse100", "uk stocks", "british stocks"),
                      ("FTSE 100", "UK stocks")),
    "JP225": AssetMap(("JPY", "USD"), ("nikkei", "japanese stocks", "tokyo stocks"),
                      ("Nikkei", "Japanese stocks")),
    "XAUUSD": AssetMap(("USD",), ("gold", "bullion", "xau"),
                       ("gold price", "bullion")),
    "XAGUSD": AssetMap(("USD",), ("silver", "xag"),
                       ("silver price",)),
    "EURUSD": AssetMap(("EUR", "USD"), ("euro", "ecb", "european central bank"),
                       ("euro ECB", "EURUSD")),
    "GBPUSD": AssetMap(("GBP", "USD"), ("pound", "sterling", "bank of england", "boe"),
                       ("pound sterling BoE", "GBPUSD")),
    "AUDUSD": AssetMap(("AUD", "USD"), ("aussie", "australian dollar", "rba", "reserve bank of australia"),
                       ("Australian dollar RBA", "AUDUSD")),
    "NZDUSD": AssetMap(("NZD", "USD"), ("kiwi", "new zealand dollar", "rbnz", "reserve bank of new zealand"),
                       ("New Zealand dollar RBNZ", "NZDUSD")),
    "USDCAD": AssetMap(("USD", "CAD"), ("canadian dollar", "loonie", "bank of canada", "boc"),
                       ("Canadian dollar", "USDCAD")),
    "USDCHF": AssetMap(("USD", "CHF"), ("swiss franc", "snb", "swiss national bank"),
                       ("Swiss franc SNB", "USDCHF")),
    "USDJPY": AssetMap(("USD", "JPY"), ("yen", "bank of japan", "boj"),
                       ("Japanese yen BoJ", "USDJPY")),
    "EURJPY": AssetMap(("EUR", "JPY"), ("euro", "ecb", "yen", "bank of japan"),
                       ("EURJPY", "euro yen")),
    "GBPJPY": AssetMap(("GBP", "JPY"), ("pound", "sterling", "yen", "bank of japan"),
                       ("GBPJPY", "pound yen")),
}

def currencies_for(asset: str) -> tuple[str, ...]:
    mapping = ASSET_MAP.get(asset)
    return mapping.currencies if mapping else ()


def keywords_for(asset: str) -> tuple[str, ...]:
    mapping = ASSET_MAP.get(asset)
    return mapping.keywords if mapping else ()


def assets_for_currency(currency: str | None) -> tuple[str, ...]:
    """Registry assets exposed to one currency (calendar association, §7).

    Calendar events associate by currency only — no keyword guessing.
    ``None``/unknown currency associates with nothing, explicitly.
    """
    if not currency:
        return ()
    code = currency.strip().upper()
    return tuple(name for name, m in ASSET_MAP.items() if code in m.currencies)


def assets_for_currencies(currencies) -> tuple[str, ...]:
    out: list[str] = []
    for currency in currencies:
        for name in assets_for_currency(currency):
            if name not in out:
                out.append(name)
    return tuple(out)


def queries_for_assets(assets, *, limit: int = 12) -> list[str]:
    """Provider search queries covering ``assets`` (deduped, order-stable)."""
    seen: list[str] = []
    for asset in assets:
        mapping = ASSET_MAP.get(asset)
        if not mapping:
            continue
        for query in mapping.queries:
            if query not in seen:
                seen.append(query)
    return seen[:limit]


def associate(text_parts) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return (assets, currencies) an article's text associates with.

    ``text_parts`` is an iterable of strings (headline, summary, provider
    entity names…). Matching is case-insensitive. Assets are returned in
    registry order; currencies are the sorted union over matched assets.
    """
    text = " ".join(str(p) for p in text_parts if p)
    if not text.strip():
        return (), ()
    upper = text.upper()
    lower = text.lower()
    matched: list[str] = []
    currencies: set[str] = set()
    for name, mapping in ASSET_MAP.items():
        by_name = re.search(rf"\b{name}\b", upper) is not None
        by_keyword = any(kw in lower for kw in mapping.keywords)
        if by_name or by_keyword:
            matched.append(name)
            currencies.update(mapping.currencies)
    return tuple(matched), tuple(sorted(currencies))
