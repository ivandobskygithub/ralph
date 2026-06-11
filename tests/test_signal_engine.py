"""Tests for the SignalEngine module."""

from __future__ import annotations

from datetime import datetime, timezone, timedelta

import pytest

from arb.config import TrendVariant
from arb.signal_engine import (
    PriceUpdate,
    SignalEngine,
    TrendSignalEngine,
    check_arb,
    check_trend_condition,
    compute_edge,
    compute_elapsed_minutes,
    compute_game_progress,
    compute_score_progress,
    compute_severity,
    is_actionable,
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
    yield s
    await s.close()


@pytest.fixture
async def seeded_store(store):
    """Store with a market, token, and cross-platform price snapshots."""
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    market_id = await store.upsert_market(
        game_key="2026-02-22|celtics|lakers",
        league="nba",
        home_team_canonical="celtics",
        away_team_canonical="lakers",
    )
    token_id = await store.upsert_token(
        market_id=market_id,
        polymarket_market_id="pm-abc",
        condition_id="cond-1",
        clob_token_id_yes="yes-1",
        clob_token_id_no="no-1",
        sports_market_type="moneyline",
    )
    # Polymarket snapshot: yes = 0.45
    await store.insert_price_snapshot(
        token_id=token_id,
        source="polymarket",
        mid_price=0.45,
        implied_probability=0.45,
        captured_at=now_str,
    )
    # Kambi snapshot: implied_prob = 0.52 → implied_no = 0.48
    await store.insert_price_snapshot(
        token_id=token_id,
        source="kambi",
        mid_price=0.52,
        implied_probability=0.52,
        captured_at=now_str,
    )
    return store, market_id, token_id


# ---------------------------------------------------------------------------
# Pure function tests
# ---------------------------------------------------------------------------


class TestComputeEdge:
    def test_positive_edge(self):
        assert compute_edge(0.45, 0.52) == pytest.approx(0.07)

    def test_negative_edge(self):
        assert compute_edge(0.55, 0.48) == pytest.approx(-0.07)

    def test_zero_edge(self):
        assert compute_edge(0.50, 0.50) == pytest.approx(0.0)


class TestCheckArb:
    def test_arb_exists(self):
        result = check_arb(0.45, 0.50)
        assert result == pytest.approx(0.05)

    def test_no_arb(self):
        assert check_arb(0.55, 0.50) is None

    def test_exactly_one(self):
        assert check_arb(0.50, 0.50) is None

    def test_barely_arb(self):
        result = check_arb(0.49, 0.50)
        assert result is not None
        assert result == pytest.approx(0.01)


class TestComputeSeverity:
    def test_critical(self):
        assert compute_severity(0.06) == "critical"

    def test_warning(self):
        assert compute_severity(0.03) == "warning"

    def test_info(self):
        assert compute_severity(0.01) == "info"

    def test_negative_edge_critical(self):
        assert compute_severity(-0.06) == "critical"

    def test_boundary_exactly_005(self):
        assert compute_severity(0.05) == "warning"

    def test_boundary_exactly_002(self):
        assert compute_severity(0.02) == "warning"


class TestIsActionable:
    def _fresh_snapshot(self):
        return {"captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")}

    def _stale_snapshot(self):
        old = datetime.now(timezone.utc) - timedelta(seconds=60)
        return {"captured_at": old.strftime("%Y-%m-%d %H:%M:%S")}

    def test_both_fresh_not_suspended(self):
        assert is_actionable(self._fresh_snapshot(), self._fresh_snapshot(), False) is True

    def test_stale_poly(self):
        assert is_actionable(self._stale_snapshot(), self._fresh_snapshot(), False) is False

    def test_stale_kambi(self):
        assert is_actionable(self._fresh_snapshot(), self._stale_snapshot(), False) is False

    def test_suspended(self):
        assert is_actionable(self._fresh_snapshot(), self._fresh_snapshot(), True) is False


# ---------------------------------------------------------------------------
# Game-progress pure helper tests
# ---------------------------------------------------------------------------


class TestComputeElapsedMinutes:
    """clock_minutes is cumulative elapsed game time from Kambi."""

    def test_game_start(self):
        # 0 minutes elapsed at game start
        assert compute_elapsed_minutes("Q1", 0, 0) == pytest.approx(0.0)

    def test_mid_q1(self):
        # 6 min 30 sec elapsed
        assert compute_elapsed_minutes("Q1", 6, 30) == pytest.approx(6.5)

    def test_end_q1(self):
        assert compute_elapsed_minutes("Q1", 12, 0) == pytest.approx(12.0)

    def test_mid_q3(self):
        # 31 minutes elapsed (mid Q3)
        assert compute_elapsed_minutes("Q3", 31, 0) == pytest.approx(31.0)

    def test_end_regulation(self):
        assert compute_elapsed_minutes("Q4", 48, 0) == pytest.approx(48.0)

    def test_ot1(self):
        # 50 minutes elapsed (2 min into OT1)
        assert compute_elapsed_minutes("OT1", 50, 0) == pytest.approx(50.0)

    def test_seconds_precision(self):
        assert compute_elapsed_minutes("Q2", 15, 45) == pytest.approx(15.75)

    def test_ncaab_start(self):
        assert compute_elapsed_minutes("H1", 0, 0, league="ncaab") == pytest.approx(0.0)

    def test_ncaab_mid_h1(self):
        assert compute_elapsed_minutes("H1", 10, 0, league="ncaab") == pytest.approx(10.0)

    def test_ncaab_end_regulation(self):
        assert compute_elapsed_minutes("H2", 40, 0, league="ncaab") == pytest.approx(40.0)

    def test_ncaab_ot(self):
        # 42.5 minutes elapsed (2.5 min into OT)
        assert compute_elapsed_minutes("OT1", 42, 30, league="ncaab") == pytest.approx(42.5)


class TestComputeGameProgress:
    def test_zero_progress(self):
        assert compute_game_progress("Q1", 0, 0) == pytest.approx(0.0)

    def test_half_progress(self):
        # 24 min elapsed out of 48 → 50%
        assert compute_game_progress("Q3", 24, 0) == pytest.approx(0.5)

    def test_full_progress(self):
        assert compute_game_progress("Q4", 48, 0) == pytest.approx(1.0)

    def test_ot_exceeds_100(self):
        # 50 min elapsed / 48 total > 1.0
        progress = compute_game_progress("OT1", 50, 0)
        assert progress > 1.0

    def test_ncaab_half(self):
        # 20 elapsed / 40 total = 0.5
        assert compute_game_progress("H1", 20, 0, league="ncaab") == pytest.approx(0.5)

    def test_ncaab_full(self):
        assert compute_game_progress("H2", 40, 0, league="ncaab") == pytest.approx(1.0)


class TestComputeScoreProgress:
    def test_zero_score(self):
        assert compute_score_progress(0, 220.5) == pytest.approx(0.0)

    def test_75_percent(self):
        assert compute_score_progress(165.375, 220.5) == pytest.approx(0.75)

    def test_above_100(self):
        assert compute_score_progress(230, 220.5) > 1.0

    def test_zero_line(self):
        assert compute_score_progress(100, 0) == pytest.approx(0.0)


class TestCheckTrendCondition:
    def _variant(self, min_score=0.75, min_remaining=0.35):
        return TrendVariant("test", min_score, min_remaining)

    def test_both_met(self):
        assert check_trend_condition(0.80, 0.40, self._variant()) is True

    def test_score_too_low(self):
        assert check_trend_condition(0.70, 0.40, self._variant()) is False

    def test_too_late(self):
        assert check_trend_condition(0.80, 0.30, self._variant()) is False

    def test_exact_thresholds(self):
        assert check_trend_condition(0.75, 0.35, self._variant()) is True

    def test_score_just_below(self):
        assert check_trend_condition(0.749, 0.35, self._variant()) is False

    def test_remaining_just_below(self):
        assert check_trend_condition(0.75, 0.349, self._variant()) is False


# ---------------------------------------------------------------------------
# SignalEngine.evaluate() tests
# ---------------------------------------------------------------------------


class TestSignalEngineEvaluate:
    async def test_returns_none_below_threshold(self, seeded_store):
        """Edge of 0.01 (below default 0.02) should return None."""
        store, market_id, token_id = seeded_store
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        # Overwrite kambi snapshot with implied_prob=0.46 → edge = 0.01
        await store.insert_price_snapshot(
            token_id=token_id,
            source="kambi",
            mid_price=0.46,
            implied_probability=0.46,
            captured_at=now_str,
        )

        engine = SignalEngine(store)
        update = PriceUpdate(
            token_id=token_id,
            source="polymarket",
            mid_price=0.45,
            implied_probability=0.45,
        )
        result = await engine.evaluate(update)
        assert result is None

    async def test_emits_price_divergence(self, seeded_store):
        """Edge of 0.07 should emit a price_divergence signal."""
        store, market_id, token_id = seeded_store
        engine = SignalEngine(store)

        # poly_yes=0.45, kambi_implied_yes=0.52 → edge=0.07, no arb (0.45+0.48=0.93… wait)
        # Actually 0.45 + (1-0.52)=0.48 = 0.93 < 1 → arb! Let's make it non-arb.
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await store.insert_price_snapshot(
            token_id=token_id,
            source="kambi",
            mid_price=0.48,
            implied_probability=0.48,
            captured_at=now_str,
        )
        # poly_yes=0.50, kambi_yes=0.48 → edge = -0.02, kambi_no=0.52
        # total = 0.50+0.52 = 1.02 → no arb, but abs(edge)=0.02 ≥ threshold
        update = PriceUpdate(
            token_id=token_id,
            source="polymarket",
            mid_price=0.50,
            implied_probability=0.50,
        )
        result = await engine.evaluate(update)
        assert result is not None
        assert result.signal_type == "price_divergence"
        assert result.edge_pct == pytest.approx(-0.02)
        assert result.severity == "warning"

    async def test_emits_arb_opportunity(self, seeded_store):
        """poly_yes + kambi_implied_no < 1.0 → arb_opportunity."""
        store, market_id, token_id = seeded_store
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        # kambi_implied_yes=0.60 → kambi_no=0.40
        await store.insert_price_snapshot(
            token_id=token_id,
            source="kambi",
            mid_price=0.60,
            implied_probability=0.60,
            captured_at=now_str,
        )
        # poly_yes=0.45 + kambi_no=0.40 = 0.85 < 1.0 → arb
        engine = SignalEngine(store)
        update = PriceUpdate(
            token_id=token_id,
            source="polymarket",
            mid_price=0.45,
            implied_probability=0.45,
        )
        result = await engine.evaluate(update)
        assert result is not None
        assert result.signal_type == "arb_opportunity"
        assert result.edge_pct == pytest.approx(0.15)
        assert result.severity == "critical"

    async def test_persists_signal_to_db(self, seeded_store):
        """Signal should be written to the signals table."""
        store, market_id, token_id = seeded_store
        engine = SignalEngine(store)

        update = PriceUpdate(
            token_id=token_id,
            source="polymarket",
            mid_price=0.45,
            implied_probability=0.45,
        )
        result = await engine.evaluate(update)
        assert result is not None

        # Check DB
        actionable = await store.get_actionable_signals()
        # The signal should exist (actionable since both snapshots are fresh)
        assert len(actionable) >= 1
        assert actionable[0]["signal_type"] in ("arb_opportunity", "price_divergence")

    async def test_returns_none_when_no_cross_price(self, store):
        """No cross-platform price → None."""
        market_id = await store.upsert_market(
            game_key="2026-02-22|nets|heat",
            league="nba",
            home_team_canonical="nets",
            away_team_canonical="heat",
        )
        token_id = await store.upsert_token(
            market_id=market_id,
            polymarket_market_id="pm-xyz",
            condition_id="cond-2",
            clob_token_id_yes="yes-2",
            clob_token_id_no="no-2",
            sports_market_type="moneyline",
        )
        engine = SignalEngine(store)
        update = PriceUpdate(
            token_id=token_id,
            source="polymarket",
            mid_price=0.50,
            implied_probability=0.50,
        )
        result = await engine.evaluate(update)
        assert result is None


# ---------------------------------------------------------------------------
# SignalEngine.check_stale_line() tests
# ---------------------------------------------------------------------------


class TestCheckStaleLine:
    async def test_no_previous_state(self, seeded_store):
        """No previous game state → no signals."""
        store, market_id, token_id = seeded_store
        engine = SignalEngine(store)
        result = await engine.check_stale_line(
            market_id, {"home_score": 10, "away_score": 5}
        )
        assert result == []

    async def test_score_unchanged(self, seeded_store):
        """Score hasn't changed → no signals."""
        store, market_id, token_id = seeded_store
        await store.insert_game_state(
            market_id=market_id, home_score=10, away_score=5
        )
        engine = SignalEngine(store)
        result = await engine.check_stale_line(
            market_id, {"home_score": 10, "away_score": 5}
        )
        assert result == []

    async def test_score_changed_stale_kambi(self, store):
        """Score changed + stale Kambi price → stale_line signal."""
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=180)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )

        market_id = await store.upsert_market(
            game_key="2026-02-22|celtics|lakers",
            league="nba",
            home_team_canonical="celtics",
            away_team_canonical="lakers",
        )
        token_id = await store.upsert_token(
            market_id=market_id,
            polymarket_market_id="pm-abc",
            condition_id="cond-1",
            clob_token_id_yes="yes-1",
            clob_token_id_no="no-1",
            sports_market_type="moneyline",
        )

        # Fresh poly snapshot
        await store.insert_price_snapshot(
            token_id=token_id,
            source="polymarket",
            mid_price=0.45,
            implied_probability=0.45,
            captured_at=now_str,
        )
        # Only a stale kambi snapshot (180s old, exceeds 120s threshold)
        await store.insert_price_snapshot(
            token_id=token_id,
            source="kambi",
            mid_price=0.52,
            implied_probability=0.52,
            captured_at=old_ts,
        )

        # Insert previous game state
        await store.insert_game_state(
            market_id=market_id, home_score=10, away_score=5
        )

        engine = SignalEngine(store)
        result = await engine.check_stale_line(
            market_id, {"home_score": 12, "away_score": 5}
        )
        assert len(result) == 1
        assert result[0].signal_type == "stale_line"
        assert result[0].severity == "warning"
        assert result[0].is_actionable is False


# ---------------------------------------------------------------------------
# TrendSignalEngine tests
# ---------------------------------------------------------------------------


@pytest.fixture
async def totals_store(store):
    """Store with a market and a total token with line 220.5."""
    market_id = await store.upsert_market(
        game_key="2026-02-22|nets|hawks",
        league="nba",
        home_team_canonical="nets",
        away_team_canonical="hawks",
    )
    token_id = await store.upsert_token(
        market_id=market_id,
        polymarket_market_id="pm-total-1",
        condition_id="cond-total-1",
        clob_token_id_yes="yes-t1",
        clob_token_id_no="no-t1",
        sports_market_type="total",
        line=220.5,
    )
    return store, market_id, token_id


def _default_variant():
    """A single variant for testing: score >= 75%, remaining >= 35%."""
    return TrendVariant("score75_remaining35", 0.75, 0.35)


class TestTrendSignalEngine:
    async def test_fires_when_conditions_met(self, totals_store):
        """Trend signal fires when score pace + game remaining meet variant thresholds."""
        store, market_id, token_id = totals_store
        variant = _default_variant()
        engine = TrendSignalEngine(store, [variant])

        # line=220.5, score=170 → score_pct=170/220.5=0.771
        # 31 min elapsed → progress=31/48=0.646, remaining=0.354≥0.35
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await store.insert_price_snapshot(
            token_id=token_id, source="polymarket",
            mid_price=0.62, implied_probability=0.62, captured_at=now_str,
        )

        game_state = {
            "home_score": 88, "away_score": 82,
            "period": "Q3", "clock_minutes": 31, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert len(signals) == 1
        assert signals[0].signal_type == "trend_over_score75_remaining35"
        assert signals[0].is_actionable is True
        assert signals[0].poly_yes_price == pytest.approx(0.62)
        assert signals[0].details["variant"] == "score75_remaining35"
        assert signals[0].details["poly_yes_at_signal"] == pytest.approx(0.62)

    async def test_no_signal_when_score_too_low(self, totals_store):
        """Score pace below threshold → no signal."""
        store, market_id, token_id = totals_store
        variant = _default_variant()
        engine = TrendSignalEngine(store, [variant])

        # score=140 → 140/220.5=0.635 < 0.75
        game_state = {
            "home_score": 70, "away_score": 70,
            "period": "Q3", "clock_minutes": 31, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert signals == []

    async def test_no_signal_when_too_late(self, totals_store):
        """Not enough game remaining → no signal."""
        store, market_id, token_id = totals_store
        variant = _default_variant()
        engine = TrendSignalEngine(store, [variant])

        # 46 min elapsed → progress=46/48=0.958, remaining=0.042 < 0.35
        # score=170 → 0.771 ≥ 0.75 (score ok but time not)
        game_state = {
            "home_score": 88, "away_score": 82,
            "period": "Q4", "clock_minutes": 46, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert signals == []

    async def test_no_duplicate_per_variant(self, totals_store):
        """Should not fire a second signal for the same token + variant."""
        store, market_id, token_id = totals_store
        variant = _default_variant()
        engine = TrendSignalEngine(store, [variant])

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await store.insert_price_snapshot(
            token_id=token_id, source="polymarket",
            mid_price=0.60, implied_probability=0.60, captured_at=now_str,
        )

        game_state = {
            "home_score": 88, "away_score": 82,
            "period": "Q3", "clock_minutes": 31, "clock_seconds": 0,
        }
        signals1 = await engine.evaluate_game_state(market_id, game_state, store)
        assert len(signals1) == 1

        # Second call — same token, same variant → no duplicate
        signals2 = await engine.evaluate_game_state(market_id, game_state, store)
        assert signals2 == []

    async def test_multiple_variants_fire_independently(self, totals_store):
        """Different variants can fire for the same token."""
        store, market_id, token_id = totals_store
        v1 = TrendVariant("v1", 0.75, 0.35)
        v2 = TrendVariant("v2", 0.75, 0.30)
        engine = TrendSignalEngine(store, [v1, v2])

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await store.insert_price_snapshot(
            token_id=token_id, source="polymarket",
            mid_price=0.60, implied_probability=0.60, captured_at=now_str,
        )

        # 31 min elapsed → remaining=0.354 → v1 fires (≥0.35), v2 fires (≥0.30)
        game_state = {
            "home_score": 88, "away_score": 82,
            "period": "Q3", "clock_minutes": 31, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        types = {s.signal_type for s in signals}
        assert "trend_over_v1" in types
        assert "trend_over_v2" in types

    async def test_captures_poly_price(self, totals_store):
        """Signal should contain the Polymarket YES price at signal time."""
        store, market_id, token_id = totals_store
        variant = _default_variant()
        engine = TrendSignalEngine(store, [variant])

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await store.insert_price_snapshot(
            token_id=token_id, source="polymarket",
            mid_price=0.58, implied_probability=0.58, captured_at=now_str,
        )

        game_state = {
            "home_score": 88, "away_score": 82,
            "period": "Q3", "clock_minutes": 31, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert len(signals) == 1
        assert signals[0].poly_yes_price == pytest.approx(0.58)
        assert signals[0].details["poly_yes_at_signal"] == pytest.approx(0.58)

    async def test_h1_token_uses_half_progress(self, store):
        """H1 total tokens should use half-game progress calculation."""
        market_id = await store.upsert_market(
            game_key="2026-02-22|mavs|pacers",
            league="nba",
            home_team_canonical="mavs",
            away_team_canonical="pacers",
        )
        token_id = await store.upsert_token(
            market_id=market_id,
            polymarket_market_id="pm-h1total-1",
            condition_id="cond-h1t-1",
            clob_token_id_yes="yes-h1t",
            clob_token_id_no="no-h1t",
            sports_market_type="total_h1",
            line=110.5,
        )
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await store.insert_price_snapshot(
            token_id=token_id, source="polymarket",
            mid_price=0.55, implied_probability=0.55, captured_at=now_str,
        )

        # Use a lenient variant: score≥70%, remaining≥30%
        variant = TrendVariant("test_h1", 0.70, 0.30)
        engine = TrendSignalEngine(store, [variant])

        # Q1 6:00 left → elapsed=6min, half_progress=6/24=0.25, remaining=0.75
        # score=80 → 80/110.5=0.724 ≥ 0.70
        game_state = {
            "home_score": 42, "away_score": 38,
            "period": "Q1", "clock_minutes": 6, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert len(signals) == 1
        assert signals[0].details["market_type"] == "total_h1"

    async def test_h1_token_ignored_during_second_half(self, store):
        """H1 total token should NOT evaluate during Q3/Q4."""
        market_id = await store.upsert_market(
            game_key="2026-02-22|bulls|heat",
            league="nba",
            home_team_canonical="bulls",
            away_team_canonical="heat",
        )
        await store.upsert_token(
            market_id=market_id,
            polymarket_market_id="pm-h1total-2",
            condition_id="cond-h1t-2",
            clob_token_id_yes="yes-h1t2",
            clob_token_id_no="no-h1t2",
            sports_market_type="total_h1",
            line=110.5,
        )
        variant = TrendVariant("test_h1", 0.50, 0.0)  # very lenient
        engine = TrendSignalEngine(store, [variant])

        game_state = {
            "home_score": 80, "away_score": 80,
            "period": "Q3", "clock_minutes": 31, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert signals == []

    async def test_ignores_non_totals_tokens(self, store):
        """Moneyline tokens should be ignored."""
        market_id = await store.upsert_market(
            game_key="2026-02-22|celtics|lakers",
            league="nba",
            home_team_canonical="celtics",
            away_team_canonical="lakers",
        )
        await store.upsert_token(
            market_id=market_id,
            polymarket_market_id="pm-ml-1",
            condition_id="cond-ml-1",
            clob_token_id_yes="yes-ml",
            clob_token_id_no="no-ml",
            sports_market_type="moneyline",
        )
        variant = TrendVariant("test", 0.50, 0.0)
        engine = TrendSignalEngine(store, [variant])
        game_state = {
            "home_score": 200, "away_score": 200,
            "period": "Q4", "clock_minutes": 48, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert signals == []

    async def test_token_with_no_line_ignored(self, store):
        """Totals token with no line set should be skipped."""
        market_id = await store.upsert_market(
            game_key="2026-02-22|suns|nuggets",
            league="nba",
            home_team_canonical="suns",
            away_team_canonical="nuggets",
        )
        await store.upsert_token(
            market_id=market_id,
            polymarket_market_id="pm-total-noline",
            condition_id="cond-tnl",
            clob_token_id_yes="yes-tnl",
            clob_token_id_no="no-tnl",
            sports_market_type="total",
        )
        variant = TrendVariant("test", 0.50, 0.0)
        engine = TrendSignalEngine(store, [variant])
        game_state = {
            "home_score": 200, "away_score": 200,
            "period": "Q4", "clock_minutes": 48, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert signals == []

    async def test_disabled_variant_skipped(self, totals_store):
        """Disabled variants should not fire signals."""
        store, market_id, token_id = totals_store
        variant = TrendVariant("disabled_v", 0.50, 0.0, enabled=False)
        engine = TrendSignalEngine(store, [variant])

        game_state = {
            "home_score": 200, "away_score": 200,
            "period": "Q3", "clock_minutes": 31, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert signals == []

    async def test_multiple_tokens_independently(self, store):
        """Signals fire independently for different tokens in the same market."""
        market_id = await store.upsert_market(
            game_key="2026-02-22|bucks|sixers",
            league="nba",
            home_team_canonical="bucks",
            away_team_canonical="sixers",
        )
        t1 = await store.upsert_token(
            market_id=market_id,
            polymarket_market_id="pm-total-a",
            condition_id="cond-a",
            clob_token_id_yes="yes-a",
            clob_token_id_no="no-a",
            sports_market_type="total",
            line=220.5,
        )
        t2 = await store.upsert_token(
            market_id=market_id,
            polymarket_market_id="pm-total-b",
            condition_id="cond-b",
            clob_token_id_yes="yes-b",
            clob_token_id_no="no-b",
            sports_market_type="total",
            line=225.5,
        )
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        for tid in (t1, t2):
            await store.insert_price_snapshot(
                token_id=tid, source="polymarket",
                mid_price=0.60, implied_probability=0.60, captured_at=now_str,
            )

        variant = TrendVariant("test", 0.75, 0.30)
        engine = TrendSignalEngine(store, [variant])

        # score=170 → 170/220.5=0.771≥0.75 for t1, 170/225.5=0.754≥0.75 for t2
        # 31 min elapsed → remaining=35.4%≥30%
        game_state = {
            "home_score": 88, "away_score": 82,
            "period": "Q3", "clock_minutes": 31, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        token_ids = {s.token_id for s in signals}
        assert t1 in token_ids
        assert t2 in token_ids

    async def test_ultra_conservative_variant_fires(self, totals_store):
        """Ultra-conservative variant fires when score >= line with game remaining."""
        store, market_id, token_id = totals_store
        # score100_remaining10: score >= 100% of line, >= 10% game remaining
        variant = TrendVariant("score100_remaining10", 1.00, 0.10)
        engine = TrendSignalEngine(store, [variant])

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await store.insert_price_snapshot(
            token_id=token_id, source="polymarket",
            mid_price=0.85, implied_probability=0.85, captured_at=now_str,
        )

        # line=220.5, score=225 → score_pct=225/220.5=1.020 ≥ 1.00
        # 43 min elapsed → progress=43/48=0.896, remaining=0.104 ≥ 0.10
        game_state = {
            "home_score": 115, "away_score": 110,
            "period": "Q4", "clock_minutes": 43, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert len(signals) == 1
        assert signals[0].signal_type == "trend_over_score100_remaining10"
        assert signals[0].details["score_pct"] >= 1.0

    async def test_ncaab_trend_signal(self, store):
        """Trend signals work correctly for NCAAB (40-min game, halves)."""
        market_id = await store.upsert_market(
            game_key="2026-03-01|duke|unc",
            league="ncaab",
            home_team_canonical="duke",
            away_team_canonical="unc",
        )
        token_id = await store.upsert_token(
            market_id=market_id,
            polymarket_market_id="pm-ncaab-total",
            condition_id="cond-ncaab",
            clob_token_id_yes="yes-ncaab",
            clob_token_id_no="no-ncaab",
            sports_market_type="total",
            line=145.5,
        )
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await store.insert_price_snapshot(
            token_id=token_id, source="polymarket",
            mid_price=0.70, implied_probability=0.70, captured_at=now_str,
        )

        variant = TrendVariant("score80_remaining25", 0.80, 0.25)
        engine = TrendSignalEngine(store, [variant])

        # line=145.5, score=120 → score_pct=120/145.5=0.825 ≥ 0.80
        # 28 min elapsed → progress=28/40=0.70, remaining=0.30 ≥ 0.25
        game_state = {
            "home_score": 62, "away_score": 58,
            "period": "H2", "clock_minutes": 28, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(
            market_id, game_state, store, league="ncaab"
        )
        assert len(signals) == 1
        assert signals[0].details["game_remaining_pct"] == pytest.approx(0.3, abs=0.01)


# ---------------------------------------------------------------------------
# Under variant — check_trend_condition tests
# ---------------------------------------------------------------------------


class TestCheckTrendConditionUnder:
    def _variant(self, min_score=0.60, min_remaining=0.20):
        return TrendVariant("under_test", min_score, min_remaining, side="under")

    def test_both_met(self):
        # score_pct <= 0.60 AND remaining <= 0.20
        assert check_trend_condition(0.55, 0.15, self._variant()) is True

    def test_score_too_high(self):
        # score_pct 0.65 > 0.60 → fails
        assert check_trend_condition(0.65, 0.15, self._variant()) is False

    def test_too_much_remaining(self):
        # remaining 0.30 > 0.20 → fails
        assert check_trend_condition(0.55, 0.30, self._variant()) is False

    def test_exact_thresholds(self):
        assert check_trend_condition(0.60, 0.20, self._variant()) is True

    def test_score_just_above(self):
        assert check_trend_condition(0.601, 0.20, self._variant()) is False

    def test_remaining_just_above(self):
        assert check_trend_condition(0.60, 0.201, self._variant()) is False


# ---------------------------------------------------------------------------
# Under variant — TrendSignalEngine integration tests
# ---------------------------------------------------------------------------


class TestTrendSignalEngineUnder:
    async def test_under_fires_when_conditions_met(self, totals_store):
        """Under signal fires when score pace is low and little game remains."""
        store, market_id, token_id = totals_store
        # line=220.5, need score_pct <= 0.60 and remaining <= 0.20
        variant = TrendVariant("under_test", 0.60, 0.20, side="under")
        engine = TrendSignalEngine(store, [variant])

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await store.insert_price_snapshot(
            token_id=token_id, source="polymarket",
            mid_price=0.40, implied_probability=0.40, captured_at=now_str,
        )

        # score=120 → 120/220.5=0.544 <= 0.60
        # 40 min elapsed → progress=40/48=0.833, remaining=0.167 <= 0.20
        game_state = {
            "home_score": 60, "away_score": 60,
            "period": "Q4", "clock_minutes": 40, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert len(signals) == 1
        assert signals[0].signal_type == "trend_under_under_test"
        assert signals[0].details["side"] == "under"
        assert signals[0].is_actionable is True

    async def test_under_no_signal_score_too_high(self, totals_store):
        """Score pace too high for under → no signal."""
        store, market_id, token_id = totals_store
        variant = TrendVariant("under_test", 0.60, 0.20, side="under")
        engine = TrendSignalEngine(store, [variant])

        # score=180 → 180/220.5=0.816 > 0.60
        game_state = {
            "home_score": 90, "away_score": 90,
            "period": "Q4", "clock_minutes": 40, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert signals == []

    async def test_under_no_signal_too_much_remaining(self, totals_store):
        """Too much game remaining for under → no signal."""
        store, market_id, token_id = totals_store
        variant = TrendVariant("under_test", 0.60, 0.20, side="under")
        engine = TrendSignalEngine(store, [variant])

        # score=120 → 0.544 <= 0.60 ✓
        # 24 min elapsed → progress=24/48=0.50, remaining=0.50 > 0.20 ✗
        game_state = {
            "home_score": 60, "away_score": 60,
            "period": "Q3", "clock_minutes": 24, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert signals == []

    async def test_over_and_under_fire_independently(self, totals_store):
        """Over and under variants can fire for the same token."""
        store, market_id, token_id = totals_store
        over_v = TrendVariant("over_v", 0.75, 0.05)  # lenient remaining
        under_v = TrendVariant("under_v", 0.80, 0.20, side="under")
        engine = TrendSignalEngine(store, [over_v, under_v])

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await store.insert_price_snapshot(
            token_id=token_id, source="polymarket",
            mid_price=0.50, implied_probability=0.50, captured_at=now_str,
        )

        # score=170 → 170/220.5=0.771
        # Over: 0.771 >= 0.75 ✓, remaining needs >= 0.05
        # Under: 0.771 <= 0.80 ✓, remaining needs <= 0.20
        # 40 min elapsed → remaining=0.167: over ✓ (>=0.05), under ✓ (<=0.20)
        game_state = {
            "home_score": 88, "away_score": 82,
            "period": "Q4", "clock_minutes": 40, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        types = {s.signal_type for s in signals}
        assert "trend_over_over_v" in types
        assert "trend_under_under_v" in types

    async def test_under_dedup(self, totals_store):
        """Under signal should not duplicate for same token + variant."""
        store, market_id, token_id = totals_store
        variant = TrendVariant("under_test", 0.60, 0.20, side="under")
        engine = TrendSignalEngine(store, [variant])

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await store.insert_price_snapshot(
            token_id=token_id, source="polymarket",
            mid_price=0.40, implied_probability=0.40, captured_at=now_str,
        )

        game_state = {
            "home_score": 60, "away_score": 60,
            "period": "Q4", "clock_minutes": 40, "clock_seconds": 0,
        }
        signals1 = await engine.evaluate_game_state(market_id, game_state, store)
        assert len(signals1) == 1

        signals2 = await engine.evaluate_game_state(market_id, game_state, store)
        assert signals2 == []


# ---------------------------------------------------------------------------
# Gap weighting tests
# ---------------------------------------------------------------------------


class TestTrendSignalEngineGapWeighting:
    async def test_disabled_when_factor_zero(self, totals_store):
        """Gap weighting has no effect when gap_factor=0 (default)."""
        store, market_id, token_id = totals_store
        variant = TrendVariant("test_gap", 0.75, 0.35)
        engine = TrendSignalEngine(store, [variant], gap_base=0.0, gap_factor=0.0)

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await store.insert_price_snapshot(
            token_id=token_id, source="polymarket",
            mid_price=0.62, implied_probability=0.62, captured_at=now_str,
        )

        # score=170 → 0.771, remaining=0.354 — passes without gap filter
        game_state = {
            "home_score": 88, "away_score": 82,
            "period": "Q3", "clock_minutes": 31, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert len(signals) == 1

    async def test_suppresses_high_gap_signal(self, totals_store):
        """Gap weighting suppresses signal when gap is large."""
        store, market_id, token_id = totals_store
        # line=220.5, score=170 → gap=50.5
        # adjusted_min = 0.75 + 0.0 + 0.005 * 50.5 = 0.75 + 0.2525 = 1.0025
        # score_pct=0.771 < 1.0025 → suppressed
        variant = TrendVariant("test_gap", 0.75, 0.35)
        engine = TrendSignalEngine(store, [variant], gap_base=0.0, gap_factor=0.005)

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await store.insert_price_snapshot(
            token_id=token_id, source="polymarket",
            mid_price=0.62, implied_probability=0.62, captured_at=now_str,
        )

        game_state = {
            "home_score": 88, "away_score": 82,
            "period": "Q3", "clock_minutes": 31, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert signals == []

    async def test_allows_small_gap_signal(self, totals_store):
        """Gap weighting allows signal when gap is small."""
        store, market_id, token_id = totals_store
        # line=220.5, score=210 → gap=10.5
        # adjusted_min = 0.75 + 0.0 + 0.005 * 10.5 = 0.8025
        # score_pct=210/220.5=0.9524 >= 0.8025 → allowed
        variant = TrendVariant("test_gap", 0.75, 0.35)
        engine = TrendSignalEngine(store, [variant], gap_base=0.0, gap_factor=0.005)

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await store.insert_price_snapshot(
            token_id=token_id, source="polymarket",
            mid_price=0.90, implied_probability=0.90, captured_at=now_str,
        )

        # score=210 → 0.952, 31 min elapsed → remaining=0.354
        game_state = {
            "home_score": 108, "away_score": 102,
            "period": "Q3", "clock_minutes": 31, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert len(signals) == 1

    async def test_gap_weighting_not_applied_to_under(self, totals_store):
        """Gap weighting should not apply to under variants."""
        store, market_id, token_id = totals_store
        variant = TrendVariant("under_test", 0.60, 0.20, side="under")
        # Even with a high gap_factor, under signals should not be filtered
        engine = TrendSignalEngine(store, [variant], gap_base=0.0, gap_factor=1.0)

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await store.insert_price_snapshot(
            token_id=token_id, source="polymarket",
            mid_price=0.40, implied_probability=0.40, captured_at=now_str,
        )

        # score=120 → 0.544 <= 0.60, 40 min → remaining=0.167 <= 0.20
        game_state = {
            "home_score": 60, "away_score": 60,
            "period": "Q4", "clock_minutes": 40, "clock_seconds": 0,
        }
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert len(signals) == 1
