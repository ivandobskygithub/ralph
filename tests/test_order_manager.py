"""Tests for the OrderManager module."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from arb.order_manager import (
    ORDER_TYPE_MAP,
    OrderManager,
    OrderRequest,
    build_clob_client,
)
from arb.store import StateStore


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def store(tmp_path):
    db_path = str(tmp_path / "test.db")
    s = StateStore(db_path)
    await s.initialize()
    # Seed a market and token so foreign keys pass
    market_id = await s.upsert_market(
        "nba:2026-02-22:BOS:LAL",
        league="nba",
        home_team_canonical="BOS",
        away_team_canonical="LAL",
    )
    await s.db.execute(
        """INSERT INTO tokens
           (market_id, polymarket_market_id, condition_id,
            clob_token_id_yes, clob_token_id_no, sports_market_type)
           VALUES (?, 'pm-123', 'cond-1', 'tok-yes', 'tok-no', 'moneyline')""",
        [market_id],
    )
    await s.db.execute(
        """INSERT INTO signals
           (token_id, signal_type, severity, is_actionable)
           VALUES (1, 'arb_opportunity', 'high', 1)""",
    )
    await s.db.commit()
    yield s
    await s.close()


def _make_request(**overrides) -> OrderRequest:
    defaults = dict(
        signal_id=1,
        token_id=1,
        clob_token_id="tok-yes",
        side="BUY",
        price=0.55,
        size=10.0,
        order_type="GTC",
    )
    defaults.update(overrides)
    return OrderRequest(**defaults)


def _mock_client():
    client = MagicMock()
    client.create_order.return_value = {"order": "signed-payload"}
    client.post_order.return_value = {"orderID": "poly-123"}
    return client


# ---------------------------------------------------------------------------
# Validation tests
# ---------------------------------------------------------------------------


class TestValidation:
    async def test_price_too_low(self, store):
        mgr = OrderManager(_mock_client(), store, dry_run=True)
        with pytest.raises(ValueError, match="price"):
            await mgr.execute(_make_request(price=0.001))

    async def test_price_too_high(self, store):
        mgr = OrderManager(_mock_client(), store, dry_run=True)
        with pytest.raises(ValueError, match="price"):
            await mgr.execute(_make_request(price=1.0))

    async def test_size_zero(self, store):
        mgr = OrderManager(_mock_client(), store, dry_run=True)
        with pytest.raises(ValueError, match="size"):
            await mgr.execute(_make_request(size=0))

    async def test_size_negative(self, store):
        mgr = OrderManager(_mock_client(), store, dry_run=True)
        with pytest.raises(ValueError, match="size"):
            await mgr.execute(_make_request(size=-5))

    async def test_invalid_side(self, store):
        mgr = OrderManager(_mock_client(), store, dry_run=True)
        with pytest.raises(ValueError, match="side"):
            await mgr.execute(_make_request(side="HOLD"))

    async def test_invalid_order_type(self, store):
        mgr = OrderManager(_mock_client(), store, dry_run=True)
        with pytest.raises(ValueError, match="order_type"):
            await mgr.execute(_make_request(order_type="IOC"))


# ---------------------------------------------------------------------------
# Dry-run tests
# ---------------------------------------------------------------------------


class TestDryRun:
    async def test_skips_clob_client_entirely(self, store):
        client = _mock_client()
        mgr = OrderManager(client, store, dry_run=True)

        result = await mgr.execute(_make_request())

        # In dry-run mode, the CLOB client should NOT be called at all
        client.create_order.assert_not_called()
        client.post_order.assert_not_called()
        assert result["status"] == "dry_run_logged"
        assert "order_id" in result

    async def test_persists_order_row(self, store):
        client = _mock_client()
        mgr = OrderManager(client, store, dry_run=True)

        result = await mgr.execute(_make_request())

        row = await store.db.execute(
            "SELECT * FROM orders WHERE id = ?", [result["order_id"]]
        )
        order = await row.fetchone()
        assert order["is_dry_run"] == 1
        assert order["status"] == "dry_run"
        assert order["side"] == "BUY"
        assert order["price"] == 0.55


# ---------------------------------------------------------------------------
# Live mode tests
# ---------------------------------------------------------------------------


class TestLiveMode:
    async def test_calls_create_and_post(self, store):
        client = _mock_client()
        mgr = OrderManager(client, store, dry_run=False)

        result = await mgr.execute(_make_request(is_live=True))

        client.create_order.assert_called_once()
        client.post_order.assert_called_once()
        assert result["status"] == "submitted"
        assert result["poly_order_id"] == "poly-123"
        assert "order_id" in result

    async def test_persists_live_order_row(self, store):
        client = _mock_client()
        mgr = OrderManager(client, store, dry_run=False)

        result = await mgr.execute(_make_request(is_live=True))

        row = await store.db.execute(
            "SELECT * FROM orders WHERE id = ?", [result["order_id"]]
        )
        order = await row.fetchone()
        assert order["is_dry_run"] == 0
        assert order["status"] == "live"
        assert order["poly_order_id"] == "poly-123"


# ---------------------------------------------------------------------------
# Failure tests
# ---------------------------------------------------------------------------


class TestFailure:
    async def test_create_order_failure_persists_and_reraises(self, store):
        client = _mock_client()
        client.create_order.side_effect = RuntimeError("signing failed")
        mgr = OrderManager(client, store, dry_run=False)

        with pytest.raises(RuntimeError, match="signing failed"):
            await mgr.execute(_make_request(is_live=True))

        row = await store.db.execute("SELECT * FROM orders WHERE status = 'failed'")
        order = await row.fetchone()
        assert order is not None
        assert order["error_msg"] == "signing failed"
        assert order["is_dry_run"] == 0

    async def test_post_order_failure_persists_and_reraises(self, store):
        client = _mock_client()
        client.post_order.side_effect = RuntimeError("network error")
        mgr = OrderManager(client, store, dry_run=False)

        with pytest.raises(RuntimeError, match="network error"):
            await mgr.execute(_make_request(is_live=True))

        row = await store.db.execute("SELECT * FROM orders WHERE status = 'failed'")
        order = await row.fetchone()
        assert order is not None
        assert order["error_msg"] == "network error"
        assert order["is_dry_run"] == 0


# ---------------------------------------------------------------------------
# build_clob_client tests
# ---------------------------------------------------------------------------


class TestBuildClobClient:
    def test_dry_run_returns_level0(self):
        from arb.config import SystemConfig

        config = SystemConfig(dry_run=True)
        client = build_clob_client(config)
        # Level 0 client: no key set
        assert client is not None

    def test_no_private_key_returns_level0(self):
        from arb.config import SystemConfig

        env = {"POLY_PRIVATE_KEY": ""}
        with patch.dict("os.environ", env, clear=False):
            # Remove POLY_PRIVATE_KEY if present
            import os
            os.environ.pop("POLY_PRIVATE_KEY", None)

            config = SystemConfig(dry_run=False)
            client = build_clob_client(config)
            assert client is not None


# ---------------------------------------------------------------------------
# ORDER_TYPE_MAP test
# ---------------------------------------------------------------------------


class TestOrderTypeMap:
    def test_all_types_mapped(self):
        assert set(ORDER_TYPE_MAP.keys()) == {"GTC", "GTD", "FOK", "FAK"}


# ---------------------------------------------------------------------------
# Live-failure watchdog tests
# ---------------------------------------------------------------------------


class TestWatchdog:
    async def test_halts_after_five_consecutive_failures(self, store):
        mgr = OrderManager(_mock_client(), store, dry_run=False)
        for _ in range(4):
            mgr._record_live_failure(RuntimeError("boom"))
        assert mgr.live_trading_halted is False
        mgr._record_live_failure(RuntimeError("boom"))
        assert mgr.live_trading_halted is True

    async def test_success_resets_failure_counter(self, store):
        mgr = OrderManager(_mock_client(), store, dry_run=False)
        for _ in range(4):
            mgr._record_live_failure(RuntimeError("boom"))
        mgr._record_live_success()
        for _ in range(4):
            mgr._record_live_failure(RuntimeError("boom"))
        assert mgr.live_trading_halted is False

    async def test_halted_live_execute_returns_live_halted(self, store):
        mgr = OrderManager(_mock_client(), store, dry_run=False)
        for _ in range(5):
            mgr._record_live_failure(RuntimeError("boom"))

        result = await mgr.execute(_make_request(is_live=True))

        assert result["status"] == "live_halted"
        row = await store.db.execute(
            "SELECT * FROM orders WHERE id = ?", [result["order_id"]]
        )
        order = await row.fetchone()
        assert order["status"] == "halted"
        assert "watchdog" in order["error_msg"]

    async def test_halted_dry_run_still_logs_normally(self, store):
        mgr = OrderManager(_mock_client(), store, dry_run=False)
        for _ in range(5):
            mgr._record_live_failure(RuntimeError("boom"))

        result = await mgr.execute(_make_request(is_live=False))
        assert result["status"] == "dry_run_logged"

    async def test_execute_failures_trip_the_watchdog(self, store):
        client = _mock_client()
        client.create_order.side_effect = RuntimeError("signing failed")
        mgr = OrderManager(client, store, dry_run=False)

        for _ in range(5):
            with pytest.raises(RuntimeError):
                await mgr.execute(_make_request(is_live=True))
        assert mgr.live_trading_halted is True

        # 6th order does not even reach the client
        client.create_order.reset_mock(side_effect=True)
        result = await mgr.execute(_make_request(is_live=True))
        assert result["status"] == "live_halted"
        client.create_order.assert_not_called()


# ---------------------------------------------------------------------------
# build_clob_client force_auth tests
# ---------------------------------------------------------------------------


class TestBuildClobClientForceAuth:
    def test_force_auth_without_private_key_raises(self):
        from arb.config import SystemConfig

        with patch.dict("os.environ", {}, clear=True):
            config = SystemConfig(dry_run=False)
            with pytest.raises(RuntimeError, match="POLY_PRIVATE_KEY"):
                build_clob_client(config, force_auth=True)

    def test_force_auth_without_key_raises_even_in_dry_run(self):
        from arb.config import SystemConfig

        with patch.dict("os.environ", {}, clear=True):
            config = SystemConfig(dry_run=True)
            with pytest.raises(RuntimeError, match="POLY_PRIVATE_KEY"):
                build_clob_client(config, force_auth=True)


# ---------------------------------------------------------------------------
# create_sell_order tests
# ---------------------------------------------------------------------------


class TestCreateSellOrder:
    async def test_price_snapped_down_to_tick_grid(self, store):
        from unittest.mock import AsyncMock

        client = _mock_client()
        mgr = OrderManager(client, store, dry_run=False)
        mgr.check_balance = AsyncMock(return_value=100.0)
        mgr.get_tick_size = AsyncMock(return_value=0.01)

        result = await mgr.create_sell_order(
            token_id=1, clob_token_id="tok-yes", price=0.999, size=10.0,
        )

        assert result["status"] == "submitted"
        order_args = client.create_order.call_args[0][0]
        assert order_args.price == pytest.approx(0.99)
        row = await store.db.execute(
            "SELECT * FROM orders WHERE id = ?", [result["order_id"]]
        )
        order = await row.fetchone()
        assert order["price"] == pytest.approx(0.99)
        assert order["side"] == "SELL"
        assert order["order_type"] == "GTC"
        assert order["is_dry_run"] == 0

    async def test_zero_balance_raises_value_error(self, store):
        from unittest.mock import AsyncMock

        client = _mock_client()
        mgr = OrderManager(client, store, dry_run=False)
        mgr.check_balance = AsyncMock(return_value=0.0)

        with pytest.raises(ValueError, match="balance is 0"):
            await mgr.create_sell_order(
                token_id=1, clob_token_id="tok-yes", price=0.95, size=10.0,
            )
        client.create_order.assert_not_called()

    async def test_size_adjusted_down_to_actual_balance(self, store):
        from unittest.mock import AsyncMock

        client = _mock_client()
        mgr = OrderManager(client, store, dry_run=False)
        mgr.check_balance = AsyncMock(return_value=4.0)
        mgr.get_tick_size = AsyncMock(return_value=0.01)

        result = await mgr.create_sell_order(
            token_id=1, clob_token_id="tok-yes", price=0.95, size=10.0,
        )

        row = await store.db.execute(
            "SELECT * FROM orders WHERE id = ?", [result["order_id"]]
        )
        order = await row.fetchone()
        assert order["size"] == pytest.approx(4.0)
