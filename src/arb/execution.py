"""EV-checked taker execution — cross the spread only when it's cheap.

The legacy entry model rested a limit order ABOVE the market at the
variant's configured limit price. Such an order fills only after the price
has risen to it — i.e. systematically at the worst moment (median live
moneyline fill was +$0.58 above the signal-time mid: pure adverse
selection). It also missed fast markets entirely (2.6% fill rate on overs,
which gap +$0.14 within 3 seconds of the signal).

This module inverts the model: at signal time, read the live ask ladder
and buy — immediately, fill-and-kill — every share offered at or below
``conservative_win_prob - margin``. If the book offers no such shares,
there is no edge to take and no order is placed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Polymarket price grid bounds
_MIN_PRICE = 0.01
_MAX_PRICE = 0.99


@dataclass
class TakerPlan:
    """A planned fill-and-kill buy against the current ask ladder."""

    price: float       # limit for the FAK order = worst acceptable ask level
    shares: float      # total shares available at acceptable levels (capped)
    cost: float        # estimated USD cost
    avg_price: float   # estimated average fill price
    best_ask: float    # best ask seen (for logging/analysis)


def plan_taker_buy(
    asks: list[dict],
    max_price: float,
    max_usd: float,
    min_usd: float = 1.0,
) -> TakerPlan | None:
    """Walk the ask ladder; plan a FAK buy of everything priced <= max_price.

    Returns None when the book offers no acceptable shares (no edge at the
    current market — correct response is to NOT trade, not to rest a limit
    above the market and wait to be adversely selected).
    """
    if max_usd <= 0 or max_price < _MIN_PRICE:
        return None

    levels: list[tuple[float, float]] = []
    for ask in asks or []:
        try:
            price = float(ask["price"])
            size = float(ask["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if price <= 0 or size <= 0:
            continue
        levels.append((price, size))

    if not levels:
        return None
    levels.sort()

    best_ask = levels[0][0]
    shares = 0.0
    cost = 0.0
    worst = 0.0
    remaining = max_usd

    for price, size in levels:
        if price > max_price or remaining <= 0:
            break
        take = min(size, remaining / price)
        shares += take
        cost += take * price
        remaining -= take * price
        worst = price

    if shares <= 0 or cost < min_usd:
        return None

    return TakerPlan(
        price=min(round(worst, 3), _MAX_PRICE),
        shares=round(shares, 2),
        cost=round(cost, 2),
        avg_price=round(cost / shares, 4),
        best_ask=best_ask,
    )


async def fetch_asks(poly_client, clob_token_id: str) -> list[dict] | None:
    """Fetch the live ask ladder for a token. None on failure."""
    try:
        books = await poly_client.get_order_books([clob_token_id])
    except Exception:
        logger.debug("Taker entry: book fetch failed for %s", clob_token_id[:20])
        return None
    if not books:
        return None
    return books[0].get("asks") or []
