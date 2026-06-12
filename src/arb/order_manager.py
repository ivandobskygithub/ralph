"""OrderManager — py-clob-client order creation with dry-run mode."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from functools import partial

import httpx
import py_clob_client.http_helpers.helpers as _clob_http
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import (
    AssetType, BalanceAllowanceParams, OrderArgs, OrderType,
)
from py_clob_client.exceptions import PolyApiException
from py_clob_client.order_builder.constants import BUY, SELL

from arb.config import SystemConfig
from arb.store import StateStore

logger = logging.getLogger(__name__)

# Patch py-clob-client's shared HTTP client to use HTTP/1.1 instead of HTTP/2.
# HTTP/2 multiplexing causes WinError 10035 (non-blocking socket conflicts)
# when multiple threads access the same connection via run_in_executor.
_clob_http._http_client = httpx.Client(http2=False)

# How often to clear the py-clob-client tick size cache (seconds)
TICK_CACHE_TTL = 900  # 15 minutes

# Consecutive live-order failures before live trading is halted (watchdog).
# Protects against systemic failure modes (bad auth, dead endpoint) where
# every order fails but the process keeps running and "trading".
MAX_CONSECUTIVE_LIVE_FAILURES = 5

# ---------------------------------------------------------------------------
# Order type mapping
# ---------------------------------------------------------------------------

ORDER_TYPE_MAP: dict[str, OrderType] = {
    "GTC": OrderType.GTC,
    "GTD": OrderType.GTD,
    "FOK": OrderType.FOK,
    "FAK": OrderType.FAK,
}

SIDE_MAP: dict[str, str] = {
    "BUY": BUY,
    "SELL": SELL,
}


# ---------------------------------------------------------------------------
# Client initialization helper
# ---------------------------------------------------------------------------


def build_clob_client(config: SystemConfig, *, force_auth: bool = False) -> ClobClient:
    """Build a ClobClient at the appropriate authentication level.

    force_auth=True means live variants are configured and a Level 2
    (trading) client is REQUIRED — missing credentials or an auth failure
    raises instead of silently returning a read-only client. (A read-only
    client fails every live order with "A private key is needed", which
    once burned days of signals while the system looked healthy.)

    Without force_auth, dry_run or a missing key yields a Level 0 client.
    """
    if "POLY_PRIVATE_KEY" not in os.environ:
        if force_auth:
            raise RuntimeError(
                "Live variants are configured but POLY_PRIVATE_KEY is not set. "
                "Refusing to start: every live order would fail. Set the key "
                "or disable live variants / set ARB_DRY_RUN=true."
            )
        return ClobClient(config.polymarket_clob_url)

    if config.dry_run and not force_auth:
        return ClobClient(config.polymarket_clob_url)

    if "POLY_PROXY_ADDRESS" not in os.environ:
        raise RuntimeError(
            "POLY_PRIVATE_KEY is set but POLY_PROXY_ADDRESS is not — both are "
            "required for an authenticated client."
        )

    client = ClobClient(
        host=config.polymarket_clob_url,
        key=os.environ["POLY_PRIVATE_KEY"],
        chain_id=137,
        signature_type=int(os.environ.get("POLY_SIG_TYPE", "1")),
        funder=os.environ["POLY_PROXY_ADDRESS"],
    )
    try:
        client.set_api_creds(client.create_or_derive_api_creds())
    except PolyApiException as exc:
        if force_auth:
            raise RuntimeError(
                f"Polymarket L2 auth failed but live variants are configured: {exc}. "
                "Refusing to start in fail-every-order mode."
            ) from exc
        logger.warning(
            "Polymarket auth failed — falling back to read-only client "
            "(dry_run=True, live variants will be paper-traded)"
        )
        return ClobClient(config.polymarket_clob_url)
    return client


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class OrderRequest:
    """Describes an order to be placed on Polymarket."""

    signal_id: int
    token_id: int  # StateStore token row ID
    clob_token_id: str  # 76-digit Polymarket token ID
    side: str  # 'BUY' or 'SELL'
    price: float  # 0.00–1.00
    size: float  # number of shares (conditional tokens)
    order_type: str = "GTD"  # 'GTC'|'GTD'|'FOK'|'FAK' — default GTD for auto-expiry
    is_live: bool = False  # True = submit to CLOB, False = dry-run
    expiration: int = 0  # Unix timestamp — 0 = use default TTL


# ---------------------------------------------------------------------------
# OrderManager
# ---------------------------------------------------------------------------


class OrderManager:
    """Wraps py-clob-client to create and optionally submit orders."""

    def __init__(self, client: ClobClient, store: StateStore, *, dry_run: bool = True) -> None:
        self.client = client
        self.store = store
        self.dry_run = dry_run
        self._tick_cache_cleared_at = time.monotonic()
        self._consecutive_live_failures = 0
        self.live_trading_halted = False

    def _record_live_failure(self, exc: Exception) -> None:
        self._consecutive_live_failures += 1
        if (
            self._consecutive_live_failures >= MAX_CONSECUTIVE_LIVE_FAILURES
            and not self.live_trading_halted
        ):
            self.live_trading_halted = True
            logger.critical(
                "LIVE TRADING HALTED: %d consecutive live order failures "
                "(last: %s). All further live orders will be logged as "
                "'halted' until restart. Investigate auth/balance/endpoint.",
                self._consecutive_live_failures, str(exc)[:200],
            )

    def _record_live_success(self) -> None:
        self._consecutive_live_failures = 0

    async def execute(self, req: OrderRequest) -> dict:
        """Create (and optionally submit) an order for the given request."""
        # --- validation ---
        if req.price < 0.01 or req.price > 0.999:
            raise ValueError(f"price must be in [0.01, 0.999], got {req.price}")
        if req.size <= 0:
            raise ValueError(f"size must be > 0, got {req.size}")

        side = SIDE_MAP.get(req.side)
        if side is None:
            raise ValueError(f"side must be 'BUY' or 'SELL', got {req.side!r}")

        order_type_enum = ORDER_TYPE_MAP.get(req.order_type)
        if order_type_enum is None:
            raise ValueError(f"unknown order_type {req.order_type!r}")

        # --- hard global gate: ARB_DRY_RUN downgrades EVERY order ---
        # Callers gate on config.dry_run before setting is_live, but exits,
        # ladders, take-profit sells, and box hedges build requests from
        # position state (is_dry_run=0 rows from a past live trial) — without
        # this, a dry-run session restarted over live state submits real
        # orders. The gate must hold here, not just at call sites.
        if self.dry_run and req.is_live:
            logger.warning(
                "dry-run gate: downgrading live %s %s order (token %s) to dry-run",
                req.side, req.order_type, str(req.clob_token_id)[:20],
            )
            req.is_live = False

        # --- dry-run mode: skip CLOB client entirely (no private key needed) ---
        if not req.is_live:
            order_id = await self.store.insert_order(
                token_id=req.token_id,
                signal_id=req.signal_id,
                platform="polymarket",
                side=req.side,
                order_type=req.order_type,
                clob_token_id=req.clob_token_id,
                price=req.price,
                size=req.size,
                status="dry_run",
                is_dry_run=1,
            )
            return {"status": "dry_run_logged", "order_id": order_id}

        # --- watchdog: live trading halted after repeated failures ---
        if self.live_trading_halted:
            order_id = await self.store.insert_order(
                token_id=req.token_id,
                signal_id=req.signal_id,
                platform="polymarket",
                side=req.side,
                order_type=req.order_type,
                clob_token_id=req.clob_token_id,
                price=req.price,
                size=req.size,
                status="halted",
                is_dry_run=1,
                error_msg="live trading halted by failure watchdog",
            )
            return {"status": "live_halted", "order_id": order_id}

        # --- live mode: sign and submit via CLOB client ---
        # GTD orders get auto-expiration (5 min default for buys).
        # GTC orders (resting sells, spike protection) have no expiry.
        expiration = req.expiration
        if req.order_type == "GTD" and expiration <= 0:
            expiration = int(time.time()) + 300  # 5 minutes
        elif req.order_type == "GTC":
            expiration = 0  # no expiry

        order_args = OrderArgs(
            token_id=req.clob_token_id,
            price=req.price,
            size=req.size,
            side=side,
            expiration=expiration,
        )

        loop = asyncio.get_running_loop()

        try:
            signed_order = await loop.run_in_executor(
                None, partial(self.client.create_order, order_args)
            )
        except Exception as exc:
            # Persist failed order
            await self.store.insert_order(
                token_id=req.token_id,
                signal_id=req.signal_id,
                platform="polymarket",
                side=req.side,
                order_type=req.order_type,
                clob_token_id=req.clob_token_id,
                price=req.price,
                size=req.size,
                status="failed",
                is_dry_run=0,
                error_msg=str(exc),
            )
            self._record_live_failure(exc)
            raise

        signed_order_dict = signed_order.dict() if hasattr(signed_order, "dict") else str(signed_order)
        signed_order_json = json.dumps(signed_order_dict)

        # --- live mode ---
        try:
            resp = await loop.run_in_executor(
                None, partial(self.client.post_order, signed_order, order_type_enum)
            )
        except Exception as exc:
            await self.store.insert_order(
                token_id=req.token_id,
                signal_id=req.signal_id,
                platform="polymarket",
                side=req.side,
                order_type=req.order_type,
                clob_token_id=req.clob_token_id,
                price=req.price,
                size=req.size,
                status="failed",
                is_dry_run=0,
                signed_order_json=signed_order_json,
                error_msg=str(exc),
            )
            self._record_live_failure(exc)
            raise

        poly_order_id = resp.get("orderID", "") if isinstance(resp, dict) else str(resp)
        order_id = await self.store.insert_order(
            token_id=req.token_id,
            signal_id=req.signal_id,
            platform="polymarket",
            side=req.side,
            order_type=req.order_type,
            clob_token_id=req.clob_token_id,
            price=req.price,
            size=req.size,
            status="live",
            is_dry_run=0,
            signed_order_json=signed_order_json,
            poly_order_id=poly_order_id,
        )
        self._record_live_success()
        return {"status": "submitted", "poly_order_id": poly_order_id, "order_id": order_id}

    async def check_balance(self, clob_token_id: str) -> float:
        """Check how many shares we actually hold for a token."""
        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(
                None,
                self.client.get_balance_allowance,
                BalanceAllowanceParams(
                    asset_type=AssetType.CONDITIONAL,
                    token_id=clob_token_id,
                ),
            )
            return float(result.get("balance", "0"))
        except Exception:
            return -1  # unknown — proceed with sell attempt

    async def create_sell_order(
        self, token_id: int, clob_token_id: str, price: float, size: float,
        signal_id: int | None = None,
    ) -> dict:
        """Create and submit a SELL order. Checks balance first."""
        # Check actual balance before attempting sell
        balance = await self.check_balance(clob_token_id)
        if balance == 0:
            raise ValueError(
                f"No shares to sell — balance is 0 for token {clob_token_id[:20]}..."
            )
        # Sell whatever we actually hold (might be less than requested)
        if 0 < balance < size:
            logger.info(
                "Adjusting sell size from %.1f to %.1f (actual balance)",
                size, balance,
            )
            size = balance

        # Snap price to the market's tick grid — a sell at 0.999 is rejected
        # outright when the tick size is 0.01 (max valid is 0.99).
        # Round to NEAREST tick: a float floor (int(price/tick)) drops a full
        # tick for on-grid prices like 0.58 (0.58/0.01 = 57.999...).
        tick = await self.get_tick_size(clob_token_id)
        if tick > 0:
            max_price = round(1.0 - tick, 4)
            snapped = round(round(price / tick) * tick, 4)
            price = round(min(max(snapped, tick), max_price), 4)

        req = OrderRequest(
            signal_id=signal_id,
            token_id=token_id,
            clob_token_id=clob_token_id,
            side="SELL",
            price=price,
            size=size,
            order_type="GTC",
            is_live=True,
        )
        return await self.execute(req)

    async def cancel_order(self, poly_order_id: str) -> bool:
        """Cancel a resting order. Returns False if cancellation failed
        (order may have already filled or expired)."""
        if poly_order_id == "dry_run":
            # Sentinel stored for dry-run-downgraded sells — nothing rests
            # on the exchange; treat as trivially cancelled.
            return True
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(None, self.client.cancel, poly_order_id)
            return True
        except Exception as exc:
            logger.debug(
                "Cancel failed for %s: %s", poly_order_id[:20], str(exc)[:80]
            )
            return False

    def _maybe_clear_tick_cache(self) -> None:
        """Clear py-clob-client's internal tick size cache periodically.

        The library caches tick sizes indefinitely per ClobClient instance.
        Since tick sizes can change on Polymarket, we clear the cache every
        TICK_CACHE_TTL seconds to force a fresh API lookup.
        """
        now = time.monotonic()
        if now - self._tick_cache_cleared_at >= TICK_CACHE_TTL:
            # Access the private cache dict and clear it
            # (py-clob-client stores this as self.__tick_sizes internally,
            #  which is name-mangled to _ClobClient__tick_sizes)
            cache = getattr(self.client, "_ClobClient__tick_sizes", None)
            if cache is not None:
                cache.clear()
                logger.debug("Cleared tick size cache (%d entries expired)", len(cache))
            self._tick_cache_cleared_at = now

    async def get_tick_size(self, token_id: str) -> float:
        """Get the tick size for a market token (always fresh, no cache)."""
        # Clear py-clob-client's internal cache every time to ensure fresh data
        # Tick size can change (e.g., 0.01 -> 0.001 when price approaches 0/1)
        cache = getattr(self.client, "_ClobClient__tick_sizes", None)
        if cache is not None:
            cache.pop(token_id, None)
        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(
                None, partial(self.client.get_tick_size, token_id)
            )
            return float(result)
        except Exception:
            return 0.01  # default tick size
