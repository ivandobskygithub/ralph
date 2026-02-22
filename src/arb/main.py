"""Main entry point — startup sequence and graceful shutdown."""

from __future__ import annotations

import asyncio
import logging

from arb.config import get_config
from arb.kambi_client import KambiClient
from arb.logging_setup import setup_logging
from arb.matcher import GameMatcher
from arb.order_manager import OrderManager, build_clob_client
from arb.pipeline import (
    PRICE_QUEUE_MAX,
    SIGNAL_QUEUE_MAX,
    kambi_poller,
    order_consumer,
    polymarket_discovery_poller,
    signal_consumer,
)
from arb.polymarket_client import PolymarketClient
from arb.registry import TeamRegistry
from arb.signal_engine import PriceUpdate, Signal, SignalEngine
from arb.store import StateStore
from arb.ws_client import PolymarketWSClient

logger = logging.getLogger(__name__)


async def main() -> None:
    setup_logging()
    config = get_config()
    logger.info(
        "starting basketball-arb (dry_run=%s, leagues=%s)",
        config.dry_run,
        config.enabled_leagues,
    )

    # Initialize persistence
    store = StateStore(config.db_path)
    await store.initialize()

    # Build components
    registry = TeamRegistry.from_file()
    poly_client = PolymarketClient(config)
    kambi_client = KambiClient(config)
    matcher = GameMatcher(registry, store)
    engine = SignalEngine(store, config.edge_threshold_pct)
    clob = build_clob_client(config)
    order_mgr = OrderManager(clob, store, dry_run=config.dry_run)

    # Queues
    price_q: asyncio.Queue[PriceUpdate] = asyncio.Queue(maxsize=PRICE_QUEUE_MAX)
    signal_q: asyncio.Queue[Signal] = asyncio.Queue(maxsize=SIGNAL_QUEUE_MAX)

    async with kambi_client:
        # Initial discovery pass (interval=0 means run once and return)
        logger.info("Running initial discovery pass...")
        await polymarket_discovery_poller(
            poly_client, kambi_client, matcher, store, price_q, interval=0,
        )

        # Gather active tokens for WebSocket subscription
        active_markets = await store.get_all_active_markets()
        token_id_map: dict[str, int] = {}  # clob_token_id → db token id
        for market in active_markets:
            tokens = await store.get_tokens_for_market(market["id"])
            for token in tokens:
                yes_id = token.get("clob_token_id_yes")
                if yes_id:
                    token_id_map[yes_id] = token["id"]
                no_id = token.get("clob_token_id_no")
                if no_id:
                    token_id_map[no_id] = token["id"]

        # Build task list
        tasks: list[asyncio.Task] = [
            asyncio.create_task(
                polymarket_discovery_poller(
                    poly_client, kambi_client, matcher, store, price_q,
                    interval=config.polymarket_discovery_interval,
                ),
                name="discovery_poller",
            ),
            asyncio.create_task(
                kambi_poller(
                    kambi_client, store, price_q,
                    interval=config.kambi_poll_interval,
                ),
                name="kambi_poller",
            ),
            asyncio.create_task(
                signal_consumer(engine, price_q, signal_q),
                name="signal_consumer",
            ),
            asyncio.create_task(
                order_consumer(order_mgr, store, signal_q, config),
                name="order_consumer",
            ),
        ]

        # Start WebSocket task only if we have tokens to subscribe to
        if token_id_map:
            ws_client = PolymarketWSClient(
                ws_url=config.polymarket_ws_url,
                token_ids=list(token_id_map.keys()),
                queue=price_q,
                token_id_to_db_id=token_id_map,
            )
            tasks.append(
                asyncio.create_task(ws_client.run(), name="ws_client"),
            )
            logger.info("WebSocket client started with %d token(s)", len(token_id_map))
        else:
            logger.info("No tokens found — WebSocket client not started")

        logger.info("Pipeline started with %d tasks", len(tasks))

        try:
            await asyncio.gather(*tasks)
        except KeyboardInterrupt:
            logger.info("Shutdown requested — cancelling tasks...")
        finally:
            for t in tasks:
                t.cancel()
            # Wait for all tasks to finish cancellation
            await asyncio.gather(*tasks, return_exceptions=True)
            await poly_client.close()
            await store.close()
            logger.info("Shutdown complete")


def main_sync() -> None:
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main_sync()
