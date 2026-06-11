"""CLI entry point for running the historical backtest."""

from __future__ import annotations

import argparse
import logging
import time
from pathlib import Path

import pandas as pd

from historical_data.backtest_report import (
    generate_moneyline_summary,
    generate_robustness_report,
    generate_season_breakdown,
    generate_variant_summary,
)
from historical_data.backtester import (
    DEFAULT_LINE_WINDOW_NBA,
    DEFAULT_LINE_WINDOW_NCAA,
    build_moneyline_variants,
    run_backtest,
)
from historical_data.config import DATA_DIR

logger = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backtest trend signals on historical timeline data."
    )
    parser.add_argument(
        "--league",
        choices=["nba", "ncaa", "both"],
        default="both",
        help="Which league(s) to backtest (default: both)",
    )
    parser.add_argument(
        "--line-window-nba",
        type=int,
        default=None,
        help=(
            f"NBA half-point lines window around final_total "
            f"(default: {DEFAULT_LINE_WINDOW_NBA}, producing {2 * DEFAULT_LINE_WINDOW_NBA + 1} lines per game)"
        ),
    )
    parser.add_argument(
        "--line-window-ncaa",
        type=int,
        default=None,
        help=(
            f"NCAA half-point lines window around final_total "
            f"(default: {DEFAULT_LINE_WINDOW_NCAA}, producing {2 * DEFAULT_LINE_WINDOW_NCAA + 1} lines per game)"
        ),
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DATA_DIR / "backtest_results",
        help="Directory for output CSVs",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(message)s",
        datefmt="%H:%M:%S",
    )

    output_dir: Path = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)

    leagues = ["nba", "ncaa"] if args.league == "both" else [args.league]

    all_signals: list[pd.DataFrame] = []
    all_ml: list[pd.DataFrame] = []

    for league in leagues:
        logger.info("=== Running backtest for %s ===", league.upper())
        t0 = time.perf_counter()

        line_window = (
            args.line_window_nba if league == "nba" else args.line_window_ncaa
        )

        signal_df, ml_df = run_backtest(
            league=league,
            line_window=line_window,
            ml_variants=build_moneyline_variants(),
        )

        elapsed = time.perf_counter() - t0
        logger.info("%s backtest completed in %.1f seconds", league.upper(), elapsed)

        if not signal_df.empty:
            all_signals.append(signal_df)
        if not ml_df.empty:
            all_ml.append(ml_df)

    # Combine results across leagues
    signals_combined = pd.concat(all_signals, ignore_index=True) if all_signals else pd.DataFrame()
    ml_combined = pd.concat(all_ml, ignore_index=True) if all_ml else pd.DataFrame()

    # Write raw events
    if not signals_combined.empty:
        signals_combined.to_csv(output_dir / "signal_events.csv", index=False)
        logger.info("Wrote signal_events.csv (%d rows)", len(signals_combined))

    if not ml_combined.empty:
        ml_combined.to_csv(output_dir / "moneyline_events.csv", index=False)
        logger.info("Wrote moneyline_events.csv (%d rows)", len(ml_combined))

    # Generate reports
    if not signals_combined.empty:
        summary = generate_variant_summary(signals_combined)
        if not summary.empty:
            summary.to_csv(output_dir / "variant_summary.csv", index=False)
            logger.info("Wrote variant_summary.csv (%d rows)", len(summary))

            # Print top 20 to console
            print("\n=== Top 20 Variants by Win Rate ===")
            cols = ["variant_name", "side", "league", "fires", "win_rate", "fire_rate", "avg_fire_minute"]
            available = [c for c in cols if c in summary.columns]
            print(summary[available].head(20).to_string(index=False))

        robustness = generate_robustness_report(signals_combined)
        if not robustness.empty:
            robustness.to_csv(output_dir / "robustness_report.csv", index=False)
            logger.info("Wrote robustness_report.csv (%d rows)", len(robustness))

        season = generate_season_breakdown(signals_combined)
        if not season.empty:
            season.to_csv(output_dir / "season_breakdown.csv", index=False)
            logger.info("Wrote season_breakdown.csv (%d rows)", len(season))

    if not ml_combined.empty:
        ml_summary = generate_moneyline_summary(ml_combined)
        if not ml_summary.empty:
            ml_summary.to_csv(output_dir / "moneyline_summary.csv", index=False)
            logger.info("Wrote moneyline_summary.csv (%d rows)", len(ml_summary))

            print("\n=== Top 20 Moneyline Variants by Win Rate ===")
            cols = ["variant_name", "league", "fires", "win_rate", "avg_lead_points", "avg_remaining_pct"]
            available = [c for c in cols if c in ml_summary.columns]
            print(ml_summary[available].head(20).to_string(index=False))

    print(f"\nResults written to {output_dir}")


if __name__ == "__main__":
    main()
