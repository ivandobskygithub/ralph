"""KambiClient — Offering API REST integration for basketball and hockey events."""

from __future__ import annotations

import asyncio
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
    "OVERTIME": "OT1",
    "EXTRA_TIME": "OT1",
    # Long-form period names (sent by some Kambi feeds)
    "1st Quarter": "Q1",
    "2nd Quarter": "Q2",
    "3rd Quarter": "Q3",
    "4th Quarter": "Q4",
    "1st half": "H1",
    "2nd half": "H2",
    "Overtime 1": "OT1",
    "Overtime 2": "OT2",
    "Overtime 3": "OT3",
    # Hockey periods
    "FIRST_PERIOD": "P1",
    "SECOND_PERIOD": "P2",
    "THIRD_PERIOD": "P3",
    "SHOOTOUT": "SO",
    "1st period": "P1",
    "2nd period": "P2",
    "3rd period": "P3",
    # Football (soccer) periods — mapped in football.py normalize_period()
    # since FIRST_HALF/SECOND_HALF overlap with basketball H1/H2.
    "HALF_TIME": "HT",
}

_MARKET_TYPE_MAP = {
    "moneyline": "moneyline",
    "point spread": "spread",
    "total points": "total",
    # Hockey market types
    "total goals": "total",
    "puck line": "spread",
}

# Criterion qualifiers that mark a PERIOD/SEGMENT variant of a base market
# ("Moneyline - 2nd Half", "Total Points - 4th Quarter"). Only "1st half"
# maps to a tradeable type (*_h1); everything else must become 'other' —
# the base-label split alone would type them as the full-game market, and
# align_markets' first-match-wins would pin full-game tokens to a
# wrong-period Kambi offer (every price then comes from the wrong market).
_PERIOD_QUALIFIERS = (
    "2nd half", "second half", "quarter", "1st period", "2nd period",
    "3rd period", "1st five innings", "excl", "regular time", "next ",
    "race to", "first to", "rest of",
)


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

    label_lower = criterion_label.lower()
    base_label = label_lower.split(" - ")[0]
    market_type = _MARKET_TYPE_MAP.get(base_label, "other")

    if " - 1st half" in label_lower:
        market_type = market_type + "_h1"
    elif market_type != "other" and any(q in label_lower for q in _PERIOD_QUALIFIERS):
        market_type = "other"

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
        if term in (
            "nba", "ncaab", "nhl",
            "premier_league", "la_liga", "bundesliga",
            "serie_a", "ligue_1",
            "mls", "liga_mx", "super_lig", "eredivisie",
            "primeira_liga", "superliga", "serie_a_brazil",
            "saudi_pro_league", "k_league", "j_league",
            "a_league", "eliteserien", "primera_a",
            "primera_division", "fortuna_liga",
            "chinese_super_league", "botola_pro",
        ):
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
    """Fetches basketball and hockey events and bet offers from the Kambi Offering API."""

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

    async def get_nhl_events(self) -> list[dict]:
        """GET /listView/ice_hockey/nhl/all/all/matches.json"""
        return await self._list_view("ice_hockey/nhl/all/all/matches.json")

    async def get_epl_events(self) -> list[dict]:
        """GET /listView/football/england/premier_league — EPL matches."""
        all_england = await self._list_view("football/england/all/all/matches.json")
        return [e for e in all_england
                if any(p.get("termKey") == "premier_league"
                       for p in e.get("event", {}).get("path", []))]

    async def get_laliga_events(self) -> list[dict]:
        """GET /listView/football/spain — La Liga matches."""
        all_spain = await self._list_view("football/spain/all/all/matches.json")
        return [e for e in all_spain
                if any(p.get("termKey") == "la_liga"
                       for p in e.get("event", {}).get("path", []))]

    async def get_bundesliga_events(self) -> list[dict]:
        """GET /listView/football/germany — Bundesliga matches."""
        all_germany = await self._list_view("football/germany/all/all/matches.json")
        return [e for e in all_germany
                if any(p.get("termKey") == "bundesliga"
                       for p in e.get("event", {}).get("path", []))]

    async def get_seriea_events(self) -> list[dict]:
        """GET /listView/football/italy — Serie A matches."""
        all_italy = await self._list_view("football/italy/all/all/matches.json")
        return [e for e in all_italy
                if any(p.get("termKey") == "serie_a"
                       for p in e.get("event", {}).get("path", []))]

    async def get_ligue1_events(self) -> list[dict]:
        """GET /listView/football/france — Ligue 1 matches."""
        all_france = await self._list_view("football/france/all/all/matches.json")
        return [e for e in all_france
                if any(p.get("termKey") == "ligue_1"
                       for p in e.get("event", {}).get("path", []))]

    async def get_mls_events(self) -> list[dict]:
        """GET /listView/football/usa — MLS matches."""
        all_usa = await self._list_view("football/usa/all/all/matches.json")
        return [e for e in all_usa
                if any(p.get("termKey") == "mls"
                       for p in e.get("event", {}).get("path", []))]

    async def get_ligamx_events(self) -> list[dict]:
        """GET /listView/football/mexico — Liga MX matches."""
        all_mexico = await self._list_view("football/mexico/all/all/matches.json")
        return [e for e in all_mexico
                if any(p.get("termKey") == "liga_mx"
                       for p in e.get("event", {}).get("path", []))]

    async def get_turkish_events(self) -> list[dict]:
        """GET /listView/football/turkey — Super Lig matches."""
        all_turkey = await self._list_view("football/turkey/all/all/matches.json")
        return [e for e in all_turkey
                if any(p.get("termKey") == "super_lig"
                       for p in e.get("event", {}).get("path", []))]

    async def get_eredivisie_events(self) -> list[dict]:
        """GET /listView/football/netherlands — Eredivisie matches."""
        all_nld = await self._list_view("football/netherlands/all/all/matches.json")
        return [e for e in all_nld
                if any(p.get("termKey") == "eredivisie"
                       for p in e.get("event", {}).get("path", []))]

    async def get_portuguese_events(self) -> list[dict]:
        """GET /listView/football/portugal — Primeira Liga matches."""
        all_prt = await self._list_view("football/portugal/all/all/matches.json")
        return [e for e in all_prt
                if any(p.get("termKey") == "primeira_liga"
                       for p in e.get("event", {}).get("path", []))]

    async def get_danish_events(self) -> list[dict]:
        """GET /listView/football/denmark — Superliga matches."""
        all_den = await self._list_view("football/denmark/all/all/matches.json")
        return [e for e in all_den
                if any(p.get("termKey") == "superliga"
                       for p in e.get("event", {}).get("path", []))]

    async def get_brazilian_events(self) -> list[dict]:
        """GET /listView/football/brazil — Brasileirao Serie A matches."""
        all_bra = await self._list_view("football/brazil/all/all/matches.json")
        return [e for e in all_bra
                if any(p.get("termKey") == "serie_a_brazil"
                       for p in e.get("event", {}).get("path", []))]

    async def get_saudi_events(self) -> list[dict]:
        """GET /listView/football/saudi_arabia — Saudi Pro League matches."""
        all_sau = await self._list_view(
            "football/saudi_arabia/all/all/matches.json"
        )
        return [e for e in all_sau
                if any(p.get("termKey") == "saudi_pro_league"
                       for p in e.get("event", {}).get("path", []))]

    async def get_kleague_events(self) -> list[dict]:
        """GET /listView/football/south_korea — K-League matches."""
        all_kor = await self._list_view(
            "football/south_korea/all/all/matches.json"
        )
        return [e for e in all_kor
                if any(p.get("termKey") == "k_league"
                       for p in e.get("event", {}).get("path", []))]

    async def get_jleague_events(self) -> list[dict]:
        """GET /listView/football/japan — J-League matches."""
        all_jpn = await self._list_view("football/japan/all/all/matches.json")
        return [e for e in all_jpn
                if any(p.get("termKey") == "j_league"
                       for p in e.get("event", {}).get("path", []))]

    async def get_aleague_events(self) -> list[dict]:
        """GET /listView/football/australia — A-League matches."""
        all_aus = await self._list_view(
            "football/australia/all/all/matches.json"
        )
        return [e for e in all_aus
                if any(p.get("termKey") == "a_league"
                       for p in e.get("event", {}).get("path", []))]

    async def get_norwegian_events(self) -> list[dict]:
        """GET /listView/football/norway — Eliteserien matches."""
        all_nor = await self._list_view("football/norway/all/all/matches.json")
        return [e for e in all_nor
                if any(p.get("termKey") == "eliteserien"
                       for p in e.get("event", {}).get("path", []))]

    async def get_romanian_events(self) -> list[dict]:
        """GET /listView/football/romania — SuperLiga matches."""
        all_rou = await self._list_view("football/romania/all/all/matches.json")
        return [e for e in all_rou
                if any(p.get("termKey") == "superliga"
                       for p in e.get("event", {}).get("path", []))]

    async def get_colombian_events(self) -> list[dict]:
        """GET /listView/football/colombia — Primera A matches."""
        all_col = await self._list_view(
            "football/colombia/all/all/matches.json"
        )
        return [e for e in all_col
                if any(p.get("termKey") == "primera_a"
                       for p in e.get("event", {}).get("path", []))]

    async def get_chilean_events(self) -> list[dict]:
        """GET /listView/football/chile — Primera Division matches."""
        all_chl = await self._list_view("football/chile/all/all/matches.json")
        return [e for e in all_chl
                if any(p.get("termKey") == "primera_division"
                       for p in e.get("event", {}).get("path", []))]

    async def get_czech_events(self) -> list[dict]:
        """GET /listView/football/czech_republic — Fortuna Liga matches."""
        all_cze = await self._list_view(
            "football/czech_republic/all/all/matches.json"
        )
        return [e for e in all_cze
                if any(p.get("termKey") == "fortuna_liga"
                       for p in e.get("event", {}).get("path", []))]

    async def get_chinese_events(self) -> list[dict]:
        """GET /listView/football/china — Chinese Super League matches."""
        all_chn = await self._list_view("football/china/all/all/matches.json")
        return [e for e in all_chn
                if any(p.get("termKey") == "chinese_super_league"
                       for p in e.get("event", {}).get("path", []))]

    async def get_moroccan_events(self) -> list[dict]:
        """GET /listView/football/morocco — Botola Pro matches."""
        all_mar = await self._list_view("football/morocco/all/all/matches.json")
        return [e for e in all_mar
                if any(p.get("termKey") == "botola_pro"
                       for p in e.get("event", {}).get("path", []))]

    async def get_live_football_events(self) -> list[dict]:
        """Fetch live football events across all supported leagues.

        Uses a cache to avoid hammering Kambi with 23 requests every poll.
        The cache refreshes every 30 seconds (football events don't change
        as frequently as basketball scoring).
        """
        import time
        now = time.monotonic()
        # Refresh cache every 30 seconds
        if (
            hasattr(self, "_football_cache")
            and hasattr(self, "_football_cache_time")
            and now - self._football_cache_time < 30.0
        ):
            return self._football_cache

        events = []
        fetchers = [
            self.get_epl_events, self.get_laliga_events,
            self.get_bundesliga_events, self.get_seriea_events,
            self.get_ligue1_events, self.get_mls_events,
            self.get_ligamx_events, self.get_turkish_events,
            self.get_eredivisie_events, self.get_portuguese_events,
            self.get_danish_events, self.get_brazilian_events,
            self.get_saudi_events, self.get_kleague_events,
            self.get_jleague_events, self.get_aleague_events,
            self.get_norwegian_events, self.get_romanian_events,
            self.get_colombian_events, self.get_chilean_events,
            self.get_czech_events, self.get_chinese_events,
            self.get_moroccan_events,
        ]
        failed = 0
        for fetch in fetchers:
            try:
                league_events = await fetch()
                events.extend(e for e in league_events if e.get("liveData"))
                await asyncio.sleep(0.3)  # rate limit between league fetches
            except Exception as exc:
                # Individual league failures shouldn't block others, but a
                # league silently failing for days means missed signals —
                # surface it.
                failed += 1
                logger.warning(
                    "Kambi league fetch %s failed: %s",
                    getattr(fetch, "__name__", "?"), str(exc)[:120],
                )
        if failed:
            logger.warning(
                "Kambi football sweep: %d/%d league fetches failed",
                failed, len(fetchers),
            )

        self._football_cache = events
        self._football_cache_time = now
        return events

    async def get_live_basketball_events(self) -> list[dict]:
        """Fetch live basketball events from the listView endpoints.

        Uses the working ``/listView/`` endpoints (NBA + NCAAB) instead of
        ``/event/live/open.json`` which returns 404 for some operators.
        Returns only events that have ``liveData`` (i.e. currently in-play).
        Each returned element is a full listView dict including betOffers.
        """
        nba = await self.get_nba_events()
        ncaab = await self.get_ncaab_events()
        all_events = nba + ncaab
        return [e for e in all_events if e.get("liveData")]

    async def get_live_hockey_events(self) -> list[dict]:
        """Fetch live NHL events with liveData (currently in-play)."""
        nhl = await self.get_nhl_events()
        return [e for e in nhl if e.get("liveData")]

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
