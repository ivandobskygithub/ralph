"""OrderManager — py-clob-client order creation with dry-run mode."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from functools import partial

from py_clob_client.client import ClobClient
from py_clob_client.clob_types import OrderArgs, OrderType
from py_clob_client.order_builder.constants import BUY, SELL

from arb.config import SystemConfig
from arb.store import StateStore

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


def build_clob_client(config: SystemConfig) -> ClobClient:
    """Build a ClobClient at the appropriate authentication level.

    If config.dry_run is True OR env var POLY_PRIVATE_KEY is not set,
    return a Level 0 (read-only) client.  Otherwise return a Level 2
    client with derived API credentials.
    """
    if config.dry_run or "POLY_PRIVATE_KEY" not in os.environ:
        return ClobClient(config.polymarket_clob_url)

    client = ClobClient(
        host=config.polymarket_clob_url,
        key=os.environ["POLY_PRIVATE_KEY"],
        chain_id=137,
        signature_type=int(os.environ.get("POLY_SIG_TYPE", "1")),
        funder=os.environ["POLY_PROXY_ADDRESS"],
    )
    client.set_api_creds(client.create_or_derive_api_creds())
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
    size: float  # USDC amount
    order_type: str = "GTC"  # 'GTC'|'GTD'|'FOK'|'FAK'


# ---------------------------------------------------------------------------
# OrderManager
# ---------------------------------------------------------------------------


class OrderManager:
    """Wraps py-clob-client to create and optionally submit orders."""

    def __init__(self, client: ClobClient, store: StateStore, *, dry_run: bool = True) -> None:
        self.client = client
        self.store = store
        self.dry_run = dry_run

    async def execute(self, req: OrderRequest) -> dict:
        """Create (and optionally submit) an order for the given request."""
        # --- validation ---
        if req.price < 0.01 or req.price > 0.99:
            raise ValueError(f"price must be in [0.01, 0.99], got {req.price}")
        if req.size <= 0:
            raise ValueError(f"size must be > 0, got {req.size}")

        side = SIDE_MAP.get(req.side)
        if side is None:
            raise ValueError(f"side must be 'BUY' or 'SELL', got {req.side!r}")

        order_type_enum = ORDER_TYPE_MAP.get(req.order_type)
        if order_type_enum is None:
            raise ValueError(f"unknown order_type {req.order_type!r}")

        order_args = OrderArgs(
            token_id=req.clob_token_id,
            price=req.price,
            size=req.size,
            side=side,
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
                is_dry_run=int(self.dry_run),
                error_msg=str(exc),
            )
            raise

        signed_order_json = json.dumps(signed_order)

        if self.dry_run:
            order_id = await self.store.insert_order(
                token_id=req.token_id,
                signal_id=req.signal_id,
                platform="polymarket",
                side=req.side,
                order_type=req.order_type,
                clob_token_id=req.clob_token_id,
                price=req.price,
                size=req.size,
                status="pending",
                is_dry_run=1,
                signed_order_json=signed_order_json,
            )
            return {"status": "dry_run_logged", "order_id": order_id}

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
        return {"status": "submitted", "poly_order_id": poly_order_id, "order_id": order_id}
