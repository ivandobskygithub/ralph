"""Tests for the pipeline module — pollers and consumers."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from arb.config import SystemConfig
from arb.order_manager import OrderManager
from arb.pipeline import (
    PRICE_QUEUE_MAX,
    SIGNAL_QUEUE_MAX,
    kambi_poller,
    order_consumer,
    polymarket_discovery_poller,
    signal_consumer,
)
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
            kambi_criterion_label)
           VALUES (?, 'pm-123', 'cond-1', 'tok-yes', 'tok-no', 'moneyline',
                   'Moneyline')""",
        [market_id],
    )
    await store.db.execute(
        """INSERT INTO signals
           (token_id, signal_type, severity, is_actionable, acted_on,
            poly_yes_price, poly_no_price, kambi_implied_prob, edge_pct)
           VALUES (1, 'arb_opportunity', 'critical', 1, 0,
                   0.45, 0.55, 0.50, 0.05)""",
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


async def test_signal_consumer_calls_evaluate(price_queue, signal_queue):
    """signal_consumer should call engine.evaluate() for each PriceUpdate."""
    engine = AsyncMock(spec=SignalEngine)
    engine.evaluate = AsyncMock(return_value=None)

    price_update = PriceUpdate(
        token_id=1, source="polymarket", mid_price=0.55, implied_probability=0.55,
    )
    price_queue.put_nowait(price_update)

    # Run consumer with a timeout so it doesn't block forever
    task = asyncio.create_task(signal_consumer(engine, price_queue, signal_queue))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    engine.evaluate.assert_called_once_with(price_update)


async def test_signal_consumer_pushes_signal(price_queue, signal_queue):
    """signal_consumer should push non-None signals to signal_queue."""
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
    engine = AsyncMock(spec=SignalEngine)
    engine.evaluate = AsyncMock(return_value=signal)

    price_update = PriceUpdate(
        token_id=1, source="polymarket", mid_price=0.55, implied_probability=0.55,
    )
    price_queue.put_nowait(price_update)

    task = asyncio.create_task(signal_consumer(engine, price_queue, signal_queue))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not signal_queue.empty()
    queued_signal = signal_queue.get_nowait()
    assert queued_signal.token_id == 1
    assert queued_signal.edge_pct == 0.05


async def test_signal_consumer_handles_evaluate_error(price_queue, signal_queue):
    """signal_consumer should not crash on engine.evaluate() errors."""
    engine = AsyncMock(spec=SignalEngine)
    engine.evaluate = AsyncMock(side_effect=RuntimeError("test error"))

    price_update = PriceUpdate(
        token_id=1, source="polymarket", mid_price=0.55, implied_probability=0.55,
    )
    price_queue.put_nowait(price_update)

    task = asyncio.create_task(signal_consumer(engine, price_queue, signal_queue))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert signal_queue.empty()  # No signal pushed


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

    signal = Signal(
        token_id=1,
        signal_type="price_divergence",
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
            "betOffers": [],
            "liveData": {
                "matchClock": {"period": "FIRST_QUARTER", "minute": 5, "second": 30, "running": True},
                "score": {"home": 12, "away": 10},
            },
        }
    ])
    kambi_client.get_bet_offers = AsyncMock(return_value=[
        {
            "criterion": {"englishLabel": "Moneyline"},
            "suspended": False,
            "open": True,
            "outcomes": [
                {"label": "BOS", "participant": "BOS", "type": "OT_ONE", "odds": 1500, "line": None},
            ],
        }
    ])

    # Run poller once (interval=0)
    await kambi_poller(kambi_client, seeded_store, price_queue, interval=0)

    # Check game_state was inserted
    game_state = await seeded_store.get_latest_game_state(1)
    assert game_state is not None
    assert game_state["home_score"] == 12
    assert game_state["away_score"] == 10
    assert game_state["period"] == "Q1"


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
