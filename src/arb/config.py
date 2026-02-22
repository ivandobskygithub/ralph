from __future__ import annotations

import os
from dataclasses import dataclass, field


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
    stale_threshold_sec: float = 30.0

    # Execution
    dry_run: bool = True
    max_order_size_usd: float = 100.0
    order_type: str = "GTC"

    # Database
    db_path: str = "arbitrage.db"

    # Leagues
    enabled_leagues: list[str] = field(default_factory=lambda: ["nba", "ncaab"])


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
        "ARB_DRY_RUN": ("dry_run", lambda v: v.lower() in ("1", "true", "yes")),
        "ARB_MAX_ORDER_SIZE_USD": ("max_order_size_usd", float),
        "ARB_ORDER_TYPE": ("order_type", str),
        "ARB_DB_PATH": ("db_path", str),
        "ARB_ENABLED_LEAGUES": ("enabled_leagues", lambda v: [s.strip() for s in v.split(",")]),
    }

    for env_var, (field_name, converter) in env_map.items():
        value = os.environ.get(env_var)
        if value is not None:
            overrides[field_name] = converter(value)

    return SystemConfig(**overrides)
