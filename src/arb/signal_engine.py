"""SignalEngine — arbitrage detection and signal generation."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from arb.config import MoneylineVariant, TrendVariant
from arb.store import StateStore, is_fresh

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class PriceUpdate:
    """Incoming price tick from either platform."""

    token_id: int
    source: str  # 'polymarket' or 'kambi'
    mid_price: float
    implied_probability: float
    is_suspended: bool = False
    captured_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class Signal:
    """Emitted when cross-platform prices diverge beyond threshold."""

    token_id: int
    signal_type: str  # 'arb_opportunity' | 'price_divergence' | 'stale_line'
    severity: str  # 'info' | 'warning' | 'critical'
    poly_yes_price: float
    poly_no_price: float
    kambi_implied_prob: float
    edge_pct: float
    is_actionable: bool
    details: dict = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


# ---------------------------------------------------------------------------
# Pure computation helpers
# ---------------------------------------------------------------------------


def compute_edge(poly_yes_price: float, kambi_implied_yes: float) -> float:
    """Positive means Polymarket is cheap vs Kambi. Returns signed float."""
    return kambi_implied_yes - poly_yes_price


def check_arb(poly_yes: float, kambi_implied_no: float) -> float | None:
    """Return guaranteed profit per dollar if total < 1.0, else None."""
    total = poly_yes + kambi_implied_no
    if total < 1.0:
        return round(1.0 - total, 10)
    return None


def compute_severity(edge: float) -> str:
    """Map absolute edge to severity bucket."""
    abs_edge = abs(edge)
    if abs_edge > 0.05:
        return "critical"
    if abs_edge >= 0.02:
        return "warning"
    return "info"


def is_actionable(
    poly_snapshot: dict,
    kambi_snapshot: dict,
    kambi_bet_offer_suspended: bool,
    stale_threshold_sec: float = 30.0,
) -> bool:
    """True only when both snapshots are fresh and Kambi is not suspended."""
    if kambi_bet_offer_suspended:
        return False
    if not is_fresh(poly_snapshot, stale_threshold_sec):
        return False
    if not is_fresh(kambi_snapshot, stale_threshold_sec):
        return False
    return True


# ---------------------------------------------------------------------------
# SignalEngine
# ---------------------------------------------------------------------------


class SignalEngine:
    """Compares cross-platform prices and emits Signal objects."""

    def __init__(self, store: StateStore, edge_threshold: float = 0.02) -> None:
        self.store = store
        self.edge_threshold = edge_threshold

    async def evaluate(self, price_update: PriceUpdate) -> Signal | None:
        """Evaluate a price update and emit a signal if edge exceeds threshold."""
        token_id = price_update.token_id

        # Determine the other source
        if price_update.source == "polymarket":
            other_source = "kambi"
        else:
            other_source = "polymarket"

        # Fetch latest price from the other platform
        other_snapshot = await self.store.get_latest_price(token_id, other_source)
        if other_snapshot is None:
            return None

        # Build a snapshot dict for the current update (for freshness check)
        current_snapshot = {
            "captured_at": price_update.captured_at.strftime("%Y-%m-%d %H:%M:%S"),
        }

        # Assign poly/kambi snapshots
        if price_update.source == "polymarket":
            poly_snapshot = current_snapshot
            kambi_snapshot = other_snapshot
            poly_yes = price_update.mid_price
            kambi_implied_yes = other_snapshot["implied_probability"]
        else:
            poly_snapshot = other_snapshot
            kambi_snapshot = current_snapshot
            poly_yes = other_snapshot["mid_price"]
            kambi_implied_yes = price_update.implied_probability

        # Freshness check — 30s, matching is_actionable's gate. The default
        # 120s would let a 100s-old Kambi line produce phantom edges on
        # fast-moving games.
        if not is_fresh(poly_snapshot, 30.0) or not is_fresh(kambi_snapshot, 30.0):
            return None

        kambi_implied_no = 1.0 - kambi_implied_yes
        poly_no = 1.0 - poly_yes

        # Compute edge
        edge = compute_edge(poly_yes, kambi_implied_yes)
        if abs(edge) < self.edge_threshold:
            return None

        # Determine signal type — arb first, then divergence
        arb_profit = check_arb(poly_yes, kambi_implied_no)
        if arb_profit is not None:
            signal_type = "arb_opportunity"
        else:
            signal_type = "price_divergence"

        severity = compute_severity(edge)

        # Actionability: check suspension from the current update if kambi
        kambi_suspended = (
            price_update.is_suspended if price_update.source == "kambi" else False
        )
        actionable = is_actionable(
            poly_snapshot, kambi_snapshot, kambi_suspended
        )

        signal = Signal(
            token_id=token_id,
            signal_type=signal_type,
            severity=severity,
            poly_yes_price=poly_yes,
            poly_no_price=poly_no,
            kambi_implied_prob=kambi_implied_yes,
            edge_pct=edge,
            is_actionable=actionable,
            details={"arb_profit": arb_profit} if arb_profit is not None else {},
        )

        # Persist to DB. Divergence/arb diagnostics are never graded by
        # reconciliation — outcome 'n/a' keeps them out of the pending set.
        await self.store.insert_signal(
            token_id=token_id,
            signal_type=signal.signal_type,
            severity=signal.severity,
            poly_yes_price=signal.poly_yes_price,
            poly_no_price=signal.poly_no_price,
            kambi_implied_prob=signal.kambi_implied_prob,
            edge_pct=signal.edge_pct,
            is_actionable=1 if signal.is_actionable else 0,
            details_json=json.dumps(signal.details) if signal.details else None,
            outcome="n/a",
        )

        return signal

    async def check_stale_line(
        self,
        market_id: int,
        current_game_state: dict,
    ) -> list[Signal]:
        """Emit stale_line signals when score changed but Kambi hasn't updated."""
        previous = await self.store.get_latest_game_state(market_id)
        if previous is None:
            return []

        # Check if score actually changed
        prev_total = (previous.get("home_score") or 0) + (
            previous.get("away_score") or 0
        )
        curr_total = (current_game_state.get("home_score") or 0) + (
            current_game_state.get("away_score") or 0
        )
        if curr_total == prev_total:
            return []

        # Check all tokens in this market for stale Kambi prices
        tokens = await self.store.get_tokens_for_market(market_id)
        signals: list[Signal] = []

        for token in tokens:
            kambi_snap = await self.store.get_latest_price(token["id"], "kambi")
            if kambi_snap is None or not is_fresh(kambi_snap):
                # No recent Kambi price → stale line
                poly_snap = await self.store.get_latest_price(
                    token["id"], "polymarket"
                )
                poly_yes = poly_snap["mid_price"] if poly_snap else 0.0
                kambi_prob = kambi_snap["implied_probability"] if kambi_snap else 0.0

                signal = Signal(
                    token_id=token["id"],
                    signal_type="stale_line",
                    severity="warning",
                    poly_yes_price=poly_yes,
                    poly_no_price=1.0 - poly_yes,
                    kambi_implied_prob=kambi_prob,
                    edge_pct=0.0,
                    is_actionable=False,
                    details={
                        "prev_score": prev_total,
                        "curr_score": curr_total,
                    },
                )

                await self.store.insert_signal(
                    token_id=token["id"],
                    signal_type="stale_line",
                    severity="warning",
                    poly_yes_price=signal.poly_yes_price,
                    poly_no_price=signal.poly_no_price,
                    kambi_implied_prob=signal.kambi_implied_prob,
                    edge_pct=0.0,
                    is_actionable=0,
                    details_json=json.dumps(signal.details),
                    outcome="n/a",
                )

                signals.append(signal)

        return signals


# ---------------------------------------------------------------------------
# Game-progress helpers (pure functions, no DB)
# ---------------------------------------------------------------------------

_TOTAL_MINUTES: dict[str, float] = {"nba": 48.0, "ncaab": 40.0}

# Periods that belong to the first half (for H1 totals evaluation)
_FIRST_HALF_PERIODS = {"Q1", "Q2", "H1", "1st Quarter", "2nd Quarter", "1st half"}


def compute_elapsed_minutes(
    period: str,
    clock_minutes: float,
    clock_seconds: float,
    league: str = "nba",
) -> float:
    """Return total elapsed game minutes.

    Kambi sends ``clock_minutes`` as cumulative elapsed game time (not a
    countdown), so the calculation is simply minutes + seconds/60.  The
    ``period`` and ``league`` parameters are retained in the signature
    because callers use ``period`` for first-half checks, but they are
    not needed for the elapsed-time computation itself.
    """
    return clock_minutes + clock_seconds / 60.0


def compute_game_progress(
    period: str,
    clock_minutes: float,
    clock_seconds: float,
    league: str = "nba",
) -> float:
    """Return fraction of regulation time elapsed (can exceed 1.0 in OT)."""
    total = _TOTAL_MINUTES.get(league, 48.0)
    elapsed = compute_elapsed_minutes(period, clock_minutes, clock_seconds, league)
    return elapsed / total


def compute_half_progress(
    period: str,
    clock_minutes: float,
    clock_seconds: float,
    league: str = "nba",
) -> float:
    """Return fraction of first-half time elapsed (for total_h1 tokens)."""
    half_minutes = _TOTAL_MINUTES.get(league, 48.0) / 2.0
    elapsed = compute_elapsed_minutes(period, clock_minutes, clock_seconds, league)
    return min(elapsed / half_minutes, 1.0)


def compute_score_progress(combined_score: float, totals_line: float) -> float:
    """Return combined_score / totals_line. Returns 0.0 if line is zero."""
    if totals_line <= 0:
        return 0.0
    return combined_score / totals_line


def check_trend_condition(
    score_pct: float,
    game_remaining_pct: float,
    variant: TrendVariant,
) -> bool:
    """True when scoring pace suggests the over/under will hit.

    Over: score_pct >= threshold AND game_remaining >= threshold
    Under: score_pct <= threshold AND game_remaining <= threshold
    """
    if variant.side == "under":
        return (
            score_pct <= variant.min_score_pct
            and game_remaining_pct <= variant.min_game_remaining_pct
        )
    return (
        score_pct >= variant.min_score_pct
        and game_remaining_pct >= variant.min_game_remaining_pct
    )


# ---------------------------------------------------------------------------
# TrendSignalEngine — fires trend-based signals on totals pace
# ---------------------------------------------------------------------------


class TrendSignalEngine:
    """Detect when scoring pace suggests the over will hit while there's still
    enough game remaining to get a favorable Polymarket price.

    Multiple ``TrendVariant`` rules run simultaneously for backtesting.
    """

    def __init__(
        self,
        store: StateStore,
        variants: list[TrendVariant],
        gap_base: float = 0.0,
        gap_factor: float = 0.0,
    ) -> None:
        self.store = store
        self.variants = [v for v in variants if v.enabled]
        self.gap_base = gap_base
        self.gap_factor = gap_factor

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
        league: str = "nba",
    ) -> list[Signal]:
        """Evaluate all totals tokens × all variants for trend signals."""
        combined_score = (game_state.get("home_score") or 0) + (
            game_state.get("away_score") or 0
        )
        period = game_state.get("period", "")
        clock_min = game_state.get("clock_minutes") or 0
        clock_sec = game_state.get("clock_seconds") or 0

        tokens = await store.get_tokens_for_market(market_id)
        signals: list[Signal] = []

        for token in tokens:
            market_type = token.get("sports_market_type", "")
            if market_type not in ("total", "total_h1"):
                continue

            line = token.get("line")
            if line is None or line <= 0:
                continue

            # H1 tokens: only evaluate during first-half periods
            if market_type == "total_h1" and period not in _FIRST_HALF_PERIODS:
                continue

            score_pct = compute_score_progress(combined_score, line)

            # Compute game remaining based on market type
            if market_type == "total_h1":
                progress = compute_half_progress(period, clock_min, clock_sec, league)
            else:
                progress = compute_game_progress(period, clock_min, clock_sec, league)
            game_remaining_pct = max(0.0, 1.0 - progress)

            # Fetch latest Polymarket YES price
            poly_snap = await store.get_latest_price(token["id"], "polymarket")
            poly_yes = poly_snap["mid_price"] if poly_snap and poly_snap.get("mid_price") else 0.0

            for variant in self.variants:
                if not check_trend_condition(score_pct, game_remaining_pct, variant):
                    continue

                # Gap-weighting filter (over-only)
                if variant.side == "over" and self.gap_factor > 0:
                    gap = line - combined_score
                    adjusted_min = variant.min_score_pct + self.gap_base + self.gap_factor * gap
                    if score_pct < adjusted_min:
                        continue

                signal_type = f"trend_{variant.side}_{variant.name}"

                # Dedup: one signal per token per variant
                if await store.has_trend_signal(token["id"], signal_type):
                    continue

                home_score = game_state.get("home_score") or 0
                away_score = game_state.get("away_score") or 0

                # Per-league live gating: signals fire in every league for
                # data gathering, but real orders only in live_leagues
                # (e.g. unders are NCAAB-only — NBA unders are -EV live).
                live_ok = variant.is_live and (
                    not variant.live_leagues or league in variant.live_leagues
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
                        "variant": variant.name,
                        "side": variant.side,
                        "line": line,
                        "combined_score": combined_score,
                        "home_score": home_score,
                        "away_score": away_score,
                        "period": period,
                        "market_type": market_type,
                        "score_pct": round(score_pct, 4),
                        "game_progress": round(progress, 4),
                        "game_remaining_pct": round(game_remaining_pct, 4),
                        "poly_yes_at_signal": poly_yes,
                        "is_live": live_ok,
                        "order_size_usd": variant.order_size_usd,
                        "limit_price": variant.limit_price,
                        "stop_loss_price": variant.stop_loss_price,
                        "est_win_prob": variant.est_win_prob,
                        "est_games": variant.est_games,
                        "league": league,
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
                    "TREND SIGNAL | %s | %s | %s %.1f | Score: %d-%d = %d (%.0f%%) | "
                    "Game remaining: %.0f%% | Poly YES: $%.2f",
                    variant.name,
                    market_type.upper(),
                    direction,
                    line,
                    home_score,
                    away_score,
                    combined_score,
                    score_pct * 100,
                    game_remaining_pct * 100,
                    poly_yes,
                )

                signals.append(signal)

        return signals


# ---------------------------------------------------------------------------
# ClinchSignalEngine — totals line mathematically clinched
# ---------------------------------------------------------------------------


class ClinchSignalEngine:
    """Fire the instant a totals line is mathematically clinched.

    With .5 lines, combined score strictly past the line means the over has
    ALREADY WON — only resolution/feed risk remains. Live data: 1,178
    resolved clinch-grade signals at 100% win rate, average ask 0.84-0.93,
    i.e. a guaranteed 7-16% return for whoever fills first. The bottleneck
    is execution speed, which the EV-checked FAK taker path handles; this
    engine just needs to fire immediately, at any game-remaining level.

    est_win_prob is 0.997, not 1.0 — Kambi feeds occasionally misreport.
    """

    def __init__(self, store: StateStore, est_win_prob: float = 0.997) -> None:
        self.store = store
        self.est_win_prob = est_win_prob

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
        league: str = "nba",
    ) -> list[Signal]:
        home_score = game_state.get("home_score") or 0
        away_score = game_state.get("away_score") or 0
        combined = home_score + away_score
        if combined <= 0:
            return []
        period = game_state.get("period", "")

        tokens = await store.get_tokens_for_market(market_id)
        signals: list[Signal] = []

        for token in tokens:
            market_type = token.get("sports_market_type", "")
            if market_type not in ("total", "total_h1"):
                continue
            line = token.get("line")
            if line is None or line <= 0:
                continue
            # H1 clinches must use the first-half score; outside H1 the
            # running total no longer reflects the H1 outcome.
            if market_type == "total_h1" and period not in _FIRST_HALF_PERIODS:
                continue
            if combined <= line:
                continue

            signal_type = "clinch_over"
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
                    "variant": "clinch_over",
                    "side": "over",
                    "line": line,
                    "combined_score": combined,
                    "home_score": home_score,
                    "away_score": away_score,
                    "period": period,
                    "market_type": market_type,
                    "poly_yes_at_signal": poly_yes,
                    "is_live": True,
                    # Sized to the book by the EV taker path, bounded by
                    # max_order_size_usd and the per-game cap.
                    "order_size_usd": 25.0,
                    "limit_price": 0.0,
                    "stop_loss_price": 0.0,
                    "est_win_prob": self.est_win_prob,
                    "est_games": 10_000,
                    "league": league,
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
                variant="clinch_over",
                outcome="pending",
            )

            logger.warning(
                "CLINCH | %s | Over %.1f CLINCHED | Score: %d-%d = %d | "
                "Poly YES: $%.2f",
                market_type.upper(), line, home_score, away_score,
                combined, poly_yes,
            )
            signals.append(signal)

        return signals


# ---------------------------------------------------------------------------
# MoneylineSignalEngine — fires signals on lead-based moneyline conditions
# ---------------------------------------------------------------------------


class MoneylineSignalEngine:
    """Detect when a team's in-game lead exceeds a threshold with enough
    game time remaining, indicating high probability of winning.

    Multiple ``MoneylineVariant`` rules run simultaneously for data gathering.
    """

    def __init__(
        self,
        store: StateStore,
        variants: list[MoneylineVariant],
    ) -> None:
        self.store = store
        self.variants = [v for v in variants if v.enabled]

    async def evaluate_game_state(
        self,
        market_id: int,
        game_state: dict,
        store: StateStore,
        league: str = "nba",
    ) -> list[Signal]:
        """Evaluate all moneyline tokens × all variants for lead-based signals."""
        home_score = game_state.get("home_score") or 0
        away_score = game_state.get("away_score") or 0
        lead = abs(home_score - away_score)

        # Skip tied games — no leader to bet on
        if lead == 0:
            return []

        leading_team = "home" if home_score > away_score else "away"

        period = game_state.get("period", "")
        clock_min = game_state.get("clock_minutes") or 0
        clock_sec = game_state.get("clock_seconds") or 0

        progress = compute_game_progress(period, clock_min, clock_sec, league)
        game_remaining_pct = max(0.0, 1.0 - progress)

        tokens = await store.get_tokens_for_market(market_id)
        signals: list[Signal] = []

        for token in tokens:
            market_type = token.get("sports_market_type", "")
            if market_type != "moneyline":
                continue

            # Fetch latest Polymarket YES and NO prices
            poly_snap = await store.get_latest_price(token["id"], "polymarket")
            poly_yes = (
                poly_snap["mid_price"]
                if poly_snap and poly_snap.get("mid_price")
                else 0.0
            )
            poly_no_snap = await store.get_latest_price(token["id"], "polymarket_no")
            poly_no = (
                poly_no_snap["mid_price"]
                if poly_no_snap and poly_no_snap.get("mid_price")
                else (1.0 - poly_yes if poly_yes > 0 else 0.0)
            )

            for variant in self.variants:
                if lead < variant.min_lead_points:
                    continue
                if game_remaining_pct < variant.min_remaining_pct:
                    continue

                signal_type = f"moneyline_{variant.name}"

                # Dedup: one signal per token per variant per game
                if await store.has_trend_signal(token["id"], signal_type):
                    continue

                yes_canonical = token.get("outcome_yes_canonical")

                # Determine cost to bet on leader via this token
                market = await store.get_market(market_id)
                home_canonical = (market or {}).get("home_team_canonical")
                away_canonical = (market or {}).get("away_team_canonical")
                leading_canonical = (
                    home_canonical if leading_team == "home" else away_canonical
                )
                if yes_canonical and leading_canonical == yes_canonical:
                    leader_price = poly_yes   # leader IS the YES side
                else:
                    leader_price = poly_no    # leader is the NO side

                live_ok = variant.is_live and (
                    not variant.live_leagues or league in variant.live_leagues
                )

                signal = Signal(
                    token_id=token["id"],
                    signal_type=signal_type,
                    severity="warning",
                    poly_yes_price=poly_yes,
                    poly_no_price=poly_no,
                    kambi_implied_prob=0.0,
                    edge_pct=0.0,
                    is_actionable=True,
                    details={
                        "variant": variant.name,
                        "leading_team": leading_team,
                        "lead": lead,
                        "home_score": home_score,
                        "away_score": away_score,
                        "period": period,
                        "game_remaining_pct": round(game_remaining_pct, 4),
                        "game_progress": round(progress, 4),
                        "poly_yes_at_signal": poly_yes,
                        "poly_no_at_signal": poly_no,
                        "leader_price": leader_price,
                        "outcome_yes_canonical": yes_canonical,
                        "is_live": live_ok,
                        "order_size_usd": variant.order_size_usd,
                        "limit_price": variant.limit_price,
                        "stop_loss_price": variant.stop_loss_price,
                        "est_win_prob": variant.est_win_prob,
                        "est_games": variant.est_games,
                        "league": league,
                    },
                )

                await store.insert_signal(
                    token_id=token["id"],
                    signal_type=signal_type,
                    severity="warning",
                    poly_yes_price=poly_yes,
                    poly_no_price=poly_no,
                    kambi_implied_prob=0.0,
                    edge_pct=0.0,
                    is_actionable=1,
                    details_json=json.dumps(signal.details),
                    variant=variant.name,
                    outcome="pending",
                )

                logger.warning(
                    "MONEYLINE SIGNAL | %s | %s leads by %d | Score: %d-%d | "
                    "Game remaining: %.0f%% | Poly YES: $%.2f NO: $%.2f | "
                    "Leader cost: $%.2f",
                    variant.name,
                    leading_team.upper(),
                    lead,
                    home_score,
                    away_score,
                    game_remaining_pct * 100,
                    poly_yes,
                    poly_no,
                    leader_price,
                )

                signals.append(signal)

        return signals
