"""Tests for arb.odds conversion utilities."""

from __future__ import annotations

import pytest

from arb.odds import (
    american_to_implied,
    implied_to_american,
    kambi_line_to_points,
    kambi_odds_to_implied,
)


class TestKambiOddsToImplied:
    def test_standard_conversion(self):
        assert kambi_odds_to_implied(1910) == pytest.approx(0.5236, abs=0.0001)

    def test_even_odds(self):
        assert kambi_odds_to_implied(2000) == pytest.approx(0.5, abs=0.0001)

    def test_heavy_favorite(self):
        assert kambi_odds_to_implied(1100) == pytest.approx(0.9091, abs=0.0001)

    def test_heavy_underdog(self):
        assert kambi_odds_to_implied(5000) == pytest.approx(0.2, abs=0.0001)


class TestKambiLineToPoints:
    def test_negative_line(self):
        assert kambi_line_to_points(-4500) == -4.5

    def test_positive_line(self):
        assert kambi_line_to_points(3500) == 3.5

    def test_zero_line(self):
        assert kambi_line_to_points(0) == 0.0

    def test_whole_number(self):
        assert kambi_line_to_points(-7000) == -7.0


class TestAmericanToImplied:
    def test_negative_odds(self):
        assert american_to_implied("-110") == pytest.approx(0.5238, abs=0.0001)

    def test_positive_odds(self):
        assert american_to_implied("+150") == pytest.approx(0.4, abs=0.0001)

    def test_heavy_favorite(self):
        assert american_to_implied("-300") == pytest.approx(0.75, abs=0.0001)

    def test_even_odds(self):
        assert american_to_implied("+100") == pytest.approx(0.5, abs=0.0001)

    def test_minus_100(self):
        assert american_to_implied("-100") == pytest.approx(0.5, abs=0.0001)


class TestImpliedToAmerican:
    def test_favorite(self):
        result = implied_to_american(0.5238)
        assert result.startswith("-")
        assert int(result) == pytest.approx(-110, abs=1)

    def test_underdog(self):
        result = implied_to_american(0.4)
        assert result.startswith("+")
        assert int(result) == pytest.approx(150, abs=1)

    def test_boundary_values(self):
        with pytest.raises(ValueError):
            implied_to_american(0.0)
        with pytest.raises(ValueError):
            implied_to_american(1.0)

    def test_even(self):
        result = implied_to_american(0.5)
        assert result in ("-100", "+100")
