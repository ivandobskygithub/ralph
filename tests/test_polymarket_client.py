"""Tests for arb.polymarket_client — Gamma API integration."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from arb.config import SystemConfig
from arb.polymarket_client import (
    SPORTS_MARKET_TYPES,
    PolymarketClient,
    _POLY_TYPE_NORMALIZE,
    parse_event,
)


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
# Helpers
# ---------------------------------------------------------------------------


def _make_raw_market(
    slug: str = "nba-lal-bos-moneyline",
    event_slug: str = "nba-lal-bos-2026-02-22",
    question: str = "Lakers vs. Celtics",
    event_title: str = "Lakers vs. Celtics",
    market_type: str = "moneyline",
    game_id: int = 12345,
    ended: bool = False,
    period: str = "",
    **overrides,
) -> dict:
    """Build a minimal raw Gamma /markets response market.

    Mirrors the real API shape: each market has a nested ``events`` list
    with one entry containing ``slug``, ``title``, ``gameId``, ``ended``, etc.
    """
    base = {
        "id": overrides.pop("id", "market-1"),
        "conditionId": "cond-1",
        "slug": slug,
        "question": question,
        "sportsMarketType": market_type,
        "gameStartTime": "2026-02-22 23:30:00+00",
        "line": overrides.pop("line", None),
        "negRisk": False,
        "outcomes": json.dumps(["Yes", "No"]),
        "outcomePrices": json.dumps(["0.55", "0.45"]),
        "clobTokenIds": json.dumps(["token-yes-123", "token-no-456"]),
        "events": [
            {
                "slug": event_slug,
                "title": event_title,
                "gameId": game_id,
                "startTime": "2026-02-22T23:30:00Z",
                "ended": ended,
                "live": False,
                "period": period,
            },
        ],
    }
    base.update(overrides)
    return base


def _make_raw_event(**overrides):
    """Build a minimal raw Gamma event dict (for parse_event tests)."""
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


def _stub_markets_routes(markets_by_type: dict[str, list[dict]]) -> None:
    """Set up respx routes for each sports_market_type pagination call."""
    for market_type in SPORTS_MARKET_TYPES:
        batch = markets_by_type.get(market_type, [])
        respx.get(
            f"{GAMMA_URL}/markets",
            params={
                "active": "true",
                "closed": "false",
                "sports_market_types": market_type,
                "limit": "100",
                "offset": "0",
            },
        ).respond(json=batch)


# ---------------------------------------------------------------------------
# parse_event tests
# ---------------------------------------------------------------------------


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


class TestTypeNormalization:
    """parse_event() should normalize Polymarket plural/prefixed types to Kambi convention."""

    @pytest.mark.parametrize(
        "raw_type, expected",
        [
            ("spreads", "spread"),
            ("totals", "total"),
            ("first_half_moneyline", "moneyline_h1"),
            ("first_half_spreads", "spread_h1"),
            ("first_half_totals", "total_h1"),
            ("moneyline", "moneyline"),  # passthrough
            ("points", "points"),  # player prop passthrough
        ],
    )
    def test_sports_market_type_normalized(self, raw_type, expected):
        raw = _make_raw_event()
        raw["markets"][0]["sportsMarketType"] = raw_type
        result = parse_event(raw)
        assert result["markets"][0]["sports_market_type"] == expected

    def test_normalize_map_covers_all_non_moneyline_fetch_types(self):
        """Every fetched type except moneyline should have a normalization entry."""
        for t in SPORTS_MARKET_TYPES:
            if t != "moneyline":
                assert t in _POLY_TYPE_NORMALIZE, f"{t} missing from _POLY_TYPE_NORMALIZE"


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
    async def test_get_nba_events_returns_grouped_events(self, client):
        """get_nba_events fetches /markets per type and groups by event slug."""
        nba_ml = _make_raw_market(
            slug="nba-lal-bos-moneyline",
            event_slug="nba-lal-bos-2026-02-22",
            market_type="moneyline", id="m1",
        )
        nba_spread = _make_raw_market(
            slug="nba-lal-bos-spread",
            event_slug="nba-lal-bos-2026-02-22",
            market_type="spreads", id="m2", line=-4.5,
        )
        _stub_markets_routes({
            "moneyline": [nba_ml],
            "spreads": [nba_spread],
        })

        result = await client.get_nba_events()
        assert len(result) == 1
        event = result[0]
        assert event["title"] == "Lakers vs. Celtics"
        assert len(event["markets"]) == 2

    @respx.mock
    @pytest.mark.asyncio
    async def test_get_ncaab_events_filters_by_cbb_prefix(self, client):
        """get_ncaab_events should only include cbb- slugs."""
        cbb_market = _make_raw_market(
            slug="cbb-duke-unc-moneyline",
            event_slug="cbb-duke-unc-2026-02-22",
            event_title="Duke vs. UNC",
            market_type="moneyline", id="c1",
        )
        nba_market = _make_raw_market(
            slug="nba-lal-bos-moneyline",
            event_slug="nba-lal-bos-2026-02-22",
            market_type="moneyline", id="n1",
        )
        _stub_markets_routes({"moneyline": [cbb_market, nba_market]})

        result = await client.get_ncaab_events()
        assert len(result) == 1
        assert result[0]["title"] == "Duke vs. UNC"

    @respx.mock
    @pytest.mark.asyncio
    async def test_get_nba_events_empty(self, client):
        """No nba- markets → empty result."""
        _stub_markets_routes({})

        result = await client.get_nba_events()
        assert result == []

    @respx.mock
    @pytest.mark.asyncio
    async def test_ended_games_are_filtered_out(self, client):
        """Markets with events[0].ended=True should be excluded."""
        active = _make_raw_market(
            slug="nba-lal-bos-moneyline",
            event_slug="nba-lal-bos-2026-02-22",
            market_type="moneyline", id="m1", ended=False,
        )
        ended = _make_raw_market(
            slug="nba-chi-mia-moneyline",
            event_slug="nba-chi-mia-2026-02-21",
            market_type="moneyline", id="m2", ended=True,
        )
        _stub_markets_routes({"moneyline": [active, ended]})

        result = await client.get_nba_events()
        assert len(result) == 1
        assert result[0]["slug"] == "nba-lal-bos-2026-02-22"

    @respx.mock
    @pytest.mark.asyncio
    async def test_postponed_and_canceled_filtered_out(self, client):
        """Markets with period POST or CAN should be excluded."""
        live = _make_raw_market(
            slug="nba-lal-bos-moneyline",
            event_slug="nba-lal-bos-2026-02-22",
            market_type="moneyline", id="m1", period="Q3",
        )
        postponed = _make_raw_market(
            slug="nba-den-mem-moneyline",
            event_slug="nba-den-mem-2026-01-25",
            market_type="moneyline", id="m2", period="POST",
        )
        canceled = _make_raw_market(
            slug="nba-dal-mil-moneyline",
            event_slug="nba-dal-mil-2026-01-20",
            market_type="moneyline", id="m3", period="CAN",
        )
        finished = _make_raw_market(
            slug="nba-chi-mia-moneyline",
            event_slug="nba-chi-mia-2026-02-22",
            market_type="moneyline", id="m4", period="FT",
        )
        _stub_markets_routes({"moneyline": [live, postponed, canceled, finished]})

        result = await client.get_nba_events()
        assert len(result) == 1
        assert result[0]["slug"] == "nba-lal-bos-2026-02-22"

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
        nba_market = _make_raw_market()
        for market_type in SPORTS_MARKET_TYPES:
            if market_type == "moneyline":
                respx.get(
                    f"{GAMMA_URL}/markets",
                    params={
                        "active": "true",
                        "closed": "false",
                        "sports_market_types": market_type,
                        "limit": "100",
                        "offset": "0",
                    },
                ).respond(json={"data": [nba_market]})
            else:
                respx.get(
                    f"{GAMMA_URL}/markets",
                    params={
                        "active": "true",
                        "closed": "false",
                        "sports_market_types": market_type,
                        "limit": "100",
                        "offset": "0",
                    },
                ).respond(json=[])

        result = await client.get_nba_events()
        assert len(result) == 1

    @respx.mock
    @pytest.mark.asyncio
    async def test_http_error_raises(self, client):
        for market_type in SPORTS_MARKET_TYPES:
            respx.get(
                f"{GAMMA_URL}/markets",
                params={
                    "active": "true",
                    "closed": "false",
                    "sports_market_types": market_type,
                    "limit": "100",
                    "offset": "0",
                },
            ).respond(status_code=500)

        with pytest.raises(httpx.HTTPStatusError):
            await client.get_nba_events()

    @respx.mock
    @pytest.mark.asyncio
    async def test_pagination(self, client):
        """Should paginate through /markets when a batch is full (100 items)."""
        # First page: 100 markets (triggers next page), each with unique event_slug
        page1 = [
            _make_raw_market(
                slug=f"nba-game{i}-moneyline",
                event_slug=f"nba-game{i}-2026-02-22",
                id=f"m{i}",
            )
            for i in range(100)
        ]
        # Second page: 5 markets (short → stops)
        page2 = [
            _make_raw_market(
                slug=f"nba-game{100+i}-moneyline",
                event_slug=f"nba-game{100+i}-2026-02-22",
                id=f"m{100+i}",
            )
            for i in range(5)
        ]
        respx.get(
            f"{GAMMA_URL}/markets",
            params={
                "active": "true", "closed": "false",
                "sports_market_types": "moneyline",
                "limit": "100", "offset": "0",
            },
        ).respond(json=page1)
        respx.get(
            f"{GAMMA_URL}/markets",
            params={
                "active": "true", "closed": "false",
                "sports_market_types": "moneyline",
                "limit": "100", "offset": "100",
            },
        ).respond(json=page2)
        # Other types empty
        for mt in SPORTS_MARKET_TYPES:
            if mt == "moneyline":
                continue
            respx.get(
                f"{GAMMA_URL}/markets",
                params={
                    "active": "true", "closed": "false",
                    "sports_market_types": mt,
                    "limit": "100", "offset": "0",
                },
            ).respond(json=[])

        result = await client.get_nba_events()
        assert len(result) == 105  # 105 unique event slugs

    @respx.mock
    @pytest.mark.asyncio
    async def test_multiple_market_types_grouped(self, client):
        """Moneyline, spread, and total for the same game grouped into one event."""
        event_slug = "nba-lal-bos-2026-02-22"
        ml = _make_raw_market(
            slug="nba-lal-bos-moneyline", event_slug=event_slug,
            market_type="moneyline", id="ml1",
        )
        sp = _make_raw_market(
            slug="nba-lal-bos-spread", event_slug=event_slug,
            market_type="spreads", id="sp1", line=-4.5,
        )
        tot = _make_raw_market(
            slug="nba-lal-bos-total", event_slug=event_slug,
            market_type="totals", id="tot1", line=220.5,
        )
        _stub_markets_routes({
            "moneyline": [ml],
            "spreads": [sp],
            "totals": [tot],
        })

        result = await client.get_nba_events()
        assert len(result) == 1
        event = result[0]
        assert len(event["markets"]) == 3
        types = {m["sportsMarketType"] for m in event["markets"]}
        assert types == {"moneyline", "spreads", "totals"}

    @respx.mock
    @pytest.mark.asyncio
    async def test_event_uses_moneyline_title(self, client):
        """Synthetic event title should come from the moneyline event title."""
        event_slug = "nba-lal-bos-2026-02-22"
        sp = _make_raw_market(
            slug="nba-lal-bos-spread", event_slug=event_slug,
            event_title="Lakers vs. Celtics",
            question="Will Lakers cover -4.5?",
            market_type="spreads", id="sp1",
        )
        ml = _make_raw_market(
            slug="nba-lal-bos-moneyline", event_slug=event_slug,
            event_title="Lakers vs. Celtics",
            question="Lakers vs. Celtics",
            market_type="moneyline", id="ml1",
        )
        _stub_markets_routes({
            "moneyline": [ml],
            "spreads": [sp],
        })

        result = await client.get_nba_events()
        assert result[0]["title"] == "Lakers vs. Celtics"
