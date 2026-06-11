"""Transform play-by-play scoring events into minute-by-minute timelines."""

import logging
import math
from typing import Callable

import pandas as pd

logger = logging.getLogger("historical_data")


def pbp_to_timeline(
    events_df: pd.DataFrame,
    game_id: str,
    season: str,
    game_date: str,
    home_team: str,
    away_team: str,
    final_home: int,
    final_away: int,
    regulation_minutes: int,
    period_length_fn: Callable[[int], int],
) -> pd.DataFrame | None:
    """
    Convert scoring events to a minute-by-minute snapshot timeline.

    Parameters
    ----------
    events_df : DataFrame with columns: game_minute_float, home_score, away_score,
                period, clock_remaining
    game_id : unique game identifier
    season : e.g. "2022-23"
    game_date : ISO date string
    home_team, away_team : team names
    final_home, final_away : final scores
    regulation_minutes : 48 (NBA) or 40 (NCAA)
    period_length_fn : given a period number, returns period length in minutes

    Returns
    -------
    DataFrame with one row per game minute, or None if validation fails hard.
    """
    if events_df.empty:
        logger.warning("No scoring events for game %s", game_id)
        return None

    # Determine total game minutes
    max_minute = events_df["game_minute_float"].max()
    total_minutes = max(math.ceil(max_minute), regulation_minutes)
    is_overtime = total_minutes > regulation_minutes

    # Build minute-by-minute snapshots
    rows = []
    for minute in range(1, total_minutes + 1):
        # Find last score at or before this minute
        mask = events_df["game_minute_float"] <= minute
        if mask.any():
            last = events_df.loc[mask].iloc[-1]
            home_score = int(last["home_score"])
            away_score = int(last["away_score"])
        else:
            home_score = 0
            away_score = 0

        # Determine period and clock for this minute
        period, clock_remaining = _minute_to_period_clock(
            minute, regulation_minutes, period_length_fn
        )

        rows.append({
            "game_id": game_id,
            "season": season,
            "game_date": game_date,
            "home_team": home_team,
            "away_team": away_team,
            "game_minute": minute,
            "period": period,
            "clock_remaining": clock_remaining,
            "home_score": home_score,
            "away_score": away_score,
            "combined_total": home_score + away_score,
            "final_home_score": final_home,
            "final_away_score": final_away,
            "final_total": final_home + final_away,
            "is_overtime": is_overtime,
        })

    timeline = pd.DataFrame(rows)
    _validate_timeline(timeline, game_id)
    return timeline


def _minute_to_period_clock(
    minute: int, regulation_minutes: int, period_length_fn: Callable[[int], int]
) -> tuple[int, str]:
    """Convert a game minute to (period, clock_remaining) string."""
    elapsed = 0
    period = 1
    while True:
        pl = period_length_fn(period)
        if elapsed + pl >= minute:
            remaining = pl - (minute - elapsed)
            return period, f"{remaining}:00"
        elapsed += pl
        period += 1
        if period > 20:  # safety
            return period, "0:00"


def _validate_timeline(timeline: pd.DataFrame, game_id: str) -> None:
    """Run validation checks on a completed timeline, logging warnings."""
    # Check scores monotonically non-decreasing
    for col in ("home_score", "away_score"):
        diffs = timeline[col].diff().fillna(0)
        if (diffs < 0).any():
            bad_minutes = timeline.loc[diffs < 0, "game_minute"].tolist()
            logger.warning(
                "Game %s: %s decreased at minutes %s",
                game_id,
                col,
                bad_minutes,
            )

    # Check no negative scores
    if (timeline["home_score"] < 0).any() or (timeline["away_score"] < 0).any():
        logger.warning("Game %s: negative scores detected", game_id)

    # Check for gaps in game_minute
    expected = set(range(1, len(timeline) + 1))
    actual = set(timeline["game_minute"])
    if expected != actual:
        logger.warning("Game %s: minute gaps detected", game_id)

    # Check final total matches (non-OT only)
    if not timeline.iloc[0]["is_overtime"]:
        last_row = timeline.iloc[-1]
        if last_row["combined_total"] != last_row["final_total"]:
            logger.warning(
                "Game %s: last minute total %d != final total %d",
                game_id,
                last_row["combined_total"],
                last_row["final_total"],
            )
