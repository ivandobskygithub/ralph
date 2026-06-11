"""Backtest engine — replays historical games through trend signal variants."""

from __future__ import annotations

import logging
from dataclasses import dataclass
import pandas as pd

from arb.config import SystemConfig, TrendVariant
from arb.signal_engine import check_trend_condition

from historical_data.config import (
    NBA_OUTPUT,
    NBA_REGULATION_MINUTES,
    NCAA_OUTPUT,
    NCAA_REGULATION_MINUTES,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Moneyline variant grid
# ---------------------------------------------------------------------------

MONEYLINE_LEADS = [5, 8, 10, 12, 15, 18, 20, 25]
MONEYLINE_REMAINING = [0.50, 0.40, 0.30, 0.25, 0.20, 0.15, 0.10, 0.05]


@dataclass
class MoneylineVariant:
    """Lead-based moneyline signal: team ahead by min_lead with min_remaining."""

    name: str
    min_lead_points: int
    min_remaining_pct: float


def build_moneyline_variants() -> list[MoneylineVariant]:
    variants = []
    for lead in MONEYLINE_LEADS:
        for rem in MONEYLINE_REMAINING:
            name = f"ml_lead{lead}_rem{int(rem * 100):02d}"
            variants.append(MoneylineVariant(name, lead, rem))
    return variants


# ---------------------------------------------------------------------------
# Market line generation
# ---------------------------------------------------------------------------

DEFAULT_LINE_WINDOW_NBA = 6   # 13 lines: e.g. 219.5..231.5 for final_total=225
DEFAULT_LINE_WINDOW_NCAA = 1  # 3 lines: e.g. 148.5, 149.5, 150.5 for final_total=150


def default_line_window(league: str) -> int:
    """Return the default market-line window for a league."""
    return DEFAULT_LINE_WINDOW_NBA if league == "nba" else DEFAULT_LINE_WINDOW_NCAA


def generate_market_lines(final_total: int, window: int) -> list[float]:
    """Half-point lines from final_total-window+0.5 to final_total+window+0.5.

    NBA example (window=6, final_total=225):
        [219.5, 220.5, ..., 230.5, 231.5]  (13 lines)
    NCAA example (window=1, final_total=150):
        [149.5, 150.5, 151.5]  (3 lines)

    Half-point lines eliminate pushes — every outcome is win or loss.
    """
    return [final_total + offset + 0.5 for offset in range(-window, window + 1)]


# ---------------------------------------------------------------------------
# Event dataclasses
# ---------------------------------------------------------------------------


@dataclass
class SignalEvent:
    game_id: str
    league: str
    season: str
    game_date: str
    home_team: str
    away_team: str
    variant_name: str
    side: str
    line: float
    line_distance: float  # signed: final_total - line (positive = over wins)
    fire_minute: int
    score_at_fire: int
    score_pct: float
    game_remaining_pct: float
    final_total: int
    outcome: str  # 'win' or 'loss' (no pushes with half-point lines)
    margin: float


@dataclass
class MoneylineSignalEvent:
    game_id: str
    league: str
    season: str
    variant_name: str
    fire_minute: int
    leading_team: str
    lead_points: int
    game_remaining_pct: float
    final_winner: str
    outcome: str  # 'win' or 'loss'


# ---------------------------------------------------------------------------
# Replay helpers
# ---------------------------------------------------------------------------


def _regulation_minutes(league: str) -> int:
    return NBA_REGULATION_MINUTES if league == "nba" else NCAA_REGULATION_MINUTES


def replay_game(
    game_rows: pd.DataFrame,
    variants: list[TrendVariant],
    league: str,
    line_window: int | None = None,
) -> list[SignalEvent]:
    """Replay one game through all variants and simulated market lines.

    Generates half-point lines within a window around final_total.
    Returns a list of SignalEvent for each (variant, line) that fires.
    """
    if line_window is None:
        line_window = default_line_window(league)

    first = game_rows.iloc[0]
    final_total = int(first["final_total"])
    game_id = str(first["game_id"])
    season = str(first["season"])
    game_date = str(first["game_date"])
    home_team = str(first["home_team"])
    away_team = str(first["away_team"])

    reg_minutes = _regulation_minutes(league)

    # Filter to regulation minutes only
    reg_rows = game_rows[game_rows["game_minute"].astype(int) <= reg_minutes].copy()
    if reg_rows.empty:
        return []

    reg_rows = reg_rows.sort_values("game_minute")
    minutes = reg_rows["game_minute"].astype(int).values
    scores = reg_rows["combined_total"].astype(int).values

    events: list[SignalEvent] = []
    lines = generate_market_lines(final_total, line_window)

    for line in lines:
        if line <= 0:
            continue

        # Half-point lines: final_total is int, line is X.5 → never equal
        line_distance = final_total - line
        if final_total > line:
            over_outcome = "win"
            under_outcome = "loss"
        else:
            over_outcome = "loss"
            under_outcome = "win"

        margin = final_total - line

        # Precompute score_pct and game_remaining_pct arrays
        score_pcts = scores / line
        game_remaining_pcts = 1.0 - (minutes / reg_minutes)

        for variant in variants:
            # Find first minute where condition fires
            for i in range(len(minutes)):
                if check_trend_condition(
                    float(score_pcts[i]),
                    float(game_remaining_pcts[i]),
                    variant,
                ):
                    outcome = (
                        over_outcome if variant.side == "over" else under_outcome
                    )
                    events.append(
                        SignalEvent(
                            game_id=game_id,
                            league=league,
                            season=season,
                            game_date=game_date,
                            home_team=home_team,
                            away_team=away_team,
                            variant_name=variant.name,
                            side=variant.side,
                            line=line,
                            line_distance=round(line_distance, 1),
                            fire_minute=int(minutes[i]),
                            score_at_fire=int(scores[i]),
                            score_pct=round(float(score_pcts[i]), 4),
                            game_remaining_pct=round(
                                float(game_remaining_pcts[i]), 4
                            ),
                            final_total=final_total,
                            outcome=outcome,
                            margin=margin,
                        )
                    )
                    break  # first fire only

    return events


def replay_game_moneyline(
    game_rows: pd.DataFrame,
    ml_variants: list[MoneylineVariant],
    league: str,
) -> list[MoneylineSignalEvent]:
    """Replay one game for moneyline lead signals."""
    first = game_rows.iloc[0]
    game_id = str(first["game_id"])
    season = str(first["season"])
    home_team = str(first["home_team"])
    away_team = str(first["away_team"])
    final_home = int(first["final_home_score"])
    final_away = int(first["final_away_score"])

    if final_home > final_away:
        final_winner = home_team
    elif final_away > final_home:
        final_winner = away_team
    else:
        return []  # ties shouldn't happen but skip if so

    reg_minutes = _regulation_minutes(league)

    reg_rows = game_rows[game_rows["game_minute"].astype(int) <= reg_minutes].copy()
    if reg_rows.empty:
        return []

    reg_rows = reg_rows.sort_values("game_minute")
    minutes = reg_rows["game_minute"].astype(int).values
    home_scores = reg_rows["home_score"].astype(int).values
    away_scores = reg_rows["away_score"].astype(int).values

    events: list[MoneylineSignalEvent] = []

    for variant in ml_variants:
        for i in range(len(minutes)):
            game_remaining_pct = 1.0 - (minutes[i] / reg_minutes)
            lead = abs(int(home_scores[i]) - int(away_scores[i]))

            if (
                lead >= variant.min_lead_points
                and game_remaining_pct >= variant.min_remaining_pct
            ):
                if home_scores[i] > away_scores[i]:
                    leading_team = home_team
                else:
                    leading_team = away_team

                outcome = "win" if leading_team == final_winner else "loss"
                events.append(
                    MoneylineSignalEvent(
                        game_id=game_id,
                        league=league,
                        season=season,
                        variant_name=variant.name,
                        fire_minute=int(minutes[i]),
                        leading_team=leading_team,
                        lead_points=lead,
                        game_remaining_pct=round(game_remaining_pct, 4),
                        final_winner=final_winner,
                        outcome=outcome,
                    )
                )
                break  # first fire only

    return events


# ---------------------------------------------------------------------------
# Main backtest runner
# ---------------------------------------------------------------------------


def run_backtest(
    league: str,
    variants: list[TrendVariant] | None = None,
    line_window: int | None = None,
    ml_variants: list[MoneylineVariant] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Run full backtest for a league.

    Returns (signal_events_df, moneyline_events_df).
    """
    if variants is None:
        variants = [v for v in SystemConfig().trend_variants if v.enabled]
    if ml_variants is None:
        ml_variants = build_moneyline_variants()

    csv_path = NBA_OUTPUT if league == "nba" else NCAA_OUTPUT
    logger.info("Loading timelines from %s", csv_path)
    df = pd.read_csv(csv_path)
    logger.info("Loaded %d rows across %d games", len(df), df["game_id"].nunique())

    signal_events: list[SignalEvent] = []
    ml_events: list[MoneylineSignalEvent] = []

    game_groups = df.groupby("game_id")
    total_games = len(game_groups)

    for idx, (game_id, game_df) in enumerate(game_groups, 1):
        if idx % 500 == 0:
            logger.info("Processing game %d / %d", idx, total_games)

        signal_events.extend(
            replay_game(game_df, variants, league, line_window)
        )
        ml_events.extend(
            replay_game_moneyline(game_df, ml_variants, league)
        )

    logger.info(
        "Backtest complete: %d signal events, %d moneyline events",
        len(signal_events),
        len(ml_events),
    )

    signal_df = pd.DataFrame(
        [vars(e) for e in signal_events]
    ) if signal_events else pd.DataFrame()

    ml_df = pd.DataFrame(
        [vars(e) for e in ml_events]
    ) if ml_events else pd.DataFrame()

    return signal_df, ml_df
