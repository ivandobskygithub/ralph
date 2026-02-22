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
    async def test_calls_create_not_post(self, store):
        client = _mock_client()
        mgr = OrderManager(client, store, dry_run=True)

        result = await mgr.execute(_make_request())

        client.create_order.assert_called_once()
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
        assert order["status"] == "pending"
        assert order["signed_order_json"] is not None
        assert "signed-payload" in order["signed_order_json"]
        assert order["side"] == "BUY"
        assert order["price"] == 0.55


# ---------------------------------------------------------------------------
# Live mode tests
# ---------------------------------------------------------------------------


class TestLiveMode:
    async def test_calls_create_and_post(self, store):
        client = _mock_client()
        mgr = OrderManager(client, store, dry_run=False)

        result = await mgr.execute(_make_request())

        client.create_order.assert_called_once()
        client.post_order.assert_called_once()
        assert result["status"] == "submitted"
        assert result["poly_order_id"] == "poly-123"
        assert "order_id" in result

    async def test_persists_live_order_row(self, store):
        client = _mock_client()
        mgr = OrderManager(client, store, dry_run=False)

        result = await mgr.execute(_make_request())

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
        mgr = OrderManager(client, store, dry_run=True)

        with pytest.raises(RuntimeError, match="signing failed"):
            await mgr.execute(_make_request())

        row = await store.db.execute("SELECT * FROM orders WHERE status = 'failed'")
        order = await row.fetchone()
        assert order is not None
        assert order["error_msg"] == "signing failed"

    async def test_post_order_failure_persists_and_reraises(self, store):
        client = _mock_client()
        client.post_order.side_effect = RuntimeError("network error")
        mgr = OrderManager(client, store, dry_run=False)

        with pytest.raises(RuntimeError, match="network error"):
            await mgr.execute(_make_request())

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
