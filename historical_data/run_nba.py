"""Entry point for NBA historical data extraction."""

import argparse
import sys

from .config import NBA_OUTPUT, PROCESSED_DIR, SEASONS
from .nba_extractor import extract_nba
from .utils import setup_logging


def main():
    parser = argparse.ArgumentParser(description="Extract NBA minute-by-minute timelines")
    parser.add_argument(
        "--seasons", nargs="*", type=int, default=None,
        help=f"Season start years to extract (default: all {list(SEASONS.keys())})",
    )
    args = parser.parse_args()

    logger = setup_logging()
    logger.info("Starting NBA extraction")

    seasons = args.seasons or list(SEASONS.keys())
    for s in seasons:
        if s not in SEASONS:
            logger.error("Unknown season: %d. Valid: %s", s, list(SEASONS.keys()))
            sys.exit(1)

    PROCESSED_DIR.mkdir(parents=True, exist_ok=True)

    df = extract_nba(seasons)
    if df.empty:
        logger.warning("No data extracted!")
        return

    df.to_csv(NBA_OUTPUT, index=False)
    logger.info("Wrote %d rows (%d games) to %s",
                len(df), df["game_id"].nunique(), NBA_OUTPUT)
    print(f"\nDone! {df['game_id'].nunique()} games, {len(df)} rows → {NBA_OUTPUT}")


if __name__ == "__main__":
    main()
