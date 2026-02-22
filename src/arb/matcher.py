"""GameMatcher — deterministic cross-platform event and market alignment."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytz
from dateutil import parser as dtparser

if TYPE_CHECKING:
    from arb.registry import TeamRegistry
    from arb.store import StateStore

logger = logging.getLogger(__name__)

EASTERN = pytz.timezone("America/New_York")


def utc_to_et_date(iso_str: str) -> str:
    """Parse ISO 8601 UTC string to US Eastern date as YYYY-MM-DD."""
    dt = dtparser.isoparse(iso_str)
    et = dt.astimezone(EASTERN)
    return et.strftime("%Y-%m-%d")


def make_game_key(date_et: str, canonical_a: str, canonical_b: str) -> str:
    """Return '{date_et}|{sorted_team_a}|{sorted_team_b}'."""
    teams = sorted([canonical_a, canonical_b])
    return f"{date_et}|{teams[0]}|{teams[1]}"


def extract_poly_teams(
    event: dict, registry: TeamRegistry
) -> tuple[str, str] | None:
    """Extract canonical team pair from Polymarket event title ('A vs B')."""
    title = event.get("title", "")
    parts = title.split(" vs ")
    if len(parts) != 2:
        return None
    a = registry.normalize(parts[0].strip())
    b = registry.normalize(parts[1].strip())
    if a is None or b is None:
        return None
    return (a, b)


def extract_kambi_teams(
    event: dict, registry: TeamRegistry
) -> tuple[str, str] | None:
    """Extract canonical team pair from Kambi event (home_name, away_name)."""
    home = registry.normalize(event.get("home_name", ""))
    away = registry.normalize(event.get("away_name", ""))
    if home is None or away is None:
        return None
    return (home, away)


class GameMatcher:
    """Matches Polymarket events to Kambi events and persists alignments."""

    def __init__(self, registry: TeamRegistry, store: StateStore) -> None:
        self.registry = registry
        self.store = store

    def build_poly_index(self, poly_events: list[dict]) -> dict[str, dict]:
        """Build game_key -> poly_event index."""
        index: dict[str, dict] = {}
        for event in poly_events:
            teams = extract_poly_teams(event, self.registry)
            if teams is None:
                logger.debug("Polymarket event skipped (team lookup failed): %s", event.get("title"))
                continue
            date_et = utc_to_et_date(event["start_time"])
            key = make_game_key(date_et, teams[0], teams[1])
            index[key] = event
        return index

    def build_kambi_index(self, kambi_events: list[dict]) -> dict[str, dict]:
        """Build game_key -> kambi_event index."""
        index: dict[str, dict] = {}
        for event in kambi_events:
            teams = extract_kambi_teams(event, self.registry)
            if teams is None:
                logger.debug("Kambi event skipped (team lookup failed): %s", event.get("english_name"))
                continue
            date_et = utc_to_et_date(event["start_time"])
            key = make_game_key(date_et, teams[0], teams[1])
            index[key] = event
        return index

    def align_markets(
        self,
        poly_markets: list[dict],
        kambi_bet_offers: list[dict],
    ) -> list[dict]:
        """Match individual markets by type and line value."""
        results: list[dict] = []
        for pm in poly_markets:
            pm_type = pm.get("sports_market_type")
            pm_line = pm.get("line")
            matched_offer = None
            for offer in kambi_bet_offers:
                if offer.get("market_type") != pm_type:
                    continue
                # For moneyline, no line comparison needed
                if pm_type == "moneyline":
                    matched_offer = offer
                    break
                # For spread/total, match on line value
                if pm_line is not None:
                    for outcome in offer.get("outcomes", []):
                        if outcome.get("line_points") is not None and abs(outcome["line_points"] - pm_line) < 0.01:
                            matched_offer = offer
                            break
                if matched_offer is not None:
                    break
            if matched_offer is not None:
                results.append({"poly_market": pm, "kambi_bet_offer": matched_offer})
            else:
                results.append({"poly_market": pm})
        return results

    async def match_and_persist(
        self,
        poly_events: list[dict],
        kambi_events: list[dict],
        league: str,
    ) -> list[dict]:
        """Match events across platforms and persist to store."""
        poly_index = self.build_poly_index(poly_events)
        kambi_index = self.build_kambi_index(kambi_events)

        # Log unmatched
        poly_only = set(poly_index) - set(kambi_index)
        kambi_only = set(kambi_index) - set(poly_index)
        for key in poly_only:
            logger.debug("Polymarket-only (no Kambi match): %s", key)
        for key in kambi_only:
            logger.debug("Kambi-only (no Polymarket match): %s", key)

        matched_keys = set(poly_index) & set(kambi_index)
        results: list[dict] = []

        for key in sorted(matched_keys):
            poly_event = poly_index[key]
            kambi_event = kambi_index[key]

            # Extract canonical teams from the key
            _date, team_a, team_b = key.split("|")

            # Upsert market row
            market_id = await self.store.upsert_market(
                game_key=key,
                league=league,
                polymarket_event_id=poly_event.get("id"),
                polymarket_event_slug=poly_event.get("slug"),
                kambi_event_id=kambi_event.get("event_id"),
                home_team_canonical=team_a,
                away_team_canonical=team_b,
                game_start_time=poly_event.get("start_time"),
                status=poly_event.get("game_status", "scheduled"),
            )

            # Align submarkets
            poly_markets = poly_event.get("markets", [])
            kambi_offers = kambi_event.get("bet_offers", [])
            alignments = self.align_markets(poly_markets, kambi_offers)

            token_count = 0
            for alignment in alignments:
                pm = alignment["poly_market"]
                token_fields: dict = {
                    "condition_id": pm.get("condition_id"),
                    "clob_token_id_yes": pm["clob_token_ids"][0] if pm.get("clob_token_ids") else None,
                    "clob_token_id_no": pm["clob_token_ids"][1] if pm.get("clob_token_ids") and len(pm["clob_token_ids"]) > 1 else None,
                    "sports_market_type": pm.get("sports_market_type"),
                    "line": pm.get("line"),
                    "polymarket_slug": pm.get("slug"),
                }
                if "kambi_bet_offer" in alignment:
                    ko = alignment["kambi_bet_offer"]
                    token_fields["kambi_criterion_label"] = ko.get("criterion_label")
                    token_fields["kambi_betoffer_id"] = ko.get("id")

                await self.store.upsert_token(
                    market_id=market_id,
                    polymarket_market_id=pm["id"],
                    **token_fields,
                )
                token_count += 1

            results.append({
                "game_key": key,
                "market_id": market_id,
                "matched_token_count": token_count,
            })

        return results
