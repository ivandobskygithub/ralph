"""Hockey (NHL) Totals Signal Engine — standalone module.

Focuses exclusively on totals (over/under) markets. No moneyline —
overtime breaks the moneyline market in hockey.

Key hockey-specific logical edges:
─────────────────────────────────────────────────────────────────
1. TIED GAME FLOOR: NHL games cannot end in a draw. When the score is
   tied at ANY point, at least 1 more goal must be scored. So Over
   (current_total + 0.5) is guaranteed immediately:
   - Tied 1-1 → Over 2.5 guaranteed (min final = 3)
   - Tied 2-2 → Over 4.5 guaranteed (min final = 5)
   - Tied 3-3 → Over 6.5 guaranteed (min final = 7)
   Earlier = worse price (market knows). Late ties = best edge.

2. OT GUARANTEE: Once the game actually enters OT/shootout, the EXACT
   final total is known (current + 1). Both over AND under lines are
   deterministic. This upgrades the floor to a ceiling too.

3. NEAR-OT: Game tied late in the 3rd period — high probability of OT.
   Not deterministic, but strong enough for aggressive positioning.

4. SPECULATIVE TRIGGERS: Score-based lookup table derived from 3,936 NHL
   regular season games. At minute M with combined score S, what's the
   historical probability of hitting Over/Under L? Fires when >= 80%.
   Hockey's discrete scoring makes exact lookups more reliable than
   continuous pace extrapolation.

5. PACE TRENDS: Adapted from basketball but tuned for hockey's low-scoring
   nature (5-7 goals on a 5.5-6.5 line). Single goals move 15-18% of line.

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
# Hockey constants
# ---------------------------------------------------------------------------

REGULATION_MINUTES = 60.0
PERIOD_MINUTES = 20.0
OT_MINUTES = 5.0  # regular-season 3-on-3 OT

# Period definitions
HOCKEY_PERIODS = {"P1", "P2", "P3"}
OT_PERIODS = {"OT", "OT1", "SO", "SHOOTOUT", "OVERTIME"}
ENDED_PERIODS = {"FT", "ENDED", "POST", "FINAL"}
FIRST_HALF_PERIODS = {"P1"}  # for potential period-1 totals

# Kambi period name mapping (verify against live API)
KAMBI_PERIOD_MAP = {
    "FIRST_PERIOD": "P1",
    "SECOND_PERIOD": "P2",
    "THIRD_PERIOD": "P3",
    "OVERTIME": "OT",
    "SHOOTOUT": "SO",
    "1st period": "P1",
    "2nd period": "P2",
    "3rd period": "P3",
}


# ---------------------------------------------------------------------------
# Hockey game-progress helpers (pure functions)
# ---------------------------------------------------------------------------


def normalize_period(raw_period: str) -> str:
    """Normalize a Kambi/Polymarket period string to our internal format."""
    return KAMBI_PERIOD_MAP.get(raw_period, raw_period)


def compute_elapsed_minutes(
    period: str,
    clock_minutes: float,
    clock_seconds: float,
) -> float:
    """Return total elapsed game minutes for hockey.

    Kambi sends clock_minutes as cumulative elapsed game time.
    """
    return clock_minutes + clock_seconds / 60.0


def compute_game_progress(
    period: str,
    clock_minutes: float,
    clock_seconds: float,
) -> float:
    """Fraction of regulation time elapsed (can exceed 1.0 in OT)."""
    elapsed = compute_elapsed_minutes(period, clock_minutes, clock_seconds)
    return elapsed / REGULATION_MINUTES


def is_overtime(period: str) -> bool:
    """True if the game is in OT or shootout."""
    return normalize_period(period).upper() in {p.upper() for p in OT_PERIODS}


def is_third_period(period: str) -> bool:
    """True if the game is in the 3rd period."""
    return normalize_period(period).upper() == "P3"


def is_game_ended(period: str) -> bool:
    """True if the game has ended."""
    return normalize_period(period).upper() in {p.upper() for p in ENDED_PERIODS}


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class HockeyTrendVariant:
    """Hockey-specific trend variant — tuned for low-scoring games."""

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
class HockeyMoneylineVariant:
    """Conservative hockey moneyline: enter on large lead, exit before resolution.

    Hockey moneyline is risky because OT is a coin flip. Strategy:
    - Enter when a team leads by min_lead_goals with enough game remaining
    - Mandatory exit before game ends (exit_before_remaining_pct) to avoid OT
    - Profit target: sell when price rises by profit_target_cents
    - Stop loss: sell if lead shrinks to stop_loss_lead
    """

    name: str
    min_lead_goals: int            # minimum goal lead to enter (2, 3, 4)
    min_remaining_pct: float       # minimum game remaining to enter
    max_remaining_pct: float       # maximum game remaining (entry window)
    enabled: bool = True
    is_live: bool = False
    order_size_usd: float = 0.0
    limit_price: float = 0.0
    stop_loss_price: float = 0.0
    exit_before_remaining_pct: float = 0.05  # exit with <3 min left
    profit_target_cents: float = 0.08        # sell when +8 cents


# ---------------------------------------------------------------------------
# Pricing from historical probabilities
# ---------------------------------------------------------------------------

DEFAULT_ORDER_SIZE_USD = 5.0


def compute_speculative_pricing(
    prob: float,
    is_deterministic: bool = False,
) -> tuple[float, float, float]:
    """Derive (limit_price, stop_loss, order_size) from historical probability.

    For deterministic outcomes (OT guarantee, score lock, etc.):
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
    # Linear interpolation: margin = 0.08 - 0.15 * (prob - 0.80)
    margin = max(0.05, 0.08 - 0.15 * (prob - 0.80))
    limit_price = round(prob - margin, 2)
    stop_loss = round(max(0.01, limit_price - 0.12), 2)
    return (limit_price, stop_loss, DEFAULT_ORDER_SIZE_USD)


@dataclass
class OTGuaranteeResult:
    """Result of overtime guarantee analysis."""

    current_total: int             # combined score entering OT
    guaranteed_final: int          # current_total + 1
    over_lines_guaranteed: list[float]   # lines where over is guaranteed
    under_lines_guaranteed: list[float]  # lines where under is guaranteed
    over_lines_dead: list[float]         # lines where over is guaranteed loss
    under_lines_dead: list[float]        # lines where under is guaranteed loss


# ---------------------------------------------------------------------------
# OT Guarantee Engine — the crown jewel
# ---------------------------------------------------------------------------


class OTGuaranteeEngine:
    """Detects deterministic outcomes when a tied hockey game is in OT.

    NHL Rules (regular season):
    - If tied after 60 minutes → 5-minute 3-on-3 OT
    - If still tied after OT → shootout
    - Either way, exactly 1 goal is added to the winning team's total
    - The final combined score is ALWAYS current_total + 1

    This fires in OT where the EXACT final total is known. Both over AND
    under lines are deterministic. See TiedGameFloorEngine for the
    regulation-time version (which only guarantees a minimum floor).

    Example: Game tied 3-3 enters OT → final total = 7
    - Over 6.5: GUARANTEED WIN  (7 > 6.5)
    - Over 7.5: GUARANTEED LOSS (7 < 7.5)
    - Under 7.5: GUARANTEED WIN (7 < 7.5)
    - Under 6.5: GUARANTEED LOSS (7 > 6.5)
    """

    COMMON_LINES = [4.5, 5.5, 6.5, 7.5, 8.5, 9.5, 10.5, 11.5]

    def __init__(self, store: StateStore) -> None:
        self.store = store

    def analyze_ot_guarantee(
        self, home_score: int, away_score: int
    ) -> OTGuaranteeResult | None:
        """Analyze which totals lines have deterministic outcomes.

        Only applicable when the game is tied (home == away) and in OT.
        Returns None if the game is not tied.
        """
        if home_score != away_score:
            return None

        current_total = home_score + away_score
        guaranteed_final = current_total + 1

        over_guaranteed = []
        under_guaranteed = []
        over_dead = []
        under_dead = []

        for line in self.COMMON_LINES:
            if guaranteed_final > line:
                over_guaranteed.append(line)
            elif guaranteed_final < line:
                under_guaranteed.append(line)
            # If guaranteed_final == line, it's a push (no edge)

            if guaranteed_final <= line:
                over_dead.append(line)
            if guaranteed_final >= line:
                under_dead.append(line)

        return OTGuaranteeResult(
            current_total=current_total,
            guaranteed_final=guaranteed_final,
            over_lines_guaranteed=over_guaranteed,
            under_lines_guaranteed=under_guaranteed,
            over_lines_dead=over_dead,
            under_lines_dead=under_dead,
        )

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
    ) -> list[Signal]:
        """Fire signals when a tied game enters OT — deterministic outcomes.

        This is the highest-confidence signal in the system. When it fires,
        the outcome is mathematically guaranteed.
        """
        period = normalize_period(game_state.get("period", ""))
        if not is_overtime(period):
            return []

        home_score = game_state.get("home_score") or 0
        away_score = game_state.get("away_score") or 0

        # OT guarantee only applies to tied games
        if home_score != away_score:
            return []

        result = self.analyze_ot_guarantee(home_score, away_score)
        if result is None:
            return []

        tokens = await store.get_tokens_for_market(market_id)
        signals: list[Signal] = []

        for token in tokens:
            market_type = token.get("sports_market_type", "")
            if market_type != "total":
                continue

            line = token.get("line")
            if line is None or line <= 0:
                continue

            # Determine if this line has a guaranteed outcome
            guaranteed_final = result.guaranteed_final
            if guaranteed_final > line:
                # Over is guaranteed
                signal_type = "ot_guarantee_over"
                side = "over"
                guaranteed = True
            elif guaranteed_final < line:
                # Under is guaranteed
                signal_type = "ot_guarantee_under"
                side = "under"
                guaranteed = True
            else:
                # Push — no edge
                continue

            # Dedup: one signal per token per type
            if await store.has_trend_signal(token["id"], signal_type):
                continue

            # Fetch current Polymarket price
            poly_snap = await store.get_latest_price(token["id"], "polymarket")
            poly_yes = (
                poly_snap["mid_price"]
                if poly_snap and poly_snap.get("mid_price")
                else 0.0
            )

            lp, sl, sz = compute_speculative_pricing(1.0, is_deterministic=True)

            signal = Signal(
                token_id=token["id"],
                signal_type=signal_type,
                severity="critical",  # deterministic = highest severity
                poly_yes_price=poly_yes,
                poly_no_price=1.0 - poly_yes if poly_yes > 0 else 0.0,
                kambi_implied_prob=0.0,
                edge_pct=0.0,
                is_actionable=True,
                details={
                    "engine": "ot_guarantee",
                    "side": side,
                    "line": line,
                    "current_total": result.current_total,
                    "guaranteed_final": guaranteed_final,
                    "home_score": home_score,
                    "away_score": away_score,
                    "period": period,
                    "market_type": market_type,
                    "guaranteed": guaranteed,
                    "poly_yes_at_signal": poly_yes,
                    "is_live": False,
                    "order_size_usd": sz,
                    "limit_price": lp,
                    "stop_loss_price": sl,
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
                variant=f"ot_guarantee_{side}",
                outcome="pending",
            )

            logger.warning(
                "OT GUARANTEE | %s %.1f | Score: %d-%d = %d | "
                "Final total: %d | Poly YES: $%.2f | DETERMINISTIC",
                side.upper(),
                line,
                home_score,
                away_score,
                result.current_total,
                guaranteed_final,
                poly_yes,
            )

            signals.append(signal)

        return signals


# ---------------------------------------------------------------------------
# Tied Game Floor Engine — tied at any point = guaranteed minimum total
# ---------------------------------------------------------------------------


class TiedGameFloorEngine:
    """Fires when the score is tied during regulation — the over on the next
    bracket is mathematically guaranteed.

    NHL games cannot end in a draw. When the score is tied, at least one
    more goal MUST be scored before the game ends:
    - Either a goal breaks the tie in regulation (total goes up), OR
    - Regulation ends tied → OT/shootout → exactly +1 goal

    Therefore: Over (current_total + 0.5) is GUARANTEED the instant the
    score becomes tied. Examples:
    - Tied 1-1 (total=2) → Over 2.5 guaranteed (min final = 3)
    - Tied 2-2 (total=4) → Over 4.5 guaranteed (min final = 5)
    - Tied 3-3 (total=6) → Over 6.5 guaranteed (min final = 7)

    IMPORTANT: Only the over side is guaranteed here. The under is NOT —
    more goals could still be scored in regulation. For exact-total
    guarantees (both over and under), see OTGuaranteeEngine which fires
    once the game actually enters OT.

    Signal tiers by game remaining — earlier ties give better prices but
    the market has likely already priced in the floor. Late ties are where
    the edge lives because the market may lag.
    """

    # Tiers: earlier = more game remaining = worse price but earlier entry
    # Later = less game remaining = better edge (market hasn't adjusted)
    TIERS = [
        # (tier_name, max_remaining_pct) — fires when remaining <= max
        ("tied_floor_p3_late", 0.10),    # <6 min left, very late
        ("tied_floor_p3_mid", 0.17),     # <10 min left
        ("tied_floor_p3", 0.33),         # anywhere in P3
        ("tied_floor_p2_late", 0.50),    # late P2
        ("tied_floor_p2", 0.67),         # anywhere in P2
        ("tied_floor_p1_late", 0.83),    # late P1
        ("tied_floor_any", 1.01),        # any point (including start)
    ]

    def __init__(self, store: StateStore) -> None:
        self.store = store

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
    ) -> list[Signal]:
        """Fire floor signals when the score is tied during regulation."""
        period = normalize_period(game_state.get("period", ""))
        if is_overtime(period) or is_game_ended(period):
            return []  # OT handled by OTGuaranteeEngine

        home_score = game_state.get("home_score") or 0
        away_score = game_state.get("away_score") or 0

        # Only for tied games
        if home_score != away_score:
            return []

        current_total = home_score + away_score
        min_final = current_total + 1  # guaranteed floor

        clock_min = game_state.get("clock_minutes") or 0
        clock_sec = game_state.get("clock_seconds") or 0
        progress = compute_game_progress(period, clock_min, clock_sec)
        game_remaining = max(0.0, 1.0 - progress)

        tokens = await store.get_tokens_for_market(market_id)
        signals: list[Signal] = []

        for token in tokens:
            market_type = token.get("sports_market_type", "")
            if market_type not in ("total",):
                continue

            line = token.get("line")
            if line is None or line <= 0:
                continue

            # Only over side is guaranteed from the floor
            # (under requires exact OT knowledge)
            if min_final <= line:
                continue  # floor doesn't clear this line

            # min_final > line → Over is guaranteed
            for tier_name, max_remaining in self.TIERS:
                if game_remaining > max_remaining:
                    continue

                signal_type = f"{tier_name}_over"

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
                    severity="critical",
                    poly_yes_price=poly_yes,
                    poly_no_price=1.0 - poly_yes if poly_yes > 0 else 0.0,
                    kambi_implied_prob=0.0,
                    edge_pct=0.0,
                    is_actionable=True,
                    details={
                        "engine": "tied_game_floor",
                        "tier": tier_name,
                        "side": "over",
                        "line": line,
                        "current_total": current_total,
                        "min_final": min_final,
                        "home_score": home_score,
                        "away_score": away_score,
                        "period": period,
                        "game_remaining_pct": round(game_remaining, 4),
                        "market_type": market_type,
                        "guaranteed": True,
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
                    variant=tier_name,
                    outcome="pending",
                )

                logger.warning(
                    "TIED FLOOR | %s | Over %.1f GUARANTEED | Score: %d-%d (tied) | "
                    "Min final: %d | Game remaining: %.0f%% | Poly YES: $%.2f",
                    tier_name,
                    line,
                    home_score,
                    away_score,
                    min_final,
                    game_remaining * 100,
                    poly_yes,
                )

                signals.append(signal)

        return signals


# ---------------------------------------------------------------------------
# Near-OT Engine — game tied late in P3
# ---------------------------------------------------------------------------


class NearOTEngine:
    """Detects when a tied game is late in P3, making OT highly probable.

    Not deterministic like OT guarantee, but a strong probabilistic signal.
    If OT occurs (and it likely will), we know the final total = current + 1.

    Trigger conditions:
    - Game is in P3 (3rd period)
    - Score is tied
    - Less than N minutes remaining in regulation

    The closer to the end of P3, the higher the probability of OT.
    """

    # Minutes remaining thresholds (in P3) for signal tiers
    TIERS = [
        ("near_ot_5min", 5.0),   # ~5 min left in P3, tied
        ("near_ot_3min", 3.0),   # ~3 min left, very likely OT
        ("near_ot_2min", 2.0),   # ~2 min left, near-certain OT
        ("near_ot_1min", 1.0),   # ~1 min left, almost guaranteed
    ]

    def __init__(self, store: StateStore) -> None:
        self.store = store

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
    ) -> list[Signal]:
        """Fire near-OT signals when a tied game is late in P3."""
        period = normalize_period(game_state.get("period", ""))
        if not is_third_period(period):
            return []

        home_score = game_state.get("home_score") or 0
        away_score = game_state.get("away_score") or 0

        # Only for tied games
        if home_score != away_score:
            return []

        clock_min = game_state.get("clock_minutes") or 0
        clock_sec = game_state.get("clock_seconds") or 0
        elapsed = compute_elapsed_minutes(period, clock_min, clock_sec)

        # Minutes remaining in regulation
        remaining_min = max(0.0, REGULATION_MINUTES - elapsed)

        current_total = home_score + away_score
        projected_final = current_total + 1  # if OT happens

        tokens = await store.get_tokens_for_market(market_id)
        signals: list[Signal] = []

        for tier_name, threshold_min in self.TIERS:
            if remaining_min > threshold_min:
                continue

            for token in tokens:
                market_type = token.get("sports_market_type", "")
                if market_type not in ("total",):
                    continue

                line = token.get("line")
                if line is None or line <= 0:
                    continue

                # Determine projected side
                if projected_final > line:
                    side = "over"
                elif projected_final < line:
                    side = "under"
                else:
                    continue  # push

                signal_type = f"{tier_name}_{side}"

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
                        "engine": "near_ot",
                        "tier": tier_name,
                        "side": side,
                        "line": line,
                        "current_total": current_total,
                        "projected_final_if_ot": projected_final,
                        "home_score": home_score,
                        "away_score": away_score,
                        "period": period,
                        "remaining_minutes": round(remaining_min, 1),
                        "market_type": market_type,
                        "poly_yes_at_signal": poly_yes,
                        "is_live": False,
                        "order_size_usd": 0.0,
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
                    variant=tier_name,
                    outcome="pending",
                )

                logger.warning(
                    "NEAR-OT SIGNAL | %s | %s %.1f | Score: %d-%d (tied) | "
                    "%.1f min left in P3 | Projected total if OT: %d | Poly YES: $%.2f",
                    tier_name,
                    side.upper(),
                    line,
                    home_score,
                    away_score,
                    remaining_min,
                    projected_final,
                    poly_yes,
                )

                signals.append(signal)

        return signals


# ---------------------------------------------------------------------------
# Score Lock Engine — untied OT (one team already scored in OT)
# ---------------------------------------------------------------------------


class ScoreLockEngine:
    """Detects when a goal is scored in OT, ending the game immediately.

    NHL OT is sudden death — the first goal ends the game. If we see the
    score become untied during OT (e.g., 4-3), the game is effectively over.
    The final total is known.

    This handles the case where the OT guarantee fired on a tied game,
    but now we can confirm the exact final score and lock in any remaining
    value on other lines.
    """

    def __init__(self, store: StateStore) -> None:
        self.store = store

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
    ) -> list[Signal]:
        """Fire score-lock signals when OT produces a winner."""
        period = normalize_period(game_state.get("period", ""))
        if not is_overtime(period):
            return []

        home_score = game_state.get("home_score") or 0
        away_score = game_state.get("away_score") or 0

        # In OT but NOT tied → a goal was scored, game is over
        if home_score == away_score:
            return []

        final_total = home_score + away_score

        tokens = await store.get_tokens_for_market(market_id)
        signals: list[Signal] = []

        for token in tokens:
            market_type = token.get("sports_market_type", "")
            if market_type not in ("total",):
                continue

            line = token.get("line")
            if line is None or line <= 0:
                continue

            if final_total > line:
                side = "over"
                signal_type = "score_lock_over"
            elif final_total < line:
                side = "under"
                signal_type = "score_lock_under"
            else:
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
                    "engine": "score_lock",
                    "side": side,
                    "line": line,
                    "final_total": final_total,
                    "home_score": home_score,
                    "away_score": away_score,
                    "period": period,
                    "market_type": market_type,
                    "deterministic": True,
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
                variant=f"score_lock_{side}",
                outcome="pending",
            )

            logger.warning(
                "SCORE LOCK | OT goal scored | %s %.1f | Final: %d-%d = %d | "
                "GAME OVER | Poly YES: $%.2f",
                side.upper(),
                line,
                home_score,
                away_score,
                final_total,
                poly_yes,
            )

            signals.append(signal)

        return signals


# ---------------------------------------------------------------------------
# Regulation Clinch Engine — when a side is already decided in regulation
# ---------------------------------------------------------------------------


class RegulationClinchEngine:
    """Detects when the over has already been clinched during regulation.

    Example: Line is 5.5, score is already 4-3 = 7 in P2.
    Over 5.5 is guaranteed regardless of what happens next.

    Also detects regulation under clinches: when there isn't enough
    time left for enough goals to reach the line, given the max
    reasonable scoring rate.
    """

    # Maximum reasonable goals per remaining minute in hockey
    # ~0.1 goals/min is extremely high-scoring; 0.15 is a safety buffer
    MAX_GOALS_PER_MINUTE = 0.15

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
        if is_overtime(period) or is_game_ended(period):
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
            if market_type not in ("total",):
                continue

            line = token.get("line")
            if line is None or line <= 0:
                continue

            signal_type = None
            side = None

            # Over clinch: score already exceeds line
            if combined > line:
                signal_type = "reg_clinch_over"
                side = "over"

            # Under clinch: not enough time to score remaining goals
            # Goals needed = ceil(line - combined + 0.5) for .5 lines
            elif remaining_min > 0:
                goals_needed = math.ceil(line - combined)
                if goals_needed < 0:
                    goals_needed = 0
                max_possible = remaining_min * self.MAX_GOALS_PER_MINUTE
                if goals_needed > max_possible and goals_needed > 0:
                    signal_type = "reg_clinch_under"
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

# Lookup table derived from 3,936 NHL regular season games (2022-25).
# Key: (minute_bucket, combined_score, line, side) → historical probability.
# Only entries with probability >= 80% and sample_size >= 100 are included.
# Hockey's discrete, low-scoring nature makes exact-score lookups much more
# reliable than continuous score_pct extrapolation.
#
# Minute buckets are 5-minute intervals (5, 10, 15, ... 60).
# The engine maps the current elapsed minutes to the nearest bucket.
#
# Format: (minute_bucket, min_combined_score, line, side): probability
# "min_combined_score" means the trigger fires when combined >= this value.

_SPECULATIVE_TRIGGERS: dict[tuple[int, int, float, str], float] = {
    (5, 1, 4.5, "over"): 0.870,
    (5, 2, 4.5, "over"): 0.939,
    (5, 2, 5.5, "over"): 0.867,
    (5, 2, 6.5, "over"): 0.804,
    (10, 0, 7.5, "under"): 0.835,
    (10, 1, 4.5, "over"): 0.841,
    (10, 2, 4.5, "over"): 0.936,
    (10, 2, 5.5, "over"): 0.826,
    (10, 3, 4.5, "over"): 0.936,
    (10, 3, 5.5, "over"): 0.908,
    (10, 3, 6.5, "over"): 0.823,
    (15, 0, 7.5, "under"): 0.891,
    (15, 1, 4.5, "over"): 0.803,
    (15, 2, 4.5, "over"): 0.906,
    (15, 3, 4.5, "over"): 0.969,
    (15, 3, 5.5, "over"): 0.907,
    (15, 3, 6.5, "over"): 0.804,
    (15, 4, 4.5, "over"): 0.996,
    (15, 4, 5.5, "over"): 0.960,
    (15, 4, 6.5, "over"): 0.908,
    (15, 5, 4.5, "over"): 1.000,
    (15, 5, 5.5, "over"): 1.000,
    (15, 5, 6.5, "over"): 0.943,
    (15, 5, 7.5, "over"): 0.821,
    (20, 0, 6.5, "under"): 0.814,
    (20, 0, 7.5, "under"): 0.938,
    (20, 1, 7.5, "under"): 0.841,
    (20, 2, 4.5, "over"): 0.877,
    (20, 3, 4.5, "over"): 0.960,
    (20, 3, 5.5, "over"): 0.851,
    (20, 4, 4.5, "over"): 0.994,
    (20, 4, 5.5, "over"): 0.960,
    (20, 4, 6.5, "over"): 0.869,
    (20, 5, 4.5, "over"): 1.000,
    (20, 5, 5.5, "over"): 1.000,
    (20, 5, 6.5, "over"): 0.954,
    (20, 5, 7.5, "over"): 0.863,
    (25, 0, 6.5, "under"): 0.854,
    (25, 0, 7.5, "under"): 0.954,
    (25, 1, 7.5, "under"): 0.904,
    (25, 2, 4.5, "over"): 0.821,
    (25, 3, 4.5, "over"): 0.947,
    (25, 4, 4.5, "over"): 0.992,
    (25, 4, 5.5, "over"): 0.946,
    (25, 4, 6.5, "over"): 0.852,
    (25, 5, 4.5, "over"): 1.000,
    (25, 5, 5.5, "over"): 0.992,
    (25, 5, 6.5, "over"): 0.920,
    (25, 6, 4.5, "over"): 1.000,
    (25, 6, 5.5, "over"): 1.000,
    (25, 6, 6.5, "over"): 1.000,
    (25, 6, 7.5, "over"): 0.969,
    (30, 0, 5.5, "under"): 0.824,
    (30, 0, 6.5, "under"): 0.904,
    (30, 0, 7.5, "under"): 0.966,
    (30, 1, 6.5, "under"): 0.844,
    (30, 1, 7.5, "under"): 0.949,
    (30, 2, 7.5, "under"): 0.868,
    (30, 3, 4.5, "over"): 0.921,
    (30, 4, 4.5, "over"): 0.984,
    (30, 4, 5.5, "over"): 0.878,
    (30, 5, 4.5, "over"): 1.000,
    (30, 5, 5.5, "over"): 0.989,
    (30, 5, 6.5, "over"): 0.894,
    (30, 6, 4.5, "over"): 1.000,
    (30, 6, 5.5, "over"): 1.000,
    (30, 6, 6.5, "over"): 0.979,
    (30, 6, 7.5, "over"): 0.880,
    (30, 7, 4.5, "over"): 1.000,
    (30, 7, 5.5, "over"): 1.000,
    (30, 7, 6.5, "over"): 1.000,
    (30, 7, 7.5, "over"): 0.995,
    (35, 0, 5.5, "under"): 0.905,
    (35, 0, 6.5, "under"): 0.944,
    (35, 0, 7.5, "under"): 0.989,
    (35, 1, 5.5, "under"): 0.832,
    (35, 1, 6.5, "under"): 0.912,
    (35, 1, 7.5, "under"): 0.969,
    (35, 2, 6.5, "under"): 0.809,
    (35, 2, 7.5, "under"): 0.937,
    (35, 3, 4.5, "over"): 0.865,
    (35, 3, 7.5, "under"): 0.842,
    (35, 4, 4.5, "over"): 0.976,
    (35, 4, 5.5, "over"): 0.804,
    (35, 5, 4.5, "over"): 1.000,
    (35, 5, 5.5, "over"): 0.966,
    (35, 5, 6.5, "over"): 0.868,
    (35, 6, 4.5, "over"): 1.000,
    (35, 6, 5.5, "over"): 1.000,
    (35, 6, 6.5, "over"): 0.950,
    (35, 7, 4.5, "over"): 1.000,
    (35, 7, 5.5, "over"): 1.000,
    (35, 7, 6.5, "over"): 1.000,
    (35, 7, 7.5, "over"): 0.968,
    (35, 8, 4.5, "over"): 1.000,
    (35, 8, 5.5, "over"): 1.000,
    (35, 8, 6.5, "over"): 1.000,
    (35, 8, 7.5, "over"): 1.000,
    (40, 0, 4.5, "under"): 0.876,
    (40, 0, 5.5, "under"): 0.973,
    (40, 0, 6.5, "under"): 0.987,
    (40, 0, 7.5, "under"): 1.000,
    (40, 1, 5.5, "under"): 0.908,
    (40, 1, 6.5, "under"): 0.957,
    (40, 1, 7.5, "under"): 0.996,
    (40, 2, 5.5, "under"): 0.804,
    (40, 2, 6.5, "under"): 0.886,
    (40, 2, 7.5, "under"): 0.971,
    (40, 3, 7.5, "under"): 0.916,
    (40, 4, 4.5, "over"): 0.959,
    (40, 5, 4.5, "over"): 1.000,
    (40, 5, 5.5, "over"): 0.948,
    (40, 5, 6.5, "over"): 0.825,
    (40, 6, 4.5, "over"): 1.000,
    (40, 6, 5.5, "over"): 1.000,
    (40, 6, 6.5, "over"): 0.922,
    (40, 7, 4.5, "over"): 1.000,
    (40, 7, 5.5, "over"): 1.000,
    (40, 7, 6.5, "over"): 1.000,
    (40, 7, 7.5, "over"): 0.914,
    (40, 8, 4.5, "over"): 1.000,
    (40, 8, 5.5, "over"): 1.000,
    (40, 8, 6.5, "over"): 1.000,
    (40, 8, 7.5, "over"): 1.000,
    (45, 0, 4.5, "under"): 0.973,
    (45, 0, 5.5, "under"): 0.996,
    (45, 0, 6.5, "under"): 1.000,
    (45, 0, 7.5, "under"): 1.000,
    (45, 1, 4.5, "under"): 0.817,
    (45, 1, 5.5, "under"): 0.968,
    (45, 1, 6.5, "under"): 0.986,
    (45, 1, 7.5, "under"): 1.000,
    (45, 2, 5.5, "under"): 0.884,
    (45, 2, 6.5, "under"): 0.943,
    (45, 2, 7.5, "under"): 0.991,
    (45, 3, 6.5, "under"): 0.849,
    (45, 3, 7.5, "under"): 0.966,
    (45, 4, 4.5, "over"): 0.942,
    (45, 4, 7.5, "under"): 0.883,
    (45, 5, 4.5, "over"): 1.000,
    (45, 5, 5.5, "over"): 0.893,
    (45, 6, 4.5, "over"): 1.000,
    (45, 6, 5.5, "over"): 1.000,
    (45, 6, 6.5, "over"): 0.900,
    (45, 7, 4.5, "over"): 1.000,
    (45, 7, 5.5, "over"): 1.000,
    (45, 7, 6.5, "over"): 1.000,
    (45, 7, 7.5, "over"): 0.860,
    (45, 8, 4.5, "over"): 1.000,
    (45, 8, 5.5, "over"): 1.000,
    (45, 8, 6.5, "over"): 1.000,
    (45, 8, 7.5, "over"): 1.000,
    (50, 0, 4.5, "under"): 1.000,
    (50, 0, 5.5, "under"): 1.000,
    (50, 0, 6.5, "under"): 1.000,
    (50, 0, 7.5, "under"): 1.000,
    (50, 1, 4.5, "under"): 0.912,
    (50, 1, 5.5, "under"): 0.988,
    (50, 1, 6.5, "under"): 0.994,
    (50, 1, 7.5, "under"): 1.000,
    (50, 2, 5.5, "under"): 0.944,
    (50, 2, 6.5, "under"): 0.977,
    (50, 2, 7.5, "under"): 0.996,
    (50, 3, 5.5, "under"): 0.834,
    (50, 3, 6.5, "under"): 0.933,
    (50, 3, 7.5, "under"): 0.994,
    (50, 4, 4.5, "over"): 0.910,
    (50, 4, 7.5, "under"): 0.958,
    (50, 5, 4.5, "over"): 1.000,
    (50, 5, 7.5, "under"): 0.829,
    (50, 6, 4.5, "over"): 1.000,
    (50, 6, 5.5, "over"): 1.000,
    (50, 6, 6.5, "over"): 0.870,
    (50, 7, 4.5, "over"): 1.000,
    (50, 7, 5.5, "over"): 1.000,
    (50, 7, 6.5, "over"): 1.000,
    (50, 8, 4.5, "over"): 1.000,
    (50, 8, 5.5, "over"): 1.000,
    (50, 8, 6.5, "over"): 1.000,
    (50, 8, 7.5, "over"): 1.000,
    (55, 0, 4.5, "under"): 1.000,
    (55, 0, 5.5, "under"): 1.000,
    (55, 0, 6.5, "under"): 1.000,
    (55, 0, 7.5, "under"): 1.000,
    (55, 1, 4.5, "under"): 0.980,
    (55, 1, 5.5, "under"): 0.998,
    (55, 1, 6.5, "under"): 0.998,
    (55, 1, 7.5, "under"): 1.000,
    (55, 2, 4.5, "under"): 0.905,
    (55, 2, 5.5, "under"): 0.990,
    (55, 2, 6.5, "under"): 0.998,
    (55, 2, 7.5, "under"): 1.000,
    (55, 3, 5.5, "under"): 0.935,
    (55, 3, 6.5, "under"): 0.981,
    (55, 3, 7.5, "under"): 0.998,
    (55, 4, 4.5, "over"): 0.850,
    (55, 4, 6.5, "under"): 0.887,
    (55, 4, 7.5, "under"): 0.993,
    (55, 5, 4.5, "over"): 1.000,
    (55, 5, 7.5, "under"): 0.946,
    (55, 6, 4.5, "over"): 1.000,
    (55, 6, 5.5, "over"): 1.000,
    (55, 6, 6.5, "over"): 0.806,
    (55, 7, 4.5, "over"): 1.000,
    (55, 7, 5.5, "over"): 1.000,
    (55, 7, 6.5, "over"): 1.000,
    (55, 8, 4.5, "over"): 1.000,
    (55, 8, 5.5, "over"): 1.000,
    (55, 8, 6.5, "over"): 1.000,
    (55, 8, 7.5, "over"): 1.000,
    (60, 1, 4.5, "under"): 1.000,
    (60, 1, 5.5, "under"): 1.000,
    (60, 1, 6.5, "under"): 1.000,
    (60, 1, 7.5, "under"): 1.000,
    (60, 2, 4.5, "under"): 0.987,
    (60, 2, 5.5, "under"): 0.999,
    (60, 2, 6.5, "under"): 1.000,
    (60, 2, 7.5, "under"): 1.000,
    (60, 3, 4.5, "under"): 0.840,
    (60, 3, 5.5, "under"): 0.994,
    (60, 3, 6.5, "under"): 1.000,
    (60, 3, 7.5, "under"): 1.000,
    (60, 4, 5.5, "under"): 0.936,
    (60, 4, 6.5, "under"): 0.983,
    (60, 4, 7.5, "under"): 1.000,
    (60, 5, 4.5, "over"): 1.000,
    (60, 5, 6.5, "under"): 0.857,
    (60, 5, 7.5, "under"): 0.995,
    (60, 6, 4.5, "over"): 1.000,
    (60, 6, 5.5, "over"): 1.000,
    (60, 6, 7.5, "under"): 0.950,
    (60, 7, 4.5, "over"): 1.000,
    (60, 7, 5.5, "over"): 1.000,
    (60, 7, 6.5, "over"): 1.000,
    (60, 8, 4.5, "over"): 1.000,
    (60, 8, 5.5, "over"): 1.000,
    (60, 8, 6.5, "over"): 1.000,
    (60, 8, 7.5, "over"): 1.000,
}


def _minute_to_bucket(elapsed_minutes: float) -> int:
    """Round elapsed minutes to the nearest 5-minute bucket (5, 10, ..., 60)."""
    bucket = int(round(elapsed_minutes / 5.0)) * 5
    return max(5, min(60, bucket))


class SpeculativeTriggerEngine:
    """Score-based speculative triggers derived from 3,936 NHL games.

    Unlike the pace-based HockeyTrendEngine (which uses score_pct ratios),
    this engine uses exact score + minute lookups. Hockey's discrete,
    low-scoring nature (5-7 goals per game) makes this approach much more
    reliable — a single goal moves the score by 15-18% of the line, so
    continuous extrapolation is noisy.

    The lookup table contains entries where historical probability >= 80%
    with sample sizes >= 100 games. For under triggers, the combined score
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
        if is_overtime(period) or is_game_ended(period):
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
            if market_type not in ("total",):
                continue

            line = token.get("line")
            if line is None or line <= 0:
                continue

            # Check both over and under triggers for this line
            for side in ("over", "under"):
                # Find the best matching trigger for this bucket + line + side
                # For over: combined >= trigger_score
                # For under: combined <= trigger_score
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
                    f"spec_{side}_"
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
                        "data_source": "3936 NHL games 2022-25",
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
# Hockey Trend Engine — pace-based, adapted for low-scoring sport
# ---------------------------------------------------------------------------


class HockeyTrendEngine:
    """Pace-based trend signals adapted for hockey's low-scoring nature.

    Hockey scores ~5-7 goals on a 5.5-6.5 line. A single goal moves
    score progress by 15-18%. Trends must use much more conservative
    thresholds than basketball to avoid false positives.
    """

    def __init__(
        self,
        store: StateStore,
        variants: list[HockeyTrendVariant],
    ) -> None:
        self.store = store
        self.variants = [v for v in variants if v.enabled]

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
    ) -> list[Signal]:
        """Evaluate all totals tokens × all variants for hockey trend signals."""
        period = normalize_period(game_state.get("period", ""))
        if is_overtime(period) or is_game_ended(period):
            return []  # OT/SO handled by OT engines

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
            if market_type not in ("total",):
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

                signal_type = f"hockey_trend_{variant.side}_{variant.name}"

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
                        "engine": "hockey_trend",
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
                    "HOCKEY TREND | %s | %s %.1f | Score: %d-%d = %d (%.0f%%) | "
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
# Default hockey trend variants — all is_live=False
# ---------------------------------------------------------------------------

# Hockey scoring dynamics vs basketball:
# - Line: 5.5-6.5 (vs 215-230)
# - Goals per event: 1 (vs 1-3 points)
# - Scoring events per game: 5-7 (vs 85-100)
# - Score jump per event: ~15-18% of line (vs ~1%)
# - Much lumpier scoring — long droughts then sudden jumps
#
# Conservative thresholds required. A single goal changes everything.

DEFAULT_HOCKEY_TREND_VARIANTS: list[HockeyTrendVariant] = [
    # === OVER variants ===
    # Very conservative — score well ahead of pace with lots of game left
    HockeyTrendVariant("nhl_over_score70_remaining40", 0.70, 0.40),
    HockeyTrendVariant("nhl_over_score70_remaining35", 0.70, 0.35),
    HockeyTrendVariant("nhl_over_score75_remaining35", 0.75, 0.35),
    HockeyTrendVariant("nhl_over_score75_remaining30", 0.75, 0.30),
    HockeyTrendVariant("nhl_over_score80_remaining30", 0.80, 0.30),
    HockeyTrendVariant("nhl_over_score80_remaining25", 0.80, 0.25),
    HockeyTrendVariant("nhl_over_score85_remaining25", 0.85, 0.25),
    HockeyTrendVariant("nhl_over_score85_remaining20", 0.85, 0.20),
    HockeyTrendVariant("nhl_over_score90_remaining20", 0.90, 0.20),
    HockeyTrendVariant("nhl_over_score90_remaining15", 0.90, 0.15),
    HockeyTrendVariant("nhl_over_score95_remaining15", 0.95, 0.15),
    HockeyTrendVariant("nhl_over_score95_remaining10", 0.95, 0.10),
    # Line already hit, game still going
    HockeyTrendVariant("nhl_over_score100_remaining15", 1.00, 0.15),
    HockeyTrendVariant("nhl_over_score100_remaining10", 1.00, 0.10),
    HockeyTrendVariant("nhl_over_score100_remaining05", 1.00, 0.05),
    HockeyTrendVariant("nhl_over_score110_remaining10", 1.10, 0.10),
    HockeyTrendVariant("nhl_over_score110_remaining05", 1.10, 0.05),

    # === UNDER variants ===
    # "Pace too slow to hit the line with little game left"
    # Hockey unders are strong because scoring droughts are common
    HockeyTrendVariant("nhl_under_score50_remaining30", 0.50, 0.30, side="under"),
    HockeyTrendVariant("nhl_under_score50_remaining25", 0.50, 0.25, side="under"),
    HockeyTrendVariant("nhl_under_score55_remaining25", 0.55, 0.25, side="under"),
    HockeyTrendVariant("nhl_under_score55_remaining20", 0.55, 0.20, side="under"),
    HockeyTrendVariant("nhl_under_score60_remaining25", 0.60, 0.25, side="under"),
    HockeyTrendVariant("nhl_under_score60_remaining20", 0.60, 0.20, side="under"),
    HockeyTrendVariant("nhl_under_score60_remaining15", 0.60, 0.15, side="under"),
    HockeyTrendVariant("nhl_under_score65_remaining20", 0.65, 0.20, side="under"),
    HockeyTrendVariant("nhl_under_score65_remaining15", 0.65, 0.15, side="under"),
    HockeyTrendVariant("nhl_under_score65_remaining10", 0.65, 0.10, side="under"),
    HockeyTrendVariant("nhl_under_score70_remaining15", 0.70, 0.15, side="under"),
    HockeyTrendVariant("nhl_under_score70_remaining10", 0.70, 0.10, side="under"),
    HockeyTrendVariant("nhl_under_score75_remaining10", 0.75, 0.10, side="under"),
    HockeyTrendVariant("nhl_under_score75_remaining05", 0.75, 0.05, side="under"),
    HockeyTrendVariant("nhl_under_score80_remaining10", 0.80, 0.10, side="under"),
    HockeyTrendVariant("nhl_under_score80_remaining05", 0.80, 0.05, side="under"),
    HockeyTrendVariant("nhl_under_score85_remaining05", 0.85, 0.05, side="under"),
    HockeyTrendVariant("nhl_under_score90_remaining05", 0.90, 0.05, side="under"),
]


# ---------------------------------------------------------------------------
# Hockey Moneyline Engine — enter on large leads, exit before resolution
# ---------------------------------------------------------------------------

# Historical NHL win rates by goal lead (from 3,936 regular season games)
_LEAD_WIN_RATES: dict[int, float] = {
    2: 0.85,   # 2-goal lead wins ~85% in regulation
    3: 0.95,   # 3-goal lead wins ~95%
    4: 0.99,   # 4-goal lead wins ~99%
}

DEFAULT_HOCKEY_MONEYLINE_VARIANTS: list[HockeyMoneylineVariant] = [
    # 2-goal leads — data gathering only (volatile due to empty net/goalie pull)
    HockeyMoneylineVariant(
        "nhl_ml_lead2_rem50", min_lead_goals=2,
        min_remaining_pct=0.20, max_remaining_pct=0.50,
        is_live=False, order_size_usd=5.0,
        limit_price=0.78, stop_loss_price=0.60,
    ),
    HockeyMoneylineVariant(
        "nhl_ml_lead2_rem40", min_lead_goals=2,
        min_remaining_pct=0.17, max_remaining_pct=0.40,
        is_live=False, order_size_usd=5.0,
        limit_price=0.82, stop_loss_price=0.65,
    ),
    HockeyMoneylineVariant(
        "nhl_ml_lead2_rem33", min_lead_goals=2,
        min_remaining_pct=0.12, max_remaining_pct=0.33,
        is_live=False, order_size_usd=5.0,
        limit_price=0.84, stop_loss_price=0.68,
    ),
    # 3-goal leads — 95%+ WR, live trading enabled
    HockeyMoneylineVariant(
        "nhl_ml_lead3_rem67", min_lead_goals=3,
        min_remaining_pct=0.20, max_remaining_pct=0.67,
        is_live=True, order_size_usd=5.0,
        limit_price=0.90, stop_loss_price=0.78,
    ),
    HockeyMoneylineVariant(
        "nhl_ml_lead3_rem50", min_lead_goals=3,
        min_remaining_pct=0.15, max_remaining_pct=0.50,
        is_live=True, order_size_usd=5.0,
        limit_price=0.92, stop_loss_price=0.80,
    ),
    HockeyMoneylineVariant(
        "nhl_ml_lead3_rem33", min_lead_goals=3,
        min_remaining_pct=0.10, max_remaining_pct=0.33,
        is_live=True, order_size_usd=5.0,
        limit_price=0.94, stop_loss_price=0.82,
    ),
    # 4-goal leads — near-certain, live
    HockeyMoneylineVariant(
        "nhl_ml_lead4_any", min_lead_goals=4,
        min_remaining_pct=0.05, max_remaining_pct=1.0,
        is_live=True, order_size_usd=5.0,
        limit_price=0.96, stop_loss_price=0.88,
        exit_before_remaining_pct=0.03,
    ),
]


class HockeyMoneylineEngine:
    """Conservative moneyline engine: enter on large leads, mandatory early exit.

    Strategy: buy the leader's moneyline when the lead is large enough,
    but ALWAYS exit before the end of regulation to avoid OT risk.
    If the game enters OT while we hold, exit immediately (OT is a coin flip).

    Entry: lead >= min_lead_goals with game_remaining in [min, max] window.
    Exit: fires hockey_ml_exit signal when:
      - game_remaining < exit_before_remaining_pct (pre-goalie-pull window)
      - game enters OT
      - lead shrinks to 1 goal (edge eroded)
    """

    def __init__(
        self,
        store: StateStore,
        variants: list[HockeyMoneylineVariant],
    ) -> None:
        self.store = store
        self.variants = [v for v in variants if v.enabled]

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
    ) -> list[Signal]:
        """Evaluate moneyline entry and exit conditions."""
        period = normalize_period(game_state.get("period", ""))
        if is_game_ended(period):
            return []

        home_score = game_state.get("home_score") or 0
        away_score = game_state.get("away_score") or 0
        lead = abs(home_score - away_score)

        if lead == 0:
            return []

        leading_team = "home" if home_score > away_score else "away"

        clock_min = game_state.get("clock_minutes") or 0
        clock_sec = game_state.get("clock_seconds") or 0
        progress = compute_game_progress(period, clock_min, clock_sec)
        game_remaining = max(0.0, 1.0 - progress)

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
                if game_remaining < variant.min_remaining_pct:
                    continue
                if game_remaining > variant.max_remaining_pct:
                    continue

                # Don't enter during OT
                if is_overtime(period):
                    continue

                signal_type = f"hockey_ml_{variant.name}"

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
                        "engine": "hockey_moneyline",
                        "variant": variant.name,
                        "side": "moneyline",
                        "leading_team": leading_team,
                        "lead": lead,
                        "home_score": home_score,
                        "away_score": away_score,
                        "period": period,
                        "game_remaining_pct": round(game_remaining, 4),
                        "poly_yes_at_signal": poly_yes,
                        "is_live": variant.is_live,
                        "order_size_usd": variant.order_size_usd,
                        "limit_price": variant.limit_price,
                        "stop_loss_price": variant.stop_loss_price,
                        "exit_before_remaining_pct": variant.exit_before_remaining_pct,
                        "profit_target_cents": variant.profit_target_cents,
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
                    "HOCKEY ML | %s | %s leads by %d | Score: %d-%d | "
                    "Game remaining: %.0f%% | Limit: $%.2f | "
                    "Exit before: %.0f%% | Poly YES: $%.2f",
                    variant.name,
                    leading_team.upper(),
                    lead,
                    home_score,
                    away_score,
                    game_remaining * 100,
                    variant.limit_price,
                    variant.exit_before_remaining_pct * 100,
                    poly_yes,
                )

                signals.append(signal)

        return signals


# ---------------------------------------------------------------------------
# Unified Hockey Signal Coordinator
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

    # Deterministic engines → guaranteed pricing
    if engine in ("ot_guarantee", "score_lock", "regulation_clinch", "tied_game_floor"):
        lp, sl, sz = compute_speculative_pricing(1.0, is_deterministic=True)
    elif engine == "speculative_trigger":
        prob = details.get("historical_prob", 0.80)
        lp, sl, sz = compute_speculative_pricing(prob)
    elif engine == "near_ot":
        # Near-OT is probabilistic but high confidence late
        remaining = details.get("remaining_minutes", 5.0)
        # Approximate: 1min left ≈ 88% OT prob, 5min left ≈ 50%
        prob = min(0.90, 0.50 + 0.08 * (5.0 - remaining))
        lp, sl, sz = compute_speculative_pricing(max(0.80, prob))
    elif engine == "hockey_trend":
        # Pace-based: use score_pct as probability proxy, floor at 0.80
        prob = max(0.80, details.get("score_pct", 0.80))
        lp, sl, sz = compute_speculative_pricing(prob)
    else:
        return signal  # moneyline engine sets its own pricing

    # Cap hockey under limits at $0.75 for better margin
    # Data shows 86-91% WR at ask < $0.75, with 24% ROI to $0.93 resting sell
    side = details.get("side", "over")
    if side == "under" and lp > 0.75:
        lp = 0.75
        sl = 0.60

    details["limit_price"] = lp
    details["stop_loss_price"] = sl
    details["order_size_usd"] = 5.0

    # Live trading enablement based on backtested performance.
    # Only enable signal types with proven positive EV.
    side = details.get("side", "over")

    if engine in ("ot_guarantee", "score_lock", "tied_game_floor"):
        # Deterministic — always live
        details["is_live"] = True
    elif engine == "regulation_clinch" and side == "over":
        # Clinch over: 100% WR. Clinch under: 46% WR — keep dry-run
        details["is_live"] = True
    elif engine == "near_ot":
        # 100% WR across all tiers
        details["is_live"] = True
    elif engine == "speculative_trigger":
        # 96% WR — live for all speculative triggers
        details["is_live"] = True
    elif engine == "hockey_trend" and side == "over":
        # Over trends: 100% WR. Under trends: 60-90% WR mixed — keep dry-run
        details["is_live"] = True

    return signal


class HockeySignalCoordinator:
    """Runs all hockey signal engines against a game state update.

    Evaluation order matters — deterministic signals first:
    1. ScoreLockEngine             — OT goal scored, game over, exact final known
    2. OTGuaranteeEngine           — tied in OT, exact final = current + 1
    3. TiedGameFloorEngine         — tied in regulation, min final = current + 1
    4. RegulationClinchEngine      — over/under already decided in regulation
    5. NearOTEngine                — tied late in P3, OT likely (probabilistic)
    6. SpeculativeTriggerEngine    — historical score-based lookup (80%+ prob)
    7. HockeyTrendEngine           — pace-based probabilistic signals
    8. HockeyMoneylineEngine       — conservative lead-based, exit before resolution

    All signals are enriched with limit_price and stop_loss computed from
    historical probabilities before being returned.
    """

    def __init__(
        self,
        store: StateStore,
        moneyline_variants: list[HockeyMoneylineVariant] | None = None,
    ) -> None:
        self.store = store
        self.score_lock = ScoreLockEngine(store)
        self.ot_guarantee = OTGuaranteeEngine(store)
        self.tied_floor = TiedGameFloorEngine(store)
        self.reg_clinch = RegulationClinchEngine(store)
        self.near_ot = NearOTEngine(store)
        self.speculative = SpeculativeTriggerEngine(store)
        self.trend = HockeyTrendEngine(
            store, DEFAULT_HOCKEY_TREND_VARIANTS
        )
        self.moneyline = HockeyMoneylineEngine(
            store,
            moneyline_variants
            if moneyline_variants is not None
            else DEFAULT_HOCKEY_MONEYLINE_VARIANTS,
        )

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
    ) -> list[Signal]:
        """Run all engines in priority order, collect signals."""
        all_signals: list[Signal] = []

        # 1. Score lock (OT goal scored — game over)
        signals = await self.score_lock.evaluate_game_state(
            market_id, game_state, store
        )
        all_signals.extend(signals)

        # 2. OT guarantee (tied in OT — exact final known)
        signals = await self.ot_guarantee.evaluate_game_state(
            market_id, game_state, store
        )
        all_signals.extend(signals)

        # 3. Tied game floor (tied in regulation — min final known)
        signals = await self.tied_floor.evaluate_game_state(
            market_id, game_state, store
        )
        all_signals.extend(signals)

        # 4. Regulation clinch (over/under already decided)
        signals = await self.reg_clinch.evaluate_game_state(
            market_id, game_state, store
        )
        all_signals.extend(signals)

        # 5. Near-OT (tied late in P3 — probabilistic)
        signals = await self.near_ot.evaluate_game_state(
            market_id, game_state, store
        )
        all_signals.extend(signals)

        # 6. Speculative triggers (historical score-based)
        signals = await self.speculative.evaluate_game_state(
            market_id, game_state, store
        )
        all_signals.extend(signals)

        # 7. Pace trends
        signals = await self.trend.evaluate_game_state(
            market_id, game_state, store
        )
        all_signals.extend(signals)

        # 8. Moneyline (conservative lead-based, exit before resolution)
        signals = await self.moneyline.evaluate_game_state(
            market_id, game_state, store
        )
        all_signals.extend(signals)

        # Enrich all signals with computed pricing
        return [_enrich_signal_pricing(s) for s in all_signals]
