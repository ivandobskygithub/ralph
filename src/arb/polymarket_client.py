"""Polymarket client — Gamma API and CLOB REST integration (Level 0)."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import BookParams

from arb.config import SystemConfig

logger = logging.getLogger(__name__)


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
                "sports_market_type": m.get("sportsMarketType") or m.get("sports_market_type"),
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
    """Fetches basketball events and prices from Polymarket Gamma + CLOB APIs."""

    def __init__(self, config: SystemConfig) -> None:
        self._config = config
        self._gamma_url = config.polymarket_gamma_url.rstrip("/")
        self._http = httpx.AsyncClient(
            base_url=self._gamma_url,
            timeout=15.0,
            headers={"Accept": "application/json"},
        )
        self._clob = ClobClient(host=config.polymarket_clob_url)

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._http.aclose()

    # ------------------------------------------------------------------
    # Gamma API methods
    # ------------------------------------------------------------------

    async def get_nba_events(self) -> list[dict]:
        """GET /events?tag=nba&active=true&closed=false"""
        return await self._get_events(tag="nba")

    async def get_ncaab_events(self) -> list[dict]:
        """GET /events?tag=ncaab&active=true&closed=false"""
        return await self._get_events(tag="ncaab")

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

    async def get_order_books(self, token_ids: list[str]) -> list[dict]:
        """Batch-fetch order books via ClobClient.get_order_books().

        Returns list of dicts with token_id, bids, asks, mid_price.
        Runs in executor since py-clob-client is synchronous.
        """
        params = [BookParams(token_id=tid) for tid in token_ids]
        loop = asyncio.get_event_loop()
        books = await loop.run_in_executor(None, self._clob.get_order_books, params)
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

    async def get_midpoint(self, token_id: str) -> float | None:
        """ClobClient.get_midpoint(token_id) — run in executor."""
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, self._clob.get_midpoint, token_id)
        if result is None:
            return None
        try:
            return float(result)
        except (ValueError, TypeError):
            return None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _get_events(self, tag: str) -> list[dict]:
        params = {"tag": tag, "active": "true", "closed": "false"}
        data = await self._gamma_get("/events", params=params)
        return self._unwrap(data)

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


def _calc_mid(book: Any) -> float | None:
    """Calculate midpoint from best bid/ask."""
    if book.bids and book.asks:
        best_bid = float(book.bids[0].price)
        best_ask = float(book.asks[0].price)
        return (best_bid + best_ask) / 2.0
    return None
