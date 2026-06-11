"""Tests for settlement — cross-sport finality detection and outcome grading."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from arb.settlement import (
    grade_moneyline,
    grade_totals,
    is_final_game_state,
    settlement_exit,
)


def _state(age_minutes: float = 20.0, **overrides) -> dict:
    """A game-state dict captured age_minutes ago."""
    captured = (
        datetime.now(timezone.utc) - timedelta(minutes=age_minutes)
    ).strftime("%Y-%m-%d %H:%M:%S")
    fields = dict(
        period="Q4",
        home_score=110,
        away_score=105,
        game_clock_minutes=48,
        game_clock_seconds=0,
        clock_running=0,
        captured_at=captured,
    )
    fields.update(overrides)
    return fields


# ---------------------------------------------------------------------------
# is_final_game_state — basketball
# ---------------------------------------------------------------------------


class TestBasketballFinality:
    def test_q4_regulation_complete_old_state_is_final(self):
        assert is_final_game_state(_state(period="Q4", game_clock_minutes=48), "nba")

    def test_q3_mid_game_old_state_is_not_final(self):
        state = _state(period="Q3", game_clock_minutes=30)
        assert not is_final_game_state(state, "nba")

    def test_recent_state_is_not_final_even_at_regulation_end(self):
        state = _state(age_minutes=2, period="Q4", game_clock_minutes=48)
        assert not is_final_game_state(state, "nba")

    def test_overtime_clock_stopped_old_state_is_final(self):
        state = _state(period="OT", game_clock_minutes=50, clock_running=False)
        assert is_final_game_state(state, "nba")

    def test_overtime_clock_running_is_not_final(self):
        state = _state(period="OT", game_clock_minutes=50, clock_running=True)
        assert not is_final_game_state(state, "nba")

    def test_ncaab_regulation_is_40_minutes(self):
        # 40 elapsed minutes completes NCAAB regulation but not NBA's 48
        state = _state(period="Q4", game_clock_minutes=40)
        assert is_final_game_state(state, "ncaab")
        assert not is_final_game_state(state, "nba")

    def test_unknown_league_is_never_final(self):
        # An unwired league must not fall through to basketball math —
        # a 90-minute sport graded with 48-minute regulation would book
        # mid-game scores as final.
        state = _state(period="Q4", game_clock_minutes=48)
        assert not is_final_game_state(state, "xfl")

    def test_missing_captured_at_is_not_final(self):
        state = _state(period="Q4", game_clock_minutes=48)
        state["captured_at"] = None
        assert not is_final_game_state(state, "nba")


# ---------------------------------------------------------------------------
# is_final_game_state — hockey
# ---------------------------------------------------------------------------


class TestHockeyFinality:
    def test_p3_full_60_minutes_is_final_via_progress(self):
        state = _state(period="P3", game_clock_minutes=60, game_clock_seconds=0)
        assert is_final_game_state(state, "nhl")

    def test_ot_clock_not_running_is_final(self):
        state = _state(period="OT", game_clock_minutes=62, clock_running=False)
        assert is_final_game_state(state, "nhl")

    def test_ot_clock_running_is_not_final(self):
        state = _state(period="OT", game_clock_minutes=62, clock_running=True)
        assert not is_final_game_state(state, "nhl")

    def test_p2_mid_game_is_not_final(self):
        state = _state(period="P2", game_clock_minutes=35)
        assert not is_final_game_state(state, "nhl")

    def test_ended_period_is_final(self):
        state = _state(period="FT", game_clock_minutes=60)
        assert is_final_game_state(state, "nhl")


# ---------------------------------------------------------------------------
# is_final_game_state — football
# ---------------------------------------------------------------------------


class TestFootballFinality:
    def test_elapsed_90_minutes_is_final(self):
        state = _state(period="2", game_clock_minutes=90, game_clock_seconds=0)
        assert is_final_game_state(state, "mls")

    def test_halftime_is_not_final(self):
        state = _state(period="HT", game_clock_minutes=45)
        assert not is_final_game_state(state, "mls")

    def test_second_half_mid_game_is_not_final(self):
        state = _state(period="2", game_clock_minutes=70)
        assert not is_final_game_state(state, "mls")

    def test_ended_period_is_final(self):
        state = _state(period="FT", game_clock_minutes=90)
        assert is_final_game_state(state, "mls")


# ---------------------------------------------------------------------------
# grade_totals
# ---------------------------------------------------------------------------


class TestGradeTotals:
    def test_over_wins_above_line(self):
        assert grade_totals("YES", 225, 220.5) == "win"

    def test_over_loses_below_line(self):
        assert grade_totals("YES", 215, 220.5) == "loss"

    def test_under_wins_below_line(self):
        assert grade_totals("NO", 215, 220.5) == "win"

    def test_under_loses_above_line(self):
        assert grade_totals("NO", 225, 220.5) == "loss"

    def test_push_on_exact_integer_line(self):
        assert grade_totals("YES", 220, 220) == "push"
        assert grade_totals("NO", 220, 220) == "push"


# ---------------------------------------------------------------------------
# grade_moneyline
# ---------------------------------------------------------------------------


class TestGradeMoneyline:
    def test_yes_wins_when_yes_won(self):
        assert grade_moneyline("YES", True) == "win"

    def test_yes_loses_when_yes_lost(self):
        assert grade_moneyline("YES", False) == "loss"

    def test_no_wins_when_yes_lost(self):
        assert grade_moneyline("NO", False) == "win"

    def test_no_loses_when_yes_won(self):
        assert grade_moneyline("NO", True) == "loss"

    def test_draw_means_no_wins(self):
        # A draw is graded with yes_won=False — the named (YES) team loses
        assert grade_moneyline("YES", False) == "loss"
        assert grade_moneyline("NO", False) == "win"


# ---------------------------------------------------------------------------
# settlement_exit
# ---------------------------------------------------------------------------


class TestSettlementExit:
    def test_win_pays_full(self):
        exit_price, pnl, status = settlement_exit("win", 0.68, 10.0)
        assert exit_price == 1.0
        assert pnl == pytest.approx((1.0 - 0.68) * 10.0)
        assert status == "exited_profit"

    def test_loss_burns_entry(self):
        exit_price, pnl, status = settlement_exit("loss", 0.68, 10.0)
        assert exit_price == 0.0
        assert pnl == pytest.approx(-0.68 * 10.0)
        assert status == "exited_stoploss"

    def test_push_resolves_at_half(self):
        exit_price, pnl, status = settlement_exit("push", 0.40, 10.0)
        assert exit_price == 0.5
        assert pnl == pytest.approx(1.0)
        assert status == "exited_profit"

    def test_push_above_half_entry_is_stoploss(self):
        exit_price, pnl, status = settlement_exit("push", 0.68, 10.0)
        assert exit_price == 0.5
        assert pnl == pytest.approx(-1.8)
        assert status == "exited_stoploss"
