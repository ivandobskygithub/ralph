"""Tests for the SignalEngine module."""

from __future__ import annotations

from datetime import datetime, timezone, timedelta

import pytest

from arb.signal_engine import (
    PriceUpdate,
    Signal,
    SignalEngine,
    check_arb,
    compute_edge,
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
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=60)).strftime(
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
        # Only a stale kambi snapshot (60s old)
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
