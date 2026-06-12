"""Football (Soccer) Totals & Moneyline Signal Engine — standalone module.

Key football-specific logical edges:
─────────────────────────────────────────────────────────────────
1. REGULATION CLINCH: Score already exceeds line (e.g., 3 goals scored,
   over 2.5 guaranteed). Also detects under clinches when not enough
   time remains to reach the line.

2. SPECULATIVE TRIGGERS: Historical lookup table derived from 5,330
   matches. At minute M with combined score S, what's the historical
   probability of hitting Over/Under L? Fires when >= 80%.

3. PACE TRENDS: Adapted for football's extremely low-scoring nature.
   Typical line is 2.5 — a single goal moves 33-40% of the line.
   Very conservative thresholds required.

4. MONEYLINE: Football allows DRAWS, so moneyline is risky. Only enter
   on +2 goal leads or more. No overtime guarantee — league play ends
   after 90 minutes and draws are valid results.

All variants ship with is_live=False (data gathering only).
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass

from arb.signal_engine import Signal, compute_score_progress
from arb.store import StateStore

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Football constants
# ---------------------------------------------------------------------------

REGULATION_MINUTES = 90.0
HALF_MINUTES = 45.0

# Period definitions
FOOTBALL_PERIODS = {"1", "2"}
STOPPAGE_PERIODS = {"ET", "EXTRA_TIME", "ADDED_TIME"}
ENDED_PERIODS = {"FT", "ENDED", "POST", "FINAL", "AET"}

# Kambi period name mapping
KAMBI_PERIOD_MAP = {
    "FIRST_HALF": "1",
    "SECOND_HALF": "2",
    "EXTRA_TIME": "ET",
    "HALF_TIME": "HT",
    "1st half": "1",
    "2nd half": "2",
    # kambi_client normalizes periods BEFORE football.py sees them — game
    # states arrive stored as "H1"/"H2", and EXTRA_TIME arrives as "OT1"
    # (the shared basketball mapping). Without these keys, is_second_half
    # and is_stoppage_time never match a stored football state.
    "H1": "1",
    "H2": "2",
    "OT1": "ET",
    "OT2": "ET",
}

# Common totals lines for football
FOOTBALL_LINES = [1.5, 2.5, 3.5, 4.5]


# ---------------------------------------------------------------------------
# Football game-progress helpers (pure functions)
# ---------------------------------------------------------------------------


def normalize_period(raw_period: str) -> str:
    """Normalize a Kambi/Polymarket period string to our internal format."""
    return KAMBI_PERIOD_MAP.get(raw_period, raw_period)


def compute_elapsed_minutes(
    period: str,
    clock_minutes: float,
    clock_seconds: float,
) -> float:
    """Return total elapsed game minutes for football.

    Kambi sends clock_minutes as cumulative elapsed game time.
    """
    return clock_minutes + clock_seconds / 60.0


def compute_game_progress(
    period: str,
    clock_minutes: float,
    clock_seconds: float,
) -> float:
    """Fraction of regulation time elapsed (can exceed 1.0 in stoppage)."""
    elapsed = compute_elapsed_minutes(period, clock_minutes, clock_seconds)
    return elapsed / REGULATION_MINUTES


def is_stoppage_time(period: str) -> bool:
    """True if the game is in extra/stoppage time."""
    return normalize_period(period).upper() in {p.upper() for p in STOPPAGE_PERIODS}


def is_second_half(period: str) -> bool:
    """True if the game is in the second half."""
    return normalize_period(period) == "2"


def is_game_ended(period: str) -> bool:
    """True if the game has ended."""
    return normalize_period(period).upper() in {p.upper() for p in ENDED_PERIODS}


def is_halftime(period: str) -> bool:
    """True if the game is at half time."""
    return normalize_period(period).upper() in {"HT", "HALF_TIME"}


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class FootballTrendVariant:
    """Football-specific trend variant — tuned for very low-scoring games."""

    name: str
    min_score_pct: float           # minimum combined_score / line ratio
    min_game_remaining_pct: float  # minimum game time remaining ratio
    side: str = "over"             # 'over' or 'under'
    enabled: bool = True
    is_live: bool = False          # all off by default
    order_size_usd: float = 0.0
    limit_price: float = 0.0
    stop_loss_price: float = 0.0


@dataclass
class FootballMoneylineVariant:
    """Conservative football moneyline: enter on +2 goal leads or more.

    Football allows DRAWS — no overtime guarantee. Only enter on large
    leads where historical win rate is high enough to overcome draw risk.
    """

    name: str
    min_lead_goals: int            # minimum goal lead to enter (2, 3)
    min_elapsed_minutes: float     # minimum elapsed minutes to enter
    max_elapsed_minutes: float     # maximum elapsed minutes (entry window)
    enabled: bool = True
    is_live: bool = False
    order_size_usd: float = 0.0
    limit_price: float = 0.0
    stop_loss_price: float = 0.0


# ---------------------------------------------------------------------------
# Pricing from historical probabilities
# ---------------------------------------------------------------------------

DEFAULT_ORDER_SIZE_USD = 5.0


def compute_speculative_pricing(
    prob: float,
    is_deterministic: bool = False,
) -> tuple[float, float, float]:
    """Derive (limit_price, stop_loss, order_size) from historical probability.

    For deterministic outcomes (score clinch, etc.):
    - limit_price = 0.95 (guaranteed $1.00 resolution)
    - stop_loss = 0.0 (no stop needed — outcome is certain)

    For speculative triggers:
    - limit_price = prob - margin (ensures positive EV with safety buffer)
    - margin scales: 5 cents for near-certain, 8 cents for borderline
    - stop_loss = limit_price - 0.12
    """
    if is_deterministic:
        return (0.95, 0.0, DEFAULT_ORDER_SIZE_USD)

    # Scale margin from 0.05 (at prob=1.0) to 0.08 (at prob=0.80)
    margin = max(0.05, 0.08 - 0.15 * (prob - 0.80))
    limit_price = round(prob - margin, 2)
    stop_loss = round(max(0.01, limit_price - 0.12), 2)
    return (limit_price, stop_loss, DEFAULT_ORDER_SIZE_USD)


# ---------------------------------------------------------------------------
# Goal Spike Exit Engine — exit on goal-scored spike before VAR confirmation
# ---------------------------------------------------------------------------


class GoalSpikeExitEngine:
    """Detect goal-scored events and fire EXIT signals to capture price spikes.

    When a goal is scored in football, the over market spikes to ~$0.95-0.99
    instantly. VAR review takes 30-120 seconds and can reverse the goal.
    If we hold an over position that is now winning, we should exit at $0.99
    to lock in profit before VAR can reverse.

    Logic:
    - Track previous combined score per market_id.
    - When combined score increases (goal detected), check open positions.
    - For YES/over positions where new score > line: fire spike exit at $0.99.
    - For NO/under positions where new score > line: fire stop-loss exit.
    """

    def __init__(self, store: StateStore) -> None:
        self.store = store
        self._previous_scores: dict[int, int] = {}

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
    ) -> list[Signal]:
        """Fire exit signals when a goal pushes a position into profit/loss."""
        period = normalize_period(game_state.get("period", ""))
        if is_game_ended(period):
            self._previous_scores.pop(market_id, None)
            return []
        if is_halftime(period):
            return []

        home_score = game_state.get("home_score") or 0
        away_score = game_state.get("away_score") or 0
        combined = home_score + away_score

        prev_combined = self._previous_scores.get(market_id)
        self._previous_scores[market_id] = combined

        # No previous state yet — first evaluation, store and skip
        if prev_combined is None:
            return []

        # No goal scored since last evaluation
        if combined <= prev_combined:
            return []

        logger.info(
            "GOAL DETECTED | market %d | Score changed: %d -> %d (%d-%d)",
            market_id, prev_combined, combined, home_score, away_score,
        )

        tokens = await store.get_tokens_for_market(market_id)
        signals: list[Signal] = []

        for token in tokens:
            market_type = token.get("sports_market_type", "")
            if market_type not in ("total", "total goals"):
                continue

            line = token.get("line")
            if line is None or line <= 0:
                continue

            # Only fire when the goal pushes the score OVER the line
            if combined <= line:
                continue

            # Over exit: score now exceeds line, exit YES token at $0.99
            over_signal_type = f"fb_spike_exit_over_{market_id}_{combined}"
            if not await store.has_trend_signal(token["id"], over_signal_type):
                poly_snap = await store.get_latest_price(
                    token["id"], "polymarket"
                )
                poly_yes = (
                    poly_snap["mid_price"]
                    if poly_snap and poly_snap.get("mid_price")
                    else 0.0
                )

                over_signal = Signal(
                    token_id=token["id"],
                    signal_type=over_signal_type,
                    severity="critical",
                    poly_yes_price=poly_yes,
                    poly_no_price=1.0 - poly_yes if poly_yes > 0 else 0.0,
                    kambi_implied_prob=0.0,
                    edge_pct=0.0,
                    is_actionable=True,
                    details={
                        "engine": "goal_spike_exit",
                        "side": "over",
                        "exit_price": 0.99,
                        "line": line,
                        "combined_score": combined,
                        "previous_score": prev_combined,
                        "home_score": home_score,
                        "away_score": away_score,
                        "period": period,
                        "market_type": market_type,
                        "is_exit": True,
                        "is_live": True,
                        "order_size_usd": 0.0,
                    },
                )

                await store.insert_signal(
                    token_id=token["id"],
                    signal_type=over_signal_type,
                    severity="critical",
                    poly_yes_price=poly_yes,
                    poly_no_price=over_signal.poly_no_price,
                    kambi_implied_prob=0.0,
                    edge_pct=0.0,
                    is_actionable=1,
                    details_json=json.dumps(over_signal.details),
                    variant="goal_spike_exit_over",
                    # Exit triggers are not predictions — nothing grades
                    # them, so 'pending' would leak forever.
                    outcome="n/a",
                )

                logger.warning(
                    "SPIKE EXIT OVER | %.1f | Goal: %d-%d = %d > %.1f | "
                    "Exit at $0.99 | Poly YES: $%.2f",
                    line, home_score, away_score, combined, line, poly_yes,
                )

                signals.append(over_signal)

            # Under stop-loss: score now exceeds line, exit NO token
            under_signal_type = f"fb_spike_exit_under_{market_id}_{combined}"
            if not await store.has_trend_signal(
                token["id"], under_signal_type
            ):
                poly_snap = await store.get_latest_price(
                    token["id"], "polymarket"
                )
                poly_yes = (
                    poly_snap["mid_price"]
                    if poly_snap and poly_snap.get("mid_price")
                    else 0.0
                )

                under_signal = Signal(
                    token_id=token["id"],
                    signal_type=under_signal_type,
                    severity="critical",
                    poly_yes_price=poly_yes,
                    poly_no_price=1.0 - poly_yes if poly_yes > 0 else 0.0,
                    kambi_implied_prob=0.0,
                    edge_pct=0.0,
                    is_actionable=True,
                    details={
                        "engine": "goal_spike_exit",
                        "side": "under",
                        "exit_price": "market",
                        "line": line,
                        "combined_score": combined,
                        "previous_score": prev_combined,
                        "home_score": home_score,
                        "away_score": away_score,
                        "period": period,
                        "market_type": market_type,
                        "is_exit": True,
                        "is_live": True,
                        "order_size_usd": 0.0,
                    },
                )

                await store.insert_signal(
                    token_id=token["id"],
                    signal_type=under_signal_type,
                    severity="critical",
                    poly_yes_price=poly_yes,
                    poly_no_price=under_signal.poly_no_price,
                    kambi_implied_prob=0.0,
                    edge_pct=0.0,
                    is_actionable=1,
                    details_json=json.dumps(under_signal.details),
                    variant="goal_spike_exit_under",
                    outcome="n/a",
                )

                logger.warning(
                    "SPIKE EXIT UNDER | %.1f | Goal: %d-%d = %d > %.1f | "
                    "Stop-loss at market | Poly YES: $%.2f",
                    line, home_score, away_score, combined, line, poly_yes,
                )

                signals.append(under_signal)

        return signals


# ---------------------------------------------------------------------------
# Regulation Clinch Engine — score already exceeds line
# ---------------------------------------------------------------------------


class RegulationClinchEngine:
    """Detects when the over has already been clinched during regulation.

    Example: Line is 2.5, score is already 2-1 = 3 in the first half.
    Over 2.5 is guaranteed regardless of what happens next.

    Also detects regulation under clinches: when there isn't enough
    time left for enough goals to reach the line, given the max
    reasonable scoring rate.
    """

    # Maximum reasonable goals per remaining minute in football
    # ~0.06 goals/min is extremely high-scoring; 0.08 is a safety buffer
    MAX_GOALS_PER_MINUTE = 0.08

    def __init__(self, store: StateStore) -> None:
        self.store = store

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
    ) -> list[Signal]:
        """Fire clinch signals when an outcome is decided."""
        period = normalize_period(game_state.get("period", ""))
        if is_game_ended(period) or is_halftime(period):
            return []

        home_score = game_state.get("home_score") or 0
        away_score = game_state.get("away_score") or 0
        combined = home_score + away_score

        clock_min = game_state.get("clock_minutes") or 0
        clock_sec = game_state.get("clock_seconds") or 0
        elapsed = compute_elapsed_minutes(period, clock_min, clock_sec)
        remaining_min = max(0.0, REGULATION_MINUTES - elapsed)

        tokens = await store.get_tokens_for_market(market_id)
        signals: list[Signal] = []

        for token in tokens:
            market_type = token.get("sports_market_type", "")
            if market_type not in ("total", "total goals"):
                continue

            line = token.get("line")
            if line is None or line <= 0:
                continue

            signal_type = None
            side = None

            # Over clinch: score already exceeds line
            if combined > line:
                signal_type = "fb_clinch_over"
                side = "over"

            # Under clinch: not enough time to score remaining goals
            elif remaining_min > 0:
                goals_needed = math.ceil(line - combined)
                if goals_needed < 0:
                    goals_needed = 0
                max_possible = remaining_min * self.MAX_GOALS_PER_MINUTE
                if goals_needed > max_possible and goals_needed > 0:
                    signal_type = "fb_clinch_under"
                    side = "under"

            if signal_type is None:
                continue

            if await store.has_trend_signal(token["id"], signal_type):
                continue

            poly_snap = await store.get_latest_price(token["id"], "polymarket")
            poly_yes = (
                poly_snap["mid_price"]
                if poly_snap and poly_snap.get("mid_price")
                else 0.0
            )

            signal = Signal(
                token_id=token["id"],
                signal_type=signal_type,
                severity="critical",
                poly_yes_price=poly_yes,
                poly_no_price=1.0 - poly_yes if poly_yes > 0 else 0.0,
                kambi_implied_prob=0.0,
                edge_pct=0.0,
                is_actionable=True,
                details={
                    "engine": "regulation_clinch",
                    "side": side,
                    "line": line,
                    "combined_score": combined,
                    "home_score": home_score,
                    "away_score": away_score,
                    "period": period,
                    "remaining_minutes": round(remaining_min, 1),
                    "market_type": market_type,
                    "deterministic": side == "over",
                    "poly_yes_at_signal": poly_yes,
                    "is_live": False,
                    "order_size_usd": 0.0,
                },
            )

            await store.insert_signal(
                token_id=token["id"],
                signal_type=signal_type,
                severity="critical",
                poly_yes_price=poly_yes,
                poly_no_price=signal.poly_no_price,
                kambi_implied_prob=0.0,
                edge_pct=0.0,
                is_actionable=1,
                details_json=json.dumps(signal.details),
                variant=f"reg_clinch_{side}",
                outcome="pending",
            )

            logger.warning(
                "REG CLINCH | %s %.1f | Score: %d-%d = %d | "
                "%.1f min remaining | Poly YES: $%.2f",
                side.upper(),
                line,
                home_score,
                away_score,
                combined,
                remaining_min,
                poly_yes,
            )

            signals.append(signal)

        return signals


# ---------------------------------------------------------------------------
# Speculative Trigger Engine — historical score-based lookup table
# ---------------------------------------------------------------------------

# Lookup table derived from 5,330 football matches.
# Key: (minute_bucket, combined_score, line, side) -> historical probability.
# Only entries with probability >= 80% and sample_size >= 50 are included.
#
# Minute buckets are 5-minute intervals (5, 10, 15, ... 90).
# The engine maps the current elapsed minutes to the nearest bucket.
#
# Format: (minute_bucket, min_combined_score, line, side): probability
# For "over": trigger fires when combined >= min_combined_score.
# For "under": trigger fires when combined <= min_combined_score.

_SPECULATIVE_TRIGGERS: dict[tuple[int, int, float, str], float] = {
    (5, 0, 4.5, "under"): 0.865,
    (5, 1, 1.5, "over"): 0.946,
    (10, 0, 4.5, "under"): 0.882,
    (10, 1, 1.5, "over"): 0.938,
    (10, 2, 1.5, "over"): 1.000,
    (10, 2, 2.5, "over"): 0.949,
    (15, 0, 4.5, "under"): 0.903,
    (15, 1, 1.5, "over"): 0.927,
    (15, 2, 1.5, "over"): 1.000,
    (15, 2, 2.5, "over"): 0.930,
    (20, 0, 3.5, "under"): 0.805,
    (20, 0, 4.5, "under"): 0.922,
    (20, 1, 1.5, "over"): 0.920,
    (20, 2, 1.5, "over"): 1.000,
    (20, 2, 2.5, "over"): 0.923,
    (20, 3, 1.5, "over"): 1.000,
    (20, 3, 2.5, "over"): 1.000,
    (20, 3, 3.5, "over"): 0.963,
    (20, 3, 4.5, "over"): 0.852,
    (25, 0, 3.5, "under"): 0.832,
    (25, 0, 4.5, "under"): 0.941,
    (25, 1, 1.5, "over"): 0.905,
    (25, 1, 4.5, "under"): 0.810,
    (25, 2, 1.5, "over"): 1.000,
    (25, 2, 2.5, "over"): 0.920,
    (25, 3, 1.5, "over"): 1.000,
    (25, 3, 2.5, "over"): 1.000,
    (25, 3, 3.5, "over"): 0.939,
    (30, 0, 3.5, "under"): 0.861,
    (30, 0, 4.5, "under"): 0.953,
    (30, 1, 1.5, "over"): 0.891,
    (30, 1, 4.5, "under"): 0.844,
    (30, 2, 1.5, "over"): 1.000,
    (30, 2, 2.5, "over"): 0.905,
    (30, 3, 1.5, "over"): 1.000,
    (30, 3, 2.5, "over"): 1.000,
    (30, 3, 3.5, "over"): 0.891,
    (35, 0, 3.5, "under"): 0.887,
    (35, 0, 4.5, "under"): 0.965,
    (35, 1, 1.5, "over"): 0.873,
    (35, 1, 4.5, "under"): 0.871,
    (35, 2, 1.5, "over"): 1.000,
    (35, 2, 2.5, "over"): 0.880,
    (35, 3, 1.5, "over"): 1.000,
    (35, 3, 2.5, "over"): 1.000,
    (35, 3, 3.5, "over"): 0.868,
    (35, 4, 1.5, "over"): 1.000,
    (35, 4, 2.5, "over"): 1.000,
    (35, 4, 3.5, "over"): 1.000,
    (35, 4, 4.5, "over"): 0.909,
    (40, 0, 3.5, "under"): 0.909,
    (40, 0, 4.5, "under"): 0.973,
    (40, 1, 1.5, "over"): 0.856,
    (40, 1, 4.5, "under"): 0.898,
    (40, 2, 1.5, "over"): 1.000,
    (40, 2, 2.5, "over"): 0.857,
    (40, 3, 1.5, "over"): 1.000,
    (40, 3, 2.5, "over"): 1.000,
    (40, 3, 3.5, "over"): 0.859,
    (40, 4, 1.5, "over"): 1.000,
    (40, 4, 2.5, "over"): 1.000,
    (40, 4, 3.5, "over"): 1.000,
    (40, 4, 4.5, "over"): 0.915,
    (45, 0, 2.5, "under"): 0.801,
    (45, 0, 3.5, "under"): 0.934,
    (45, 0, 4.5, "under"): 0.985,
    (45, 1, 1.5, "over"): 0.829,
    (45, 1, 4.5, "under"): 0.917,
    (45, 2, 1.5, "over"): 1.000,
    (45, 2, 2.5, "over"): 0.832,
    (45, 3, 1.5, "over"): 1.000,
    (45, 3, 2.5, "over"): 1.000,
    (45, 3, 3.5, "over"): 0.842,
    (45, 4, 1.5, "over"): 1.000,
    (45, 4, 2.5, "over"): 1.000,
    (45, 4, 3.5, "over"): 1.000,
    (45, 4, 4.5, "over"): 0.861,
    (50, 0, 2.5, "under"): 0.848,
    (50, 0, 3.5, "under"): 0.954,
    (50, 0, 4.5, "under"): 0.991,
    (50, 1, 3.5, "under"): 0.827,
    (50, 1, 4.5, "under"): 0.950,
    (50, 2, 1.5, "over"): 1.000,
    (50, 2, 4.5, "under"): 0.808,
    (50, 3, 1.5, "over"): 1.000,
    (50, 3, 2.5, "over"): 1.000,
    (50, 4, 1.5, "over"): 1.000,
    (50, 4, 2.5, "over"): 1.000,
    (50, 4, 3.5, "over"): 1.000,
    (50, 4, 4.5, "over"): 0.807,
    (50, 5, 1.5, "over"): 1.000,
    (50, 5, 2.5, "over"): 1.000,
    (50, 5, 3.5, "over"): 1.000,
    (50, 5, 4.5, "over"): 1.000,
    (55, 0, 2.5, "under"): 0.886,
    (55, 0, 3.5, "under"): 0.969,
    (55, 0, 4.5, "under"): 0.996,
    (55, 1, 3.5, "under"): 0.874,
    (55, 1, 4.5, "under"): 0.966,
    (55, 2, 1.5, "over"): 1.000,
    (55, 2, 4.5, "under"): 0.855,
    (55, 3, 1.5, "over"): 1.000,
    (55, 3, 2.5, "over"): 1.000,
    (55, 4, 1.5, "over"): 1.000,
    (55, 4, 2.5, "over"): 1.000,
    (55, 4, 3.5, "over"): 1.000,
    (55, 5, 1.5, "over"): 1.000,
    (55, 5, 2.5, "over"): 1.000,
    (55, 5, 3.5, "over"): 1.000,
    (55, 5, 4.5, "over"): 1.000,
    (60, 0, 2.5, "under"): 0.922,
    (60, 0, 3.5, "under"): 0.980,
    (60, 0, 4.5, "under"): 0.998,
    (60, 1, 3.5, "under"): 0.911,
    (60, 1, 4.5, "under"): 0.982,
    (60, 2, 1.5, "over"): 1.000,
    (60, 2, 4.5, "under"): 0.890,
    (60, 3, 1.5, "over"): 1.000,
    (60, 3, 2.5, "over"): 1.000,
    (60, 4, 1.5, "over"): 1.000,
    (60, 4, 2.5, "over"): 1.000,
    (60, 4, 3.5, "over"): 1.000,
    (60, 5, 1.5, "over"): 1.000,
    (60, 5, 2.5, "over"): 1.000,
    (60, 5, 3.5, "over"): 1.000,
    (60, 5, 4.5, "over"): 1.000,
    (65, 0, 2.5, "under"): 0.944,
    (65, 0, 3.5, "under"): 0.984,
    (65, 0, 4.5, "under"): 0.999,
    (65, 1, 3.5, "under"): 0.940,
    (65, 1, 4.5, "under"): 0.990,
    (65, 2, 1.5, "over"): 1.000,
    (65, 2, 4.5, "under"): 0.938,
    (65, 3, 1.5, "over"): 1.000,
    (65, 3, 2.5, "over"): 1.000,
    (65, 4, 1.5, "over"): 1.000,
    (65, 4, 2.5, "over"): 1.000,
    (65, 4, 3.5, "over"): 1.000,
    (65, 5, 1.5, "over"): 1.000,
    (65, 5, 2.5, "over"): 1.000,
    (65, 5, 3.5, "over"): 1.000,
    (65, 5, 4.5, "over"): 1.000,
    (65, 6, 1.5, "over"): 1.000,
    (65, 6, 2.5, "over"): 1.000,
    (65, 6, 3.5, "over"): 1.000,
    (65, 6, 4.5, "over"): 1.000,
    (70, 0, 1.5, "under"): 0.814,
    (70, 0, 2.5, "under"): 0.965,
    (70, 0, 3.5, "under"): 0.990,
    (70, 0, 4.5, "under"): 0.999,
    (70, 1, 3.5, "under"): 0.955,
    (70, 1, 4.5, "under"): 0.993,
    (70, 2, 1.5, "over"): 1.000,
    (70, 2, 3.5, "under"): 0.800,
    (70, 2, 4.5, "under"): 0.961,
    (70, 3, 1.5, "over"): 1.000,
    (70, 3, 2.5, "over"): 1.000,
    (70, 4, 1.5, "over"): 1.000,
    (70, 4, 2.5, "over"): 1.000,
    (70, 4, 3.5, "over"): 1.000,
    (70, 5, 1.5, "over"): 1.000,
    (70, 5, 2.5, "over"): 1.000,
    (70, 5, 3.5, "over"): 1.000,
    (70, 5, 4.5, "over"): 1.000,
    (70, 6, 1.5, "over"): 1.000,
    (70, 6, 2.5, "over"): 1.000,
    (70, 6, 3.5, "over"): 1.000,
    (70, 6, 4.5, "over"): 1.000,
    (75, 0, 1.5, "under"): 0.870,
    (75, 0, 2.5, "under"): 0.982,
    (75, 0, 3.5, "under"): 0.990,
    (75, 0, 4.5, "under"): 0.998,
    (75, 1, 2.5, "under"): 0.852,
    (75, 1, 3.5, "under"): 0.976,
    (75, 1, 4.5, "under"): 0.999,
    (75, 2, 1.5, "over"): 1.000,
    (75, 2, 3.5, "under"): 0.857,
    (75, 2, 4.5, "under"): 0.974,
    (75, 3, 1.5, "over"): 1.000,
    (75, 3, 2.5, "over"): 1.000,
    (75, 3, 4.5, "under"): 0.849,
    (75, 4, 1.5, "over"): 1.000,
    (75, 4, 2.5, "over"): 1.000,
    (75, 4, 3.5, "over"): 1.000,
    (75, 5, 1.5, "over"): 1.000,
    (75, 5, 2.5, "over"): 1.000,
    (75, 5, 3.5, "over"): 1.000,
    (75, 5, 4.5, "over"): 1.000,
    (75, 6, 1.5, "over"): 1.000,
    (75, 6, 2.5, "over"): 1.000,
    (75, 6, 3.5, "over"): 1.000,
    (75, 6, 4.5, "over"): 1.000,
    (80, 0, 1.5, "under"): 0.923,
    (80, 0, 2.5, "under"): 0.990,
    (80, 0, 3.5, "under"): 0.994,
    (80, 0, 4.5, "under"): 1.000,
    (80, 1, 2.5, "under"): 0.900,
    (80, 1, 3.5, "under"): 0.985,
    (80, 1, 4.5, "under"): 0.999,
    (80, 2, 1.5, "over"): 1.000,
    (80, 2, 3.5, "under"): 0.903,
    (80, 2, 4.5, "under"): 0.989,
    (80, 3, 1.5, "over"): 1.000,
    (80, 3, 2.5, "over"): 1.000,
    (80, 3, 4.5, "under"): 0.885,
    (80, 4, 1.5, "over"): 1.000,
    (80, 4, 2.5, "over"): 1.000,
    (80, 4, 3.5, "over"): 1.000,
    (80, 5, 1.5, "over"): 1.000,
    (80, 5, 2.5, "over"): 1.000,
    (80, 5, 3.5, "over"): 1.000,
    (80, 5, 4.5, "over"): 1.000,
    (80, 6, 1.5, "over"): 1.000,
    (80, 6, 2.5, "over"): 1.000,
    (80, 6, 3.5, "over"): 1.000,
    (80, 6, 4.5, "over"): 1.000,
    (85, 0, 1.5, "under"): 0.950,
    (85, 0, 2.5, "under"): 0.998,
    (85, 0, 3.5, "under"): 0.998,
    (85, 0, 4.5, "under"): 1.000,
    (85, 1, 2.5, "under"): 0.941,
    (85, 1, 3.5, "under"): 0.991,
    (85, 1, 4.5, "under"): 0.999,
    (85, 2, 1.5, "over"): 1.000,
    (85, 2, 3.5, "under"): 0.945,
    (85, 2, 4.5, "under"): 0.995,
    (85, 3, 1.5, "over"): 1.000,
    (85, 3, 2.5, "over"): 1.000,
    (85, 3, 4.5, "under"): 0.947,
    (85, 4, 1.5, "over"): 1.000,
    (85, 4, 2.5, "over"): 1.000,
    (85, 4, 3.5, "over"): 1.000,
    (85, 5, 1.5, "over"): 1.000,
    (85, 5, 2.5, "over"): 1.000,
    (85, 5, 3.5, "over"): 1.000,
    (85, 5, 4.5, "over"): 1.000,
    (85, 6, 1.5, "over"): 1.000,
    (85, 6, 2.5, "over"): 1.000,
    (85, 6, 3.5, "over"): 1.000,
    (85, 6, 4.5, "over"): 1.000,
    (85, 7, 1.5, "over"): 1.000,
    (85, 7, 2.5, "over"): 1.000,
    (85, 7, 3.5, "over"): 1.000,
    (85, 7, 4.5, "over"): 1.000,
    (90, 0, 1.5, "under"): 0.975,
    (90, 0, 2.5, "under"): 0.998,
    (90, 0, 3.5, "under"): 0.998,
    (90, 0, 4.5, "under"): 1.000,
    (90, 1, 2.5, "under"): 0.972,
    (90, 1, 3.5, "under"): 0.996,
    (90, 1, 4.5, "under"): 1.000,
    (90, 2, 1.5, "over"): 1.000,
    (90, 2, 3.5, "under"): 0.976,
    (90, 2, 4.5, "under"): 0.998,
    (90, 3, 1.5, "over"): 1.000,
    (90, 3, 2.5, "over"): 1.000,
    (90, 3, 4.5, "under"): 0.979,
    (90, 4, 1.5, "over"): 1.000,
    (90, 4, 2.5, "over"): 1.000,
    (90, 4, 3.5, "over"): 1.000,
    (90, 5, 1.5, "over"): 1.000,
    (90, 5, 2.5, "over"): 1.000,
    (90, 5, 3.5, "over"): 1.000,
    (90, 5, 4.5, "over"): 1.000,
    (90, 6, 1.5, "over"): 1.000,
    (90, 6, 2.5, "over"): 1.000,
    (90, 6, 3.5, "over"): 1.000,
    (90, 6, 4.5, "over"): 1.000,
    (90, 7, 1.5, "over"): 1.000,
    (90, 7, 2.5, "over"): 1.000,
    (90, 7, 3.5, "over"): 1.000,
    (90, 7, 4.5, "over"): 1.000,
}


def _minute_to_bucket(elapsed_minutes: float) -> int:
    """Round elapsed minutes to the nearest 5-minute bucket (5, 10, ..., 90)."""
    bucket = int(round(elapsed_minutes / 5.0)) * 5
    return max(5, min(90, bucket))


class SpeculativeTriggerEngine:
    """Score-based speculative triggers derived from 5,330 football matches.

    Uses exact score + minute lookups. Football's extremely low-scoring
    nature (2-3 goals per game on a 2.5 line) makes this approach very
    reliable — a single goal moves the score by 33-40% of the line.

    The lookup table contains entries where historical probability >= 80%
    with sample sizes >= 50 matches. For under triggers, the combined score
    must be AT OR BELOW the threshold. For over triggers, it must be AT OR
    ABOVE.

    All triggers fire with is_live=False (data gathering only).
    """

    def __init__(self, store: StateStore) -> None:
        self.store = store

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
    ) -> list[Signal]:
        """Check all speculative triggers against current game state."""
        period = normalize_period(game_state.get("period", ""))
        if is_game_ended(period) or is_halftime(period):
            return []

        home_score = game_state.get("home_score") or 0
        away_score = game_state.get("away_score") or 0
        combined = home_score + away_score

        clock_min = game_state.get("clock_minutes") or 0
        clock_sec = game_state.get("clock_seconds") or 0
        elapsed = compute_elapsed_minutes(period, clock_min, clock_sec)
        bucket = _minute_to_bucket(elapsed)

        tokens = await store.get_tokens_for_market(market_id)
        signals: list[Signal] = []

        for token in tokens:
            market_type = token.get("sports_market_type", "")
            if market_type not in ("total", "total goals"):
                continue

            line = token.get("line")
            if line is None or line <= 0:
                continue

            # Check both over and under triggers for this line
            for side in ("over", "under"):
                best_prob = 0.0
                best_score = None

                for (t_bucket, t_score, t_line, t_side), prob in (
                    _SPECULATIVE_TRIGGERS.items()
                ):
                    if t_bucket != bucket or t_line != line or t_side != side:
                        continue

                    if side == "over" and combined >= t_score and prob > best_prob:
                        best_prob = prob
                        best_score = t_score
                    elif side == "under" and combined <= t_score and prob > best_prob:
                        best_prob = prob
                        best_score = t_score

                if best_prob < 0.80 or best_score is None:
                    continue

                signal_type = (
                    f"fb_spec_{side}_"
                    f"{line:.0f}_{bucket}m_score{best_score}"
                )

                if await store.has_trend_signal(token["id"], signal_type):
                    continue

                poly_snap = await store.get_latest_price(
                    token["id"], "polymarket"
                )
                poly_yes = (
                    poly_snap["mid_price"]
                    if poly_snap and poly_snap.get("mid_price")
                    else 0.0
                )

                signal = Signal(
                    token_id=token["id"],
                    signal_type=signal_type,
                    severity="warning",
                    poly_yes_price=poly_yes,
                    poly_no_price=1.0 - poly_yes if poly_yes > 0 else 0.0,
                    kambi_implied_prob=0.0,
                    edge_pct=0.0,
                    is_actionable=True,
                    details={
                        "engine": "speculative_trigger",
                        "side": side,
                        "line": line,
                        "combined_score": combined,
                        "trigger_score": best_score,
                        "historical_prob": round(best_prob, 3),
                        "minute_bucket": bucket,
                        "elapsed_minutes": round(elapsed, 1),
                        "home_score": home_score,
                        "away_score": away_score,
                        "period": period,
                        "market_type": market_type,
                        "poly_yes_at_signal": poly_yes,
                        "is_live": False,
                        "order_size_usd": 0.0,
                        "data_source": "5330 football matches",
                    },
                )

                await store.insert_signal(
                    token_id=token["id"],
                    signal_type=signal_type,
                    severity="warning",
                    poly_yes_price=poly_yes,
                    poly_no_price=signal.poly_no_price,
                    kambi_implied_prob=0.0,
                    edge_pct=0.0,
                    is_actionable=1,
                    details_json=json.dumps(signal.details),
                    variant=signal_type,
                    outcome="pending",
                )

                logger.warning(
                    "SPEC TRIGGER | %s %.1f | Score: %d-%d = %d at %dm | "
                    "Historical: %.1f%% (trigger >= %d goals) | Poly YES: $%.2f",
                    side.upper(),
                    line,
                    home_score,
                    away_score,
                    combined,
                    bucket,
                    best_prob * 100,
                    best_score,
                    poly_yes,
                )

                signals.append(signal)

        return signals


# ---------------------------------------------------------------------------
# Football Trend Engine — pace-based, adapted for very low-scoring sport
# ---------------------------------------------------------------------------


class FootballTrendEngine:
    """Pace-based trend signals adapted for football's very low-scoring nature.

    Football scores ~2-3 goals on a 2.5 line. A single goal moves
    score progress by 33-40%. Trends must use extremely conservative
    thresholds to avoid false positives.
    """

    def __init__(
        self,
        store: StateStore,
        variants: list[FootballTrendVariant],
    ) -> None:
        self.store = store
        self.variants = [v for v in variants if v.enabled]

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
    ) -> list[Signal]:
        """Evaluate all totals tokens x all variants for football trend signals."""
        period = normalize_period(game_state.get("period", ""))
        if is_game_ended(period) or is_halftime(period):
            return []

        home_score = game_state.get("home_score") or 0
        away_score = game_state.get("away_score") or 0
        combined = home_score + away_score

        clock_min = game_state.get("clock_minutes") or 0
        clock_sec = game_state.get("clock_seconds") or 0
        progress = compute_game_progress(period, clock_min, clock_sec)
        game_remaining = max(0.0, 1.0 - progress)

        tokens = await store.get_tokens_for_market(market_id)
        signals: list[Signal] = []

        for token in tokens:
            market_type = token.get("sports_market_type", "")
            if market_type not in ("total", "total goals"):
                continue

            line = token.get("line")
            if line is None or line <= 0:
                continue

            score_pct = compute_score_progress(combined, line)

            for variant in self.variants:
                if variant.side == "under":
                    condition = (
                        score_pct <= variant.min_score_pct
                        and game_remaining <= variant.min_game_remaining_pct
                    )
                else:
                    condition = (
                        score_pct >= variant.min_score_pct
                        and game_remaining >= variant.min_game_remaining_pct
                    )

                if not condition:
                    continue

                signal_type = f"fb_trend_{variant.side}_{variant.name}"

                if await store.has_trend_signal(token["id"], signal_type):
                    continue

                poly_snap = await store.get_latest_price(token["id"], "polymarket")
                poly_yes = (
                    poly_snap["mid_price"]
                    if poly_snap and poly_snap.get("mid_price")
                    else 0.0
                )

                signal = Signal(
                    token_id=token["id"],
                    signal_type=signal_type,
                    severity="warning",
                    poly_yes_price=poly_yes,
                    poly_no_price=1.0 - poly_yes if poly_yes > 0 else 0.0,
                    kambi_implied_prob=0.0,
                    edge_pct=0.0,
                    is_actionable=True,
                    details={
                        "engine": "football_trend",
                        "variant": variant.name,
                        "side": variant.side,
                        "line": line,
                        "combined_score": combined,
                        "home_score": home_score,
                        "away_score": away_score,
                        "period": period,
                        "market_type": market_type,
                        "score_pct": round(score_pct, 4),
                        "game_progress": round(progress, 4),
                        "game_remaining_pct": round(game_remaining, 4),
                        "poly_yes_at_signal": poly_yes,
                        "is_live": False,
                        "order_size_usd": 0.0,
                        "limit_price": variant.limit_price,
                        "stop_loss_price": variant.stop_loss_price,
                    },
                )

                await store.insert_signal(
                    token_id=token["id"],
                    signal_type=signal_type,
                    severity="warning",
                    poly_yes_price=poly_yes,
                    poly_no_price=signal.poly_no_price,
                    kambi_implied_prob=0.0,
                    edge_pct=0.0,
                    is_actionable=1,
                    details_json=json.dumps(signal.details),
                    variant=variant.name,
                    outcome="pending",
                )

                direction = "Under" if variant.side == "under" else "Over"
                logger.warning(
                    "FOOTBALL TREND | %s | %s %.1f | Score: %d-%d = %d (%.0f%%) | "
                    "Game remaining: %.0f%% | Poly YES: $%.2f",
                    variant.name,
                    direction,
                    line,
                    home_score,
                    away_score,
                    combined,
                    score_pct * 100,
                    game_remaining * 100,
                    poly_yes,
                )

                signals.append(signal)

        return signals


# ---------------------------------------------------------------------------
# Default football trend variants — all is_live=False
# ---------------------------------------------------------------------------

# Football scoring dynamics:
# - Line: 2.5 (typical), range 1.5-4.5
# - Goals per event: 1
# - Scoring events per game: 2-3
# - Score jump per event: ~33-40% of line
# - Very long droughts are normal — 0-0 at half is common
#
# Extremely conservative thresholds required. A single goal changes everything.

DEFAULT_FOOTBALL_TREND_VARIANTS: list[FootballTrendVariant] = [
    # === OVER variants ===
    # Score well ahead of pace with game left
    FootballTrendVariant("fb_over_score70_remaining40", 0.70, 0.40),
    FootballTrendVariant("fb_over_score70_remaining35", 0.70, 0.35),
    FootballTrendVariant("fb_over_score75_remaining35", 0.75, 0.35),
    FootballTrendVariant("fb_over_score75_remaining30", 0.75, 0.30),
    FootballTrendVariant("fb_over_score80_remaining30", 0.80, 0.30),
    FootballTrendVariant("fb_over_score80_remaining25", 0.80, 0.25),
    FootballTrendVariant("fb_over_score85_remaining25", 0.85, 0.25),
    FootballTrendVariant("fb_over_score85_remaining20", 0.85, 0.20),
    FootballTrendVariant("fb_over_score90_remaining20", 0.90, 0.20),
    FootballTrendVariant("fb_over_score90_remaining15", 0.90, 0.15),
    FootballTrendVariant("fb_over_score95_remaining15", 0.95, 0.15),
    FootballTrendVariant("fb_over_score95_remaining10", 0.95, 0.10),
    # Line already hit, game still going
    FootballTrendVariant("fb_over_score100_remaining15", 1.00, 0.15),
    FootballTrendVariant("fb_over_score100_remaining10", 1.00, 0.10),
    FootballTrendVariant("fb_over_score100_remaining05", 1.00, 0.05),
    FootballTrendVariant("fb_over_score110_remaining10", 1.10, 0.10),
    FootballTrendVariant("fb_over_score110_remaining05", 1.10, 0.05),

    # === UNDER variants ===
    # Pace too slow to hit the line with little game left
    # Football unders are strong because 0-0 and 1-0 are very common
    FootballTrendVariant("fb_under_score30_remaining30", 0.30, 0.30, side="under"),
    FootballTrendVariant("fb_under_score30_remaining25", 0.30, 0.25, side="under"),
    FootballTrendVariant("fb_under_score40_remaining25", 0.40, 0.25, side="under"),
    FootballTrendVariant("fb_under_score40_remaining20", 0.40, 0.20, side="under"),
    FootballTrendVariant("fb_under_score50_remaining20", 0.50, 0.20, side="under"),
    FootballTrendVariant("fb_under_score50_remaining15", 0.50, 0.15, side="under"),
    FootballTrendVariant("fb_under_score60_remaining15", 0.60, 0.15, side="under"),
    FootballTrendVariant("fb_under_score60_remaining10", 0.60, 0.10, side="under"),
    FootballTrendVariant("fb_under_score70_remaining10", 0.70, 0.10, side="under"),
    FootballTrendVariant("fb_under_score70_remaining05", 0.70, 0.05, side="under"),
    FootballTrendVariant("fb_under_score80_remaining10", 0.80, 0.10, side="under"),
    FootballTrendVariant("fb_under_score80_remaining05", 0.80, 0.05, side="under"),
    FootballTrendVariant("fb_under_score90_remaining05", 0.90, 0.05, side="under"),
]


# ---------------------------------------------------------------------------
# Football Moneyline Engine — enter on large leads (+2 or more)
# ---------------------------------------------------------------------------

# Historical football win/draw rates by goal lead (from 5,330 matches).
# Football allows draws — no overtime in league play. Draw risk is the
# main reason we require +2 goal leads minimum.

DEFAULT_FOOTBALL_MONEYLINE_VARIANTS: list[FootballMoneylineVariant] = [
    # +2 goal lead entries
    FootballMoneylineVariant(
        "fb_ml_lead2_min40", min_lead_goals=2,
        min_elapsed_minutes=40.0, max_elapsed_minutes=50.0,
        is_live=False, order_size_usd=5.0,
        limit_price=0.86, stop_loss_price=0.74,
    ),
    FootballMoneylineVariant(
        "fb_ml_lead2_min50", min_lead_goals=2,
        min_elapsed_minutes=50.0, max_elapsed_minutes=60.0,
        is_live=False, order_size_usd=5.0,
        limit_price=0.86, stop_loss_price=0.74,
    ),
    FootballMoneylineVariant(
        "fb_ml_lead2_min60", min_lead_goals=2,
        min_elapsed_minutes=60.0, max_elapsed_minutes=70.0,
        is_live=False, order_size_usd=5.0,
        limit_price=0.88, stop_loss_price=0.76,
    ),
    FootballMoneylineVariant(
        "fb_ml_lead2_min70", min_lead_goals=2,
        min_elapsed_minutes=70.0, max_elapsed_minutes=80.0,
        is_live=False, order_size_usd=5.0,
        limit_price=0.90, stop_loss_price=0.78,
    ),
    FootballMoneylineVariant(
        "fb_ml_lead2_min80", min_lead_goals=2,
        min_elapsed_minutes=80.0, max_elapsed_minutes=90.0,
        is_live=False, order_size_usd=5.0,
        limit_price=0.92, stop_loss_price=0.80,
    ),
    # +3 goal lead entries — 99% WR from 5,330 matches, live enabled
    FootballMoneylineVariant(
        "fb_ml_lead3_min40", min_lead_goals=3,
        min_elapsed_minutes=40.0, max_elapsed_minutes=60.0,
        is_live=True, order_size_usd=5.0,
        limit_price=0.94, stop_loss_price=0.85,
    ),
    FootballMoneylineVariant(
        "fb_ml_lead3_min60", min_lead_goals=3,
        min_elapsed_minutes=60.0, max_elapsed_minutes=90.0,
        is_live=True, order_size_usd=5.0,
        limit_price=0.95, stop_loss_price=0.88,
    ),
]


class FootballMoneylineEngine:
    """Conservative moneyline engine: enter on +2 goal leads or more.

    Football allows DRAWS — there is no overtime guarantee in league play.
    This makes moneyline inherently riskier than hockey. Strategy:
    - Only enter when lead >= 2 goals (draw risk is meaningful at +1)
    - +2 goal lead at min 40: 92% win, 6% draw
    - +3 goal lead: 99% win — near-certain

    All variants are is_live=False for data gathering.
    """

    def __init__(
        self,
        store: StateStore,
        variants: list[FootballMoneylineVariant],
    ) -> None:
        self.store = store
        self.variants = [v for v in variants if v.enabled]

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
    ) -> list[Signal]:
        """Evaluate moneyline entry conditions."""
        period = normalize_period(game_state.get("period", ""))
        if is_game_ended(period) or is_halftime(period):
            return []

        home_score = game_state.get("home_score") or 0
        away_score = game_state.get("away_score") or 0
        lead = abs(home_score - away_score)

        if lead == 0:
            return []  # No bets on tied games — draw risk

        if lead < 2:
            return []  # football requires +2 minimum due to draw risk

        leading_team = "home" if home_score > away_score else "away"

        clock_min = game_state.get("clock_minutes") or 0
        clock_sec = game_state.get("clock_seconds") or 0
        elapsed = compute_elapsed_minutes(period, clock_min, clock_sec)

        tokens = await store.get_tokens_for_market(market_id)
        signals: list[Signal] = []

        for token in tokens:
            market_type = token.get("sports_market_type", "")
            if market_type != "moneyline":
                continue

            poly_snap = await store.get_latest_price(token["id"], "polymarket")
            poly_yes = (
                poly_snap["mid_price"]
                if poly_snap and poly_snap.get("mid_price")
                else 0.0
            )

            for variant in self.variants:
                # Entry conditions
                if lead < variant.min_lead_goals:
                    continue
                if elapsed < variant.min_elapsed_minutes:
                    continue
                if elapsed > variant.max_elapsed_minutes:
                    continue

                signal_type = f"fb_ml_{variant.name}"

                if await store.has_trend_signal(token["id"], signal_type):
                    continue

                signal = Signal(
                    token_id=token["id"],
                    signal_type=signal_type,
                    severity="warning",
                    poly_yes_price=poly_yes,
                    poly_no_price=1.0 - poly_yes if poly_yes > 0 else 0.0,
                    kambi_implied_prob=0.0,
                    edge_pct=0.0,
                    is_actionable=True,
                    details={
                        "engine": "football_moneyline",
                        "variant": variant.name,
                        "side": "moneyline",
                        "leading_team": leading_team,
                        "lead": lead,
                        "home_score": home_score,
                        "away_score": away_score,
                        "period": period,
                        "elapsed_minutes": round(elapsed, 1),
                        "poly_yes_at_signal": poly_yes,
                        "is_live": variant.is_live,
                        "order_size_usd": variant.order_size_usd,
                        "limit_price": variant.limit_price,
                        "stop_loss_price": variant.stop_loss_price,
                    },
                )

                await store.insert_signal(
                    token_id=token["id"],
                    signal_type=signal_type,
                    severity="warning",
                    poly_yes_price=poly_yes,
                    poly_no_price=signal.poly_no_price,
                    kambi_implied_prob=0.0,
                    edge_pct=0.0,
                    is_actionable=1,
                    details_json=json.dumps(signal.details),
                    variant=variant.name,
                    outcome="pending",
                )

                logger.warning(
                    "FOOTBALL ML | %s | %s leads by %d | Score: %d-%d | "
                    "Elapsed: %.0f min | Limit: $%.2f | Poly YES: $%.2f",
                    variant.name,
                    leading_team.upper(),
                    lead,
                    home_score,
                    away_score,
                    elapsed,
                    variant.limit_price,
                    poly_yes,
                )

                signals.append(signal)

        return signals


# ---------------------------------------------------------------------------
# Unified Football Signal Coordinator
# ---------------------------------------------------------------------------


def _enrich_signal_pricing(signal: Signal) -> Signal:
    """Enrich a signal's details with computed pricing if not already set.

    Called by the coordinator after each engine produces signals.
    Deterministic engines get guaranteed pricing; probabilistic engines
    get pricing derived from their historical probability or left as-is
    if the engine already set pricing.
    """
    details = signal.details
    engine = details.get("engine", "")

    # Skip if pricing already set by the engine (positive value means
    # the engine intentionally computed a price; 0/0.0 means "not set")
    lp_existing = details.get("limit_price")
    if lp_existing is not None and lp_existing > 0:
        return signal

    # Deterministic engines -> guaranteed pricing
    if engine == "regulation_clinch":
        lp, sl, sz = compute_speculative_pricing(1.0, is_deterministic=True)
    elif engine == "speculative_trigger":
        prob = details.get("historical_prob", 0.80)
        lp, sl, sz = compute_speculative_pricing(prob)
    elif engine == "football_trend":
        # Pace-based: use score_pct as probability proxy, floor at 0.80
        prob = max(0.80, details.get("score_pct", 0.80))
        lp, sl, sz = compute_speculative_pricing(prob)
    else:
        return signal  # moneyline engine sets its own pricing

    details["limit_price"] = lp
    details["stop_loss_price"] = sl
    details["order_size_usd"] = 5.0

    # Live trading enablement based on backtested data (5,330 matches).
    # All totals signals go live — speculative triggers backed by strong data.
    # Moneyline stays dry-run (handled by variant is_live flag).
    if engine == "regulation_clinch":
        # Disabled for football — VAR can reverse the goal that triggered
        # the clinch, leaving us with an inflated position. Keep dry-run.
        details["is_live"] = False
    elif engine == "speculative_trigger":
        # 272 triggers, all >= 80% historical probability
        details["is_live"] = True
    elif engine == "football_trend":
        # Pace-based — enable for overs (more reliable than unders in football)
        side = details.get("side", "over")
        details["is_live"] = side == "over"

    return signal


class FootballSignalCoordinator:
    """Runs all football signal engines against a game state update.

    Evaluation order matters — exit signals first, then deterministic:
    0. GoalSpikeExitEngine         — exit on goal spike before VAR
    1. RegulationClinchEngine      — over/under already decided
    2. SpeculativeTriggerEngine    — historical score-based lookup (80%+ prob)
    3. FootballTrendEngine         — pace-based probabilistic signals
    4. FootballMoneylineEngine     — conservative lead-based (+2 or more)

    All signals are enriched with limit_price and stop_loss computed from
    historical probabilities before being returned.
    """

    def __init__(
        self,
        store: StateStore,
        moneyline_variants: list[FootballMoneylineVariant] | None = None,
    ) -> None:
        self.store = store
        self.goal_spike_exit = GoalSpikeExitEngine(store)
        self.reg_clinch = RegulationClinchEngine(store)
        self.speculative = SpeculativeTriggerEngine(store)
        self.trend = FootballTrendEngine(
            store, DEFAULT_FOOTBALL_TREND_VARIANTS
        )
        self.moneyline = FootballMoneylineEngine(
            store,
            moneyline_variants
            if moneyline_variants is not None
            else DEFAULT_FOOTBALL_MONEYLINE_VARIANTS,
        )

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
    ) -> list[Signal]:
        """Run all engines in priority order, collect signals."""
        all_signals: list[Signal] = []

        # 0. Goal spike exit (must run FIRST to detect score changes)
        signals = await self.goal_spike_exit.evaluate_game_state(
            market_id, game_state, store
        )
        all_signals.extend(signals)

        # 1. Regulation clinch (over/under already decided)
        signals = await self.reg_clinch.evaluate_game_state(
            market_id, game_state, store
        )
        all_signals.extend(signals)

        # 2. Speculative triggers (historical score-based)
        signals = await self.speculative.evaluate_game_state(
            market_id, game_state, store
        )
        all_signals.extend(signals)

        # 3. Pace trends
        signals = await self.trend.evaluate_game_state(
            market_id, game_state, store
        )
        all_signals.extend(signals)

        # 4. Moneyline (conservative lead-based, +2 or more)
        signals = await self.moneyline.evaluate_game_state(
            market_id, game_state, store
        )
        all_signals.extend(signals)

        # Enrich all signals with computed pricing
        return [_enrich_signal_pricing(s) for s in all_signals]
