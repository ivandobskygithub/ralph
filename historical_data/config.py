"""Constants and configuration for historical data extraction."""

from datetime import date
from pathlib import Path

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
RAW_DIR = DATA_DIR / "raw"
PROCESSED_DIR = DATA_DIR / "processed"

# Seasons to extract
SEASONS = {
    2022: "2022-23",
    2023: "2023-24",
    2024: "2024-25",
}

# NCAA season date ranges (approximate regular season + tournament)
NCAA_DATE_RANGES = {
    2022: (date(2022, 11, 7), date(2023, 4, 4)),
    2023: (date(2023, 11, 6), date(2024, 4, 8)),
    2024: (date(2024, 11, 4), date(2025, 4, 7)),
}

# Game structure constants
NBA_PERIOD_LENGTH = 12  # minutes
NCAA_HALF_LENGTH = 20  # minutes
OT_LENGTH = 5  # minutes
NBA_REGULATION_MINUTES = 48
NCAA_REGULATION_MINUTES = 40

# Rate limiting
ESPN_DELAY = 0.4  # seconds between ESPN API requests
NBA_API_DELAY = 1.0  # seconds between NBA API requests

# shufinskiy/nba_data GitHub raw base URL
NBA_DATA_BASE_URL = (
    "https://raw.githubusercontent.com/shufinskiy/nba_data/main/play_by_play"
)

# Output files
NBA_OUTPUT = PROCESSED_DIR / "nba_timelines.csv"
NCAA_OUTPUT = PROCESSED_DIR / "ncaa_timelines.csv"

# NBA game ID prefixes
NBA_REGULAR_SEASON_PREFIX = "002"
NBA_PLAYOFFS_PREFIX = "004"
VALID_NBA_PREFIXES = (NBA_REGULAR_SEASON_PREFIX, NBA_PLAYOFFS_PREFIX)

# Minimum data thresholds
MIN_NBA_MINUTES = 20
MIN_NCAA_MINUTES = 20

# ESPN endpoints
ESPN_SCOREBOARD_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/basketball"
    "/mens-college-basketball/scoreboard"
)
ESPN_SUMMARY_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/basketball"
    "/mens-college-basketball/summary"
)
