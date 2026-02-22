"""SignalEngine — arbitrage detection and signal generation."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

from arb.store import StateStore, is_fresh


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

        # Freshness check — return None if either side is stale
        if not is_fresh(poly_snapshot) or not is_fresh(kambi_snapshot):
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

        # Persist to DB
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
                )

                signals.append(signal)

        return signals
