"""Tests for the market WebSocket price cache and the user WebSocket fill handling."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock

import pytest

from arb.store import StateStore
from arb.ws_market import MarketPriceCache, MarketWSClient
from arb.ws_user import UserWSClient


# ---------------------------------------------------------------------------
# MarketWSClient._best_price
# ---------------------------------------------------------------------------


class TestBestPrice:
    LEVELS = [{"price": "0.01"}, {"price": "0.5"}, {"price": "0.55"}]

    def test_best_bid_is_highest(self):
        assert MarketWSClient._best_price(self.LEVELS, "bid") == pytest.approx(0.55)

    def test_best_ask_is_lowest(self):
        assert MarketWSClient._best_price(self.LEVELS, "ask") == pytest.approx(0.01)

    def test_empty_levels_return_none(self):
        assert MarketWSClient._best_price([], "bid") is None
        assert MarketWSClient._best_price([], "ask") is None

    def test_malformed_levels_skipped(self):
        levels = [{"price": "abc"}, {"size": "10"}, {"price": "0.40"}]
        assert MarketWSClient._best_price(levels, "bid") == pytest.approx(0.40)

    def test_all_malformed_returns_none(self):
        assert MarketWSClient._best_price([{"price": None}, {}], "bid") is None

    def test_raw_scalar_levels_accepted(self):
        assert MarketWSClient._best_price(["0.3", "0.7"], "bid") == pytest.approx(0.7)


# ---------------------------------------------------------------------------
# MarketPriceCache
# ---------------------------------------------------------------------------


class TestMarketPriceCache:
    def test_get_mid_and_size(self):
        cache = MarketPriceCache()
        assert cache.get_mid("tok-1") is None
        cache.update("tok-1", 0.55, best_bid=0.50, best_ask=0.60)
        assert cache.get_mid("tok-1") == pytest.approx(0.55)
        assert cache.size == 1

    def test_get_mid_if_fresh_returns_value_when_fresh(self):
        cache = MarketPriceCache()
        cache.update("tok-1", 0.55)
        assert cache.get_mid_if_fresh("tok-1", max_age_seconds=30.0) == pytest.approx(0.55)

    def test_get_mid_if_fresh_returns_none_when_stale(self):
        cache = MarketPriceCache()
        cache.update("tok-1", 0.55)
        cache._timestamps["tok-1"] = time.monotonic() - 60.0
        assert cache.get_mid_if_fresh("tok-1", max_age_seconds=30.0) is None

    def test_get_best_bid_fresh_and_stale(self):
        cache = MarketPriceCache()
        cache.update("tok-1", 0.55, best_bid=0.50, best_ask=0.60)
        assert cache.get_best_bid("tok-1") == pytest.approx(0.50)
        cache._timestamps["tok-1"] = time.monotonic() - 60.0
        assert cache.get_best_bid("tok-1") is None

    def test_get_best_ask_fresh_and_stale(self):
        cache = MarketPriceCache()
        cache.update("tok-1", 0.55, best_bid=0.50, best_ask=0.60)
        assert cache.get_best_ask("tok-1") == pytest.approx(0.60)
        cache._timestamps["tok-1"] = time.monotonic() - 60.0
        assert cache.get_best_ask("tok-1") is None

    def test_get_best_bid_missing_token_is_none(self):
        cache = MarketPriceCache()
        assert cache.get_best_bid("missing") is None

    def test_get_book(self):
        cache = MarketPriceCache()
        assert cache.get_book("tok-1") is None
        bids = [{"price": "0.50", "size": "10"}]
        asks = [{"price": "0.60", "size": "10"}]
        cache.update("tok-1", 0.55, bids=bids, asks=asks)
        assert cache.get_book("tok-1") == {"bids": bids, "asks": asks}


# ---------------------------------------------------------------------------
# UserWSClient — fill handling against a real store
# ---------------------------------------------------------------------------


@pytest.fixture
async def store(tmp_path):
    db_path = str(tmp_path / "test.db")
    s = StateStore(db_path)
    await s.initialize()
    market_id = await s.upsert_market(
        "2026-03-14|BOS|LAL",
        league="nba",
        home_team_canonical="BOS",
        away_team_canonical="LAL",
    )
    await s.db.execute(
        """INSERT INTO tokens
           (market_id, polymarket_market_id, condition_id,
            clob_token_id_yes, clob_token_id_no, sports_market_type, line)
           VALUES (?, 'pm-total', 'cond-1', 'tok-yes', 'tok-no', 'total', 220.5)""",
        [market_id],
    )
    await s.db.commit()
    yield s
    await s.close()


@pytest.fixture
def ws_client(store):
    return UserWSClient(
        ws_url="wss://example.com/ws/market",
        store=store,
        api_key="k",
        api_secret="s",
        api_passphrase="p",
    )


async def _get_pos(store, pos_id: int) -> dict:
    cursor = await store.db.execute("SELECT * FROM positions WHERE id = ?", (pos_id,))
    return dict(await cursor.fetchone())


class TestHandleTrade:
    async def test_matches_order_id_inside_maker_orders(self, store, ws_client):
        await store.insert_order(
            token_id=1, signal_id=None, platform="polymarket", side="SELL",
            order_type="GTC", clob_token_id="tok-no", price=0.88, size=10.0,
            status="live", is_dry_run=0, poly_order_id="mk-1",
        )
        ws_client._update_order_from_fill = AsyncMock()

        trade = {
            "type": "trade",
            "side": "SELL",
            "size": "5",
            "price": "0.72",
            "status": "MATCHED",
            "id": "trade-1",
            "taker_order_id": "someone-elses-order",
            "maker_orders": [
                {"order_id": "not-ours"},
                {"order_id": "mk-1", "price": "0.70", "matched_amount": "5"},
            ],
        }
        await ws_client._handle_trade(trade)

        # Matched via maker_orders, using the per-maker price/amount
        ws_client._update_order_from_fill.assert_awaited_once_with(
            "mk-1", 0.70, 5.0, "trade-1",
        )

    async def test_unknown_order_ids_do_nothing(self, store, ws_client):
        ws_client._update_order_from_fill = AsyncMock()
        trade = {
            "type": "trade", "side": "BUY", "size": "5", "price": "0.70",
            "status": "MATCHED", "id": "trade-2",
            "taker_order_id": "nobody", "maker_orders": [{"order_id": "ghost"}],
        }
        await ws_client._handle_trade(trade)
        ws_client._update_order_from_fill.assert_not_awaited()

    async def test_taker_order_id_uses_trade_level_numbers(self, store, ws_client):
        await store.insert_order(
            token_id=1, signal_id=None, platform="polymarket", side="BUY",
            order_type="FAK", clob_token_id="tok-yes", price=0.70, size=10.0,
            status="live", is_dry_run=0, poly_order_id="tk-1",
        )
        ws_client._update_order_from_fill = AsyncMock()
        trade = {
            "type": "trade", "side": "BUY", "size": "10", "price": "0.71",
            "status": "MATCHED", "id": "trade-3",
            "taker_order_id": "tk-1", "maker_orders": [],
        }
        await ws_client._handle_trade(trade)
        ws_client._update_order_from_fill.assert_awaited_once_with(
            "tk-1", 0.71, 10.0, "trade-3",
        )


class TestUpdateOrderFromFill:
    async def test_buy_accumulates_partial_fills_volume_weighted(self, store, ws_client):
        order_id = await store.insert_order(
            token_id=1, signal_id=None, platform="polymarket", side="BUY",
            order_type="GTC", clob_token_id="tok-no", price=0.60, size=10.0,
            status="live", is_dry_run=0, poly_order_id="ord-1",
            size_matched=5.0,  # the 5 held shares were a recorded fill
        )
        pos_id = await store.insert_position(
            order_id=order_id, token_id=1, clob_token_id="tok-no", side="NO",
            entry_price=0.60, shares=5.0, is_dry_run=0,
        )

        # 5 shares @ 0.60 already held + 5 more @ 0.70 → 10 @ 0.65
        await ws_client._update_order_from_fill("ord-1", 0.70, 5.0, "tr-1")

        pos = await _get_pos(store, pos_id)
        assert pos["shares"] == pytest.approx(10.0)
        assert pos["entry_price"] == pytest.approx(0.65)
        order = await store.get_order(order_id)
        assert order["status"] == "matched"  # now fully filled (10/10)

    async def test_buy_partial_fill_keeps_order_live(self, store, ws_client):
        # A partial must NOT mark the order 'matched' — that removes it from
        # fill_tracker's live scan, so a WS drop before the remaining
        # increments would lose those fills forever.
        order_id = await store.insert_order(
            token_id=1, signal_id=None, platform="polymarket", side="BUY",
            order_type="GTC", clob_token_id="tok-no", price=0.60, size=10.0,
            status="live", is_dry_run=0, poly_order_id="ord-p1",
        )
        await store.insert_position(
            order_id=order_id, token_id=1, clob_token_id="tok-no", side="NO",
            entry_price=0.60, shares=0.0, is_dry_run=0,
        )

        await ws_client._update_order_from_fill("ord-p1", 0.60, 4.0, "tr-p1")

        order = await store.get_order(order_id)
        assert order["status"] == "live"
        assert order["size_matched"] == pytest.approx(4.0)

    async def test_buy_fill_capped_at_order_size(self, store, ws_client):
        order_id = await store.insert_order(
            token_id=1, signal_id=None, platform="polymarket", side="BUY",
            order_type="GTC", clob_token_id="tok-no", price=0.60, size=10.0,
            status="live", is_dry_run=0, poly_order_id="ord-2",
        )
        pos_id = await store.insert_position(
            order_id=order_id, token_id=1, clob_token_id="tok-no", side="NO",
            entry_price=0.60, shares=8.0, is_dry_run=0,
        )

        # 8 held + duplicate 8-share event would be 16 — capped at order size 10
        await ws_client._update_order_from_fill("ord-2", 0.60, 8.0, "tr-2")

        pos = await _get_pos(store, pos_id)
        assert pos["shares"] == pytest.approx(10.0)

    async def test_first_fill_sets_entry_price(self, store, ws_client):
        order_id = await store.insert_order(
            token_id=1, signal_id=None, platform="polymarket", side="BUY",
            order_type="GTC", clob_token_id="tok-no", price=0.60, size=10.0,
            status="live", is_dry_run=0, poly_order_id="ord-3",
        )
        pos_id = await store.insert_position(
            order_id=order_id, token_id=1, clob_token_id="tok-no", side="NO",
            entry_price=0.60, shares=0.0, is_dry_run=0,
        )

        await ws_client._update_order_from_fill("ord-3", 0.58, 6.0, "tr-3")

        pos = await _get_pos(store, pos_id)
        assert pos["shares"] == pytest.approx(6.0)
        assert pos["entry_price"] == pytest.approx(0.58)

    async def test_sell_fill_confirms_position_exit(self, store, ws_client):
        # The position being exited (bought earlier)
        buy_order_id = await store.insert_order(
            token_id=1, signal_id=None, platform="polymarket", side="BUY",
            order_type="GTC", clob_token_id="tok-no", price=0.68, size=10.0,
            status="matched", is_dry_run=0, poly_order_id="buy-1",
        )
        pos_id = await store.insert_position(
            order_id=buy_order_id, token_id=1, clob_token_id="tok-no", side="NO",
            entry_price=0.68, shares=10.0, is_dry_run=0,
        )
        await store.mark_position_exiting(pos_id, "sell-9", 0.95, 2.7)
        # The exit SELL order itself
        sell_order_id = await store.insert_order(
            token_id=1, signal_id=None, platform="polymarket", side="SELL",
            order_type="GTC", clob_token_id="tok-no", price=0.95, size=10.0,
            status="live", is_dry_run=0, poly_order_id="sell-9",
        )

        await ws_client._update_order_from_fill("sell-9", 0.95, 10.0, "tr-4")

        pos = await _get_pos(store, pos_id)
        assert pos["status"] == "exited_profit"
        assert pos["exit_price"] == pytest.approx(0.95)
        assert pos["pnl"] == pytest.approx((0.95 - 0.68) * 10.0)
        sell_order = await store.get_order(sell_order_id)
        assert sell_order["status"] == "matched"

    async def test_unknown_order_is_noop(self, store, ws_client):
        await ws_client._update_order_from_fill("ghost", 0.70, 5.0, "tr-5")  # no raise
