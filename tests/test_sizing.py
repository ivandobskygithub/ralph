"""Tests for sizing — Wilson lower bound, Kelly fraction/stake, entry sizing."""

from __future__ import annotations

import pytest

from arb.sizing import (
    conservative_win_prob,
    kelly_fraction,
    kelly_stake,
    stake_for_entry,
    wilson_lower_bound,
)


# ---------------------------------------------------------------------------
# wilson_lower_bound
# ---------------------------------------------------------------------------


class TestWilsonLowerBound:
    def test_perfect_record_small_sample_is_sharply_discounted(self):
        # 100% over 14 games bounds to ~0.78, not 1.0
        assert wilson_lower_bound(14, 14) == pytest.approx(0.7847, abs=0.001)

    def test_zero_games_returns_zero(self):
        assert wilson_lower_bound(0, 0) == 0.0

    def test_negative_games_returns_zero(self):
        assert wilson_lower_bound(5, -1) == 0.0

    def test_zero_wins_returns_zero(self):
        assert wilson_lower_bound(0, 20) == 0.0

    def test_p_hat_clamped_above_one(self):
        # wins > n must clamp p_hat to 1.0, same as a perfect record
        assert wilson_lower_bound(20, 14) == wilson_lower_bound(14, 14)

    def test_p_hat_clamped_below_zero(self):
        # negative wins clamp to 0 — bound stays non-negative
        assert wilson_lower_bound(-5, 14) == 0.0

    def test_bound_below_raw_rate(self):
        raw = 80 / 100
        assert wilson_lower_bound(80, 100) < raw

    def test_bound_tightens_with_larger_sample(self):
        small = wilson_lower_bound(8, 10)
        large = wilson_lower_bound(800, 1000)
        assert large > small

    def test_large_sample_approaches_raw_rate(self):
        assert wilson_lower_bound(90_000, 100_000) == pytest.approx(0.90, abs=0.005)


# ---------------------------------------------------------------------------
# conservative_win_prob
# ---------------------------------------------------------------------------


class TestConservativeWinProb:
    def test_matches_wilson_on_implied_counts(self):
        assert conservative_win_prob(0.8, 50) == pytest.approx(
            wilson_lower_bound(40, 50)
        )

    def test_zero_prob_returns_zero(self):
        assert conservative_win_prob(0.0, 100) == 0.0

    def test_zero_games_returns_zero(self):
        assert conservative_win_prob(0.9, 0) == 0.0

    def test_negative_inputs_return_zero(self):
        assert conservative_win_prob(-0.5, 10) == 0.0
        assert conservative_win_prob(0.5, -10) == 0.0

    def test_perfect_estimate_over_14_games(self):
        # est 1.0 over 14 games — same ~0.78 discount as the raw bound
        assert conservative_win_prob(1.0, 14) == pytest.approx(0.7847, abs=0.001)


# ---------------------------------------------------------------------------
# kelly_fraction
# ---------------------------------------------------------------------------


class TestKellyFraction:
    def test_formula(self):
        # (p - price) / (1 - price)
        assert kelly_fraction(0.80, 0.60) == pytest.approx(0.5)

    def test_negative_when_price_exceeds_prob(self):
        assert kelly_fraction(0.60, 0.80) < 0

    def test_zero_edge_at_fair_price(self):
        assert kelly_fraction(0.70, 0.70) == pytest.approx(0.0)

    def test_zero_at_price_one_or_above(self):
        assert kelly_fraction(0.99, 1.0) == 0.0
        assert kelly_fraction(0.99, 1.5) == 0.0

    def test_zero_at_price_zero_or_below(self):
        assert kelly_fraction(0.99, 0.0) == 0.0
        assert kelly_fraction(0.99, -0.1) == 0.0


# ---------------------------------------------------------------------------
# kelly_stake
# ---------------------------------------------------------------------------


class TestKellyStake:
    def test_basic_stake(self):
        # f = (0.8 - 0.6) / 0.4 = 0.5; stake = 1000 * 0.5 * 0.25 = 125 → capped
        assert kelly_stake(1000.0, 0.80, 0.60, max_stake_usd=200.0) == 125.0

    def test_no_edge_returns_zero(self):
        assert kelly_stake(1000.0, 0.60, 0.80) == 0.0

    def test_zero_bankroll_returns_zero(self):
        assert kelly_stake(0.0, 0.80, 0.60) == 0.0

    def test_min_stake_cutoff(self):
        # tiny edge → stake below min_stake_usd → 0
        stake = kelly_stake(100.0, 0.61, 0.60, multiplier=0.05, min_stake_usd=1.0)
        assert stake == 0.0

    def test_max_stake_cap(self):
        stake = kelly_stake(100_000.0, 0.90, 0.50, max_stake_usd=100.0)
        assert stake == 100.0

    def test_rounded_to_cents(self):
        stake = kelly_stake(333.0, 0.80, 0.60, multiplier=0.25, max_stake_usd=500.0)
        # 333 * 0.5 * 0.25 = 41.625 → rounded to 2 decimal places
        assert stake == pytest.approx(41.625, abs=0.006)
        assert stake == round(stake, 2)


# ---------------------------------------------------------------------------
# stake_for_entry
# ---------------------------------------------------------------------------


class TestStakeForEntry:
    def test_no_estimates_returns_zeros(self):
        assert stake_for_entry({}, 0.70, 1000.0) == (0.0, 0.0)

    def test_none_estimates_return_zeros(self):
        details = {"est_win_prob": None, "est_games": None}
        assert stake_for_entry(details, 0.70, 1000.0) == (0.0, 0.0)

    def test_zero_estimates_return_zeros(self):
        details = {"est_win_prob": 0.0, "est_games": 0}
        assert stake_for_entry(details, 0.70, 1000.0) == (0.0, 0.0)

    def test_uses_details_estimates(self):
        details = {"est_win_prob": 0.95, "est_games": 45}
        stake, p_lb = stake_for_entry(details, 0.70, 1000.0)
        assert p_lb == pytest.approx(conservative_win_prob(0.95, 45))
        expected = kelly_stake(1000.0, p_lb, 0.70)
        assert stake == expected
        assert stake > 0

    def test_no_edge_at_price_returns_zero_stake_but_p_lb(self):
        details = {"est_win_prob": 0.75, "est_games": 20}
        p_lb = conservative_win_prob(0.75, 20)
        stake, returned_p = stake_for_entry(details, p_lb + 0.05, 1000.0)
        assert stake == 0.0
        assert returned_p == pytest.approx(p_lb)
