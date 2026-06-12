"""Main entry point — startup sequence and graceful shutdown."""

from __future__ import annotations

import asyncio
import logging

from dotenv import load_dotenv

from arb.config import get_config
from arb.kambi_client import KambiClient
from arb.logging_setup import setup_logging
from arb.matcher import GameMatcher
from arb.order_manager import OrderManager, build_clob_client
from arb.pipeline import (
    PRICE_QUEUE_MAX,
    SIGNAL_QUEUE_MAX,
    _background_tasks,
    db_maintenance,
    fill_tracker,
    kambi_poller,
    order_consumer,
    polymarket_discovery_poller,
    position_manager,
    pricing_analysis,
    reconciliation_poller,
    signal_consumer,
)
from arb.ws_market import MarketPriceCache, MarketWSClient
from arb.ws_user import build_user_ws_client
from arb.polymarket_client import PolymarketClient
from arb.registry import TeamRegistry
from arb.football import FootballSignalCoordinator
from arb.hockey import HockeySignalCoordinator
from arb.signal_engine import (
    ClinchSignalEngine,
    MoneylineSignalEngine,
    PriceUpdate,
    Signal,
    SignalEngine,
    TrendSignalEngine,
)
from arb.store import StateStore

logger = logging.getLogger(__name__)


async def main() -> None:
    setup_logging()
    load_dotenv()  # load .env from project root before config

    config = get_config()
    logger.info(
        "starting basketball-arb (dry_run=%s, leagues=%s, trend_variants=%d, ml_variants=%d)",
        config.dry_run,
        config.enabled_leagues,
        len(config.trend_variants),
        len(config.moneyline_variants),
    )

    # Initialize persistence
    store = StateStore(config.db_path)
    await store.initialize()

    # A prior paper-test session leaves 'dry_run' order-id sentinels on
    # positions; in a live session they would suppress real take-profit
    # placement forever.
    if not config.dry_run:
        cleared = await store.clear_dry_run_sentinels()
        if cleared:
            logger.warning(
                "Cleared dry-run order sentinels on %d position(s) from a "
                "prior paper session", cleared,
            )

    # Build components
    registry = TeamRegistry.from_file()
    poly_client = PolymarketClient(config)
    kambi_client = KambiClient(config)
    matcher = GameMatcher(registry, store)
    engine = SignalEngine(store, config.edge_threshold_pct)
    trend_engine = TrendSignalEngine(
        store, config.trend_variants,
        gap_base=config.trend_gap_base, gap_factor=config.trend_gap_factor,
    )
    ml_engine = MoneylineSignalEngine(store, config.moneyline_variants)
    clinch_engine = ClinchSignalEngine(store)
    hockey_coordinator = HockeySignalCoordinator(store)
    football_coordinator = FootballSignalCoordinator(store)
    # Detect live variants. ARB_DRY_RUN=true is a hard gate: no variant or
    # engine may trade real money regardless of its is_live flag.
    live_trend = [v for v in config.trend_variants if v.is_live]
    live_ml = [v for v in config.moneyline_variants if v.is_live]
    has_live = bool(live_trend or live_ml) and not config.dry_run

    # Whenever the process is NOT in dry-run, trading auth is REQUIRED —
    # hockey/football engines enable live orders outside the variant lists,
    # so gating on basketball variants alone would let an auth failure fall
    # back to a read-only client that silently fails every live order.
    # build_clob_client raises (fail fast at startup) instead.
    clob = build_clob_client(config, force_auth=not config.dry_run)
    order_mgr = OrderManager(clob, store, dry_run=config.dry_run)

    # Log startup summary
    if has_live:
        logger.warning(
            "TRADING CONFIG: %d live trend, %d live moneyline variants",
            len(live_trend), len(live_ml),
        )
        for v in live_trend:
            logger.warning(
                "  LIVE: %s | limit=$%.2f | stop=$%.2f | size=$%.0f",
                v.name, v.limit_price, v.stop_loss_price, v.order_size_usd,
            )
        for v in live_ml:
            logger.warning(
                "  LIVE: %s | limit=$%.2f | stop=$%.2f | size=$%.0f",
                v.name, v.limit_price, v.stop_loss_price, v.order_size_usd,
            )
    else:
        logger.info("All variants in DRY-RUN mode")

    # Market price cache (fed by WebSocket, used by position manager)
    price_cache = MarketPriceCache()

    # Queues
    price_q: asyncio.Queue[PriceUpdate] = asyncio.Queue(maxsize=PRICE_QUEUE_MAX)
    signal_q: asyncio.Queue[Signal] = asyncio.Queue(maxsize=SIGNAL_QUEUE_MAX)

    async with kambi_client:
        # Initial discovery pass (interval=0 means run once and return)
        logger.info("Running initial discovery pass...")
        await polymarket_discovery_poller(
            poly_client, kambi_client, matcher, store, price_q, interval=0,
        )

        # Build task list — Polymarket prices come from REST polling
        # in the discovery poller (CLOB order books), no WebSocket needed.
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
                    trend_engine=trend_engine,
                    signal_queue=signal_q,
                    poly_client=poly_client,
                    ml_engine=ml_engine,
                    hockey_coordinator=hockey_coordinator,
                    football_coordinator=football_coordinator,
                    clinch_engine=clinch_engine,
                    interval=config.kambi_poll_interval,
                ),
                name="kambi_poller",
            ),
            asyncio.create_task(
                signal_consumer(engine, price_q, signal_q, store),
                name="signal_consumer",
            ),
            asyncio.create_task(
                order_consumer(order_mgr, store, signal_q, config, poly_client),
                name="order_consumer",
            ),
            asyncio.create_task(
                reconciliation_poller(store),
                name="reconciliation_poller",
            ),
            asyncio.create_task(
                position_manager(order_mgr, store, poly_client, config, price_cache),
                name="position_manager",
            ),
            asyncio.create_task(
                fill_tracker(store, config),
                name="fill_tracker",
            ),
            asyncio.create_task(
                pricing_analysis(store),
                name="pricing_analysis",
            ),
            asyncio.create_task(
                db_maintenance(store, retention_days=config.retention_days),
                name="db_maintenance",
            ),
        ]

        # Market WebSocket for real-time price cache (public, no auth needed)
        market_ws = MarketWSClient(
            ws_url=config.polymarket_ws_url,
            store=store,
            cache=price_cache,
            price_queue=price_q,
        )
        tasks.append(
            asyncio.create_task(market_ws.run(), name="market_ws"),
        )
        logger.info("Market WebSocket enabled for real-time price streaming")

        # User WebSocket for real-time fill tracking (if auth available)
        user_ws = build_user_ws_client(store)
        if user_ws:
            tasks.append(
                asyncio.create_task(user_ws.run(), name="user_ws"),
            )
            logger.info("User WebSocket enabled for real-time fill tracking")

        logger.info("Pipeline started with %d tasks", len(tasks))

        try:
            await asyncio.gather(*tasks)
        finally:
            logger.info("Shutting down — cancelling tasks...")
            for t in tasks:
                t.cancel()
            # Fire-and-forget book captures aren't in `tasks` — cancel them
            # too, or an in-flight capture hits a closed store at shutdown.
            for t in list(_background_tasks):
                t.cancel()
            # Wait for all tasks to finish cancellation
            await asyncio.gather(
                *tasks, *list(_background_tasks), return_exceptions=True,
            )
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
