"""Tests for execution — EV-checked taker plan against the ask ladder."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from arb.execution import TakerPlan, fetch_asks, plan_taker_buy


# ---------------------------------------------------------------------------
# plan_taker_buy
# ---------------------------------------------------------------------------


class TestPlanTakerBuy:
    def test_walks_ladder_ascending(self):
        # Asks supplied descending — plan must sort and walk cheapest first
        asks = [
            {"price": "0.80", "size": "50"},
            {"price": "0.70", "size": "50"},
        ]
        plan = plan_taker_buy(asks, max_price=0.90, max_usd=1000.0)
        assert plan is not None
        assert plan.best_ask == pytest.approx(0.70)
        assert plan.price == pytest.approx(0.80)  # worst accepted level
        assert plan.shares == pytest.approx(100.0)
        assert plan.cost == pytest.approx(0.70 * 50 + 0.80 * 50)
        assert plan.avg_price == pytest.approx(plan.cost / plan.shares, abs=1e-4)

    def test_only_levels_at_or_below_max_price(self):
        asks = [
            {"price": "0.70", "size": "50"},
            {"price": "0.85", "size": "50"},
        ]
        plan = plan_taker_buy(asks, max_price=0.75, max_usd=1000.0)
        assert plan is not None
        assert plan.price == pytest.approx(0.70)
        assert plan.shares == pytest.approx(50.0)
        assert plan.cost == pytest.approx(35.0)

    def test_capped_by_max_usd(self):
        asks = [
            {"price": "0.70", "size": "50"},
            {"price": "0.80", "size": "50"},
        ]
        plan = plan_taker_buy(asks, max_price=0.96, max_usd=50.0)
        assert plan is not None
        # level 1: 50 sh @ 0.70 = $35; level 2: $15 left → 18.75 sh @ 0.80
        assert plan.shares == pytest.approx(68.75)
        assert plan.cost == pytest.approx(50.0)
        assert plan.price == pytest.approx(0.80)

    def test_empty_book_returns_none(self):
        assert plan_taker_buy([], max_price=0.90, max_usd=100.0) is None

    def test_none_asks_returns_none(self):
        assert plan_taker_buy(None, max_price=0.90, max_usd=100.0) is None

    def test_nothing_under_cap_returns_none(self):
        asks = [{"price": "0.95", "size": "100"}]
        assert plan_taker_buy(asks, max_price=0.90, max_usd=100.0) is None

    def test_cost_below_min_usd_returns_none(self):
        asks = [{"price": "0.50", "size": "1"}]  # $0.50 available
        assert plan_taker_buy(asks, max_price=0.90, max_usd=100.0, min_usd=1.0) is None

    def test_zero_max_usd_returns_none(self):
        asks = [{"price": "0.50", "size": "100"}]
        assert plan_taker_buy(asks, max_price=0.90, max_usd=0.0) is None

    def test_max_price_below_grid_returns_none(self):
        asks = [{"price": "0.50", "size": "100"}]
        assert plan_taker_buy(asks, max_price=0.005, max_usd=100.0) is None

    def test_malformed_entries_skipped(self):
        asks = [
            {"price": "abc", "size": "100"},   # bad price
            {"size": "100"},                    # missing price
            {"price": None, "size": "100"},     # None price
            {"price": "0.50", "size": "-5"},    # non-positive size
            {"price": "0", "size": "100"},      # non-positive price
            {"price": "0.60", "size": "20"},    # the only good level
        ]
        plan = plan_taker_buy(asks, max_price=0.90, max_usd=100.0)
        assert plan is not None
        assert plan.shares == pytest.approx(20.0)
        assert plan.price == pytest.approx(0.60)

    def test_all_malformed_returns_none(self):
        asks = [{"price": "x", "size": "y"}, {"foo": 1}]
        assert plan_taker_buy(asks, max_price=0.90, max_usd=100.0) is None

    def test_price_capped_at_099(self):
        asks = [{"price": "0.995", "size": "100"}]
        plan = plan_taker_buy(asks, max_price=0.999, max_usd=100.0)
        assert plan is not None
        assert plan.price == 0.99

    def test_returns_taker_plan_instance(self):
        asks = [{"price": "0.50", "size": "10"}]
        plan = plan_taker_buy(asks, max_price=0.90, max_usd=100.0)
        assert isinstance(plan, TakerPlan)


# ---------------------------------------------------------------------------
# fetch_asks
# ---------------------------------------------------------------------------


class TestFetchAsks:
    async def test_returns_asks(self):
        poly_client = AsyncMock()
        poly_client.get_order_books = AsyncMock(return_value=[
            {"token_id": "tok-1", "asks": [{"price": "0.70", "size": "50"}]},
        ])
        asks = await fetch_asks(poly_client, "tok-1" * 20)
        assert asks == [{"price": "0.70", "size": "50"}]

    async def test_none_on_client_exception(self):
        poly_client = AsyncMock()
        poly_client.get_order_books = AsyncMock(side_effect=RuntimeError("boom"))
        assert await fetch_asks(poly_client, "tok-1" * 20) is None

    async def test_none_on_empty_books(self):
        poly_client = AsyncMock()
        poly_client.get_order_books = AsyncMock(return_value=[])
        assert await fetch_asks(poly_client, "tok-1" * 20) is None

    async def test_empty_list_when_no_asks_key(self):
        poly_client = AsyncMock()
        poly_client.get_order_books = AsyncMock(return_value=[{"token_id": "t"}])
        assert await fetch_asks(poly_client, "tok-1" * 20) == []
