"""NCAA play-by-play extraction from ESPN undocumented API."""

import json
import logging
from datetime import timedelta

import pandas as pd
from tqdm import tqdm

from .config import (
    ESPN_DELAY,
    ESPN_SCOREBOARD_URL,
    ESPN_SUMMARY_URL,
    NCAA_DATE_RANGES,
    NCAA_HALF_LENGTH,
    NCAA_REGULATION_MINUTES,
    OT_LENGTH,
    RAW_DIR,
    PROCESSED_DIR,
    SEASONS,
    MIN_NCAA_MINUTES,
)
from .transformer import pbp_to_timeline
from .utils import make_session, rate_limit, with_retry

logger = logging.getLogger("historical_data")


def ncaa_period_length(period: int) -> int:
    """Return minutes in the given period (1-2 = 20, 3+ = 5 OT)."""
    return NCAA_HALF_LENGTH if period <= 2 else OT_LENGTH


@with_retry
def _fetch_json(session, url: str, params: dict | None = None) -> dict:
    """Fetch JSON from ESPN API with retry."""
    resp = session.get(url, params=params, timeout=30)
    resp.raise_for_status()
    return resp.json()


def _discover_games(session, season_key: int) -> list[dict]:
    """Discover all games for a season by iterating each date."""
    start_date, end_date = NCAA_DATE_RANGES[season_key]
    checkpoint_path = RAW_DIR / f"ncaa_game_ids_{season_key}.json"

    if checkpoint_path.exists():
        logger.info("Loading cached game IDs from %s", checkpoint_path)
        with open(checkpoint_path) as f:
            return json.load(f)

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    games = []
    seen_ids = set()
    current = start_date
    total_days = (end_date - start_date).days + 1

    logger.info(
        "Discovering NCAA games for %s (%s to %s, %d days)",
        SEASONS[season_key], start_date, end_date, total_days,
    )

    for _ in tqdm(range(total_days), desc=f"NCAA discovery {SEASONS[season_key]}"):
        date_str = current.strftime("%Y%m%d")
        try:
            data = _fetch_json(session, ESPN_SCOREBOARD_URL, {
                "dates": date_str, "limit": "500",
            })
            for event in data.get("events", []):
                eid = event["id"]
                if eid in seen_ids:
                    continue
                seen_ids.add(eid)

                comp = event.get("competitions", [{}])[0]
                status = comp.get("status", {}).get("type", {})
                if not status.get("completed", False):
                    continue

                competitors = comp.get("competitors", [])
                if len(competitors) < 2:
                    continue

                home = away = None
                for c in competitors:
                    if c.get("homeAway") == "home":
                        home = c
                    else:
                        away = c

                if not home or not away:
                    continue

                games.append({
                    "game_id": eid,
                    "game_date": current.isoformat(),
                    "home_team": home["team"].get("displayName", ""),
                    "away_team": away["team"].get("displayName", ""),
                    "home_score": int(home.get("score", 0)),
                    "away_score": int(away.get("score", 0)),
                })
        except Exception as e:
            logger.warning("Scoreboard fetch failed for %s: %s", date_str, e)

        rate_limit(ESPN_DELAY)
        current += timedelta(days=1)

    # Save checkpoint
    with open(checkpoint_path, "w") as f:
        json.dump(games, f)
    logger.info("Discovered %d completed games for %s", len(games), SEASONS[season_key])

    return games


def _extract_game_pbp(session, game: dict) -> pd.DataFrame | None:
    """Fetch and parse PBP for a single NCAA game."""
    try:
        data = _fetch_json(session, ESPN_SUMMARY_URL, {"event": game["game_id"]})
    except Exception as e:
        logger.debug("Summary fetch failed for %s: %s", game["game_id"], e)
        return None

    plays = data.get("plays", [])
    if not plays:
        return None

    rows = []
    for play in plays:
        home_score = play.get("homeScore", 0)
        away_score = play.get("awayScore", 0)
        period_num = play.get("period", {}).get("number", 1)
        clock_str = play.get("clock", {}).get("displayValue", "20:00")

        # Parse clock MM:SS
        clock_min = 0.0
        if isinstance(clock_str, str) and ":" in clock_str:
            parts = clock_str.split(":")
            try:
                clock_min = int(parts[0]) + int(parts[1]) / 60.0
            except (ValueError, IndexError):
                pass

        # Compute game minute
        if period_num <= 2:
            game_minute = (period_num - 1) * NCAA_HALF_LENGTH + (NCAA_HALF_LENGTH - clock_min)
        else:
            game_minute = NCAA_REGULATION_MINUTES + (period_num - 3) * OT_LENGTH + (OT_LENGTH - clock_min)

        rows.append({
            "game_minute_float": game_minute,
            "home_score": home_score,
            "away_score": away_score,
            "period": period_num,
            "clock_remaining": clock_str,
        })

    if not rows:
        return None

    df = pd.DataFrame(rows)
    # Keep only rows where score changes (or first/last per period for anchoring)
    # Actually, keep all rows and let transformer handle dedup via forward-fill
    df = df.sort_values("game_minute_float").reset_index(drop=True)
    return df


def extract_ncaa(seasons: list[int] | None = None) -> None:
    """Extract NCAA minute-by-minute timelines, writing incrementally to CSV.

    Writes game-by-game to the output CSV for memory efficiency.
    """
    if seasons is None:
        seasons = list(SEASONS.keys())

    session = make_session()
    PROCESSED_DIR.mkdir(parents=True, exist_ok=True)

    for season_key in seasons:
        if season_key not in NCAA_DATE_RANGES:
            logger.warning("No date range for season %d", season_key)
            continue

        season_label = SEASONS[season_key]
        games = _discover_games(session, season_key)

        # Load checkpoint of completed game IDs
        checkpoint_path = RAW_DIR / f"ncaa_checkpoint_{season_key}.json"
        completed = set()
        if checkpoint_path.exists():
            with open(checkpoint_path) as f:
                completed = set(json.load(f))

        remaining = [g for g in games if g["game_id"] not in completed]
        logger.info(
            "Season %s: %d games total, %d already done, %d remaining",
            season_label, len(games), len(completed), len(remaining),
        )

        output_path = PROCESSED_DIR / f"ncaa_timelines_{season_key}.csv"
        header_written = output_path.exists()

        success_count = 0
        for game in tqdm(remaining, desc=f"NCAA PBP {season_label}"):
            events_df = _extract_game_pbp(session, game)
            if events_df is None:
                completed.add(game["game_id"])
                _save_checkpoint(checkpoint_path, completed)
                rate_limit(ESPN_DELAY)
                continue

            if events_df["game_minute_float"].max() < MIN_NCAA_MINUTES:
                completed.add(game["game_id"])
                _save_checkpoint(checkpoint_path, completed)
                rate_limit(ESPN_DELAY)
                continue

            tl = pbp_to_timeline(
                events_df=events_df,
                game_id=game["game_id"],
                season=season_label,
                game_date=game["game_date"],
                home_team=game["home_team"],
                away_team=game["away_team"],
                final_home=game["home_score"],
                final_away=game["away_score"],
                regulation_minutes=NCAA_REGULATION_MINUTES,
                period_length_fn=ncaa_period_length,
            )

            if tl is not None:
                tl.to_csv(output_path, mode="a", header=not header_written, index=False)
                header_written = True
                success_count += 1

            completed.add(game["game_id"])
            _save_checkpoint(checkpoint_path, completed)
            rate_limit(ESPN_DELAY)

        logger.info(
            "Season %s complete: %d game timelines extracted", season_label, success_count
        )

    # Combine per-season files into one
    _combine_season_files()


def _save_checkpoint(path, completed: set) -> None:
    """Save completed game IDs checkpoint."""
    with open(path, "w") as f:
        json.dump(list(completed), f)


def _combine_season_files() -> None:
    """Combine per-season NCAA files into a single output file."""
    from .config import NCAA_OUTPUT

    parts = sorted(PROCESSED_DIR.glob("ncaa_timelines_*.csv"))
    if not parts:
        return

    dfs = [pd.read_csv(p) for p in parts]
    combined = pd.concat(dfs, ignore_index=True)
    combined.to_csv(NCAA_OUTPUT, index=False)
    logger.info("Combined NCAA output: %d rows → %s", len(combined), NCAA_OUTPUT)
