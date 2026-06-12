"""Pipeline — async queues, producers, and consumers for the arbitrage system."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

from arb.config import SystemConfig
from arb.execution import fetch_asks, plan_taker_buy
from arb.fills import simulate_fills
from arb.sizing import conservative_win_prob, kelly_stake
from arb.kambi_client import KambiClient, parse_kambi_event
from arb.matcher import GameMatcher
from arb.order_manager import OrderManager, OrderRequest
from arb.polymarket_client import PolymarketClient, parse_event
from arb.football import FootballSignalCoordinator
from arb.hockey import HockeySignalCoordinator
from arb.settlement import (
    FOOTBALL_LEAGUES,
    get_final_state,
    get_first_half_final_score,
    grade_moneyline,
    grade_totals,
    settlement_exit,
)
from arb.signal_engine import (
    ClinchSignalEngine,
    MoneylineSignalEngine,
    PriceUpdate,
    Signal,
    SignalEngine,
    TrendSignalEngine,
)
from arb.store import StateStore, is_fresh

logger = logging.getLogger(__name__)

# Queue size limits
PRICE_QUEUE_MAX = 500
SIGNAL_QUEUE_MAX = 100



# Strong references for fire-and-forget tasks — asyncio only keeps a weak
# reference, so an untracked task can be garbage-collected mid-flight.
_background_tasks: set[asyncio.Task] = set()


def _spawn_tracked(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


# ---------------------------------------------------------------------------
# Basketball signal pricing enrichment
# ---------------------------------------------------------------------------


def _enrich_basketball_signal(signal: Signal) -> None:
    """Add limit_price and stop_loss to basketball trend/moneyline signals.

    Basketball signals don't have pricing set by the engine (unlike hockey/football
    which have _enrich_signal_pricing in their coordinators). This function fills
    that gap using historical win rates by variant strength.

    Pricing strategy derived from actual backtested win rates (17,000+ signals):
    - Strong variants (score<=70%, remaining<=15%): 85-92% WR -> limit at WR - margin
    - Medium variants (score<=85%, remaining<=10%): 80-85% WR -> limit at WR - margin
    - Weak variants (score<=95%, remaining<=5%): 60-70% WR -> limit near market
    - For cheap NO-side markets (<$0.20): buy at market price (63% WR, huge EV)
    """
    details = signal.details
    lp = details.get("limit_price")
    if lp is not None and lp > 0:
        return  # already has pricing (moneyline variants set their own)

    side = details.get("side", "over")
    score_pct = details.get("score_pct", 0.0)
    game_remaining = details.get("game_remaining_pct", 1.0)

    # Historical win rates by variant group (from 17,000+ resolved signals):
    # under_score60-65: ~88-92%
    # under_score70-75: ~77-86%
    # under_score80:    ~80-84%
    # under_score85:    ~67-85% (depends on remaining)
    # under_score90+:   ~55-84% (depends heavily on remaining)
    # over_score90+:    ~74% (overs less reliable in basketball)
    if side == "under":
        if score_pct <= 0.65:
            prob = 0.90
        elif score_pct <= 0.75 and game_remaining <= 0.15:
            prob = 0.85
        elif score_pct <= 0.80 and game_remaining <= 0.10:
            prob = 0.82
        elif score_pct <= 0.85 and game_remaining <= 0.05:
            prob = 0.85
        elif score_pct <= 0.92 and game_remaining <= 0.05:
            prob = 0.80
        else:
            prob = 0.70  # weaker signals
    else:
        # Overs: generally less reliable, use conservative pricing
        if score_pct >= 1.0:
            prob = 0.90  # line already hit
        elif score_pct >= 0.90:
            prob = 0.80
        else:
            prob = 0.75

    # Limit price = probability minus safety margin
    # Margin scales: 3 cents for strong signals, 8 cents for weak
    margin = max(0.03, 0.08 - 0.25 * (prob - 0.70))
    limit_price = round(prob - margin, 2)
    stop_loss = round(max(0.01, limit_price - 0.12), 2)

    details["limit_price"] = limit_price
    details["stop_loss_price"] = stop_loss
    details["order_size_usd"] = 10.0

    # Enable live trading ONLY for clinched overs: score strictly past the
    # line (with .5 lines, combined >= line + 0.5 means the over has already
    # won — resolution risk only). score_pct in [0.95, 1.0) was previously
    # enabled here but is a 74-80% situation, not a certainty.
    if side == "over" and score_pct > 1.0:
        details["is_live"] = True
        details["est_win_prob"] = 0.997  # not 1.0 — feed errors happen
        details["est_games"] = 10_000
    # Don't enable under signals via enrichment — only config variants go live.
    # The enrichment was enabling weak early signals (score60/65 with 25% remaining)
    # that have ~53% WR. Only the config-specified variants are proven.


# ---------------------------------------------------------------------------
# Kambi REST poller
# ---------------------------------------------------------------------------


async def kambi_poller(
    client: KambiClient,
    store: StateStore,
    queue: asyncio.Queue[PriceUpdate],
    trend_engine: TrendSignalEngine,
    signal_queue: asyncio.Queue[Signal],
    poly_client: PolymarketClient | None = None,
    ml_engine: MoneylineSignalEngine | None = None,
    hockey_coordinator: HockeySignalCoordinator | None = None,
    football_coordinator: FootballSignalCoordinator | None = None,
    clinch_engine: ClinchSignalEngine | None = None,
    interval: float = 10.0,
) -> None:
    """Poll Kambi for live basketball, hockey, and football events on a timer.

    Every ``interval`` seconds:
    1. Fetch live basketball events.
    2. For each event, fetch bet offers.
    3. For each bet offer outcome, check for a matching token in store.
    4. Compute implied_prob from odds_decimal.
    5. Insert price_snapshot with source='kambi'.
    6. Build PriceUpdate and put on price_queue.
    7. Insert game_state from live_data.
    8. Evaluate trend-based totals signals.
    """
    while True:
        try:
            basketball_events = await client.get_live_basketball_events()
            hockey_events = (
                await client.get_live_hockey_events()
                if hockey_coordinator is not None
                else []
            )
            football_events = (
                await client.get_live_football_events()
                if football_coordinator is not None
                else []
            )
            events = basketball_events + hockey_events + football_events
            logger.debug(
                "Kambi poller: found %d live events (basketball=%d, hockey=%d, football=%d)",
                len(events), len(basketball_events), len(hockey_events), len(football_events),
            )

            # Pre-fetch active markets once per cycle (not per event)
            active_markets = await store.get_all_active_markets()
            kambi_market_index = {
                m["kambi_event_id"]: m for m in active_markets if m.get("kambi_event_id")
            }

            for raw_event in events:
                parsed = parse_kambi_event(raw_event)
                event_id = parsed.get("event_id")
                if event_id is None:
                    continue

                market = kambi_market_index.get(event_id)
                if market is None:
                    logger.debug("No market found for Kambi event %s, skipping", event_id)
                    continue

                market_id = market["id"]

                # Update market status to 'live' if it isn't already
                if market.get("status") != "live":
                    await store.update_market_status(market_id, "live")

                # Use bet_offers already parsed from the listView response
                bet_offers = parsed.get("bet_offers", [])

                # Get all tokens for this market
                tokens = await store.get_tokens_for_market(market_id)

                snapshot_rows: list[dict] = []
                now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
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
                            if _kambi_outcome_matches_token(offer, outcome, token, market):
                                snapshot_rows.append({
                                    "token_id": token["id"],
                                    "source": "kambi",
                                    "implied_probability": implied_prob,
                                    "mid_price": implied_prob,
                                    "raw_odds": str(odds_decimal),
                                    "captured_at": now_str,
                                })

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

                # One commit per event, not per outcome — flushed BEFORE the
                # game-state insert and signal engines below, which read
                # these prices back via get_latest_price.
                await store.insert_price_snapshots(snapshot_rows)

                # Insert game state if live data is available
                live_data = parsed.get("live_data")
                if live_data:
                    game_state_dict = {
                        "period": live_data.get("period"),
                        "home_score": live_data.get("home_score"),
                        "away_score": live_data.get("away_score"),
                        "clock_minutes": live_data.get("clock_minutes"),
                        "clock_seconds": live_data.get("clock_seconds"),
                        "clock_running": live_data.get("clock_running", False),
                    }
                    await store.insert_game_state(
                        market_id=market_id,
                        period=game_state_dict["period"],
                        home_score=game_state_dict["home_score"],
                        away_score=game_state_dict["away_score"],
                        game_clock_minutes=game_state_dict["clock_minutes"],
                        game_clock_seconds=game_state_dict["clock_seconds"],
                        clock_running=int(game_state_dict["clock_running"]),
                        is_live=1,
                    )

                    # Route to sport-specific signal engines
                    market_league = (market or {}).get("league", "nba")

                    if market_league == "nhl" and hockey_coordinator is not None:
                        # NHL: use unified hockey coordinator
                        hockey_signals = await hockey_coordinator.evaluate_game_state(
                            market_id, game_state_dict, store,
                        )
                        for sig in hockey_signals:
                            market_info = market or {}
                            home = market_info.get("home_team_canonical", "?")
                            away = market_info.get("away_team_canonical", "?")
                            details = sig.details
                            logger.warning(
                                "HOCKEY SIGNAL | %s vs %s | %s | %s %.1f | "
                                "Score: %d-%d | Limit: $%.2f | Poly YES: $%.2f",
                                home, away,
                                sig.signal_type,
                                details.get("side", "?").upper(),
                                details.get("line", 0),
                                details.get("home_score", 0),
                                details.get("away_score", 0),
                                details.get("limit_price", 0),
                                details.get("poly_yes_at_signal", 0),
                            )
                            try:
                                signal_queue.put_nowait(sig)
                            except asyncio.QueueFull:
                                logger.warning(
                                    "signal_queue full — dropping hockey signal for token %d",
                                    sig.token_id,
                                )

                            # Spawn delayed book capture (3s delay, simulate fills)
                            if poly_client is not None:
                                token = await store.get_token(sig.token_id)
                                sig_side = details.get("side", "over")
                                if sig_side in ("over", "moneyline"):
                                    clob_tid = (token or {}).get("clob_token_id_yes")
                                else:
                                    clob_tid = (token or {}).get("clob_token_id_no")
                                if clob_tid:
                                    cursor = await store.db.execute(
                                        "SELECT id FROM signals "
                                        "WHERE token_id = ? AND signal_type = ? "
                                        "ORDER BY id DESC LIMIT 1",
                                        (sig.token_id, sig.signal_type),
                                    )
                                    row = await cursor.fetchone()
                                    if row:
                                        _spawn_tracked(
                                            delayed_book_capture(
                                                poly_client, store, sig,
                                                row[0], clob_tid,
                                            )
                                        )
                        # Skip basketball engines for NHL markets
                        continue

                    if market_league in _FOOTBALL_LEAGUES and football_coordinator is not None:
                        # Football: use unified football coordinator
                        fb_signals = await football_coordinator.evaluate_game_state(
                            market_id, game_state_dict, store,
                        )
                        for sig in fb_signals:
                            market_info = market or {}
                            home = market_info.get("home_team_canonical", "?")
                            away = market_info.get("away_team_canonical", "?")
                            details = sig.details
                            logger.warning(
                                "FOOTBALL SIGNAL | %s | %s vs %s | %s | %s %.1f | "
                                "Score: %d-%d | Limit: $%.2f | Poly YES: $%.2f",
                                market_league.upper(),
                                home, away,
                                sig.signal_type,
                                details.get("side", "?").upper(),
                                details.get("line", 0),
                                details.get("home_score", 0),
                                details.get("away_score", 0),
                                details.get("limit_price", 0),
                                details.get("poly_yes_at_signal", 0),
                            )
                            try:
                                signal_queue.put_nowait(sig)
                            except asyncio.QueueFull:
                                logger.warning(
                                    "signal_queue full — dropping football signal for token %d",
                                    sig.token_id,
                                )

                            # Spawn delayed book capture
                            if poly_client is not None:
                                token = await store.get_token(sig.token_id)
                                sig_side = details.get("side", "over")
                                if sig_side in ("over", "moneyline"):
                                    clob_tid = (token or {}).get("clob_token_id_yes")
                                else:
                                    clob_tid = (token or {}).get("clob_token_id_no")
                                if clob_tid:
                                    cursor = await store.db.execute(
                                        "SELECT id FROM signals "
                                        "WHERE token_id = ? AND signal_type = ? "
                                        "ORDER BY id DESC LIMIT 1",
                                        (sig.token_id, sig.signal_type),
                                    )
                                    row = await cursor.fetchone()
                                    if row:
                                        _spawn_tracked(
                                            delayed_book_capture(
                                                poly_client, store, sig,
                                                row[0], clob_tid,
                                            )
                                        )
                        continue

                    # Basketball: existing trend + moneyline engines
                    # Enrich with pricing (basketball signals don't have pricing set)
                    trend_signals_raw = await trend_engine.evaluate_game_state(
                        market_id, game_state_dict, store, league=market_league,
                    )
                    trend_signals = []
                    for sig in trend_signals_raw:
                        _enrich_basketball_signal(sig)
                        trend_signals.append(sig)
                    for sig in trend_signals:
                        market_info = market or {}
                        league_label = market_info.get("league", "?").upper()
                        home = market_info.get("home_team_canonical", "?")
                        away = market_info.get("away_team_canonical", "?")
                        details = sig.details
                        logger.warning(
                            "TREND SIGNAL | %s | %s vs %s | %s | %s Over %.1f | "
                            "Score: %.0f%% | Remaining: %.0f%% | Poly YES: $%.2f",
                            league_label,
                            home,
                            away,
                            details.get("variant", "?"),
                            details.get("market_type", "total").upper(),
                            details.get("line", 0),
                            details.get("score_pct", 0) * 100,
                            details.get("game_remaining_pct", 0) * 100,
                            details.get("poly_yes_at_signal", 0),
                        )
                        try:
                            signal_queue.put_nowait(sig)
                        except asyncio.QueueFull:
                            logger.warning(
                                "signal_queue full — dropping trend signal for token %d",
                                sig.token_id,
                            )

                        # Spawn delayed book capture (fire-and-forget)
                        if poly_client is not None:
                            token = await store.get_token(sig.token_id)
                            clob_tid = (token or {}).get("clob_token_id_yes")
                            if clob_tid:
                                # Get signal_id: most recent signal for this token + type
                                cursor = await store.db.execute(
                                    "SELECT id FROM signals "
                                    "WHERE token_id = ? AND signal_type = ? "
                                    "ORDER BY id DESC LIMIT 1",
                                    (sig.token_id, sig.signal_type),
                                )
                                row = await cursor.fetchone()
                                if row:
                                    _spawn_tracked(
                                        delayed_book_capture(
                                            poly_client, store, sig,
                                            row[0], clob_tid,
                                        )
                                    )

                    # Clinch sniper: totals line mathematically clinched —
                    # queue immediately, the EV taker path sizes to the book
                    if clinch_engine is not None:
                        clinch_signals = await clinch_engine.evaluate_game_state(
                            market_id, game_state_dict, store, league=market_league,
                        )
                        for sig in clinch_signals:
                            try:
                                signal_queue.put_nowait(sig)
                            except asyncio.QueueFull:
                                logger.warning(
                                    "signal_queue full — dropping clinch signal "
                                    "for token %d",
                                    sig.token_id,
                                )

                    # Evaluate moneyline lead signals
                    if ml_engine is not None:
                        ml_signals_raw = await ml_engine.evaluate_game_state(
                            market_id, game_state_dict, store, league=market_league,
                        )
                        for sig in ml_signals_raw:
                            _enrich_basketball_signal(sig)
                        for sig in ml_signals_raw:
                            market_info = market or {}
                            league_label = market_info.get("league", "?").upper()
                            home = market_info.get("home_team_canonical", "?")
                            away = market_info.get("away_team_canonical", "?")
                            details = sig.details
                            logger.warning(
                                "MONEYLINE SIGNAL | %s | %s vs %s | %s | "
                                "%s leads by %d | Score: %d-%d | "
                                "Remaining: %.0f%% | Poly YES: $%.2f",
                                league_label,
                                home,
                                away,
                                details.get("variant", "?"),
                                details.get("leading_team", "?").upper(),
                                details.get("lead", 0),
                                details.get("home_score", 0),
                                details.get("away_score", 0),
                                details.get("game_remaining_pct", 0) * 100,
                                details.get("poly_yes_at_signal", 0),
                            )
                            try:
                                signal_queue.put_nowait(sig)
                            except asyncio.QueueFull:
                                logger.warning(
                                    "signal_queue full — dropping moneyline signal for token %d",
                                    sig.token_id,
                                )

                            # Spawn delayed book capture for the leading team's side
                            if poly_client is not None:
                                token = await store.get_token(sig.token_id)
                                if token:
                                    ml_leading = sig.details.get("leading_team")
                                    # Token row is ground truth; signal
                                    # details may predate YES resolution.
                                    yes_canonical = (
                                        token.get("outcome_yes_canonical")
                                        or sig.details.get("outcome_yes_canonical")
                                    )
                                    # Resolve leading canonical team
                                    ml_home = (market or {}).get("home_team_canonical")
                                    ml_away = (market or {}).get("away_team_canonical")
                                    leading_canonical = (
                                        ml_home if ml_leading == "home" else ml_away
                                    )
                                    if not yes_canonical:
                                        # YES side unresolved — capturing the
                                        # NO book by default records the
                                        # WRONG side's liquidity for fill
                                        # calibration. Skip instead.
                                        clob_tid = None
                                    elif leading_canonical == yes_canonical:
                                        clob_tid = token.get("clob_token_id_yes")
                                    else:
                                        clob_tid = token.get("clob_token_id_no")
                                    if clob_tid:
                                        cursor = await store.db.execute(
                                            "SELECT id FROM signals "
                                            "WHERE token_id = ? AND signal_type = ? "
                                            "ORDER BY id DESC LIMIT 1",
                                            (sig.token_id, sig.signal_type),
                                        )
                                        row = await cursor.fetchone()
                                        if row:
                                            _spawn_tracked(
                                                delayed_book_capture(
                                                    poly_client, store, sig,
                                                    row[0], clob_tid,
                                                )
                                            )

        except Exception:
            logger.exception("Kambi poller error")

        if interval <= 0:
            return
        await asyncio.sleep(interval)


# ---------------------------------------------------------------------------
# Delayed book capture
# ---------------------------------------------------------------------------


# Limit concurrent book captures to avoid request storms
_CAPTURE_SEMAPHORE = asyncio.Semaphore(5)


# Capture the book at signal time, after Polymarket's ~2s taker matching
# delay, and a few seconds later. A taker order placed at t=0 fills against
# the t≈2s book, not the t=0 book — comparing the snapshots measures how
# much edge actually survives the lag (and calibrates taker_margin).
BOOK_CAPTURE_DELAYS = (0.0, 2.0, 5.0)


async def delayed_book_capture(
    poly_client: PolymarketClient,
    store: StateStore,
    signal: Signal,
    signal_id: int,
    clob_token_id: str,
    delays: tuple[float, ...] = BOOK_CAPTURE_DELAYS,
) -> None:
    """Fire-and-forget: capture the order book at each delay offset."""
    start = asyncio.get_running_loop().time()
    for delay in delays:
        try:
            remaining = delay - (asyncio.get_running_loop().time() - start)
            if remaining > 0:
                await asyncio.sleep(remaining)
            async with _CAPTURE_SEMAPHORE:
                books = await poly_client.get_order_books([clob_token_id])
            if not books:
                logger.warning(
                    "No order book returned for %s at +%.1fs", clob_token_id, delay,
                )
                continue

            book = books[0]
            bids = book.get("bids", [])
            asks = book.get("asks", [])

            best_bid = max(float(b["price"]) for b in bids) if bids else None
            best_ask = min(float(a["price"]) for a in asks) if asks else None
            mid = book.get("mid_price")

            fills = simulate_fills(asks)

            await store.insert_book_snapshot(
                signal_id=signal_id,
                token_id=signal.token_id,
                clob_token_id=clob_token_id,
                delay_seconds=delay,
                best_bid=best_bid,
                best_ask=best_ask,
                mid_price=mid,
                bid_count=len(bids),
                ask_count=len(asks),
                bids_json=json.dumps(bids),
                asks_json=json.dumps(asks),
                fills_json=json.dumps(fills),
            )

            fill_summary = ", ".join(
                f"${f['tier_usd']}→{f['shares']:.0f}sh@{f['avg_price']:.3f}"
                for f in fills[:4]  # first 4 tiers for brevity
            )
            logger.info(
                "BOOK CAPTURE +%.0fs | token %d | signal %d | ask=%.3f | %s",
                delay, signal.token_id, signal_id, best_ask or 0, fill_summary,
            )
        except Exception:
            logger.exception(
                "delayed_book_capture failed for signal %d, token %d at +%.1fs",
                signal_id, signal.token_id, delay,
            )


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
    1. Fetch NBA, NCAAB, and NHL events from Polymarket.
    2. Fetch NBA, NCAAB, and NHL events from Kambi.
    3. Run matcher.match_and_persist() to upsert new markets and tokens.
    4. Fetch CLOB order books for all active tokens and insert price_snapshots.
    5. Build PriceUpdates and put on queue.
    """
    while True:
        try:
            # Fetch events from both platforms (stagger to avoid 429s)
            poly_nba = await poly_client.get_nba_events()
            await asyncio.sleep(0.5)
            poly_ncaab = await poly_client.get_ncaab_events()
            await asyncio.sleep(0.5)
            poly_nhl = await poly_client.get_nhl_events()
            await asyncio.sleep(0.5)
            # Football leagues — fetch from both platforms and match
            _FOOTBALL_FETCH = [
                ("premier_league", "get_epl_events", "get_epl_events"),
                ("la_liga", "get_laliga_events", "get_laliga_events"),
                ("bundesliga", "get_bundesliga_events", "get_bundesliga_events"),
                ("serie_a", "get_seriea_events", "get_seriea_events"),
                ("ligue_1", "get_ligue1_events", "get_ligue1_events"),
                ("mls", "get_mls_events", "get_mls_events"),
                ("liga_mx", "get_ligamx_events", "get_ligamx_events"),
                ("super_lig", "get_turkish_events", "get_turkish_events"),
                ("eredivisie", "get_eredivisie_events", "get_eredivisie_events"),
                ("primeira_liga", "get_portuguese_events", "get_portuguese_events"),
                ("superliga", "get_danish_events", "get_danish_events"),
                ("serie_a_brazil", "get_brazilian_events", "get_brazilian_events"),
                ("saudi_pro_league", "get_saudi_events", "get_saudi_events"),
            ]

            poly_football_total = 0
            kambi_football_total = 0
            football_all_results: list[dict] = []
            football_all_kambi_parsed: list[dict] = []

            for league_name, poly_method, kambi_method in _FOOTBALL_FETCH:
                try:
                    # Stagger requests to avoid 429 rate limits
                    await asyncio.sleep(1.0)
                    poly_events = await getattr(poly_client, poly_method)()
                    await asyncio.sleep(0.5)
                    kambi_events = await getattr(kambi_client, kambi_method)()
                    poly_football_total += len(poly_events)
                    kambi_football_total += len(kambi_events)

                    poly_parsed = [parse_event(e) for e in poly_events]
                    kambi_parsed = [parse_kambi_event(e) for e in kambi_events]
                    football_all_kambi_parsed.extend(kambi_parsed)

                    results = await matcher.match_and_persist(
                        poly_parsed, kambi_parsed, league_name,
                    )
                    football_all_results.extend(results)
                except Exception:
                    # WARNING, not debug: a league silently vanishing from
                    # discovery for weeks is otherwise invisible.
                    logger.warning(
                        "Discovery: %s fetch/match failed, skipping this cycle",
                        league_name, exc_info=True,
                    )

            await asyncio.sleep(0.5)
            kambi_nba = await kambi_client.get_nba_events()
            await asyncio.sleep(0.5)
            kambi_ncaab = await kambi_client.get_ncaab_events()
            await asyncio.sleep(0.5)
            kambi_nhl = await kambi_client.get_nhl_events()

            logger.info(
                "Discovery fetch: Poly %d NBA + %d CBB + %d NHL + %d football, "
                "Kambi %d NBA + %d CBB + %d NHL + %d football",
                len(poly_nba), len(poly_ncaab), len(poly_nhl), poly_football_total,
                len(kambi_nba), len(kambi_ncaab), len(kambi_nhl), kambi_football_total,
            )

            # Parse core sports
            poly_nba_parsed = [parse_event(e) for e in poly_nba]
            poly_ncaab_parsed = [parse_event(e) for e in poly_ncaab]
            poly_nhl_parsed = [parse_event(e) for e in poly_nhl]

            kambi_nba_parsed = [parse_kambi_event(e) for e in kambi_nba]
            kambi_ncaab_parsed = [parse_kambi_event(e) for e in kambi_ncaab]
            kambi_nhl_parsed = [parse_kambi_event(e) for e in kambi_nhl]

            # Match core sports — one league's bad event (missing
            # start_time, malformed market) must not abort the others.
            async def _safe_match(poly_parsed, kambi_parsed, league_name):
                try:
                    return await matcher.match_and_persist(
                        poly_parsed, kambi_parsed, league_name,
                    )
                except Exception:
                    logger.warning(
                        "Discovery: matching failed for %s this cycle",
                        league_name, exc_info=True,
                    )
                    return []

            nba_results = await _safe_match(poly_nba_parsed, kambi_nba_parsed, "nba")
            ncaab_results = await _safe_match(
                poly_ncaab_parsed, kambi_ncaab_parsed, "ncaab"
            )
            nhl_results = await _safe_match(
                poly_nhl_parsed, kambi_nhl_parsed, "nhl"
            )

            football_matched = len(football_all_results)
            total_matched = len(nba_results) + len(ncaab_results) + len(nhl_results) + football_matched
            logger.info(
                "Discovery: matched %d games (%d NBA, %d NCAAB, %d NHL, %d football)",
                total_matched, len(nba_results), len(ncaab_results),
                len(nhl_results), football_matched,
            )

            # Warn when a league has events but zero matches
            if len(poly_ncaab_parsed) > 0 and len(ncaab_results) == 0:
                logger.warning(
                    "NCAAB: 0 matches from %d Poly + %d Kambi events — "
                    "check team registry coverage",
                    len(poly_ncaab_parsed), len(kambi_ncaab_parsed),
                )
            if len(poly_nhl_parsed) > 0 and len(nhl_results) == 0:
                logger.warning(
                    "NHL: 0 matches from %d Poly + %d Kambi events — "
                    "check team registry coverage",
                    len(poly_nhl_parsed), len(kambi_nhl_parsed),
                )

            # Expire stale markets (games that started 6+ hours ago)
            expired = await store.expire_stale_markets(hours_past=6.0)
            if expired:
                logger.info("Expired %d stale markets", expired)

            # Store Kambi prices from matched bet offers
            all_results = (nba_results + ncaab_results + nhl_results
                          + football_all_results)
            all_kambi_parsed = (kambi_nba_parsed + kambi_ncaab_parsed + kambi_nhl_parsed
                               + football_all_kambi_parsed)
            await _store_kambi_prices_from_matches(
                all_results, all_kambi_parsed,
                store, queue,
            )

            # Fetch order books for all active tokens
            active_markets = await store.get_all_active_markets()
            all_clob_ids: list[tuple[int, str]] = []  # (db_token_id, clob_token_id)

            for market in active_markets:
                tokens = await store.get_tokens_for_market(market["id"])
                for token in tokens:
                    yes_id = token.get("clob_token_id_yes")
                    if yes_id:
                        all_clob_ids.append((token["id"], yes_id))
                    # Moneyline: also fetch the NO-side book so we have
                    # real pricing for both teams
                    if token.get("sports_market_type") == "moneyline":
                        no_id = token.get("clob_token_id_no")
                        if no_id:
                            all_clob_ids.append((token["id"], no_id))

            if all_clob_ids:
                # Batch fetch order books (CLOB API)
                clob_ids = [cid for _, cid in all_clob_ids]
                db_id_map = {cid: db_id for db_id, cid in all_clob_ids}

                # Build a set of NO-side clob token IDs so we can tag
                # their price snapshots with source="polymarket_no"
                no_side_clob_ids: set[str] = set()
                for mkt in active_markets:
                    toks = await store.get_tokens_for_market(mkt["id"])
                    for tk in toks:
                        if tk.get("sports_market_type") == "moneyline":
                            nid = tk.get("clob_token_id_no")
                            if nid:
                                no_side_clob_ids.add(nid)

                try:
                    # Batch in chunks of 20 to avoid "Payload exceeds the limit"
                    books = []
                    for i in range(0, len(clob_ids), 20):
                        batch = clob_ids[i:i + 20]
                        batch_books = await poly_client.get_order_books(batch)
                        books.extend(batch_books)
                        if i + 20 < len(clob_ids):
                            await asyncio.sleep(0.3)
                    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                    for book in books:
                        clob_tid = book.get("token_id")
                        db_tid = db_id_map.get(clob_tid)
                        if db_tid is None:
                            continue

                        mid = book.get("mid_price")
                        if mid is None:
                            continue

                        # Extract best bid/ask from order book
                        # CLOB returns bids ascending and asks descending
                        bids = book.get("bids", [])
                        asks = book.get("asks", [])
                        best_bid = max(float(b["price"]) for b in bids) if bids else None
                        best_ask = min(float(a["price"]) for a in asks) if asks else None

                        # Skip illiquid books — a spread > 0.40 means no
                        # real price discovery (e.g. bid=0.01, ask=0.99).
                        if best_bid is not None and best_ask is not None:
                            spread = best_ask - best_bid
                            if spread > 0.40:
                                logger.debug(
                                    "Skipping illiquid book for token %d (bid=%.2f ask=%.2f spread=%.2f)",
                                    db_tid, best_bid, best_ask, spread,
                                )
                                continue

                        # Tag NO-side moneyline snapshots distinctly
                        snap_source = (
                            "polymarket_no"
                            if clob_tid in no_side_clob_ids
                            else "polymarket"
                        )

                        await store.insert_price_snapshot(
                            token_id=db_tid,
                            source=snap_source,
                            bid_price=best_bid,
                            ask_price=best_ask,
                            mid_price=mid,
                            implied_probability=mid,
                            captured_at=now_str,
                        )

                        price_update = PriceUpdate(
                            token_id=db_tid,
                            source=snap_source,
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

            # Log game state summary
            await _log_game_summary(store)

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
    store: StateStore,
) -> None:
    """Drain the price queue to prevent backpressure.

    Price-based edge signals are disabled — only score-condition signals
    (produced by ScoreSignalEngine in the kambi_poller) drive orders.
    This consumer simply keeps the queue flowing.
    """
    while True:
        await price_queue.get()
        try:
            # Just drain — no evaluation, no logging.
            pass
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
    poly_client: PolymarketClient | None = None,
) -> None:
    """Consume Signals and execute orders for actionable ones.

    For each actionable signal:
    - Fetch token from store to get clob_token_id_yes/no.
    - Build OrderRequest (BUY YES if positive edge, BUY NO if negative).
    - Call manager.execute().
    - Mark signal as acted_on in store.
    """
    # Signal type prefixes for each risk category (used for DB-based counting)
    _CATEGORY_PREFIXES: dict[str, list[str]] = {
        "moneyline": ["moneyline_", "hockey_ml_", "fb_ml_"],
        "totals": [
            "trend_over_", "trend_under_", "clinch_over",
            "hockey_trend_", "fb_trend_",
            "spec_", "fb_spec_", "fb_clinch_",
            "ot_guarantee_", "score_lock_",
            "tied_floor_", "near_ot_", "reg_clinch_",
        ],
        # Empty would make get_live_order_count_by_signal_prefixes return 0
        # and the 'other' cap could never trigger
        "other": ["arb_opportunity", "price_divergence"],
    }

    # Per-token dedup: 1 live order per token per session (and separately
    # 1 dry-run log per token). Prevents 14 moneyline orders on the same
    # outcome or 11 unders on the same line — without a dry-run grid
    # variant blocking a later live clinch on the same token.
    _tokens_ordered: set[int] = set()
    _tokens_dry_logged: set[int] = set()

    while True:
        signal = await signal_queue.get()
        try:
            if not signal.is_actionable:
                continue

            # Skip exit signals
            if signal.signal_type.startswith("fb_spike_exit"):
                continue

            # Per-token dedup. LIVE orders: one per token per session (plus
            # the DB check below across restarts). Dry-run data-gathering
            # orders use their own set so an early dry-run grid variant
            # never blocks a later LIVE signal (e.g. the clinch sniper) on
            # the same token.
            is_live_intent = bool(signal.details.get("is_live")) and not config.dry_run
            if is_live_intent:
                if signal.token_id in _tokens_ordered:
                    continue
            elif signal.token_id in _tokens_dry_logged:
                continue

            token = await store.get_token(signal.token_id)
            if token is None:
                logger.warning("Token %d not found in store, skipping signal", signal.token_id)
                continue

            # Extract per-variant config from signal details
            details = signal.details
            variant_size = details.get("order_size_usd", 0.0)
            variant_is_live = details.get("is_live", False)
            variant_limit = details.get("limit_price", 0.0)
            variant_stop = details.get("stop_loss_price", 0.0)

            # HARD GATE: ARB_DRY_RUN=true overrides every per-variant and
            # per-engine is_live flag. No engine may trade real money when
            # the operator asked for a dry run.
            if config.dry_run:
                variant_is_live = False

            # Per-sport kill switches — hockey/football engines hard-code
            # is_live in their enrichment, so this is the operator's lever
            # to disable one sport without halting everything.
            sig_t = signal.signal_type
            if variant_is_live and sig_t.startswith(
                ("hockey_", "ot_guarantee_", "score_lock_", "tied_floor_",
                 "near_ot_", "reg_clinch_", "spec_")
            ) and not config.hockey_live:
                variant_is_live = False
            if variant_is_live and sig_t.startswith("fb_") and not config.football_live:
                variant_is_live = False
            if variant_is_live and sig_t.startswith(
                ("trend_", "clinch_", "moneyline_", "score_condition")
            ) and not config.basketball_live:
                variant_is_live = False

            order_size = variant_size if variant_size > 0 else 5.0  # default $5 per order
            mode_label = "LIVE" if variant_is_live else "DRY-RUN"

            # Determine direction based on signal type
            if signal.signal_type.startswith("moneyline_"):
                # Moneyline signal: bet on the leading team
                leading_team = details.get("leading_team")  # "home" or "away"
                # Read YES canonical from the TOKEN row (ground truth),
                # not from signal details (which may be None if token wasn't
                # fully resolved when the signal was created)
                yes_canonical = token.get("outcome_yes_canonical")
                if not yes_canonical:
                    yes_canonical = details.get("outcome_yes_canonical")

                # Resolve which canonical team is leading
                market = await store.get_market(token["market_id"])
                home_canonical = (market or {}).get("home_team_canonical")
                away_canonical = (market or {}).get("away_team_canonical")
                leading_canonical = (
                    home_canonical if leading_team == "home" else away_canonical
                )

                if not yes_canonical:
                    # Cannot determine which side to bet — skip
                    logger.warning(
                        "ML: skipping token %d — outcome_yes_canonical unknown",
                        signal.token_id,
                    )
                    continue

                if leading_canonical == yes_canonical:
                    clob_token_id = token["clob_token_id_yes"]
                    price = signal.poly_yes_price if signal.poly_yes_price > 0 else 0.50
                else:
                    clob_token_id = token["clob_token_id_no"]
                    price = signal.poly_no_price if signal.poly_no_price > 0 else 0.50
                side = "BUY"
            elif signal.signal_type.startswith(("trend_over_", "clinch_over")):
                # Trend over / clinched over: buy YES at captured price
                clob_token_id = token["clob_token_id_yes"]
                side = "BUY"
                price = signal.poly_yes_price if signal.poly_yes_price > 0 else 0.50
            elif signal.signal_type.startswith("trend_under_"):
                # Trend under signal: buy NO at captured Polymarket NO price
                clob_token_id = token["clob_token_id_no"]
                side = "BUY"
                price = signal.poly_no_price if signal.poly_no_price > 0 else 0.50
            elif signal.signal_type.startswith(
                ("ot_guarantee_", "score_lock_", "reg_clinch_",
                 "spec_", "hockey_trend_", "tied_floor_", "near_ot_",
                 "fb_clinch_", "fb_spec_", "fb_trend_")
            ):
                # Hockey totals signal: over → buy YES, under → buy NO
                sig_side = details.get("side", "over")
                if sig_side == "over":
                    clob_token_id = token["clob_token_id_yes"]
                    price = signal.poly_yes_price if signal.poly_yes_price > 0 else 0.50
                else:
                    clob_token_id = token["clob_token_id_no"]
                    price = signal.poly_no_price if signal.poly_no_price > 0 else 0.50
                side = "BUY"
            elif signal.signal_type.startswith(("hockey_ml_", "fb_ml_")):
                # Hockey/football moneyline: bet on leading team
                leading_team = details.get("leading_team")
                yes_canonical = token.get("outcome_yes_canonical")
                market = await store.get_market(token["market_id"])
                home_canonical = (market or {}).get("home_team_canonical")
                away_canonical = (market or {}).get("away_team_canonical")
                leading_canonical = (
                    home_canonical if leading_team == "home" else away_canonical
                )
                if not yes_canonical:
                    logger.warning(
                        "ML: skipping token %d — outcome_yes_canonical unknown",
                        signal.token_id,
                    )
                    continue
                if leading_canonical == yes_canonical:
                    clob_token_id = token["clob_token_id_yes"]
                    price = signal.poly_yes_price if signal.poly_yes_price > 0 else 0.50
                else:
                    clob_token_id = token["clob_token_id_no"]
                    price = signal.poly_no_price if signal.poly_no_price > 0 else 0.50
                side = "BUY"
            elif signal.edge_pct > 0:
                clob_token_id = token["clob_token_id_yes"]
                side = "BUY"
                price = signal.poly_yes_price
            else:
                clob_token_id = token["clob_token_id_no"]
                side = "BUY"
                price = signal.poly_no_price

            # Apply limit price: use the enriched limit_price as the order price
            # when available. The limit_price is derived from win probability
            # with a safety margin — it's what we SHOULD pay, not what the
            # market currently shows. If no limit set, use the captured market price.
            if variant_limit > 0:
                price = variant_limit

            # Find the exact DB row for this signal (token + type), so the
            # order links to the signal that actually produced it.
            signal_id = await store.get_signal_id_for_action(
                signal.token_id, signal.signal_type,
            )
            if signal_id is None:
                logger.warning(
                    "No DB signal found for token %d type %s, skipping",
                    signal.token_id, signal.signal_type,
                )
                continue

            # Risk limit check for live orders — per-category limits
            # prevent one signal type from consuming all slots
            if variant_is_live:
                # Restart-safe dedup: a live BUY for this token already in
                # the DB (this session or a previous one) blocks a second.
                if await store.has_live_buy_order_for_token(signal.token_id):
                    logger.info(
                        "Dedup: live BUY already exists for token %d — skipping",
                        signal.token_id,
                    )
                    _tokens_ordered.add(signal.token_id)
                    continue

            if variant_is_live:
                # Game-state freshness gate: never trade real money on a
                # stale Kambi feed. A stuck score looks exactly like a
                # "deterministic" winning condition.
                game_state = await store.get_latest_game_state(token["market_id"])
                max_age = max(30.0, config.kambi_poll_interval * 3)
                if game_state is None or not is_fresh(
                    {"captured_at": game_state.get("captured_at", "1970-01-01 00:00:00")},
                    max_age,
                ):
                    logger.warning(
                        "RISK: game state for market %d is stale/missing, "
                        "downgrading order to dry-run",
                        token["market_id"],
                    )
                    variant_is_live = False
                    mode_label = "DRY-RUN (stale feed)"

            if variant_is_live:
                exposure = await store.get_daily_exposure()
                if exposure + order_size > config.max_daily_exposure_usd:
                    logger.warning(
                        "RISK: daily exposure $%.2f + $%.2f > limit $%.2f, downgrading to dry-run",
                        exposure, order_size, config.max_daily_exposure_usd,
                    )
                    variant_is_live = False
                    mode_label = "DRY-RUN (risk cap)"

            if variant_is_live:
                # Per-game cap: all variants firing on one game are perfectly
                # correlated — one bad game must not stack losses.
                game_exposure = await store.get_market_exposure(token["market_id"])
                if game_exposure + order_size > config.max_game_exposure_usd:
                    logger.warning(
                        "RISK: game exposure $%.2f + $%.2f > cap $%.2f for "
                        "market %d, downgrading to dry-run",
                        game_exposure, order_size,
                        config.max_game_exposure_usd, token["market_id"],
                    )
                    variant_is_live = False
                    mode_label = "DRY-RUN (game cap)"

                # Per-category live order limits
                if variant_is_live:
                    sig_type = signal.signal_type
                    if sig_type.startswith(("moneyline_", "hockey_ml_", "fb_ml_")):
                        category = "moneyline"
                    elif sig_type.startswith((
                        "trend_over_", "trend_under_", "clinch_over",
                        "hockey_trend_", "fb_trend_",
                        "spec_", "fb_spec_", "fb_clinch_",
                        "ot_guarantee_", "score_lock_",
                        "tied_floor_", "near_ot_", "reg_clinch_",
                    )):
                        category = "totals"
                    else:
                        category = "other"

                    # Count live orders by category via DB query
                    prefixes = _CATEGORY_PREFIXES.get(category, [])
                    cat_count = await store.get_live_order_count_by_signal_prefixes(prefixes)
                    cat_limit = _CATEGORY_LIMITS.get(category, 10)
                    if cat_count >= cat_limit:
                        logger.debug(
                            "RISK: %s has %d/%d live orders, downgrading to dry-run",
                            category, cat_count, cat_limit,
                        )
                        variant_is_live = False
                        mode_label = f"DRY-RUN ({category} cap)"

                # Global cap as final safety net
                if variant_is_live:
                    live_count = await store.get_live_order_count()
                    if live_count >= config.max_concurrent_live_orders:
                        logger.warning(
                            "RISK: %d concurrent live orders >= limit %d, downgrading to dry-run",
                            live_count, config.max_concurrent_live_orders,
                        )
                        variant_is_live = False
                        mode_label = "DRY-RUN (order cap)"

            # --- Stake sizing + EV-checked taker entry ---------------------
            # When the variant carries a win-prob estimate, size the stake
            # with fractional Kelly on the Wilson lower bound and buy AT THE
            # ASK (fill-and-kill) only while ask <= p_lb - margin. Resting a
            # limit above the market fills on adverse selection — the live
            # data showed moneyline fills a median $0.58 above signal mid.
            order_type = config.order_type
            order_price = round(price, 2)
            size_shares: float | None = None

            est_p = float(details.get("est_win_prob") or 0.0)
            est_n = float(details.get("est_games") or 0.0)

            # Live signals WITHOUT a win-prob estimate (hockey/football
            # engines) still must not rest a limit and wait to be adversely
            # selected: treat the variant limit price as the EV cap — cross
            # the spread if the ask is at/below it, otherwise don't trade.
            if (
                variant_is_live
                and (est_p <= 0 or est_n <= 0)
                and variant_limit > 0
                and config.taker_entries
                and poly_client is not None
            ):
                asks = await fetch_asks(poly_client, clob_token_id)
                plan = (
                    plan_taker_buy(asks, round(variant_limit, 2), order_size)
                    if asks is not None else None
                )
                if plan is None:
                    logger.info(
                        "EV entry: no asks <= limit $%.2f for token %d (%s) "
                        "— not trading",
                        variant_limit, signal.token_id, signal.signal_type,
                    )
                    variant_is_live = False
                    mode_label = "DRY-RUN (no EV at ask)"
                else:
                    order_price = plan.price
                    size_shares = plan.shares
                    order_type = "FAK"
                    logger.warning(
                        "EV ENTRY (limit-cap) | %s | %.1f sh capped $%.3f "
                        "(avg est $%.3f, best ask $%.3f) | cost $%.2f",
                        signal.signal_type, plan.shares, plan.price,
                        plan.avg_price, plan.best_ask, plan.cost,
                    )

            if variant_is_live and est_p > 0 and est_n > 0:
                p_lb = conservative_win_prob(est_p, est_n)
                # Floor the price cap to the cent tick grid
                price_cap = int((p_lb - config.taker_margin) * 100) / 100.0

                if config.bankroll_usd > 0:
                    stake = kelly_stake(
                        config.bankroll_usd, p_lb, price_cap,
                        multiplier=config.kelly_multiplier,
                        max_stake_usd=config.max_order_size_usd,
                    )
                    if stake <= 0:
                        # Kelly says no edge at this cap (or stake below the
                        # $1 floor) — that means "bet nothing", not "bet the
                        # flat size". Record the signal dry-run for data.
                        logger.info(
                            "Kelly: zero stake for %s (p_lb=%.3f cap=$%.2f) "
                            "— not trading live",
                            signal.signal_type, p_lb, price_cap,
                        )
                        variant_is_live = False
                        mode_label = "DRY-RUN (kelly zero)"
                else:
                    stake = order_size  # Kelly disabled — flat per-variant size

                # Never exceed the remaining per-game OR per-day headroom
                # (reuse the exposures fetched by the cap gates above — no
                # order was inserted in between). The daily gate checked the
                # flat variant size; the Kelly stake can be larger.
                stake = min(stake, max(0.0, config.max_game_exposure_usd - game_exposure))
                stake = min(stake, max(0.0, config.max_daily_exposure_usd - exposure))

                if not variant_is_live:
                    pass  # kelly zero — fall through to the dry-run record
                elif config.taker_entries and poly_client is not None:
                    asks = await fetch_asks(poly_client, clob_token_id)
                    plan = (
                        plan_taker_buy(asks, price_cap, stake)
                        if asks is not None else None
                    )
                    if plan is None:
                        # The market offers nothing below our EV floor —
                        # the correct trade is no trade. Record as dry-run
                        # for data, never rest a limit above the market.
                        logger.info(
                            "EV entry: no asks <= $%.2f for token %d (%s, "
                            "p_lb=%.3f) — not trading",
                            price_cap, signal.token_id,
                            signal.signal_type, p_lb,
                        )
                        variant_is_live = False
                        mode_label = "DRY-RUN (no EV at ask)"
                    else:
                        order_price = plan.price
                        size_shares = plan.shares
                        order_type = "FAK"
                        logger.warning(
                            "EV ENTRY | %s | %.1f sh capped $%.3f (avg est "
                            "$%.3f, best ask $%.3f) | p_lb %.3f | stake $%.2f",
                            signal.signal_type, plan.shares, plan.price,
                            plan.avg_price, plan.best_ask, p_lb, plan.cost,
                        )
                else:
                    # Legacy resting-limit path, but Kelly-sized and never
                    # priced above the EV cap.
                    order_price = min(order_price, price_cap)
                    if stake > 0:
                        order_size = stake

            # Convert USD order size to number of shares.
            # py-clob-client OrderArgs.size = shares (conditional tokens),
            # NOT USD amount. shares = usd_amount / price_per_share.
            if size_shares is None:
                if order_price > 0:
                    size_shares = round(order_size / order_price, 2)
                else:
                    size_shares = round(order_size, 2)

            order_req = OrderRequest(
                signal_id=signal_id,
                token_id=signal.token_id,
                clob_token_id=clob_token_id,
                side=side,
                price=order_price,
                size=size_shares,
                order_type=order_type,
                is_live=variant_is_live,
            )

            result = await manager.execute(order_req)

            # Mark token as ordered (dedup for this session) — live and
            # dry-run tracked separately so data-gathering never blocks
            # a later live entry on the same token
            if order_req.is_live:
                _tokens_ordered.add(signal.token_id)
            else:
                _tokens_dry_logged.add(signal.token_id)

            game_label = await _describe_token(store, signal.token_id)
            token_side = "YES" if clob_token_id == token["clob_token_id_yes"] else "NO"

            # Create position record.
            # For dry-run: create immediately (no real fill to wait for).
            # For live GTD: create immediately but fill_tracker will update
            # with actual fill data when confirmed, or mark cancelled if expired.
            db_order_id = result.get("order_id")
            if db_order_id is not None:
                if not variant_is_live:
                    # Dry-run: create position record immediately
                    await store.insert_position(
                        order_id=db_order_id,
                        token_id=signal.token_id,
                        clob_token_id=clob_token_id,
                        side=token_side,
                        entry_price=order_req.price,
                        shares=order_req.size,
                        is_dry_run=1,
                        # Keep the variant stop for ALL types — the price
                        # stop-loss consumer is moneyline-specific, so
                        # zeroing it for ML (as before) made the stop dead
                        # in dry-run and skewed paper stats vs live.
                        stop_loss_price=variant_stop,
                    )
                else:
                    # Live: position created by fill_tracker when fill confirmed.
                    # But place resting sell NOW for under positions — captures
                    # intermediate profit without waiting for resolution.
                    # Data shows 70% of unders reach $0.85 after entry at $0.68.
                    _is_under = (
                        token_side == "NO"
                        and details.get("side") == "under"
                        and order_req.price <= 0.75
                    )
                    _is_basketball_or_hockey = signal.signal_type.startswith((
                        "trend_under_",
                        "spec_under_", "hockey_trend_under_",
                    ))
                    if _is_under and _is_basketball_or_hockey and variant_is_live:
                        # Resting sell at $0.85 for basketball, $0.93 for hockey
                        market_check = await store.get_market(token["market_id"])
                        league = (market_check or {}).get("league", "")
                        if league == "nhl":
                            rest_sell = 0.93  # hockey entry ~$0.85, sell at $0.93
                        else:
                            rest_sell = 0.85  # basketball entry ~$0.68, sell at $0.85

                        try:
                            await manager.create_sell_order(
                                token_id=signal.token_id,
                                clob_token_id=clob_token_id,
                                price=rest_sell,
                                size=order_req.size,
                            )
                            logger.info(
                                "RESTING SELL | %s | Under %s @ $%.2f -> sell @ $%.2f",
                                game_label, token_side, order_req.price, rest_sell,
                            )
                        except Exception:
                            logger.debug("Failed to place resting sell (non-critical)")

                # Auto-place resting SELL order for football/hockey over positions.
                # When a goal is scored the market spikes to $0.95+ instantly.
                # A resting sell at $0.95 fills on the spike with zero delay —
                # no need to detect the spike and then react.
                # Only for: YES side (overs), entry <= $0.80, live orders, totals.
                # Only place resting sell if our buy is well below sell price.
                # Need at least $0.15 margin (buy at $0.80 → sell at $0.95 = $0.15)
                _sell_target = 0.95
                _min_margin = 0.15
                _is_totals_over = (
                    token_side == "YES"
                    and details.get("side") == "over"
                    and order_req.price <= (_sell_target - _min_margin)
                    and variant_is_live
                )
                # Football only — VAR risk makes resting sells valuable.
                # Hockey doesn't need this (no VAR, goals rarely reversed).
                _is_football_totals_over = signal.signal_type.startswith((
                    "fb_spec_over", "fb_trend_over",
                ))
                if _is_totals_over and _is_football_totals_over:
                    sell_price = _sell_target
                    try:
                        await manager.create_sell_order(
                            token_id=signal.token_id,
                            clob_token_id=clob_token_id,
                            price=sell_price,
                            size=order_req.size,
                        )
                        logger.info(
                            "RESTING SELL placed | %s | %s %s @ $%.2f x %.1f | "
                            "sell @ $%.2f (auto-cashout on spike)",
                            game_label, side, token_side,
                            order_req.price, order_req.size, sell_price,
                        )
                    except Exception:
                        logger.debug(
                            "Failed to place resting sell for %s (non-critical)",
                            game_label,
                        )

            if signal.signal_type.startswith("moneyline_"):
                d = signal.details
                logger.info(
                    "%s Order: %s | %s | %s | %s leads by %d | "
                    "remaining %.0f%% | %s %s @ $%.2f x $%.0f",
                    mode_label,
                    result.get("status", "?").upper(),
                    game_label,
                    d.get("variant", "?"),
                    d.get("leading_team", "?").upper(),
                    d.get("lead", 0),
                    d.get("game_remaining_pct", 0) * 100,
                    side,
                    token_side,
                    order_req.price,
                    order_req.size,
                )
            elif signal.signal_type.startswith(("trend_over_", "trend_under_")):
                d = signal.details
                logger.info(
                    "%s Order: %s | %s | %s | score %.0f%% remaining %.0f%% | "
                    "%s %s @ $%.2f x $%.0f",
                    mode_label,
                    result.get("status", "?").upper(),
                    game_label,
                    d.get("variant", "?"),
                    d.get("score_pct", 0) * 100,
                    d.get("game_remaining_pct", 0) * 100,
                    side,
                    token_side,
                    order_req.price,
                    order_req.size,
                )
            elif signal.signal_type.startswith(
                ("ot_guarantee_", "score_lock_", "reg_clinch_",
                 "spec_", "hockey_trend_", "tied_floor_", "near_ot_",
                 "hockey_ml_", "fb_clinch_", "fb_spec_", "fb_trend_", "fb_ml_")
            ):
                d = signal.details
                logger.info(
                    "%s Order: %s | %s | %s | %s %.1f | "
                    "score %d-%d | hist %.0f%% | %s %s @ $%.2f x $%.0f",
                    mode_label,
                    result.get("status", "?").upper(),
                    game_label,
                    signal.signal_type,
                    d.get("side", "?").upper(),
                    d.get("line", 0),
                    d.get("home_score", 0),
                    d.get("away_score", 0),
                    d.get("historical_prob", 1.0) * 100,
                    side,
                    token_side,
                    order_req.price,
                    order_req.size,
                )
            else:
                logger.info(
                    "%s Order: %s | %s | %s %s @ $%.2f x $%.0f",
                    mode_label,
                    result.get("status", "?").upper(),
                    game_label,
                    side,
                    token_side,
                    order_req.price,
                    order_req.size,
                )

            # Mark signal as acted on
            await store.mark_signal_acted_on(signal_id)

        except Exception:
            logger.exception("Order consumer error for token %d", signal.token_id)
        finally:
            signal_queue.task_done()


# ---------------------------------------------------------------------------
# Position settlement
# ---------------------------------------------------------------------------

# How long after market end we keep waiting for a trustworthy final score
# before flagging the position for manual review.
UNSETTLED_GRACE_HOURS = 12.0


def _hours_since(timestamp: str | None) -> float:
    if not timestamp:
        return 0.0
    try:
        ts = datetime.fromisoformat(str(timestamp)).replace(tzinfo=timezone.utc)
    except ValueError:
        return 0.0
    return (datetime.now(timezone.utc) - ts).total_seconds() / 3600.0


async def _settle_position_on_ended_market(
    pos: dict,
    token: dict,
    market: dict,
    store: StateStore,
) -> bool:
    """Grade a position on an ended market against a validated final score.

    Returns True when the position was settled (or flagged unsettled) and
    needs no further monitoring this cycle. Returns False to keep monitoring.
    """
    final = await get_final_state(store, market)

    if final is None:
        # No trustworthy final score (feed truncated mid-game, or market was
        # timer-expired early). Never grade against a mid-game snapshot —
        # wait, then flag for manual review instead of writing off silently.
        if _hours_since(market.get("updated_at")) > UNSETTLED_GRACE_HOURS:
            logger.warning(
                "Position %d UNSETTLED: market %d ended but no final score "
                "is trustworthy — flagging for manual review",
                pos["id"], market["id"],
            )
            await store.set_position_fields(pos["id"], status="unsettled")
            return True
        return True  # wait for reconciliation; skip price-based checks

    side = pos.get("side", "YES")
    mtype = token.get("sports_market_type", "")
    line = token.get("line")

    outcome: str | None = None

    if mtype in ("total", "total goals") and line:
        final_total = (final.get("home_score") or 0) + (final.get("away_score") or 0)
        outcome = grade_totals(side, final_total, line)
    elif mtype == "total_h1" and line:
        h1 = await get_first_half_final_score(
            store, market["id"], market.get("league") or "nba",
        )
        if h1 is None:
            logger.warning(
                "Position %d UNSETTLED: total_h1 but no first-half state",
                pos["id"],
            )
            await store.set_position_fields(pos["id"], status="unsettled")
            return True
        h1_total = (h1.get("home_score") or 0) + (h1.get("away_score") or 0)
        outcome = grade_totals(side, h1_total, line)
    elif mtype == "moneyline":
        final_home = final.get("home_score") or 0
        final_away = final.get("away_score") or 0
        yes_canonical = token.get("outcome_yes_canonical")
        if not yes_canonical:
            # YES side never resolved — grading would treat YES as "not the
            # winner" and book a loss that may actually be a win. Flag for
            # manual review instead.
            logger.warning(
                "Position %d UNSETTLED: moneyline YES team unresolved",
                pos["id"],
            )
            await store.set_position_fields(pos["id"], status="unsettled")
            return True
        if final_home > final_away:
            winner = market.get("home_team_canonical")
        elif final_away > final_home:
            winner = market.get("away_team_canonical")
        else:
            winner = None  # draw — YES (named team) loses
        yes_won = winner is not None and winner == yes_canonical
        outcome = grade_moneyline(side, yes_won)

    if outcome is None:
        # Unknown market type — flag rather than silently zeroing out
        logger.warning(
            "Position %d UNSETTLED: unknown market type %r", pos["id"], mtype,
        )
        await store.set_position_fields(pos["id"], status="unsettled")
        return True

    exit_price, pnl, status = settlement_exit(
        outcome, pos["entry_price"], pos["shares"],
    )
    await store.update_position_exit(pos["id"], exit_price, pnl, status)
    logger.info(
        "Position %d settled %s: %s | exit $%.2f | PnL $%.2f",
        pos["id"], outcome.upper(), mtype, exit_price, pnl,
    )
    return True


# ---------------------------------------------------------------------------
# Live exit helper — place-and-confirm, never place-and-forget
# ---------------------------------------------------------------------------

# How long an 'exiting' position may wait for its sell to fill before the
# order is cancelled and the position reverts to 'open' for re-evaluation.
EXIT_ORDER_TIMEOUT_SEC = 180.0


async def _begin_live_exit(
    pos: dict,
    store: StateStore,
    manager: OrderManager,
    sell_price: float,
    reason: str,
) -> bool:
    """Place a sell for a live position and mark it 'exiting'.

    The position only becomes 'exited_*' when the fill tracker confirms the
    sell actually filled. Returns True if an exit is now in flight (or the
    position turned out to be already sold), False if the position should
    stay open and be retried.
    """
    # Cancel competing resting sells (take-profit, stop ladder) first —
    # otherwise two live sells rest against the same shares and a late fill
    # of the orphan corrupts the position state and PnL. An id whose cancel
    # FAILS may have already filled — keep it for reconciliation.
    maybe_filled: str | None = None
    for field in ("resting_sell_order_id", "ladder_order_id"):
        oid = pos.get(field)
        if oid:
            cancelled = await manager.cancel_order(oid)
            if not cancelled:
                maybe_filled = oid
            await store.set_position_fields(pos["id"], **{field: None})
            pos[field] = None

    try:
        result = await manager.create_sell_order(
            token_id=pos["token_id"],
            clob_token_id=pos["clob_token_id"],
            price=sell_price,
            size=pos["shares"],
        )
    except ValueError:
        # Balance is zero — the shares left our control: most likely a
        # resting take-profit/ladder sell filled before our cancel landed
        # (or a manual sale). Don't fabricate an exit at a price that never
        # traded: mark 'exiting' linked to the suspect sell so the fill
        # tracker reconciles against the ACTUAL fill price.
        logger.warning(
            "EXIT (%s) pos %d: no balance held — awaiting fill confirmation "
            "of prior sell (order=%s)",
            reason, pos["id"], (maybe_filled or "?")[:20],
        )
        est_pnl = (sell_price - pos["entry_price"]) * pos["shares"]
        await store.mark_position_exiting(
            pos["id"], maybe_filled, sell_price, est_pnl,
        )
        return True
    except Exception:
        logger.exception(
            "EXIT (%s) sell failed for pos %d — position stays open for retry",
            reason, pos["id"],
        )
        return False

    est_pnl = (sell_price - pos["entry_price"]) * pos["shares"]
    await store.mark_position_exiting(
        pos["id"], result.get("poly_order_id"), sell_price, est_pnl,
    )
    logger.warning(
        "EXIT PENDING (%s) | pos %d | sell %.1f sh @ $%.3f | est PnL $%.2f",
        reason, pos["id"], pos["shares"], sell_price, est_pnl,
    )
    return True


async def _expire_stale_exits(store: StateStore, manager: OrderManager) -> None:
    """Cancel exit sells that have rested unfilled too long; reopen positions."""
    for pos in await store.get_exiting_positions():
        age_sec = _hours_since(pos.get("updated_at")) * 3600.0
        if age_sec < EXIT_ORDER_TIMEOUT_SEC:
            continue
        oid = pos.get("exit_order_id")
        if oid and not pos.get("is_dry_run"):
            cancelled = await manager.cancel_order(oid)
            if not cancelled:
                # Cancel failed — the sell may have just MATCHED. Do not
                # reopen (a second full-size sell would be unbacked); leave
                # 'exiting' for the fill tracker to confirm the fill.
                logger.warning(
                    "Exit sell %s for pos %d could not be cancelled "
                    "(may have filled) — awaiting fill confirmation",
                    oid[:20], pos["id"],
                )
                continue
        if oid is None:
            # Nothing to confirm and the shares are gone (exit was marked
            # after a zero-balance sell attempt). Book an estimate rather
            # than churning open->exiting forever. Recompute from CURRENT
            # shares — the stored pnl estimate predates any partial fills
            # banked since marking (their PnL is in realized_pnl, which
            # update_position_exit adds; trusting the stale estimate would
            # count those shares twice).
            est_price = pos.get("exit_price") or 0.0
            est_pnl = (est_price - pos["entry_price"]) * pos["shares"]
            status = "exited_profit" if est_pnl >= 0 else "exited_stoploss"
            logger.warning(
                "Pos %d exiting with no confirmable sell for %.0fs — booking "
                "estimated exit $%.3f (PnL $%.2f)",
                pos["id"], age_sec, est_price, est_pnl,
            )
            await store.update_position_exit(pos["id"], est_price, est_pnl, status)
            continue
        await store.revert_position_open(pos["id"])
        logger.info(
            "Exit sell for pos %d unfilled after %.0fs — cancelled, position "
            "reopened for re-evaluation",
            pos["id"], age_sec,
        )


# ---------------------------------------------------------------------------
# Position manager
# ---------------------------------------------------------------------------


async def position_manager(
    manager: OrderManager,
    store: StateStore,
    poly_client: PolymarketClient,
    config: SystemConfig,
    price_cache: object | None = None,
    interval: float = 10.0,
) -> None:
    """Monitor open positions for exit conditions (profit take or stop-loss)."""
    _unsettled_warned = 0
    while True:
        try:
            # Reopen positions whose exit sells rested unfilled too long
            await _expire_stale_exits(store, manager)

            # 'unsettled' is terminal and needs an operator: shares may be
            # unredeemed and PnL unbooked. Surface it loudly when it grows.
            unsettled = await store.count_positions_by_status("unsettled")
            if unsettled > _unsettled_warned:
                logger.warning(
                    "%d position(s) flagged UNSETTLED — manual review needed "
                    "(unredeemed shares / unbooked PnL)",
                    unsettled,
                )
                _unsettled_warned = unsettled

            positions = await store.get_open_positions()

            # Try to get mid prices from the WebSocket cache first (zero API calls).
            # Fall back to batched REST fetch for any tokens not in cache.
            mid_prices: dict[str, float] = {}
            missing_ids: list[str] = []

            if price_cache is not None:
                for pos in positions:
                    cid = pos.get("clob_token_id")
                    if not cid:
                        continue
                    # get_mid_if_fresh: only use WS price if updated in last 30s
                    mid = price_cache.get_mid_if_fresh(cid, max_age_seconds=30.0)
                    if mid is not None:
                        mid_prices[cid] = mid
                    else:
                        missing_ids.append(cid)
            else:
                missing_ids = list({p["clob_token_id"] for p in positions if p.get("clob_token_id")})

            # REST fallback for tokens not in WS cache
            # Also extract best_bid for the $0.999 liquidity exit
            rest_best_bids: dict[str, float] = {}
            if missing_ids:
                unique_missing = list(set(missing_ids))
                for i in range(0, len(unique_missing), 20):
                    batch = unique_missing[i:i + 20]
                    try:
                        books = await poly_client.get_order_books(batch)
                        for book in books:
                            tid = book.get("token_id")
                            mid = book.get("mid_price")
                            if tid and mid is not None:
                                mid_prices[tid] = mid
                            # Always extract best_bid from bids
                            bids = book.get("bids", [])
                            if tid and bids:
                                bb = max(float(b["price"]) for b in bids)
                                rest_best_bids[tid] = bb
                                # If mid was None, use best_bid as mid fallback
                                if tid not in mid_prices:
                                    mid_prices[tid] = bb
                    except Exception:
                        logger.debug("Position manager: batch book fetch failed for %d tokens", len(batch))

            for pos in positions:
                # Auto-close positions on ended markets — grade against a
                # validated final score (never a mid-game snapshot).
                # token/market fetched once here and passed down — the
                # check helpers used to refetch them several times per
                # position per cycle.
                token = await store.get_token(pos["token_id"])
                market = None
                if token:
                    market = await store.get_market(token["market_id"])
                    if market and market.get("status") == "ended":
                        if await _settle_position_on_ended_market(
                            pos, token, market, store
                        ):
                            continue

                cid = pos.get("clob_token_id")
                mid = mid_prices.get(cid)

                # Check best bid for early liquidity exit at $0.999
                # Sources: WS cache first, then REST batch, then mid
                best_bid = None
                if price_cache is not None and cid:
                    best_bid = price_cache.get_best_bid(cid)
                if best_bid is None and cid:
                    best_bid = rest_best_bids.get(cid)

                effective_bid = best_bid if best_bid is not None else mid
                if effective_bid is not None and effective_bid >= 0.999:
                    sell_price = 0.999
                    pnl = (sell_price - pos["entry_price"]) * pos["shares"]
                    if pnl > 0:
                        if pos["is_dry_run"]:
                            # Dry-run: log and mark exited (no real sell needed)
                            logger.info(
                                "DRY-RUN EARLY EXIT (bid=$%.3f) | pos %d | "
                                "entry $%.3f -> $%.3f | PnL $%.2f",
                                effective_bid, pos["id"], pos["entry_price"], sell_price, pnl,
                            )
                            await store.update_position_exit(
                                pos["id"], sell_price, pnl, "exited_profit",
                            )
                        else:
                            # Live: place sell and wait for fill confirmation
                            await _begin_live_exit(
                                pos, store, manager, sell_price,
                                f"liquidity_999 bid={effective_bid:.3f}",
                            )
                        continue

                if pos["is_dry_run"]:
                    await _dry_run_position_check(
                        pos, store, poly_client, config, mid, token, market,
                    )
                else:
                    await _live_position_check(
                        pos, store, manager, poly_client, config, mid,
                        token, market, price_cache,
                    )
        except Exception:
            logger.exception("Position manager error")

        if interval <= 0:
            return
        await asyncio.sleep(interval)


async def _check_hockey_ml_time_exit(
    pos: dict,
    store: StateStore,
    mid: float,
    manager: OrderManager | None = None,
    token: dict | None = None,
    market: dict | None = None,
) -> bool:
    """Check if a hockey moneyline position should exit due to time/OT.

    For live positions a real sell order is placed (pass manager); the
    position becomes 'exiting' until the fill tracker confirms. Dry-run
    positions are booked at mid immediately.

    Returns True if an exit was initiated, False otherwise.
    """
    # Only applies to hockey moneyline positions
    if token is None:
        token = await store.get_token(pos["token_id"])
    if token is None:
        return False

    if market is None:
        market = await store.get_market(token["market_id"])
    if market is None or market.get("league") != "nhl":
        return False

    # Get latest game state
    game_state = await store.get_latest_game_state(token["market_id"])
    if game_state is None:
        return False

    from arb.hockey import compute_game_progress, is_overtime, normalize_period

    period = normalize_period(game_state.get("period", ""))
    clock_min = game_state.get("game_clock_minutes") or 0
    clock_sec = game_state.get("game_clock_seconds") or 0
    progress = compute_game_progress(period, clock_min, clock_sec)
    game_remaining = max(0.0, 1.0 - progress)

    should_exit = False
    exit_reason = ""

    # Exit if game entered OT (OT is a coin flip)
    if is_overtime(period):
        should_exit = True
        exit_reason = "OT entered"

    # Exit if game remaining < exit threshold (default 5% = 3 min)
    elif game_remaining < 0.05:
        should_exit = True
        exit_reason = f"time exit ({game_remaining:.1%} remaining)"

    if should_exit:
        pnl = (mid - pos["entry_price"]) * pos["shares"]
        logger.warning(
            "HOCKEY ML TIME EXIT | pos %d | %s | entry $%.3f -> $%.3f | PnL $%.2f",
            pos["id"], exit_reason, pos["entry_price"], mid, pnl,
        )
        if pos.get("is_dry_run") or manager is None:
            status = "exited_profit" if pnl >= 0 else "exited_stoploss"
            await store.update_position_exit(pos["id"], mid, pnl, status)
            return True
        # Live: actually sell the tokens — never book an exit without one.
        # Price slightly below mid to fill quickly into the bid.
        sell_price = max(0.01, round(mid - 0.01, 3))
        return await _begin_live_exit(
            pos, store, manager, sell_price, f"hockey_ml {exit_reason}",
        )

    return False


# Football leagues for spike exit detection
# Per-category live order limits — prevents one signal type hogging all slots
_CATEGORY_LIMITS: dict[str, int] = {
    "moneyline": 20,   # moneyline orders
    "totals": 40,      # totals (was 200 "uncapped for testing" — real cap now)
    "other": 10,       # arb/divergence signals
}

# Single source of truth for football league names lives in settlement.py —
# a drifted copy here would route spike exits and finality math differently.
_FOOTBALL_LEAGUES = FOOTBALL_LEAGUES


async def _check_football_spike_exit(
    pos: dict,
    store: StateStore,
    mid: float,
    token: dict | None = None,
    market: dict | None = None,
) -> bool:
    """Check if a football totals position should exit on a goal-scored spike.

    When a goal pushes the combined score over the token's line:
    - YES/over positions: exit at $0.99 to capture spike before VAR
    - NO/under positions: stop-loss exit at current mid

    Returns True if the position was exited, False otherwise.
    """
    if token is None:
        token = await store.get_token(pos["token_id"])
    if token is None:
        return False

    if market is None:
        market = await store.get_market(token["market_id"])
    if market is None or market.get("league") not in _FOOTBALL_LEAGUES:
        return False

    market_type = token.get("sports_market_type", "")
    if market_type not in ("total", "total goals"):
        return False

    line = token.get("line")
    if line is None or line <= 0:
        return False

    game_state = await store.get_latest_game_state(token["market_id"])
    if game_state is None:
        return False

    home_score = game_state.get("home_score") or 0
    away_score = game_state.get("away_score") or 0
    combined = home_score + away_score

    # Only trigger when the combined score has crossed the line
    if combined <= line:
        return False

    side = pos.get("side", "YES")
    entry_price = pos["entry_price"]

    if side == "YES":
        # Over position is winning — exit at the spike price.
        # Use the actual market mid (from WS/REST), but floor at $0.95.
        # If mid is $0.97 and we bought at $0.72, that's still a 35% return.
        # Minimum profit threshold: exit if gain >= $0.10 per share.
        exit_price = max(mid, 0.95)  # take the better of mid or $0.95
        exit_price = min(exit_price, 0.99)  # cap at $0.99

        gain = exit_price - entry_price
        if gain < 0.05:
            # Not enough profit to justify exit — entry was too high
            return False

        pnl = gain * pos["shares"]
        logger.warning(
            "DRY-RUN SPIKE EXIT | pos %d | Over %.1f | "
            "Goal scored: %d-%d=%d > %.1f | Entry $%.2f -> Exit $%.2f | "
            "Gain $%.2f/share | PnL $%.2f",
            pos["id"], line, home_score, away_score, combined,
            line, entry_price, exit_price, gain, pnl,
        )
        await store.update_position_exit(
            pos["id"], exit_price, pnl, "exited_profit",
        )
        return True

    elif side == "NO":
        # Under position is losing — stop-loss at current mid
        exit_price = mid
        pnl = (exit_price - entry_price) * pos["shares"]
        logger.warning(
            "DRY-RUN SPIKE STOP-LOSS | pos %d | Under %.1f | "
            "Goal scored: %d-%d=%d > %.1f | Exit at $%.2f | PnL $%.2f",
            pos["id"], line, home_score, away_score, combined,
            line, exit_price, pnl,
        )
        await store.update_position_exit(
            pos["id"], exit_price, pnl, "exited_stoploss",
        )
        return True

    return False


async def _live_football_spike_exit(
    pos: dict,
    store: StateStore,
    manager: OrderManager,
    mid: float,
    token: dict | None = None,
    market: dict | None = None,
) -> bool:
    """Live version of football spike exit — places real sell orders.

    Returns True if the position was exited, False otherwise.
    """
    if token is None:
        token = await store.get_token(pos["token_id"])
    if token is None:
        return False

    if market is None:
        market = await store.get_market(token["market_id"])
    if market is None or market.get("league") not in _FOOTBALL_LEAGUES:
        return False

    market_type = token.get("sports_market_type", "")
    if market_type not in ("total", "total goals"):
        return False

    line = token.get("line")
    if line is None or line <= 0:
        return False

    game_state = await store.get_latest_game_state(token["market_id"])
    if game_state is None:
        return False

    home_score = game_state.get("home_score") or 0
    away_score = game_state.get("away_score") or 0
    combined = home_score + away_score

    if combined <= line:
        return False

    side = pos.get("side", "YES")

    entry_price = pos["entry_price"]

    if side == "YES":
        # Over position — sell YES token at spike price.
        # Position becomes 'exiting' until the fill tracker confirms.
        sell_price = max(mid, 0.95)
        sell_price = min(sell_price, 0.999)

        gain = sell_price - entry_price
        if gain < 0.05:
            return False

        logger.warning(
            "LIVE SPIKE EXIT | pos %d | Over %.1f | "
            "Goal scored: %d-%d=%d > %.1f | Entry $%.2f -> Sell $%.2f",
            pos["id"], line, home_score, away_score, combined,
            line, entry_price, sell_price,
        )
        return await _begin_live_exit(
            pos, store, manager, sell_price, "fb_spike_profit",
        )

    elif side == "NO":
        # Under position — stop-loss at current mid
        logger.warning(
            "LIVE SPIKE STOP-LOSS | pos %d | Under %.1f | "
            "Goal scored: %d-%d=%d > %.1f | Selling at $%.2f",
            pos["id"], line, home_score, away_score, combined,
            line, mid,
        )
        return await _begin_live_exit(
            pos, store, manager, max(0.01, mid), "fb_spike_stoploss",
        )

    return False


# Take-profit targets by position kind. The resting sell gives up a few
# cents of upside to free capital and dodge OT/late-collapse risk, and it
# fills into the spike with zero reaction latency.
TAKE_PROFIT_ML = 0.97
TAKE_PROFIT_OVER = 0.95
TAKE_PROFIT_UNDER = 0.88
TAKE_PROFIT_MIN_MARGIN = 0.10  # never park the sell below entry + this


async def _check_price_stoploss(
    pos: dict,
    token: dict | None,
    store: StateStore,
    manager: OrderManager | None,
    mid: float,
) -> bool:
    """Price-based stop-loss for moneyline positions.

    A blown lead must not ride to $0 — previously live ML positions had no
    loss exit at all (the variant stop_loss_price was persisted only for
    dry-run positions and read by nothing).
    """
    stop = pos.get("stop_loss_price") or 0.0
    if stop <= 0 or mid is None or mid > stop:
        return False
    if token is None or token.get("sports_market_type") != "moneyline":
        return False

    logger.warning(
        "ML STOP-LOSS | pos %d | mid $%.3f <= stop $%.2f | entry $%.3f",
        pos["id"], mid, stop, pos["entry_price"],
    )
    if pos.get("is_dry_run") or manager is None:
        pnl = (mid - pos["entry_price"]) * pos["shares"]
        await store.update_position_exit(pos["id"], mid, pnl, "exited_stoploss")
        return True
    return await _begin_live_exit(
        pos, store, manager, max(0.01, round(mid - 0.01, 3)),
        f"ml_stoploss mid={mid:.3f}",
    )


async def _ensure_take_profit_sell(
    pos: dict,
    token: dict | None,
    store: StateStore,
    manager: OrderManager,
) -> None:
    """Park a resting GTC take-profit sell for every live position.

    Previously only some unders/football overs got one ad hoc at order
    time; everything else held to the $0.999 bid exit, i.e. through the
    entire risky window.
    """
    if pos.get("resting_sell_order_id") or pos.get("ladder_order_id"):
        return
    if token is None:
        return

    entry = pos["entry_price"]
    mtype = token.get("sports_market_type", "")
    if mtype == "moneyline":
        target = TAKE_PROFIT_ML
    elif pos.get("side") == "YES":
        target = TAKE_PROFIT_OVER
    else:
        target = TAKE_PROFIT_UNDER
    target = max(target, round(entry + TAKE_PROFIT_MIN_MARGIN, 2))
    if target >= 0.99:
        target = 0.99

    try:
        result = await manager.create_sell_order(
            token_id=pos["token_id"],
            clob_token_id=pos["clob_token_id"],
            price=target,
            size=pos["shares"],
        )
        # Dry-run-downgraded sells return no poly id — store a sentinel so
        # the "already parked" guard still trips (a None would re-place a
        # fresh dry-run sell every cycle, growing the orders table forever).
        oid = result.get("poly_order_id") or "dry_run"
        await store.set_position_fields(pos["id"], resting_sell_order_id=oid)
        logger.info(
            "TAKE-PROFIT SELL | pos %d | %s | entry $%.3f -> resting sell $%.2f",
            pos["id"], mtype, entry, target,
        )
    except ValueError:
        # No balance yet (partial fill) — retry next cycle
        pass
    except Exception:
        logger.warning(
            "Take-profit sell placement failed for pos %d — will retry",
            pos["id"],
        )


async def _try_complete_box(
    pos: dict,
    token: dict | None,
    store: StateStore,
    manager: OrderManager,
    poly_client: PolymarketClient,
    config: SystemConfig,
    mid: float | None,
    price_cache: object | None = None,
) -> bool:
    """Lock profit by buying the OPPOSITE token cheap (complete the box).

    Holding YES bought at entry, if the NO side can be bought so that
    entry + cost(NO) <= 1 - box_min_profit, the combined pair pays $1 at
    resolution regardless of outcome — profit locked while the book is
    still liquid, instead of holding full risk to the $0.999 exit.
    """
    if not config.box_completion or pos.get("box_order_id"):
        return False
    if token is None:
        return False
    if token.get("sports_market_type", "") not in ("total", "total goals", "total_h1"):
        return False

    entry = pos["entry_price"]
    # Cheap pre-check on the cached mid: only worth a book fetch when we're
    # meaningfully ahead (our side has risen, so the opposite is cheap).
    if mid is None or mid < entry + 0.15:
        return False

    max_opp_price = min(
        config.box_max_price,
        round(1.0 - entry - config.box_min_profit, 3),
    )
    if max_opp_price <= 0:
        return False

    if pos["clob_token_id"] == token.get("clob_token_id_yes"):
        opp_id = token.get("clob_token_id_no")
    else:
        opp_id = token.get("clob_token_id_yes")
    if not opp_id:
        return False

    # Prefer the WS-streamed book for the opposite token (zero API calls);
    # fall back to REST when the cache entry is missing or stale.
    asks = None
    if price_cache is not None:
        try:
            if price_cache.get_mid_if_fresh(opp_id, max_age_seconds=10.0) is not None:
                cached_book = price_cache.get_book(opp_id)
                if cached_book:
                    asks = cached_book.get("asks") or None
        except AttributeError:
            pass
    if asks is None:
        asks = await fetch_asks(poly_client, opp_id)
    if not asks:
        return False
    needed = pos["shares"]
    plan = plan_taker_buy(asks, max_opp_price, max_usd=needed * max_opp_price)
    if plan is None or plan.shares < needed * 0.95:
        return False  # not enough cheap opposite-side liquidity to lock

    # Box hedges are risk-reducing but still commit capital — respect the
    # daily cap so a burst of locks can't silently blow the exposure budget.
    if not pos.get("is_dry_run"):
        exposure = await store.get_daily_exposure()
        hedge_cost = min(plan.shares, needed) * plan.price
        if exposure + hedge_cost > config.max_daily_exposure_usd:
            logger.warning(
                "BOX: daily exposure $%.2f + hedge $%.2f > cap $%.2f — "
                "not locking pos %d",
                exposure, hedge_cost, config.max_daily_exposure_usd, pos["id"],
            )
            return False

    locked = (1.0 - entry - plan.avg_price) * min(plan.shares, needed)
    try:
        result = await manager.execute(OrderRequest(
            signal_id=None,
            token_id=pos["token_id"],
            clob_token_id=opp_id,
            side="BUY",
            price=plan.price,
            size=round(min(plan.shares, needed), 2),
            order_type="FAK",
            is_live=not pos.get("is_dry_run"),
        ))
    except Exception:
        logger.warning("Box completion buy failed for pos %d", pos["id"])
        return False

    await store.set_position_fields(
        pos["id"], box_order_id=result.get("poly_order_id") or "dry_run",
    )
    logger.warning(
        "BOX COMPLETED | pos %d | entry $%.3f + opp $%.3f = $%.3f | "
        "locked profit $%.2f",
        pos["id"], entry, plan.avg_price, entry + plan.avg_price, locked,
    )
    return True


async def _check_totals_score_stoploss(
    pos: dict,
    store: StateStore,
    mid: float,
    token: dict | None = None,
    market: dict | None = None,
) -> bool:
    """Score-based stop-loss for totals under positions.

    When the combined score exceeds the token's line, the under is dead.
    Sell immediately at whatever the market offers rather than waiting
    for resolution at $0.00.

    Also triggers when score is within 90% of line with <15% game remaining
    (pace indicates the over will likely hit).
    """
    if token is None:
        token = await store.get_token(pos["token_id"])
    if token is None:
        return False

    mtype = token.get("sports_market_type", "")
    if mtype not in ("total", "total goals", "total_h1"):
        return False

    side = pos.get("side", "YES")
    if side != "NO":  # only for under (NO) positions
        return False

    line = token.get("line")
    if line is None or line <= 0:
        return False

    game_state = await store.get_latest_game_state(token["market_id"])
    if game_state is None:
        return False

    # H1 lines are decided by the FIRST-HALF score only. After halftime the
    # full-game score keeps climbing past the H1 line, but the position's
    # outcome was already fixed at the half — never bust it on H2 scoring.
    if mtype == "total_h1":
        from arb.signal_engine import _FIRST_HALF_PERIODS
        if (game_state.get("period") or "") not in _FIRST_HALF_PERIODS:
            return False

    home_score = game_state.get("home_score") or 0
    away_score = game_state.get("away_score") or 0
    combined = home_score + away_score

    # Hard stop: score already exceeded the line — under is dead
    if combined > line:
        pnl = (mid - pos["entry_price"]) * pos["shares"]
        logger.warning(
            "SCORE STOP-LOSS | pos %d | Under %.1f BUSTED | "
            "Score: %d-%d=%d > %.1f | Exit at $%.3f | PnL $%.2f",
            pos["id"], line, home_score, away_score, combined, line, mid, pnl,
        )
        await store.update_position_exit(pos["id"], mid, pnl, "exited_stoploss")
        return True

    # Soft stop: score approaching line with little game remaining
    # Use score_pct > 0.95 and game_remaining < 0.10 as threshold
    if market is None:
        market = await store.get_market(token["market_id"])
    league = (market or {}).get("league", "")

    # Determine regulation minutes by sport
    if league in ("nba",):
        reg_min = 48.0
    elif league in ("ncaab",):
        reg_min = 40.0
    elif league in ("nhl",):
        reg_min = 60.0
    elif league in _FOOTBALL_LEAGUES:
        reg_min = 90.0
    else:
        reg_min = 48.0

    clock_min = game_state.get("game_clock_minutes") or 0
    clock_sec = game_state.get("game_clock_seconds") or 0
    elapsed = clock_min + clock_sec / 60.0
    game_remaining = max(0.0, 1.0 - elapsed / reg_min)

    score_pct = combined / line if line > 0 else 0

    if score_pct >= 0.95 and game_remaining <= 0.10:
        pnl = (mid - pos["entry_price"]) * pos["shares"]
        logger.warning(
            "PACE STOP-LOSS | pos %d | Under %.1f | "
            "Score: %d (%.0f%% of line) | %.0f%% remaining | Exit at $%.3f | PnL $%.2f",
            pos["id"], line, combined, score_pct * 100,
            game_remaining * 100, mid, pnl,
        )
        await store.update_position_exit(pos["id"], mid, pnl, "exited_stoploss")
        return True

    return False


async def _dry_run_position_check(
    pos: dict,
    store: StateStore,
    poly_client: PolymarketClient,
    config: SystemConfig,
    mid: float | None = None,
    token: dict | None = None,
    market: dict | None = None,
) -> None:
    """Simulate position monitoring for dry-run orders."""
    if mid is None:
        # Fallback: fetch individually if batch didn't have this token
        books = await poly_client.get_order_books([pos["clob_token_id"]])
        if not books:
            return
        mid = books[0].get("mid_price")
    if mid is None:
        return

    # Football goal-spike exit (must check first — time-sensitive)
    if await _check_football_spike_exit(pos, store, mid, token, market):
        return

    # Hockey moneyline time-based exit (must check before profit/stop)
    if await _check_hockey_ml_time_exit(pos, store, mid, token=token, market=market):
        return

    # Score-based stop-loss for totals under positions
    if await _check_totals_score_stoploss(pos, store, mid, token, market):
        return

    # Price-based stop-loss for moneylines (dry-run parity with live)
    if token is None:
        token = await store.get_token(pos["token_id"])
    if await _check_price_stoploss(pos, token, store, None, mid):
        return

    # No other price-based stop-loss — hold to resolution.
    # The $0.999 liquidity exit (above) handles winning positions.


async def _live_position_check(
    pos: dict,
    store: StateStore,
    manager: OrderManager,
    poly_client: PolymarketClient,
    config: SystemConfig,
    mid: float | None = None,
    token: dict | None = None,
    market: dict | None = None,
    price_cache: object | None = None,
) -> None:
    """Check live position for exit conditions and place sell orders."""
    if mid is None:
        books = await poly_client.get_order_books([pos["clob_token_id"]])
        if not books:
            return
        mid = books[0].get("mid_price")
    if mid is None:
        return

    # Football goal-spike exit (must check first — time-sensitive)
    if await _live_football_spike_exit(pos, store, manager, mid, token, market):
        return

    # Hockey moneyline time-based exit (must check before profit/stop)
    if await _check_hockey_ml_time_exit(pos, store, mid, manager, token, market):
        return

    # Score-based stop-loss with price ladder: when score busts through
    # the line, place a limit sell that steps down over time.
    # Step 1 (0-60s): entry × 95% (try to get out cheap)
    # Step 2 (60-120s): entry × 85%
    # Step 3 (120-180s): entry × 75%
    # Step 4 (180-240s): entry × 60%
    # Step 5 (240s+): market dump at mid × 95%
    # Each cycle cancels the previous and places at the new level.
    token_check = token if token is not None else await store.get_token(pos["token_id"])
    if token_check and pos.get("side") == "NO":
        mtype = token_check.get("sports_market_type", "")
        line = token_check.get("line")
        if mtype in ("total", "total goals", "total_h1") and line:
            game_state = await store.get_latest_game_state(token_check["market_id"])
            if game_state:
                combined = (game_state.get("home_score") or 0) + (game_state.get("away_score") or 0)
                # H1 lines: only the first-half score can bust them
                h1_ok = True
                if mtype == "total_h1":
                    from arb.signal_engine import _FIRST_HALF_PERIODS
                    h1_ok = (game_state.get("period") or "") in _FIRST_HALF_PERIODS
                if combined > line and h1_ok:
                    # Under is busted — ladder down the sell price. Bust time
                    # and the current ladder order ID are persisted on the
                    # position so a restart neither resets the clock nor
                    # orphans a resting sell.
                    now = datetime.now(timezone.utc)
                    bust_started = pos.get("bust_started_at")
                    if not bust_started:
                        bust_started = now.strftime("%Y-%m-%d %H:%M:%S")
                        await store.set_position_fields(
                            pos["id"], bust_started_at=bust_started,
                        )
                    elapsed = max(
                        0.0,
                        (now - datetime.fromisoformat(str(bust_started)).replace(
                            tzinfo=timezone.utc
                        )).total_seconds(),
                    )
                    entry = pos["entry_price"]

                    # Ladder: patient steps, no rush
                    if elapsed < 60:
                        sell_price = round(entry * 0.95, 3)   # 5% loss — sit for a minute
                    elif elapsed < 120:
                        sell_price = round(entry * 0.85, 3)   # 15% loss
                    elif elapsed < 180:
                        sell_price = round(entry * 0.75, 3)   # 25% loss
                    elif elapsed < 240:
                        sell_price = round(entry * 0.60, 3)   # 40% loss
                    else:
                        # 4min+ market dump — sell at whatever bid is there
                        sell_price = round(mid * 0.95, 3) if mid and mid > 0 else 0.01

                    sell_price = max(sell_price, 0.01)
                    if mid and mid > 0 and elapsed < 240:
                        sell_price = min(sell_price, mid)  # don't price above market

                    try:
                        # Cancel the previous rung's sell before placing anew,
                        # plus any resting take-profit sell for the same
                        # shares. A FAILED cancel usually means that sell just
                        # FILLED — placing another rung would book the exit at
                        # this rung's (lower) price and discard the real fill.
                        # Leave the order id pinned on the position and let
                        # the fill tracker confirm the actual price.
                        prev_oid = pos.get("ladder_order_id")
                        if prev_oid and not await manager.cancel_order(prev_oid):
                            logger.warning(
                                "Ladder sell %s for pos %d could not be "
                                "cancelled (may have filled) — awaiting fill "
                                "confirmation", prev_oid[:20], pos["id"],
                            )
                            return
                        resting_oid = pos.get("resting_sell_order_id")
                        if resting_oid:
                            if not await manager.cancel_order(resting_oid):
                                logger.warning(
                                    "Resting sell %s for pos %d could not be "
                                    "cancelled (may have filled) — awaiting "
                                    "fill confirmation",
                                    resting_oid[:20], pos["id"],
                                )
                                return
                            await store.set_position_fields(
                                pos["id"], resting_sell_order_id=None,
                            )

                        result = await manager.create_sell_order(
                            token_id=pos["token_id"],
                            clob_token_id=pos["clob_token_id"],
                            price=sell_price,
                            size=pos["shares"],
                        )
                        # Sentinel for dry-run-downgraded sells (see
                        # _ensure_take_profit_sell): a None id would place a
                        # fresh order every cycle while busted.
                        exit_oid = result.get("poly_order_id") or "dry_run"
                        await store.set_position_fields(
                            pos["id"], ladder_order_id=exit_oid,
                        )

                        pnl = (sell_price - entry) * pos["shares"]
                        logger.warning(
                            "LIVE SCORE STOP LADDER | pos %d | Under %.1f BUSTED | "
                            "Score %d | Step %.0fs | Sell @ $%.3f (entry $%.3f, -%d%%) | PnL $%.2f",
                            pos["id"], line, combined, elapsed,
                            sell_price, entry, int((1 - sell_price/entry) * 100), pnl,
                        )
                        # The position stays 'open' until the fill tracker
                        # confirms the sell matched (via ladder_order_id) —
                        # never booked as exited on placement alone.
                    except ValueError:
                        # Balance is zero — sold externally; book the exit.
                        pnl = (sell_price - entry) * pos["shares"]
                        await store.update_position_exit(
                            pos["id"], sell_price, pnl, "exited_stoploss",
                        )
                    except Exception as exc:
                        logger.warning(
                            "Score stop ladder sell failed for pos %d at %.0fs: %s "
                            "— will retry next cycle",
                            pos["id"], elapsed, str(exc)[:80],
                        )
                    return

    # Price-based stop-loss (moneyline) — a blown lead must not ride to $0
    if await _check_price_stoploss(pos, token_check, store, manager, mid):
        return

    # Profit handling: lock the box when the opposite side is cheap enough,
    # otherwise make sure a resting take-profit sell is parked.
    if poly_client is not None and await _try_complete_box(
        pos, token_check, store, manager, poly_client, config, mid,
        price_cache,
    ):
        return
    await _ensure_take_profit_sell(pos, token_check, store, manager)


# ---------------------------------------------------------------------------
# Fill tracker — poll exchange for order fill status
# ---------------------------------------------------------------------------


async def _register_fill(
    store: StateStore, order: dict, size_value: float, cumulative: bool,
) -> float:
    """Convert a fill report into the NEWLY-filled share delta.

    Tracks cumulative matched size on the order row so that duplicate
    deliveries — the user WS re-emitting a trade per status transition,
    an order-status event for a fill the trade event already reported, or
    the REST fill tracker confirming what the WS already recorded — apply
    exactly once. Returns 0.0 for a duplicate.
    """
    already = float(order.get("size_matched") or 0.0)
    if cumulative:
        new_total = max(already, size_value)
    else:
        new_total = already + size_value
    order_size = float(order.get("size") or 0.0)
    if order_size > 0:
        new_total = min(new_total, order_size)
    delta = max(0.0, round(new_total - already, 6))
    if delta > 0:
        await store.set_order_size_matched(order["id"], new_total)
        order["size_matched"] = new_total  # keep the caller's dict in sync
    return delta


def _order_fully_matched(order: dict) -> bool:
    order_size = float(order.get("size") or 0.0)
    matched = float(order.get("size_matched") or 0.0)
    return order_size > 0 and matched >= order_size - 0.01


async def _confirm_sell_fill(
    store: StateStore,
    order: dict,
    poly_oid: str,
    price: float,
    size_matched: float,
    cumulative: bool = True,
) -> None:
    """A SELL order filled — finalize or shrink the exit on its position.

    ``cumulative=True`` means size_matched is the order's TOTAL matched so
    far (fill_tracker / order-update events); False means it's a single
    incremental trade (user-WS trade events). Either way the per-order
    accounting in _register_fill reduces it to a sold-shares delta, so
    duplicate deliveries are no-ops.
    """
    async with _fill_lock(order["id"]):
        fresh = await store.get_order(order["id"]) or order
        sold_delta = await _register_fill(store, fresh, size_matched, cumulative)
    if sold_delta <= 0:
        return

    pos = await store.get_position_by_sell_order(poly_oid)
    if pos is None:
        pos = await store.get_live_position_by_clob_token(
            order.get("clob_token_id", "")
        )
    if pos is None or pos["status"] not in ("open", "exiting"):
        return

    # Serialize the shrink per POSITION: two sells on one position (exit
    # sell + an uncancellable ladder/resting sell) carry different order
    # locks, and the concurrent fill tracker makes a lost-update race on
    # `shares` real. Re-read the row under the lock.
    async with _fill_lock(f"pos:{pos['id']}"):
        pos = await store.get_position(pos["id"]) or pos
        if pos["status"] not in ("open", "exiting"):
            return

        sold = min(sold_delta, pos["shares"])
        remaining = max(0.0, round(pos["shares"] - sold, 4))

        if remaining > pos["shares"] * 0.01 and remaining >= 0.01:
            # PARTIAL fill: shrink the position, BANK the realized PnL, and
            # keep monitoring the remainder. Closing the whole row here
            # would leave the unfilled shares untracked — no stop-loss, no
            # settlement, no PnL.
            realized = (price - pos["entry_price"]) * sold
            await store.record_partial_exit(pos["id"], remaining, realized)
            logger.warning(
                "PARTIAL EXIT | pos %d | sold %.1f of %.1f sh @ $%.3f "
                "(realized $%.2f banked) | %.1f sh still held and monitored",
                pos["id"], sold, pos["shares"], price, realized, remaining,
            )
            return

        pnl = (price - pos["entry_price"]) * sold
        total_pnl = pnl + (pos.get("realized_pnl") or 0.0)
        status = "exited_profit" if total_pnl >= 0 else "exited_stoploss"
        # update_position_exit adds realized_pnl to the stored pnl
        await store.update_position_exit(pos["id"], price, pnl, status, poly_oid)
    logger.warning(
        "EXIT CONFIRMED | pos %d | %.1f sh @ $%.3f | PnL $%.2f | %s",
        pos["id"], sold, price, total_pnl, status,
    )


async def _handle_sell_unfilled(store: StateStore, poly_oid: str) -> None:
    """A SELL order died unfilled — reopen the position so monitoring resumes."""
    pos = await store.get_position_by_sell_order(poly_oid)
    if pos is None:
        return
    if pos["status"] == "exiting" and pos.get("exit_order_id") == poly_oid:
        await store.revert_position_open(pos["id"])
        logger.info(
            "Exit sell %s for pos %d died unfilled — position reopened",
            poly_oid[:20], pos["id"],
        )
    elif pos.get("ladder_order_id") == poly_oid:
        await store.set_position_fields(pos["id"], ladder_order_id=None)
    elif pos.get("resting_sell_order_id") == poly_oid:
        await store.set_position_fields(pos["id"], resting_sell_order_id=None)


async def _stop_loss_for_order(store: StateStore, order: dict) -> float:
    """Recover the variant's stop_loss_price from the signal that produced
    this order, so LIVE positions carry their stop (previously dry-run only)."""
    signal_id = order.get("signal_id")
    if not signal_id:
        return 0.0
    cursor = await store._execute(
        "SELECT details_json FROM signals WHERE id = ?", (signal_id,)
    )
    row = await cursor.fetchone()
    if not row or not row[0]:
        return 0.0
    try:
        details = json.loads(row[0])
        return float(details.get("stop_loss_price") or 0.0)
    except (ValueError, TypeError):
        return 0.0


# Fill-application locks: the user WS handler and the REST fill tracker run
# in the same event loop but interleave at awaits — without these, both can
# read the same state and double-apply one fill. Keyed by order id (delta
# registration) or "pos:<id>" (position share mutation). Lock ordering is
# always order-lock before pos-lock, never the reverse.
_fill_locks: dict[object, asyncio.Lock] = {}


def _fill_lock(key: object) -> asyncio.Lock:
    lock = _fill_locks.get(key)
    if lock is None:
        if len(_fill_locks) > 4096:
            for k in [k for k, v in _fill_locks.items() if not v.locked()]:
                del _fill_locks[k]
        lock = _fill_locks[key] = asyncio.Lock()
    return lock


async def _ensure_position_for_buy_fill(
    store: StateStore,
    order: dict,
    fill_price: float,
    delta: float,
    *,
    trusted_price: bool,
) -> None:
    """Create or grow the position for a BUY fill delta of `delta` shares.

    trusted_price=True when fill_price is an actual traded price (user-WS
    trade events) — used for volume-weighted entry updates. False when it
    is only the order's limit price (REST get_order / order-status events):
    never overwrite an existing entry price with a limit price.
    """
    if delta <= 0 or order.get("is_dry_run") != 0:
        return

    order_size = float(order.get("size") or 0.0)
    pos = await store.get_position_by_order(order["id"])
    if pos:
        async with _fill_lock(f"pos:{pos['id']}"):
            pos = await store.get_position(pos["id"]) or pos
            prev_shares = pos.get("shares") or 0.0
            if pos["status"] not in ("open", "exiting", "dry_run"):
                # Late fill on a row already zeroed out (cancelled/expired)
                # — those shares ARE owned; resurrect the position or they
                # sit on-chain with no stop, settlement, or PnL. A cancelled
                # row keeps the phantom share count from creation, so the
                # late delta is the ONLY owned amount — never add to it.
                # The stored pnl (= final chunk + realized) must be folded
                # into realized_pnl before clearing, or the already-booked
                # result vanishes from the eventual re-exit.
                booked = pos.get("pnl")
                banked = booked if booked is not None else (
                    pos.get("realized_pnl") or 0.0
                )
                logger.warning(
                    "Late fill resurrects terminal position %d (%s) — "
                    "%.1f sh @ $%.3f (banked PnL $%.2f preserved)",
                    pos["id"], pos["status"], delta, fill_price, banked,
                )
                await store.set_position_fields(
                    pos["id"], status="open",
                    exit_order_id=None, exit_price=None, pnl=None,
                    realized_pnl=banked,
                )
                prev_shares = 0.0
            new_shares = prev_shares + delta
            if order_size and new_shares > order_size:
                new_shares = order_size
            entry = pos["entry_price"]
            if fill_price > 0 and (trusted_price or prev_shares <= 0):
                if prev_shares > 0:
                    entry = (
                        pos["entry_price"] * prev_shares + fill_price * delta
                    ) / (prev_shares + delta)
                else:
                    entry = fill_price
            await store.update_position_fill(
                pos["id"], entry_price=round(entry, 4), shares=new_shares,
            )
        return

    # Box hedges lock an existing position — never track separately (a
    # parked take-profit sell on the hedge would silently unwind the box).
    poly_oid = order.get("poly_order_id") or ""
    hedge_owner = await store.get_position_by_box_order(poly_oid)
    if hedge_owner is not None:
        logger.warning(
            "BOX HEDGE FILLED | pos %d | %.1f sh @ $%.3f — profit locked, "
            "hedge held to resolution",
            hedge_owner["id"], delta, fill_price,
        )
        return

    token = await store.get_token(order["token_id"])
    clob_tid = order.get("clob_token_id", "")
    token_side = "YES"
    if token and clob_tid == token.get("clob_token_id_no"):
        token_side = "NO"
    stop_loss = await _stop_loss_for_order(store, order)
    shares = min(delta, order_size) if order_size else delta
    pos_id = await store.insert_position(
        order_id=order["id"],
        token_id=order["token_id"],
        clob_token_id=clob_tid,
        side=token_side,
        entry_price=fill_price,
        shares=shares,
        is_dry_run=0,
        stop_loss_price=stop_loss,
    )
    # Link any resting take-profit sell placed at order time, so its fill
    # confirms this position's exit (and it can be cancelled before a
    # stop-loss sell).
    resting = await store.get_live_sell_order_for_token(clob_tid)
    if resting and resting.get("poly_order_id"):
        await store.set_position_fields(
            pos_id, resting_sell_order_id=resting["poly_order_id"],
        )
    logger.warning(
        "Position created on fill | order %s | %s %.1f @ $%.3f | stop $%.2f",
        poly_oid[:20] if poly_oid else "?", token_side, shares, fill_price,
        stop_loss,
    )


async def _apply_buy_fill(
    store: StateStore,
    order: dict,
    fill_price: float,
    size_value: float,
    *,
    cumulative: bool,
    trusted_price: bool,
) -> float:
    """Serialized entry point for BUY fill reports from any source.

    Re-reads the order row under the per-order lock, converts the report
    to a newly-filled delta (0 for duplicates), and creates/grows the
    position. Returns the applied delta.
    """
    async with _fill_lock(order["id"]):
        fresh = await store.get_order(order["id"]) or order
        delta = await _register_fill(store, fresh, size_value, cumulative)
        if delta <= 0:
            return 0.0
        await _ensure_position_for_buy_fill(
            store, fresh, fill_price, delta, trusted_price=trusted_price,
        )
        return delta


# Concurrent fill-status polls per cycle. Serial polling with a 0.2s/order
# sleep made the cycle exceed its 30s interval once every position carries a
# resting take-profit sell — lagging fill confirmation behind the 180s
# _expire_stale_exits timeout.
FILL_TRACKER_CONCURRENCY = 5


async def fill_tracker(
    store: StateStore,
    config: SystemConfig,
    interval: float = 30.0,
) -> None:
    """Poll Polymarket CLOB API for fill status of live orders.

    For each live (non-dry-run) order:
    1. Query get_order(poly_order_id) to check fill status.
    2. Update order status: 'matched' (filled), 'cancelled', or still 'live'.
    3. Update position with actual fill price/size if filled.
    4. Cancel stale orders on ended markets.
    """
    from arb.order_manager import build_clob_client

    # Trading auth is mandatory unless the operator forced a global dry run
    clob = build_clob_client(config, force_auth=not config.dry_run)
    sem = asyncio.Semaphore(FILL_TRACKER_CONCURRENCY)

    async def _bounded_track(order: dict) -> None:
        async with sem:
            try:
                await _track_order_fill(store, clob, order)
            except Exception:
                logger.exception(
                    "Fill tracker error for order %s",
                    (order.get("poly_order_id") or "?")[:20],
                )

    while True:
        try:
            live_orders = await store.get_live_orders()
            if not live_orders:
                if interval <= 0:
                    return
                await asyncio.sleep(interval)
                continue

            logger.debug("Fill tracker: checking %d live orders", len(live_orders))
            await asyncio.gather(*(_bounded_track(o) for o in live_orders))

        except Exception:
            logger.exception("Fill tracker error")

        if interval <= 0:
            return
        await asyncio.sleep(interval)


async def _track_order_fill(store: StateStore, clob, order: dict) -> None:
    """Poll one live order's exchange status and apply the result."""
    loop = asyncio.get_running_loop()
    poly_oid = order.get("poly_order_id")
    if not poly_oid:
        return

    try:
        result = await loop.run_in_executor(
            None, clob.get_order, poly_oid,
        )
    except Exception as exc:
        logger.debug("Fill tracker: get_order failed for %s: %s", poly_oid[:20], exc)
        return

    is_sell = (order.get("side") or "").upper() == "SELL"

    if result is None:
        # Order no longer exists (expired/cancelled by exchange)
        market_status = None
        token = await store.get_token(order["token_id"])
        if token:
            market = await store.get_market(token["market_id"])
            market_status = (market or {}).get("status")

        await store.update_order_status(order["id"], "cancelled")
        if is_sell:
            await _handle_sell_unfilled(store, poly_oid)
        else:
            pos = await store.get_position_by_order(order["id"])
            if pos and pos["status"] in ("open",):
                # Position with no order — mark as expired
                await store.update_position_exit(
                    pos["id"], 0.0, -(pos["entry_price"] * pos["shares"]),
                    "expired",
                )
        logger.info(
            "Fill tracker: order %s expired/cancelled (market=%s)",
            poly_oid[:20], market_status,
        )
        return

    if not isinstance(result, dict):
        return

    status = result.get("status", "").upper()
    size_matched = float(result.get("size_matched", "0"))
    original_size = float(result.get("original_size", order.get("size", 0)))
    price = float(result.get("price", order.get("price", 0)))

    if size_matched > 0 and (status == "MATCHED" or size_matched >= original_size):
        # Fully or partially filled. Apply the fill BEFORE flipping the
        # order out of the 'live' scan — the reverse order loses the fill
        # if we die in between.
        if is_sell:
            # Our own exit/take-profit sell filled — confirm the position
            # exit with the real fill data. NEVER create a position from a
            # sell.
            await _confirm_sell_fill(
                store, order, poly_oid, price, size_matched,
            )
            await store.update_order_status(
                order["id"], "matched",
                poly_order_id=poly_oid,
            )
            logger.warning(
                "SELL FILL | order %s | %.1f/%.1f shares @ $%.2f | %s",
                poly_oid[:20], size_matched, original_size, price, status,
            )
            return

        # BUY fill — create or grow the position. NOTE: the REST `price` is
        # the order's LIMIT price, not the traded price
        # (trusted_price=False) — never let it overwrite a WS-recorded VWAP
        # entry. Duplicate confirmations of fills the WS already applied
        # register a zero delta.
        await _apply_buy_fill(
            store, order, price, size_matched,
            cumulative=True, trusted_price=False,
        )
        await store.update_order_status(
            order["id"], "matched",
            poly_order_id=poly_oid,
        )
        logger.warning(
            "FILL | order %s | %.1f/%.1f shares @ $%.2f | %s",
            poly_oid[:20], size_matched, original_size, price, status,
        )
    elif status in ("CANCELLED", "EXPIRED"):
        # Apply any partial fill BEFORE flipping the order out of the
        # 'live' scan — the reverse order loses the fill if we die in
        # between (nothing re-polls cancelled orders).
        if is_sell:
            if size_matched > 0:
                await _confirm_sell_fill(
                    store, order, poly_oid, price, size_matched,
                )
            await store.update_order_status(order["id"], "cancelled")
            # Reopen whatever remains unsold (no-op if the partial fill
            # above completed the exit).
            await _handle_sell_unfilled(store, poly_oid)
        elif size_matched > 0:
            # Partially filled then cancelled/expired: those shares are
            # OWNED — they must have a position with a stop, settlement,
            # and PnL, even if the app was down when the fill happened.
            await _apply_buy_fill(
                store, order, price, size_matched,
                cumulative=True, trusted_price=False,
            )
            await store.update_order_status(order["id"], "cancelled")
            logger.info(
                "Fill tracker: partial fill %s | %.1f/%.1f shares",
                poly_oid[:20], size_matched, original_size,
            )
        else:
            await store.update_order_status(order["id"], "cancelled")
            pos = await store.get_position_by_order(order["id"])
            if pos and pos["status"] in ("open",):
                # Never filled — zero out position
                await store.update_position_exit(
                    pos["id"], 0.0, 0.0, "cancelled",
                )
        logger.info(
            "Fill tracker: order %s %s (matched=%.1f)",
            poly_oid[:20], status, size_matched,
        )
    # else: still LIVE, do nothing


# ---------------------------------------------------------------------------
# Pricing analysis — periodic fill rate and pricing efficiency report
# ---------------------------------------------------------------------------


async def pricing_analysis(
    store: StateStore,
    interval: float = 300.0,
) -> None:
    """Periodically analyze fill rates and pricing efficiency.

    Reports:
    - Fill rate: what % of live orders actually filled
    - Pricing gap: how our limit prices compare to actual fills
    - Recommendations: should we adjust limits up/down
    """
    while True:
        try:
            # Get all non-dry-run orders
            cursor = await store.db.execute(
                "SELECT o.id, o.price, o.size, o.status, o.clob_token_id, "
                "       o.created_at, "
                "       t.sports_market_type, t.line, m.league, "
                "       s.signal_type, s.details_json "
                "FROM orders o "
                "JOIN tokens t ON o.token_id = t.id "
                "JOIN markets m ON t.market_id = m.id "
                "LEFT JOIN signals s ON o.signal_id = s.id "
                "WHERE o.is_dry_run = 0 AND o.created_at >= datetime('now', '-24 hours') "
                "ORDER BY o.created_at DESC"
            )
            orders = [dict(r) for r in await cursor.fetchall()]

            if not orders:
                if interval <= 0:
                    return
                await asyncio.sleep(interval)
                continue

            total = len(orders)
            matched = sum(1 for o in orders if o["status"] == "matched")
            failed = sum(1 for o in orders if o["status"] == "failed")
            cancelled = sum(1 for o in orders if o["status"] == "cancelled")
            live = sum(1 for o in orders if o["status"] == "live")

            fill_rate = matched / total * 100 if total > 0 else 0

            logger.info(
                "PRICING REPORT (24h) | %d orders | %d filled (%.0f%%) | "
                "%d live | %d cancelled | %d failed",
                total, matched, fill_rate, live, cancelled, failed,
            )

            # Analyze by league
            by_league: dict[str, dict] = {}
            for o in orders:
                lg = o.get("league", "?")
                if lg not in by_league:
                    by_league[lg] = {"total": 0, "matched": 0, "prices": []}
                by_league[lg]["total"] += 1
                if o["status"] == "matched":
                    by_league[lg]["matched"] += 1
                    by_league[lg]["prices"].append(o["price"])

            for lg, stats in by_league.items():
                lg_fill = stats["matched"] / stats["total"] * 100 if stats["total"] > 0 else 0
                avg_price = sum(stats["prices"]) / len(stats["prices"]) if stats["prices"] else 0
                logger.info(
                    "  %s: %d/%d filled (%.0f%%) | avg fill price: $%.3f",
                    lg.upper(), stats["matched"], stats["total"], lg_fill, avg_price,
                )

            # Analyze unfilled orders — are our limits too low?
            unfilled = [o for o in orders if o["status"] in ("cancelled", "live")]
            if unfilled:
                # Check what the book looked like when we placed
                low_limits = []
                for o in unfilled:
                    # Get the book snapshot closest to this order's time.
                    # Bounded to ±1h: without the window this was a full
                    # scan of book_snapshots (with two julianday() calls per
                    # row) per unfilled order, stalling the shared DB
                    # connection for everything else as the table grows.
                    snap_cursor = await store.db.execute(
                        "SELECT best_ask, mid_price FROM book_snapshots "
                        "WHERE clob_token_id = ? "
                        "AND captured_at BETWEEN datetime(?, '-1 hour') "
                        "AND datetime(?, '+1 hour') "
                        "ORDER BY ABS(julianday(captured_at) - julianday(?)) "
                        "LIMIT 1",
                        (o["clob_token_id"], o["created_at"],
                         o["created_at"], o["created_at"]),
                    )
                    snap = await snap_cursor.fetchone()
                    if snap:
                        best_ask = snap["best_ask"] or 0
                        if best_ask > 0 and o["price"] < best_ask:
                            gap = best_ask - o["price"]
                            low_limits.append({
                                "order_id": o["id"],
                                "our_price": o["price"],
                                "best_ask": best_ask,
                                "gap": gap,
                                "signal": o.get("signal_type", "?"),
                            })

                if low_limits:
                    avg_gap = sum(x["gap"] for x in low_limits) / len(low_limits)
                    logger.warning(
                        "PRICING GAP | %d unfilled orders had limit below best ask | "
                        "avg gap: $%.3f | Consider raising limits by $%.2f",
                        len(low_limits), avg_gap, avg_gap * 0.5,
                    )
                    # Show worst examples
                    low_limits.sort(key=lambda x: x["gap"], reverse=True)
                    for ll in low_limits[:5]:
                        logger.info(
                            "  order %d | limit=$%.3f ask=$%.3f gap=$%.3f | %s",
                            ll["order_id"], ll["our_price"], ll["best_ask"],
                            ll["gap"], ll["signal"],
                        )

        except Exception:
            logger.exception("Pricing analysis error")

        if interval <= 0:
            return
        await asyncio.sleep(interval)


# ---------------------------------------------------------------------------
# DB maintenance — WAL checkpointing and history retention
# ---------------------------------------------------------------------------


async def db_maintenance(
    store: StateStore,
    retention_days: float = 14.0,
    interval: float = 600.0,
) -> None:
    """Periodic DB housekeeping for multi-week unattended runs.

    - ``wal_checkpoint(TRUNCATE)``: nothing else ever checkpoints the WAL
      while the app runs — last trial it grew to 8.4GB. A blocked
      checkpoint (external reader pinning a snapshot) is logged loudly
      instead of failing silently.
    - Retention deletes for price_snapshots / game_states (13M + 4M rows
      last trial). book_snapshots — the order-book liquidity record — are
      deliberately NEVER pruned.
    """
    # Retention DELETEs scan the snapshot tables (no captured_at-leading
    # index — adding one would tax the hottest insert path); run them on a
    # slower cadence than the cheap checkpoint.
    cycles_per_prune = max(1, int(3600 / interval)) if interval > 0 else 1
    cycle = 0
    while True:
        try:
            busy, wal_pages, ckpt_pages = await store.checkpoint_wal()
            if busy:
                logger.warning(
                    "WAL checkpoint BLOCKED (%d/%d pages checkpointed) — an "
                    "external reader is pinning the WAL; close analysis "
                    "scripts/DB browsers or it grows unbounded",
                    ckpt_pages, wal_pages,
                )
            elif wal_pages:
                logger.debug(
                    "WAL checkpointed (%d/%d pages)", ckpt_pages, wal_pages,
                )

            if retention_days > 0 and cycle % cycles_per_prune == 0:
                deleted = await store.prune_history(retention_days)
                if any(deleted.values()):
                    logger.info(
                        "Retention (%g days): pruned %s",
                        retention_days,
                        ", ".join(f"{k}={v}" for k, v in deleted.items()),
                    )
        except Exception:
            logger.exception("DB maintenance error")

        cycle += 1
        if interval <= 0:
            return
        await asyncio.sleep(interval)


# ---------------------------------------------------------------------------
# Reconciliation poller
# ---------------------------------------------------------------------------


# How long after a market ends we keep waiting for a trustworthy final
# score before giving up on grading a signal (matches the position-side
# UNSETTLED_GRACE_HOURS philosophy).
RECONCILE_GRACE_HOURS = 12.0


async def _maybe_mark_ungradeable(store: StateStore, sig: dict, market: dict) -> None:
    """Mark a pending signal 'ungradeable' once the post-end grace expires.

    Without a terminal outcome, signals on postponed/abandoned games or
    truncated feeds stay 'pending' forever — re-scanned every cycle and
    contaminating any pending-count stats.
    """
    if _hours_since(market.get("updated_at")) > RECONCILE_GRACE_HOURS:
        await store.update_signal_outcome(sig["id"], "ungradeable")
        logger.info(
            "Signal %d ungradeable: market %d ended >%.0fh ago with no "
            "trustworthy final score",
            sig["id"], market["id"], RECONCILE_GRACE_HOURS,
        )


async def _grade_totals_signal(
    store: StateStore, sig: dict, market: dict, final: dict,
) -> None:
    """Grade a pending totals signal (basketball trends/clinch, hockey,
    football) against the validated final score."""
    line = sig.get("line")
    if line is None:
        # Totals signal without a line can never be graded.
        await store.update_signal_outcome(sig["id"], "ungradeable")
        return

    # H1 signals grade against the score at the END of H1, never the
    # full-game final.
    if (sig.get("sports_market_type") or "") == "total_h1":
        h1 = await get_first_half_final_score(
            store, market["id"], market.get("league") or "nba",
        )
        if h1 is None:
            await _maybe_mark_ungradeable(store, sig, market)
            return
        final_total = (h1.get("home_score") or 0) + (h1.get("away_score") or 0)
    else:
        final_total = (final.get("home_score") or 0) + (final.get("away_score") or 0)

    # Side is encoded in the signal type: every under-flavoured type
    # (trend_under_*, spec_under_*, fb_trend_under_*, ...) contains
    # "under"; everything else is the over/YES side.
    side = "NO" if "under" in sig["signal_type"] else "YES"
    # 'push' is recorded as its own outcome — folding it into 'loss'
    # deflates win rates that drive go-live decisions.
    outcome = grade_totals(side, final_total, line)
    await store.update_signal_outcome(sig["id"], outcome)
    logger.info(
        "Reconciled signal %d: %s (final=%d, line=%.1f, type=%s)",
        sig["id"], outcome, final_total, line, sig["signal_type"],
    )


async def _grade_moneyline_signal(
    store: StateStore, sig: dict, market: dict, final: dict,
    *, draw_is_loss: bool,
) -> None:
    """Grade a pending moneyline signal against the validated final score.

    draw_is_loss: football draws are valid finals and the leader didn't
    win. Basketball/hockey tied finals are rejected upstream by
    is_final_game_state, so a tied score reaching a basketball grader is a
    feed anomaly — wait for the grace, don't grade.
    """
    final_home = final.get("home_score") or 0
    final_away = final.get("away_score") or 0

    if final_home == final_away:
        if draw_is_loss:
            await store.update_signal_outcome(sig["id"], "loss")
            logger.info(
                "Reconciled ML signal %d: loss (draw, final=%d-%d)",
                sig["id"], final_home, final_away,
            )
        else:
            await _maybe_mark_ungradeable(store, sig, market)
        return

    final_winner = "home" if final_home > final_away else "away"

    details_raw = sig.get("details_json")
    if not details_raw:
        await store.update_signal_outcome(sig["id"], "ungradeable")
        return
    details = json.loads(details_raw)
    leading_team = details.get("leading_team")
    if not leading_team:
        await store.update_signal_outcome(sig["id"], "ungradeable")
        return

    outcome = "win" if leading_team == final_winner else "loss"
    await store.update_signal_outcome(sig["id"], outcome)
    logger.info(
        "Reconciled ML signal %d: %s (leader=%s, winner=%s, final=%d-%d)",
        sig["id"], outcome, leading_team, final_winner, final_home, final_away,
    )


async def reconciliation_poller(
    store: StateStore,
    interval: float = 120.0,
) -> None:
    """Periodically reconcile pending signals against final game scores.

    One shared frame for every signal class: fetch pending → require an
    ended market → require a trustworthy final (else grace →
    'ungradeable') → class-specific grading ('win'/'loss'/'push').
    Market rows and final states are fetched once per game per cycle, not
    once per signal.
    """
    async def _grade_ml_basketball(store, sig, market, final):
        await _grade_moneyline_signal(store, sig, market, final, draw_is_loss=False)

    async def _grade_ml_hockey_football(store, sig, market, final):
        # Hockey tied finals are rejected by is_final_game_state, so the
        # draw branch fires only for football, where draws are valid.
        await _grade_moneyline_signal(store, sig, market, final, draw_is_loss=True)

    signal_classes = (
        (store.get_pending_trend_signals, _grade_totals_signal),
        (store.get_pending_moneyline_signals, _grade_ml_basketball),
        (store.get_pending_hockey_totals_signals, _grade_totals_signal),
        (store.get_pending_hockey_moneyline_signals, _grade_ml_hockey_football),
    )

    while True:
        try:
            # Per-cycle caches — many signals share one game
            markets: dict[int, dict | None] = {}
            finals: dict[int, dict | None] = {}

            for fetch_pending, grade in signal_classes:
                for sig in await fetch_pending():
                    market_id = sig["market_id"]
                    if market_id not in markets:
                        markets[market_id] = await store.get_market(market_id)
                    market = markets[market_id]
                    if market is None or market.get("status") != "ended":
                        continue

                    if market_id not in finals:
                        finals[market_id] = await get_final_state(store, market)
                    final = finals[market_id]
                    if final is None:
                        # No trustworthy final score — stays pending for the
                        # grace window, then 'ungradeable'. Postponed games
                        # and dead feeds must not be re-scanned forever.
                        await _maybe_mark_ungradeable(store, sig, market)
                        continue

                    await grade(store, sig, market, final)
        except Exception:
            logger.exception("Reconciliation poller error")

        if interval <= 0:
            return
        await asyncio.sleep(interval)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _store_kambi_prices_from_matches(
    match_results: list[dict],
    kambi_events: list[dict],
    store: StateStore,
    queue: asyncio.Queue[PriceUpdate],
) -> None:
    """Extract Kambi implied probabilities from matched events and store as price snapshots."""
    if not match_results:
        return

    # Build kambi event index by event_id
    kambi_by_id: dict[int, dict] = {}
    for ke in kambi_events:
        eid = ke.get("event_id")
        if eid is not None:
            kambi_by_id[eid] = ke

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    snapshot_rows: list[dict] = []

    for result in match_results:
        market_id = result.get("market_id")
        if market_id is None:
            continue

        market = await store.get_market_by_key(result["game_key"])
        if market is None:
            continue

        kambi_event_id = market.get("kambi_event_id")
        kambi_event = kambi_by_id.get(kambi_event_id)
        if kambi_event is None:
            continue

        tokens = await store.get_tokens_for_market(market_id)
        bet_offers = kambi_event.get("bet_offers", [])

        for token in tokens:
            for offer in bet_offers:
                if offer.get("suspended"):
                    continue
                for outcome in offer.get("outcomes", []):
                    implied_prob = outcome.get("implied_prob")
                    odds_decimal = outcome.get("odds_decimal")
                    if implied_prob is None or odds_decimal is None:
                        continue

                    if _kambi_outcome_matches_token(offer, outcome, token, market):
                        snapshot_rows.append({
                            "token_id": token["id"],
                            "source": "kambi",
                            "implied_probability": implied_prob,
                            "mid_price": implied_prob,
                            "raw_odds": str(odds_decimal),
                            "captured_at": now_str,
                        })
                        price_update = PriceUpdate(
                            token_id=token["id"],
                            source="kambi",
                            mid_price=implied_prob,
                            implied_probability=implied_prob,
                        )
                        try:
                            queue.put_nowait(price_update)
                        except asyncio.QueueFull:
                            pass

    # Single commit for the whole discovery pass
    await store.insert_price_snapshots(snapshot_rows)
    if snapshot_rows:
        logger.info("Stored %d Kambi price snapshots from discovery", len(snapshot_rows))


async def _log_game_summary(store: StateStore) -> None:
    """Log a summary table of all tracked live games and their totals progress."""
    active_markets = await store.get_all_active_markets()
    if not active_markets:
        return

    signal_count = 0
    logger.info("=== Tracked Games ===")

    for market in active_markets:
        market_id = market["id"]
        league = market.get("league", "?").upper()
        home = market.get("home_team_canonical", "?")
        away = market.get("away_team_canonical", "?")

        game_state = await store.get_latest_game_state(market_id)
        tokens = await store.get_tokens_for_market(market_id)

        # Find the full-game totals line
        totals_line = None
        for t in tokens:
            if t.get("sports_market_type") == "total" and t.get("line") is not None:
                totals_line = t["line"]
                break

        if game_state and game_state.get("is_live"):
            period = game_state.get("period", "?")
            home_score = game_state.get("home_score") or 0
            away_score = game_state.get("away_score") or 0
            combined = home_score + away_score

            if totals_line is not None:
                remaining = totals_line - combined
                if remaining > 0:
                    line_info = f"totals: {totals_line} \u2192 need {remaining:.0f} more"
                else:
                    line_info = f"totals: {totals_line} \u2192 EXCEEDED ({combined})"
                    signal_count += 1
            else:
                line_info = "no totals line"

            logger.info(
                "  %s | %-20s | %s %d-%d (%d) | %s",
                league, f"{home} vs {away}", period, home_score, away_score, combined, line_info,
            )
        else:
            if totals_line is not None:
                line_info = f"totals: {totals_line} \u2192 not started"
            else:
                line_info = "no totals line"
            logger.info("  %s | %-20s | NS | %s", league, f"{home} vs {away}", line_info)

    logger.info("=== %d games, %d score signals ===", len(active_markets), signal_count)


async def _describe_token(store: StateStore, token_id: int) -> str:
    """Return a human-readable label like 'NBA | celtics vs lakers | spread -4.5'."""
    token = await store.get_token(token_id)
    if token is None:
        return f"token={token_id}"
    market_id = token["market_id"]
    market = await store.get_market(market_id)
    if market is None:
        return f"token={token_id}"

    league = (market.get("league") or "?").upper()
    home = market.get("home_team_canonical", "?")
    away = market.get("away_team_canonical", "?")
    mtype = token.get("sports_market_type", "?")
    line = token.get("line")
    line_str = f" {line}" if line is not None else ""
    return f"{league} | {home} vs {away} | {mtype}{line_str}"


def _kambi_outcome_matches_token(
    offer: dict, outcome: dict, token: dict, market: dict | None = None,
) -> bool:
    """Check if a Kambi bet offer OUTCOME corresponds to a token's YES side.

    Tokens are stored YES-aligned (YES = Over for totals; YES =
    outcome_yes_canonical for moneyline). Matching on the offer alone wrote
    BOTH outcomes' implied probs (p and then 1-p) to the same token every
    poll — get_latest_price() then returned an arbitrary side and every
    downstream edge computation flip-flopped. Only the YES-side outcome
    may match.
    """
    offer_type = offer.get("market_type")
    token_type = token.get("sports_market_type") or ""

    if offer_type != token_type:
        return False

    # If token has a kambi criterion label, verify it matches
    token_criterion = token.get("kambi_criterion_label")
    if token_criterion and offer.get("criterion_label") != token_criterion:
        return False

    out_type = (outcome.get("type") or "").upper()

    if token_type.startswith("total"):
        # YES = Over. (Kambi totals outcomes: OT_OVER / OT_UNDER.)
        if out_type != "OT_OVER":
            return False
        # Kambi moves its line mid-game — an Over 215.5 price is not
        # comparable to a 210.5 token.
        line_points = outcome.get("line_points")
        token_line = token.get("line")
        if line_points is not None and token_line is not None:
            return abs(float(line_points) - float(token_line)) < 1e-6
        return True

    if token_type.startswith(("moneyline", "spread")):
        # OT_ONE = home side, OT_TWO = away side. Match against the token's
        # YES canonical team via the market row. Tokens without a resolved
        # YES side (all spreads today — the matcher only populates
        # outcome_yes_canonical for moneylines) get NO Kambi prices:
        # side-ambiguous prices are worse than missing ones.
        yes_canonical = token.get("outcome_yes_canonical")
        if not yes_canonical or not market:
            return False
        # Kambi offers alternate spread lines — only the token's own line
        # is comparable (moneylines carry no line).
        line_points = outcome.get("line_points")
        token_line = token.get("line")
        if (
            token_type.startswith("spread")
            and line_points is not None
            and token_line is not None
            and abs(float(line_points) - float(token_line)) > 1e-6
        ):
            return False
        if out_type == "OT_ONE":
            return market.get("home_team_canonical") == yes_canonical
        if out_type == "OT_TWO":
            return market.get("away_team_canonical") == yes_canonical
        return False

    # Unknown market type: refuse rather than writing both sides' prices.
    return False
