"""Tests for the PolymarketWSClient module."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from arb.signal_engine import PriceUpdate
from arb.ws_client import PolymarketWSClient


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def price_queue():
    return asyncio.Queue(maxsize=10)


@pytest.fixture
def token_map():
    return {"tok-abc": 1, "tok-def": 2}


@pytest.fixture
def ws_client(price_queue, token_map):
    return PolymarketWSClient(
        ws_url="wss://example.com/ws/",
        token_ids=["tok-abc", "tok-def"],
        queue=price_queue,
        token_id_to_db_id=token_map,
    )


# ---------------------------------------------------------------------------
# _parse_asset tests
# ---------------------------------------------------------------------------


def test_parse_asset_with_price(ws_client):
    result = ws_client._parse_asset({"asset_id": "tok-abc", "price": "0.55"})
    assert result is not None
    assert result.token_id == 1
    assert result.source == "polymarket"
    assert result.mid_price == 0.55


def test_parse_asset_with_bids_asks(ws_client):
    result = ws_client._parse_asset({
        "asset_id": "tok-def",
        "bids": [{"price": "0.50", "size": "100"}],
        "asks": [{"price": "0.60", "size": "100"}],
    })
    assert result is not None
    assert result.token_id == 2
    assert result.mid_price == 0.55


def test_parse_asset_unknown_token(ws_client):
    result = ws_client._parse_asset({"asset_id": "unknown-token", "price": "0.5"})
    assert result is None


def test_parse_asset_no_asset_id(ws_client):
    result = ws_client._parse_asset({"price": "0.5"})
    assert result is None


def test_parse_asset_no_price_data(ws_client):
    result = ws_client._parse_asset({"asset_id": "tok-abc"})
    assert result is None


# ---------------------------------------------------------------------------
# _handle_message tests
# ---------------------------------------------------------------------------


async def test_handle_message_valid_json(ws_client, price_queue):
    msg = json.dumps([{"asset_id": "tok-abc", "price": "0.65"}])
    await ws_client._handle_message(msg)
    assert not price_queue.empty()
    update = price_queue.get_nowait()
    assert update.token_id == 1
    assert update.mid_price == 0.65


async def test_handle_message_invalid_json(ws_client, price_queue):
    await ws_client._handle_message("not-json{")
    assert price_queue.empty()


async def test_handle_message_drops_when_full(ws_client):
    small_queue = asyncio.Queue(maxsize=1)
    ws_client.queue = small_queue
    # Fill the queue
    small_queue.put_nowait(PriceUpdate(token_id=0, source="test", mid_price=0.0, implied_probability=0.0))
    # This should not raise
    msg = json.dumps([{"asset_id": "tok-abc", "price": "0.5"}])
    await ws_client._handle_message(msg)
    assert small_queue.qsize() == 1  # Still 1, not 2


# ---------------------------------------------------------------------------
# Reconnect behavior
# ---------------------------------------------------------------------------


class _FakeWS:
    """Minimal fake WebSocket for testing."""

    def __init__(self, messages=None):
        self.messages = messages or []
        self.sent: list[str] = []

    async def send(self, data: str) -> None:
        self.sent.append(data)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.messages:
            return self.messages.pop(0)
        raise StopAsyncIteration

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


async def test_run_reconnects_on_disconnect(ws_client):
    """Verify that run() reconnects after a connection failure."""
    connect_count = 0
    sleep_count = 0

    class _FailConnect:
        async def __aenter__(self):
            nonlocal connect_count
            connect_count += 1
            raise ConnectionError("test disconnect")

        async def __aexit__(self, *args):
            return False

    async def mock_sleep(delay):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count >= 2:
            raise asyncio.CancelledError()

    with patch("arb.ws_client.websockets.connect", side_effect=lambda *a, **kw: _FailConnect()):
        with patch("arb.ws_client.asyncio.sleep", side_effect=mock_sleep):
            with pytest.raises(asyncio.CancelledError):
                await ws_client.run()

    assert connect_count >= 2
    assert sleep_count == 2


async def test_run_sends_subscription(ws_client):
    """Verify that run() sends the subscription message on connect."""
    fake_ws = _FakeWS()
    connect_count = 0

    class _MockConnect:
        async def __aenter__(self_inner):
            nonlocal connect_count
            connect_count += 1
            if connect_count > 1:
                raise asyncio.CancelledError()
            return fake_ws

        async def __aexit__(self_inner, *args):
            return False

    with patch("arb.ws_client.websockets.connect", side_effect=lambda *a, **kw: _MockConnect()):
        with patch("arb.ws_client.asyncio.sleep", new_callable=AsyncMock):
            with pytest.raises(asyncio.CancelledError):
                await ws_client.run()

    # Check subscription was sent
    assert len(fake_ws.sent) == 1
    sent = json.loads(fake_ws.sent[0])
    assert sent["type"] == "market"
    assert set(sent["assets_ids"]) == {"tok-abc", "tok-def"}
