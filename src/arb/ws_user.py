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
        """Periodically refresh subscriptions for newly discovered markets."""
        try:
            while True:
                await asyncio.sleep(120)
                new_ids = await self.refresh_subscriptions()
                if new_ids:
                    sub_msg = json.dumps({
                        "auth": {
                            "apiKey": self.api_key,
                            "secret": self.api_secret,
                            "passphrase": self.api_passphrase,
                        },
                        "type": "user",
                        "markets": new_ids,
                    })
                    await ws.send(sub_msg)
                    logger.debug("User WS refreshed: %d condition IDs", len(new_ids))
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
        status = trade.get("status", "")
        trade_id = trade.get("id", "")
        taker_order_id = trade.get("taker_order_id", "")
        maker_order_id = trade.get("maker_order_id", "")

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
            await self._update_order_from_fill(order_id, price, size_matched, "")
        elif status in ("CANCELLED", "EXPIRED"):
            logger.info(
                "WS ORDER %s | %s | matched=%.1f/%.1f",
                status, order_id[:20] if order_id else "?",
                size_matched, original_size,
            )
            # Update DB
            db_order = await self._find_db_order(order_id)
            if db_order:
                await self.store.update_order_status(db_order["id"], "cancelled")
                if size_matched == 0:
                    pos = await self.store.get_position_by_order(db_order["id"])
                    if pos and pos["status"] in ("open",):
                        await self.store.update_position_exit(
                            pos["id"], 0.0, 0.0, "cancelled",
                        )

    async def _update_order_from_fill(
        self, poly_order_id: str, fill_price: float, fill_size: float, trade_id: str,
    ) -> None:
        """Update DB order and position records from a fill event."""
        db_order = await self._find_db_order(poly_order_id)
        if db_order is None:
            logger.debug("WS fill for unknown order %s", poly_order_id[:20] if poly_order_id else "?")
            return

        # Update order status
        await self.store.update_order_status(
            db_order["id"], "matched",
            poly_order_id=poly_order_id,
        )

        if (db_order.get("side") or "").upper() == "SELL":
            # Our exit/take-profit sell filled — confirm the position exit.
            from arb.pipeline import _confirm_sell_fill

            await _confirm_sell_fill(
                self.store, db_order, poly_order_id, fill_price, fill_size,
            )
            return

        # BUY fill — accumulate partial fills with a volume-weighted entry
        # price instead of overwriting (two 5-share partials = 10 shares).
        # Cumulative size is capped at the order size; the fill tracker's
        # authoritative size_matched poll corrects any drift within 30s.
        pos = await self.store.get_position_by_order(db_order["id"])
        if pos:
            prev_shares = pos.get("shares") or 0.0
            new_shares = prev_shares + fill_size
            if prev_shares > 0:
                entry = (
                    pos["entry_price"] * prev_shares + fill_price * fill_size
                ) / new_shares
            else:
                entry = fill_price
            order_size = db_order.get("size") or 0.0
            if order_size and new_shares > order_size:
                new_shares = order_size
            await self.store.update_position_fill(
                pos["id"],
                entry_price=round(entry, 4),
                shares=new_shares,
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
        """Find a DB order record by its Polymarket order ID."""
        cursor = await self.store.db.execute(
            "SELECT * FROM orders WHERE poly_order_id = ? LIMIT 1",
            (poly_order_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None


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
