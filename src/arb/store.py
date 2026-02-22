from __future__ import annotations

from datetime import datetime, timezone
from importlib import resources

import aiosqlite


def is_fresh(snapshot: dict, threshold_sec: float = 30.0) -> bool:
    """Check that a price snapshot's captured_at is within threshold_sec of now."""
    captured_at = datetime.fromisoformat(snapshot["captured_at"]).replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - captured_at).total_seconds()
    return age <= threshold_sec


class StateStore:
    """Async SQLite persistence layer — the single database interface for the system."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._db: aiosqlite.Connection | None = None

    async def initialize(self) -> None:
        """Open connection, execute schema.sql, enable WAL."""
        self._db = await aiosqlite.connect(self.db_path)
        self._db.row_factory = aiosqlite.Row

        schema_sql = resources.files("arb").joinpath("schema.sql").read_text(encoding="utf-8")
        await self._db.executescript(schema_sql)
        await self._db.execute("PRAGMA foreign_keys=ON")
        await self._db.commit()

    async def close(self) -> None:
        if self._db:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("StateStore not initialized — call initialize() first")
        return self._db

    # ------------------------------------------------------------------
    # Markets
    # ------------------------------------------------------------------

    async def upsert_market(self, game_key: str, **fields: object) -> int:
        columns = ["game_key"] + list(fields.keys()) + ["updated_at"]
        placeholders = ", ".join(["?"] * len(columns))
        col_names = ", ".join(columns)

        update_parts = [f"{k} = excluded.{k}" for k in fields] + [
            "updated_at = excluded.updated_at"
        ]
        update_clause = ", ".join(update_parts)

        values = [game_key, *fields.values(), _now()]

        sql = (
            f"INSERT INTO markets ({col_names}) VALUES ({placeholders}) "
            f"ON CONFLICT(game_key) DO UPDATE SET {update_clause}"
        )
        cursor = await self.db.execute(sql, values)
        await self.db.commit()
        return cursor.lastrowid  # type: ignore[return-value]

    async def get_market_by_key(self, game_key: str) -> dict | None:
        cursor = await self.db.execute("SELECT * FROM markets WHERE game_key = ?", (game_key,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_all_active_markets(self) -> list[dict]:
        cursor = await self.db.execute(
            "SELECT * FROM markets WHERE status IN ('scheduled', 'live')"
        )
        return [dict(r) for r in await cursor.fetchall()]

    # ------------------------------------------------------------------
    # Tokens
    # ------------------------------------------------------------------

    async def upsert_token(
        self, market_id: int, polymarket_market_id: str, **fields: object
    ) -> int:
        columns = ["market_id", "polymarket_market_id"] + list(fields.keys())
        placeholders = ", ".join(["?"] * len(columns))
        col_names = ", ".join(columns)

        update_parts = [f"{k} = excluded.{k}" for k in fields]
        update_clause = ", ".join(update_parts) if update_parts else "market_id = excluded.market_id"

        values = [market_id, polymarket_market_id, *fields.values()]

        sql = (
            f"INSERT INTO tokens ({col_names}) VALUES ({placeholders}) "
            f"ON CONFLICT(market_id, polymarket_market_id) DO UPDATE SET {update_clause}"
        )
        cursor = await self.db.execute(sql, values)
        await self.db.commit()
        return cursor.lastrowid  # type: ignore[return-value]

    async def get_token(self, token_id: int) -> dict | None:
        cursor = await self.db.execute("SELECT * FROM tokens WHERE id = ?", (token_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_tokens_for_market(self, market_id: int) -> list[dict]:
        cursor = await self.db.execute(
            "SELECT * FROM tokens WHERE market_id = ?", (market_id,)
        )
        return [dict(r) for r in await cursor.fetchall()]

    # ------------------------------------------------------------------
    # Price snapshots
    # ------------------------------------------------------------------

    async def insert_price_snapshot(self, token_id: int, source: str, **fields: object) -> int:
        columns = ["token_id", "source"] + list(fields.keys())
        placeholders = ", ".join(["?"] * len(columns))
        col_names = ", ".join(columns)
        values = [token_id, source, *fields.values()]

        sql = f"INSERT INTO price_snapshots ({col_names}) VALUES ({placeholders})"
        cursor = await self.db.execute(sql, values)
        await self.db.commit()
        return cursor.lastrowid  # type: ignore[return-value]

    async def get_latest_price(self, token_id: int, source: str) -> dict | None:
        cursor = await self.db.execute(
            "SELECT * FROM price_snapshots "
            "WHERE token_id = ? AND source = ? "
            "ORDER BY captured_at DESC LIMIT 1",
            (token_id, source),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # Game states
    # ------------------------------------------------------------------

    async def insert_game_state(self, market_id: int, **fields: object) -> int:
        columns = ["market_id"] + list(fields.keys())
        placeholders = ", ".join(["?"] * len(columns))
        col_names = ", ".join(columns)
        values = [market_id, *fields.values()]

        sql = f"INSERT INTO game_states ({col_names}) VALUES ({placeholders})"
        cursor = await self.db.execute(sql, values)
        await self.db.commit()
        return cursor.lastrowid  # type: ignore[return-value]

    async def get_latest_game_state(self, market_id: int) -> dict | None:
        cursor = await self.db.execute(
            "SELECT * FROM game_states "
            "WHERE market_id = ? "
            "ORDER BY captured_at DESC LIMIT 1",
            (market_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # Signals
    # ------------------------------------------------------------------

    async def insert_signal(self, token_id: int, **fields: object) -> int:
        columns = ["token_id"] + list(fields.keys())
        placeholders = ", ".join(["?"] * len(columns))
        col_names = ", ".join(columns)
        values = [token_id, *fields.values()]

        sql = f"INSERT INTO signals ({col_names}) VALUES ({placeholders})"
        cursor = await self.db.execute(sql, values)
        await self.db.commit()
        return cursor.lastrowid  # type: ignore[return-value]

    async def get_actionable_signals(self) -> list[dict]:
        cursor = await self.db.execute(
            "SELECT * FROM signals WHERE is_actionable = 1 AND acted_on = 0"
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def mark_signal_acted_on(self, signal_id: int) -> None:
        await self.db.execute(
            "UPDATE signals SET acted_on = 1 WHERE id = ?", (signal_id,)
        )
        await self.db.commit()

    # ------------------------------------------------------------------
    # Orders
    # ------------------------------------------------------------------

    async def insert_order(self, token_id: int, **fields: object) -> int:
        columns = ["token_id"] + list(fields.keys())
        placeholders = ", ".join(["?"] * len(columns))
        col_names = ", ".join(columns)
        values = [token_id, *fields.values()]

        sql = f"INSERT INTO orders ({col_names}) VALUES ({placeholders})"
        cursor = await self.db.execute(sql, values)
        await self.db.commit()
        return cursor.lastrowid  # type: ignore[return-value]

    async def update_order_status(self, order_id: int, status: str, **fields: object) -> None:
        set_parts = ["status = ?", "updated_at = ?"]
        values: list[object] = [status, _now()]

        for k, v in fields.items():
            set_parts.append(f"{k} = ?")
            values.append(v)

        values.append(order_id)
        sql = f"UPDATE orders SET {', '.join(set_parts)} WHERE id = ?"
        await self.db.execute(sql, values)
        await self.db.commit()


def _now() -> str:
    """Return current UTC time as ISO 8601 string matching SQLite datetime('now')."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
