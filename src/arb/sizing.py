"""Stake sizing — fractional Kelly with Wilson-bound win probabilities.

Flat $10 stakes ignore both edge size and uncertainty. This module sizes
each entry from:

  1. a CONSERVATIVE win probability: the Wilson lower confidence bound on
     the variant's observed per-GAME record (signals within one game are
     correlated, so per-signal counts overstate the sample size), and
  2. fractional Kelly on that probability against the actual entry price.

For binary contracts bought at ``price`` paying $1 on a win, the full
Kelly fraction is (p - price) / (1 - price); we stake a configurable
multiple of it (default 25%) to absorb estimation error and correlation.
"""

from __future__ import annotations

import math


def wilson_lower_bound(wins: float, n: float, z: float = 1.96) -> float:
    """Lower bound of the Wilson score interval for a win rate.

    With small n this is sharply below the raw rate — a 100% record over
    14 games bounds to ~0.78, not 1.0.
    """
    if n <= 0:
        return 0.0
    p_hat = max(0.0, min(1.0, wins / n))
    denom = 1.0 + z * z / n
    centre = p_hat + z * z / (2.0 * n)
    spread = z * math.sqrt((p_hat * (1.0 - p_hat) + z * z / (4.0 * n)) / n)
    return max(0.0, (centre - spread) / denom)


def conservative_win_prob(
    est_win_prob: float, est_games: float, z: float = 1.96,
) -> float:
    """Wilson lower bound for an estimated rate over an estimated sample."""
    if est_win_prob <= 0 or est_games <= 0:
        return 0.0
    return wilson_lower_bound(est_win_prob * est_games, est_games, z)


def kelly_fraction(p: float, price: float) -> float:
    """Full-Kelly bankroll fraction for buying a binary contract at price.

    f* = (p - price) / (1 - price). Negative when the price exceeds the
    win probability (no edge — do not bet).
    """
    if price >= 1.0 or price <= 0.0:
        return 0.0
    return (p - price) / (1.0 - price)


def kelly_stake(
    bankroll_usd: float,
    p: float,
    price: float,
    multiplier: float = 0.25,
    max_stake_usd: float = 100.0,
    min_stake_usd: float = 1.0,
) -> float:
    """USD stake via fractional Kelly. 0.0 means no edge at this price."""
    f = kelly_fraction(p, price)
    if f <= 0 or bankroll_usd <= 0:
        return 0.0
    stake = bankroll_usd * f * multiplier
    if stake < min_stake_usd:
        return 0.0
    return round(min(stake, max_stake_usd), 2)


def stake_for_entry(
    details: dict,
    entry_price: float,
    bankroll_usd: float,
    kelly_multiplier: float = 0.25,
    max_stake_usd: float = 100.0,
) -> tuple[float, float]:
    """Size an entry from a signal's variant estimates.

    Returns (stake_usd, conservative_p). stake_usd of 0.0 means either no
    estimate is available (caller falls back to flat sizing) or the entry
    price offers no edge against the conservative probability (caller
    should NOT trade).
    """
    est_p = float(details.get("est_win_prob") or 0.0)
    est_n = float(details.get("est_games") or 0.0)
    if est_p <= 0 or est_n <= 0:
        return 0.0, 0.0
    p_lb = conservative_win_prob(est_p, est_n)
    stake = kelly_stake(
        bankroll_usd, p_lb, entry_price,
        multiplier=kelly_multiplier, max_stake_usd=max_stake_usd,
    )
    return stake, p_lb
