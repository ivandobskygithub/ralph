"""Polymarket WebSocket listener — real-time price updates via CLOB WS."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

import websockets
from websockets.exceptions import ConnectionClosed, WebSocketException

from arb.signal_engine import PriceUpdate

logger = logging.getLogger(__name__)

# Reconnection parameters
_INITIAL_BACKOFF = 1.0
_MAX_BACKOFF = 60.0
_BACKOFF_FACTOR = 2.0


class PolymarketWSClient:
    """Streams price updates from Polymarket CLOB WebSocket.

    Subscribes to the ``market`` channel for a set of token IDs and converts
    incoming book snapshots into :class:`PriceUpdate` objects placed on an
    ``asyncio.Queue``.
    """

    def __init__(
        self,
        ws_url: str,
        token_ids: list[str],
        queue: asyncio.Queue[PriceUpdate],
        token_id_to_db_id: dict[str, int] | None = None,
    ) -> None:
        self.ws_url = ws_url
        self.token_ids = token_ids
        self.queue = queue
        # Maps CLOB token ID (str) → store token row ID (int)
        self.token_id_to_db_id = token_id_to_db_id or {}

    async def run(self) -> None:
        """Connect, subscribe, and stream messages with reconnect on failure."""
        backoff = _INITIAL_BACKOFF

        while True:
            try:
                async with websockets.connect(self.ws_url) as ws:
                    logger.info("WebSocket connected to %s", self.ws_url)
                    backoff = _INITIAL_BACKOFF  # reset on successful connect

                    # Subscribe to market channel
                    sub_msg = json.dumps({
                        "assets_ids": self.token_ids,
                        "type": "market",
                    })
                    await ws.send(sub_msg)
                    logger.debug("Subscribed to %d token(s)", len(self.token_ids))

                    async for raw_msg in ws:
                        await self._handle_message(raw_msg)

            except (ConnectionClosed, WebSocketException) as exc:
                logger.warning("WebSocket disconnected: %s — reconnecting in %.1fs", exc, backoff)
            except Exception as exc:
                logger.error("WebSocket unexpected error: %s — reconnecting in %.1fs", exc, backoff)

            await asyncio.sleep(backoff)
            backoff = min(backoff * _BACKOFF_FACTOR, _MAX_BACKOFF)

    async def _handle_message(self, raw: str | bytes) -> None:
        """Parse a single WS message and enqueue a PriceUpdate if valid."""
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.debug("Non-JSON message received, skipping")
            return

        # The market channel sends arrays of asset updates
        assets = data if isinstance(data, list) else [data]

        for asset in assets:
            price_update = self._parse_asset(asset)
            if price_update is not None:
                try:
                    self.queue.put_nowait(price_update)
                except asyncio.QueueFull:
                    logger.warning("price_queue full — dropping WS update for token %s", asset.get("asset_id"))

    def _parse_asset(self, asset: dict) -> PriceUpdate | None:
        """Extract a PriceUpdate from a single asset message dict."""
        asset_id = asset.get("asset_id")
        if asset_id is None:
            logger.debug("WS message without asset_id, skipping")
            return None

        # Look up DB token ID
        db_token_id = self.token_id_to_db_id.get(asset_id)
        if db_token_id is None:
            logger.debug("Unknown asset_id %s, skipping", asset_id)
            return None

        # Try to extract price from best bid/ask or price field
        price = asset.get("price")
        if price is None:
            best_bid = self._best_price(asset.get("bids", []))
            best_ask = self._best_price(asset.get("asks", []))
            if best_bid is not None and best_ask is not None:
                price = (best_bid + best_ask) / 2.0
            elif best_bid is not None:
                price = best_bid
            elif best_ask is not None:
                price = best_ask

        if price is None:
            logger.debug("Cannot extract price from WS message for %s", asset_id)
            return None

        mid_price = float(price)
        return PriceUpdate(
            token_id=db_token_id,
            source="polymarket",
            mid_price=mid_price,
            implied_probability=mid_price,  # Polymarket prices ARE implied probs
            captured_at=datetime.now(timezone.utc),
        )

    @staticmethod
    def _best_price(orders: list) -> float | None:
        """Return the best (first) price from an order list."""
        if not orders:
            return None
        first = orders[0]
        if isinstance(first, dict):
            p = first.get("price")
        else:
            p = first
        try:
            return float(p)
        except (TypeError, ValueError):
            return None
