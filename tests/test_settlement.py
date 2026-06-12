"""Tests for settlement — cross-sport finality detection and outcome grading."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from arb.settlement import (
    get_first_half_final_score,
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

    def test_tied_score_is_never_final(self):
        # Basketball cannot end tied — a tied state at the Q4 horn means
        # OT followed and the feed missed it. Accepting it drops all OT
        # scoring from grading.
        state = _state(
            period="Q4", game_clock_minutes=48,
            home_score=100, away_score=100,
        )
        assert not is_final_game_state(state, "nba")

    def test_tied_ot_state_is_never_final(self):
        state = _state(
            period="OT", game_clock_minutes=53, clock_running=False,
            home_score=110, away_score=110,
        )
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

    def test_tied_score_is_never_final(self):
        # NHL games cannot end tied — OT/SO must produce a winner. A tied
        # "final" means the deciding goal was never credited by the feed.
        for period, running in (("P3", False), ("OT", False), ("SO", False), ("FT", False)):
            state = _state(
                period=period, game_clock_minutes=60, clock_running=running,
                home_score=3, away_score=3,
            )
            assert not is_final_game_state(state, "nhl"), period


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

    def test_draw_can_be_final(self):
        # Football draws are valid finals — the tied check is basketball/NHL only.
        state = _state(
            period="2", game_clock_minutes=90, game_clock_seconds=0,
            home_score=1, away_score=1, clock_running=False,
        )
        assert is_final_game_state(state, "mls")

    def test_90_minutes_with_running_clock_is_not_final(self):
        # Minute 90 with a running clock = stoppage time still being played.
        state = _state(
            period="2", game_clock_minutes=90, game_clock_seconds=0,
            clock_running=True,
        )
        assert not is_final_game_state(state, "mls")

    def test_extra_time_running_clock_is_not_final(self):
        # EXTRA_TIME arrives normalized as "OT1" via the shared kambi map.
        state = _state(period="OT1", game_clock_minutes=98, clock_running=True)
        assert not is_final_game_state(state, "mls")

    def test_extra_time_stopped_clock_is_final(self):
        state = _state(period="OT1", game_clock_minutes=120, clock_running=False)
        assert is_final_game_state(state, "mls")


# ---------------------------------------------------------------------------
# get_first_half_final_score — H1 grading completeness
# ---------------------------------------------------------------------------


class _StubStore:
    def __init__(self, state: dict | None):
        self._state = state
        self.requested_periods: list[str] | None = None

    async def get_last_state_in_periods(self, market_id, periods):
        self.requested_periods = periods
        return self._state


class TestFirstHalfFinalScore:
    async def test_halftime_state_is_trusted(self):
        store = _StubStore(_state(period="HT", home_score=55, away_score=50))
        result = await get_first_half_final_score(store, 1, "nba")
        assert result is not None
        assert "HT" in store.requested_periods

    async def test_complete_q2_state_is_trusted(self):
        # NBA half = 24 elapsed minutes
        store = _StubStore(_state(period="Q2", game_clock_minutes=24,
                                  game_clock_seconds=0))
        assert await get_first_half_final_score(store, 1, "nba") is not None

    async def test_incomplete_q2_state_is_refused(self):
        # Feed gap covering the last 3 minutes of Q2 — grading this state
        # would undercount the H1 total and mis-grade every total_h1 signal.
        store = _StubStore(_state(period="Q2", game_clock_minutes=21,
                                  game_clock_seconds=0))
        assert await get_first_half_final_score(store, 1, "nba") is None

    async def test_no_state_returns_none(self):
        store = _StubStore(None)
        assert await get_first_half_final_score(store, 1, "nba") is None

    async def test_football_requires_halftime_state(self):
        # compute_half_progress only knows basketball half lengths — a
        # football H1 state at minute 45 would read as "complete" against
        # NBA's 24-minute half. Non-basketball leagues must have HT.
        store = _StubStore(_state(period="H1", game_clock_minutes=45,
                                  game_clock_seconds=0))
        assert await get_first_half_final_score(store, 1, "mls") is None

        store = _StubStore(_state(period="HT", home_score=1, away_score=0))
        assert await get_first_half_final_score(store, 1, "mls") is not None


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
