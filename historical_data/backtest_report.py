"""Aggregation and reporting for backtest results."""

from __future__ import annotations

import pandas as pd


def _line_distance_bucket(distance: float) -> str:
    """Categorize line distance into close/medium/far buckets."""
    abs_d = abs(distance)
    if abs_d <= 1.5:
        return "close (|d|<=1.5)"
    elif abs_d <= 3.5:
        return "medium (1.5<|d|<=3.5)"
    else:
        return "far (|d|>3.5)"


def generate_variant_summary(events_df: pd.DataFrame) -> pd.DataFrame:
    """Summarize each variant's performance across all market lines.

    Groups by (variant_name, side, league). Half-point lines mean no pushes.
    """
    if events_df.empty:
        return pd.DataFrame()

    df = events_df.copy()

    # Count unique games per league for fire rate calculation
    total_games_by_league = (
        df.groupby("league")["game_id"].nunique().to_dict()
    )

    # Count lines per game to compute fire rate denominator
    lines_per_game = df.groupby(["league", "game_id"])["line"].nunique()
    avg_lines_per_league = lines_per_game.groupby("league").mean().to_dict()

    rows = []
    for (vname, side, league), group in df.groupby(
        ["variant_name", "side", "league"]
    ):
        total_games = total_games_by_league.get(league, 1)
        avg_lines = avg_lines_per_league.get(league, 1)
        fires = len(group)
        wins = int((group["outcome"] == "win").sum())
        losses = int((group["outcome"] == "loss").sum())
        decided = wins + losses
        win_rate = wins / decided if decided > 0 else 0.0
        win_margins = group.loc[group["outcome"] == "win", "margin"]
        avg_win_margin = win_margins.abs().mean() if len(win_margins) > 0 else 0.0

        # Fire rate: fires per (games × lines_per_game)
        fire_rate = fires / (total_games * avg_lines) if total_games > 0 else 0.0

        # Average line distance when signal fires
        avg_line_distance = group["line_distance"].mean() if "line_distance" in group.columns else 0.0

        rows.append({
            "variant_name": vname,
            "side": side,
            "league": league,
            "total_games": total_games,
            "fires": fires,
            "wins": wins,
            "losses": losses,
            "win_rate": round(win_rate, 4),
            "fire_rate": round(fire_rate, 4),
            "avg_line_distance": round(avg_line_distance, 2),
            "avg_fire_minute": round(group["fire_minute"].mean(), 1),
            "avg_remaining_pct": round(group["game_remaining_pct"].mean(), 4),
            "avg_score_pct": round(group["score_pct"].mean(), 4),
            "avg_win_margin": round(avg_win_margin, 1),
        })

    summary = pd.DataFrame(rows)
    return summary.sort_values("win_rate", ascending=False)


def generate_robustness_report(events_df: pd.DataFrame) -> pd.DataFrame:
    """Pivot: variant x line_distance_bucket -> win_rate.

    Buckets:
      - close (|d|<=1.5): hardest to predict, most relevant for real trading
      - medium (1.5<|d|<=3.5): moderate difficulty
      - far (|d|>3.5): easier to predict

    Variants that hold on close lines are genuinely predictive.
    """
    if events_df.empty:
        return pd.DataFrame()

    df = events_df.copy()
    df["distance_bucket"] = df["line_distance"].apply(_line_distance_bucket)

    rows = []
    for (vname, side, league, bucket), group in df.groupby(
        ["variant_name", "side", "league", "distance_bucket"]
    ):
        decided = ((group["outcome"] == "win") | (group["outcome"] == "loss")).sum()
        wr = round((group["outcome"] == "win").sum() / decided, 4) if decided > 0 else float("nan")
        rows.append({
            "variant_name": vname,
            "side": side,
            "league": league,
            "distance_bucket": bucket,
            "fires": len(group),
            "win_rate": wr,
        })

    pivot_data = pd.DataFrame(rows)
    pivot = pivot_data.pivot_table(
        index=["variant_name", "side", "league"],
        columns="distance_bucket",
        values="win_rate",
    )
    return pivot.reset_index()


def generate_season_breakdown(events_df: pd.DataFrame) -> pd.DataFrame:
    """Variant x season -> win_rate. Tests temporal stability.

    Uses all lines (half-point lines always produce win/loss).
    """
    if events_df.empty:
        return pd.DataFrame()

    df = events_df.copy()

    rows = []
    for (vname, side, league, season), group in df.groupby(
        ["variant_name", "side", "league", "season"]
    ):
        decided = ((group["outcome"] == "win") | (group["outcome"] == "loss")).sum()
        wr = round((group["outcome"] == "win").sum() / decided, 4) if decided > 0 else float("nan")
        rows.append({
            "variant_name": vname,
            "side": side,
            "league": league,
            "season": season,
            "win_rate": wr,
        })

    pivot_data = pd.DataFrame(rows)
    pivot = pivot_data.pivot_table(
        index=["variant_name", "side", "league"],
        columns="season",
        values="win_rate",
    )
    return pivot.reset_index()


def generate_moneyline_summary(ml_events_df: pd.DataFrame) -> pd.DataFrame:
    """Summarize moneyline lead signal performance."""
    if ml_events_df.empty:
        return pd.DataFrame()

    rows = []
    for (vname, league), group in ml_events_df.groupby(["variant_name", "league"]):
        fires = len(group)
        wins = int((group["outcome"] == "win").sum())
        losses = int((group["outcome"] == "loss").sum())
        decided = wins + losses
        win_rate = wins / decided if decided > 0 else 0.0

        rows.append({
            "variant_name": vname,
            "league": league,
            "fires": fires,
            "wins": wins,
            "losses": losses,
            "win_rate": round(win_rate, 4),
            "avg_fire_minute": round(group["fire_minute"].mean(), 1),
            "avg_lead_points": round(group["lead_points"].mean(), 1),
            "avg_remaining_pct": round(group["game_remaining_pct"].mean(), 4),
        })

    summary = pd.DataFrame(rows)
    return summary.sort_values("win_rate", ascending=False)
