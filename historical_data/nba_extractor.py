"""NBA play-by-play extraction from shufinskiy/nba_data with nba_api fallback."""

import io
import logging
import tarfile

import pandas as pd
from tqdm import tqdm

from .config import (
    NBA_PERIOD_LENGTH,
    NBA_REGULATION_MINUTES,
    OT_LENGTH,
    RAW_DIR,
    SEASONS,
    VALID_NBA_PREFIXES,
    MIN_NBA_MINUTES,
    NBA_API_DELAY,
)
from .transformer import pbp_to_timeline
from .utils import make_session, rate_limit, with_retry

logger = logging.getLogger("historical_data")

# Map season start year to shufinskiy dataset file names.
# shufinskiy uses the ending year (e.g. 2022-23 season = "2023").
# v1 (nbastats) is available through 2024; 2025 only has v3.
DATASET_FILES = {
    2022: [
        ("nbastats_2023", "v1"),
        ("nbastats_po_2023", "v1"),
    ],
    2023: [
        ("nbastats_2024", "v1"),
        ("nbastats_po_2024", "v1"),
    ],
    2024: [
        ("nbastatsv3_2025", "v3"),
        # No playoffs file yet for 2024-25
    ],
}


def nba_period_length(period: int) -> int:
    """Return minutes in the given period (1-4 = 12, 5+ = 5)."""
    return NBA_PERIOD_LENGTH if period <= 4 else OT_LENGTH


def _download_dataset(session, name: str) -> pd.DataFrame | None:
    """Download and extract a tar.xz dataset from shufinskiy/nba_data."""
    url = f"https://github.com/shufinskiy/nba_data/raw/main/datasets/{name}.tar.xz"
    local_path = RAW_DIR / f"{name}.csv"

    if local_path.exists():
        logger.info("Using cached %s", local_path)
        return pd.read_csv(local_path, low_memory=False)

    logger.info("Downloading %s ...", url)
    try:
        resp = _fetch_url(session, url)
        resp.raise_for_status()
    except Exception:
        logger.warning("Failed to download %s, skipping", name)
        return None

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:xz") as tar:
        for member in tar.getmembers():
            if member.name.endswith(".csv"):
                f = tar.extractfile(member)
                if f is None:
                    continue
                data = f.read()
                local_path.write_bytes(data)
                return pd.read_csv(io.BytesIO(data), low_memory=False)

    logger.warning("No CSV found in %s archive", name)
    return None


@with_retry
def _fetch_url(session, url: str):
    return session.get(url, timeout=120)


# ---------------------------------------------------------------------------
# v1 format helpers (nbastats): SCORE = "AWAY - HOME", PCTIMESTRING, PERIOD
# ---------------------------------------------------------------------------

def _parse_score_v1(score_str: str) -> tuple[int, int] | None:
    """Parse 'AWAY - HOME' score string → (home, away)."""
    if not isinstance(score_str, str) or " - " not in score_str:
        return None
    parts = score_str.strip().split(" - ")
    if len(parts) != 2:
        return None
    try:
        away, home = int(parts[0].strip()), int(parts[1].strip())
        return home, away
    except ValueError:
        return None


def _clock_to_minutes(pctimestring: str) -> float:
    """Convert 'MM:SS' clock string to fractional minutes remaining."""
    if not isinstance(pctimestring, str) or ":" not in pctimestring:
        return 0.0
    parts = pctimestring.split(":")
    try:
        return int(parts[0]) + int(parts[1]) / 60.0
    except (ValueError, IndexError):
        return 0.0


def _compute_game_minute(period: int, clock_remaining_min: float) -> float:
    """Convert period + clock remaining to absolute game minute."""
    if period <= 4:
        return (period - 1) * NBA_PERIOD_LENGTH + (NBA_PERIOD_LENGTH - clock_remaining_min)
    else:
        return NBA_REGULATION_MINUTES + (period - 5) * OT_LENGTH + (OT_LENGTH - clock_remaining_min)


def _extract_v1(pbp: pd.DataFrame, season_key: int) -> list[pd.DataFrame]:
    """Process v1-format (nbastats) PBP DataFrame into per-game timelines."""
    season_label = SEASONS[season_key]
    timelines = []

    pbp = pbp.copy()
    pbp["GAME_ID"] = pbp["GAME_ID"].astype(str).str.zfill(10)
    pbp = pbp[pbp["GAME_ID"].str[:3].isin(VALID_NBA_PREFIXES)]

    scoring = pbp[pbp["SCORE"].notna() & (pbp["SCORE"] != "")].copy()
    if scoring.empty:
        return timelines

    parsed = scoring["SCORE"].apply(_parse_score_v1)
    valid = parsed.notna()
    scoring = scoring[valid].copy()
    parsed = parsed[valid]
    scoring["home_score"] = parsed.apply(lambda x: x[0])
    scoring["away_score"] = parsed.apply(lambda x: x[1])
    scoring["clock_remaining_min"] = scoring["PCTIMESTRING"].apply(_clock_to_minutes)
    scoring["game_minute_float"] = scoring.apply(
        lambda r: _compute_game_minute(int(r["PERIOD"]), r["clock_remaining_min"]),
        axis=1,
    )
    scoring["period"] = scoring["PERIOD"].astype(int)
    scoring["clock_remaining"] = scoring["PCTIMESTRING"]

    game_ids = scoring["GAME_ID"].unique()
    logger.info("Processing %d NBA games (v1) for season %s", len(game_ids), season_label)

    for gid in tqdm(game_ids, desc=f"NBA {season_label}"):
        tl = _process_game_v1(scoring, gid, season_label, pbp)
        if tl is not None:
            timelines.append(tl)

    return timelines


def _process_game_v1(scoring, gid, season_label, full_pbp):
    """Build timeline for one game from v1 data."""
    game_events = scoring[scoring["GAME_ID"] == gid].sort_values("game_minute_float")
    if game_events["game_minute_float"].max() < MIN_NBA_MINUTES:
        return None

    # Team detection: look at all PBP rows for this game
    game_all = full_pbp[full_pbp["GAME_ID"] == gid]
    home_team, away_team = "", ""
    if "PLAYER1_TEAM_ABBREVIATION" in game_all.columns:
        teams = game_all["PLAYER1_TEAM_ABBREVIATION"].dropna().unique()
        if len(teams) >= 2:
            # In v1, the score is "AWAY - HOME". We can try to identify which team
            # is home by looking at the first row with HOMEDESCRIPTION
            home_rows = game_all[game_all["HOMEDESCRIPTION"].notna() & (game_all["HOMEDESCRIPTION"] != "")]
            if not home_rows.empty:
                home_team_candidates = home_rows["PLAYER1_TEAM_ABBREVIATION"].dropna().unique()
                if len(home_team_candidates) >= 1:
                    home_team = str(home_team_candidates[0])
                    away_team = str([t for t in teams if t != home_team][0]) if len(teams) >= 2 else ""
                else:
                    home_team, away_team = str(teams[0]), str(teams[1])
            else:
                home_team, away_team = str(teams[0]), str(teams[1])

    # Game date from WCTIMESTRING is unreliable; leave blank
    game_date = ""

    final_home = int(game_events.iloc[-1]["home_score"])
    final_away = int(game_events.iloc[-1]["away_score"])

    return pbp_to_timeline(
        events_df=game_events[["game_minute_float", "home_score", "away_score",
                                "period", "clock_remaining"]],
        game_id=gid,
        season=season_label,
        game_date=game_date,
        home_team=home_team,
        away_team=away_team,
        final_home=final_home,
        final_away=final_away,
        regulation_minutes=NBA_REGULATION_MINUTES,
        period_length_fn=nba_period_length,
    )


# ---------------------------------------------------------------------------
# v3 format helpers (nbastatsv3): scoreHome, scoreAway, clock, period, gameId
# ---------------------------------------------------------------------------

def _parse_v3_clock(clock_str: str) -> float:
    """Parse v3 clock format 'PTMMS.SSS' or 'MM:SS' to minutes remaining."""
    if not isinstance(clock_str, str):
        return 0.0
    # v3 sometimes uses ISO duration format like "PT05M30.00S"
    if clock_str.startswith("PT"):
        import re
        m = re.match(r"PT(\d+)M([\d.]+)S", clock_str)
        if m:
            return int(m.group(1)) + float(m.group(2)) / 60.0
        # PT00.0S = 0 minutes
        m = re.match(r"PT([\d.]+)S", clock_str)
        if m:
            return float(m.group(1)) / 60.0
        return 0.0
    # Fallback to MM:SS
    return _clock_to_minutes(clock_str)


def _extract_v3(pbp: pd.DataFrame, season_key: int) -> list[pd.DataFrame]:
    """Process v3-format (nbastatsv3) PBP DataFrame into per-game timelines."""
    season_label = SEASONS[season_key]
    timelines = []

    pbp = pbp.copy()
    pbp["gameId"] = pbp["gameId"].astype(str).str.zfill(10)
    pbp = pbp[pbp["gameId"].str[:3].isin(VALID_NBA_PREFIXES)]

    # v3 has scoreHome and scoreAway on every row
    pbp["home_score"] = pd.to_numeric(pbp["scoreHome"], errors="coerce").fillna(0).astype(int)
    pbp["away_score"] = pd.to_numeric(pbp["scoreAway"], errors="coerce").fillna(0).astype(int)
    pbp["period_num"] = pd.to_numeric(pbp["period"], errors="coerce").fillna(1).astype(int)
    pbp["clock_remaining_min"] = pbp["clock"].apply(_parse_v3_clock)
    pbp["game_minute_float"] = pbp.apply(
        lambda r: _compute_game_minute(r["period_num"], r["clock_remaining_min"]),
        axis=1,
    )
    pbp["clock_remaining"] = pbp["clock"]

    # Keep only rows where score is > 0 (skip pre-game rows)
    # or where score changes from previous row
    scoring = pbp[(pbp["home_score"] > 0) | (pbp["away_score"] > 0)].copy()
    if scoring.empty:
        return timelines

    game_ids = scoring["gameId"].unique()
    logger.info("Processing %d NBA games (v3) for season %s", len(game_ids), season_label)

    for gid in tqdm(game_ids, desc=f"NBA {season_label}"):
        game_events = scoring[scoring["gameId"] == gid].sort_values("game_minute_float")
        if game_events["game_minute_float"].max() < MIN_NBA_MINUTES:
            continue

        # v3 has teamTricode
        teams = game_events["teamTricode"].dropna().unique()
        home_team = str(teams[0]) if len(teams) >= 1 else ""
        away_team = str(teams[1]) if len(teams) >= 2 else ""

        game_date = ""
        final_home = int(game_events.iloc[-1]["home_score"])
        final_away = int(game_events.iloc[-1]["away_score"])

        tl = pbp_to_timeline(
            events_df=game_events[["game_minute_float", "home_score", "away_score",
                                    "period_num", "clock_remaining"]].rename(
                columns={"period_num": "period"}
            ),
            game_id=gid,
            season=season_label,
            game_date=game_date,
            home_team=home_team,
            away_team=away_team,
            final_home=final_home,
            final_away=final_away,
            regulation_minutes=NBA_REGULATION_MINUTES,
            period_length_fn=nba_period_length,
        )
        if tl is not None:
            timelines.append(tl)

    return timelines


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def extract_nba(seasons: list[int] | None = None) -> pd.DataFrame:
    """Extract NBA minute-by-minute timelines for given seasons."""
    if seasons is None:
        seasons = list(SEASONS.keys())

    session = make_session()
    all_timelines = []

    for season_key in seasons:
        if season_key not in DATASET_FILES:
            logger.warning("No dataset mapping for season %d", season_key)
            continue

        for ds_name, fmt in DATASET_FILES[season_key]:
            df = _download_dataset(session, ds_name)
            if df is None:
                logger.info("Primary download failed for %s, trying nba_api fallback", ds_name)
                is_playoffs = "_po_" in ds_name
                df = _fallback_nba_api(season_key, is_playoffs)
                if df is None:
                    continue
                # Fallback always returns v1 format
                fmt = "v1"

            if fmt == "v3":
                timelines = _extract_v3(df, season_key)
            else:
                timelines = _extract_v1(df, season_key)

            all_timelines.extend(timelines)
            logger.info("Got %d game timelines from %s", len(timelines), ds_name)

    if not all_timelines:
        return pd.DataFrame()

    return pd.concat(all_timelines, ignore_index=True)


def _fallback_nba_api(season_key: int, playoffs: bool = False) -> pd.DataFrame | None:
    """Fallback: use nba_api to fetch PBP data game by game."""
    try:
        from nba_api.stats.endpoints import LeagueGameFinder, PlayByPlayV2
    except ImportError:
        logger.warning("nba_api not available for fallback")
        return None

    season_str = SEASONS[season_key]
    season_type = "Playoffs" if playoffs else "Regular Season"

    logger.info("Fetching game list via nba_api for %s %s", season_str, season_type)
    try:
        finder = LeagueGameFinder(
            league_id_nullable="00",
            season_nullable=season_str,
            season_type_nullable=season_type,
        )
        games = finder.get_data_frames()[0]
    except Exception as e:
        logger.error("LeagueGameFinder failed: %s", e)
        return None

    game_ids = games["GAME_ID"].unique()
    logger.info("Found %d games, fetching PBP...", len(game_ids))

    all_pbp = []
    for gid in tqdm(game_ids, desc=f"nba_api {season_str}"):
        try:
            pbp = PlayByPlayV2(game_id=gid)
            df = pbp.get_data_frames()[0]
            all_pbp.append(df)
        except Exception as e:
            logger.debug("PBP fetch failed for %s: %s", gid, e)
        rate_limit(NBA_API_DELAY)

    if not all_pbp:
        return None

    return pd.concat(all_pbp, ignore_index=True)
