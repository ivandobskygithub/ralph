"""Cross-sport game finality detection and outcome grading.

The Kambi live feed simply stops at (or sometimes before) the final whistle —
there is no explicit "game ended" event. Settling positions or grading signals
against the *last seen* game state is therefore unsafe: if the feed dropped in
Q3, the "final" total undercounts and every under grades as a win.

A game state only counts as final when ALL of:
  1. its market has been marked 'ended',
  2. the state is old enough that no further updates are coming, and
  3. the clock/period evidence says regulation (or OT) actually completed.
"""

from __future__ import annotations

from datetime import datetime, timezone

from arb import football as fb
from arb import hockey as hk
from arb.signal_engine import _FIRST_HALF_PERIODS, compute_game_progress

FOOTBALL_LEAGUES = frozenset({
    "premier_league", "la_liga", "bundesliga", "serie_a", "ligue_1",
    "mls", "liga_mx", "super_lig", "eredivisie", "primeira_liga",
    "superliga", "serie_a_brazil", "saudi_pro_league", "k_league", "j_league",
    "a_league", "eliteserien", "superliga_romania", "primera_a",
    "primera_chile", "fortuna_liga", "super_league_china", "botola_pro",
    "liga_1_peru",
})

BASKETBALL_LEAGUES = frozenset({"nba", "ncaab"})

# A state must be at least this old before we trust it as the last word.
FINAL_STATE_MIN_AGE_SEC = 600.0
# Regulation must be essentially complete.
FINAL_PROGRESS_MIN = 0.999

# First-half periods for total_h1 grading (matches signal_engine's set).
FIRST_HALF_PERIODS = tuple(_FIRST_HALF_PERIODS)


def _state_age_seconds(state: dict, now: datetime | None = None) -> float:
    captured = state.get("captured_at")
    if not captured:
        return 0.0
    try:
        ts = datetime.fromisoformat(str(captured)).replace(tzinfo=timezone.utc)
    except ValueError:
        return 0.0
    now = now or datetime.now(timezone.utc)
    return (now - ts).total_seconds()


def is_final_game_state(
    state: dict,
    league: str,
    now: datetime | None = None,
    min_age_sec: float = FINAL_STATE_MIN_AGE_SEC,
) -> bool:
    """True when this game state can be trusted as the final score."""
    if _state_age_seconds(state, now) < min_age_sec:
        return False

    period = state.get("period") or ""
    clock_min = state.get("game_clock_minutes") or state.get("clock_minutes") or 0
    clock_sec = state.get("game_clock_seconds") or state.get("clock_seconds") or 0
    clock_running = bool(state.get("clock_running"))

    if league == "nhl":
        p = hk.normalize_period(period)
        if hk.is_game_ended(p):
            return True
        if hk.is_overtime(p):
            # Can't measure OT progress; trust only a stopped clock + old state.
            return not clock_running
        return hk.compute_game_progress(p, clock_min, clock_sec) >= FINAL_PROGRESS_MIN

    if league in FOOTBALL_LEAGUES:
        p = fb.normalize_period(period)
        if fb.is_game_ended(p):
            return True
        if fb.is_halftime(p):
            return False
        return fb.compute_game_progress(p, clock_min, clock_sec) >= FINAL_PROGRESS_MIN

    # Basketball. An UNKNOWN league must never fall through to basketball
    # math: a 90-minute match graded with 48-minute regulation would look
    # "final" at minute 48 and book mid-game scores as final PnL.
    if league not in BASKETBALL_LEAGUES:
        return False
    if period.upper().startswith("OT") or period.startswith("Overtime"):
        return not clock_running
    progress = compute_game_progress(period, clock_min, clock_sec, league)
    return progress >= FINAL_PROGRESS_MIN


async def get_final_state(store, market: dict) -> dict | None:
    """Return the last game state for the market, or None if not trustworthy."""
    state = await store.get_final_game_score(market["id"])
    if state is None:
        return None
    if not is_final_game_state(state, market.get("league") or ""):
        return None
    return state


async def get_first_half_final_score(store, market_id: int) -> dict | None:
    """Last game state captured during the first half (for total_h1 grading)."""
    return await store.get_last_state_in_periods(market_id, list(FIRST_HALF_PERIODS))


def grade_totals(side: str, final_total: float, line: float) -> str:
    """Grade a totals position: side is 'YES' (over) or 'NO' (under).

    Returns 'win', 'loss', or 'push' (integer line landed exactly).
    """
    if final_total > line:
        return "win" if side == "YES" else "loss"
    if final_total < line:
        return "win" if side == "NO" else "loss"
    return "push"


def grade_moneyline(side: str, yes_won: bool) -> str:
    """Grade a moneyline position. A draw counts as yes_won=False (NO wins)."""
    if side == "YES":
        return "win" if yes_won else "loss"
    return "loss" if yes_won else "win"


def settlement_exit(outcome: str, entry_price: float, shares: float) -> tuple[float, float, str]:
    """Map a graded outcome to (exit_price, pnl, position_status)."""
    if outcome == "win":
        return 1.0, (1.0 - entry_price) * shares, "exited_profit"
    if outcome == "loss":
        return 0.0, -entry_price * shares, "exited_stoploss"
    # push: resolves at half value
    pnl = (0.5 - entry_price) * shares
    return 0.5, pnl, ("exited_profit" if pnl >= 0 else "exited_stoploss")
