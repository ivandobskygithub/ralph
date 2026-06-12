"""Market WebSocket — real-time price cache for all active tokens.

Subscribes to the Polymarket CLOB ``market`` channel for all active
token IDs and maintains an in-memory price cache. Other components
(position manager, book capture, spike exit) can read the latest
mid price without making REST API calls.

This replaces per-position get_order_books() polling with a single
WebSocket connection that receives push updates.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone

import websockets
from websockets.exceptions import ConnectionClosed, WebSocketException

from arb.signal_engine import PriceUpdate
from arb.store import StateStore

logger = logging.getLogger(__name__)

_INITIAL_BACKOFF = 1.0
_MAX_BACKOFF = 60.0
_BACKOFF_FACTOR = 2.0
_PING_INTERVAL = 45.0
_REFRESH_INTERVAL = 120.0  # re-subscribe with new tokens every 2 min


class MarketPriceCache:
    """In-memory cache of latest mid prices from the market WebSocket.

    Thread-safe for reads (asyncio single-threaded). Updated by the
    WS listener, read by position manager and other components.
    """

    def __init__(self) -> None:
        self._prices: dict[str, float] = {}       # clob_token_id → mid_price
        self._best_bids: dict[str, float] = {}    # clob_token_id → best bid
        self._best_asks: dict[str, float] = {}    # clob_token_id → best ask
        self._timestamps: dict[str, float] = {}   # clob_token_id → monotonic time
        self._books: dict[str, dict] = {}          # clob_token_id → {bids, asks}

    def update(
        self, clob_token_id: str, mid: float,
        best_bid: float | None = None, best_ask: float | None = None,
        bids: list | None = None, asks: list | None = None,
    ) -> None:
        self._prices[clob_token_id] = mid
        self._timestamps[clob_token_id] = time.monotonic()
        if best_bid is not None:
            self._best_bids[clob_token_id] = best_bid
        if best_ask is not None:
            self._best_asks[clob_token_id] = best_ask
        if bids is not None or asks is not None:
            self._books[clob_token_id] = {"bids": bids or [], "asks": asks or []}

    def get_mid(self, clob_token_id: str) -> float | None:
        """Get latest mid price, or None if not in cache."""
        return self._prices.get(clob_token_id)

    def get_mid_if_fresh(self, clob_token_id: str, max_age_seconds: float = 30.0) -> float | None:
        """Get mid price only if updated within max_age_seconds."""
        mid = self._prices.get(clob_token_id)
        if mid is None:
            return None
        ts = self._timestamps.get(clob_token_id, 0)
        if time.monotonic() - ts > max_age_seconds:
            return None
        return mid

    def get_best_bid(
        self, clob_token_id: str, max_age_seconds: float = 30.0,
    ) -> float | None:
        """Get latest best bid price, or None if missing or stale."""
        ts = self._timestamps.get(clob_token_id, 0)
        if time.monotonic() - ts > max_age_seconds:
            return None
        return self._best_bids.get(clob_token_id)

    def get_best_ask(
        self, clob_token_id: str, max_age_seconds: float = 30.0,
    ) -> float | None:
        """Get latest best ask price, or None if missing or stale."""
        ts = self._timestamps.get(clob_token_id, 0)
        if time.monotonic() - ts > max_age_seconds:
            return None
        return self._best_asks.get(clob_token_id)

    def get_book(self, clob_token_id: str) -> dict | None:
        """Get latest bid/ask book, or None."""
        return self._books.get(clob_token_id)

    def get_all_mids(self) -> dict[str, float]:
        """Get a snapshot of all cached mid prices."""
        return dict(self._prices)

    def sweep(self, max_age_seconds: float = 3600.0) -> int:
        """Evict entries not updated within max_age_seconds.

        Without eviction the cache holds every token ever streamed —
        including full bid/ask books — and grows for the lifetime of a
        multi-week run. Returns the number of evicted tokens.
        """
        cutoff = time.monotonic() - max_age_seconds
        stale = [cid for cid, ts in self._timestamps.items() if ts < cutoff]
        for cid in stale:
            self._prices.pop(cid, None)
            self._best_bids.pop(cid, None)
            self._best_asks.pop(cid, None)
            self._books.pop(cid, None)
            self._timestamps.pop(cid, None)
        return len(stale)

    @property
    def size(self) -> int:
        return len(self._prices)


class MarketWSClient:
    """Streams market data from Polymarket CLOB WebSocket into a price cache.

    Subscribes to all active token IDs and keeps them updated in real-time.
    Also puts PriceUpdate objects on the price queue for the signal consumer.
    """

    def __init__(
        self,
        ws_url: str,
        store: StateStore,
        cache: MarketPriceCache,
        price_queue: asyncio.Queue[PriceUpdate] | None = None,
    ) -> None:
        # Normalize: ensure URL ends with /ws/market
        # Config URL is like wss://ws-subscriptions-clob.polymarket.com/ws/
        url = ws_url.rstrip("/")
        if url.endswith("/ws"):
            url = url[:-3]  # strip /ws
        self.ws_url = url + "/ws/market"
        self.store = store
        self.cache = cache
        self.price_queue = price_queue
        self._token_map: dict[str, int] = {}  # clob_token_id → db token id
        self._subscribed: set[str] = set()    # tokens covered by current socket

    async def _build_token_map(self) -> list[str]:
        """Build mapping of all active CLOB token IDs to DB token IDs."""
        markets = await self.store.get_all_active_markets()
        token_map: dict[str, int] = {}
        for market in markets:
            tokens = await self.store.get_tokens_for_market(market["id"])
            for token in tokens:
                for field in ("clob_token_id_yes", "clob_token_id_no"):
                    cid = token.get(field)
                    if cid:
                        token_map[cid] = token["id"]
        self._token_map = token_map
        return list(token_map.keys())

    async def run(self) -> None:
        """Connect, subscribe, and stream market updates."""
        backoff = _INITIAL_BACKOFF

        while True:
            try:
                token_ids = await self._build_token_map()
                if not token_ids:
                    logger.debug("Market WS: no active tokens, sleeping 60s")
                    await asyncio.sleep(60)
                    continue

                async with websockets.connect(self.ws_url) as ws:
                    logger.info(
                        "Market WS connected (%d tokens)",
                        len(token_ids),
                    )
                    backoff = _INITIAL_BACKOFF

                    # Subscribe in batches (WS may have message size limits)
                    for i in range(0, len(token_ids), 100):
                        batch = token_ids[i:i + 100]
                        sub_msg = json.dumps({
                            "assets_ids": batch,
                            "type": "market",
                        })
                        await ws.send(sub_msg)
                    self._subscribed = set(token_ids)
                    logger.debug("Market WS subscribed to %d tokens", len(token_ids))

                    ping_task = asyncio.create_task(self._ping_loop(ws))
                    refresh_task = asyncio.create_task(self._refresh_loop(ws))
                    try:
                        async for raw_msg in ws:
                            if raw_msg == "PONG":
                                continue
                            self._handle_message(raw_msg)
                    finally:
                        ping_task.cancel()
                        refresh_task.cancel()

            except (ConnectionClosed, WebSocketException) as exc:
                logger.warning("Market WS disconnected: %s — reconnecting in %.1fs", exc, backoff)
            except Exception as exc:
                logger.error("Market WS error: %s — reconnecting in %.1fs", exc, backoff)

            await asyncio.sleep(backoff)
            backoff = min(backoff * _BACKOFF_FACTOR, _MAX_BACKOFF)

    async def _ping_loop(self, ws: websockets.WebSocketClientProtocol) -> None:
        try:
            while True:
                await asyncio.sleep(_PING_INTERVAL)
                await ws.send("PING")
        except asyncio.CancelledError:
            pass

    async def _refresh_loop(self, ws: websockets.WebSocketClientProtocol) -> None:
        """Force a reconnect when new tokens are discovered.

        Sending a second subscribe payload on a live Polymarket socket does
        not reliably extend the asset set — newly discovered markets would
        silently receive no stream updates until the next disconnect. A
        clean reconnect re-subscribes with the full, current token list.
        """
        try:
            while True:
                await asyncio.sleep(_REFRESH_INTERVAL)
                evicted = self.cache.sweep()
                if evicted:
                    logger.debug("Market WS cache: evicted %d stale tokens", evicted)
                new_ids = set(await self._build_token_map())
                missing = new_ids - self._subscribed
                if missing:
                    logger.info(
                        "Market WS: %d new tokens discovered — reconnecting "
                        "to extend subscription",
                        len(missing),
                    )
                    await ws.close()
                    return
        except asyncio.CancelledError:
            pass

    def _handle_message(self, raw: str | bytes) -> None:
        """Parse market update and update the price cache."""
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return

        assets = data if isinstance(data, list) else [data]
        now = datetime.now(timezone.utc)

        for asset in assets:
            asset_id = asset.get("asset_id")
            if not asset_id:
                continue

            # Extract price from best bid/ask
            bids = asset.get("bids", [])
            asks = asset.get("asks", [])
            best_bid = self._best_price(bids, "bid")
            best_ask = self._best_price(asks, "ask")

            if best_bid is not None and best_ask is not None:
                mid = (best_bid + best_ask) / 2.0
            elif best_bid is not None:
                mid = best_bid
            elif best_ask is not None:
                mid = best_ask
            else:
                price = asset.get("price")
                if price is not None:
                    mid = float(price)
                else:
                    continue

            # Update cache
            self.cache.update(asset_id, mid, best_bid, best_ask, bids, asks)

            # Also push to price queue if configured
            if self.price_queue is not None:
                db_token_id = self._token_map.get(asset_id)
                if db_token_id is not None:
                    try:
                        self.price_queue.put_nowait(PriceUpdate(
                            token_id=db_token_id,
                            source="polymarket",
                            mid_price=mid,
                            implied_probability=mid,
                            captured_at=now,
                        ))
                    except asyncio.QueueFull:
                        pass

    @staticmethod
    def _best_price(orders: list, side: str) -> float | None:
        """Best price across all levels: highest bid / lowest ask.

        The CLOB sends bids ascending and asks descending, so orders[0] is
        the WORST level on both sides — scan all levels instead so the
        result is correct regardless of ordering.
        """
        prices: list[float] = []
        for order in orders:
            p = order.get("price") if isinstance(order, dict) else order
            try:
                prices.append(float(p))
            except (TypeError, ValueError):
                continue
        if not prices:
            return None
        return max(prices) if side == "bid" else min(prices)
