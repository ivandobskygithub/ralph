"""Tests for arb.kambi_client — Kambi Offering API integration."""

from __future__ import annotations

import pytest
import respx

from arb.config import SystemConfig
from arb.kambi_client import (
    KambiClient,
    parse_bet_offer,
    parse_kambi_event,
    parse_live_data,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

BASE_URL = "https://eu-offering-api.kambicdn.com/offering/v2018/sevelevnl"


@pytest.fixture
def config():
    return SystemConfig()


@pytest.fixture
async def client(config):
    c = KambiClient(config)
    async with c as ctx:
        yield ctx


# ---------------------------------------------------------------------------
# parse_live_data tests
# ---------------------------------------------------------------------------


class TestParseLiveData:
    def test_full_live_data(self):
        raw = {
            "matchClock": {
                "period": "SECOND_QUARTER",
                "minute": 8,
                "second": 42,
                "running": True,
            },
            "score": {"home": "52", "away": "48"},
        }
        result = parse_live_data(raw)
        assert result == {
            "period": "Q2",
            "home_score": 52,
            "away_score": 48,
            "clock_minutes": 8,
            "clock_seconds": 42,
            "clock_running": True,
        }

    def test_none_returns_none(self):
        assert parse_live_data(None) is None

    def test_empty_dict_returns_none(self):
        assert parse_live_data({}) is None

    def test_overtime_period(self):
        raw = {
            "matchClock": {"period": "OVERTIME", "minute": 3, "second": 15, "running": False},
            "score": {"home": "110", "away": "110"},
        }
        result = parse_live_data(raw)
        assert result["period"] == "OT1"

    def test_all_period_mappings(self):
        mappings = {
            "FIRST_QUARTER": "Q1",
            "SECOND_QUARTER": "Q2",
            "THIRD_QUARTER": "Q3",
            "FOURTH_QUARTER": "Q4",
            "FIRST_HALF": "H1",
            "SECOND_HALF": "H2",
            "OVERTIME": "OT1",
            "EXTRA_TIME": "OT1",
        }
        for kambi_period, expected in mappings.items():
            raw = {
                "matchClock": {"period": kambi_period, "minute": 0, "second": 0, "running": False},
                "score": {"home": "0", "away": "0"},
            }
            assert parse_live_data(raw)["period"] == expected

    def test_long_form_period_mappings(self):
        """Long-form period names sent by some Kambi feeds."""
        mappings = {
            "1st Quarter": "Q1",
            "2nd Quarter": "Q2",
            "3rd Quarter": "Q3",
            "4th Quarter": "Q4",
            "1st half": "H1",
            "2nd half": "H2",
            "Overtime 1": "OT1",
            "Overtime 2": "OT2",
            "Overtime 3": "OT3",
        }
        for kambi_period, expected in mappings.items():
            raw = {
                "matchClock": {"period": kambi_period, "minute": 0, "second": 0, "running": False},
                "score": {"home": "0", "away": "0"},
            }
            assert parse_live_data(raw)["period"] == expected, f"Failed for {kambi_period}"


# ---------------------------------------------------------------------------
# parse_bet_offer tests
# ---------------------------------------------------------------------------


class TestParseBetOffer:
    def test_moneyline(self):
        raw = {
            "criterion": {"englishLabel": "Moneyline"},
            "outcomes": [
                {"label": "Lakers", "participant": "LA Lakers", "type": "OT_ONE", "odds": 1910},
                {"label": "Celtics", "participant": "Boston Celtics", "type": "OT_TWO", "odds": 1950},
            ],
            "suspended": False,
            "open": True,
        }
        result = parse_bet_offer(raw)
        assert result["criterion_label"] == "Moneyline"
        assert result["market_type"] == "moneyline"
        assert result["suspended"] is False
        assert result["open"] is True

    def test_odds_conversion(self):
        raw = {
            "criterion": {"englishLabel": "Moneyline"},
            "outcomes": [{"label": "Team", "participant": "", "type": "", "odds": 1910}],
        }
        result = parse_bet_offer(raw)
        o = result["outcomes"][0]
        assert o["odds_decimal"] == 1.91
        assert abs(o["implied_prob"] - (1.0 / 1.91)) < 0.0001

    def test_spread_market_type(self):
        raw = {
            "criterion": {"englishLabel": "Point Spread - Inc. OT"},
            "outcomes": [
                {"label": "-5.5", "participant": "Lakers", "type": "OT_ONE", "odds": 1900, "line": -5500},
            ],
        }
        result = parse_bet_offer(raw)
        assert result["market_type"] == "spread"

    def test_line_conversion(self):
        raw = {
            "criterion": {"englishLabel": "Point Spread"},
            "outcomes": [
                {"label": "-5.5", "participant": "Team", "type": "", "odds": 1900, "line": -5500},
            ],
        }
        result = parse_bet_offer(raw)
        assert result["outcomes"][0]["line_points"] == -5.5

    def test_total_market_type(self):
        raw = {
            "criterion": {"englishLabel": "Total Points - Inc. OT"},
            "outcomes": [
                {"label": "Over 220.5", "participant": "", "type": "OT_OVER", "odds": 1850, "line": 220500},
            ],
        }
        result = parse_bet_offer(raw)
        assert result["market_type"] == "total"

    def test_unknown_market_type(self):
        raw = {
            "criterion": {"englishLabel": "First Basket Scorer"},
            "outcomes": [],
        }
        result = parse_bet_offer(raw)
        assert result["market_type"] == "other"

    def test_no_line(self):
        raw = {
            "criterion": {"englishLabel": "Moneyline"},
            "outcomes": [{"label": "T", "participant": "", "type": "", "odds": 2000}],
        }
        result = parse_bet_offer(raw)
        assert result["outcomes"][0]["line_points"] is None

    def test_total_h1_market_type(self):
        raw = {
            "criterion": {"englishLabel": "Total Points - 1st Half"},
            "outcomes": [
                {"label": "Over 110.5", "participant": "", "type": "OT_OVER", "odds": 1900, "line": 110500},
            ],
        }
        result = parse_bet_offer(raw)
        assert result["market_type"] == "total_h1"

    def test_spread_h1_market_type(self):
        raw = {
            "criterion": {"englishLabel": "Point Spread - 1st Half"},
            "outcomes": [
                {"label": "-2.5", "participant": "Team", "type": "OT_ONE", "odds": 1900, "line": -2500},
            ],
        }
        result = parse_bet_offer(raw)
        assert result["market_type"] == "spread_h1"

    def test_moneyline_h1_market_type(self):
        raw = {
            "criterion": {"englishLabel": "Moneyline - 1st Half"},
            "outcomes": [
                {"label": "Team", "participant": "Team", "type": "OT_ONE", "odds": 1900},
            ],
        }
        result = parse_bet_offer(raw)
        assert result["market_type"] == "moneyline_h1"

    def test_full_game_total_unchanged(self):
        """Full-game total without '1st Half' should stay 'total'."""
        raw = {
            "criterion": {"englishLabel": "Total Points"},
            "outcomes": [
                {"label": "Over 220.5", "participant": "", "type": "OT_OVER", "odds": 1850, "line": 220500},
            ],
        }
        result = parse_bet_offer(raw)
        assert result["market_type"] == "total"


# ---------------------------------------------------------------------------
# parse_kambi_event tests
# ---------------------------------------------------------------------------


def _make_kambi_event(**overrides):
    base = {
        "event": {
            "id": 12345,
            "name": "Lakers - Celtics",
            "englishName": "Lakers vs Celtics",
            "homeName": "Los Angeles Lakers",
            "awayName": "Boston Celtics",
            "start": "2025-01-15T02:00:00Z",
            "path": [
                {"termKey": "basketball"},
                {"termKey": "nba"},
            ],
        },
        "betOffers": [],
        "liveData": None,
    }
    base.update(overrides)
    return base


class TestParseKambiEvent:
    def test_basic_fields(self):
        raw = _make_kambi_event()
        result = parse_kambi_event(raw)
        assert result["event_id"] == 12345
        assert result["name"] == "Lakers - Celtics"
        assert result["english_name"] == "Lakers vs Celtics"
        assert result["home_name"] == "Los Angeles Lakers"
        assert result["away_name"] == "Boston Celtics"
        assert result["start_time"] == "2025-01-15T02:00:00Z"
        assert result["league"] == "nba"

    def test_ncaab_league(self):
        raw = _make_kambi_event()
        raw["event"]["path"] = [{"termKey": "basketball"}, {"termKey": "ncaab"}]
        result = parse_kambi_event(raw)
        assert result["league"] == "ncaab"

    def test_no_live_data(self):
        raw = _make_kambi_event()
        result = parse_kambi_event(raw)
        assert result["live_data"] is None

    def test_with_bet_offers(self):
        raw = _make_kambi_event(betOffers=[
            {
                "criterion": {"englishLabel": "Moneyline"},
                "outcomes": [{"label": "T", "participant": "", "type": "", "odds": 1900}],
                "suspended": False,
                "open": True,
            }
        ])
        result = parse_kambi_event(raw)
        assert len(result["bet_offers"]) == 1
        assert result["bet_offers"][0]["market_type"] == "moneyline"


class TestParseWithFixture:
    """Tests using the sample_kambi_event fixture from conftest."""

    def test_parse_bet_offer_spread(self, sample_kambi_event):
        offer_raw = sample_kambi_event["betOffers"][0]
        result = parse_bet_offer(offer_raw)
        assert result["market_type"] == "spread"
        assert result["suspended"] is False

    def test_parse_bet_offer_odds_decimal(self, sample_kambi_event):
        offer = parse_bet_offer(sample_kambi_event["betOffers"][0])
        outcome = offer["outcomes"][0]
        assert outcome["odds_decimal"] == 1.91
        assert abs(outcome["implied_prob"] - 0.5236) < 0.0001

    def test_parse_bet_offer_line_points(self, sample_kambi_event):
        offer = parse_bet_offer(sample_kambi_event["betOffers"][0])
        home_outcome = next(o for o in offer["outcomes"] if "HOME" in o["type"])
        assert home_outcome["line_points"] == -4.5

    def test_parse_live_data_period_mapping(self):
        raw = {
            "matchClock": {"period": "SECOND_QUARTER", "minute": 8, "second": 42, "running": True},
            "score": {"home": "52", "away": "48"},
        }
        result = parse_live_data(raw)
        assert result["period"] == "Q2"
        assert result["home_score"] == 52
        assert result["clock_minutes"] == 8

    def test_parse_live_data_none(self):
        assert parse_live_data(None) is None

    def test_parse_kambi_event_extracts_league(self, sample_kambi_event):
        result = parse_kambi_event(sample_kambi_event)
        assert result["league"] == "nba"

    def test_parse_kambi_event_names(self, sample_kambi_event):
        result = parse_kambi_event(sample_kambi_event)
        assert result["home_name"] == "BOS Celtics"
        assert result["away_name"] == "LAL Lakers"

    def test_parse_kambi_event_bet_offers_count(self, sample_kambi_event):
        result = parse_kambi_event(sample_kambi_event)
        assert len(result["bet_offers"]) == 2

    def test_parse_kambi_event_no_live_data(self, sample_kambi_event):
        result = parse_kambi_event(sample_kambi_event)
        assert result["live_data"] is None


# ---------------------------------------------------------------------------
# KambiClient HTTP tests (mocked)
# ---------------------------------------------------------------------------


class TestKambiClientHTTP:
    @respx.mock
    @pytest.mark.asyncio
    async def test_get_nba_events_url(self, client):
        route = respx.get(
            f"{BASE_URL}/listView/basketball/nba/all/all/matches.json",
        ).respond(json={"events": [{"event": {"id": 1}}]})

        result = await client.get_nba_events()
        assert route.called
        assert len(result) == 1

    @respx.mock
    @pytest.mark.asyncio
    async def test_get_ncaab_events_url(self, client):
        route = respx.get(
            f"{BASE_URL}/listView/basketball/ncaab/all/all/matches.json",
        ).respond(json={"events": []})

        result = await client.get_ncaab_events()
        assert route.called
        assert result == []

    @respx.mock
    @pytest.mark.asyncio
    async def test_get_live_basketball_events(self, client):
        """get_live_basketball_events uses listView and filters for liveData."""
        respx.get(
            f"{BASE_URL}/listView/basketball/nba/all/all/matches.json",
        ).respond(json={
            "events": [
                {"event": {"id": 1, "path": [{"termKey": "basketball"}, {"termKey": "nba"}]},
                 "liveData": {"matchClock": {"period": "FIRST_QUARTER"}, "score": {"home": "10", "away": "8"}}},
                {"event": {"id": 2, "path": [{"termKey": "basketball"}, {"termKey": "nba"}]},
                 "liveData": None},
            ]
        })
        respx.get(
            f"{BASE_URL}/listView/basketball/ncaab/all/all/matches.json",
        ).respond(json={
            "events": [
                {"event": {"id": 3, "path": [{"termKey": "basketball"}, {"termKey": "ncaab"}]},
                 "liveData": {"matchClock": {"period": "SECOND_QUARTER"}, "score": {"home": "30", "away": "25"}}},
            ]
        })

        result = await client.get_live_basketball_events()
        assert len(result) == 2
        event_ids = [e["event"]["id"] for e in result]
        assert 1 in event_ids
        assert 3 in event_ids
        # Event 2 has no liveData so should be excluded
        assert 2 not in event_ids

    @respx.mock
    @pytest.mark.asyncio
    async def test_get_bet_offers(self, client):
        respx.get(f"{BASE_URL}/betoffer/event/12345.json").respond(json={
            "betOffers": [
                {"criterion": {"englishLabel": "Moneyline"}, "outcomes": []},
            ]
        })

        result = await client.get_bet_offers(12345)
        assert len(result) == 1

    @respx.mock
    @pytest.mark.asyncio
    async def test_http_error_raises(self, client):
        respx.get(
            f"{BASE_URL}/listView/basketball/nba/all/all/matches.json",
        ).respond(status_code=500)

        with pytest.raises(Exception):
            await client.get_nba_events()

    @respx.mock
    @pytest.mark.asyncio
    async def test_default_headers(self, client):
        route = respx.get(
            f"{BASE_URL}/listView/basketball/nba/all/all/matches.json",
        ).respond(json={"events": []})

        await client.get_nba_events()
        assert route.called
        request = route.calls[0].request
        assert request.headers["origin"] == "https://www.seveleven.nl"
        assert request.headers["referer"] == "https://www.seveleven.nl/"
        assert request.headers["accept"] == "application/json"
