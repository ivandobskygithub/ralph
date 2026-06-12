"""Archive a past trial's trading state so it is excluded going forward.

Stamps `archived_at` on all signals, orders, and positions created before a
cutoff. Runtime queries in arb.store ignore archived rows, so a fresh paper
trial starts from a clean slate while keeping the full audit trail (and all
order-book / price-snapshot data) intact. Nothing is deleted.

What it does:
  - signals:   outcome 'pending' -> 'stale' (never graded), then archived_at set
  - orders:    status 'live'/'pending' -> 'expired' (nothing should rest across
               trials), then archived_at set
  - positions: non-terminal statuses ('open','exiting','unsettled','dry_run')
               -> 'stale', then archived_at set
  - markets:   'scheduled'/'live' older than the cutoff -> 'ended'
  - WAL:       checkpoint + truncate (the -wal file can grow to many GB)

Usage:
    python scripts/archive_state.py            # preview (no changes)
    python scripts/archive_state.py --execute  # apply
    python scripts/archive_state.py --execute --cutoff "2026-06-01 00:00:00"

Cutoff defaults to now (UTC) — i.e. everything currently in the DB.
Run only while the trading app is stopped.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone

DEFAULT_DB = os.environ.get("ARB_DB_PATH", "arbitrage.db")

NON_TERMINAL_POSITION_STATUSES = ("open", "exiting", "unsettled", "dry_run")
RESTING_ORDER_STATUSES = ("live", "pending")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def ensure_archived_columns(con: sqlite3.Connection) -> None:
    for table in ("signals", "orders", "positions"):
        try:
            con.execute(f"ALTER TABLE {table} ADD COLUMN archived_at TEXT")
        except sqlite3.OperationalError:
            pass  # column already exists


def preview(con: sqlite3.Connection, cutoff: str) -> dict[str, int]:
    counts = {}
    counts["signals to archive"] = con.execute(
        "SELECT COUNT(*) FROM signals WHERE created_at < ? AND archived_at IS NULL",
        (cutoff,),
    ).fetchone()[0]
    counts["  of which pending -> stale"] = con.execute(
        "SELECT COUNT(*) FROM signals WHERE created_at < ? AND archived_at IS NULL "
        "AND outcome = 'pending'",
        (cutoff,),
    ).fetchone()[0]
    counts["orders to archive"] = con.execute(
        "SELECT COUNT(*) FROM orders WHERE created_at < ? AND archived_at IS NULL",
        (cutoff,),
    ).fetchone()[0]
    qmarks = ", ".join("?" * len(RESTING_ORDER_STATUSES))
    counts["  of which live/pending -> expired"] = con.execute(
        "SELECT COUNT(*) FROM orders WHERE created_at < ? AND archived_at IS NULL "
        f"AND status IN ({qmarks})",
        (cutoff, *RESTING_ORDER_STATUSES),
    ).fetchone()[0]
    counts["positions to archive"] = con.execute(
        "SELECT COUNT(*) FROM positions WHERE created_at < ? AND archived_at IS NULL",
        (cutoff,),
    ).fetchone()[0]
    qmarks = ", ".join("?" * len(NON_TERMINAL_POSITION_STATUSES))
    counts["  of which non-terminal -> stale"] = con.execute(
        "SELECT COUNT(*) FROM positions WHERE created_at < ? AND archived_at IS NULL "
        f"AND status IN ({qmarks})",
        (cutoff, *NON_TERMINAL_POSITION_STATUSES),
    ).fetchone()[0]
    counts["markets to end"] = con.execute(
        "SELECT COUNT(*) FROM markets WHERE created_at < ? "
        "AND status IN ('scheduled', 'live')",
        (cutoff,),
    ).fetchone()[0]
    counts["archived pnl frozen (USD, real)"] = round(con.execute(
        "SELECT COALESCE(SUM(pnl), 0) FROM positions WHERE created_at < ? "
        "AND archived_at IS NULL AND is_dry_run = 0 AND pnl IS NOT NULL",
        (cutoff,),
    ).fetchone()[0], 2)
    return counts


def archive(con: sqlite3.Connection, cutoff: str) -> None:
    stamp = _now()

    con.execute(
        "UPDATE signals SET outcome = 'stale' "
        "WHERE created_at < ? AND archived_at IS NULL AND outcome = 'pending'",
        (cutoff,),
    )
    con.execute(
        "UPDATE signals SET archived_at = ? "
        "WHERE created_at < ? AND archived_at IS NULL",
        (stamp, cutoff),
    )

    qmarks = ", ".join("?" * len(RESTING_ORDER_STATUSES))
    con.execute(
        "UPDATE orders SET status = 'expired', "
        "error_msg = COALESCE(error_msg, 'archived: trial ended'), updated_at = ? "
        f"WHERE created_at < ? AND archived_at IS NULL AND status IN ({qmarks})",
        (stamp, cutoff, *RESTING_ORDER_STATUSES),
    )
    con.execute(
        "UPDATE orders SET archived_at = ? "
        "WHERE created_at < ? AND archived_at IS NULL",
        (stamp, cutoff),
    )

    qmarks = ", ".join("?" * len(NON_TERMINAL_POSITION_STATUSES))
    con.execute(
        f"UPDATE positions SET status = 'stale', updated_at = ? "
        f"WHERE created_at < ? AND archived_at IS NULL AND status IN ({qmarks})",
        (stamp, cutoff, *NON_TERMINAL_POSITION_STATUSES),
    )
    con.execute(
        "UPDATE positions SET archived_at = ? "
        "WHERE created_at < ? AND archived_at IS NULL",
        (stamp, cutoff),
    )

    con.execute(
        "UPDATE markets SET status = 'ended', updated_at = ? "
        "WHERE created_at < ? AND status IN ('scheduled', 'live')",
        (stamp, cutoff),
    )
    con.commit()


def checkpoint_wal(con: sqlite3.Connection) -> tuple[int, int, int]:
    busy, log_pages, ckpt_pages = con.execute(
        "PRAGMA wal_checkpoint(TRUNCATE)"
    ).fetchone()
    return busy, log_pages, ckpt_pages


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=DEFAULT_DB, help="path to arbitrage.db")
    parser.add_argument(
        "--cutoff", default=_now(),
        help="archive rows created before this UTC time (YYYY-MM-DD HH:MM:SS); default: now",
    )
    parser.add_argument(
        "--execute", action="store_true",
        help="apply changes (default is a dry-run preview)",
    )
    args = parser.parse_args()

    if not os.path.exists(args.db):
        print(f"error: database not found: {args.db}", file=sys.stderr)
        return 1

    con = sqlite3.connect(args.db, timeout=30)
    try:
        ensure_archived_columns(con)
        con.commit()

        print(f"db:     {os.path.abspath(args.db)}")
        print(f"cutoff: {args.cutoff} (UTC)")
        print()
        for label, n in preview(con, args.cutoff).items():
            print(f"  {label}: {n}")
        print()

        if not args.execute:
            print("dry-run only — re-run with --execute to apply")
            return 0

        archive(con, args.cutoff)
        print("archived.")

        busy, log_pages, ckpt_pages = checkpoint_wal(con)
        if busy:
            print(
                "warning: WAL checkpoint blocked (another process has the DB "
                "open) — close readers and re-run, or it will truncate on next "
                "clean app shutdown"
            )
        else:
            print(f"WAL checkpointed and truncated ({ckpt_pages}/{log_pages} pages)")

        remaining = preview(con, _now())
        leftover = sum(
            v for k, v in remaining.items()
            if "to archive" in k and isinstance(v, int)
        )
        print(f"verification: {leftover} unarchived rows remain before now")
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
