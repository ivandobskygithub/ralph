"""Fill simulation — walk the ask ladder to estimate market buy costs."""

from __future__ import annotations

SIZE_TIERS_USD = [5, 10, 25, 50, 100, 250, 500]


def simulate_fills(
    asks: list[dict], size_tiers: list[float] | None = None
) -> list[dict]:
    """Walk the ask ladder to simulate market buy fills at each USD tier.

    Each ask is ``{"price": float, "size": float}``.
    Price = cost per share (0–1), size = shares available.
    Cost to buy *n* shares at price *p* = ``n * p``.

    Returns a list of dicts, one per tier::

        {"tier_usd": 50, "shares": 98.5, "avg_price": 0.508,
         "worst_price": 0.52, "total_cost": 50.0, "unfilled_usd": 0.0}
    """
    if size_tiers is None:
        size_tiers = SIZE_TIERS_USD

    # Sort asks by price ascending (best first)
    sorted_asks = sorted(asks, key=lambda a: float(a["price"]))

    results: list[dict] = []
    for tier in size_tiers:
        remaining_usd = float(tier)
        shares = 0.0
        cost = 0.0
        worst_price = 0.0

        for ask in sorted_asks:
            if remaining_usd <= 0:
                break

            ask_price = float(ask["price"])
            ask_size = float(ask["size"])

            if ask_price <= 0:
                continue

            max_shares = min(ask_size, remaining_usd / ask_price)
            level_cost = max_shares * ask_price

            shares += max_shares
            cost += level_cost
            remaining_usd -= level_cost
            worst_price = ask_price

        avg_price = cost / shares if shares > 0 else 0.0

        results.append({
            "tier_usd": tier,
            "shares": round(shares, 4),
            "avg_price": round(avg_price, 6),
            "worst_price": round(worst_price, 6),
            "total_cost": round(cost, 4),
            "unfilled_usd": round(remaining_usd, 4),
        })

    return results
