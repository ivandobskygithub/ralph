from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime, timezone
from importlib import resources

import aiosqlite

logger = logging.getLogger(__name__)

# How long SQLite itself waits on a lock before raising (ms)
BUSY_TIMEOUT_MS = 10_000
# Application-level retries on top of busy_timeout, with exponential backoff
LOCK_RETRY_ATTEMPTS = 5
LOCK_RETRY_BASE_DELAY = 0.1


def is_fresh(snapshot: dict, threshold_sec: float = 120.0) -> bool:
    """Check that a price snapshot's captured_at is within threshold_sec of now."""
    captured_at = datetime.fromisoformat(snapshot["captured_at"]).replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - captured_at).total_seconds()
    return age <= threshold_sec


def _is_locked_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "database is locked" in msg or "database table is locked" in msg


class StateStore:
    """Async SQLite persistence layer — the single database interface for the system."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._db: aiosqlite.Connection | None = None

    async def _execute(self, sql: str, params: object = ()) -> aiosqlite.Cursor:
        """Execute with retry on 'database is locked' (external readers/writers)."""
        for attempt in range(LOCK_RETRY_ATTEMPTS):
            try:
                return await self.db.execute(sql, params)
            except sqlite3.OperationalError as exc:
                if not _is_locked_error(exc) or attempt == LOCK_RETRY_ATTEMPTS - 1:
                    raise
                delay = LOCK_RETRY_BASE_DELAY * (2 ** attempt)
                logger.warning(
                    "SQLite locked (attempt %d/%d), retrying in %.1fs",
                    attempt + 1, LOCK_RETRY_ATTEMPTS, delay,
                )
                await asyncio.sleep(delay)
        raise RuntimeError("unreachable")

    async def _commit(self) -> None:
        for attempt in range(LOCK_RETRY_ATTEMPTS):
            try:
                await self.db.commit()
                return
            except sqlite3.OperationalError as exc:
                if not _is_locked_error(exc) or attempt == LOCK_RETRY_ATTEMPTS - 1:
                    raise
                delay = LOCK_RETRY_BASE_DELAY * (2 ** attempt)
                logger.warning(
                    "SQLite commit locked (attempt %d/%d), retrying in %.1fs",
                    attempt + 1, LOCK_RETRY_ATTEMPTS, delay,
                )
                await asyncio.sleep(delay)

    async def initialize(self) -> None:
        """Open connection, execute schema.sql, enable WAL."""
        self._db = await aiosqlite.connect(self.db_path)
        self._db.row_factory = aiosqlite.Row

        # busy_timeout makes SQLite wait on locks instead of raising immediately —
        # the primary defence against 'database is locked' from concurrent
        # readers (analysis scripts must open with mode=ro).
        await self._db.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        await self._db.execute("PRAGMA synchronous=NORMAL")
        # Cap the WAL file: after a successful checkpoint SQLite truncates
        # it back to this size. Without it (plus the periodic checkpoint in
        # the maintenance poller), the WAL grew to 8.4GB over one trial.
        await self._db.execute("PRAGMA journal_size_limit=67108864")  # 64MB

        schema_sql = resources.files("arb").joinpath("schema.sql").read_text(encoding="utf-8")
        await self._db.executescript(schema_sql)
        await self._db.execute("PRAGMA foreign_keys=ON")
        await self._db.commit()

        # Schema migrations — add columns that may not exist in older DBs
        migrations = [
            ("signals", "variant", "TEXT"),
            ("signals", "outcome", "TEXT DEFAULT 'pending'"),
            ("tokens", "outcome_yes_canonical", "TEXT"),
            ("orders", "outcome", "TEXT DEFAULT 'pending'"),
            # Exit-lifecycle / restart-safety columns
            ("positions", "bust_started_at", "TEXT"),
            ("positions", "ladder_order_id", "TEXT"),
            ("positions", "resting_sell_order_id", "TEXT"),
            # Complete-the-box: order id of the opposite-side lock buy
            ("positions", "box_order_id", "TEXT"),
            # Archival: rows from past trials are stamped and excluded from
            # every runtime query (see scripts/archive_state.py)
            ("signals", "archived_at", "TEXT"),
            ("orders", "archived_at", "TEXT"),
            ("positions", "archived_at", "TEXT"),
            # Idempotent fill accounting + partial-exit PnL banking
            ("orders", "size_matched", "REAL DEFAULT 0"),
            ("positions", "realized_pnl", "REAL DEFAULT 0"),
        ]
        for table, col, decl in migrations:
            try:
                await self._db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                await self._db.commit()
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise  # locked DB / disk error is NOT "already migrated"

        # Index migrations for DBs created before these landed in schema.sql.
        # Non-fatal: a failure (e.g. historical duplicate order_ids blocking
        # the unique index) costs the optimisation, not startup.
        for index_sql in (
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_positions_order ON positions(order_id)",
            "CREATE INDEX IF NOT EXISTS idx_orders_poly_id ON orders(poly_order_id)",
            # Hot lookups: latest price per token+source (13M-row table),
            # nearest book snapshot per token (pricing analysis)
            "CREATE INDEX IF NOT EXISTS idx_snapshots_token_source_time "
            "ON price_snapshots(token_id, source, captured_at)",
            "CREATE INDEX IF NOT EXISTS idx_book_snap_token_time "
            "ON book_snapshots(clob_token_id, captured_at)",
            # Reconciliation scans only pending, unarchived signals — a
            # partial index keeps them O(pending), not O(all-time signals).
            # Must run here (after the archived_at column migration), NOT in
            # schema.sql, which executes before the migrations.
            "CREATE INDEX IF NOT EXISTS idx_signals_pending "
            "ON signals(signal_type) WHERE outcome = 'pending' AND archived_at IS NULL",
        ):
            try:
                await self._db.execute(index_sql)
            except sqlite3.OperationalError:
                logger.exception("Index migration failed (continuing): %s", index_sql)
        await self._db.commit()

        # Backfill: orders matched before size_matched existed read 0 — a
        # late fill report would re-apply their full size as a fresh delta.
        await self._db.execute(
            "UPDATE orders SET size_matched = size "
            "WHERE status = 'matched' AND COALESCE(size_matched, 0) = 0"
        )
        await self._db.commit()

    async def close(self) -> None:
        if self._db:
            try:
                # Best-effort: fold the WAL into the main DB before closing.
                # The implicit checkpoint-on-last-close fails silently when
                # an external reader (analysis script, DB browser) holds a
                # snapshot — a multi-GB WAL then persists across restarts.
                await self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass
            await self._db.close()
            self._db = None

    async def checkpoint_wal(self) -> tuple[int, int, int]:
        """Run a TRUNCATE checkpoint. Returns (busy, wal_pages, checkpointed).

        busy=1 means a reader blocked the truncate — log it so a pinned WAL
        is visible instead of silently growing for weeks.
        """
        cursor = await self._execute("PRAGMA wal_checkpoint(TRUNCATE)")
        row = await cursor.fetchone()
        return (int(row[0]), int(row[1]), int(row[2]))  # type: ignore[index]

    async def prune_history(self, retention_days: float) -> dict[str, int]:
        """Delete old price_snapshots and game_states rows.

        book_snapshots are deliberately NEVER pruned — they are the
        order-book liquidity record used for fill calibration. Returns
        per-table deleted row counts.
        """
        deleted: dict[str, int] = {}
        cutoff_expr = f"-{retention_days} days"
        for table in ("price_snapshots", "game_states"):
            cursor = await self._execute(
                f"DELETE FROM {table} WHERE captured_at < datetime('now', ?)",
                (cutoff_expr,),
            )
            deleted[table] = cursor.rowcount
        await self._commit()
        return deleted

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
        await self._execute(sql, values)
        await self._commit()

        # lastrowid is unreliable after ON CONFLICT DO UPDATE in aiosqlite;
        # query the actual id to guarantee correctness.
        cursor = await self._execute(
            "SELECT id FROM markets WHERE game_key = ?", (game_key,)
        )
        row = await cursor.fetchone()
        return row[0]  # type: ignore[index]

    async def get_market(self, market_id: int) -> dict | None:
        cursor = await self._execute("SELECT * FROM markets WHERE id = ?", (market_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_market_by_key(self, game_key: str) -> dict | None:
        cursor = await self._execute("SELECT * FROM markets WHERE game_key = ?", (game_key,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_all_active_markets(self) -> list[dict]:
        cursor = await self._execute(
            "SELECT * FROM markets WHERE status IN ('scheduled', 'live')"
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def update_market_status(self, market_id: int, status: str) -> None:
        await self._execute(
            "UPDATE markets SET status = ?, updated_at = ? WHERE id = ?",
            (status, _now(), market_id),
        )
        await self._commit()

    async def expire_stale_markets(self, hours_past: float = 6.0) -> int:
        """Mark markets as 'ended' if game_start_time is more than hours_past ago."""
        cursor = await self._execute(
            "UPDATE markets SET status = 'ended', updated_at = ? "
            "WHERE status IN ('scheduled', 'live') "
            "AND game_start_time IS NOT NULL "
            "AND datetime(game_start_time) < datetime('now', ?)",
            (_now(), f"-{hours_past} hours"),
        )
        await self._commit()
        return cursor.rowcount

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
        cursor = await self._execute(sql, values)
        await self._commit()
        return cursor.lastrowid  # type: ignore[return-value]

    async def get_token(self, token_id: int) -> dict | None:
        cursor = await self._execute("SELECT * FROM tokens WHERE id = ?", (token_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_tokens_for_market(self, market_id: int) -> list[dict]:
        cursor = await self._execute(
            "SELECT * FROM tokens WHERE market_id = ?", (market_id,)
        )
        return [dict(r) for r in await cursor.fetchall()]

    # ------------------------------------------------------------------
    # Price snapshots
    # ------------------------------------------------------------------

    async def insert_price_snapshots(self, rows: list[dict]) -> int:
        """Batch-insert price snapshots with a SINGLE commit.

        The Kambi poller writes one snapshot per matched outcome per poll —
        per-insert commits made that hundreds of WAL frame-sets per cycle.
        All rows must share the same keys.
        """
        if not rows:
            return 0
        cols = list(rows[0].keys())
        placeholders = ", ".join(["?"] * len(cols))
        sql = f"INSERT INTO price_snapshots ({', '.join(cols)}) VALUES ({placeholders})"
        values = [tuple(r[c] for c in cols) for r in rows]
        for attempt in range(LOCK_RETRY_ATTEMPTS):
            try:
                await self.db.executemany(sql, values)
                break
            except sqlite3.OperationalError as exc:
                if not _is_locked_error(exc) or attempt == LOCK_RETRY_ATTEMPTS - 1:
                    raise
                await asyncio.sleep(LOCK_RETRY_BASE_DELAY * (2 ** attempt))
        await self._commit()
        return len(rows)

    async def insert_price_snapshot(self, token_id: int, source: str, **fields: object) -> int:
        columns = ["token_id", "source"] + list(fields.keys())
        placeholders = ", ".join(["?"] * len(columns))
        col_names = ", ".join(columns)
        values = [token_id, source, *fields.values()]

        sql = f"INSERT INTO price_snapshots ({col_names}) VALUES ({placeholders})"
        cursor = await self._execute(sql, values)
        await self._commit()
        return cursor.lastrowid  # type: ignore[return-value]

    async def get_latest_price(self, token_id: int, source: str) -> dict | None:
        cursor = await self._execute(
            "SELECT * FROM price_snapshots "
            "WHERE token_id = ? AND source = ? "
            "ORDER BY captured_at DESC, id DESC LIMIT 1",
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
        cursor = await self._execute(sql, values)
        await self._commit()
        return cursor.lastrowid  # type: ignore[return-value]

    async def get_latest_game_state(self, market_id: int) -> dict | None:
        cursor = await self._execute(
            "SELECT * FROM game_states "
            "WHERE market_id = ? "
            "ORDER BY captured_at DESC, id DESC LIMIT 1",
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
        cursor = await self._execute(sql, values)
        await self._commit()
        return cursor.lastrowid  # type: ignore[return-value]

    async def get_actionable_signals(self) -> list[dict]:
        cursor = await self._execute(
            "SELECT * FROM signals WHERE is_actionable = 1 AND acted_on = 0 "
            "AND archived_at IS NULL"
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_signal_id_for_action(
        self, token_id: int, signal_type: str,
    ) -> int | None:
        """Most recent un-acted actionable signal for an exact token+type.

        Deterministic attribution: orders must link to the signal that
        actually produced them, not an arbitrary row for the same token.
        """
        cursor = await self._execute(
            "SELECT id FROM signals WHERE token_id = ? AND signal_type = ? "
            "AND is_actionable = 1 AND acted_on = 0 AND archived_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (token_id, signal_type),
        )
        row = await cursor.fetchone()
        return int(row[0]) if row else None

    async def has_score_signal(self, token_id: int) -> bool:
        """Check if a score_condition_met signal already exists for a token."""
        cursor = await self._execute(
            "SELECT 1 FROM signals WHERE token_id = ? AND signal_type = 'score_condition_met' "
            "AND archived_at IS NULL LIMIT 1",
            (token_id,),
        )
        return (await cursor.fetchone()) is not None

    async def mark_signal_acted_on(self, signal_id: int) -> None:
        await self._execute(
            "UPDATE signals SET acted_on = 1 WHERE id = ?", (signal_id,)
        )
        await self._commit()

    async def has_trend_signal(self, token_id: int, signal_type: str) -> bool:
        """Check if a trend signal already exists for a token + signal_type combo."""
        cursor = await self._execute(
            "SELECT 1 FROM signals WHERE token_id = ? AND signal_type = ? "
            "AND archived_at IS NULL LIMIT 1",
            (token_id, signal_type),
        )
        return (await cursor.fetchone()) is not None

    async def get_pending_trend_signals(self) -> list[dict]:
        """Return trend/clinch signals with outcome='pending', joined with token/market info."""
        cursor = await self._execute(
            "SELECT s.*, t.market_id, t.line, t.sports_market_type "
            "FROM signals s "
            "JOIN tokens t ON s.token_id = t.id "
            "WHERE (s.signal_type LIKE 'trend_%' OR s.signal_type LIKE 'clinch_%') "
            "AND s.outcome = 'pending' AND s.archived_at IS NULL"
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_pending_moneyline_signals(self) -> list[dict]:
        """Return moneyline signals with outcome='pending', joined with token/market info."""
        cursor = await self._execute(
            "SELECT s.*, t.market_id, t.line, t.sports_market_type "
            "FROM signals s "
            "JOIN tokens t ON s.token_id = t.id "
            "WHERE s.signal_type LIKE 'moneyline_%' AND s.outcome = 'pending' "
            "AND s.archived_at IS NULL"
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_pending_hockey_totals_signals(self) -> list[dict]:
        """Return pending hockey totals signals (all types), joined with token info."""
        cursor = await self._execute(
            "SELECT s.*, t.market_id, t.line, t.sports_market_type "
            "FROM signals s "
            "JOIN tokens t ON s.token_id = t.id "
            "WHERE s.outcome = 'pending' AND s.archived_at IS NULL AND ("
            "  s.signal_type LIKE 'ot_guarantee_%' OR "
            "  s.signal_type LIKE 'score_lock_%' OR "
            "  s.signal_type LIKE 'tied_floor_%' OR "
            "  s.signal_type LIKE 'reg_clinch_%' OR "
            "  s.signal_type LIKE 'near_ot_%' OR "
            "  s.signal_type LIKE 'spec_%' OR "
            "  s.signal_type LIKE 'hockey_trend_%' OR "
            "  s.signal_type LIKE 'fb_clinch_%' OR "
            "  s.signal_type LIKE 'fb_spec_%' OR "
            "  s.signal_type LIKE 'fb_trend_%'"
            ")"
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_pending_hockey_moneyline_signals(self) -> list[dict]:
        """Return pending hockey moneyline signals, joined with token info."""
        cursor = await self._execute(
            "SELECT s.*, t.market_id, t.line, t.sports_market_type "
            "FROM signals s "
            "JOIN tokens t ON s.token_id = t.id "
            "WHERE (s.signal_type LIKE 'hockey_ml_%' OR s.signal_type LIKE 'fb_ml_%') "
            "AND s.outcome = 'pending' AND s.archived_at IS NULL"
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def update_signal_outcome(self, signal_id: int, outcome: str) -> None:
        """Set outcome to 'win' or 'loss' for a trend signal."""
        await self._execute(
            "UPDATE signals SET outcome = ? WHERE id = ?", (outcome, signal_id)
        )
        await self._commit()

    async def get_last_state_in_periods(
        self, market_id: int, periods: list[str],
    ) -> dict | None:
        """Last game_state for a market whose period is in the given set.

        Used to grade first-half (total_h1) markets against the score at the
        end of H1 rather than the full-game final.
        """
        if not periods:
            return None
        qmarks = ", ".join("?" * len(periods))
        cursor = await self._execute(
            f"SELECT * FROM game_states WHERE market_id = ? AND period IN ({qmarks}) "
            "ORDER BY captured_at DESC, id DESC LIMIT 1",
            [market_id, *periods],
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_final_game_score(self, market_id: int) -> dict | None:
        """Return the last game_state row for a market (used for reconciliation).

        NOTE: this is the last *seen* state, not necessarily the final score —
        callers must validate with settlement.is_final_game_state before
        grading positions or signals against it.
        """
        cursor = await self._execute(
            "SELECT * FROM game_states "
            "WHERE market_id = ? "
            "ORDER BY captured_at DESC, id DESC LIMIT 1",
            (market_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # Book snapshots
    # ------------------------------------------------------------------

    async def insert_book_snapshot(
        self,
        signal_id: int,
        token_id: int,
        clob_token_id: str,
        delay_seconds: float,
        best_bid: float | None = None,
        best_ask: float | None = None,
        mid_price: float | None = None,
        bid_count: int | None = None,
        ask_count: int | None = None,
        bids_json: str | None = None,
        asks_json: str | None = None,
        fills_json: str | None = None,
    ) -> int:
        sql = (
            "INSERT INTO book_snapshots "
            "(signal_id, token_id, clob_token_id, delay_seconds, "
            "best_bid, best_ask, mid_price, bid_count, ask_count, "
            "bids_json, asks_json, fills_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        cursor = await self._execute(sql, (
            signal_id, token_id, clob_token_id, delay_seconds,
            best_bid, best_ask, mid_price, bid_count, ask_count,
            bids_json, asks_json, fills_json,
        ))
        await self._commit()
        return cursor.lastrowid  # type: ignore[return-value]

    async def get_book_snapshot_for_signal(self, signal_id: int) -> dict | None:
        cursor = await self._execute(
            "SELECT * FROM book_snapshots WHERE signal_id = ? "
            "ORDER BY captured_at DESC LIMIT 1",
            (signal_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # Orders
    # ------------------------------------------------------------------

    async def insert_order(self, token_id: int, **fields: object) -> int:
        columns = ["token_id"] + list(fields.keys())
        placeholders = ", ".join(["?"] * len(columns))
        col_names = ", ".join(columns)
        values = [token_id, *fields.values()]

        sql = f"INSERT INTO orders ({col_names}) VALUES ({placeholders})"
        cursor = await self._execute(sql, values)
        await self._commit()
        return cursor.lastrowid  # type: ignore[return-value]

    async def get_order(self, order_id: int) -> dict | None:
        cursor = await self._execute("SELECT * FROM orders WHERE id = ?", (order_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def update_order_status(self, order_id: int, status: str, **fields: object) -> None:
        set_parts = ["status = ?", "updated_at = ?"]
        values: list[object] = [status, _now()]

        for k, v in fields.items():
            set_parts.append(f"{k} = ?")
            values.append(v)

        values.append(order_id)
        sql = f"UPDATE orders SET {', '.join(set_parts)} WHERE id = ?"
        await self._execute(sql, values)
        await self._commit()


    async def get_live_orders(self) -> list[dict]:
        """Return all non-dry-run orders with status 'live' (submitted but not resolved)."""
        cursor = await self._execute(
            "SELECT * FROM orders WHERE is_dry_run = 0 AND status = 'live' "
            "AND archived_at IS NULL"
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_position(self, position_id: int) -> dict | None:
        cursor = await self._execute(
            "SELECT * FROM positions WHERE id = ?", (position_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_position_by_order(self, order_id: int) -> dict | None:
        """Return position record linked to an order."""
        cursor = await self._execute(
            "SELECT * FROM positions WHERE order_id = ? "
            "AND archived_at IS NULL", (order_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_order_by_poly_id(self, poly_order_id: str) -> dict | None:
        """Find an order by its Polymarket order ID (current trial only —
        a fill replay for an archived trial's order must not mutate it)."""
        cursor = await self._execute(
            "SELECT * FROM orders WHERE poly_order_id = ? "
            "AND archived_at IS NULL LIMIT 1",
            (poly_order_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def update_position_fill(
        self, position_id: int, entry_price: float, shares: float,
    ) -> None:
        """Update a position with actual fill price and size from the exchange."""
        await self._execute(
            "UPDATE positions SET entry_price = ?, shares = ?, updated_at = ? WHERE id = ?",
            (entry_price, shares, _now(), position_id),
        )
        await self._commit()

    # ------------------------------------------------------------------
    # Positions
    # ------------------------------------------------------------------

    async def insert_position(
        self,
        order_id: int,
        token_id: int,
        clob_token_id: str,
        side: str,
        entry_price: float,
        shares: float,
        is_dry_run: int = 1,
        stop_loss_price: float = 0.0,
    ) -> int:
        # OR IGNORE + unique index on order_id: the WS fill handler and the
        # REST fill tracker can race to create the position for one fill —
        # the loser must get the existing row, never a duplicate.
        sql = (
            "INSERT OR IGNORE INTO positions "
            "(order_id, token_id, clob_token_id, side, entry_price, shares, "
            "stop_loss_price, status, is_dry_run) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        status = "dry_run" if is_dry_run else "open"
        cursor = await self._execute(sql, (
            order_id, token_id, clob_token_id, side, entry_price, shares,
            stop_loss_price, status, is_dry_run,
        ))
        await self._commit()
        if cursor.rowcount == 0:
            existing = await self.get_position_by_order(order_id)
            if existing:
                return int(existing["id"])
        return cursor.lastrowid  # type: ignore[return-value]

    async def get_open_positions(self) -> list[dict]:
        cursor = await self._execute(
            "SELECT * FROM positions WHERE status IN ('open', 'dry_run') "
            "AND archived_at IS NULL"
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def update_position_exit(
        self,
        position_id: int,
        exit_price: float,
        pnl: float,
        status: str,
        exit_order_id: str | None = None,
    ) -> None:
        """Finalize a position. ``pnl`` covers the CURRENT shares only — PnL
        already banked by partial exits (realized_pnl) is added here so the
        stored pnl is always the position's full lifetime result."""
        await self._execute(
            "UPDATE positions SET exit_price = ?, "
            "pnl = ? + COALESCE(realized_pnl, 0), status = ?, "
            "exit_order_id = ?, updated_at = ? WHERE id = ?",
            (exit_price, pnl, status, exit_order_id, _now(), position_id),
        )
        await self._commit()

    async def record_partial_exit(
        self, position_id: int, remaining_shares: float, realized: float,
    ) -> None:
        """Bank a partial exit: shrink the position, accumulate realized PnL."""
        await self._execute(
            "UPDATE positions SET shares = ?, "
            "realized_pnl = COALESCE(realized_pnl, 0) + ?, updated_at = ? "
            "WHERE id = ?",
            (remaining_shares, realized, _now(), position_id),
        )
        await self._commit()

    async def clear_dry_run_sentinels(self) -> int:
        """Clear 'dry_run' order-id sentinels left by a paper-test session.

        Must run at LIVE startup: a persisted sentinel in
        resting_sell_order_id satisfies the "already parked" guard, so a
        real take-profit sell would never be placed for that position.
        """
        cursor = await self._execute(
            "UPDATE positions SET "
            "resting_sell_order_id = CASE WHEN resting_sell_order_id = 'dry_run' "
            "  THEN NULL ELSE resting_sell_order_id END, "
            "ladder_order_id = CASE WHEN ladder_order_id = 'dry_run' "
            "  THEN NULL ELSE ladder_order_id END "
            "WHERE resting_sell_order_id = 'dry_run' OR ladder_order_id = 'dry_run'"
        )
        await self._commit()
        return cursor.rowcount

    async def set_order_size_matched(self, order_id: int, size_matched: float) -> None:
        await self._execute(
            "UPDATE orders SET size_matched = ?, updated_at = ? WHERE id = ?",
            (size_matched, _now(), order_id),
        )
        await self._commit()

    # Order states that represent committed capital: resting (live/pending)
    # or filled (matched). Cancelled/expired/failed orders spent nothing —
    # counting them (e.g. expired GTD entries) would clamp the caps to zero
    # on a busy night while actual filled exposure is near zero.
    _EXPOSURE_STATUSES = "('live', 'pending', 'matched')"

    async def get_daily_exposure(self) -> float:
        """USD committed by live BUY orders today (price x shares).

        Day boundary is UTC midnight.
        """
        cursor = await self._execute(
            "SELECT COALESCE(SUM(price * size), 0) FROM orders "
            f"WHERE is_dry_run = 0 AND side = 'BUY' AND status IN {self._EXPOSURE_STATUSES} "
            "AND archived_at IS NULL "
            # sargable form — date(created_at) = date('now') forces a full scan
            "AND created_at >= datetime('now', 'start of day')"
        )
        row = await cursor.fetchone()
        return float(row[0])  # type: ignore[index]

    async def get_market_exposure(self, market_id: int) -> float:
        """USD committed to live BUY orders on a single game (all its tokens)."""
        cursor = await self._execute(
            "SELECT COALESCE(SUM(o.price * o.size), 0) FROM orders o "
            "JOIN tokens t ON o.token_id = t.id "
            "WHERE t.market_id = ? AND o.is_dry_run = 0 AND o.side = 'BUY' "
            f"AND o.status IN {self._EXPOSURE_STATUSES} AND o.archived_at IS NULL",
            (market_id,),
        )
        row = await cursor.fetchone()
        return float(row[0])  # type: ignore[index]

    async def get_live_sell_order_for_token(self, clob_token_id: str) -> dict | None:
        """Most recent resting live SELL order on a token (take-profit sell)."""
        cursor = await self._execute(
            "SELECT * FROM orders WHERE clob_token_id = ? AND is_dry_run = 0 "
            "AND side = 'SELL' AND status = 'live' AND archived_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (clob_token_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def has_live_buy_order_for_token(self, token_id: int) -> bool:
        """Restart-safe per-token order dedup: any committed live BUY exists?"""
        cursor = await self._execute(
            "SELECT 1 FROM orders WHERE token_id = ? AND is_dry_run = 0 "
            f"AND side = 'BUY' AND status IN {self._EXPOSURE_STATUSES} "
            "AND archived_at IS NULL LIMIT 1",
            (token_id,),
        )
        return (await cursor.fetchone()) is not None

    async def get_position_by_box_order(self, poly_order_id: str) -> dict | None:
        """Find the position whose complete-the-box hedge buy has this order id.

        Box hedges must NOT become independent tracked positions — they exist
        to lock an existing position's profit.
        """
        cursor = await self._execute(
            "SELECT * FROM positions WHERE box_order_id = ? "
            "AND archived_at IS NULL LIMIT 1",
            (poly_order_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # Position exit lifecycle
    # ------------------------------------------------------------------

    async def mark_position_exiting(
        self,
        position_id: int,
        exit_order_id: str | None,
        exit_price: float,
        est_pnl: float,
    ) -> None:
        """Sell order placed — awaiting fill confirmation before final status."""
        await self._execute(
            "UPDATE positions SET status = 'exiting', exit_order_id = ?, "
            "exit_price = ?, pnl = ?, updated_at = ? WHERE id = ?",
            (exit_order_id, exit_price, est_pnl, _now(), position_id),
        )
        await self._commit()

    async def revert_position_open(self, position_id: int) -> None:
        """Exit sell cancelled/expired unfilled — resume monitoring."""
        await self._execute(
            "UPDATE positions SET status = 'open', exit_order_id = NULL, "
            "exit_price = NULL, pnl = NULL, updated_at = ? WHERE id = ?",
            (_now(), position_id),
        )
        await self._commit()

    async def count_positions_by_status(self, status: str) -> int:
        cursor = await self._execute(
            "SELECT COUNT(*) FROM positions WHERE status = ? AND archived_at IS NULL",
            (status,),
        )
        row = await cursor.fetchone()
        return int(row[0])  # type: ignore[index]

    async def get_exiting_positions(self) -> list[dict]:
        cursor = await self._execute(
            "SELECT * FROM positions WHERE status = 'exiting' AND archived_at IS NULL"
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_position_by_sell_order(self, poly_order_id: str) -> dict | None:
        """Find the position a SELL order belongs to (exit, ladder, or resting
        take-profit sell)."""
        cursor = await self._execute(
            "SELECT * FROM positions WHERE (exit_order_id = ? "
            "OR ladder_order_id = ? OR resting_sell_order_id = ?) "
            "AND archived_at IS NULL LIMIT 1",
            (poly_order_id, poly_order_id, poly_order_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_live_position_by_clob_token(self, clob_token_id: str) -> dict | None:
        """Latest live (open or exiting) position holding the given token."""
        cursor = await self._execute(
            "SELECT * FROM positions WHERE clob_token_id = ? AND is_dry_run = 0 "
            "AND status IN ('open', 'exiting') AND archived_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (clob_token_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def set_position_fields(self, position_id: int, **fields: object) -> None:
        """Generic field update (bust_started_at, ladder_order_id, stop_loss_price...)."""
        if not fields:
            return
        set_parts = [f"{k} = ?" for k in fields] + ["updated_at = ?"]
        values: list[object] = [*fields.values(), _now(), position_id]
        await self._execute(
            f"UPDATE positions SET {', '.join(set_parts)} WHERE id = ?", values
        )
        await self._commit()

    async def get_live_order_count(self) -> int:
        """Count of active live orders."""
        cursor = await self._execute(
            "SELECT COUNT(*) FROM orders "
            "WHERE is_dry_run = 0 AND status IN ('live', 'pending') "
            "AND archived_at IS NULL"
        )
        row = await cursor.fetchone()
        return int(row[0])  # type: ignore[index]

    async def get_live_order_count_by_signal_prefixes(
        self, prefixes: list[str],
    ) -> int:
        """Count active live orders whose signal_type matches any of the given prefixes."""
        if not prefixes:
            return 0
        like_clauses = " OR ".join(
            "s.signal_type LIKE ?" for _ in prefixes
        )
        params = [f"{p}%" for p in prefixes]
        cursor = await self._execute(
            "SELECT COUNT(*) FROM orders o "
            "JOIN signals s ON o.signal_id = s.id "
            f"WHERE o.is_dry_run = 0 AND o.status IN ('live', 'pending') "
            f"AND o.archived_at IS NULL AND ({like_clauses})",
            params,
        )
        row = await cursor.fetchone()
        return int(row[0])  # type: ignore[index]


def _now() -> str:
    """Return current UTC time as ISO 8601 string matching SQLite datetime('now')."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
