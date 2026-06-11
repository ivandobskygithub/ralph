"""Tests for the EV-checked entry path of order_consumer, the dry-run/freshness
gates, the ClinchSignalEngine, and per-league live gating of trend variants."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from arb.config import SystemConfig, TrendVariant
from arb.order_manager import OrderManager
from arb.pipeline import SIGNAL_QUEUE_MAX, order_consumer
from arb.signal_engine import ClinchSignalEngine, Signal, TrendSignalEngine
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
    """Market + totals token + a pending clinch_over signal + FK order row."""
    market_id = await store.upsert_market(
        "2026-03-14|BOS|LAL",
        league="nba",
        home_team_canonical="BOS",
        away_team_canonical="LAL",
        kambi_event_id=12345,
    )
    await store.db.execute(
        """INSERT INTO tokens
           (market_id, polymarket_market_id, condition_id,
            clob_token_id_yes, clob_token_id_no, sports_market_type, line)
           VALUES (?, 'pm-total', 'cond-1', 'tok-yes', 'tok-no', 'total', 220.5)""",
        [market_id],
    )
    await store.db.execute(
        """INSERT INTO signals
           (token_id, signal_type, severity, is_actionable, acted_on,
            poly_yes_price, poly_no_price, kambi_implied_prob, edge_pct,
            variant, outcome)
           VALUES (1, 'clinch_over', 'critical', 1, 0,
                   0.85, 0.15, 0.0, 0.0, 'clinch_over', 'pending')""",
    )
    # Pre-seed an order row so position FK constraints pass (order_id=1)
    await store.db.execute(
        """INSERT INTO orders
           (token_id, signal_id, platform, side, order_type,
            clob_token_id, price, size, status, is_dry_run)
           VALUES (1, 1, 'polymarket', 'BUY', 'GTC',
                   'tok-yes', 0.85, 10.0, 'dry_run', 1)""",
    )
    await store.db.commit()
    return store


@pytest.fixture
def signal_queue():
    return asyncio.Queue(maxsize=SIGNAL_QUEUE_MAX)


def _clinch_signal(**detail_overrides) -> Signal:
    details = {
        "variant": "clinch_over",
        "side": "over",
        "line": 220.5,
        "is_live": True,
        "order_size_usd": 25.0,
        "limit_price": 0.0,
        "stop_loss_price": 0.0,
        "est_win_prob": 0.997,
        "est_games": 10_000,
        "league": "nba",
    }
    details.update(detail_overrides)
    return Signal(
        token_id=1,
        signal_type="clinch_over",
        severity="critical",
        poly_yes_price=0.85,
        poly_no_price=0.15,
        kambi_implied_prob=0.0,
        edge_pct=0.0,
        is_actionable=True,
        details=details,
    )


def _manager() -> AsyncMock:
    manager = AsyncMock(spec=OrderManager)
    manager.execute = AsyncMock(return_value={
        "status": "submitted", "poly_order_id": "poly-1", "order_id": 1,
    })
    return manager


async def _run_consumer(manager, store, signal_queue, config, poly_client=None):
    task = asyncio.create_task(
        order_consumer(manager, store, signal_queue, config, poly_client)
    )
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def _insert_fresh_game_state(store, market_id=1):
    await store.insert_game_state(
        market_id=market_id, period="Q4", home_score=115, away_score=110,
        game_clock_minutes=46, game_clock_seconds=0, clock_running=1, is_live=1,
    )


# ---------------------------------------------------------------------------
# Hard gates: ARB_DRY_RUN and game-state freshness
# ---------------------------------------------------------------------------


class TestOrderConsumerGates:
    async def test_dry_run_config_overrides_is_live(self, seeded_store, signal_queue):
        """config.dry_run=True must force is_live=False regardless of details."""
        config = SystemConfig(dry_run=True)
        manager = _manager()
        await _insert_fresh_game_state(seeded_store)
        signal_queue.put_nowait(_clinch_signal())

        await _run_consumer(manager, seeded_store, signal_queue, config)

        manager.execute.assert_called_once()
        req = manager.execute.call_args[0][0]
        assert req.is_live is False

    async def test_missing_game_state_downgrades_live_order(
        self, seeded_store, signal_queue,
    ):
        config = SystemConfig(dry_run=False)
        manager = _manager()
        # No game_states row at all → stale/missing feed
        signal_queue.put_nowait(_clinch_signal())

        await _run_consumer(manager, seeded_store, signal_queue, config)

        manager.execute.assert_called_once()
        req = manager.execute.call_args[0][0]
        assert req.is_live is False

    async def test_stale_game_state_downgrades_live_order(
        self, seeded_store, signal_queue,
    ):
        config = SystemConfig(dry_run=False)
        manager = _manager()
        await seeded_store.insert_game_state(
            market_id=1, period="Q4", home_score=115, away_score=110,
            game_clock_minutes=46, game_clock_seconds=0, clock_running=1,
            is_live=1, captured_at="2026-03-14 00:00:00",  # long ago
        )
        signal_queue.put_nowait(_clinch_signal())

        await _run_consumer(manager, seeded_store, signal_queue, config)

        req = manager.execute.call_args[0][0]
        assert req.is_live is False

    async def test_fresh_game_state_keeps_order_live(self, seeded_store, signal_queue):
        config = SystemConfig(dry_run=False, taker_entries=False)
        manager = _manager()
        await _insert_fresh_game_state(seeded_store)
        signal_queue.put_nowait(_clinch_signal())

        await _run_consumer(manager, seeded_store, signal_queue, config)

        req = manager.execute.call_args[0][0]
        assert req.is_live is True


# ---------------------------------------------------------------------------
# EV-checked taker entry
# ---------------------------------------------------------------------------


class TestEVTakerEntry:
    async def test_taker_path_plans_fak_buy_from_ask_ladder(
        self, seeded_store, signal_queue,
    ):
        config = SystemConfig(dry_run=False, taker_entries=True)
        manager = _manager()
        await _insert_fresh_game_state(seeded_store)
        poly_client = AsyncMock()
        poly_client.get_order_books = AsyncMock(return_value=[
            {"token_id": "tok-yes", "asks": [
                {"price": "0.70", "size": "50"},
                {"price": "0.80", "size": "50"},
            ]},
        ])
        signal_queue.put_nowait(_clinch_signal())

        await _run_consumer(
            manager, seeded_store, signal_queue, config, poly_client,
        )

        manager.execute.assert_called_once()
        req = manager.execute.call_args[0][0]
        assert req.is_live is True
        assert req.order_type == "FAK"
        # p_lb(0.997, 10k) ≈ 0.9957 → cap 0.96; Kelly stake capped by the
        # $50 per-game headroom → 50 sh @ 0.70 + 18.75 sh @ 0.80
        assert req.price == pytest.approx(0.80)  # worst accepted ask level
        assert req.size == pytest.approx(68.75)
        assert req.clob_token_id == "tok-yes"
        assert req.side == "BUY"

    async def test_no_ev_at_ask_downgrades_to_dry_run(
        self, seeded_store, signal_queue,
    ):
        config = SystemConfig(dry_run=False, taker_entries=True)
        manager = _manager()
        await _insert_fresh_game_state(seeded_store)
        poly_client = AsyncMock()
        # Every ask is above the EV cap (~0.96)
        poly_client.get_order_books = AsyncMock(return_value=[
            {"token_id": "tok-yes", "asks": [{"price": "0.98", "size": "100"}]},
        ])
        signal_queue.put_nowait(_clinch_signal())

        await _run_consumer(
            manager, seeded_store, signal_queue, config, poly_client,
        )

        manager.execute.assert_called_once()
        req = manager.execute.call_args[0][0]
        assert req.is_live is False  # record for data, never rest a limit
        assert req.order_type != "FAK"

    async def test_book_fetch_failure_downgrades_to_dry_run(
        self, seeded_store, signal_queue,
    ):
        config = SystemConfig(dry_run=False, taker_entries=True)
        manager = _manager()
        await _insert_fresh_game_state(seeded_store)
        poly_client = AsyncMock()
        poly_client.get_order_books = AsyncMock(side_effect=RuntimeError("down"))
        signal_queue.put_nowait(_clinch_signal())

        await _run_consumer(
            manager, seeded_store, signal_queue, config, poly_client,
        )

        req = manager.execute.call_args[0][0]
        assert req.is_live is False

    async def test_legacy_path_caps_price_at_ev_cap(self, seeded_store, signal_queue):
        """taker_entries off: resting limit, but never priced above p_lb - margin."""
        config = SystemConfig(dry_run=False, taker_entries=False)
        manager = _manager()
        await _insert_fresh_game_state(seeded_store)
        # Captured market price ABOVE the cap
        signal_queue.put_nowait(_clinch_signal())
        # poly_yes_price 0.85 < cap 0.96 → stays; use a high limit to verify cap
        sig = signal_queue.get_nowait()
        sig.poly_yes_price = 0.99
        signal_queue.put_nowait(sig)

        await _run_consumer(manager, seeded_store, signal_queue, config)

        req = manager.execute.call_args[0][0]
        assert req.is_live is True
        assert req.price <= 0.96


# ---------------------------------------------------------------------------
# ClinchSignalEngine
# ---------------------------------------------------------------------------


async def _seed_totals_market(store, market_type="total", line=220.5):
    market_id = await store.upsert_market(
        "2026-03-14|BOS|LAL",
        league="nba",
        home_team_canonical="BOS",
        away_team_canonical="LAL",
    )
    await store.upsert_token(
        market_id=market_id,
        polymarket_market_id="pm-total",
        condition_id="cond-t",
        clob_token_id_yes="tok-yes",
        clob_token_id_no="tok-no",
        sports_market_type=market_type,
        line=line,
    )
    return market_id


class TestClinchSignalEngine:
    async def test_fires_once_when_line_clinched(self, store):
        market_id = await _seed_totals_market(store)
        engine = ClinchSignalEngine(store)
        game_state = {"home_score": 115, "away_score": 110, "period": "Q4"}

        signals = await engine.evaluate_game_state(market_id, game_state, store)

        assert len(signals) == 1
        sig = signals[0]
        assert sig.signal_type == "clinch_over"
        assert sig.details["is_live"] is True
        assert sig.details["est_win_prob"] == pytest.approx(0.997)
        assert sig.details["est_games"] == 10_000
        assert sig.details["side"] == "over"
        assert sig.is_actionable is True

        # Dedup: second evaluation fires nothing
        again = await engine.evaluate_game_state(market_id, game_state, store)
        assert again == []

    async def test_combined_at_or_below_line_does_not_fire(self, store):
        market_id = await _seed_totals_market(store)
        engine = ClinchSignalEngine(store)
        game_state = {"home_score": 110, "away_score": 105, "period": "Q4"}  # 215

        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert signals == []

    async def test_h1_token_outside_first_half_does_not_fire(self, store):
        market_id = await _seed_totals_market(store, market_type="total_h1", line=110.5)
        engine = ClinchSignalEngine(store)
        # Combined 115 > 110.5, but the game is in Q3 — H1 outcome already fixed
        game_state = {"home_score": 60, "away_score": 55, "period": "Q3"}

        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert signals == []

    async def test_h1_token_inside_first_half_fires(self, store):
        market_id = await _seed_totals_market(store, market_type="total_h1", line=110.5)
        engine = ClinchSignalEngine(store)
        game_state = {"home_score": 60, "away_score": 55, "period": "Q2"}

        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert len(signals) == 1
        assert signals[0].signal_type == "clinch_over"

    async def test_zero_score_does_not_fire(self, store):
        market_id = await _seed_totals_market(store, line=0.5)
        engine = ClinchSignalEngine(store)
        game_state = {"home_score": 0, "away_score": 0, "period": "Q1"}
        signals = await engine.evaluate_game_state(market_id, game_state, store)
        assert signals == []


# ---------------------------------------------------------------------------
# Per-league live gating (TrendSignalEngine)
# ---------------------------------------------------------------------------


class TestTrendLiveLeagueGating:
    VARIANT = TrendVariant(
        "under_score80_remaining10", 0.80, 0.10, side="under",
        is_live=True, order_size_usd=10.0, limit_price=0.72,
        stop_loss_price=0.58, live_leagues=("ncaab",),
        est_win_prob=0.95, est_games=45,
    )

    async def _seed(self, store, game_key, league, line):
        market_id = await store.upsert_market(
            game_key, league=league,
            home_team_canonical="AAA", away_team_canonical="BBB",
        )
        await store.upsert_token(
            market_id=market_id,
            polymarket_market_id=f"pm-{game_key}",
            condition_id=f"cond-{game_key}",
            clob_token_id_yes=f"yes-{game_key}",
            clob_token_id_no=f"no-{game_key}",
            sports_market_type="total",
            line=line,
        )
        return market_id

    async def test_nba_signal_fires_but_is_not_live(self, store):
        market_id = await self._seed(store, "2026-03-14|A|B", "nba", 220.5)
        engine = TrendSignalEngine(store, [self.VARIANT])
        # NBA: 44.5 of 48 min elapsed → 7.3% remaining; 160/220.5 = 72.6%
        game_state = {
            "home_score": 80, "away_score": 80,
            "period": "Q4", "clock_minutes": 44, "clock_seconds": 30,
        }

        signals = await engine.evaluate_game_state(
            market_id, game_state, store, league="nba",
        )

        assert len(signals) == 1
        assert signals[0].details["is_live"] is False
        assert signals[0].details["league"] == "nba"

    async def test_ncaab_signal_is_live(self, store):
        market_id = await self._seed(store, "2026-03-14|C|D", "ncaab", 140.5)
        engine = TrendSignalEngine(store, [self.VARIANT])
        # NCAAB: 37 of 40 min elapsed → 7.5% remaining; 100/140.5 = 71.2%
        game_state = {
            "home_score": 50, "away_score": 50,
            "period": "H2", "clock_minutes": 37, "clock_seconds": 0,
        }

        signals = await engine.evaluate_game_state(
            market_id, game_state, store, league="ncaab",
        )

        assert len(signals) == 1
        assert signals[0].details["is_live"] is True
        assert signals[0].details["est_win_prob"] == pytest.approx(0.95)
        assert signals[0].details["est_games"] == 45

    async def test_variant_without_league_restriction_is_live_everywhere(self, store):
        variant = TrendVariant(
            "under_open", 0.80, 0.10, side="under", is_live=True,
        )
        market_id = await self._seed(store, "2026-03-14|E|F", "nba", 220.5)
        engine = TrendSignalEngine(store, [variant])
        game_state = {
            "home_score": 80, "away_score": 80,
            "period": "Q4", "clock_minutes": 44, "clock_seconds": 30,
        }

        signals = await engine.evaluate_game_state(
            market_id, game_state, store, league="nba",
        )
        assert len(signals) == 1
        assert signals[0].details["is_live"] is True
