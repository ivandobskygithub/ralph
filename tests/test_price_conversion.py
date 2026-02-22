"""Tests for arb.odds — odds conversion utilities."""

from __future__ import annotations

import pytest

from arb.odds import (
    american_to_implied,
    implied_to_american,
    kambi_line_to_points,
    kambi_odds_to_implied,
)


class TestKambiOddsToImplied:
    def test_even_odds(self):
        assert abs(kambi_odds_to_implied(2000) - 0.5) < 0.0001

    def test_favorite(self):
        # 1910 → 1/1.910 ≈ 0.5236
        assert abs(kambi_odds_to_implied(1910) - 0.5236) < 0.0001

    def test_underdog(self):
        # 3000 → 1/3.0 ≈ 0.3333
        assert abs(kambi_odds_to_implied(3000) - 0.3333) < 0.0001

    def test_heavy_favorite(self):
        # 1100 → 1/1.1 ≈ 0.9091
        assert abs(kambi_odds_to_implied(1100) - 0.9091) < 0.0001


class TestKambiLineToPoints:
    def test_negative(self):
        assert kambi_line_to_points(-4500) == -4.5

    def test_positive(self):
        assert kambi_line_to_points(5500) == 5.5

    def test_zero(self):
        assert kambi_line_to_points(0) == 0.0

    def test_large_line(self):
        assert kambi_line_to_points(220500) == 220.5


class TestAmericanToImplied:
    def test_favorite(self):
        # -110 → 110/210 ≈ 0.5238
        assert abs(american_to_implied("-110") - 0.5238) < 0.0001

    def test_underdog(self):
        # +150 → 100/250 = 0.4
        assert abs(american_to_implied("+150") - 0.4) < 0.0001

    def test_even(self):
        # +100 → 100/200 = 0.5
        assert abs(american_to_implied("+100") - 0.5) < 0.0001

    def test_heavy_favorite(self):
        # -300 → 300/400 = 0.75
        assert abs(american_to_implied("-300") - 0.75) < 0.0001


class TestImpliedToAmerican:
    def test_favorite(self):
        result = implied_to_american(0.5238)
        assert result.startswith("-")

    def test_underdog(self):
        result = implied_to_american(0.4)
        assert result.startswith("+")

    def test_even(self):
        result = implied_to_american(0.5)
        assert result.startswith("-") or result == "+100"

    def test_invalid_zero(self):
        with pytest.raises(ValueError):
            implied_to_american(0.0)

    def test_invalid_one(self):
        with pytest.raises(ValueError):
            implied_to_american(1.0)


class TestRoundTrip:
    @pytest.mark.parametrize("prob", [0.3, 0.4, 0.5, 0.6, 0.7, 0.8])
    def test_round_trip_implied(self, prob: float):
        american = implied_to_american(prob)
        recovered = american_to_implied(american)
        assert abs(recovered - prob) < 0.01
