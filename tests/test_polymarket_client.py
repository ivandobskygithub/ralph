"""Tests for arb.polymarket_client — Gamma API integration."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from arb.config import SystemConfig
from arb.polymarket_client import PolymarketClient, parse_event


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

GAMMA_URL = "https://gamma-api.polymarket.com"


@pytest.fixture
def config():
    return SystemConfig(
        polymarket_gamma_url=GAMMA_URL,
        polymarket_clob_url="https://clob.polymarket.com",
    )


@pytest.fixture
async def client(config):
    c = PolymarketClient(config)
    yield c
    await c.close()


# ---------------------------------------------------------------------------
# parse_event tests
# ---------------------------------------------------------------------------


def _make_raw_event(**overrides):
    """Build a minimal raw Gamma event dict."""
    base = {
        "id": "event-1",
        "slug": "nba-lakers-celtics",
        "title": "Lakers vs Celtics",
        "startDate": "2025-01-15T02:00:00Z",
        "sport": "basketball",
        "league": "nba",
        "gameStatus": "scheduled",
        "negRisk": True,
        "spreadsMainLine": "-4.5",
        "totalsMainLine": "220.5",
        "markets": [
            {
                "id": "market-1",
                "conditionId": "cond-1",
                "slug": "will-lakers-win",
                "question": "Will the Lakers win?",
                "sportsMarketType": "winner",
                "line": "0",
                "gameId": "game-123",
                "outcomes": json.dumps(["Yes", "No"]),
                "outcomePrices": json.dumps(["0.55", "0.45"]),
                "clobTokenIds": json.dumps(
                    ["token-yes-123", "token-no-456"]
                ),
            }
        ],
    }
    base.update(overrides)
    return base


class TestParseEvent:
    def test_basic_fields(self):
        raw = _make_raw_event()
        result = parse_event(raw)
        assert result["id"] == "event-1"
        assert result["slug"] == "nba-lakers-celtics"
        assert result["title"] == "Lakers vs Celtics"
        assert result["start_time"] == "2025-01-15T02:00:00Z"
        assert result["neg_risk"] is True
        assert result["league"] == "nba"

    def test_market_json_fields_parsed(self):
        raw = _make_raw_event()
        result = parse_event(raw)
        m = result["markets"][0]
        assert m["outcomes"] == ["Yes", "No"]
        assert m["outcome_prices"] == [0.55, 0.45]
        assert m["clob_token_ids"] == ["token-yes-123", "token-no-456"]

    def test_market_line_is_float(self):
        raw = _make_raw_event()
        result = parse_event(raw)
        m = result["markets"][0]
        assert isinstance(m["line"], float)
        assert m["line"] == 0.0

    def test_market_fields(self):
        raw = _make_raw_event()
        result = parse_event(raw)
        m = result["markets"][0]
        assert m["id"] == "market-1"
        assert m["condition_id"] == "cond-1"
        assert m["sports_market_type"] == "winner"
        assert m["game_id"] == "game-123"

    def test_already_parsed_lists(self):
        """If outcomes etc. are already lists (not strings), parse_event still works."""
        raw = _make_raw_event()
        raw["markets"][0]["outcomes"] = ["Yes", "No"]
        raw["markets"][0]["outcomePrices"] = [0.55, 0.45]
        raw["markets"][0]["clobTokenIds"] = ["t1", "t2"]
        result = parse_event(raw)
        m = result["markets"][0]
        assert m["outcomes"] == ["Yes", "No"]
        assert m["outcome_prices"] == [0.55, 0.45]

    def test_no_markets(self):
        raw = _make_raw_event(markets=[])
        result = parse_event(raw)
        assert result["markets"] == []

    def test_null_line(self):
        raw = _make_raw_event()
        raw["markets"][0]["line"] = None
        result = parse_event(raw)
        assert result["markets"][0]["line"] is None


class TestParseEventWithFixture:
    """Tests using the sample_polymarket_event fixture from conftest."""

    def test_deserializes_outcomes(self, sample_polymarket_event):
        result = parse_event(sample_polymarket_event)
        spread = next(m for m in result["markets"] if m["sports_market_type"] == "spread")
        assert isinstance(spread["clob_token_ids"], list)
        assert len(spread["clob_token_ids"]) == 2
        assert isinstance(spread["outcomes"], list)
        assert spread["outcomes"] == ["Lakers", "Celtics"]

    def test_line_is_float(self, sample_polymarket_event):
        result = parse_event(sample_polymarket_event)
        spread = next(m for m in result["markets"] if m["sports_market_type"] == "spread")
        assert isinstance(spread["line"], float)
        assert spread["line"] == -4.5

    def test_outcome_prices_are_floats(self, sample_polymarket_event):
        result = parse_event(sample_polymarket_event)
        market = result["markets"][0]
        assert all(isinstance(p, float) for p in market["outcome_prices"])

    def test_total_market_parsed(self, sample_polymarket_event):
        result = parse_event(sample_polymarket_event)
        total = next(m for m in result["markets"] if m["sports_market_type"] == "total")
        assert total["line"] == 220.5
        assert total["outcomes"] == ["Over", "Under"]

    def test_top_level_fields(self, sample_polymarket_event):
        result = parse_event(sample_polymarket_event)
        assert result["id"] == "0xabc123def456789"
        assert result["slug"] == "nba-lal-bos-2026-02-22-v2"
        assert result["title"] == "Lakers vs Celtics"


# ---------------------------------------------------------------------------
# Gamma API method tests (mocked HTTP)
# ---------------------------------------------------------------------------


class TestGammaAPI:
    @respx.mock
    @pytest.mark.asyncio
    async def test_get_nba_events_url(self, client):
        route = respx.get(
            f"{GAMMA_URL}/events",
            params={"tag": "nba", "active": "true", "closed": "false"},
        ).respond(json=[{"id": "e1", "title": "Game 1"}])

        result = await client.get_nba_events()
        assert route.called
        assert len(result) == 1
        assert result[0]["id"] == "e1"

    @respx.mock
    @pytest.mark.asyncio
    async def test_get_ncaab_events(self, client):
        route = respx.get(
            f"{GAMMA_URL}/events",
            params={"tag": "ncaab", "active": "true", "closed": "false"},
        ).respond(json=[])

        result = await client.get_ncaab_events()
        assert route.called
        assert result == []

    @respx.mock
    @pytest.mark.asyncio
    async def test_get_event_by_slug(self, client):
        respx.get(
            f"{GAMMA_URL}/events",
            params={"slug": "nba-lakers-celtics"},
        ).respond(json=[{"id": "e1", "slug": "nba-lakers-celtics"}])

        result = await client.get_event("nba-lakers-celtics")
        assert result is not None
        assert result["slug"] == "nba-lakers-celtics"

    @respx.mock
    @pytest.mark.asyncio
    async def test_get_event_not_found(self, client):
        respx.get(
            f"{GAMMA_URL}/events",
            params={"slug": "nonexistent"},
        ).respond(json=[])

        result = await client.get_event("nonexistent")
        assert result is None

    @respx.mock
    @pytest.mark.asyncio
    async def test_get_markets(self, client):
        respx.get(
            f"{GAMMA_URL}/markets",
            params={"tag": "nba", "active": "true"},
        ).respond(json=[{"id": "m1"}, {"id": "m2"}])

        result = await client.get_markets("nba")
        assert len(result) == 2

    @respx.mock
    @pytest.mark.asyncio
    async def test_get_markets_with_type(self, client):
        respx.get(
            f"{GAMMA_URL}/markets",
            params={
                "tag": "nba",
                "active": "true",
                "sports_market_types": "spreads",
            },
        ).respond(json=[{"id": "m1"}])

        result = await client.get_markets("nba", sports_market_type="spreads")
        assert len(result) == 1

    @respx.mock
    @pytest.mark.asyncio
    async def test_data_envelope_handling(self, client):
        """Gamma sometimes returns {data: [...]} instead of bare list."""
        respx.get(
            f"{GAMMA_URL}/events",
            params={"tag": "nba", "active": "true", "closed": "false"},
        ).respond(json={"data": [{"id": "e1"}]})

        result = await client.get_nba_events()
        assert len(result) == 1
        assert result[0]["id"] == "e1"

    @respx.mock
    @pytest.mark.asyncio
    async def test_http_error_raises(self, client):
        respx.get(
            f"{GAMMA_URL}/events",
            params={"tag": "nba", "active": "true", "closed": "false"},
        ).respond(status_code=500)

        with pytest.raises(httpx.HTTPStatusError):
            await client.get_nba_events()

    @respx.mock
    @pytest.mark.asyncio
    async def test_get_nba_events_with_fixture(self, client, sample_polymarket_event):
        """Verify get_nba_events returns the full event payload."""
        respx.get(
            f"{GAMMA_URL}/events",
            params={"tag": "nba", "active": "true", "closed": "false"},
        ).respond(json=[sample_polymarket_event])

        events = await client.get_nba_events()
        assert len(events) == 1
        assert events[0]["title"] == "Lakers vs Celtics"
