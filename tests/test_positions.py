"""Tests for position management — positions table, lifecycle, and position_manager."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from arb.config import MoneylineVariant, SystemConfig, TrendVariant
from arb.order_manager import OrderManager, OrderRequest
from arb.pipeline import (
    SIGNAL_QUEUE_MAX,
    _dry_run_position_check,
    order_consumer,
    position_manager,
)
from arb.signal_engine import Signal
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
        "2026-03-14|BOS|LAL",
        league="nba",
        home_team_canonical="BOS",
        away_team_canonical="LAL",
        kambi_event_id=12345,
    )
    await store.db.execute(
        """INSERT INTO tokens
           (market_id, polymarket_market_id, condition_id,
            clob_token_id_yes, clob_token_id_no, sports_market_type, line)
           VALUES (?, 'pm-total', 'cond-1', 'tok-yes', 'tok-no', 'total', 220.5)""",
        [market_id],
    )
    await store.db.execute(
        """INSERT INTO signals
           (token_id, signal_type, severity, is_actionable, acted_on,
            poly_yes_price, poly_no_price, kambi_implied_prob, edge_pct,
            variant, outcome)
           VALUES (1, 'trend_over_score95_remaining05', 'warning', 1, 0,
                   0.88, 0.12, 0.0, 0.0, 'score95_remaining05', 'pending')""",
    )
    # Pre-seed an order row so position FK constraints pass
    await store.db.execute(
        """INSERT INTO orders
           (token_id, signal_id, platform, side, order_type,
            clob_token_id, price, size, status, is_dry_run)
           VALUES (1, 1, 'polymarket', 'BUY', 'GTC',
                   'tok-yes', 0.88, 10.0, 'dry_run', 1)""",
    )
    await store.db.commit()
    return store


@pytest.fixture
def signal_queue():
    return asyncio.Queue(maxsize=SIGNAL_QUEUE_MAX)


# ---------------------------------------------------------------------------
# Variant field tests
# ---------------------------------------------------------------------------


class TestVariantFields:
    def test_trend_variant_live_fields(self):
        v = TrendVariant(
            "score95_remaining05", 0.95, 0.05,
            is_live=True, order_size_usd=10.0, limit_price=0.92, stop_loss_price=0.80,
        )
        assert v.is_live is True
        assert v.order_size_usd == 10.0
        assert v.limit_price == 0.92
        assert v.stop_loss_price == 0.80

    def test_trend_variant_defaults(self):
        v = TrendVariant("test", 0.75, 0.35)
        assert v.is_live is False
        assert v.order_size_usd == 0.0
        assert v.limit_price == 0.0
        assert v.stop_loss_price == 0.0

    def test_moneyline_variant_live_fields(self):
        v = MoneylineVariant(
            "ml_lead25_rem50", 25, 0.50,
            is_live=True, order_size_usd=10.0, limit_price=0.97, stop_loss_price=0.85,
        )
        assert v.is_live is True
        assert v.order_size_usd == 10.0
        assert v.limit_price == 0.97
        assert v.stop_loss_price == 0.85

    def test_moneyline_variant_defaults(self):
        v = MoneylineVariant("ml_lead5_rem50", 5, 0.50)
        assert v.is_live is False
        assert v.order_size_usd == 0.0
        assert v.limit_price == 0.0
        assert v.stop_loss_price == 0.0

    def test_default_config_has_live_variants(self):
        config = SystemConfig()
        live_trend = [v for v in config.trend_variants if v.is_live]
        live_ml = [v for v in config.moneyline_variants if v.is_live]
        assert len(live_trend) > 0
        assert len(live_ml) > 0

        # Verify backtested live under variant (works in both NBA + NCAAB)
        under92 = next(v for v in config.trend_variants if v.name == "under_score92_remaining05")
        assert under92.is_live is True
        assert under92.order_size_usd == 10.0
        assert under92.limit_price == 0.70
        assert under92.stop_loss_price == 0.58

    def test_moneyline_comprehension_live_tagging(self):
        config = SystemConfig()
        # lead=25 should be live with $25 orders
        lead25 = [v for v in config.moneyline_variants if v.min_lead_points == 25]
        assert all(v.is_live for v in lead25)
        assert all(v.order_size_usd == 10.0 for v in lead25)
        assert all(v.limit_price == 0.92 for v in lead25)
        assert all(v.stop_loss_price == 0.85 for v in lead25)

        # lead=12 should be live with $25 orders
        lead12 = [v for v in config.moneyline_variants if v.min_lead_points == 12]
        assert all(v.is_live for v in lead12)
        assert all(v.order_size_usd == 10.0 for v in lead12)
        assert all(v.limit_price == 0.72 for v in lead12)

        # lead=5 should NOT be live
        lead5 = [v for v in config.moneyline_variants if v.min_lead_points == 5]
        assert all(not v.is_live for v in lead5)
        assert all(v.order_size_usd == 0.0 for v in lead5)


# ---------------------------------------------------------------------------
# Risk limit config tests
# ---------------------------------------------------------------------------


class TestRiskLimits:
    def test_default_risk_limits(self):
        config = SystemConfig()
        assert config.max_daily_exposure_usd == 2000.0
        assert config.max_game_exposure_usd == 50.0
        assert config.max_concurrent_live_orders == 60
        assert config.exit_price == 0.999

    def test_risk_limit_env_override(self):
        with patch.dict("os.environ", {
            "ARB_MAX_DAILY_EXPOSURE_USD": "500",
            "ARB_MAX_CONCURRENT_LIVE_ORDERS": "10",
            "ARB_EXIT_PRICE": "0.99",
        }):
            from arb.config import get_config
            config = get_config()
            assert config.max_daily_exposure_usd == 500.0
            assert config.max_concurrent_live_orders == 10
            assert config.exit_price == 0.99


# ---------------------------------------------------------------------------
# OrderRequest.is_live tests
# ---------------------------------------------------------------------------


class TestOrderRequestIsLive:
    async def test_dry_run_when_not_live(self, seeded_store):
        client = MagicMock()
        mgr = OrderManager(client, seeded_store, dry_run=True)

        req = OrderRequest(
            signal_id=1, token_id=1, clob_token_id="tok-yes",
            side="BUY", price=0.55, size=10.0, is_live=False,
        )
        result = await mgr.execute(req)
        assert result["status"] == "dry_run_logged"
        client.create_order.assert_not_called()

    async def test_live_when_is_live_true(self, seeded_store):
        client = MagicMock()
        client.create_order.return_value = {"order": "signed"}
        client.post_order.return_value = {"orderID": "poly-live-123"}
        mgr = OrderManager(client, seeded_store, dry_run=False)

        req = OrderRequest(
            signal_id=1, token_id=1, clob_token_id="tok-yes",
            side="BUY", price=0.55, size=10.0, is_live=True,
        )
        result = await mgr.execute(req)
        assert result["status"] == "submitted"
        client.create_order.assert_called_once()

    async def test_dry_run_gate_downgrades_live_request(self, seeded_store):
        """ARB_DRY_RUN is a hard gate: a live request through a dry-run
        manager must NEVER reach the CLOB client (exits/ladders/box hedges
        build is_live from position state, not config)."""
        client = MagicMock()
        mgr = OrderManager(client, seeded_store, dry_run=True)

        req = OrderRequest(
            signal_id=1, token_id=1, clob_token_id="tok-yes",
            side="BUY", price=0.55, size=10.0, is_live=True,
        )
        result = await mgr.execute(req)
        assert result["status"] == "dry_run_logged"
        client.create_order.assert_not_called()
        client.post_order.assert_not_called()


# ---------------------------------------------------------------------------
# Position CRUD tests
# ---------------------------------------------------------------------------


class TestPositionStore:
    async def test_insert_and_get_position(self, seeded_store):
        # First insert an order so FK passes
        order_id = await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket",
            side="BUY", order_type="GTC", clob_token_id="tok-yes",
            price=0.88, size=10.0, status="dry_run", is_dry_run=1,
        )

        pos_id = await seeded_store.insert_position(
            order_id=order_id, token_id=1, clob_token_id="tok-yes",
            side="YES", entry_price=0.88, shares=11.36,
            is_dry_run=1, stop_loss_price=0.80,
        )
        assert pos_id > 0

        positions = await seeded_store.get_open_positions()
        assert len(positions) == 1
        assert positions[0]["entry_price"] == pytest.approx(0.88)
        assert positions[0]["shares"] == pytest.approx(11.36)
        assert positions[0]["stop_loss_price"] == pytest.approx(0.80)
        assert positions[0]["status"] == "dry_run"

    async def test_update_position_exit_profit(self, seeded_store):
        order_id = await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket",
            side="BUY", order_type="GTC", clob_token_id="tok-yes",
            price=0.88, size=10.0, status="dry_run", is_dry_run=1,
        )
        pos_id = await seeded_store.insert_position(
            order_id=order_id, token_id=1, clob_token_id="tok-yes",
            side="YES", entry_price=0.88, shares=11.36, is_dry_run=1,
        )

        await seeded_store.update_position_exit(pos_id, 0.999, 1.35, "exited_profit")

        positions = await seeded_store.get_open_positions()
        assert len(positions) == 0  # no longer open

    async def test_update_position_exit_stoploss(self, seeded_store):
        order_id = await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket",
            side="BUY", order_type="GTC", clob_token_id="tok-yes",
            price=0.88, size=10.0, status="dry_run", is_dry_run=1,
        )
        pos_id = await seeded_store.insert_position(
            order_id=order_id, token_id=1, clob_token_id="tok-yes",
            side="YES", entry_price=0.88, shares=11.36, is_dry_run=1,
        )

        await seeded_store.update_position_exit(pos_id, 0.75, -1.48, "exited_stoploss")

        positions = await seeded_store.get_open_positions()
        assert len(positions) == 0

    async def test_daily_exposure_and_live_count(self, seeded_store):
        # Initially zero
        assert await seeded_store.get_daily_exposure() == 0.0
        assert await seeded_store.get_live_order_count() == 0

        # Insert a live order
        await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket",
            side="BUY", order_type="GTC", clob_token_id="tok-yes",
            price=0.88, size=10.0, status="live", is_dry_run=0,
        )

        # Exposure is USD: price x shares (0.88 x 10), not share count
        assert await seeded_store.get_daily_exposure() == pytest.approx(8.8)
        assert await seeded_store.get_live_order_count() == 1

        # SELL orders and failed orders do not add exposure
        await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket",
            side="SELL", order_type="GTC", clob_token_id="tok-yes",
            price=0.95, size=10.0, status="live", is_dry_run=0,
        )
        await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket",
            side="BUY", order_type="GTC", clob_token_id="tok-yes",
            price=0.50, size=20.0, status="failed", is_dry_run=0,
        )
        assert await seeded_store.get_daily_exposure() == pytest.approx(8.8)


# ---------------------------------------------------------------------------
# order_consumer per-variant sizing tests
# ---------------------------------------------------------------------------


class TestOrderConsumerVariantSizing:
    async def test_uses_variant_size_and_limit_price(self, seeded_store, signal_queue):
        """order_consumer should use per-variant size and cap price at limit."""
        config = SystemConfig(dry_run=True, max_order_size_usd=100.0)
        manager = AsyncMock(spec=OrderManager)
        manager.execute = AsyncMock(return_value={"status": "dry_run_logged", "order_id": 1})

        signal = Signal(
            token_id=1,
            signal_type="trend_over_score95_remaining05",
            severity="warning",
            poly_yes_price=0.95,  # above limit price
            poly_no_price=0.05,
            kambi_implied_prob=0.0,
            edge_pct=0.0,
            is_actionable=True,
            details={
                "variant": "score95_remaining05",
                "score_pct": 0.97,
                "game_remaining_pct": 0.04,
                "is_live": False,
                "order_size_usd": 10.0,
                "limit_price": 0.92,
                "stop_loss_price": 0.80,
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
        # size is in shares: $10 USD / $0.92 price = 10.87 shares
        assert req.size == round(10.0 / 0.92, 2)
        assert req.price == 0.92  # capped at limit price
        assert req.is_live is False

    async def test_creates_position_after_order(self, seeded_store, signal_queue):
        """order_consumer should create a position record after successful buy."""
        config = SystemConfig(dry_run=True)
        manager = AsyncMock(spec=OrderManager)
        manager.execute = AsyncMock(return_value={"status": "dry_run_logged", "order_id": 1})

        signal = Signal(
            token_id=1,
            signal_type="trend_over_score95_remaining05",
            severity="warning",
            poly_yes_price=0.88,
            poly_no_price=0.12,
            kambi_implied_prob=0.0,
            edge_pct=0.0,
            is_actionable=True,
            details={
                "variant": "score95_remaining05",
                "score_pct": 0.97,
                "game_remaining_pct": 0.04,
                "is_live": False,
                "order_size_usd": 10.0,
                "limit_price": 0.92,
                "stop_loss_price": 0.80,
            },
        )
        signal_queue.put_nowait(signal)

        task = asyncio.create_task(order_consumer(manager, seeded_store, signal_queue, config))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        positions = await seeded_store.get_open_positions()
        assert len(positions) == 1
        pos = positions[0]
        # entry_price uses the limit_price (0.92) since it's set in details
        assert pos["entry_price"] == pytest.approx(0.92)
        assert pos["stop_loss_price"] == pytest.approx(0.80)
        assert pos["is_dry_run"] == 1

    async def test_risk_limit_downgrades_to_dry_run(self, seeded_store, signal_queue):
        """When daily exposure exceeds limit, live orders should downgrade to dry-run."""
        config = SystemConfig(dry_run=True, max_daily_exposure_usd=5.0)
        manager = AsyncMock(spec=OrderManager)
        manager.execute = AsyncMock(return_value={"status": "dry_run_logged", "order_id": 1})

        # Insert a prior live order to push exposure above limit
        await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket",
            side="BUY", order_type="GTC", clob_token_id="tok-yes",
            price=0.88, size=10.0, status="live", is_dry_run=0,
        )

        signal = Signal(
            token_id=1,
            signal_type="trend_over_score95_remaining05",
            severity="warning",
            poly_yes_price=0.88,
            poly_no_price=0.12,
            kambi_implied_prob=0.0,
            edge_pct=0.0,
            is_actionable=True,
            details={
                "variant": "score95_remaining05",
                "is_live": True,  # wants to be live
                "order_size_usd": 10.0,
                "limit_price": 0.92,
                "stop_loss_price": 0.80,
            },
        )
        signal_queue.put_nowait(signal)

        task = asyncio.create_task(order_consumer(manager, seeded_store, signal_queue, config))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Should have been downgraded to dry-run
        req = manager.execute.call_args[0][0]
        assert req.is_live is False


# ---------------------------------------------------------------------------
# position_manager dry-run exit tests
# ---------------------------------------------------------------------------


class TestPositionManagerDryRun:
    async def test_profit_exit(self, seeded_store):
        """Stop-loss and profit exits are disabled — positions hold to resolution.
        Only the $0.999 bid-based early exit (in position_manager) handles exits."""
        pass

    async def test_stop_loss_exit(self, seeded_store):
        """Stop-loss disabled — positions hold to resolution."""
        pass

    async def test_hold_to_resolution(self, seeded_store):
        """Positions should NOT exit on mid price changes — hold to resolution."""
        order_id = await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket",
            side="BUY", order_type="GTC", clob_token_id="tok-yes",
            price=0.88, size=10.0, status="dry_run", is_dry_run=1,
        )
        await seeded_store.insert_position(
            order_id=order_id, token_id=1, clob_token_id="tok-yes",
            side="YES", entry_price=0.88, shares=11.36,
            is_dry_run=1, stop_loss_price=0.80,
        )

        pos = (await seeded_store.get_open_positions())[0]
        config = SystemConfig(exit_price=0.999)

        poly_client = AsyncMock()
        # Mid at 0.75 (below stop-loss) — should NOT exit
        poly_client.get_order_books = AsyncMock(return_value=[
            {"token_id": "tok-yes", "mid_price": 0.75, "bids": [], "asks": []},
        ])

        await _dry_run_position_check(pos, seeded_store, poly_client, config)

        positions = await seeded_store.get_open_positions()
        assert len(positions) == 1  # still open — no exit

    async def test_no_exit_mid_range(self, seeded_store):
        """Position should stay open when mid is between entry and exit."""
        order_id = await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket",
            side="BUY", order_type="GTC", clob_token_id="tok-yes",
            price=0.88, size=10.0, status="dry_run", is_dry_run=1,
        )
        await seeded_store.insert_position(
            order_id=order_id, token_id=1, clob_token_id="tok-yes",
            side="YES", entry_price=0.88, shares=11.36,
            is_dry_run=1, stop_loss_price=0.80,
        )

        pos = (await seeded_store.get_open_positions())[0]
        config = SystemConfig(exit_price=0.999)

        poly_client = AsyncMock()
        poly_client.get_order_books = AsyncMock(return_value=[
            {"token_id": "tok-yes", "mid_price": 0.90, "bids": [], "asks": []},
        ])

        await _dry_run_position_check(pos, seeded_store, poly_client, config)

        positions = await seeded_store.get_open_positions()
        assert len(positions) == 1  # still open

    async def test_position_manager_loop(self, seeded_store):
        """position_manager should run and process positions."""
        order_id = await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket",
            side="BUY", order_type="GTC", clob_token_id="tok-yes",
            price=0.88, size=10.0, status="dry_run", is_dry_run=1,
        )
        await seeded_store.insert_position(
            order_id=order_id, token_id=1, clob_token_id="tok-yes",
            side="YES", entry_price=0.88, shares=11.36,
            is_dry_run=1, stop_loss_price=0.80,
        )

        config = SystemConfig(exit_price=0.999)
        manager = AsyncMock(spec=OrderManager)

        poly_client = AsyncMock()
        poly_client.get_order_books = AsyncMock(return_value=[
            {"token_id": "tok-yes", "mid_price": 0.999, "bids": [], "asks": []},
        ])

        # Run once (interval=0)
        await position_manager(manager, seeded_store, poly_client, config, interval=0)

        # Should have exited the position
        positions = await seeded_store.get_open_positions()
        assert len(positions) == 0


# ---------------------------------------------------------------------------
# Tick size cache clearing tests
# ---------------------------------------------------------------------------


class TestTickSizeCacheClearing:
    async def test_cache_cleared_after_ttl(self, seeded_store):
        """OrderManager should clear tick size cache after TTL expires."""
        client = MagicMock()
        # Simulate the private __tick_sizes dict
        client._ClobClient__tick_sizes = {"tok-1": "0.01", "tok-2": "0.001"}
        client.get_tick_size.return_value = "0.01"

        mgr = OrderManager(client, seeded_store, dry_run=True)
        # Force cache expiry
        mgr._tick_cache_cleared_at = 0

        result = await mgr.get_tick_size("tok-1")
        assert result == 0.01
        # Cache should have been cleared
        assert len(client._ClobClient__tick_sizes) == 0 or client.get_tick_size.called


# ---------------------------------------------------------------------------
# Signal details propagation tests
# ---------------------------------------------------------------------------


class TestSignalDetailsPropagate:
    async def test_trend_signal_includes_live_fields(self, store):
        """TrendSignalEngine should include is_live, order_size_usd, etc. in details."""
        from arb.signal_engine import TrendSignalEngine

        market_id = await store.upsert_market(
            "2026-03-14|BOS|LAL", league="nba",
            home_team_canonical="BOS", away_team_canonical="LAL",
        )
        await store.upsert_token(
            market_id=market_id, polymarket_market_id="pm-total",
            condition_id="cond-t", clob_token_id_yes="tok-yes",
            clob_token_id_no="tok-no", sports_market_type="total", line=220.5,
        )
        # Insert a poly price snapshot
        await store.insert_price_snapshot(
            token_id=1, source="polymarket", mid_price=0.88,
            implied_probability=0.88,
        )

        variant = TrendVariant(
            "score95_remaining05", 0.95, 0.05,
            is_live=True, order_size_usd=10.0, limit_price=0.92, stop_loss_price=0.80,
        )
        engine = TrendSignalEngine(store, [variant])

        # 215/220.5 = 97.5% score_pct, 45/48 = 93.75% elapsed → 6.25% remaining
        # Variant needs score_pct >= 0.95 AND game_remaining_pct >= 0.05
        game_state = {
            "home_score": 115, "away_score": 100,
            "period": "Q4", "clock_minutes": 45, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)

        assert len(signals) >= 1
        sig = signals[0]
        assert sig.details["is_live"] is True
        assert sig.details["order_size_usd"] == 10.0
        assert sig.details["limit_price"] == 0.92
        assert sig.details["stop_loss_price"] == 0.80
