"""Tests for GameMatcher — cross-platform event and market alignment."""

from __future__ import annotations

import pytest

from arb.matcher import (
    GameMatcher,
    extract_kambi_teams,
    extract_poly_teams,
    make_game_key,
    utc_to_et_date,
)
from arb.registry import TeamRegistry
from arb.store import StateStore


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def registry():
    return TeamRegistry.from_file()


@pytest.fixture
async def store(tmp_path):
    db_path = str(tmp_path / "test.db")
    s = StateStore(db_path)
    await s.initialize()
    yield s
    await s.close()


@pytest.fixture
def matcher(registry, store):
    return GameMatcher(registry, store)


# ---------------------------------------------------------------------------
# utc_to_et_date
# ---------------------------------------------------------------------------

class TestUtcToEtDate:
    def test_late_night_utc_maps_to_prior_et_date(self):
        assert utc_to_et_date("2026-02-23T01:30:00Z") == "2026-02-22"

    def test_afternoon_utc_same_et_date(self):
        assert utc_to_et_date("2026-02-22T18:00:00Z") == "2026-02-22"

    def test_midnight_utc_is_previous_et_date(self):
        # Midnight UTC = 7pm ET previous day (EST)
        assert utc_to_et_date("2026-02-23T00:00:00Z") == "2026-02-22"

    def test_early_morning_utc(self):
        # 5am UTC = midnight ET (EST)
        assert utc_to_et_date("2026-02-23T05:00:00Z") == "2026-02-23"


# ---------------------------------------------------------------------------
# make_game_key
# ---------------------------------------------------------------------------

class TestMakeGameKey:
    def test_sorted_alphabetically(self):
        assert make_game_key("2026-02-22", "lakers", "celtics") == "2026-02-22|celtics|lakers"

    def test_commutative(self):
        key_a = make_game_key("2026-02-22", "lakers", "celtics")
        key_b = make_game_key("2026-02-22", "celtics", "lakers")
        assert key_a == key_b

    def test_different_date_different_key(self):
        key_a = make_game_key("2026-02-22", "lakers", "celtics")
        key_b = make_game_key("2026-02-23", "lakers", "celtics")
        assert key_a != key_b


# ---------------------------------------------------------------------------
# extract_poly_teams
# ---------------------------------------------------------------------------

class TestExtractPolyTeams:
    def test_standard_title(self, registry):
        result = extract_poly_teams({"title": "Lakers vs Timberwolves"}, registry)
        assert result == ("lakers", "timberwolves")

    def test_unknown_team_returns_none(self, registry):
        result = extract_poly_teams({"title": "FakeTeam vs Lakers"}, registry)
        assert result is None

    def test_no_vs_separator_returns_none(self, registry):
        result = extract_poly_teams({"title": "Lakers at Celtics"}, registry)
        assert result is None


# ---------------------------------------------------------------------------
# extract_kambi_teams
# ---------------------------------------------------------------------------

class TestExtractKambiTeams:
    def test_standard_kambi_names(self, registry):
        event = {"home_name": "BOS Celtics", "away_name": "LAL Lakers"}
        result = extract_kambi_teams(event, registry)
        assert result == ("celtics", "lakers")

    def test_unknown_team_returns_none(self, registry):
        event = {"home_name": "BOS Celtics", "away_name": "Unknown Team"}
        result = extract_kambi_teams(event, registry)
        assert result is None


# ---------------------------------------------------------------------------
# align_markets
# ---------------------------------------------------------------------------

def _poly_market(market_type: str, line: float | None = None, market_id: str = "pm1") -> dict:
    return {
        "id": market_id,
        "condition_id": "cond1",
        "slug": "test-slug",
        "sports_market_type": market_type,
        "line": line,
        "clob_token_ids": ["tok_yes", "tok_no"],
    }


def _kambi_offer(market_type: str, line_points: float | None = None, offer_id: int = 1) -> dict:
    return {
        "id": offer_id,
        "criterion_label": f"Test {market_type}",
        "market_type": market_type,
        "outcomes": [{"label": "Home", "line_points": line_points}],
    }


class TestAlignMarkets:
    def test_spread_matched_by_type_and_line(self, matcher):
        poly = [_poly_market("spread", -4.5)]
        kambi = [_kambi_offer("spread", -4.5)]
        result = matcher.align_markets(poly, kambi)
        assert len(result) == 1
        assert "kambi_bet_offer" in result[0]

    def test_spread_not_matched_to_total_same_line(self, matcher):
        poly = [_poly_market("spread", -4.5)]
        kambi = [_kambi_offer("total", -4.5)]
        result = matcher.align_markets(poly, kambi)
        assert len(result) == 1
        assert "kambi_bet_offer" not in result[0]

    def test_different_line_not_matched(self, matcher):
        poly = [_poly_market("spread", -4.5)]
        kambi = [_kambi_offer("spread", -6.5)]
        result = matcher.align_markets(poly, kambi)
        assert len(result) == 1
        assert "kambi_bet_offer" not in result[0]

    def test_moneyline_matched_without_line(self, matcher):
        poly = [_poly_market("moneyline")]
        kambi = [_kambi_offer("moneyline")]
        result = matcher.align_markets(poly, kambi)
        assert len(result) == 1
        assert "kambi_bet_offer" in result[0]

    def test_multiple_markets_aligned(self, matcher):
        poly = [
            _poly_market("moneyline", market_id="ml1"),
            _poly_market("spread", -4.5, market_id="sp1"),
        ]
        kambi = [
            _kambi_offer("moneyline"),
            _kambi_offer("spread", -4.5, offer_id=2),
        ]
        result = matcher.align_markets(poly, kambi)
        assert len(result) == 2
        assert all("kambi_bet_offer" in r for r in result)


# ---------------------------------------------------------------------------
# match_and_persist (integration)
# ---------------------------------------------------------------------------

def _poly_event(title: str, start_time: str, markets: list[dict] | None = None) -> dict:
    return {
        "id": "poly_evt_1",
        "title": title,
        "start_time": start_time,
        "game_status": "scheduled",
        "markets": markets or [],
    }


def _kambi_event(home: str, away: str, start_time: str, offers: list[dict] | None = None) -> dict:
    return {
        "event_id": 12345,
        "english_name": f"{away} @ {home}",
        "home_name": home,
        "away_name": away,
        "start_time": start_time,
        "bet_offers": offers or [],
    }


class TestMatchAndPersist:
    async def test_matched_game_creates_market_and_tokens(self, matcher, store):
        poly_events = [
            _poly_event(
                "Lakers vs Celtics",
                "2026-02-22T20:00:00Z",
                [_poly_market("spread", -4.5)],
            )
        ]
        kambi_events = [
            _kambi_event(
                "BOS Celtics", "LAL Lakers",
                "2026-02-22T20:00:00Z",
                [_kambi_offer("spread", -4.5)],
            )
        ]

        results = await matcher.match_and_persist(poly_events, kambi_events, "nba")

        assert len(results) == 1
        assert results[0]["matched_token_count"] == 1
        assert results[0]["market_id"] is not None

        # Verify persisted data
        market = await store.get_market_by_key(results[0]["game_key"])
        assert market is not None
        assert market["league"] == "nba"

        tokens = await store.get_tokens_for_market(results[0]["market_id"])
        assert len(tokens) == 1

    async def test_unmatched_events_not_persisted(self, matcher):
        poly_events = [_poly_event("Lakers vs Celtics", "2026-02-22T20:00:00Z")]
        kambi_events = [_kambi_event("MIA Heat", "PHX Suns", "2026-02-22T20:00:00Z")]

        results = await matcher.match_and_persist(poly_events, kambi_events, "nba")
        assert len(results) == 0

    async def test_no_events_returns_empty(self, matcher):
        results = await matcher.match_and_persist([], [], "nba")
        assert results == []
