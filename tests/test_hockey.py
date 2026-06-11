"""Tests for the hockey (NHL) totals signal engine."""

from __future__ import annotations

import pytest

from arb.hockey import (
    DEFAULT_HOCKEY_TREND_VARIANTS,
    HockeySignalCoordinator,
    HockeyTrendEngine,
    HockeyTrendVariant,
    NearOTEngine,
    OTGuaranteeEngine,
    RegulationClinchEngine,
    ScoreLockEngine,
    SpeculativeTriggerEngine,
    TiedGameFloorEngine,
    _minute_to_bucket,
    compute_elapsed_minutes,
    compute_game_progress,
    is_game_ended,
    is_overtime,
    is_third_period,
    normalize_period,
)
from arb.store import StateStore


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def store(tmp_path):
    db = StateStore(str(tmp_path / "test_hockey.db"))
    await db.initialize()
    yield db
    await db.close()


async def _setup_market_with_totals(store, lines=None, market_type="total"):
    """Helper: create a market with totals tokens at given lines."""
    if lines is None:
        lines = [5.5, 6.5, 7.5]

    market_id = await store.upsert_market(
        "2026-03-15|bruins|canadiens",
        league="nhl",
        status="live",
        home_team_canonical="bruins",
        away_team_canonical="canadiens",
    )

    token_ids = []
    for i, line in enumerate(lines):
        tid = await store.upsert_token(
            market_id,
            f"poly_nhl_total_{line}_{i}",
            condition_id=f"cond_nhl_{line}_{i}",
            sports_market_type=market_type,
            line=line,
            clob_token_id_yes=f"clob_yes_{line}",
            clob_token_id_no=f"clob_no_{line}",
        )
        token_ids.append(tid)

    return market_id, token_ids


def _game_state(
    home_score=0,
    away_score=0,
    period="P1",
    clock_minutes=0.0,
    clock_seconds=0.0,
):
    return {
        "home_score": home_score,
        "away_score": away_score,
        "period": period,
        "clock_minutes": clock_minutes,
        "clock_seconds": clock_seconds,
    }


# ---------------------------------------------------------------------------
# Period / progress helpers
# ---------------------------------------------------------------------------


class TestPeriodHelpers:
    def test_normalize_period_kambi(self):
        assert normalize_period("FIRST_PERIOD") == "P1"
        assert normalize_period("SECOND_PERIOD") == "P2"
        assert normalize_period("THIRD_PERIOD") == "P3"
        assert normalize_period("OVERTIME") == "OT"
        assert normalize_period("SHOOTOUT") == "SO"

    def test_normalize_period_passthrough(self):
        assert normalize_period("P1") == "P1"
        assert normalize_period("OT") == "OT"
        assert normalize_period("UNKNOWN") == "UNKNOWN"

    def test_is_overtime(self):
        assert is_overtime("OT") is True
        assert is_overtime("OVERTIME") is True
        assert is_overtime("SO") is True
        assert is_overtime("SHOOTOUT") is True
        assert is_overtime("P3") is False
        assert is_overtime("P1") is False

    def test_is_third_period(self):
        assert is_third_period("P3") is True
        assert is_third_period("THIRD_PERIOD") is True
        assert is_third_period("P2") is False
        assert is_third_period("OT") is False

    def test_is_game_ended(self):
        assert is_game_ended("FT") is True
        assert is_game_ended("FINAL") is True
        assert is_game_ended("POST") is True
        assert is_game_ended("P3") is False

    def test_elapsed_minutes(self):
        assert compute_elapsed_minutes("P1", 10.0, 30.0) == 10.5
        assert compute_elapsed_minutes("P2", 25.0, 0.0) == 25.0
        assert compute_elapsed_minutes("P3", 55.0, 0.0) == 55.0

    def test_game_progress(self):
        # Halfway through regulation
        assert compute_game_progress("P2", 30.0, 0.0) == 0.5
        # End of regulation
        assert compute_game_progress("P3", 60.0, 0.0) == 1.0
        # Quarter through
        assert compute_game_progress("P1", 15.0, 0.0) == 0.25
        # OT (exceeds 1.0)
        progress = compute_game_progress("OT", 63.0, 0.0)
        assert progress > 1.0


# ---------------------------------------------------------------------------
# OT Guarantee Engine
# ---------------------------------------------------------------------------


class TestOTGuaranteeEngine:
    def test_analyze_tied_game(self):
        engine = OTGuaranteeEngine.__new__(OTGuaranteeEngine)
        result = engine.analyze_ot_guarantee(3, 3)

        assert result is not None
        assert result.current_total == 6
        assert result.guaranteed_final == 7
        assert 6.5 in result.over_lines_guaranteed  # 7 > 6.5
        assert 5.5 in result.over_lines_guaranteed  # 7 > 5.5
        assert 7.5 in result.under_lines_guaranteed  # 7 < 7.5
        assert 8.5 in result.under_lines_guaranteed  # 7 < 8.5
        assert 7.5 in result.over_lines_dead          # 7 < 7.5 → over dead
        assert 6.5 in result.under_lines_dead          # 7 > 6.5 → under dead

    def test_analyze_untied_returns_none(self):
        engine = OTGuaranteeEngine.__new__(OTGuaranteeEngine)
        assert engine.analyze_ot_guarantee(3, 2) is None
        assert engine.analyze_ot_guarantee(4, 1) is None

    def test_analyze_low_scoring_tie(self):
        engine = OTGuaranteeEngine.__new__(OTGuaranteeEngine)
        result = engine.analyze_ot_guarantee(1, 1)

        assert result.current_total == 2
        assert result.guaranteed_final == 3
        # Over 4.5 is dead (3 < 4.5)
        assert 4.5 in result.over_lines_dead
        # Under 4.5 is guaranteed (3 < 4.5)
        assert 4.5 in result.under_lines_guaranteed

    def test_analyze_high_scoring_tie(self):
        engine = OTGuaranteeEngine.__new__(OTGuaranteeEngine)
        result = engine.analyze_ot_guarantee(5, 5)

        assert result.current_total == 10
        assert result.guaranteed_final == 11
        # Over 10.5 guaranteed (11 > 10.5)
        assert 10.5 in result.over_lines_guaranteed
        # Under 10.5 dead (11 > 10.5)
        assert 10.5 in result.under_lines_dead

    @pytest.mark.asyncio
    async def test_fires_in_ot_tied(self, store):
        market_id, _ = await _setup_market_with_totals(store, [5.5, 6.5, 7.5])
        engine = OTGuaranteeEngine(store)

        # Game tied 3-3 in OT → final = 7
        state = _game_state(home_score=3, away_score=3, period="OT", clock_minutes=61.0)
        signals = await engine.evaluate_game_state(market_id, state, store)

        types = {s.signal_type for s in signals}
        # Over 5.5 guaranteed (7 > 5.5)
        assert "ot_guarantee_over" in types
        # Under 7.5 guaranteed (7 < 7.5)
        assert "ot_guarantee_under" in types

        # Check details
        for s in signals:
            assert s.details["guaranteed"] is True
            assert s.details["guaranteed_final"] == 7
            assert s.severity == "critical"

    @pytest.mark.asyncio
    async def test_no_fire_in_regulation(self, store):
        market_id, _ = await _setup_market_with_totals(store)
        engine = OTGuaranteeEngine(store)

        state = _game_state(home_score=3, away_score=3, period="P3", clock_minutes=55.0)
        signals = await engine.evaluate_game_state(market_id, state, store)
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_no_fire_untied_ot(self, store):
        market_id, _ = await _setup_market_with_totals(store)
        engine = OTGuaranteeEngine(store)

        # Untied in OT — handled by ScoreLockEngine
        state = _game_state(home_score=4, away_score=3, period="OT", clock_minutes=61.0)
        signals = await engine.evaluate_game_state(market_id, state, store)
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_dedup_signals(self, store):
        market_id, _ = await _setup_market_with_totals(store, [6.5])
        engine = OTGuaranteeEngine(store)

        state = _game_state(home_score=3, away_score=3, period="OT", clock_minutes=61.0)
        signals1 = await engine.evaluate_game_state(market_id, state, store)
        signals2 = await engine.evaluate_game_state(market_id, state, store)

        assert len(signals1) == 1
        assert len(signals2) == 0  # deduped


# ---------------------------------------------------------------------------
# Score Lock Engine
# ---------------------------------------------------------------------------


class TestScoreLockEngine:
    @pytest.mark.asyncio
    async def test_fires_on_ot_goal(self, store):
        market_id, _ = await _setup_market_with_totals(store, [5.5, 6.5, 7.5])
        engine = ScoreLockEngine(store)

        # OT goal scored: 4-3 = 7, game is over
        state = _game_state(home_score=4, away_score=3, period="OT", clock_minutes=62.0)
        signals = await engine.evaluate_game_state(market_id, state, store)

        assert len(signals) > 0
        for s in signals:
            assert s.details["deterministic"] is True
            assert s.details["final_total"] == 7
            assert s.severity == "critical"

        # Check specific lines
        details_by_line = {s.details["line"]: s for s in signals}
        assert details_by_line[5.5].signal_type == "score_lock_over"   # 7 > 5.5
        assert details_by_line[6.5].signal_type == "score_lock_over"   # 7 > 6.5
        assert details_by_line[7.5].signal_type == "score_lock_under"  # 7 < 7.5

    @pytest.mark.asyncio
    async def test_no_fire_tied_ot(self, store):
        market_id, _ = await _setup_market_with_totals(store)
        engine = ScoreLockEngine(store)

        state = _game_state(home_score=3, away_score=3, period="OT", clock_minutes=61.0)
        signals = await engine.evaluate_game_state(market_id, state, store)
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_no_fire_regulation(self, store):
        market_id, _ = await _setup_market_with_totals(store)
        engine = ScoreLockEngine(store)

        state = _game_state(home_score=4, away_score=3, period="P3", clock_minutes=55.0)
        signals = await engine.evaluate_game_state(market_id, state, store)
        assert len(signals) == 0


# ---------------------------------------------------------------------------
# Near-OT Engine
# ---------------------------------------------------------------------------


class TestNearOTEngine:
    @pytest.mark.asyncio
    async def test_fires_tied_late_p3(self, store):
        market_id, _ = await _setup_market_with_totals(store, [6.5])
        engine = NearOTEngine(store)

        # Tied 3-3, 2 minutes left in P3
        state = _game_state(
            home_score=3, away_score=3, period="P3",
            clock_minutes=58.0, clock_seconds=0.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)

        assert len(signals) > 0
        for s in signals:
            assert "near_ot" in s.signal_type
            assert s.details["projected_final_if_ot"] == 7

    @pytest.mark.asyncio
    async def test_no_fire_if_not_tied(self, store):
        market_id, _ = await _setup_market_with_totals(store, [6.5])
        engine = NearOTEngine(store)

        state = _game_state(
            home_score=3, away_score=2, period="P3",
            clock_minutes=58.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_no_fire_early_p3(self, store):
        market_id, _ = await _setup_market_with_totals(store, [6.5])
        engine = NearOTEngine(store)

        # Tied but 15 minutes left — too early
        state = _game_state(
            home_score=3, away_score=3, period="P3",
            clock_minutes=45.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_tiers_fire_progressively(self, store):
        market_id, _ = await _setup_market_with_totals(store, [6.5])
        engine = NearOTEngine(store)

        # 4 min left — only 5min tier fires
        state = _game_state(
            home_score=2, away_score=2, period="P3",
            clock_minutes=56.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)
        tier_names = [s.details["tier"] for s in signals]
        assert "near_ot_5min" in tier_names
        assert "near_ot_1min" not in tier_names


# ---------------------------------------------------------------------------
# Tied Game Floor Engine
# ---------------------------------------------------------------------------


class TestTiedGameFloorEngine:
    @pytest.mark.asyncio
    async def test_tied_1_1_guarantees_over_2_5(self, store):
        """Tied 1-1 → min final = 3 → Over 2.5 guaranteed."""
        market_id, _ = await _setup_market_with_totals(store, [2.5, 4.5, 6.5])
        engine = TiedGameFloorEngine(store)

        state = _game_state(
            home_score=1, away_score=1, period="P2",
            clock_minutes=30.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)

        # Over 2.5 guaranteed (3 > 2.5), but NOT over 4.5 or 6.5
        guaranteed_lines = [s.details["line"] for s in signals]
        assert 2.5 in guaranteed_lines
        assert 4.5 not in guaranteed_lines
        assert 6.5 not in guaranteed_lines

    @pytest.mark.asyncio
    async def test_tied_2_2_guarantees_over_4_5(self, store):
        """Tied 2-2 → min final = 5 → Over 4.5 guaranteed."""
        market_id, _ = await _setup_market_with_totals(store, [2.5, 4.5, 6.5])
        engine = TiedGameFloorEngine(store)

        state = _game_state(
            home_score=2, away_score=2, period="P2",
            clock_minutes=35.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)

        guaranteed_lines = [s.details["line"] for s in signals]
        assert 2.5 in guaranteed_lines
        assert 4.5 in guaranteed_lines
        assert 6.5 not in guaranteed_lines

    @pytest.mark.asyncio
    async def test_tied_3_3_guarantees_over_6_5(self, store):
        """Tied 3-3 → min final = 7 → Over 6.5 guaranteed."""
        market_id, _ = await _setup_market_with_totals(store, [4.5, 6.5, 7.5])
        engine = TiedGameFloorEngine(store)

        state = _game_state(
            home_score=3, away_score=3, period="P3",
            clock_minutes=50.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)

        guaranteed_lines = [s.details["line"] for s in signals]
        assert 4.5 in guaranteed_lines
        assert 6.5 in guaranteed_lines
        assert 7.5 not in guaranteed_lines  # 7 < 7.5, not guaranteed from floor

    @pytest.mark.asyncio
    async def test_no_fire_when_untied(self, store):
        """Only tied games get floor guarantee."""
        market_id, _ = await _setup_market_with_totals(store, [4.5])
        engine = TiedGameFloorEngine(store)

        state = _game_state(
            home_score=3, away_score=2, period="P3",
            clock_minutes=50.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_no_fire_in_ot(self, store):
        """OT is handled by OTGuaranteeEngine, not floor engine."""
        market_id, _ = await _setup_market_with_totals(store, [6.5])
        engine = TiedGameFloorEngine(store)

        state = _game_state(
            home_score=3, away_score=3, period="OT",
            clock_minutes=61.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_only_over_side(self, store):
        """Floor engine only guarantees over, not under."""
        market_id, _ = await _setup_market_with_totals(store, [6.5])
        engine = TiedGameFloorEngine(store)

        state = _game_state(
            home_score=3, away_score=3, period="P3",
            clock_minutes=55.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)

        for s in signals:
            assert s.details["side"] == "over"
            assert s.details["guaranteed"] is True
            assert s.details["min_final"] == 7

    @pytest.mark.asyncio
    async def test_tiers_match_game_remaining(self, store):
        """Later tiers fire when closer to end of regulation."""
        market_id, _ = await _setup_market_with_totals(store, [6.5])
        engine = TiedGameFloorEngine(store)

        # 5 min left in regulation → ~8.3% remaining
        state = _game_state(
            home_score=3, away_score=3, period="P3",
            clock_minutes=55.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)

        tiers = [s.details["tier"] for s in signals]
        assert "tied_floor_p3_late" in tiers
        assert "tied_floor_p3_mid" in tiers
        assert "tied_floor_p3" in tiers

    @pytest.mark.asyncio
    async def test_fires_early_game_tied(self, store):
        """Tied 1-1 in P1 still fires (floor is real), just less actionable."""
        market_id, _ = await _setup_market_with_totals(store, [2.5])
        engine = TiedGameFloorEngine(store)

        state = _game_state(
            home_score=1, away_score=1, period="P1",
            clock_minutes=10.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)

        # Should fire the "any" tier at minimum
        tiers = [s.details["tier"] for s in signals]
        assert "tied_floor_any" in tiers

    @pytest.mark.asyncio
    async def test_dedup(self, store):
        """Same signal doesn't fire twice."""
        market_id, _ = await _setup_market_with_totals(store, [6.5])
        engine = TiedGameFloorEngine(store)

        state = _game_state(
            home_score=3, away_score=3, period="P3",
            clock_minutes=58.0,
        )
        signals1 = await engine.evaluate_game_state(market_id, state, store)
        signals2 = await engine.evaluate_game_state(market_id, state, store)

        assert len(signals1) > 0
        assert len(signals2) == 0  # deduped


# ---------------------------------------------------------------------------
# Regulation Clinch Engine
# ---------------------------------------------------------------------------


class TestRegulationClinchEngine:
    @pytest.mark.asyncio
    async def test_over_clinch(self, store):
        market_id, _ = await _setup_market_with_totals(store, [5.5])
        engine = RegulationClinchEngine(store)

        # Score 4-3 = 7 > 5.5, over already clinched
        state = _game_state(
            home_score=4, away_score=3, period="P2",
            clock_minutes=30.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)

        assert len(signals) == 1
        assert signals[0].signal_type == "reg_clinch_over"
        assert signals[0].details["deterministic"] is True

    @pytest.mark.asyncio
    async def test_no_clinch_under_line(self, store):
        market_id, _ = await _setup_market_with_totals(store, [7.5])
        engine = RegulationClinchEngine(store)

        # Score 4-3 = 7 < 7.5, not clinched yet
        state = _game_state(
            home_score=4, away_score=3, period="P2",
            clock_minutes=30.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)
        # 30 min remaining × 0.15 goals/min = 4.5 possible goals
        # Need 1 more goal to hit 7.5 → not clinchable for under
        assert not any(s.signal_type == "reg_clinch_over" for s in signals)

    @pytest.mark.asyncio
    async def test_no_fire_in_ot(self, store):
        market_id, _ = await _setup_market_with_totals(store, [5.5])
        engine = RegulationClinchEngine(store)

        state = _game_state(
            home_score=4, away_score=3, period="OT",
            clock_minutes=61.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)
        assert len(signals) == 0


# ---------------------------------------------------------------------------
# Hockey Trend Engine
# ---------------------------------------------------------------------------


class TestHockeyTrendEngine:
    @pytest.mark.asyncio
    async def test_over_trend_fires(self, store):
        market_id, _ = await _setup_market_with_totals(store, [6.5])

        # Custom variant: score >= 80%, remaining >= 25%
        variants = [
            HockeyTrendVariant("test_over", 0.80, 0.25),
        ]
        engine = HockeyTrendEngine(store, variants)

        # Score 4-2 = 6 on 6.5 line → 92.3%, game at 40 min → 33% remaining
        state = _game_state(
            home_score=4, away_score=2, period="P2",
            clock_minutes=40.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)
        assert len(signals) == 1
        assert "hockey_trend_over" in signals[0].signal_type

    @pytest.mark.asyncio
    async def test_under_trend_fires(self, store):
        market_id, _ = await _setup_market_with_totals(store, [6.5])

        # Under variant: score <= 60%, remaining <= 20%
        variants = [
            HockeyTrendVariant("test_under", 0.60, 0.20, side="under"),
        ]
        engine = HockeyTrendEngine(store, variants)

        # Score 2-1 = 3 on 6.5 line → 46.2%, game at 50 min → 16.7% remaining
        state = _game_state(
            home_score=2, away_score=1, period="P3",
            clock_minutes=50.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)
        assert len(signals) == 1
        assert "hockey_trend_under" in signals[0].signal_type

    @pytest.mark.asyncio
    async def test_no_fire_in_ot(self, store):
        market_id, _ = await _setup_market_with_totals(store, [6.5])
        variants = [HockeyTrendVariant("test", 0.50, 0.05)]
        engine = HockeyTrendEngine(store, variants)

        state = _game_state(
            home_score=3, away_score=3, period="OT",
            clock_minutes=61.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_disabled_variant_skipped(self, store):
        market_id, _ = await _setup_market_with_totals(store, [6.5])
        variants = [HockeyTrendVariant("disabled", 0.50, 0.50, enabled=False)]
        engine = HockeyTrendEngine(store, variants)

        state = _game_state(home_score=5, away_score=3, period="P2", clock_minutes=25.0)
        signals = await engine.evaluate_game_state(market_id, state, store)
        assert len(signals) == 0


# ---------------------------------------------------------------------------
# Speculative Trigger Engine
# ---------------------------------------------------------------------------


class TestSpeculativeTriggerEngine:
    def test_minute_to_bucket(self):
        assert _minute_to_bucket(0.0) == 5     # clamps to min 5
        assert _minute_to_bucket(2.5) == 5
        assert _minute_to_bucket(7.0) == 5
        assert _minute_to_bucket(8.0) == 10
        assert _minute_to_bucket(10.0) == 10
        assert _minute_to_bucket(30.0) == 30
        assert _minute_to_bucket(59.0) == 60
        assert _minute_to_bucket(65.0) == 60   # clamps to max 60

    @pytest.mark.asyncio
    async def test_over_5_5_fires_with_3_goals_at_min10(self, store):
        """3+ goals by minute 10 → 90.8% over 5.5 historically."""
        market_id, _ = await _setup_market_with_totals(store, [5.5])
        engine = SpeculativeTriggerEngine(store)

        # 3 goals (2-1) at minute 10
        state = _game_state(
            home_score=2, away_score=1, period="P1",
            clock_minutes=10.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)

        assert len(signals) == 1
        assert signals[0].details["side"] == "over"
        assert signals[0].details["historical_prob"] >= 0.90
        assert signals[0].details["trigger_score"] == 3

    @pytest.mark.asyncio
    async def test_under_6_5_fires_with_1_goal_at_min35(self, store):
        """1 goal by minute 35 → 91.2% under 6.5 historically."""
        market_id, _ = await _setup_market_with_totals(store, [6.5])
        engine = SpeculativeTriggerEngine(store)

        # 1 goal (1-0) at minute 35
        state = _game_state(
            home_score=1, away_score=0, period="P2",
            clock_minutes=35.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)

        assert len(signals) >= 1
        under_signals = [s for s in signals if s.details["side"] == "under"]
        assert len(under_signals) == 1
        assert under_signals[0].details["historical_prob"] >= 0.90

    @pytest.mark.asyncio
    async def test_no_fire_in_ot(self, store):
        market_id, _ = await _setup_market_with_totals(store, [5.5])
        engine = SpeculativeTriggerEngine(store)

        state = _game_state(
            home_score=3, away_score=3, period="OT",
            clock_minutes=61.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_no_fire_when_below_threshold(self, store):
        """2 goals at minute 10 should NOT trigger over 6.5 (only 3+ does)."""
        market_id, _ = await _setup_market_with_totals(store, [6.5])
        engine = SpeculativeTriggerEngine(store)

        state = _game_state(
            home_score=1, away_score=1, period="P1",
            clock_minutes=10.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)

        over_signals = [s for s in signals if s.details["side"] == "over"]
        assert len(over_signals) == 0

    @pytest.mark.asyncio
    async def test_dedup(self, store):
        market_id, _ = await _setup_market_with_totals(store, [5.5])
        engine = SpeculativeTriggerEngine(store)

        state = _game_state(
            home_score=2, away_score=1, period="P1",
            clock_minutes=10.0,
        )
        signals1 = await engine.evaluate_game_state(market_id, state, store)
        signals2 = await engine.evaluate_game_state(market_id, state, store)

        assert len(signals1) >= 1
        assert len(signals2) == 0

    @pytest.mark.asyncio
    async def test_high_score_triggers_multiple_lines(self, store):
        """5 goals at minute 20 should trigger overs on 4.5 AND 5.5 (but maybe not 7.5)."""
        market_id, _ = await _setup_market_with_totals(store, [4.5, 5.5, 6.5, 7.5])
        engine = SpeculativeTriggerEngine(store)

        state = _game_state(
            home_score=3, away_score=2, period="P1",
            clock_minutes=20.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)

        over_lines = {s.details["line"] for s in signals if s.details["side"] == "over"}
        # 5 goals by min 20: over 4.5 (100%), over 5.5 (100%), over 6.5 (95.4%), over 7.5 (86.3%)
        assert 5.5 in over_lines
        assert 6.5 in over_lines

    @pytest.mark.asyncio
    async def test_under_trigger_low_scoring(self, store):
        """0 goals at minute 35 → 94.4% under 6.5."""
        market_id, _ = await _setup_market_with_totals(store, [6.5])
        engine = SpeculativeTriggerEngine(store)

        state = _game_state(
            home_score=0, away_score=0, period="P2",
            clock_minutes=35.0,
        )
        signals = await engine.evaluate_game_state(market_id, state, store)

        assert len(signals) >= 1
        under_signals = [s for s in signals if s.details["side"] == "under"]
        assert len(under_signals) == 1
        assert under_signals[0].details["historical_prob"] >= 0.94


# ---------------------------------------------------------------------------
# Default variants validation
# ---------------------------------------------------------------------------


class TestDefaultVariants:
    def test_all_variants_disabled(self):
        """All default hockey variants must have is_live=False."""
        for v in DEFAULT_HOCKEY_TREND_VARIANTS:
            assert v.is_live is False, f"{v.name} has is_live=True"

    def test_variant_names_unique(self):
        names = [v.name for v in DEFAULT_HOCKEY_TREND_VARIANTS]
        assert len(names) == len(set(names)), "Duplicate variant names"

    def test_over_variants_have_correct_side(self):
        for v in DEFAULT_HOCKEY_TREND_VARIANTS:
            if "over" in v.name:
                assert v.side == "over", f"{v.name} should be over"
            if "under" in v.name:
                assert v.side == "under", f"{v.name} should be under"


# ---------------------------------------------------------------------------
# Coordinator (integration)
# ---------------------------------------------------------------------------


class TestHockeySignalCoordinator:
    @pytest.mark.asyncio
    async def test_ot_tied_fires_guarantee(self, store):
        market_id, _ = await _setup_market_with_totals(store, [5.5, 6.5, 7.5])
        coord = HockeySignalCoordinator(store)

        state = _game_state(home_score=3, away_score=3, period="OT", clock_minutes=61.0)
        signals = await coord.evaluate_game_state(market_id, state, store)

        types = {s.signal_type for s in signals}
        assert "ot_guarantee_over" in types
        assert "ot_guarantee_under" in types

    @pytest.mark.asyncio
    async def test_ot_goal_fires_score_lock(self, store):
        market_id, _ = await _setup_market_with_totals(store, [6.5, 7.5])
        coord = HockeySignalCoordinator(store)

        state = _game_state(home_score=4, away_score=3, period="OT", clock_minutes=62.0)
        signals = await coord.evaluate_game_state(market_id, state, store)

        types = {s.signal_type for s in signals}
        assert "score_lock_over" in types or "score_lock_under" in types

    @pytest.mark.asyncio
    async def test_regulation_clinch_fires(self, store):
        market_id, _ = await _setup_market_with_totals(store, [5.5])
        coord = HockeySignalCoordinator(store)

        # Score already over the line in P2
        state = _game_state(home_score=4, away_score=3, period="P2", clock_minutes=30.0)
        signals = await coord.evaluate_game_state(market_id, state, store)

        types = {s.signal_type for s in signals}
        assert "reg_clinch_over" in types

    @pytest.mark.asyncio
    async def test_tied_late_p3_fires_near_ot(self, store):
        market_id, _ = await _setup_market_with_totals(store, [6.5])
        coord = HockeySignalCoordinator(store)

        state = _game_state(
            home_score=3, away_score=3, period="P3",
            clock_minutes=59.0,
        )
        signals = await coord.evaluate_game_state(market_id, state, store)

        has_near_ot = any("near_ot" in s.signal_type for s in signals)
        assert has_near_ot

    @pytest.mark.asyncio
    async def test_tied_in_regulation_fires_floor(self, store):
        """Coordinator should fire tied_floor signals when tied in regulation."""
        market_id, _ = await _setup_market_with_totals(store, [4.5, 6.5])
        coord = HockeySignalCoordinator(store)

        # Tied 2-2 in P2 → min final = 5 → Over 4.5 guaranteed
        state = _game_state(
            home_score=2, away_score=2, period="P2",
            clock_minutes=35.0,
        )
        signals = await coord.evaluate_game_state(market_id, state, store)

        floor_signals = [s for s in signals if "tied_floor" in s.signal_type]
        assert len(floor_signals) > 0
        # Should guarantee over 4.5 but NOT over 6.5
        floor_lines = [s.details["line"] for s in floor_signals]
        assert 4.5 in floor_lines
        assert 6.5 not in floor_lines

    @pytest.mark.asyncio
    async def test_speculative_triggers_fire_via_coordinator(self, store):
        """Coordinator should fire speculative triggers for high-scoring games."""
        market_id, _ = await _setup_market_with_totals(store, [5.5, 6.5])
        coord = HockeySignalCoordinator(store)

        # 4 goals (3-1) at minute 20 → should trigger over 5.5 (96%)
        state = _game_state(
            home_score=3, away_score=1, period="P1",
            clock_minutes=20.0,
        )
        signals = await coord.evaluate_game_state(market_id, state, store)

        spec_signals = [s for s in signals if "spec_" in s.signal_type]
        assert len(spec_signals) > 0
        spec_lines = {s.details["line"] for s in spec_signals if s.details["side"] == "over"}
        assert 5.5 in spec_lines
