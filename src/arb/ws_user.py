"""Polymarket User WebSocket — real-time order fill tracking and pricing analysis.

Subscribes to the authenticated ``user`` channel to receive instant
notifications when our GTC orders fill. Also tracks fill prices vs
our limit prices to compute fill rate and pricing efficiency.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections import deque

import websockets
from websockets.exceptions import ConnectionClosed, WebSocketException

from arb.store import StateStore

logger = logging.getLogger(__name__)

# Reconnection parameters
_INITIAL_BACKOFF = 1.0
_MAX_BACKOFF = 60.0
_BACKOFF_FACTOR = 2.0

# Ping interval (Polymarket requires keep-alive every 50s)
_PING_INTERVAL = 45.0


class UserWSClient:
    """Streams order fill notifications from the Polymarket CLOB user channel.

    Requires Level 2 authentication (API key/secret/passphrase).
    Subscribes to all condition IDs for our active markets.

    On each fill event:
    1. Update the order status in DB (live → matched).
    2. Update the position with actual fill price/size.
    3. Log fill details for pricing analysis.
    4. Record fill metrics (limit_price vs fill_price, time-to-fill).
    """

    def __init__(
        self,
        ws_url: str,
        store: StateStore,
        api_key: str,
        api_secret: str,
        api_passphrase: str,
    ) -> None:
        self.ws_url = ws_url.replace("/ws/market", "/ws/user")
        if not self.ws_url.endswith("/ws/user"):
            self.ws_url = self.ws_url.rstrip("/") + "/ws/user"
        self.store = store
        self.api_key = api_key
        self.api_secret = api_secret
        self.api_passphrase = api_passphrase
        self._condition_ids: set[str] = set()
        # Trade-event dedup: the user channel re-emits the same trade on
        # every status transition (MATCHED → MINED → CONFIRMED, RETRYING,
        # FAILED). Bounded FIFO of processed trade ids.
        self._seen_trade_ids: set[str] = set()
        self._seen_trade_order: deque[str] = deque(maxlen=5000)

    async def refresh_subscriptions(self) -> list[str]:
        """Gather all condition_ids from active markets for subscription."""
        markets = await self.store.get_all_active_markets()
        cond_ids: set[str] = set()
        for market in markets:
            tokens = await self.store.get_tokens_for_market(market["id"])
            for token in tokens:
                cid = token.get("condition_id")
                if cid:
                    cond_ids.add(cid)
        self._condition_ids = cond_ids
        return list(cond_ids)

    async def run(self) -> None:
        """Connect, authenticate, subscribe, and stream fill events."""
        backoff = _INITIAL_BACKOFF

        while True:
            try:
                condition_ids = await self.refresh_subscriptions()
                if not condition_ids:
                    logger.debug("User WS: no active markets, sleeping 60s")
                    await asyncio.sleep(60)
                    continue

                async with websockets.connect(self.ws_url) as ws:
                    logger.info(
                        "User WS connected to %s (%d markets)",
                        self.ws_url, len(condition_ids),
                    )
                    backoff = _INITIAL_BACKOFF

                    # Send authenticated subscription
                    sub_msg = json.dumps({
                        "auth": {
                            "apiKey": self.api_key,
                            "secret": self.api_secret,
                            "passphrase": self.api_passphrase,
                        },
                        "type": "user",
                        "markets": condition_ids,
                    })
                    await ws.send(sub_msg)
                    logger.debug("User WS subscribed to %d condition IDs", len(condition_ids))

                    # Keep-alive + message loop
                    ping_task = asyncio.create_task(self._ping_loop(ws))
                    refresh_task = asyncio.create_task(self._refresh_loop(ws))
                    try:
                        async for raw_msg in ws:
                            if raw_msg == "PONG":
                                continue
                            await self._handle_message(raw_msg)
                    finally:
                        ping_task.cancel()
                        refresh_task.cancel()

            except (ConnectionClosed, WebSocketException) as exc:
                logger.warning("User WS disconnected: %s — reconnecting in %.1fs", exc, backoff)
            except Exception as exc:
                logger.error("User WS error: %s — reconnecting in %.1fs", exc, backoff)

            await asyncio.sleep(backoff)
            backoff = min(backoff * _BACKOFF_FACTOR, _MAX_BACKOFF)

    async def _ping_loop(self, ws: websockets.WebSocketClientProtocol) -> None:
        """Send PING every 45s to keep connection alive."""
        try:
            while True:
                await asyncio.sleep(_PING_INTERVAL)
                await ws.send("PING")
        except asyncio.CancelledError:
            pass

    async def _refresh_loop(self, ws: websockets.WebSocketClientProtocol) -> None:
        """Force a reconnect when newly discovered markets appear.

        Re-sending a subscribe payload on a live Polymarket socket does not
        reliably extend the subscribed set (same behaviour as the market
        channel) — fills on newly discovered markets would silently produce
        no WS events, leaving only the slower REST fill tracker. A clean
        reconnect re-subscribes with the full, current condition-id list.
        """
        try:
            while True:
                await asyncio.sleep(120)
                subscribed = set(self._condition_ids)
                new_ids = set(await self.refresh_subscriptions())
                missing = new_ids - subscribed
                if missing:
                    logger.info(
                        "User WS: %d new markets discovered — reconnecting "
                        "to extend subscription",
                        len(missing),
                    )
                    await ws.close()
                    return
        except asyncio.CancelledError:
            pass

    async def _handle_message(self, raw: str | bytes) -> None:
        """Process a user channel message — could be order update or trade."""
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return

        # User channel can send individual events or arrays
        events = data if isinstance(data, list) else [data]

        for event in events:
            event_type = event.get("type", "")

            if event_type == "trade":
                await self._handle_trade(event)
            elif event_type == "order":
                await self._handle_order_update(event)
            else:
                # Log unknown event types for debugging
                logger.debug("User WS unknown event type: %s", event_type)

    async def _handle_trade(self, trade: dict) -> None:
        """Process a trade (fill) event from the user channel."""
        side = trade.get("side", "")
        size = trade.get("size", "0")
        price = trade.get("price", "0")
        status = (trade.get("status", "") or "").upper()
        trade_id = trade.get("id", "")
        taker_order_id = trade.get("taker_order_id", "")
        maker_order_id = trade.get("maker_order_id", "")

        # The channel re-emits this trade on every status transition.
        # Process only the first delivery: a RETRYING/FAILED trade is not a
        # fill, and MINED/CONFIRMED are re-announcements of a MATCHED fill
        # we already applied. Counting each delivery walked positions to
        # false full exits with a wrong PnL at every step.
        if status in ("RETRYING", "FAILED"):
            logger.warning(
                "WS trade %s status=%s — not a fill, ignoring",
                trade_id[:20] if trade_id else "?", status,
            )
            return
        if trade_id:
            if trade_id in self._seen_trade_ids:
                return
            if len(self._seen_trade_order) == self._seen_trade_order.maxlen:
                self._seen_trade_ids.discard(self._seen_trade_order[0])
            self._seen_trade_order.append(trade_id)
            self._seen_trade_ids.add(trade_id)
        elif status not in ("MATCHED",):
            # No trade id to dedup on — only the first-delivery status is safe
            return

        fill_price = float(price)
        fill_size = float(size)

        logger.warning(
            "WS FILL | %s | %.1f shares @ $%.3f | %s | trade=%s",
            side, fill_size, fill_price, status, trade_id[:20] if trade_id else "?",
        )

        # Match to our order by poly_order_id. Our order can appear as the
        # taker, the top-level maker, or inside the maker_orders array —
        # maker fills (e.g. our resting take-profit sells) arrive there.
        candidate_ids = [oid for oid in (taker_order_id, maker_order_id) if oid]
        for maker in trade.get("maker_orders", []) or []:
            if isinstance(maker, dict):
                oid = maker.get("order_id") or maker.get("id")
                if oid:
                    candidate_ids.append(oid)

        for order_id in candidate_ids:
            db_order = await self._find_db_order(order_id)
            if db_order is not None:
                # For maker_orders entries, the per-maker matched amount and
                # price are more accurate than the trade-level numbers.
                m_price, m_size = fill_price, fill_size
                for maker in trade.get("maker_orders", []) or []:
                    if isinstance(maker, dict) and (
                        maker.get("order_id") or maker.get("id")
                    ) == order_id:
                        try:
                            m_price = float(maker.get("price") or fill_price)
                            m_size = float(
                                maker.get("matched_amount")
                                or maker.get("size")
                                or fill_size
                            )
                        except (TypeError, ValueError):
                            pass
                        break
                await self._update_order_from_fill(order_id, m_price, m_size, trade_id)
                break

    async def _handle_order_update(self, order_event: dict) -> None:
        """Process an order status update from the user channel."""
        order_id = order_event.get("id", "")
        status = order_event.get("status", "").upper()
        size_matched = float(order_event.get("size_matched", "0"))
        original_size = float(order_event.get("original_size", "0"))
        price = float(order_event.get("price", "0"))

        if status in ("MATCHED", "FILLED"):
            logger.warning(
                "WS ORDER MATCHED | %s | %.1f/%.1f shares @ $%.3f",
                order_id[:20] if order_id else "?",
                size_matched, original_size, price,
            )
            # Order events carry CUMULATIVE size_matched (and the limit
            # price) — never treat them as an incremental trade.
            await self._update_order_from_fill(
                order_id, price, size_matched, "", cumulative=True,
            )
        elif status in ("CANCELLED", "EXPIRED"):
            logger.info(
                "WS ORDER %s | %s | matched=%.1f/%.1f",
                status, order_id[:20] if order_id else "?",
                size_matched, original_size,
            )
            from arb.pipeline import (
                _apply_buy_fill,
                _confirm_sell_fill,
                _handle_sell_unfilled,
            )

            db_order = await self._find_db_order(order_id)
            if not db_order:
                return
            # Apply any partial fill BEFORE flipping the order out of the
            # 'live' scan — the reverse order loses the fill if we die in
            # between (nothing re-polls cancelled orders).
            if (db_order.get("side") or "").upper() == "SELL":
                if size_matched > 0:
                    # Partially filled before dying — bank what sold...
                    await _confirm_sell_fill(
                        self.store, db_order, order_id, price, size_matched,
                        cumulative=True,
                    )
                await self.store.update_order_status(db_order["id"], "cancelled")
                # ...and reopen whatever remains so monitoring resumes
                # (no-op if the exit completed or this wasn't an exit sell).
                await _handle_sell_unfilled(self.store, order_id)
            elif size_matched > 0:
                # BUY partially filled then cancelled/expired: those shares
                # are owned and MUST be tracked as a position.
                await _apply_buy_fill(
                    self.store, db_order, price, size_matched,
                    cumulative=True, trusted_price=False,
                )
                await self.store.update_order_status(db_order["id"], "cancelled")
            else:
                await self.store.update_order_status(db_order["id"], "cancelled")
                pos = await self.store.get_position_by_order(db_order["id"])
                if pos and pos["status"] in ("open",):
                    await self.store.update_position_exit(
                        pos["id"], 0.0, 0.0, "cancelled",
                    )

    async def _update_order_from_fill(
        self, poly_order_id: str, fill_price: float, fill_size: float,
        trade_id: str, cumulative: bool = False,
    ) -> None:
        """Update DB order and position records from a fill event.

        cumulative=True (order-status events): fill_size is the order's
        total matched so far. False (trade events): a single increment.
        Per-order accounting in the pipeline helpers makes duplicate
        deliveries (and overlap with the REST fill tracker) no-ops.
        """
        from arb.pipeline import (
            _apply_buy_fill,
            _confirm_sell_fill,
            _order_fully_matched,
        )

        db_order = await self._find_db_order(poly_order_id)
        if db_order is None:
            logger.debug("WS fill for unknown order %s", poly_order_id[:20] if poly_order_id else "?")
            return

        # Replay guard: after a reconnect/restart the channel can re-announce
        # trades the in-memory dedup set no longer remembers. An order that
        # is already terminal in the DB had its fills finalized from the
        # authoritative REST cumulative — an incremental arriving now would
        # double-count.
        if not cumulative and db_order.get("status") in (
            "matched", "cancelled", "failed", "expired", "halted",
        ):
            logger.debug(
                "WS trade replay for terminal order %s — ignoring",
                poly_order_id[:20],
            )
            return

        if (db_order.get("side") or "").upper() == "SELL":
            # Our exit/take-profit sell filled — confirm the position exit.
            await _confirm_sell_fill(
                self.store, db_order, poly_order_id, fill_price, fill_size,
                cumulative=cumulative,
            )
        else:
            # BUY fill — update or CREATE the position (if we don't create
            # it here, nobody will once the order leaves the live scan: the
            # shares would be held with no stop-loss or settlement).
            await _apply_buy_fill(
                self.store, db_order, fill_price, fill_size,
                cumulative=cumulative, trusted_price=not cumulative,
            )

        # Mark 'matched' only when the order is fully filled — a partial
        # marked 'matched' leaves fill_tracker's status='live' scan, so if
        # the WS dropped before the remaining increments, those fills would
        # never be recorded.
        refreshed = await self.store.get_order(db_order["id"]) or db_order
        if _order_fully_matched(refreshed):
            await self.store.update_order_status(
                db_order["id"], "matched",
                poly_order_id=poly_order_id,
            )

        # Log pricing analysis
        our_limit = db_order.get("price", 0)
        if our_limit > 0:
            diff = fill_price - our_limit
            logger.warning(
                "FILL ANALYSIS | order %d | limit=$%.3f fill=$%.3f diff=$%.3f | "
                "%.1f shares | %s",
                db_order["id"], our_limit, fill_price, diff,
                fill_size,
                "BETTER" if diff < 0 else ("AT LIMIT" if diff == 0 else "WORSE"),
            )

    async def _find_db_order(self, poly_order_id: str) -> dict | None:
        """Find a DB order record by its Polymarket order ID (current trial
        only — fills replayed for an archived trial's order are ignored)."""
        return await self.store.get_order_by_poly_id(poly_order_id)


def build_user_ws_client(
    store: StateStore,
    ws_url: str = "wss://ws-subscriptions-clob.polymarket.com/ws/user",
) -> UserWSClient | None:
    """Build a UserWSClient if API credentials are available.

    Returns None if credentials are missing (dry-run without auth).
    """
    from arb.order_manager import build_clob_client
    from arb.config import get_config

    config = get_config()
    if "POLY_PRIVATE_KEY" not in os.environ:
        return None

    # Derive API creds (always derive — consistent with order_manager auth)
    try:
        client = build_clob_client(config, force_auth=True)
        creds_data = client.create_or_derive_api_creds()
        api_key = creds_data.api_key
        api_secret = creds_data.api_secret
        api_passphrase = creds_data.api_passphrase
    except Exception as exc:
        logger.warning("Cannot build User WS client: %s", exc)
        return None

    return UserWSClient(
        ws_url=ws_url,
        store=store,
        api_key=api_key,
        api_secret=api_secret,
        api_passphrase=api_passphrase,
    )
