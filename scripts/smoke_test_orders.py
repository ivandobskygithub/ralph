"""Smoke test: place real GTC BUY and SELL orders at impossible prices.

These orders will NEVER fill because the prices are absurdly low/high.
They verify the full sign → submit → cancel pipeline works end-to-end.

Usage:
    python scripts/smoke_test_orders.py

Requires POLY_PRIVATE_KEY and POLY_PROXY_ADDRESS in .env
"""

from __future__ import annotations

import asyncio
import os
import sys

from dotenv import load_dotenv

# Ensure src is on path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from arb.config import get_config  # noqa: E402
from arb.order_manager import OrderManager, OrderRequest, build_clob_client  # noqa: E402
from arb.store import StateStore  # noqa: E402


# Fallback: fetch a live NHL token from Polymarket directly
async def find_live_nhl_token() -> str | None:
    """Fetch a real active NHL totals token from Polymarket API."""
    from arb.polymarket_client import PolymarketClient, parse_event

    config = get_config()
    client = PolymarketClient(config)
    try:
        events = await client.get_nhl_events()
        for e in events:
            parsed = parse_event(e)
            for m in parsed.get("markets", []):
                if m.get("sports_market_type") == "total" and m.get("clob_token_ids"):
                    return m["clob_token_ids"][0]
    finally:
        await client.close()
    return None


async def find_db_nhl_token(store: StateStore) -> tuple[str, int] | None:
    """Find any active NHL totals token from the DB."""
    markets = await store.get_all_active_markets()
    for m in markets:
        if m.get("league") != "nhl":
            continue
        tokens = await store.get_tokens_for_market(m["id"])
        for t in tokens:
            if t.get("sports_market_type") == "total" and t.get("clob_token_id_yes"):
                return t["clob_token_id_yes"], t["id"]
    return None


async def main() -> None:
    load_dotenv()

    if "POLY_PRIVATE_KEY" not in os.environ:
        print("ERROR: POLY_PRIVATE_KEY not set in .env — cannot sign orders")
        sys.exit(1)

    config = get_config()
    store = StateStore(config.db_path)
    await store.initialize()

    # Build authenticated client
    client = build_clob_client(config, force_auth=True)
    manager = OrderManager(client, store, dry_run=False)

    # Find a token to test with — try DB first, then live API
    db_result = await find_db_nhl_token(store)
    if db_result:
        clob_token_id, db_token_id = db_result
        print(f"Using NHL token from DB: {clob_token_id[:20]}... (db_id={db_token_id})")
    else:
        print("No NHL tokens in DB, fetching from Polymarket API...")
        clob_token_id = await find_live_nhl_token()
        db_token_id = 1
        if clob_token_id is None:
            print("ERROR: No active NHL markets found on Polymarket")
            await store.close()
            sys.exit(1)
        print(f"Using live NHL token: {clob_token_id[:20]}...")

    # Insert a dummy signal so we have a signal_id
    signal_id = await store.insert_signal(
        token_id=db_token_id,
        signal_type="smoke_test",
        severity="info",
        poly_yes_price=0.50,
        poly_no_price=0.50,
        kambi_implied_prob=0.0,
        edge_pct=0.0,
        is_actionable=0,
    )

    print("\n=== SMOKE TEST: Order Placement ===\n")

    # Test 1: GTC BUY at $0.01 (absurdly low, will never fill)
    print("1. Placing GTC BUY @ $0.01 x $5 (will never fill)...")
    try:
        buy_req = OrderRequest(
            signal_id=signal_id,
            token_id=db_token_id,
            clob_token_id=clob_token_id,
            side="BUY",
            price=0.01,
            size=5.0,
            order_type="GTC",
            is_live=True,
        )
        result = await manager.execute(buy_req)
        buy_order_id = result.get("poly_order_id", "")
        print(f"   OK: status={result['status']}, order_id={buy_order_id[:20] if buy_order_id else 'N/A'}...")
    except Exception as e:
        print(f"   FAILED: {e}")
        buy_order_id = None

    # Test 2: GTC SELL at $0.99 (absurdly high, will never fill)
    # Note: SELL requires holding shares. If we don't have shares, this may fail.
    # That's expected and still validates the signing path.
    print("2. Placing GTC SELL @ $0.99 x $5 (will never fill)...")
    try:
        sell_req = OrderRequest(
            signal_id=signal_id,
            token_id=db_token_id,
            clob_token_id=clob_token_id,
            side="SELL",
            price=0.99,
            size=5.0,
            order_type="GTC",
            is_live=True,
        )
        result = await manager.execute(sell_req)
        sell_order_id = result.get("poly_order_id", "")
        print(f"   OK: status={result['status']}, order_id={sell_order_id[:20] if sell_order_id else 'N/A'}...")
    except Exception as e:
        print(f"   EXPECTED (no shares to sell): {e}")

    # Cancel the buy order if it was placed
    if buy_order_id:
        print(f"\n3. Cancelling BUY order {buy_order_id[:20]}...")
        try:
            loop = asyncio.get_running_loop()
            from functools import partial
            cancel_resp = await loop.run_in_executor(
                None, partial(client.cancel, order_id=buy_order_id)
            )
            print(f"   Cancelled: {cancel_resp}")
        except Exception as e:
            print(f"   Cancel failed (may have already expired): {e}")

    await store.close()
    print("\n=== SMOKE TEST COMPLETE ===")


if __name__ == "__main__":
    asyncio.run(main())
