"""Entry point for NCAA historical data extraction."""

import argparse
import sys

from .config import NCAA_OUTPUT, SEASONS
from .ncaa_extractor import extract_ncaa
from .utils import setup_logging


def main():
    parser = argparse.ArgumentParser(description="Extract NCAA minute-by-minute timelines")
    parser.add_argument(
        "--seasons", nargs="*", type=int, default=None,
        help=f"Season start years to extract (default: all {list(SEASONS.keys())})",
    )
    args = parser.parse_args()

    logger = setup_logging()
    logger.info("Starting NCAA extraction")

    seasons = args.seasons or list(SEASONS.keys())
    for s in seasons:
        if s not in SEASONS:
            logger.error("Unknown season: %d. Valid: %s", s, list(SEASONS.keys()))
            sys.exit(1)

    extract_ncaa(seasons)

    if NCAA_OUTPUT.exists():
        import pandas as pd
        df = pd.read_csv(NCAA_OUTPUT)
        print(f"\nDone! {df['game_id'].nunique()} games, {len(df)} rows → {NCAA_OUTPUT}")
    else:
        print("No output produced.")


if __name__ == "__main__":
    main()
