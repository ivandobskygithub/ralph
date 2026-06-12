"""Tests for GameMatcher — fixture-based game matching, date normalization, and alignment."""

from __future__ import annotations

import pytest

from arb.kambi_client import parse_bet_offer, parse_kambi_event
from arb.matcher import (
    GameMatcher,
    extract_kambi_teams,
    extract_poly_teams,
    make_game_key,
    utc_to_et_date,
)
from arb.polymarket_client import parse_event
from arb.store import StateStore


# ---------------------------------------------------------------------------
# utc_to_et_date
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("utc_str,expected_et_date", [
    ("2026-02-23T01:30:00Z", "2026-02-22"),   # Late game crosses midnight UTC
    ("2026-02-22T18:00:00Z", "2026-02-22"),   # Afternoon game
    ("2026-02-22T00:30:00Z", "2026-02-21"),   # Very early UTC = prev day ET
])
def test_utc_to_et_date(utc_str, expected_et_date):
    assert utc_to_et_date(utc_str) == expected_et_date


# ---------------------------------------------------------------------------
# make_game_key
# ---------------------------------------------------------------------------


def test_make_game_key_sorted():
    k1 = make_game_key("2026-02-22", "lakers", "celtics")
    k2 = make_game_key("2026-02-22", "celtics", "lakers")
    assert k1 == k2 == "2026-02-22|celtics|lakers"


def test_make_game_key_format():
    k = make_game_key("2026-02-22", "bulls", "heat")
    parts = k.split("|")
    assert len(parts) == 3
    assert parts[0] == "2026-02-22"


# ---------------------------------------------------------------------------
# extract_poly_teams / extract_kambi_teams (fixture-based)
# ---------------------------------------------------------------------------


def test_extract_poly_teams(team_registry, sample_polymarket_event):
    parsed = parse_event(sample_polymarket_event)
    # Production extracts with the league-scoped registry (bare 'Lakers'
    # is ambiguous in the merged view — NCAAB Mercyhurst Lakers).
    result = extract_poly_teams(parsed, team_registry.scoped_for_league("nba"))
    assert result is not None
    assert set(result) == {"lakers", "celtics"}


def test_extract_kambi_teams(team_registry, sample_kambi_event):
    parsed = parse_kambi_event(sample_kambi_event)
    result = extract_kambi_teams(parsed, team_registry)
    assert result is not None
    assert set(result) == {"lakers", "celtics"}


# ---------------------------------------------------------------------------
# align_markets (fixture-based)
# ---------------------------------------------------------------------------


def test_align_markets_spread(team_registry, sample_polymarket_event, sample_kambi_event):
    poly_event = parse_event(sample_polymarket_event)
    kambi_offers = [parse_bet_offer(o) for o in sample_kambi_event["betOffers"]]

    matcher = GameMatcher(team_registry, None)
    alignments = matcher.align_markets(poly_event["markets"], kambi_offers)

    spread_alignment = next(
        a for a in alignments if a["poly_market"]["sports_market_type"] == "spread"
    )
    assert spread_alignment["kambi_bet_offer"]["market_type"] == "spread"
    assert abs(
        spread_alignment["poly_market"]["line"]
        - spread_alignment["kambi_bet_offer"]["outcomes"][0]["line_points"]
    ) < 0.01


# ---------------------------------------------------------------------------
# match_and_persist (fixture-based integration)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_match_and_persist_creates_db_rows(
    team_registry, sample_polymarket_event, sample_kambi_event
):
    store = StateStore(":memory:")
    await store.initialize()
    try:
        matcher = GameMatcher(team_registry, store)

        # parse_event reads startDate, but fixture has startTime;
        # inject start_time from the raw fixture's startTime field.
        poly_parsed = parse_event(sample_polymarket_event)
        poly_parsed["start_time"] = sample_polymarket_event["startTime"]

        # Fixture markets lack conditionId (required NOT NULL in schema);
        # backfill so upsert_token succeeds.
        for i, m in enumerate(poly_parsed["markets"]):
            if m.get("condition_id") is None:
                m["condition_id"] = f"cond_{i}"

        kambi_parsed = parse_kambi_event(sample_kambi_event)

        results = await matcher.match_and_persist(
            [poly_parsed], [kambi_parsed], "nba"
        )
        assert len(results) == 1
        assert results[0]["matched_token_count"] > 0

        market = await store.get_market_by_key(results[0]["game_key"])
        assert market is not None

        tokens = await store.get_tokens_for_market(market["id"])
        assert len(tokens) > 0
    finally:
        await store.close()
