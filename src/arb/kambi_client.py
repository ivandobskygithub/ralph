"""KambiClient — Offering API REST integration for basketball events."""

from __future__ import annotations

import logging
from typing import Any

import backoff
import httpx

from arb.config import SystemConfig

logger = logging.getLogger(__name__)

_PERIOD_MAP = {
    "FIRST_QUARTER": "Q1",
    "SECOND_QUARTER": "Q2",
    "THIRD_QUARTER": "Q3",
    "FOURTH_QUARTER": "Q4",
    "FIRST_HALF": "H1",
    "SECOND_HALF": "H2",
    "OVERTIME": "OT",
    "EXTRA_TIME": "OT",
}

_MARKET_TYPE_MAP = {
    "moneyline": "moneyline",
    "point spread": "spread",
    "total points": "total",
}


def _on_backoff(details: dict) -> None:
    logger.warning(
        "Kambi API retry attempt %d after %.1fs for %s",
        details["tries"],
        details["wait"],
        details.get("args", ("?",))[0] if details.get("args") else "?",
    )


def parse_live_data(raw: dict | None) -> dict | None:
    """Extract score and clock from Kambi liveData.

    Returns None if raw is None or empty.
    """
    if not raw:
        return None

    match_clock = raw.get("matchClock", {})
    score = raw.get("score", {})

    period_raw = match_clock.get("period", "")
    period = _PERIOD_MAP.get(period_raw, period_raw)

    return {
        "period": period,
        "home_score": int(score.get("home", 0)),
        "away_score": int(score.get("away", 0)),
        "clock_minutes": int(match_clock.get("minute", 0)),
        "clock_seconds": int(match_clock.get("second", 0)),
        "clock_running": bool(match_clock.get("running", False)),
    }


def parse_bet_offer(raw: dict) -> dict:
    """Normalize a single Kambi betOffer dict."""
    criterion = raw.get("criterion", {})
    criterion_label = criterion.get("englishLabel", "")

    market_type = _MARKET_TYPE_MAP.get(criterion_label.lower().split(" - ")[0], "other")

    outcomes = []
    for o in raw.get("outcomes", []):
        odds_int = o.get("odds")
        odds_decimal = odds_int / 1000.0 if odds_int is not None else None
        implied_prob = 1.0 / odds_decimal if odds_decimal and odds_decimal > 0 else None

        line_int = o.get("line")
        line_points = line_int / 1000.0 if line_int is not None else None

        outcomes.append({
            "label": o.get("label", ""),
            "participant": o.get("participant", ""),
            "type": o.get("type", ""),
            "odds_decimal": odds_decimal,
            "implied_prob": implied_prob,
            "line_points": line_points,
        })

    return {
        "criterion_label": criterion_label,
        "market_type": market_type,
        "outcomes": outcomes,
        "suspended": bool(raw.get("suspended", False)),
        "open": bool(raw.get("open", True)),
    }


def parse_kambi_event(raw: dict) -> dict:
    """Normalize a Kambi listView element into a flat dict."""
    event = raw.get("event", {})
    paths = event.get("path", [])

    league = ""
    for p in paths:
        term = p.get("termKey", "").lower()
        if term in ("nba", "ncaab"):
            league = term
            break

    bet_offers = [parse_bet_offer(bo) for bo in raw.get("betOffers", [])]
    live_data = parse_live_data(raw.get("liveData"))

    return {
        "event_id": event.get("id"),
        "name": event.get("name", ""),
        "english_name": event.get("englishName", ""),
        "home_name": event.get("homeName", ""),
        "away_name": event.get("awayName", ""),
        "start_time": event.get("start", ""),
        "league": league,
        "live_data": live_data,
        "bet_offers": bet_offers,
    }


class KambiClient:
    """Fetches basketball events and bet offers from the Kambi Offering API."""

    def __init__(self, config: SystemConfig) -> None:
        self._base = f"{config.kambi_base_url}/{config.kambi_operator}"
        self._http: httpx.AsyncClient | None = None

    async def __aenter__(self) -> KambiClient:
        self._http = httpx.AsyncClient(
            base_url=self._base,
            timeout=15.0,
            headers={
                "Origin": "https://www.seveleven.nl",
                "Referer": "https://www.seveleven.nl/",
                "Accept": "application/json",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
            },
        )
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._http:
            await self._http.aclose()
            self._http = None

    # ------------------------------------------------------------------
    # Event listing methods
    # ------------------------------------------------------------------

    async def get_nba_events(self) -> list[dict]:
        """GET /listView/basketball/nba/all/all/matches.json"""
        return await self._list_view("basketball/nba/all/all/matches.json")

    async def get_ncaab_events(self) -> list[dict]:
        """GET /listView/basketball/ncaab/all/all/matches.json"""
        return await self._list_view("basketball/ncaab/all/all/matches.json")

    async def get_live_basketball_events(self) -> list[dict]:
        """GET /event/live/open.json — filtered to basketball events."""
        data = await self._get("/event/live/open.json", params={
            "lang": "en_US",
            "market": "US",
        })
        events = data.get("events", [])
        return [
            e for e in events
            if any(
                p.get("termKey", "").lower() == "basketball"
                for p in e.get("event", {}).get("path", [])
            )
        ]

    # ------------------------------------------------------------------
    # Bet offer fetching
    # ------------------------------------------------------------------

    async def get_bet_offers(self, event_id: int) -> list[dict]:
        """GET /betoffer/event/{event_id}.json"""
        data = await self._get(f"/betoffer/event/{event_id}.json", params={
            "lang": "en_US",
            "includeParticipants": "true",
        })
        return data.get("betOffers", [])

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _list_view(self, path_suffix: str) -> list[dict]:
        data = await self._get(f"/listView/{path_suffix}", params={
            "lang": "en_US",
            "market": "US",
            "includeParticipants": "true",
        })
        return data.get("events", [])

    @backoff.on_exception(
        backoff.expo,
        httpx.HTTPError,
        max_tries=5,
        on_backoff=_on_backoff,
    )
    async def _get(self, path: str, params: dict | None = None) -> dict:
        assert self._http is not None, "KambiClient must be used as async context manager"
        resp = await self._http.get(path, params=params)
        resp.raise_for_status()
        return resp.json()
