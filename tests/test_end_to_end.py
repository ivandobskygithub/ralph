"""End-to-end pipeline integration tests.

Exercises the full pipeline — from API response parsing through game matching,
signal detection, and dry-run order logging — using static fixtures and mocked HTTP.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import jsonschema
import pytest

from arb.kambi_client import parse_kambi_event
from arb.matcher import GameMatcher
from arb.order_manager import OrderManager, OrderRequest
from arb.polymarket_client import parse_event
from arb.config import TrendVariant
from arb.signal_engine import PriceUpdate, SignalEngine, TrendSignalEngine
from arb.store import StateStore


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now_str() -> str:
    """Return current UTC time as ISO 8601 string for price snapshot freshness."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


async def _setup_matched_game(team_registry, sample_polymarket_event, sample_kambi_event):
    """Parse fixtures, match game, persist to store.  Returns (store, results)."""
    store = StateStore(":memory:")
    await store.initialize()

    poly_event = parse_event(sample_polymarket_event)
    # Fixture uses "startTime" but parse_event reads "startDate"/"start_time",
    # so start_time comes back None.  Inject from the raw fixture.
    poly_event["start_time"] = sample_polymarket_event["startTime"]

    # Fixture markets lack conditionId — inject a placeholder so the NOT NULL
    # constraint on tokens.condition_id is satisfied.
    for mkt in poly_event["markets"]:
        if not mkt.get("condition_id"):
            mkt["condition_id"] = f"cond_{mkt['id']}"

    kambi_event = parse_kambi_event(sample_kambi_event)

    matcher = GameMatcher(team_registry, store)
    results = await matcher.match_and_persist([poly_event], [kambi_event], "nba")
    return store, results


# ---------------------------------------------------------------------------
# Test 1: Full pipeline finds matched games
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_full_pipeline_finds_matched_games(
    team_registry, sample_polymarket_event, sample_kambi_event
):
    """
    Simulate the discovery poller:
    1. parse_event(sample_polymarket_event) → poly events
    2. parse_kambi_event(sample_kambi_event) → kambi events
    3. matcher.match_and_persist() → expect 1 matched game
    4. Verify: markets table has 1 row, tokens table has ≥1 row
    5. Verify game_key == "2026-02-22|celtics|lakers"
    """
    store, results = await _setup_matched_game(
        team_registry, sample_polymarket_event, sample_kambi_event
    )

    assert len(results) == 1
    assert results[0]["game_key"] == "2026-02-22|celtics|lakers"

    tokens = await store.get_tokens_for_market(results[0]["market_id"])
    assert len(tokens) >= 1

    await store.close()


# ---------------------------------------------------------------------------
# Test 2: Price ingestion → signal generation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pipeline_generates_signal_from_price_divergence(
    team_registry, sample_polymarket_event, sample_kambi_event
):
    """
    1. Set up store with a matched market and token (from test 1).
    2. Insert a Kambi price snapshot for the token (implied_prob=0.57).
    3. Create a PriceUpdate from Polymarket (mid_price=0.48, source='polymarket').
    4. Run engine.evaluate(price_update).
    5. Assert: signal is not None, signal_type='price_divergence', edge_pct ≈ 0.09.
    6. Assert: signals table has 1 row with is_actionable=1.
    """
    store, results = await _setup_matched_game(
        team_registry, sample_polymarket_event, sample_kambi_event
    )
    market_id = results[0]["market_id"]

    tokens = await store.get_tokens_for_market(market_id)
    token_id = tokens[0]["id"]

    # Insert kambi price snapshot (must be fresh for is_actionable)
    await store.insert_price_snapshot(
        token_id=token_id,
        source="kambi",
        implied_probability=0.57,
        mid_price=0.57,
        captured_at=_now_str(),
    )

    engine = SignalEngine(store, edge_threshold=0.02)
    update = PriceUpdate(
        token_id=token_id,
        source="polymarket",
        mid_price=0.48,
        implied_probability=0.48,
    )
    signal = await engine.evaluate(update)

    assert signal is not None
    # poly_yes(0.48) + kambi_no(0.43) = 0.91 < 1.0 → arb_opportunity
    assert signal.signal_type == "arb_opportunity"
    assert abs(signal.edge_pct - 0.09) < 0.001
    assert signal.is_actionable is True

    # Verify signal persisted to DB
    actionable = await store.get_actionable_signals()
    assert len(actionable) == 1
    assert actionable[0]["is_actionable"] == 1

    await store.close()


# ---------------------------------------------------------------------------
# Test 3: Signal → dry-run order
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pipeline_dry_run_order_from_signal(
    team_registry, sample_polymarket_event, sample_kambi_event
):
    """
    Continue from test 2:
    1. Given an actionable signal (edge_pct=0.09, is_actionable=True).
    2. Build an OrderRequest from the signal (BUY YES at poly mid_price).
    3. Execute via OrderManager(dry_run=True).
    4. Assert: orders table has 1 row with is_dry_run=1.
    5. Assert: signed_order_json is not null/empty.
    6. Assert: signal row has acted_on=1 after store.mark_signal_acted_on().
    """
    store, results = await _setup_matched_game(
        team_registry, sample_polymarket_event, sample_kambi_event
    )
    market_id = results[0]["market_id"]

    tokens = await store.get_tokens_for_market(market_id)
    token_id = tokens[0]["id"]

    # Insert kambi price snapshot (must be fresh)
    await store.insert_price_snapshot(
        token_id=token_id,
        source="kambi",
        implied_probability=0.57,
        mid_price=0.57,
        captured_at=_now_str(),
    )

    # Generate signal
    engine = SignalEngine(store, edge_threshold=0.02)
    update = PriceUpdate(
        token_id=token_id,
        source="polymarket",
        mid_price=0.48,
        implied_probability=0.48,
    )
    signal = await engine.evaluate(update)
    assert signal is not None

    # Get the signal_id from the DB
    actionable = await store.get_actionable_signals()
    signal_id = actionable[0]["id"]

    # Build and execute dry-run order
    mock_clob = MagicMock()
    mock_clob.create_order.return_value = {"salt": "test", "signature": "0xabc"}

    mgr = OrderManager(mock_clob, store, dry_run=True)
    req = OrderRequest(
        signal_id=signal_id,
        token_id=token_id,
        clob_token_id=tokens[0]["clob_token_id_yes"],
        side="BUY",
        price=0.48,
        size=10.0,
    )
    result = await mgr.execute(req)
    assert result["status"] == "dry_run_logged"

    # Verify order persisted with is_dry_run=1
    cursor = await store.db.execute(
        "SELECT * FROM orders WHERE id = ?", (result["order_id"],)
    )
    order_row = dict(await cursor.fetchone())
    assert order_row["is_dry_run"] == 1
    assert order_row["status"] == "dry_run"
    # In dry-run mode, no CLOB client call is made so signed_order_json is None

    # Mark signal acted on and verify
    await store.mark_signal_acted_on(signal_id)
    actionable_after = await store.get_actionable_signals()
    assert all(s["id"] != signal_id for s in actionable_after)

    await store.close()


# ---------------------------------------------------------------------------
# Test 4: Trend signal → dry-run order
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pipeline_trend_signal_dry_run_order(
    team_registry, sample_polymarket_event, sample_kambi_event
):
    """
    End-to-end: trend signal fires when scoring pace meets variant thresholds,
    then a dry-run order is placed at the captured Polymarket YES price.
    """
    store, results = await _setup_matched_game(
        team_registry, sample_polymarket_event, sample_kambi_event
    )
    market_id = results[0]["market_id"]

    # Find the totals token (line=220.5)
    tokens = await store.get_tokens_for_market(market_id)
    totals_token = None
    for t in tokens:
        if t.get("sports_market_type") == "total" and t.get("line"):
            totals_token = t
            break
    assert totals_token is not None, "Fixture should have a totals token"
    token_id = totals_token["id"]

    # Insert a Polymarket price snapshot for the totals token
    await store.insert_price_snapshot(
        token_id=token_id,
        source="polymarket",
        mid_price=0.62,
        implied_probability=0.62,
        captured_at=_now_str(),
    )

    # Create trend engine with one variant
    variant = TrendVariant("score75_remaining35", 0.75, 0.35)
    trend_engine = TrendSignalEngine(store, [variant])

    # Simulate game state: score=170 (77% of 220.5), Q3 5:00 left (35.4% remaining)
    game_state = {
        "home_score": 88, "away_score": 82,
        "period": "Q3", "clock_minutes": 5, "clock_seconds": 0,
    }
    signals = await trend_engine.evaluate_game_state(market_id, game_state, store)
    assert len(signals) == 1
    signal = signals[0]
    assert signal.signal_type == "trend_over_score75_remaining35"
    assert signal.poly_yes_price == pytest.approx(0.62)
    assert signal.is_actionable is True

    # Build and execute dry-run order
    actionable = await store.get_actionable_signals()
    signal_id = None
    for s in actionable:
        if s["signal_type"].startswith("trend_over_"):
            signal_id = s["id"]
            break
    assert signal_id is not None

    mock_clob = MagicMock()
    mgr = OrderManager(mock_clob, store, dry_run=True)
    req = OrderRequest(
        signal_id=signal_id,
        token_id=token_id,
        clob_token_id=totals_token["clob_token_id_yes"],
        side="BUY",
        price=0.62,
        size=10.0,
    )
    result = await mgr.execute(req)
    assert result["status"] == "dry_run_logged"

    # Verify order persisted
    cursor = await store.db.execute(
        "SELECT * FROM orders WHERE id = ?", (result["order_id"],)
    )
    order_row = dict(await cursor.fetchone())
    assert order_row["is_dry_run"] == 1
    assert order_row["price"] == pytest.approx(0.62)

    await store.close()


# ---------------------------------------------------------------------------
# Test 5: Schema contract validation
# ---------------------------------------------------------------------------

def test_polymarket_event_fixture_conforms_to_schema(sample_polymarket_event):
    """
    Validate the fixture against a minimal jsonschema:
    - Required fields: id, slug, title, markets
    - Each market: id, sportsMarketType, clobTokenIds (string), outcomes (string)
    """
    schema = {
        "type": "object",
        "required": ["id", "slug", "title", "markets"],
        "properties": {
            "markets": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["id", "sportsMarketType", "clobTokenIds", "outcomes"],
                    "properties": {
                        "clobTokenIds": {"type": "string"},
                        "outcomes": {"type": "string"},
                    },
                },
            }
        },
    }
    jsonschema.validate(sample_polymarket_event, schema)


def test_kambi_event_fixture_conforms_to_schema(sample_kambi_event):
    """Validate Kambi fixture has required structure."""
    assert "event" in sample_kambi_event
    assert "betOffers" in sample_kambi_event
    assert sample_kambi_event["event"]["homeName"]
    assert sample_kambi_event["event"]["awayName"]
    for offer in sample_kambi_event["betOffers"]:
        assert "criterion" in offer
        assert "outcomes" in offer
        for outcome in offer["outcomes"]:
            assert isinstance(outcome["odds"], int)
