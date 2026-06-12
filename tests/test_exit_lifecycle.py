"""Tests for the position exit lifecycle — store helpers, place-and-confirm
exits, sell-fill confirmation, take-profit sells, box completion, and
settlement of positions on ended markets."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from arb.config import SystemConfig
from arb.order_manager import OrderManager
from arb.pipeline import (
    _begin_live_exit,
    _check_price_stoploss,
    _confirm_sell_fill,
    _ensure_take_profit_sell,
    _expire_stale_exits,
    _handle_sell_unfilled,
    _settle_position_on_ended_market,
    _try_complete_box,
)
from arb.store import StateStore


# ---------------------------------------------------------------------------
# Fixtures and helpers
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
    """Two markets; market 1 has a totals token (1) and a moneyline token (2)."""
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
        """INSERT INTO tokens
           (market_id, polymarket_market_id, condition_id, clob_token_id_yes,
            clob_token_id_no, sports_market_type, outcome_yes_canonical)
           VALUES (?, 'pm-ml', 'cond-2', 'tok-ml-yes', 'tok-ml-no', 'moneyline', 'BOS')""",
        [market_id],
    )
    market2_id = await store.upsert_market(
        "2026-03-14|MIA|CHI",
        league="nba",
        home_team_canonical="MIA",
        away_team_canonical="CHI",
    )
    await store.db.execute(
        """INSERT INTO tokens
           (market_id, polymarket_market_id, condition_id,
            clob_token_id_yes, clob_token_id_no, sports_market_type, line)
           VALUES (?, 'pm-total-2', 'cond-3', 'tok2-yes', 'tok2-no', 'total', 215.5)""",
        [market2_id],
    )
    await store.db.execute(
        """INSERT INTO signals
           (token_id, signal_type, severity, is_actionable, acted_on,
            poly_yes_price, poly_no_price, kambi_implied_prob, edge_pct,
            variant, outcome)
           VALUES (1, 'trend_under_score80_remaining10', 'warning', 1, 0,
                   0.32, 0.68, 0.0, 0.0, 'under_score80_remaining10', 'pending')""",
    )
    await store.db.commit()
    return store


async def _insert_position(
    store,
    *,
    token_id=1,
    clob="tok-no",
    side="NO",
    entry=0.68,
    shares=10.0,
    stop=0.0,
    dry=0,
):
    order_id = await store.insert_order(
        token_id=token_id, signal_id=1, platform="polymarket",
        side="BUY", order_type="GTC", clob_token_id=clob,
        price=entry, size=shares,
        status="dry_run" if dry else "matched", is_dry_run=dry,
    )
    pos_id = await store.insert_position(
        order_id=order_id, token_id=token_id, clob_token_id=clob,
        side=side, entry_price=entry, shares=shares,
        is_dry_run=dry, stop_loss_price=stop,
    )
    return await _get_pos(store, pos_id)


async def _get_pos(store, pos_id: int) -> dict:
    cursor = await store.db.execute("SELECT * FROM positions WHERE id = ?", (pos_id,))
    return dict(await cursor.fetchone())


async def _sell_order(
    store, poly_oid, *, size=10.0, price=0.95, clob="tok-no", token_id=1,
):
    """Insert a live SELL order row (fill confirmation needs the real order
    for per-order fill accounting)."""
    order_id = await store.insert_order(
        token_id=token_id, signal_id=None, platform="polymarket",
        side="SELL", order_type="GTC", clob_token_id=clob,
        price=price, size=size, status="live", is_dry_run=0,
        poly_order_id=poly_oid,
    )
    return await store.get_order(order_id)


# ---------------------------------------------------------------------------
# Store helpers — exposure and order lookups
# ---------------------------------------------------------------------------


class TestExposureHelpers:
    async def test_daily_exposure_is_usd_buy_only_excluding_failed(self, seeded_store):
        assert await seeded_store.get_daily_exposure() == 0.0
        await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket", side="BUY",
            order_type="GTC", clob_token_id="tok-no", price=0.68, size=10.0,
            status="live", is_dry_run=0,
        )
        await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket", side="SELL",
            order_type="GTC", clob_token_id="tok-no", price=0.95, size=10.0,
            status="live", is_dry_run=0,
        )
        await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket", side="BUY",
            order_type="GTC", clob_token_id="tok-no", price=0.50, size=40.0,
            status="failed", is_dry_run=0,
        )
        await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket", side="BUY",
            order_type="GTC", clob_token_id="tok-no", price=0.50, size=40.0,
            status="dry_run", is_dry_run=1,
        )
        # Only the live BUY counts: 0.68 * 10 = $6.80
        assert await seeded_store.get_daily_exposure() == pytest.approx(6.8)

    async def test_market_exposure_scoped_to_one_game(self, seeded_store):
        # BUY on market 1 (token 1) and on market 2 (token 3)
        await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket", side="BUY",
            order_type="GTC", clob_token_id="tok-no", price=0.68, size=10.0,
            status="live", is_dry_run=0,
        )
        await seeded_store.insert_order(
            token_id=3, signal_id=None, platform="polymarket", side="BUY",
            order_type="GTC", clob_token_id="tok2-yes", price=0.50, size=20.0,
            status="live", is_dry_run=0,
        )
        assert await seeded_store.get_market_exposure(1) == pytest.approx(6.8)
        assert await seeded_store.get_market_exposure(2) == pytest.approx(10.0)

    async def test_market_exposure_sums_all_tokens_of_a_game(self, seeded_store):
        await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket", side="BUY",
            order_type="GTC", clob_token_id="tok-no", price=0.50, size=10.0,
            status="live", is_dry_run=0,
        )
        await seeded_store.insert_order(
            token_id=2, signal_id=None, platform="polymarket", side="BUY",
            order_type="GTC", clob_token_id="tok-ml-yes", price=0.80, size=10.0,
            status="matched", is_dry_run=0,
        )
        assert await seeded_store.get_market_exposure(1) == pytest.approx(13.0)


class TestOrderLookupHelpers:
    async def test_has_live_buy_order_for_token(self, seeded_store):
        assert not await seeded_store.has_live_buy_order_for_token(1)
        # Failed and dry-run BUYs do not count
        await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket", side="BUY",
            order_type="GTC", clob_token_id="tok-no", price=0.68, size=10.0,
            status="failed", is_dry_run=0,
        )
        await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket", side="BUY",
            order_type="GTC", clob_token_id="tok-no", price=0.68, size=10.0,
            status="dry_run", is_dry_run=1,
        )
        assert not await seeded_store.has_live_buy_order_for_token(1)
        await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket", side="BUY",
            order_type="GTC", clob_token_id="tok-no", price=0.68, size=10.0,
            status="live", is_dry_run=0,
        )
        assert await seeded_store.has_live_buy_order_for_token(1)
        assert not await seeded_store.has_live_buy_order_for_token(2)

    async def test_get_live_sell_order_for_token(self, seeded_store):
        assert await seeded_store.get_live_sell_order_for_token("tok-no") is None
        await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket", side="SELL",
            order_type="GTC", clob_token_id="tok-no", price=0.85, size=10.0,
            status="live", is_dry_run=0, poly_order_id="sell-old",
        )
        await seeded_store.insert_order(
            token_id=1, signal_id=1, platform="polymarket", side="SELL",
            order_type="GTC", clob_token_id="tok-no", price=0.88, size=10.0,
            status="live", is_dry_run=0, poly_order_id="sell-new",
        )
        # Cancelled sells are ignored; latest live row wins
        order = await seeded_store.get_live_sell_order_for_token("tok-no")
        assert order is not None
        assert order["poly_order_id"] == "sell-new"

    async def test_get_signal_id_for_action_exact_match_latest(self, seeded_store):
        # Existing pending signal (id 1) matches exactly
        sid = await seeded_store.get_signal_id_for_action(
            1, "trend_under_score80_remaining10",
        )
        assert sid == 1
        # A newer signal of the same token+type wins
        new_id = await seeded_store.insert_signal(
            token_id=1, signal_type="trend_under_score80_remaining10",
            severity="warning", is_actionable=1, acted_on=0,
        )
        assert await seeded_store.get_signal_id_for_action(
            1, "trend_under_score80_remaining10",
        ) == new_id
        # Type mismatch and token mismatch return None
        assert await seeded_store.get_signal_id_for_action(1, "clinch_over") is None
        assert await seeded_store.get_signal_id_for_action(
            2, "trend_under_score80_remaining10",
        ) is None

    async def test_get_signal_id_for_action_skips_acted_on(self, seeded_store):
        await seeded_store.mark_signal_acted_on(1)
        assert await seeded_store.get_signal_id_for_action(
            1, "trend_under_score80_remaining10",
        ) is None


class TestGameStateHelpers:
    async def test_get_last_state_in_periods(self, seeded_store):
        await seeded_store.insert_game_state(
            market_id=1, period="Q1", home_score=20, away_score=25,
            captured_at="2026-03-14 01:00:00",
        )
        await seeded_store.insert_game_state(
            market_id=1, period="Q2", home_score=55, away_score=50,
            captured_at="2026-03-14 01:30:00",
        )
        await seeded_store.insert_game_state(
            market_id=1, period="Q4", home_score=110, away_score=105,
            captured_at="2026-03-14 02:30:00",
        )
        state = await seeded_store.get_last_state_in_periods(1, ["Q1", "Q2"])
        assert state is not None
        assert state["period"] == "Q2"
        assert state["home_score"] == 55

    async def test_get_last_state_in_periods_empty_inputs(self, seeded_store):
        assert await seeded_store.get_last_state_in_periods(1, []) is None
        assert await seeded_store.get_last_state_in_periods(1, ["Q1"]) is None


# ---------------------------------------------------------------------------
# Store helpers — position exit lifecycle
# ---------------------------------------------------------------------------


class TestPositionLifecycleHelpers:
    async def test_mark_exiting_and_revert_open(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.mark_position_exiting(pos["id"], "sell-1", 0.95, 2.7)

        exiting = await seeded_store.get_exiting_positions()
        assert len(exiting) == 1
        assert exiting[0]["id"] == pos["id"]
        assert exiting[0]["status"] == "exiting"
        assert exiting[0]["exit_order_id"] == "sell-1"
        assert exiting[0]["exit_price"] == pytest.approx(0.95)
        assert exiting[0]["pnl"] == pytest.approx(2.7)

        await seeded_store.revert_position_open(pos["id"])
        assert await seeded_store.get_exiting_positions() == []
        reverted = await _get_pos(seeded_store, pos["id"])
        assert reverted["status"] == "open"
        assert reverted["exit_order_id"] is None
        assert reverted["exit_price"] is None
        assert reverted["pnl"] is None

    async def test_get_position_by_sell_order_matches_all_three_ids(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.set_position_fields(
            pos["id"], exit_order_id="x-1", ladder_order_id="lad-1",
            resting_sell_order_id="tp-1",
        )
        for oid in ("x-1", "lad-1", "tp-1"):
            found = await seeded_store.get_position_by_sell_order(oid)
            assert found is not None and found["id"] == pos["id"]
        assert await seeded_store.get_position_by_sell_order("nope") is None

    async def test_get_live_position_by_clob_token(self, seeded_store):
        assert await seeded_store.get_live_position_by_clob_token("tok-no") is None
        # Dry-run positions never match
        await _insert_position(seeded_store, dry=1)
        assert await seeded_store.get_live_position_by_clob_token("tok-no") is None
        pos = await _insert_position(seeded_store)
        found = await seeded_store.get_live_position_by_clob_token("tok-no")
        assert found is not None and found["id"] == pos["id"]
        # Exiting still counts as live
        await seeded_store.mark_position_exiting(pos["id"], "s", 0.9, 1.0)
        assert (await seeded_store.get_live_position_by_clob_token("tok-no")) is not None
        # Exited does not
        await seeded_store.update_position_exit(pos["id"], 0.9, 1.0, "exited_profit")
        assert await seeded_store.get_live_position_by_clob_token("tok-no") is None

    async def test_set_position_fields(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.set_position_fields(
            pos["id"], bust_started_at="2026-03-14 02:00:00", box_order_id="box-1",
        )
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["bust_started_at"] == "2026-03-14 02:00:00"
        assert updated["box_order_id"] == "box-1"
        # No-op with no fields
        await seeded_store.set_position_fields(pos["id"])


# ---------------------------------------------------------------------------
# _begin_live_exit
# ---------------------------------------------------------------------------


class TestBeginLiveExit:
    async def test_success_marks_position_exiting(self, seeded_store):
        pos = await _insert_position(seeded_store)
        manager = AsyncMock(spec=OrderManager)
        manager.create_sell_order = AsyncMock(
            return_value={"status": "submitted", "poly_order_id": "sell-7"},
        )

        ok = await _begin_live_exit(pos, seeded_store, manager, 0.95, "test")

        assert ok is True
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exiting"
        assert updated["exit_order_id"] == "sell-7"
        assert updated["exit_price"] == pytest.approx(0.95)
        assert updated["pnl"] == pytest.approx((0.95 - 0.68) * 10.0)

    async def test_value_error_marks_exiting_awaiting_confirmation(self, seeded_store):
        # Zero balance — shares left our control (e.g. a resting sell filled
        # before our cancel). Must NOT fabricate an exit at an untraded
        # price: position becomes 'exiting' for fill-tracker reconciliation.
        pos = await _insert_position(seeded_store)
        manager = AsyncMock(spec=OrderManager)
        manager.create_sell_order = AsyncMock(side_effect=ValueError("no balance"))

        ok = await _begin_live_exit(pos, seeded_store, manager, 0.95, "test")

        assert ok is True
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exiting"
        assert updated["exit_price"] == pytest.approx(0.95)  # estimate only
        assert updated["pnl"] == pytest.approx((0.95 - 0.68) * 10.0)

    async def test_value_error_links_uncancellable_prior_sell(self, seeded_store):
        # A resting take-profit sell whose cancel FAILS may have filled —
        # the exiting position must link to it so the fill confirms at the
        # real traded price.
        pos = await _insert_position(seeded_store)
        await seeded_store.set_position_fields(
            pos["id"], resting_sell_order_id="prior-sell",
        )
        pos = await _get_pos(seeded_store, pos["id"])
        manager = AsyncMock(spec=OrderManager)
        manager.cancel_order = AsyncMock(return_value=False)  # already matched
        manager.create_sell_order = AsyncMock(side_effect=ValueError("no balance"))

        await _begin_live_exit(pos, seeded_store, manager, 0.30, "test")

        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exiting"
        assert updated["exit_order_id"] == "prior-sell"

    async def test_cancels_competing_sells_before_exit(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.set_position_fields(
            pos["id"], resting_sell_order_id="tp-1", ladder_order_id="lad-1",
        )
        pos = await _get_pos(seeded_store, pos["id"])
        manager = AsyncMock(spec=OrderManager)
        manager.cancel_order = AsyncMock(return_value=True)
        manager.create_sell_order = AsyncMock(
            return_value={"poly_order_id": "exit-1"}
        )

        await _begin_live_exit(pos, seeded_store, manager, 0.95, "test")

        cancelled = {c.args[0] for c in manager.cancel_order.call_args_list}
        assert cancelled == {"tp-1", "lad-1"}
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exiting"
        assert updated["resting_sell_order_id"] is None
        assert updated["ladder_order_id"] is None

    async def test_runtime_error_keeps_position_open(self, seeded_store):
        pos = await _insert_position(seeded_store)
        manager = AsyncMock(spec=OrderManager)
        manager.create_sell_order = AsyncMock(side_effect=RuntimeError("api down"))

        ok = await _begin_live_exit(pos, seeded_store, manager, 0.95, "test")

        assert ok is False
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "open"
        assert updated["exit_order_id"] is None


# ---------------------------------------------------------------------------
# _expire_stale_exits
# ---------------------------------------------------------------------------


class TestExpireStaleExits:
    async def test_stale_exit_cancelled_and_reopened(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.mark_position_exiting(pos["id"], "sell-1", 0.95, 2.7)
        # Backdate updated_at well past EXIT_ORDER_TIMEOUT_SEC (180s)
        await seeded_store.db.execute(
            "UPDATE positions SET updated_at = datetime('now', '-10 minutes') "
            "WHERE id = ?",
            (pos["id"],),
        )
        await seeded_store.db.commit()

        manager = AsyncMock(spec=OrderManager)
        await _expire_stale_exits(seeded_store, manager)

        manager.cancel_order.assert_awaited_once_with("sell-1")
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "open"
        assert updated["exit_order_id"] is None

    async def test_fresh_exit_left_alone(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.mark_position_exiting(pos["id"], "sell-1", 0.95, 2.7)

        manager = AsyncMock(spec=OrderManager)
        await _expire_stale_exits(seeded_store, manager)

        manager.cancel_order.assert_not_awaited()
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exiting"

    async def test_dry_run_exit_reopened_without_cancel(self, seeded_store):
        pos = await _insert_position(seeded_store, dry=1)
        await seeded_store.mark_position_exiting(pos["id"], "sell-1", 0.95, 2.7)
        await seeded_store.db.execute(
            "UPDATE positions SET updated_at = datetime('now', '-10 minutes') "
            "WHERE id = ?",
            (pos["id"],),
        )
        await seeded_store.db.commit()

        manager = AsyncMock(spec=OrderManager)
        await _expire_stale_exits(seeded_store, manager)

        manager.cancel_order.assert_not_awaited()
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "open"


# ---------------------------------------------------------------------------
# _confirm_sell_fill / _handle_sell_unfilled
# ---------------------------------------------------------------------------


class TestConfirmSellFill:
    async def test_matches_by_exit_order_id_and_books_profit(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.mark_position_exiting(pos["id"], "x-1", 0.95, 2.7)
        order = await _sell_order(seeded_store, "x-1")

        await _confirm_sell_fill(seeded_store, order, "x-1", 0.95, 10.0)

        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exited_profit"
        assert updated["exit_price"] == pytest.approx(0.95)
        assert updated["pnl"] == pytest.approx((0.95 - 0.68) * 10.0)
        assert updated["exit_order_id"] == "x-1"

    async def test_loss_fill_books_stoploss(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.mark_position_exiting(pos["id"], "x-2", 0.30, -3.8)
        order = await _sell_order(seeded_store, "x-2", price=0.30)

        await _confirm_sell_fill(seeded_store, order, "x-2", 0.30, 10.0)

        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exited_stoploss"
        assert updated["pnl"] == pytest.approx((0.30 - 0.68) * 10.0)

    async def test_falls_back_to_clob_token_lookup(self, seeded_store):
        pos = await _insert_position(seeded_store)  # open, no exit_order_id
        order = await _sell_order(seeded_store, "unknown-oid", price=0.90)

        await _confirm_sell_fill(
            seeded_store, order, "unknown-oid", 0.90, 10.0,
        )

        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exited_profit"

    async def test_partial_fill_reduces_shares_and_banks_realized(self, seeded_store):
        # 4 of 10 shares sold: the remaining 6 MUST stay tracked (closing
        # the row would leave them with no stop-loss or settlement), and
        # the realized chunk MUST be banked, not just logged.
        pos = await _insert_position(seeded_store)
        await seeded_store.mark_position_exiting(pos["id"], "x-3", 0.95, 2.7)
        order = await _sell_order(seeded_store, "x-3")

        await _confirm_sell_fill(
            seeded_store, order, "x-3", 0.95, 4.0, cumulative=True,
        )

        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exiting"  # still awaiting the rest
        assert updated["shares"] == pytest.approx(6.0)
        assert updated["entry_price"] == pytest.approx(0.68)
        assert updated["realized_pnl"] == pytest.approx((0.95 - 0.68) * 4.0)

    async def test_partial_then_final_fill_books_total_pnl(self, seeded_store):
        # Final pnl must include the partial tranche, not just the last one.
        pos = await _insert_position(seeded_store)
        await seeded_store.mark_position_exiting(pos["id"], "x-6", 0.95, 2.7)
        order = await _sell_order(seeded_store, "x-6")

        await _confirm_sell_fill(
            seeded_store, order, "x-6", 0.95, 4.0, cumulative=True,
        )
        await _confirm_sell_fill(
            seeded_store, order, "x-6", 0.95, 10.0, cumulative=True,
        )

        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exited_profit"
        assert updated["pnl"] == pytest.approx((0.95 - 0.68) * 10.0)

    async def test_duplicate_delivery_is_noop(self, seeded_store):
        # The user WS re-emits the same trade on MATCHED → MINED → CONFIRMED,
        # and the REST fill tracker re-confirms WS-applied fills. A repeated
        # report must not double-shrink the position or double-book PnL.
        pos = await _insert_position(seeded_store)
        await seeded_store.mark_position_exiting(pos["id"], "x-7", 0.95, 2.7)
        order = await _sell_order(seeded_store, "x-7")

        await _confirm_sell_fill(
            seeded_store, order, "x-7", 0.95, 4.0, cumulative=True,
        )
        # Same cumulative total delivered again (e.g. WS then REST)
        await _confirm_sell_fill(
            seeded_store, order, "x-7", 0.95, 4.0, cumulative=True,
        )

        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exiting"
        assert updated["shares"] == pytest.approx(6.0)
        assert updated["realized_pnl"] == pytest.approx((0.95 - 0.68) * 4.0)

    async def test_incremental_deliveries_accumulate(self, seeded_store):
        # Trade events are incremental: 4 then 6 shares = full exit.
        pos = await _insert_position(seeded_store)
        await seeded_store.mark_position_exiting(pos["id"], "x-8", 0.95, 2.7)
        order = await _sell_order(seeded_store, "x-8")

        await _confirm_sell_fill(
            seeded_store, order, "x-8", 0.95, 4.0, cumulative=False,
        )
        await _confirm_sell_fill(
            seeded_store, order, "x-8", 0.95, 6.0, cumulative=False,
        )

        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exited_profit"
        assert updated["pnl"] == pytest.approx((0.95 - 0.68) * 10.0)

    async def test_full_cumulative_fill_books_exit(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.mark_position_exiting(pos["id"], "x-5", 0.95, 2.7)
        order = await _sell_order(seeded_store, "x-5")

        await _confirm_sell_fill(
            seeded_store, order, "x-5", 0.95, 10.0, cumulative=True,
        )

        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exited_profit"
        assert updated["pnl"] == pytest.approx((0.95 - 0.68) * 10.0)

    async def test_already_exited_position_untouched(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.set_position_fields(pos["id"], exit_order_id="x-4")
        await seeded_store.update_position_exit(
            pos["id"], 0.95, 2.7, "exited_profit", "x-4",
        )
        order = await _sell_order(seeded_store, "x-4")

        await _confirm_sell_fill(seeded_store, order, "x-4", 0.10, 10.0)

        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["exit_price"] == pytest.approx(0.95)  # unchanged


class TestHandleSellUnfilled:
    async def test_exiting_position_reverts_to_open(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.mark_position_exiting(pos["id"], "x-1", 0.95, 2.7)

        await _handle_sell_unfilled(seeded_store, "x-1")

        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "open"
        assert updated["exit_order_id"] is None

    async def test_ladder_order_id_cleared(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.set_position_fields(pos["id"], ladder_order_id="lad-1")

        await _handle_sell_unfilled(seeded_store, "lad-1")

        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["ladder_order_id"] is None
        assert updated["status"] == "open"

    async def test_resting_sell_order_id_cleared(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.set_position_fields(pos["id"], resting_sell_order_id="tp-1")

        await _handle_sell_unfilled(seeded_store, "tp-1")

        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["resting_sell_order_id"] is None

    async def test_unknown_order_id_is_noop(self, seeded_store):
        await _handle_sell_unfilled(seeded_store, "missing")  # no raise


# ---------------------------------------------------------------------------
# _check_price_stoploss
# ---------------------------------------------------------------------------


class TestPriceStoploss:
    async def test_dry_run_moneyline_books_stoploss(self, seeded_store):
        pos = await _insert_position(
            seeded_store, token_id=2, clob="tok-ml-yes", side="YES",
            entry=0.80, stop=0.74, dry=1,
        )
        token = await seeded_store.get_token(2)

        hit = await _check_price_stoploss(pos, token, seeded_store, None, 0.70)

        assert hit is True
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exited_stoploss"
        assert updated["exit_price"] == pytest.approx(0.70)
        assert updated["pnl"] == pytest.approx((0.70 - 0.80) * 10.0)

    async def test_live_moneyline_begins_live_exit(self, seeded_store):
        pos = await _insert_position(
            seeded_store, token_id=2, clob="tok-ml-yes", side="YES",
            entry=0.80, stop=0.74, dry=0,
        )
        token = await seeded_store.get_token(2)
        manager = AsyncMock(spec=OrderManager)
        manager.create_sell_order = AsyncMock(
            return_value={"status": "submitted", "poly_order_id": "sl-1"},
        )

        hit = await _check_price_stoploss(pos, token, seeded_store, manager, 0.70)

        assert hit is True
        manager.create_sell_order.assert_awaited_once()
        assert manager.create_sell_order.call_args.kwargs["price"] == pytest.approx(0.69)
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exiting"
        assert updated["exit_order_id"] == "sl-1"

    async def test_non_moneyline_returns_false(self, seeded_store):
        pos = await _insert_position(seeded_store, stop=0.74)
        token = await seeded_store.get_token(1)  # total token

        assert await _check_price_stoploss(pos, token, seeded_store, None, 0.70) is False
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "open"

    async def test_mid_above_stop_returns_false(self, seeded_store):
        pos = await _insert_position(
            seeded_store, token_id=2, clob="tok-ml-yes", side="YES",
            entry=0.80, stop=0.74, dry=1,
        )
        token = await seeded_store.get_token(2)
        assert await _check_price_stoploss(pos, token, seeded_store, None, 0.78) is False

    async def test_no_stop_configured_returns_false(self, seeded_store):
        pos = await _insert_position(
            seeded_store, token_id=2, clob="tok-ml-yes", side="YES",
            entry=0.80, stop=0.0, dry=1,
        )
        token = await seeded_store.get_token(2)
        assert await _check_price_stoploss(pos, token, seeded_store, None, 0.10) is False


# ---------------------------------------------------------------------------
# _try_complete_box
# ---------------------------------------------------------------------------


class TestTryCompleteBox:
    async def test_locks_box_when_opposite_is_cheap(self, seeded_store):
        # YES totals position at 0.68; mid 0.90 → opposite asks at 0.08
        pos = await _insert_position(
            seeded_store, clob="tok-yes", side="YES", entry=0.68,
        )
        token = await seeded_store.get_token(1)
        config = SystemConfig()
        manager = AsyncMock(spec=OrderManager)
        manager.execute = AsyncMock(return_value={
            "status": "submitted", "poly_order_id": "box-1", "order_id": 99,
        })
        poly_client = AsyncMock()
        poly_client.get_order_books = AsyncMock(return_value=[
            {"token_id": "tok-no", "asks": [{"price": "0.08", "size": "1000"}]},
        ])

        done = await _try_complete_box(
            pos, token, seeded_store, manager, poly_client, config, 0.90,
        )

        assert done is True
        manager.execute.assert_awaited_once()
        req = manager.execute.call_args[0][0]
        assert req.clob_token_id == "tok-no"  # the OPPOSITE token
        assert req.side == "BUY"
        assert req.order_type == "FAK"
        assert req.is_live is True
        assert req.size == pytest.approx(10.0)
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["box_order_id"] == "box-1"

    async def test_mid_below_threshold_no_action(self, seeded_store):
        pos = await _insert_position(
            seeded_store, clob="tok-yes", side="YES", entry=0.68,
        )
        token = await seeded_store.get_token(1)
        manager = AsyncMock(spec=OrderManager)
        poly_client = AsyncMock()

        # mid 0.80 < entry + 0.15 = 0.83 → too early to lock
        done = await _try_complete_box(
            pos, token, seeded_store, manager, poly_client, SystemConfig(), 0.80,
        )

        assert done is False
        manager.execute.assert_not_awaited()
        poly_client.get_order_books.assert_not_awaited()

    async def test_insufficient_opposite_liquidity_returns_false(self, seeded_store):
        pos = await _insert_position(
            seeded_store, clob="tok-yes", side="YES", entry=0.68,
        )
        token = await seeded_store.get_token(1)
        manager = AsyncMock(spec=OrderManager)
        poly_client = AsyncMock()
        poly_client.get_order_books = AsyncMock(return_value=[
            {"token_id": "tok-no", "asks": [{"price": "0.08", "size": "2"}]},
        ])

        done = await _try_complete_box(
            pos, token, seeded_store, manager, poly_client, SystemConfig(), 0.90,
        )

        assert done is False
        manager.execute.assert_not_awaited()

    async def test_disabled_or_already_boxed_returns_false(self, seeded_store):
        pos = await _insert_position(
            seeded_store, clob="tok-yes", side="YES", entry=0.68,
        )
        token = await seeded_store.get_token(1)
        manager = AsyncMock(spec=OrderManager)
        poly_client = AsyncMock()

        config_off = SystemConfig(box_completion=False)
        assert await _try_complete_box(
            pos, token, seeded_store, manager, poly_client, config_off, 0.90,
        ) is False

        pos["box_order_id"] = "box-existing"
        assert await _try_complete_box(
            pos, token, seeded_store, manager, poly_client, SystemConfig(), 0.90,
        ) is False

    async def test_non_totals_token_returns_false(self, seeded_store):
        pos = await _insert_position(
            seeded_store, token_id=2, clob="tok-ml-yes", side="YES", entry=0.68,
        )
        token = await seeded_store.get_token(2)  # moneyline
        manager = AsyncMock(spec=OrderManager)
        assert await _try_complete_box(
            pos, token, seeded_store, manager, AsyncMock(), SystemConfig(), 0.90,
        ) is False


# ---------------------------------------------------------------------------
# _ensure_take_profit_sell
# ---------------------------------------------------------------------------


class TestEnsureTakeProfitSell:
    async def _run(self, store, pos, token):
        manager = AsyncMock(spec=OrderManager)
        manager.create_sell_order = AsyncMock(
            return_value={"status": "submitted", "poly_order_id": "tp-1"},
        )
        await _ensure_take_profit_sell(pos, token, store, manager)
        return manager

    async def test_moneyline_target_097(self, seeded_store):
        pos = await _insert_position(
            seeded_store, token_id=2, clob="tok-ml-yes", side="YES", entry=0.80,
        )
        token = await seeded_store.get_token(2)
        manager = await self._run(seeded_store, pos, token)

        manager.create_sell_order.assert_awaited_once()
        assert manager.create_sell_order.call_args.kwargs["price"] == pytest.approx(0.97)
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["resting_sell_order_id"] == "tp-1"

    async def test_under_target_088(self, seeded_store):
        pos = await _insert_position(seeded_store, side="NO", entry=0.68)
        token = await seeded_store.get_token(1)
        manager = await self._run(seeded_store, pos, token)
        assert manager.create_sell_order.call_args.kwargs["price"] == pytest.approx(0.88)

    async def test_over_target_095(self, seeded_store):
        pos = await _insert_position(
            seeded_store, clob="tok-yes", side="YES", entry=0.68,
        )
        token = await seeded_store.get_token(1)
        manager = await self._run(seeded_store, pos, token)
        assert manager.create_sell_order.call_args.kwargs["price"] == pytest.approx(0.95)

    async def test_never_below_entry_plus_margin(self, seeded_store):
        # Under entered at 0.85 → 0.88 target would be only +0.03; floor to 0.95
        pos = await _insert_position(seeded_store, side="NO", entry=0.85)
        token = await seeded_store.get_token(1)
        manager = await self._run(seeded_store, pos, token)
        assert manager.create_sell_order.call_args.kwargs["price"] == pytest.approx(0.95)

    async def test_target_capped_at_099(self, seeded_store):
        pos = await _insert_position(seeded_store, side="NO", entry=0.92)
        token = await seeded_store.get_token(1)
        manager = await self._run(seeded_store, pos, token)
        assert manager.create_sell_order.call_args.kwargs["price"] == pytest.approx(0.99)

    async def test_existing_resting_sell_is_noop(self, seeded_store):
        pos = await _insert_position(seeded_store, side="NO", entry=0.68)
        pos["resting_sell_order_id"] = "tp-existing"
        token = await seeded_store.get_token(1)
        manager = AsyncMock(spec=OrderManager)
        await _ensure_take_profit_sell(pos, token, seeded_store, manager)
        manager.create_sell_order.assert_not_awaited()

    async def test_ladder_in_progress_is_noop(self, seeded_store):
        pos = await _insert_position(seeded_store, side="NO", entry=0.68)
        pos["ladder_order_id"] = "lad-1"
        token = await seeded_store.get_token(1)
        manager = AsyncMock(spec=OrderManager)
        await _ensure_take_profit_sell(pos, token, seeded_store, manager)
        manager.create_sell_order.assert_not_awaited()

    async def test_value_error_no_balance_retries_later(self, seeded_store):
        pos = await _insert_position(seeded_store, side="NO", entry=0.68)
        token = await seeded_store.get_token(1)
        manager = AsyncMock(spec=OrderManager)
        manager.create_sell_order = AsyncMock(side_effect=ValueError("no balance"))
        await _ensure_take_profit_sell(pos, token, seeded_store, manager)
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["resting_sell_order_id"] is None


# ---------------------------------------------------------------------------
# _settle_position_on_ended_market
# ---------------------------------------------------------------------------


def _final_state_fields(home: int, away: int, **overrides) -> dict:
    from datetime import datetime, timedelta, timezone

    captured = (datetime.now(timezone.utc) - timedelta(minutes=20)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    fields = dict(
        home_score=home,
        away_score=away,
        period="Q4",
        game_clock_minutes=48,
        game_clock_seconds=0,
        clock_running=0,
        captured_at=captured,
    )
    fields.update(overrides)
    return fields


class TestSettlePositionOnEndedMarket:
    async def test_totals_no_win_below_line(self, seeded_store):
        pos = await _insert_position(seeded_store)  # NO @ 0.68, line 220.5
        await seeded_store.update_market_status(1, "ended")
        await seeded_store.insert_game_state(
            market_id=1, **_final_state_fields(108, 107),  # 215 < 220.5
        )
        token = await seeded_store.get_token(1)
        market = await seeded_store.get_market(1)

        settled = await _settle_position_on_ended_market(
            pos, token, market, seeded_store,
        )

        assert settled is True
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exited_profit"
        assert updated["exit_price"] == pytest.approx(1.0)
        assert updated["pnl"] == pytest.approx((1.0 - 0.68) * 10.0)

    async def test_totals_no_loss_above_line_has_negative_pnl(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.update_market_status(1, "ended")
        await seeded_store.insert_game_state(
            market_id=1, **_final_state_fields(115, 110),  # 225 > 220.5
        )
        token = await seeded_store.get_token(1)
        market = await seeded_store.get_market(1)

        settled = await _settle_position_on_ended_market(
            pos, token, market, seeded_store,
        )

        assert settled is True
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "exited_stoploss"
        assert updated["exit_price"] == pytest.approx(0.0)
        assert updated["pnl"] == pytest.approx(-0.68 * 10.0)
        assert updated["pnl"] < 0

    async def test_total_h1_graded_against_first_half_state(self, seeded_store):
        # Add an H1 token: line 110.5
        await seeded_store.db.execute(
            """INSERT INTO tokens
               (market_id, polymarket_market_id, condition_id,
                clob_token_id_yes, clob_token_id_no, sports_market_type, line)
               VALUES (1, 'pm-h1', 'cond-h1', 'tok-h1-yes', 'tok-h1-no',
                       'total_h1', 110.5)""",
        )
        await seeded_store.db.commit()
        h1_token = await seeded_store.get_token(4)
        pos = await _insert_position(
            seeded_store, token_id=h1_token["id"], clob="tok-h1-no", side="NO",
        )
        await seeded_store.update_market_status(1, "ended")
        # H1 ended at 105 combined (under 110.5) ...
        from datetime import datetime, timedelta, timezone
        h1_captured = (
            datetime.now(timezone.utc) - timedelta(minutes=40)
        ).strftime("%Y-%m-%d %H:%M:%S")
        await seeded_store.insert_game_state(
            market_id=1, **_final_state_fields(
                55, 50, period="Q2", game_clock_minutes=24,
                captured_at=h1_captured,
            ),
        )
        # ... but the FULL game finished at 225 (over the H1 line)
        await seeded_store.insert_game_state(
            market_id=1, **_final_state_fields(115, 110),
        )
        market = await seeded_store.get_market(1)

        settled = await _settle_position_on_ended_market(
            pos, h1_token, market, seeded_store,
        )

        assert settled is True
        updated = await _get_pos(seeded_store, pos["id"])
        # The H1 under WON — graded on the Q2 state, not the full-game final
        assert updated["status"] == "exited_profit"
        assert updated["pnl"] == pytest.approx((1.0 - 0.68) * 10.0)

    async def test_no_trustworthy_final_waits_without_exiting(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.update_market_status(1, "ended")
        # Last state is a RECENT mid-game snapshot — not trustworthy
        await seeded_store.insert_game_state(
            market_id=1, period="Q3", home_score=80, away_score=75,
            game_clock_minutes=30, game_clock_seconds=0, clock_running=1,
        )
        token = await seeded_store.get_token(1)
        market = await seeded_store.get_market(1)

        settled = await _settle_position_on_ended_market(
            pos, token, market, seeded_store,
        )

        assert settled is True  # skip further checks this cycle
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "open"  # NOT exited

    async def test_unsettled_after_grace_period(self, seeded_store):
        pos = await _insert_position(seeded_store)
        await seeded_store.update_market_status(1, "ended")
        await seeded_store.insert_game_state(
            market_id=1, period="Q3", home_score=80, away_score=75,
            game_clock_minutes=30, game_clock_seconds=0, clock_running=1,
        )
        # Market ended more than 12h ago with no trustworthy final
        await seeded_store.db.execute(
            "UPDATE markets SET updated_at = datetime('now', '-13 hours') WHERE id = 1"
        )
        await seeded_store.db.commit()
        token = await seeded_store.get_token(1)
        market = await seeded_store.get_market(1)

        settled = await _settle_position_on_ended_market(
            pos, token, market, seeded_store,
        )

        assert settled is True
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "unsettled"

    async def test_tied_basketball_final_is_never_graded(self, seeded_store):
        # Basketball games cannot end tied: a tied OT state means the feed
        # missed the deciding scoring. The position must NOT be graded
        # against it (it waits, then flags unsettled after the grace).
        pos = await _insert_position(
            seeded_store, token_id=2, clob="tok-ml-no", side="NO", entry=0.40,
        )
        await seeded_store.update_market_status(1, "ended")
        await seeded_store.insert_game_state(
            market_id=1, **_final_state_fields(
                110, 110, period="OT", game_clock_minutes=53,
            ),
        )
        token = await seeded_store.get_token(2)
        market = await seeded_store.get_market(1)

        settled = await _settle_position_on_ended_market(
            pos, token, market, seeded_store,
        )

        assert settled is True  # handled this cycle (waiting on reconciliation)
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "open"  # NOT graded against the tied state

    async def test_unknown_market_type_flags_unsettled(self, seeded_store):
        await seeded_store.db.execute(
            """INSERT INTO tokens
               (market_id, polymarket_market_id, condition_id,
                clob_token_id_yes, clob_token_id_no, sports_market_type)
               VALUES (1, 'pm-spread', 'cond-sp', 'tok-sp-yes', 'tok-sp-no',
                       'spread')""",
        )
        await seeded_store.db.commit()
        sp_token_id = 4
        pos = await _insert_position(
            seeded_store, token_id=sp_token_id, clob="tok-sp-yes", side="YES",
        )
        await seeded_store.update_market_status(1, "ended")
        await seeded_store.insert_game_state(
            market_id=1, **_final_state_fields(115, 110),
        )
        token = await seeded_store.get_token(sp_token_id)
        market = await seeded_store.get_market(1)

        settled = await _settle_position_on_ended_market(
            pos, token, market, seeded_store,
        )

        assert settled is True
        updated = await _get_pos(seeded_store, pos["id"])
        assert updated["status"] == "unsettled"
