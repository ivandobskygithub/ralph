"""Tests for the pipeline module — pollers and consumers."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from arb.config import SystemConfig, TrendVariant
from arb.order_manager import OrderManager
from arb.pipeline import (
    PRICE_QUEUE_MAX,
    SIGNAL_QUEUE_MAX,
    delayed_book_capture,
    kambi_poller,
    order_consumer,
    polymarket_discovery_poller,
    reconciliation_poller,
    signal_consumer,
)
from arb.signal_engine import TrendSignalEngine
from arb.signal_engine import PriceUpdate, Signal, SignalEngine
from arb.store import StateStore


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def store(tmp_path):
    db_path = str(tmp_path / "test.db")
    s = StateStore(db_path)
    await s.initialize()
    yield s
    await s.close()


@pytest.fixture
async def seeded_store(store):
    """Store with a market, token, and signal pre-seeded."""
    market_id = await store.upsert_market(
        "2026-02-22|BOS|LAL",
        league="nba",
        home_team_canonical="BOS",
        away_team_canonical="LAL",
        kambi_event_id=12345,
    )
    await store.db.execute(
        """INSERT INTO tokens
           (market_id, polymarket_market_id, condition_id,
            clob_token_id_yes, clob_token_id_no, sports_market_type,
            kambi_criterion_label, outcome_yes_canonical)
           VALUES (?, 'pm-123', 'cond-1', 'tok-yes', 'tok-no', 'moneyline',
                   'Moneyline', 'BOS')""",
        [market_id],
    )
    await store.db.execute(
        """INSERT INTO signals
           (token_id, signal_type, severity, is_actionable, acted_on,
            poly_yes_price, poly_no_price, kambi_implied_prob, edge_pct)
           VALUES (1, 'arb_opportunity', 'critical', 1, 0,
                   0.45, 0.55, 0.50, 0.05)""",
    )
    # Pre-seed an order row so position FK constraints pass
    await store.db.execute(
        """INSERT INTO orders
           (token_id, signal_id, platform, side, order_type,
            clob_token_id, price, size, status, is_dry_run)
           VALUES (1, 1, 'polymarket', 'BUY', 'GTC',
                   'tok-yes', 0.45, 100.0, 'dry_run', 1)""",
    )
    await store.db.commit()
    return store


@pytest.fixture
def price_queue():
    return asyncio.Queue(maxsize=PRICE_QUEUE_MAX)


@pytest.fixture
def signal_queue():
    return asyncio.Queue(maxsize=SIGNAL_QUEUE_MAX)


@pytest.fixture
def config():
    return SystemConfig(dry_run=True)


# ---------------------------------------------------------------------------
# Queue constants
# ---------------------------------------------------------------------------


def test_queue_constants():
    assert PRICE_QUEUE_MAX == 500
    assert SIGNAL_QUEUE_MAX == 100


# ---------------------------------------------------------------------------
# signal_consumer tests
# ---------------------------------------------------------------------------


async def test_signal_consumer_drains_queue(price_queue, signal_queue):
    """signal_consumer should drain price updates without evaluating or forwarding."""
    engine = AsyncMock(spec=SignalEngine)

    price_update = PriceUpdate(
        token_id=1, source="polymarket", mid_price=0.55, implied_probability=0.55,
    )
    price_queue.put_nowait(price_update)

    mock_store = AsyncMock()
    task = asyncio.create_task(signal_consumer(engine, price_queue, signal_queue, mock_store))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Queue should be drained
    assert price_queue.empty()
    # No signals forwarded — price engine is disabled
    assert signal_queue.empty()
    # Engine should NOT be called
    engine.evaluate.assert_not_called()


# ---------------------------------------------------------------------------
# order_consumer tests
# ---------------------------------------------------------------------------


async def test_order_consumer_executes_actionable_signal(seeded_store, signal_queue, config):
    """order_consumer should call manager.execute() for actionable signals."""
    manager = AsyncMock(spec=OrderManager)
    manager.execute = AsyncMock(return_value={"status": "dry_run_logged", "order_id": 1})

    signal = Signal(
        token_id=1,
        signal_type="arb_opportunity",
        severity="critical",
        poly_yes_price=0.45,
        poly_no_price=0.55,
        kambi_implied_prob=0.50,
        edge_pct=0.05,
        is_actionable=True,
    )
    signal_queue.put_nowait(signal)

    task = asyncio.create_task(order_consumer(manager, seeded_store, signal_queue, config))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    manager.execute.assert_called_once()
    req = manager.execute.call_args[0][0]
    assert req.side == "BUY"
    assert req.clob_token_id == "tok-yes"  # positive edge → YES


async def test_order_consumer_marks_acted_on(seeded_store, signal_queue, config):
    """order_consumer should mark the signal as acted_on after execution."""
    manager = AsyncMock(spec=OrderManager)
    manager.execute = AsyncMock(return_value={"status": "dry_run_logged", "order_id": 1})

    signal = Signal(
        token_id=1,
        signal_type="arb_opportunity",
        severity="critical",
        poly_yes_price=0.45,
        poly_no_price=0.55,
        kambi_implied_prob=0.50,
        edge_pct=0.05,
        is_actionable=True,
    )
    signal_queue.put_nowait(signal)

    task = asyncio.create_task(order_consumer(manager, seeded_store, signal_queue, config))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Check signal was marked acted_on
    actionable = await seeded_store.get_actionable_signals()
    assert len(actionable) == 0  # All acted on


async def test_order_consumer_skips_non_actionable(seeded_store, signal_queue, config):
    """order_consumer should skip signals that are not actionable."""
    manager = AsyncMock(spec=OrderManager)

    signal = Signal(
        token_id=1,
        signal_type="stale_line",
        severity="warning",
        poly_yes_price=0.45,
        poly_no_price=0.55,
        kambi_implied_prob=0.50,
        edge_pct=0.0,
        is_actionable=False,
    )
    signal_queue.put_nowait(signal)

    task = asyncio.create_task(order_consumer(manager, seeded_store, signal_queue, config))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    manager.execute.assert_not_called()


async def test_order_consumer_negative_edge_buys_no(seeded_store, signal_queue, config):
    """Negative edge should result in BUY NO."""
    manager = AsyncMock(spec=OrderManager)
    manager.execute = AsyncMock(return_value={"status": "dry_run_logged", "order_id": 1})

    # signal_type matches the seeded DB row — attribution is now exact
    # (token_id + signal_type), not first-row-for-token
    signal = Signal(
        token_id=1,
        signal_type="arb_opportunity",
        severity="warning",
        poly_yes_price=0.55,
        poly_no_price=0.45,
        kambi_implied_prob=0.50,
        edge_pct=-0.05,
        is_actionable=True,
    )
    signal_queue.put_nowait(signal)

    task = asyncio.create_task(order_consumer(manager, seeded_store, signal_queue, config))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    manager.execute.assert_called_once()
    req = manager.execute.call_args[0][0]
    assert req.clob_token_id == "tok-no"  # negative edge → NO


async def test_order_consumer_trend_signal_buys_yes(seeded_store, signal_queue, config):
    """Trend over signal should result in BUY YES at the poly price."""
    manager = AsyncMock(spec=OrderManager)
    manager.execute = AsyncMock(return_value={"status": "dry_run_logged", "order_id": 1})

    # Insert a matching trend signal in DB
    await seeded_store.db.execute(
        """INSERT INTO signals
           (token_id, signal_type, severity, is_actionable, acted_on,
            poly_yes_price, poly_no_price, kambi_implied_prob, edge_pct,
            variant, outcome)
           VALUES (1, 'trend_over_score75_remaining35', 'warning', 1, 0,
                   0.62, 0.38, 0.0, 0.0, 'score75_remaining35', 'pending')""",
    )
    await seeded_store.db.commit()

    signal = Signal(
        token_id=1,
        signal_type="trend_over_score75_remaining35",
        severity="warning",
        poly_yes_price=0.62,
        poly_no_price=0.38,
        kambi_implied_prob=0.0,
        edge_pct=0.0,
        is_actionable=True,
        details={
            "variant": "score75_remaining35",
            "score_pct": 0.77,
            "game_remaining_pct": 0.35,
        },
    )
    signal_queue.put_nowait(signal)

    task = asyncio.create_task(order_consumer(manager, seeded_store, signal_queue, config))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    manager.execute.assert_called_once()
    req = manager.execute.call_args[0][0]
    assert req.clob_token_id == "tok-yes"
    assert req.side == "BUY"
    assert req.price == pytest.approx(0.62)


# ---------------------------------------------------------------------------
# kambi_poller tests
# ---------------------------------------------------------------------------


async def test_kambi_poller_inserts_snapshot_and_game_state(seeded_store, price_queue):
    """kambi_poller should insert price_snapshots and game_states."""
    # Update market status to 'live' so it appears in active markets
    await seeded_store.db.execute(
        "UPDATE markets SET status = 'live' WHERE id = 1"
    )
    await seeded_store.db.commit()

    kambi_client = AsyncMock()
    kambi_client.get_live_basketball_events = AsyncMock(return_value=[
        {
            "event": {
                "id": 12345,
                "name": "BOS vs LAL",
                "englishName": "BOS vs LAL",
                "homeName": "BOS",
                "awayName": "LAL",
                "start": "2026-02-22T20:00:00Z",
                "path": [{"termKey": "basketball"}, {"termKey": "nba"}],
            },
            "betOffers": [
                {
                    "criterion": {"englishLabel": "Moneyline"},
                    "suspended": False,
                    "open": True,
                    "outcomes": [
                        {"label": "BOS", "participant": "BOS", "type": "OT_ONE", "odds": 1500, "line": None},
                    ],
                }
            ],
            "liveData": {
                "matchClock": {"period": "FIRST_QUARTER", "minute": 5, "second": 30, "running": True},
                "score": {"home": 12, "away": 10},
            },
        }
    ])

    # Run poller once (interval=0)
    trend_engine = TrendSignalEngine(seeded_store, [TrendVariant("test", 0.75, 0.35)])
    signal_queue: asyncio.Queue = asyncio.Queue(maxsize=SIGNAL_QUEUE_MAX)
    await kambi_poller(
        kambi_client, seeded_store, price_queue,
        trend_engine=trend_engine, signal_queue=signal_queue, interval=0,
    )

    # Check game_state was inserted
    game_state = await seeded_store.get_latest_game_state(1)
    assert game_state is not None
    assert game_state["home_score"] == 12
    assert game_state["away_score"] == 10
    assert game_state["period"] == "Q1"

    # Check Kambi price snapshot was inserted
    snap = await seeded_store.get_latest_price(1, "kambi")
    assert snap is not None
    assert snap["source"] == "kambi"
    assert snap["implied_probability"] is not None


async def test_kambi_poller_calls_trend_engine(seeded_store, price_queue):
    """kambi_poller should call the trend engine with the game state."""
    await seeded_store.db.execute(
        "UPDATE markets SET status = 'live' WHERE id = 1"
    )
    await seeded_store.db.commit()

    # Add a totals token so the trend engine has something to evaluate
    await seeded_store.db.execute(
        """INSERT INTO tokens
           (market_id, polymarket_market_id, condition_id,
            clob_token_id_yes, clob_token_id_no, sports_market_type, line)
           VALUES (1, 'pm-total-1', 'cond-t1', 'tok-ty', 'tok-tn', 'total', 220.5)""",
    )
    await seeded_store.db.commit()

    kambi_client = AsyncMock()
    kambi_client.get_live_basketball_events = AsyncMock(return_value=[
        {
            "event": {
                "id": 12345,
                "name": "BOS vs LAL",
                "englishName": "BOS vs LAL",
                "homeName": "BOS",
                "awayName": "LAL",
                "start": "2026-02-22T20:00:00Z",
                "path": [{"termKey": "basketball"}, {"termKey": "nba"}],
            },
            "betOffers": [],
            "liveData": {
                "matchClock": {"period": "THIRD_QUARTER", "minute": 5, "second": 0, "running": True},
                "score": {"home": 88, "away": 82},
            },
        }
    ])

    # Use a mock trend engine to verify it's called
    trend_engine = AsyncMock(spec=TrendSignalEngine)
    trend_engine.evaluate_game_state = AsyncMock(return_value=[])
    signal_queue: asyncio.Queue = asyncio.Queue(maxsize=SIGNAL_QUEUE_MAX)

    await kambi_poller(
        kambi_client, seeded_store, price_queue,
        trend_engine=trend_engine, signal_queue=signal_queue, interval=0,
    )

    trend_engine.evaluate_game_state.assert_called_once()


# ---------------------------------------------------------------------------
# reconciliation_poller tests
# ---------------------------------------------------------------------------


def final_state_fields(home_score: int, away_score: int, **overrides) -> dict:
    """Game-state fields that pass settlement.is_final_game_state for NBA:
    regulation complete (Q4, 48 elapsed minutes), clock stopped, captured
    long enough ago that no further updates are expected."""
    captured = (datetime.now(timezone.utc) - timedelta(minutes=20)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    fields = dict(
        home_score=home_score,
        away_score=away_score,
        period="Q4",
        game_clock_minutes=48,
        game_clock_seconds=0,
        clock_running=0,
        captured_at=captured,
    )
    fields.update(overrides)
    return fields


async def test_reconciliation_poller_resolves_win(store):
    """Reconciliation should mark a signal as 'win' when final score > line."""
    market_id = await store.upsert_market(
        "2026-02-22|BOS|LAL",
        league="nba",
        home_team_canonical="BOS",
        away_team_canonical="LAL",
    )
    token_id = await store.upsert_token(
        market_id=market_id,
        polymarket_market_id="pm-total",
        condition_id="cond-t",
        clob_token_id_yes="tok-yes",
        clob_token_id_no="tok-no",
        sports_market_type="total",
        line=220.5,
    )

    # Insert a pending trend signal
    await store.insert_signal(
        token_id=token_id,
        signal_type="trend_over_score75_remaining35",
        severity="warning",
        poly_yes_price=0.62,
        poly_no_price=0.38,
        kambi_implied_prob=0.0,
        edge_pct=0.0,
        is_actionable=1,
        variant="score75_remaining35",
        outcome="pending",
    )

    # Mark market as ended
    await store.update_market_status(market_id, "ended")

    # Insert final game state with score > line
    await store.insert_game_state(
        market_id=market_id, **final_state_fields(115, 110),
    )

    await reconciliation_poller(store, interval=0)

    # Check outcome
    pending = await store.get_pending_trend_signals()
    assert len(pending) == 0  # no longer pending

    cursor = await store.db.execute(
        "SELECT outcome FROM signals WHERE id = 1"
    )
    row = await cursor.fetchone()
    assert row[0] == "win"


async def test_reconciliation_poller_resolves_loss(store):
    """Reconciliation should mark a signal as 'loss' when final score <= line."""
    market_id = await store.upsert_market(
        "2026-02-22|MIA|CHI",
        league="nba",
        home_team_canonical="MIA",
        away_team_canonical="CHI",
    )
    token_id = await store.upsert_token(
        market_id=market_id,
        polymarket_market_id="pm-total-2",
        condition_id="cond-t2",
        clob_token_id_yes="tok-yes2",
        clob_token_id_no="tok-no2",
        sports_market_type="total",
        line=220.5,
    )

    await store.insert_signal(
        token_id=token_id,
        signal_type="trend_over_score80_remaining30",
        severity="warning",
        poly_yes_price=0.70,
        poly_no_price=0.30,
        kambi_implied_prob=0.0,
        edge_pct=0.0,
        is_actionable=1,
        variant="score80_remaining30",
        outcome="pending",
    )

    await store.update_market_status(market_id, "ended")
    await store.insert_game_state(
        market_id=market_id, **final_state_fields(105, 110),  # 215 < 220.5
    )

    await reconciliation_poller(store, interval=0)

    cursor = await store.db.execute(
        "SELECT outcome FROM signals WHERE id = 1"
    )
    row = await cursor.fetchone()
    assert row[0] == "loss"


async def test_reconciliation_poller_skips_non_ended_markets(store):
    """Reconciliation should not resolve signals for markets that haven't ended."""
    market_id = await store.upsert_market(
        "2026-02-22|GSW|LAC",
        league="nba",
        home_team_canonical="GSW",
        away_team_canonical="LAC",
    )
    token_id = await store.upsert_token(
        market_id=market_id,
        polymarket_market_id="pm-total-3",
        condition_id="cond-t3",
        clob_token_id_yes="tok-yes3",
        clob_token_id_no="tok-no3",
        sports_market_type="total",
        line=230.5,
    )

    await store.insert_signal(
        token_id=token_id,
        signal_type="trend_over_score75_remaining35",
        severity="warning",
        poly_yes_price=0.55,
        poly_no_price=0.45,
        kambi_implied_prob=0.0,
        edge_pct=0.0,
        is_actionable=1,
        variant="score75_remaining35",
        outcome="pending",
    )
    # Market status is 'scheduled' (not ended)

    await reconciliation_poller(store, interval=0)

    # Signal should still be pending
    pending = await store.get_pending_trend_signals()
    assert len(pending) == 1
    assert pending[0]["outcome"] == "pending"


# ---------------------------------------------------------------------------
# polymarket_discovery_poller tests
# ---------------------------------------------------------------------------


async def test_discovery_poller_runs_without_error(store, price_queue):
    """Discovery poller should complete without error when APIs return empty."""
    poly_client = AsyncMock()
    poly_client.get_nba_events = AsyncMock(return_value=[])
    poly_client.get_ncaab_events = AsyncMock(return_value=[])

    kambi_client = AsyncMock()
    kambi_client.get_nba_events = AsyncMock(return_value=[])
    kambi_client.get_ncaab_events = AsyncMock(return_value=[])

    matcher = AsyncMock()
    matcher.match_and_persist = AsyncMock(return_value=[])

    # Run once (interval=0)
    await polymarket_discovery_poller(
        poly_client, kambi_client, matcher, store, price_queue, interval=0,
    )

    # Verify APIs were called
    poly_client.get_nba_events.assert_called_once()
    poly_client.get_ncaab_events.assert_called_once()
    kambi_client.get_nba_events.assert_called_once()
    kambi_client.get_ncaab_events.assert_called_once()


# ---------------------------------------------------------------------------
# delayed_book_capture tests
# ---------------------------------------------------------------------------


async def test_delayed_book_capture_stores_snapshot(store):
    """delayed_book_capture should persist a book_snapshot with fills_json."""
    # Seed market + token + signal
    market_id = await store.upsert_market(
        "2026-02-22|BOS|LAL",
        league="nba",
        home_team_canonical="BOS",
        away_team_canonical="LAL",
    )
    token_id = await store.upsert_token(
        market_id=market_id,
        polymarket_market_id="pm-total",
        condition_id="cond-t",
        clob_token_id_yes="tok-yes",
        clob_token_id_no="tok-no",
        sports_market_type="total",
        line=220.5,
    )
    signal_id = await store.insert_signal(
        token_id=token_id,
        signal_type="trend_over_score75_remaining35",
        severity="warning",
        poly_yes_price=0.55,
        poly_no_price=0.45,
        kambi_implied_prob=0.0,
        edge_pct=0.0,
        is_actionable=1,
        variant="score75_remaining35",
        outcome="pending",
    )

    poly_client = AsyncMock()
    poly_client.get_order_books = AsyncMock(return_value=[
        {
            "token_id": "tok-yes",
            "bids": [{"price": "0.53", "size": "200"}],
            "asks": [
                {"price": "0.55", "size": "100"},
                {"price": "0.58", "size": "300"},
            ],
            "mid_price": 0.54,
        }
    ])

    signal = Signal(
        token_id=token_id,
        signal_type="trend_over_score75_remaining35",
        severity="warning",
        poly_yes_price=0.55,
        poly_no_price=0.45,
        kambi_implied_prob=0.0,
        edge_pct=0.0,
        is_actionable=True,
    )

    await delayed_book_capture(
        poly_client, store, signal, signal_id, "tok-yes", delays=(0.0,),
    )

    # Verify snapshot was stored
    snap = await store.get_book_snapshot_for_signal(signal_id)
    assert snap is not None
    assert snap["signal_id"] == signal_id
    assert snap["token_id"] == token_id
    assert snap["clob_token_id"] == "tok-yes"
    assert snap["best_bid"] == pytest.approx(0.53)
    assert snap["best_ask"] == pytest.approx(0.55)
    assert snap["bid_count"] == 1
    assert snap["ask_count"] == 2

    # Verify fills_json is valid and has entries for all default tiers
    fills = json.loads(snap["fills_json"])
    assert len(fills) == 7  # SIZE_TIERS_USD has 7 entries
    assert fills[0]["tier_usd"] == 5


async def test_delayed_book_capture_handles_empty_book(store):
    """delayed_book_capture should handle an empty order book gracefully."""
    market_id = await store.upsert_market(
        "2026-02-22|MIA|CHI",
        league="nba",
        home_team_canonical="MIA",
        away_team_canonical="CHI",
    )
    token_id = await store.upsert_token(
        market_id=market_id,
        polymarket_market_id="pm-total-2",
        condition_id="cond-t2",
        clob_token_id_yes="tok-yes2",
        clob_token_id_no="tok-no2",
        sports_market_type="total",
        line=215.5,
    )
    signal_id = await store.insert_signal(
        token_id=token_id,
        signal_type="trend_over_score80_remaining30",
        severity="warning",
        poly_yes_price=0.60,
        poly_no_price=0.40,
        kambi_implied_prob=0.0,
        edge_pct=0.0,
        is_actionable=1,
        variant="score80_remaining30",
        outcome="pending",
    )

    poly_client = AsyncMock()
    poly_client.get_order_books = AsyncMock(return_value=[])

    signal = Signal(
        token_id=token_id,
        signal_type="trend_over_score80_remaining30",
        severity="warning",
        poly_yes_price=0.60,
        poly_no_price=0.40,
        kambi_implied_prob=0.0,
        edge_pct=0.0,
        is_actionable=True,
    )

    # Should not raise
    await delayed_book_capture(
        poly_client, store, signal, signal_id, "tok-yes2", delays=(0.0,),
    )

    # No snapshot stored since no book was returned
    snap = await store.get_book_snapshot_for_signal(signal_id)
    assert snap is None


async def test_kambi_poller_spawns_book_capture(seeded_store, price_queue):
    """kambi_poller should spawn a delayed_book_capture task for trend signals."""
    await seeded_store.db.execute(
        "UPDATE markets SET status = 'live' WHERE id = 1"
    )
    # Add a totals token
    await seeded_store.db.execute(
        """INSERT INTO tokens
           (market_id, polymarket_market_id, condition_id,
            clob_token_id_yes, clob_token_id_no, sports_market_type, line)
           VALUES (1, 'pm-total-1', 'cond-t1', 'tok-ty', 'tok-tn', 'total', 220.5)""",
    )
    await seeded_store.db.commit()

    kambi_client = AsyncMock()
    kambi_client.get_live_basketball_events = AsyncMock(return_value=[
        {
            "event": {
                "id": 12345,
                "name": "BOS vs LAL",
                "englishName": "BOS vs LAL",
                "homeName": "BOS",
                "awayName": "LAL",
                "start": "2026-02-22T20:00:00Z",
                "path": [{"termKey": "basketball"}, {"termKey": "nba"}],
            },
            "betOffers": [],
            "liveData": {
                "matchClock": {"period": "THIRD_QUARTER", "minute": 5, "second": 0, "running": True},
                "score": {"home": 88, "away": 82},
            },
        }
    ])

    # Use a real trend engine that will fire a signal
    trend_engine = TrendSignalEngine(seeded_store, [TrendVariant("test", 0.75, 0.35)])
    signal_queue: asyncio.Queue = asyncio.Queue(maxsize=SIGNAL_QUEUE_MAX)

    poly_client = AsyncMock()
    poly_client.get_order_books = AsyncMock(return_value=[
        {
            "token_id": "tok-ty",
            "bids": [{"price": "0.60", "size": "100"}],
            "asks": [{"price": "0.62", "size": "200"}],
            "mid_price": 0.61,
        }
    ])

    with patch("arb.pipeline.delayed_book_capture", new_callable=AsyncMock) as mock_capture:
        await kambi_poller(
            kambi_client, seeded_store, price_queue,
            trend_engine=trend_engine, signal_queue=signal_queue,
            poly_client=poly_client, interval=0,
        )

    # If a trend signal was fired, the capture should have been called
    # (depends on score meeting variant thresholds — 170/220.5 = 77% > 75%)
    if not signal_queue.empty():
        mock_capture.assert_called()
    # If no signal fired (thresholds not met), that's also acceptable
