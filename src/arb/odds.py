"""Odds conversion utilities for cross-platform price comparison."""

from __future__ import annotations


def kambi_odds_to_implied(odds_int: int) -> float:
    """Convert Kambi decimal odds (integer form) to implied probability.

    Example: 1910 → 1/1.910 ≈ 0.5236
    """
    return 1.0 / (odds_int / 1000.0)


def kambi_line_to_points(line_int: int) -> float:
    """Convert Kambi line (integer form) to points.

    Example: -4500 → -4.5
    """
    return line_int / 1000.0


def american_to_implied(odds_str: str) -> float:
    """Convert American odds string to implied probability.

    Examples:
        "-110" → 110 / (110 + 100) ≈ 0.5238
        "+150" → 100 / (150 + 100) = 0.4
    """
    odds = int(odds_str)
    if odds < 0:
        return abs(odds) / (abs(odds) + 100.0)
    else:
        return 100.0 / (odds + 100.0)


def implied_to_american(prob: float) -> str:
    """Convert implied probability to American odds string.

    Example: 0.5238 → "-110"
    """
    if prob <= 0.0 or prob >= 1.0:
        raise ValueError(f"Probability must be between 0 and 1 exclusive, got {prob}")
    if prob >= 0.5:
        odds = -round(prob / (1.0 - prob) * 100)
        return str(odds)
    else:
        odds = round((1.0 - prob) / prob * 100)
        return f"+{odds}"
