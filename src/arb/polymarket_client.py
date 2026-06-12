"""Polymarket client — Gamma API and CLOB REST integration (Level 0)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import defaultdict
from typing import Any

import httpx
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import BookParams

from arb.config import SystemConfig

logger = logging.getLogger(__name__)

# Sports market types to fetch from the Gamma /markets endpoint.
SPORTS_MARKET_TYPES = (
    "moneyline", "spreads", "totals",
    "first_half_moneyline", "first_half_spreads", "first_half_totals",
)

# Polymarket uses plural/prefixed type names; normalize to Kambi convention.
_POLY_TYPE_NORMALIZE: dict[str, str] = {
    "spreads": "spread",
    "totals": "total",
    "first_half_moneyline": "moneyline_h1",
    "first_half_spreads": "spread_h1",
    "first_half_totals": "total_h1",
}

# Women's competition markers. The slug-prefix filter is the only league
# gate on the Polymarket side, and women's team names are identical to
# men's ('UConn vs Tennessee') — if a women's market ever rides a men's
# slug prefix, it would hard-link to the men's Kambi game and trade
# women's tokens against men's live scores. Reject on slug AND title.
_WOMENS_PATTERN = re.compile(r"\b(?:wnba|ncaaw|wcbb)\b|women", re.IGNORECASE)


def _looks_womens(*texts: str | None) -> bool:
    return any(t and _WOMENS_PATTERN.search(t) for t in texts)


def parse_event(raw: dict) -> dict:
    """Normalize a raw Gamma event dict.

    Parses the markets[] subarray and json.loads() the stringified
    outcomes, outcomePrices, and clobTokenIds fields in each market.
    """
    markets = []
    for m in raw.get("markets", []):
        outcomes = m.get("outcomes", "[]")
        if isinstance(outcomes, str):
            outcomes = json.loads(outcomes)

        outcome_prices = m.get("outcomePrices", "[]")
        if isinstance(outcome_prices, str):
            outcome_prices = json.loads(outcome_prices)
        outcome_prices = [float(p) for p in outcome_prices]

        clob_token_ids = m.get("clobTokenIds", "[]")
        if isinstance(clob_token_ids, str):
            clob_token_ids = json.loads(clob_token_ids)

        line_raw = m.get("line")
        line: float | None = None
        if line_raw is not None:
            try:
                line = float(line_raw)
            except (ValueError, TypeError):
                line = None

        markets.append(
            {
                "id": m.get("id"),
                "condition_id": m.get("conditionId") or m.get("condition_id"),
                "slug": m.get("slug"),
                "question": m.get("question"),
                "sports_market_type": _POLY_TYPE_NORMALIZE.get(
                    m.get("sportsMarketType") or m.get("sports_market_type") or "",
                    m.get("sportsMarketType") or m.get("sports_market_type"),
                ),
                "line": line,
                "clob_token_ids": clob_token_ids,
                "outcomes": outcomes,
                "outcome_prices": outcome_prices,
                "game_id": m.get("gameId") or m.get("game_id"),
            }
        )

    return {
        "id": raw.get("id"),
        "slug": raw.get("slug"),
        "title": raw.get("title"),
        "start_time": raw.get("startDate") or raw.get("start_time"),
        "sport": raw.get("sport"),
        "league": raw.get("league"),
        "game_status": raw.get("gameStatus") or raw.get("game_status"),
        "neg_risk": bool(raw.get("negRisk", False)),
        "spreads_main_line": raw.get("spreadsMainLine") or raw.get("spreads_main_line"),
        "totals_main_line": raw.get("totalsMainLine") or raw.get("totals_main_line"),
        "markets": markets,
    }


class PolymarketClient:
    """Fetches sports events and prices from Polymarket Gamma + CLOB APIs."""

    # Limit concurrent CLOB executor calls to avoid socket conflicts
    # and stay well under Polymarket rate limits (1,500 req/10s for books).
    _CLOB_CONCURRENCY = 5

    def __init__(self, config: SystemConfig) -> None:
        self._config = config
        self._gamma_url = config.polymarket_gamma_url.rstrip("/")
        self._http = httpx.AsyncClient(
            base_url=self._gamma_url,
            timeout=15.0,
            headers={"Accept": "application/json"},
        )
        self._clob = ClobClient(host=config.polymarket_clob_url)
        self._clob_semaphore = asyncio.Semaphore(self._CLOB_CONCURRENCY)

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._http.aclose()

    # ------------------------------------------------------------------
    # Gamma API methods
    # ------------------------------------------------------------------

    async def get_nba_events(self) -> list[dict]:
        """Fetch active NBA markets from /markets, grouped into events."""
        return await self._get_sports_markets(slug_prefix="nba-")

    async def get_ncaab_events(self) -> list[dict]:
        """Fetch active CBB markets from /markets, grouped into events."""
        return await self._get_sports_markets(slug_prefix="cbb-")

    async def get_nhl_events(self) -> list[dict]:
        """Fetch active NHL markets from /markets, grouped into events."""
        return await self._get_sports_markets(slug_prefix="nhl-")

    async def get_epl_events(self) -> list[dict]:
        """Fetch active EPL markets."""
        return await self._get_sports_markets(slug_prefix="epl-")

    async def get_laliga_events(self) -> list[dict]:
        """Fetch active La Liga markets."""
        return await self._get_sports_markets(slug_prefix="lal-")

    async def get_bundesliga_events(self) -> list[dict]:
        """Fetch active Bundesliga markets."""
        return await self._get_sports_markets(slug_prefix="bun-")

    async def get_seriea_events(self) -> list[dict]:
        """Fetch active Serie A markets."""
        return await self._get_sports_markets(slug_prefix="sea-")

    async def get_ligue1_events(self) -> list[dict]:
        """Fetch active Ligue 1 markets.

        The method was missing entirely — Ligue 1 discovery crashed (and
        before the per-league isolation, the failure was a debug-level
        no-op, so the league silently never matched). Polymarket's live
        slug conventions are mixed (country code 'fra-' vs numbered tier
        'fra1-' like bol1/chi1/fin1/mar1) — accept both; 'fra2-' (Ligue 2)
        matches neither. The per-league match-rate log will confirm next
        season.
        """
        return await self._get_sports_markets(slug_prefix=("fra-", "fra1-"))

    async def get_ucl_events(self) -> list[dict]:
        """Fetch active Champions League markets."""
        return await self._get_sports_markets(slug_prefix="ucl-")

    async def get_mls_events(self) -> list[dict]:
        """Fetch active MLS markets."""
        return await self._get_sports_markets(slug_prefix="mls-")

    async def get_ligamx_events(self) -> list[dict]:
        """Fetch active Liga MX markets."""
        return await self._get_sports_markets(slug_prefix="mex-")

    async def get_turkish_events(self) -> list[dict]:
        """Fetch active Turkish Super Lig markets."""
        return await self._get_sports_markets(slug_prefix="tur-")

    async def get_eredivisie_events(self) -> list[dict]:
        """Fetch active Eredivisie markets."""
        return await self._get_sports_markets(slug_prefix="nld-")

    async def get_portuguese_events(self) -> list[dict]:
        """Fetch active Portuguese Primeira Liga markets."""
        return await self._get_sports_markets(slug_prefix="prt-")

    async def get_danish_events(self) -> list[dict]:
        """Fetch active Danish Superliga markets."""
        return await self._get_sports_markets(slug_prefix="den-")

    async def get_brazilian_events(self) -> list[dict]:
        """Fetch active Brazilian Serie A markets."""
        return await self._get_sports_markets(slug_prefix="bra-")

    async def get_saudi_events(self) -> list[dict]:
        """Fetch active Saudi Pro League markets."""
        return await self._get_sports_markets(slug_prefix="sau-")

    async def get_kleague_events(self) -> list[dict]:
        """Fetch active K-League markets."""
        return await self._get_sports_markets(slug_prefix="kor-")

    async def get_jleague_events(self) -> list[dict]:
        """Fetch active J-League markets."""
        return await self._get_sports_markets(slug_prefix="jpn-")

    async def get_aleague_events(self) -> list[dict]:
        """Fetch active A-League markets."""
        return await self._get_sports_markets(slug_prefix="aus-")

    async def get_norwegian_events(self) -> list[dict]:
        """Fetch active Norwegian Eliteserien markets."""
        return await self._get_sports_markets(slug_prefix="nor-")

    async def get_romanian_events(self) -> list[dict]:
        """Fetch active Romanian SuperLiga markets."""
        return await self._get_sports_markets(slug_prefix="rou-")

    async def get_colombian_events(self) -> list[dict]:
        """Fetch active Colombian Primera A markets."""
        return await self._get_sports_markets(slug_prefix="col-")

    async def get_chilean_events(self) -> list[dict]:
        """Fetch active Chilean Primera Division markets."""
        return await self._get_sports_markets(slug_prefix="chl-")

    async def get_czech_events(self) -> list[dict]:
        """Fetch active Czech Fortuna Liga markets."""
        return await self._get_sports_markets(slug_prefix="cze-")

    async def get_chinese_events(self) -> list[dict]:
        """Fetch active Chinese Super League markets."""
        return await self._get_sports_markets(slug_prefix="chn-")

    async def get_moroccan_events(self) -> list[dict]:
        """Fetch active Moroccan Botola Pro markets."""
        return await self._get_sports_markets(slug_prefix="mar-")

    async def get_event(self, slug: str) -> dict | None:
        """GET /events?slug={slug} — returns first result or None."""
        data = await self._gamma_get("/events", params={"slug": slug})
        items = self._unwrap(data)
        return items[0] if items else None

    async def get_markets(
        self, tag: str, sports_market_type: str | None = None
    ) -> list[dict]:
        """GET /markets?tag={tag}&sports_market_types={type}&active=true"""
        params: dict[str, Any] = {"tag": tag, "active": "true"}
        if sports_market_type is not None:
            params["sports_market_types"] = sports_market_type
        data = await self._gamma_get("/markets", params=params)
        return self._unwrap(data)

    # ------------------------------------------------------------------
    # CLOB price methods (Level 0, sync → executor)
    # ------------------------------------------------------------------

    async def get_order_books(
        self, token_ids: list[str], retries: int = 3,
    ) -> list[dict]:
        """Batch-fetch order books via ClobClient.get_order_books().

        Returns list of dicts with token_id, bids, asks, mid_price.
        Runs in executor since py-clob-client is synchronous.
        Retries on transient errors (Windows socket conflicts with HTTP/2).
        """
        params = [BookParams(token_id=tid) for tid in token_ids]
        loop = asyncio.get_event_loop()

        last_exc: Exception | None = None
        for attempt in range(retries):
            try:
                async with self._clob_semaphore:
                    books = await loop.run_in_executor(
                        None, self._clob.get_order_books, params,
                    )
                results = []
                for book in books:
                    results.append(
                        {
                            "token_id": book.asset_id,
                            "bids": [{"price": o.price, "size": o.size} for o in book.bids],
                            "asks": [{"price": o.price, "size": o.size} for o in book.asks],
                            "mid_price": _calc_mid(book),
                        }
                    )
                return results
            except Exception as exc:
                last_exc = exc
                if attempt < retries - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    logger.debug(
                        "get_order_books retry %d/%d after %s",
                        attempt + 1, retries, exc,
                    )

        logger.warning("get_order_books failed after %d retries: %s", retries, last_exc)
        return []

    async def get_midpoint(self, token_id: str, retries: int = 3) -> float | None:
        """ClobClient.get_midpoint(token_id) — run in executor with retry."""
        loop = asyncio.get_event_loop()
        for attempt in range(retries):
            try:
                async with self._clob_semaphore:
                    result = await loop.run_in_executor(
                        None, self._clob.get_midpoint, token_id,
                    )
                if result is None:
                    return None
                return float(result)
            except (ValueError, TypeError):
                return None
            except Exception:
                if attempt < retries - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
                else:
                    return None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _get_sports_markets(self, slug_prefix: str | tuple[str, ...]) -> list[dict]:
        """Fetch active sports markets, filter by slug prefix, group into events.

        Queries ``/markets`` for each type in :data:`SPORTS_MARKET_TYPES`,
        paginates, filters by *slug_prefix* (a string or tuple of accepted
        prefixes), drops ended games, and groups markets sharing the same
        parent event slug into synthetic event dicts that
        :func:`parse_event` can consume.
        """
        if isinstance(slug_prefix, str):
            slug_prefix = (slug_prefix,)
        all_markets: list[dict] = []
        for market_type in SPORTS_MARKET_TYPES:
            offset = 0
            limit = 100
            while True:
                params: dict[str, str] = {
                    "active": "true",
                    "closed": "false",
                    "sports_market_types": market_type,
                    "limit": str(limit),
                    "offset": str(offset),
                }
                data = await self._gamma_get("/markets", params=params)
                batch = self._unwrap(data)
                all_markets.extend(batch)
                if len(batch) < limit:
                    break
                offset += limit

        # Filter by slug prefix (e.g. "nba-" or "cbb-")
        filtered = [
            m for m in all_markets
            if (m.get("slug") or "").startswith(slug_prefix)
            and not _looks_womens(m.get("slug"), m.get("question"))
        ]
        logger.debug(
            "Polymarket /markets: %d total, %d after slug filter '%s'",
            len(all_markets), len(filtered), slug_prefix,
        )

        # Group by parent event slug.  Each market contains an ``events``
        # list with one entry whose ``slug`` identifies the game (e.g.
        # ``cbb-duke-unc-2026-02-22``).  Fall back to the market-level
        # ``slug`` if the nested event is missing.
        games: dict[str, list[dict]] = defaultdict(list)
        for m in filtered:
            event_slug = _extract_event_slug(m)
            games[event_slug].append(m)

        events: list[dict] = []
        for event_slug, markets in games.items():
            # Pick a representative market for top-level fields.
            # Prefer moneyline since its question is "Team A vs. Team B".
            rep = next(
                (m for m in markets if m.get("sportsMarketType") == "moneyline"),
                markets[0],
            )
            parent = _first_event(rep)

            # Skip ended, postponed, and canceled games.
            if _is_dead_event(parent):
                continue

            title = parent.get("title") or rep.get("question", "")
            if _looks_womens(event_slug, title):
                logger.warning(
                    "Polymarket: rejected women's event under men's slug "
                    "prefix %r: %s", slug_prefix, event_slug,
                )
                continue

            events.append({
                "id": parent.get("gameId") or event_slug,
                "slug": event_slug,
                "title": parent.get("title") or rep.get("question", ""),
                "startDate": parent.get("startTime") or rep.get("gameStartTime"),
                "sport": (
                    "ice_hockey" if slug_prefix[0].startswith("nhl") else
                    "football" if slug_prefix[0].startswith((
                        "epl", "lal", "bun", "sea", "ucl",
                        "mls", "mex", "tur", "nld", "prt",
                        "den", "bra", "sau", "kor", "jpn",
                        "aus", "nor", "rou", "col", "chl",
                        "cze", "chn", "mar", "fra",
                    )) else
                    "basketball"
                ),
                "league": slug_prefix[0].rstrip("-"),
                "gameStatus": _derive_game_status(parent),
                "negRisk": rep.get("negRisk", False),
                "markets": markets,
            })

        logger.debug(
            "Polymarket: grouped into %d events (after removing ended) for '%s'",
            len(events), slug_prefix,
        )
        return events

    async def _gamma_get(self, path: str, params: dict | None = None) -> Any:
        resp = await self._http.get(path, params=params)
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _unwrap(data: Any) -> list[dict]:
        """Handle both list and {data: [...]} response envelopes."""
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and "data" in data:
            return data["data"]
        if isinstance(data, dict):
            return [data]
        return []


def _first_event(market: dict) -> dict:
    """Return the first entry from a market's nested ``events`` list, or ``{}``."""
    events = market.get("events")
    if events and isinstance(events, list):
        return events[0]
    return {}


def _extract_event_slug(market: dict) -> str:
    """Derive a grouping key from the nested event slug, falling back to market slug."""
    parent = _first_event(market)
    return parent.get("slug") or market.get("slug") or "unknown"


# Event period values that indicate a game is no longer actionable.
_DEAD_PERIODS = frozenset({"POST", "CAN", "FT", "VFT"})


def _is_dead_event(parent_event: dict) -> bool:
    """Return True if the event has ended, been canceled, or postponed."""
    if parent_event.get("ended"):
        return True
    return parent_event.get("period", "") in _DEAD_PERIODS


def _derive_game_status(parent_event: dict) -> str:
    """Map Polymarket event fields to a simple game status string."""
    if parent_event.get("ended"):
        return "ended"
    period = parent_event.get("period", "")
    if period in _DEAD_PERIODS:
        return period.lower()
    if parent_event.get("live"):
        return "live"
    return "scheduled"


def _calc_mid(book: Any) -> float | None:
    """Calculate midpoint from best bid/ask.

    CLOB returns bids ascending (worst first) and asks descending (worst first),
    so best bid = max(bids) and best ask = min(asks).
    """
    if book.bids and book.asks:
        best_bid = max(float(o.price) for o in book.bids)
        best_ask = min(float(o.price) for o in book.asks)
        return (best_bid + best_ask) / 2.0
    return None
