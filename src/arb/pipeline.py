"""Pipeline — async queues, producers, and consumers for the arbitrage system."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from arb.config import SystemConfig
from arb.kambi_client import KambiClient, parse_bet_offer, parse_kambi_event
from arb.matcher import GameMatcher
from arb.order_manager import OrderManager, OrderRequest
from arb.polymarket_client import PolymarketClient, parse_event
from arb.signal_engine import PriceUpdate, Signal, SignalEngine
from arb.store import StateStore

logger = logging.getLogger(__name__)

# Queue size limits
PRICE_QUEUE_MAX = 500
SIGNAL_QUEUE_MAX = 100


# ---------------------------------------------------------------------------
# Kambi REST poller
# ---------------------------------------------------------------------------


async def kambi_poller(
    client: KambiClient,
    store: StateStore,
    queue: asyncio.Queue[PriceUpdate],
    interval: float = 10.0,
) -> None:
    """Poll Kambi for live basketball events and bet offers on a timer.

    Every ``interval`` seconds:
    1. Fetch live basketball events.
    2. For each event, fetch bet offers.
    3. For each bet offer outcome, check for a matching token in store.
    4. Compute implied_prob from odds_decimal.
    5. Insert price_snapshot with source='kambi'.
    6. Build PriceUpdate and put on price_queue.
    7. Insert game_state from live_data.
    """
    while True:
        try:
            events = await client.get_live_basketball_events()
            logger.debug("Kambi poller: found %d live basketball events", len(events))

            for raw_event in events:
                parsed = parse_kambi_event(raw_event)
                event_id = parsed.get("event_id")
                if event_id is None:
                    continue

                # Look up market in store by Kambi event ID
                # We need to find the market_id — search active markets
                active_markets = await store.get_all_active_markets()
                market = None
                for m in active_markets:
                    if m.get("kambi_event_id") == event_id:
                        market = m
                        break

                if market is None:
                    logger.debug("No market found for Kambi event %s, skipping", event_id)
                    continue

                market_id = market["id"]

                # Fetch detailed bet offers
                raw_offers = await client.get_bet_offers(event_id)
                bet_offers = [parse_bet_offer(bo) for bo in raw_offers]

                # Get all tokens for this market
                tokens = await store.get_tokens_for_market(market_id)

                for offer in bet_offers:
                    if offer.get("suspended"):
                        continue

                    for outcome in offer.get("outcomes", []):
                        implied_prob = outcome.get("implied_prob")
                        odds_decimal = outcome.get("odds_decimal")
                        if implied_prob is None or odds_decimal is None:
                            continue

                        # Try to match this outcome to a token
                        for token in tokens:
                            if _kambi_outcome_matches_token(offer, outcome, token):
                                now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                                await store.insert_price_snapshot(
                                    token_id=token["id"],
                                    source="kambi",
                                    implied_probability=implied_prob,
                                    mid_price=implied_prob,
                                    raw_odds=str(odds_decimal),
                                    captured_at=now_str,
                                )

                                price_update = PriceUpdate(
                                    token_id=token["id"],
                                    source="kambi",
                                    mid_price=implied_prob,
                                    implied_probability=implied_prob,
                                    is_suspended=offer.get("suspended", False),
                                )
                                try:
                                    queue.put_nowait(price_update)
                                except asyncio.QueueFull:
                                    logger.warning(
                                        "price_queue full — dropping Kambi update for token %d",
                                        token["id"],
                                    )

                # Insert game state if live data is available
                live_data = parsed.get("live_data")
                if live_data:
                    await store.insert_game_state(
                        market_id=market_id,
                        period=live_data.get("period"),
                        home_score=live_data.get("home_score"),
                        away_score=live_data.get("away_score"),
                        game_clock_minutes=live_data.get("clock_minutes"),
                        game_clock_seconds=live_data.get("clock_seconds"),
                        clock_running=int(live_data.get("clock_running", False)),
                        is_live=1,
                    )

        except Exception:
            logger.exception("Kambi poller error")

        if interval <= 0:
            return
        await asyncio.sleep(interval)


# ---------------------------------------------------------------------------
# Polymarket discovery poller
# ---------------------------------------------------------------------------


async def polymarket_discovery_poller(
    poly_client: PolymarketClient,
    kambi_client: KambiClient,
    matcher: GameMatcher,
    store: StateStore,
    queue: asyncio.Queue[PriceUpdate],
    interval: float = 60.0,
) -> None:
    """Discover new markets by matching Polymarket and Kambi events.

    Every ``interval`` seconds:
    1. Fetch NBA and NCAAB events from Polymarket.
    2. Fetch NBA and NCAAB events from Kambi.
    3. Run matcher.match_and_persist() to upsert new markets and tokens.
    4. Fetch CLOB order books for all active tokens and insert price_snapshots.
    5. Build PriceUpdates and put on queue.
    """
    while True:
        try:
            # Fetch events from both platforms
            poly_nba = await poly_client.get_nba_events()
            poly_ncaab = await poly_client.get_ncaab_events()
            kambi_nba = await kambi_client.get_nba_events()
            kambi_ncaab = await kambi_client.get_ncaab_events()

            # Parse Polymarket events
            poly_nba_parsed = [parse_event(e) for e in poly_nba]
            poly_ncaab_parsed = [parse_event(e) for e in poly_ncaab]

            # Parse Kambi events
            kambi_nba_parsed = [parse_kambi_event(e) for e in kambi_nba]
            kambi_ncaab_parsed = [parse_kambi_event(e) for e in kambi_ncaab]

            # Match and persist
            nba_results = await matcher.match_and_persist(poly_nba_parsed, kambi_nba_parsed, "nba")
            ncaab_results = await matcher.match_and_persist(
                poly_ncaab_parsed, kambi_ncaab_parsed, "ncaab"
            )

            total_matched = len(nba_results) + len(ncaab_results)
            logger.info("Discovery: matched %d games (%d NBA, %d NCAAB)",
                        total_matched, len(nba_results), len(ncaab_results))

            # Fetch order books for all active tokens
            active_markets = await store.get_all_active_markets()
            all_clob_ids: list[tuple[int, str]] = []  # (db_token_id, clob_token_id)

            for market in active_markets:
                tokens = await store.get_tokens_for_market(market["id"])
                for token in tokens:
                    yes_id = token.get("clob_token_id_yes")
                    if yes_id:
                        all_clob_ids.append((token["id"], yes_id))

            if all_clob_ids:
                # Batch fetch order books (CLOB API)
                clob_ids = [cid for _, cid in all_clob_ids]
                db_id_map = {cid: db_id for db_id, cid in all_clob_ids}

                try:
                    books = await poly_client.get_order_books(clob_ids)
                    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                    for book in books:
                        clob_tid = book.get("token_id")
                        db_tid = db_id_map.get(clob_tid)
                        if db_tid is None:
                            continue

                        mid = book.get("mid_price")
                        if mid is None:
                            continue

                        await store.insert_price_snapshot(
                            token_id=db_tid,
                            source="polymarket",
                            mid_price=mid,
                            implied_probability=mid,
                            captured_at=now_str,
                        )

                        price_update = PriceUpdate(
                            token_id=db_tid,
                            source="polymarket",
                            mid_price=mid,
                            implied_probability=mid,
                        )
                        try:
                            queue.put_nowait(price_update)
                        except asyncio.QueueFull:
                            logger.warning(
                                "price_queue full — dropping discovery update for token %d",
                                db_tid,
                            )
                except Exception:
                    logger.exception("Error fetching order books during discovery")

        except Exception:
            logger.exception("Discovery poller error")

        if interval <= 0:
            return
        await asyncio.sleep(interval)


# ---------------------------------------------------------------------------
# Signal consumer
# ---------------------------------------------------------------------------


async def signal_consumer(
    engine: SignalEngine,
    price_queue: asyncio.Queue[PriceUpdate],
    signal_queue: asyncio.Queue[Signal],
) -> None:
    """Consume PriceUpdates, call engine.evaluate(), push Signals."""
    while True:
        price_update = await price_queue.get()
        try:
            signal = await engine.evaluate(price_update)
            if signal is not None:
                logger.info(
                    "Signal: %s token=%d edge=%.4f actionable=%s",
                    signal.signal_type,
                    signal.token_id,
                    signal.edge_pct,
                    signal.is_actionable,
                )
                try:
                    signal_queue.put_nowait(signal)
                except asyncio.QueueFull:
                    logger.warning("signal_queue full — dropping signal for token %d", signal.token_id)
        except Exception:
            logger.exception("Signal consumer error processing token %d", price_update.token_id)
        finally:
            price_queue.task_done()


# ---------------------------------------------------------------------------
# Order consumer
# ---------------------------------------------------------------------------


async def order_consumer(
    manager: OrderManager,
    store: StateStore,
    signal_queue: asyncio.Queue[Signal],
    config: SystemConfig,
) -> None:
    """Consume Signals and execute orders for actionable ones.

    For each actionable signal:
    - Fetch token from store to get clob_token_id_yes/no.
    - Build OrderRequest (BUY YES if positive edge, BUY NO if negative).
    - Call manager.execute().
    - Mark signal as acted_on in store.
    """
    while True:
        signal = await signal_queue.get()
        try:
            if not signal.is_actionable:
                continue

            token = await store.get_token(signal.token_id)
            if token is None:
                logger.warning("Token %d not found in store, skipping signal", signal.token_id)
                continue

            # Determine direction: positive edge → BUY YES, negative edge → BUY NO
            if signal.edge_pct > 0:
                clob_token_id = token["clob_token_id_yes"]
                side = "BUY"
                price = signal.poly_yes_price
            else:
                clob_token_id = token["clob_token_id_no"]
                side = "BUY"
                price = signal.poly_no_price

            # Find the signal_id from the DB (most recent for this token)
            actionable_signals = await store.get_actionable_signals()
            signal_id = None
            for s in actionable_signals:
                if s["token_id"] == signal.token_id:
                    signal_id = s["id"]
                    break

            if signal_id is None:
                logger.warning("No DB signal found for token %d, skipping", signal.token_id)
                continue

            order_req = OrderRequest(
                signal_id=signal_id,
                token_id=signal.token_id,
                clob_token_id=clob_token_id,
                side=side,
                price=round(price, 2),
                size=config.max_order_size_usd,
                order_type=config.order_type,
            )

            result = await manager.execute(order_req)
            logger.info("Order result: %s for token %d", result.get("status"), signal.token_id)

            # Mark signal as acted on
            await store.mark_signal_acted_on(signal_id)

        except Exception:
            logger.exception("Order consumer error for token %d", signal.token_id)
        finally:
            signal_queue.task_done()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _kambi_outcome_matches_token(offer: dict, outcome: dict, token: dict) -> bool:
    """Check if a Kambi bet offer outcome corresponds to a store token.

    Matches on market_type alignment and criterion_label.
    """
    offer_type = offer.get("market_type")
    token_type = token.get("sports_market_type")

    if offer_type != token_type:
        return False

    # If token has a kambi criterion label, verify it matches
    token_criterion = token.get("kambi_criterion_label")
    if token_criterion:
        return offer.get("criterion_label") == token_criterion

    # Fallback: match on type alone (moneyline has no line to compare)
    return True
