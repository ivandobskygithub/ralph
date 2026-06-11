"""Tests for the fill simulation module."""

from __future__ import annotations

import pytest

from arb.fills import SIZE_TIERS_USD, simulate_fills


def test_default_tiers():
    """SIZE_TIERS_USD should match the expected default values."""
    assert SIZE_TIERS_USD == [5, 10, 25, 50, 100, 250, 500]


def test_empty_book():
    """Empty ask book should yield 0 shares and full unfilled for every tier."""
    results = simulate_fills([])
    assert len(results) == len(SIZE_TIERS_USD)
    for r in results:
        assert r["shares"] == 0
        assert r["unfilled_usd"] == r["tier_usd"]
        assert r["avg_price"] == 0
        assert r["worst_price"] == 0


def test_single_ask_level_enough_liquidity():
    """Single ask level with plenty of shares should fill small tiers completely."""
    asks = [{"price": 0.50, "size": 1000}]
    results = simulate_fills(asks, size_tiers=[5, 10])

    # $5 at $0.50/share → 10 shares
    r5 = results[0]
    assert r5["tier_usd"] == 5
    assert r5["shares"] == pytest.approx(10.0)
    assert r5["avg_price"] == pytest.approx(0.50)
    assert r5["worst_price"] == pytest.approx(0.50)
    assert r5["total_cost"] == pytest.approx(5.0)
    assert r5["unfilled_usd"] == pytest.approx(0.0)

    # $10 at $0.50/share → 20 shares
    r10 = results[1]
    assert r10["shares"] == pytest.approx(20.0)
    assert r10["unfilled_usd"] == pytest.approx(0.0)


def test_single_ask_level_partial_fill():
    """Single ask level with limited shares should partially fill larger tiers."""
    # 50 shares at $0.40/share = $20 max capacity
    asks = [{"price": 0.40, "size": 50}]
    results = simulate_fills(asks, size_tiers=[10, 50])

    # $10 tier: 10/0.40 = 25 shares, fully filled
    r10 = results[0]
    assert r10["shares"] == pytest.approx(25.0)
    assert r10["unfilled_usd"] == pytest.approx(0.0)

    # $50 tier: only 50 shares available, costing $20, leaving $30 unfilled
    r50 = results[1]
    assert r50["shares"] == pytest.approx(50.0)
    assert r50["total_cost"] == pytest.approx(20.0)
    assert r50["unfilled_usd"] == pytest.approx(30.0)


def test_multiple_ask_levels_walks_ladder():
    """Multiple ask levels should be walked from cheapest to most expensive."""
    asks = [
        {"price": 0.50, "size": 20},   # $10 capacity
        {"price": 0.60, "size": 100},  # $60 capacity
    ]
    results = simulate_fills(asks, size_tiers=[25])

    r = results[0]
    # First 20 shares at $0.50 = $10, then 25 more at $0.60 = $15
    assert r["shares"] == pytest.approx(45.0, abs=0.01)
    assert r["total_cost"] == pytest.approx(25.0, abs=0.01)
    assert r["worst_price"] == pytest.approx(0.60)
    # avg_price = 25 / 45 = 0.5556
    assert r["avg_price"] == pytest.approx(25.0 / 45.0, abs=0.001)
    assert r["unfilled_usd"] == pytest.approx(0.0, abs=0.01)


def test_unsorted_asks_are_sorted():
    """Asks not in ascending price order should still be processed correctly."""
    asks = [
        {"price": 0.70, "size": 100},
        {"price": 0.50, "size": 20},
    ]
    results = simulate_fills(asks, size_tiers=[10])

    r = results[0]
    # Should fill from $0.50 first: 10/0.50 = 20 shares
    assert r["shares"] == pytest.approx(20.0)
    assert r["avg_price"] == pytest.approx(0.50)
    assert r["worst_price"] == pytest.approx(0.50)


def test_book_too_thin():
    """$500 tier should report unfilled when total book depth < $500."""
    asks = [
        {"price": 0.55, "size": 100},  # $55 capacity
        {"price": 0.60, "size": 200},  # $120 capacity
    ]
    # Total capacity = $175
    results = simulate_fills(asks, size_tiers=[500])

    r = results[0]
    assert r["shares"] == pytest.approx(300.0)
    assert r["total_cost"] == pytest.approx(175.0)
    assert r["unfilled_usd"] == pytest.approx(325.0)
    assert r["worst_price"] == pytest.approx(0.60)


def test_custom_tiers():
    """Custom size_tiers should override defaults."""
    asks = [{"price": 0.50, "size": 1000}]
    results = simulate_fills(asks, size_tiers=[1, 2])
    assert len(results) == 2
    assert results[0]["tier_usd"] == 1
    assert results[1]["tier_usd"] == 2
