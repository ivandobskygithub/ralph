from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass
class TrendVariant:
    """Configuration for a single trend-based totals strategy variant."""

    name: str                      # e.g. "score75_remaining35"
    min_score_pct: float           # minimum combined_score / line ratio
    min_game_remaining_pct: float  # minimum game time remaining ratio
    enabled: bool = True
    side: str = "over"  # 'over' or 'under'
    is_live: bool = False          # True = place real orders
    order_size_usd: float = 0.0   # per-variant order size (0 = use global)
    limit_price: float = 0.0      # max buy price (0 = use market price)
    stop_loss_price: float = 0.0   # sell if price drops below this
    # Restrict LIVE orders to these leagues; signals still fire everywhere
    # for data gathering. None/empty = live in all leagues.
    live_leagues: tuple[str, ...] | None = None
    # Conservative win-probability estimate from per-GAME samples (not
    # per-signal — signals within a game are correlated). Drives Kelly
    # sizing and the EV-checked entry. 0 = unknown, use flat sizing.
    est_win_prob: float = 0.0
    est_games: int = 0             # per-game sample size behind the estimate


@dataclass
class MoneylineVariant:
    """Lead-based moneyline signal: team ahead by min_lead with min_remaining."""

    name: str                      # e.g. "ml_lead10_rem30"
    min_lead_points: int           # minimum point lead
    min_remaining_pct: float       # minimum game time remaining (0.0-1.0)
    enabled: bool = True
    is_live: bool = False          # True = place real orders
    order_size_usd: float = 0.0   # per-variant order size (0 = use global)
    limit_price: float = 0.0      # max buy price (0 = use market price)
    stop_loss_price: float = 0.0   # sell if price drops below this
    live_leagues: tuple[str, ...] | None = None
    est_win_prob: float = 0.0
    est_games: int = 0


@dataclass
class SystemConfig:
    # API endpoints
    polymarket_gamma_url: str = "https://gamma-api.polymarket.com"
    polymarket_clob_url: str = "https://clob.polymarket.com"
    polymarket_ws_url: str = "wss://ws-subscriptions-clob.polymarket.com/ws/"
    kambi_base_url: str = "https://eu-offering-api.kambicdn.com/offering/v2018"
    kambi_operator: str = "sevelevnl"

    # Polling intervals (seconds)
    polymarket_discovery_interval: float = 60.0
    polymarket_price_interval: float = 5.0
    kambi_poll_interval: float = 10.0

    # Signal thresholds
    edge_threshold_pct: float = 0.02
    trend_gap_base: float = 0.0    # base offset (disabled when both 0.0)
    trend_gap_factor: float = 0.0  # per-point multiplier
    stale_threshold_sec: float = 120.0

    # Execution
    dry_run: bool = True
    max_order_size_usd: float = 100.0
    order_type: str = "GTD"

    # Per-sport live kill switches. The hockey/football engines hard-code
    # is_live=True in their enrichment; these flags give the operator a
    # config lever to disable one sport's live trading without a global
    # dry-run (the lever that was missing when NBA unders turned out -EV).
    hockey_live: bool = True
    football_live: bool = True
    basketball_live: bool = True

    # Stake sizing (fractional Kelly on Wilson-bound win probabilities).
    # bankroll_usd = 0 disables Kelly sizing (flat per-variant sizes).
    bankroll_usd: float = 1000.0
    kelly_multiplier: float = 0.25

    # EV-checked taker entries: buy at the ask immediately when
    # ask <= conservative_win_prob - taker_margin, instead of resting a
    # limit above the market (which fills on adverse selection).
    taker_entries: bool = True
    taker_margin: float = 0.03

    # Complete-the-box: when a totals position is well ahead, buy the
    # OPPOSITE token cheap so cost(YES) + cost(NO) < $1 — profit locked
    # regardless of outcome, de-risking while liquidity is still present.
    box_completion: bool = True
    box_min_profit: float = 0.04   # min guaranteed profit per share to lock
    box_max_price: float = 0.30    # only buy the opposite side this cheap

    # Risk limits
    max_daily_exposure_usd: float = 2000.0
    max_game_exposure_usd: float = 50.0    # cap across ALL tokens of one game —
                                           # variants firing together on the same
                                           # game are perfectly correlated
    max_concurrent_live_orders: int = 60
    exit_price: float = 0.999       # sell-back price for winning positions

    # Database
    db_path: str = "arbitrage.db"
    # Days of price_snapshots/game_states history to keep (0 = keep all).
    # book_snapshots (order-book liquidity record) are never pruned.
    retention_days: float = 14.0

    # Leagues
    enabled_leagues: list[str] = field(default_factory=lambda: [
        "nba", "ncaab", "nhl",
        "premier_league", "la_liga", "bundesliga", "serie_a", "ligue_1",
        "mls", "liga_mx", "super_lig", "eredivisie", "primeira_liga",
        "superliga", "serie_a_brazil", "saudi_pro_league",
    ])

    # Trend-based totals strategy variants
    # Wide grid to gather data across score pace × game remaining thresholds.
    # Early signals (40-45% remaining) catch value before the market adjusts;
    # late signals (20-25% remaining) are higher confidence but worse price.
    trend_variants: list[TrendVariant] = field(default_factory=lambda: [
        # Very early pace triggers — low score %, lots of game left
        TrendVariant("score50_remaining80", 0.50, 0.80),
        TrendVariant("score50_remaining75", 0.50, 0.75),
        TrendVariant("score50_remaining70", 0.50, 0.70),
        TrendVariant("score55_remaining75", 0.55, 0.75),
        TrendVariant("score55_remaining70", 0.55, 0.70),
        TrendVariant("score55_remaining65", 0.55, 0.65),
        TrendVariant("score60_remaining70", 0.60, 0.70),
        TrendVariant("score60_remaining65", 0.60, 0.65),
        TrendVariant("score60_remaining60", 0.60, 0.60),
        TrendVariant("score60_remaining55", 0.60, 0.55),
        TrendVariant("score60_remaining50", 0.60, 0.50),
        # Aggressive early triggers — lower score pace, more game left
        TrendVariant("score65_remaining60", 0.65, 0.60),
        TrendVariant("score65_remaining55", 0.65, 0.55),
        TrendVariant("score65_remaining50", 0.65, 0.50),
        TrendVariant("score65_remaining45", 0.65, 0.45),
        TrendVariant("score65_remaining40", 0.65, 0.40),
        TrendVariant("score70_remaining55", 0.70, 0.55),
        TrendVariant("score70_remaining50", 0.70, 0.50),
        TrendVariant("score70_remaining45", 0.70, 0.45),
        TrendVariant("score70_remaining40", 0.70, 0.40),
        TrendVariant("score70_remaining35", 0.70, 0.35),
        # Mid-range — balanced confidence vs price
        TrendVariant("score75_remaining40", 0.75, 0.40),
        TrendVariant("score75_remaining35", 0.75, 0.35),
        TrendVariant("score75_remaining30", 0.75, 0.30),
        TrendVariant("score75_remaining25", 0.75, 0.25),
        TrendVariant("score80_remaining35", 0.80, 0.35),
        TrendVariant("score80_remaining30", 0.80, 0.30),
        TrendVariant("score80_remaining25", 0.80, 0.25),
        # Conservative — high confidence, less game left
        # score80_remaining20: 62.6% combined WR — data gathering only
        TrendVariant("score80_remaining20", 0.80, 0.20),
        TrendVariant("score85_remaining35", 0.85, 0.35),
        TrendVariant("score85_remaining30", 0.85, 0.30),
        TrendVariant("score85_remaining25", 0.85, 0.25),
        TrendVariant("score85_remaining20", 0.85, 0.20),
        # score85_remaining15: 65% combined WR — data gathering only
        TrendVariant("score85_remaining15", 0.85, 0.15),
        TrendVariant("score90_remaining30", 0.90, 0.30),
        TrendVariant("score90_remaining25", 0.90, 0.25),
        TrendVariant("score90_remaining20", 0.90, 0.20),
        # Overs: NBA-only edge. NBA 89.8% WR but NCAAB 48.2% — overs unreliable
        # in college ball. Keeping data gathering; enable per-league once supported.
        TrendVariant("score90_remaining15", 0.90, 0.15),
        TrendVariant("score90_remaining10", 0.90, 0.10),
        # Ultra-conservative — score near/at/above line with game remaining
        TrendVariant("score95_remaining25", 0.95, 0.25),
        TrendVariant("score95_remaining20", 0.95, 0.20),
        TrendVariant("score95_remaining15", 0.95, 0.15),
        # score95_remaining10: 95% NBA but 47.5% NCAAB — data gathering only
        TrendVariant("score95_remaining10", 0.95, 0.10),
        TrendVariant("score95_remaining05", 0.95, 0.05),
        TrendVariant("score100_remaining20", 1.00, 0.20),
        TrendVariant("score100_remaining15", 1.00, 0.15),
        TrendVariant("score100_remaining10", 1.00, 0.10),
        TrendVariant("score100_remaining05", 1.00, 0.05),
        TrendVariant("score105_remaining15", 1.05, 0.15),
        TrendVariant("score105_remaining10", 1.05, 0.10),
        TrendVariant("score105_remaining05", 1.05, 0.05),
        TrendVariant("score110_remaining10", 1.10, 0.10),
        TrendVariant("score110_remaining05", 1.10, 0.05),
        # Under: score_pct <= threshold AND game_remaining <= threshold
        # "Pace too slow to hit the line with little game left → buy the under"
        # Wide grid: score_pct 60-98% × remaining 5-30% for data gathering.
        # Unders work in BOTH NBA and NCAAB — safer than overs.
        # Low score pace, still some game left
        TrendVariant("under_score60_remaining30", 0.60, 0.30, side="under"),
        # under_score60_remaining25: 70% combined WR but avg NO=0.756 — negative EV at fills
        TrendVariant("under_score60_remaining25", 0.60, 0.25, side="under"),
        TrendVariant("under_score60_remaining20", 0.60, 0.20, side="under"),
        TrendVariant("under_score60_remaining15", 0.60, 0.15, side="under"),
        TrendVariant("under_score65_remaining25", 0.65, 0.25, side="under"),
        # under_score65_remaining20: 25% WR last night — data gathering only
        TrendVariant("under_score65_remaining20", 0.65, 0.20, side="under"),
        TrendVariant("under_score65_remaining15", 0.65, 0.15, side="under"),
        # LIVE under variants are NCAAB-ONLY: live data (n=17,303 NBA signals)
        # shows every NBA under variant is negative EV (-0.104/$1) — the NBA
        # market prices unders better than this signal does. NCAAB unders
        # carry +0.125/$1 (n=19,886). est_win_prob is the NCAAB signal-level
        # win rate; est_games approximates independent per-game samples
        # (signals within a game are correlated, ~5 lines/game).
        TrendVariant("under_score70_remaining25", 0.70, 0.25, side="under",
                     is_live=True, order_size_usd=10.0, limit_price=0.68, stop_loss_price=0.56,
                     live_leagues=("ncaab",), est_win_prob=0.78, est_games=80),
        TrendVariant("under_score70_remaining20", 0.70, 0.20, side="under"),
        TrendVariant("under_score70_remaining15", 0.70, 0.15, side="under"),
        TrendVariant("under_score70_remaining10", 0.70, 0.10, side="under"),
        TrendVariant("under_score75_remaining25", 0.75, 0.25, side="under"),
        # under_score75_remaining20: NCAAB-only live (see note above)
        TrendVariant("under_score75_remaining20", 0.75, 0.20, side="under",
                     is_live=True, order_size_usd=10.0, limit_price=0.68, stop_loss_price=0.56,
                     live_leagues=("ncaab",), est_win_prob=0.75, est_games=150),
        TrendVariant("under_score75_remaining15", 0.75, 0.15, side="under"),
        TrendVariant("under_score75_remaining10", 0.75, 0.10, side="under"),
        TrendVariant("under_score75_remaining05", 0.75, 0.05, side="under"),
        # Mid-range — behind pace with less game left
        TrendVariant("under_score80_remaining25", 0.80, 0.25, side="under"),
        TrendVariant("under_score80_remaining20", 0.80, 0.20, side="under"),
        # under_score80_remaining15: NCAAB 86.5% (602 signals)
        TrendVariant("under_score80_remaining15", 0.80, 0.15, side="under",
                     is_live=True, order_size_usd=10.0, limit_price=0.68, stop_loss_price=0.56,
                     live_leagues=("ncaab",), est_win_prob=0.86, est_games=120),
        # under_score80_remaining10: NCAAB 95.3% (235 signals)
        TrendVariant("under_score80_remaining10", 0.80, 0.10, side="under",
                     is_live=True, order_size_usd=10.0, limit_price=0.72, stop_loss_price=0.58,
                     live_leagues=("ncaab",), est_win_prob=0.95, est_games=45),
        # under_score80_remaining05: NCAAB 100% (70 signals) — capped estimate
        TrendVariant("under_score80_remaining05", 0.80, 0.05, side="under",
                     is_live=True, order_size_usd=10.0, limit_price=0.78, stop_loss_price=0.62,
                     live_leagues=("ncaab",), est_win_prob=0.97, est_games=14),
        TrendVariant("under_score85_remaining20", 0.85, 0.20, side="under"),
        # under_score85_remaining15: NCAAB 71.5% (1,065 signals)
        TrendVariant("under_score85_remaining15", 0.85, 0.15, side="under",
                     is_live=True, order_size_usd=10.0, limit_price=0.62, stop_loss_price=0.48,
                     live_leagues=("ncaab",), est_win_prob=0.71, est_games=210),
        TrendVariant("under_score85_remaining10", 0.85, 0.10, side="under",
                     is_live=True, order_size_usd=10.0, limit_price=0.72, stop_loss_price=0.58,
                     live_leagues=("ncaab",), est_win_prob=0.87, est_games=118),
        TrendVariant("under_score85_remaining05", 0.85, 0.05, side="under",
                     is_live=True, order_size_usd=10.0, limit_price=0.72, stop_loss_price=0.58,
                     live_leagues=("ncaab",), est_win_prob=0.94, est_games=47),
        # Conservative — close to line but running out of time
        TrendVariant("under_score90_remaining15", 0.90, 0.15, side="under"),
        TrendVariant("under_score90_remaining10", 0.90, 0.10, side="under"),
        # under_score90_remaining05: NCAAB 89.4% (632 signals)
        TrendVariant("under_score90_remaining05", 0.90, 0.05, side="under",
                     is_live=True, order_size_usd=10.0, limit_price=0.72, stop_loss_price=0.58,
                     live_leagues=("ncaab",), est_win_prob=0.89, est_games=126),
        TrendVariant("under_score92_remaining10", 0.92, 0.10, side="under"),
        # under_score92_remaining05: NCAAB 84.9% (834 signals)
        TrendVariant("under_score92_remaining05", 0.92, 0.05, side="under",
                     is_live=True, order_size_usd=10.0, limit_price=0.70, stop_loss_price=0.58,
                     live_leagues=("ncaab",), est_win_prob=0.85, est_games=167),
        TrendVariant("under_score95_remaining10", 0.95, 0.10, side="under"),
        TrendVariant("under_score95_remaining05", 0.95, 0.05, side="under"),
        # Ultra-tight — nearly at line but almost no time
        TrendVariant("under_score98_remaining05", 0.98, 0.05, side="under"),
        TrendVariant("under_score98_remaining03", 0.98, 0.03, side="under"),
    ])

    # Moneyline lead-based strategy variants
    # Wide grid: lead sizes × game remaining for data gathering.
    # Backtest WRs (NBA / NCAAB):
    #   lead25: 98.7% / 100%    lead20: 95.0% / 99.1%
    #   lead18: 93.2% / 98.5%   lead15: 88.3% / 96.6%
    #   lead12: 81.8% / 91.8%   lead10: 75.5% / 87.5%
    # Limit prices set below min(NBA WR, NCAAB WR) for positive edge.
    # est_win_prob = min(NBA, NCAAB) live-data win rate per lead tier
    # (ML signals fire once per token per variant per game, so resolved
    # counts approximate per-game samples).
    moneyline_variants: list[MoneylineVariant] = field(default_factory=lambda: [
        MoneylineVariant(
            f"ml_lead{lead}_rem{int(rem * 100)}", lead, rem,
            is_live=lead >= 12,
            order_size_usd=(10.0 if lead >= 12 else 0.0),
            limit_price=(
                0.92 if lead >= 25 else (
                    0.88 if lead >= 20 else (
                        0.85 if lead >= 18 else (
                            0.80 if lead >= 15 else (
                                0.72 if lead >= 12 else 0.0
                            )
                        )
                    )
                )
            ),
            stop_loss_price=(
                0.85 if lead >= 25 else (
                    0.80 if lead >= 20 else (
                        0.77 if lead >= 18 else (
                            0.74 if lead >= 15 else (
                                0.60 if lead >= 12 else 0.0
                            )
                        )
                    )
                )
            ),
            est_win_prob=(
                0.97 if lead >= 25 else (
                    0.95 if lead >= 20 else (
                        0.92 if lead >= 18 else (
                            0.88 if lead >= 15 else (
                                0.82 if lead >= 12 else 0.0
                            )
                        )
                    )
                )
            ),
            est_games=(
                40 if lead >= 25 else (
                    60 if lead >= 20 else (
                        80 if lead >= 18 else (
                            150 if lead >= 15 else (
                                200 if lead >= 12 else 0
                            )
                        )
                    )
                )
            ),
        )
        for lead in [5, 8, 10, 12, 15, 18, 20, 25]
        for rem in [0.50, 0.40, 0.30, 0.25, 0.20, 0.15, 0.10]
    ])


_BOOL_TRUE = ("1", "true", "yes", "on")
_BOOL_FALSE = ("0", "false", "no", "off")


def _parse_bool(value: str) -> bool:
    """Strict boolean parser — unrecognized values raise instead of silently
    becoming False. Critical for ARB_DRY_RUN: a typo'd value must never flip
    the system into live trading."""
    v = value.strip().lower()
    if v in _BOOL_TRUE:
        return True
    if v in _BOOL_FALSE:
        return False
    raise ValueError(
        f"not a boolean: {value!r} (use one of {_BOOL_TRUE + _BOOL_FALSE})"
    )


def get_config() -> SystemConfig:
    """Build a SystemConfig, applying overrides from ARB_* environment variables."""
    overrides: dict = {}

    env_map = {
        "ARB_POLYMARKET_GAMMA_URL": ("polymarket_gamma_url", str),
        "ARB_POLYMARKET_CLOB_URL": ("polymarket_clob_url", str),
        "ARB_POLYMARKET_WS_URL": ("polymarket_ws_url", str),
        "ARB_KAMBI_BASE_URL": ("kambi_base_url", str),
        "ARB_KAMBI_OPERATOR": ("kambi_operator", str),
        "ARB_POLYMARKET_DISCOVERY_INTERVAL": ("polymarket_discovery_interval", float),
        "ARB_POLYMARKET_PRICE_INTERVAL": ("polymarket_price_interval", float),
        "ARB_KAMBI_POLL_INTERVAL": ("kambi_poll_interval", float),
        "ARB_EDGE_THRESHOLD_PCT": ("edge_threshold_pct", float),
        "ARB_STALE_THRESHOLD_SEC": ("stale_threshold_sec", float),
        "ARB_DRY_RUN": ("dry_run", _parse_bool),
        "ARB_MAX_ORDER_SIZE_USD": ("max_order_size_usd", float),
        "ARB_ORDER_TYPE": ("order_type", str),
        "ARB_HOCKEY_LIVE": ("hockey_live", _parse_bool),
        "ARB_FOOTBALL_LIVE": ("football_live", _parse_bool),
        "ARB_BASKETBALL_LIVE": ("basketball_live", _parse_bool),
        "ARB_BANKROLL_USD": ("bankroll_usd", float),
        "ARB_KELLY_MULTIPLIER": ("kelly_multiplier", float),
        "ARB_TAKER_ENTRIES": ("taker_entries", _parse_bool),
        "ARB_TAKER_MARGIN": ("taker_margin", float),
        "ARB_BOX_COMPLETION": ("box_completion", _parse_bool),
        "ARB_BOX_MIN_PROFIT": ("box_min_profit", float),
        "ARB_BOX_MAX_PRICE": ("box_max_price", float),
        "ARB_DB_PATH": ("db_path", str),
        "ARB_RETENTION_DAYS": ("retention_days", float),
        "ARB_ENABLED_LEAGUES": ("enabled_leagues", lambda v: [s.strip() for s in v.split(",")]),
        "ARB_MAX_DAILY_EXPOSURE_USD": ("max_daily_exposure_usd", float),
        "ARB_MAX_GAME_EXPOSURE_USD": ("max_game_exposure_usd", float),
        "ARB_MAX_CONCURRENT_LIVE_ORDERS": ("max_concurrent_live_orders", int),
        "ARB_EXIT_PRICE": ("exit_price", float),
    }

    for env_var, (field_name, converter) in env_map.items():
        value = os.environ.get(env_var)
        if value is not None:
            try:
                overrides[field_name] = converter(value)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"invalid value for {env_var}: {exc}") from exc

    return SystemConfig(**overrides)
