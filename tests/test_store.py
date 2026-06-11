from __future__ import annotations

import pytest

from arb.store import StateStore, is_fresh


@pytest.fixture
async def store(tmp_path):
    db_path = str(tmp_path / "test.db")
    s = StateStore(db_path)
    await s.initialize()
    yield s
    await s.close()


async def test_initialize_creates_tables(store):
    """All 6 tables should exist after initialize()."""
    cursor = await store.db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    )
    tables = [row[0] for row in await cursor.fetchall()]
    for expected in ["markets", "tokens", "price_snapshots", "game_states", "signals", "orders"]:
        assert expected in tables


async def test_wal_mode(store):
    """Journal mode should be WAL after initialization."""
    cursor = await store.db.execute("PRAGMA journal_mode")
    row = await cursor.fetchone()
    assert row[0] == "wal"


async def test_market_round_trip(store):
    """Insert a market, then get it back by game_key."""
    market_id = await store.upsert_market(
        game_key="2026-02-22|celtics|lakers",
        league="nba",
        home_team_canonical="celtics",
        away_team_canonical="lakers",
        polymarket_event_id="pm-123",
        polymarket_event_slug="nba-lal-bos-2026-02-22-v2",
        kambi_event_id=1019000001,
        game_start_time="2026-02-23T00:30:00Z",
    )
    assert market_id is not None

    market = await store.get_market_by_key("2026-02-22|celtics|lakers")
    assert market is not None
    assert market["game_key"] == "2026-02-22|celtics|lakers"
    assert market["league"] == "nba"
    assert market["home_team_canonical"] == "celtics"
    assert market["away_team_canonical"] == "lakers"
    assert market["polymarket_event_id"] == "pm-123"
    assert market["kambi_event_id"] == 1019000001


async def test_market_upsert_updates(store):
    """Upserting the same game_key should update fields."""
    await store.upsert_market(
        game_key="2026-02-22|celtics|lakers",
        league="nba",
        home_team_canonical="celtics",
        away_team_canonical="lakers",
    )
    await store.upsert_market(
        game_key="2026-02-22|celtics|lakers",
        league="nba",
        home_team_canonical="celtics",
        away_team_canonical="lakers",
        status="live",
    )
    market = await store.get_market_by_key("2026-02-22|celtics|lakers")
    assert market["status"] == "live"


async def test_get_all_active_markets(store):
    """get_all_active_markets returns scheduled and live markets."""
    await store.upsert_market(
        game_key="2026-02-22|celtics|lakers",
        league="nba",
        home_team_canonical="celtics",
        away_team_canonical="lakers",
        status="scheduled",
    )
    await store.upsert_market(
        game_key="2026-02-22|heat|knicks",
        league="nba",
        home_team_canonical="knicks",
        away_team_canonical="heat",
        status="live",
    )
    await store.upsert_market(
        game_key="2026-02-21|bulls|hawks",
        league="nba",
        home_team_canonical="hawks",
        away_team_canonical="bulls",
        status="final",
    )
    active = await store.get_all_active_markets()
    assert len(active) == 2


async def test_token_round_trip(store):
    """Insert a token for a market, then get it back."""
    market_id = await store.upsert_market(
        game_key="2026-02-22|celtics|lakers",
        league="nba",
        home_team_canonical="celtics",
        away_team_canonical="lakers",
    )
    token_id = await store.upsert_token(
        market_id=market_id,
        polymarket_market_id="pm-mkt-456",
        condition_id="cond-789",
        clob_token_id_yes="111111",
        clob_token_id_no="222222",
        sports_market_type="spread",
        line=-4.5,
    )
    assert token_id is not None

    tokens = await store.get_tokens_for_market(market_id)
    assert len(tokens) == 1
    assert tokens[0]["polymarket_market_id"] == "pm-mkt-456"
    assert tokens[0]["sports_market_type"] == "spread"
    assert tokens[0]["line"] == -4.5

    token = await store.get_token(token_id)
    assert token is not None
    assert token["clob_token_id_yes"] == "111111"


async def test_price_snapshot_round_trip(store):
    """Insert a price snapshot, then get latest."""
    market_id = await store.upsert_market(
        game_key="2026-02-22|celtics|lakers",
        league="nba",
        home_team_canonical="celtics",
        away_team_canonical="lakers",
    )
    token_id = await store.upsert_token(
        market_id=market_id,
        polymarket_market_id="pm-mkt-456",
        condition_id="cond-789",
        clob_token_id_yes="111111",
        clob_token_id_no="222222",
        sports_market_type="spread",
        line=-4.5,
    )

    await store.insert_price_snapshot(
        token_id=token_id,
        source="polymarket",
        bid_price=0.51,
        ask_price=0.53,
        mid_price=0.52,
        implied_probability=0.52,
    )

    latest = await store.get_latest_price(token_id, "polymarket")
    assert latest is not None
    assert latest["mid_price"] == 0.52
    assert latest["source"] == "polymarket"

    # is_fresh should be True for a just-inserted snapshot
    assert is_fresh(latest) is True


async def test_get_latest_price_returns_none(store):
    """get_latest_price returns None when no snapshots exist."""
    market_id = await store.upsert_market(
        game_key="2026-02-22|celtics|lakers",
        league="nba",
        home_team_canonical="celtics",
        away_team_canonical="lakers",
    )
    token_id = await store.upsert_token(
        market_id=market_id,
        polymarket_market_id="pm-mkt-456",
        condition_id="cond-789",
        clob_token_id_yes="111111",
        clob_token_id_no="222222",
        sports_market_type="spread",
        line=-4.5,
    )
    assert await store.get_latest_price(token_id, "polymarket") is None
    assert await store.get_latest_price(token_id, "kambi") is None


async def test_is_fresh_stale():
    """is_fresh returns False for old timestamps."""
    snapshot = {"captured_at": "2020-01-01 00:00:00"}
    assert is_fresh(snapshot) is False


async def test_signal_round_trip(store):
    """Insert a signal and retrieve actionable ones."""
    market_id = await store.upsert_market(
        game_key="2026-02-22|celtics|lakers",
        league="nba",
        home_team_canonical="celtics",
        away_team_canonical="lakers",
    )
    token_id = await store.upsert_token(
        market_id=market_id,
        polymarket_market_id="pm-mkt-456",
        condition_id="cond-789",
        clob_token_id_yes="111111",
        clob_token_id_no="222222",
        sports_market_type="spread",
        line=-4.5,
    )

    signal_id = await store.insert_signal(
        token_id=token_id,
        signal_type="price_divergence",
        severity="warning",
        edge_pct=0.035,
        is_actionable=1,
    )
    assert signal_id is not None

    actionable = await store.get_actionable_signals()
    assert len(actionable) == 1
    assert actionable[0]["edge_pct"] == 0.035

    await store.mark_signal_acted_on(signal_id)
    actionable = await store.get_actionable_signals()
    assert len(actionable) == 0


async def test_order_round_trip(store):
    """Insert an order and update its status."""
    market_id = await store.upsert_market(
        game_key="2026-02-22|celtics|lakers",
        league="nba",
        home_team_canonical="celtics",
        away_team_canonical="lakers",
    )
    token_id = await store.upsert_token(
        market_id=market_id,
        polymarket_market_id="pm-mkt-456",
        condition_id="cond-789",
        clob_token_id_yes="111111",
        clob_token_id_no="222222",
        sports_market_type="spread",
        line=-4.5,
    )

    order_id = await store.insert_order(
        token_id=token_id,
        platform="polymarket",
        side="BUY",
        order_type="GTC",
        clob_token_id="111111",
        price=0.52,
        size=100.0,
        is_dry_run=1,
    )
    assert order_id is not None

    await store.update_order_status(order_id, "matched")
    # Verify via raw query
    cursor = await store.db.execute("SELECT status FROM orders WHERE id = ?", (order_id,))
    row = await cursor.fetchone()
    assert row[0] == "matched"
