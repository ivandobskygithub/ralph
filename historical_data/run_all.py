"""Run both NBA and NCAA extractions sequentially."""

import argparse

from .config import SEASONS
from .utils import setup_logging


def main():
    parser = argparse.ArgumentParser(description="Extract all historical timeline data")
    parser.add_argument(
        "--seasons", nargs="*", type=int, default=None,
        help=f"Season start years to extract (default: all {list(SEASONS.keys())})",
    )
    parser.add_argument("--nba-only", action="store_true", help="Only run NBA extraction")
    parser.add_argument("--ncaa-only", action="store_true", help="Only run NCAA extraction")
    args = parser.parse_args()

    logger = setup_logging()
    seasons = args.seasons or list(SEASONS.keys())

    if not args.ncaa_only:
        logger.info("=== NBA Extraction ===")
        from .run_nba import main as run_nba_main
        # Override sys.argv for sub-main
        import sys
        orig_argv = sys.argv
        sys.argv = ["run_nba"]
        if args.seasons:
            sys.argv.extend(["--seasons"] + [str(s) for s in seasons])
        try:
            run_nba_main()
        finally:
            sys.argv = orig_argv

    if not args.nba_only:
        logger.info("=== NCAA Extraction ===")
        from .run_ncaa import main as run_ncaa_main
        import sys
        orig_argv = sys.argv
        sys.argv = ["run_ncaa"]
        if args.seasons:
            sys.argv.extend(["--seasons"] + [str(s) for s in seasons])
        try:
            run_ncaa_main()
        finally:
            sys.argv = orig_argv


if __name__ == "__main__":
    main()
