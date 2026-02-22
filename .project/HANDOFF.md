# Handoff

## Last Completed
ARB-002 — SQLite schema and StateStore persistence layer. Created `schema.sql` with all 6 tables (markets, tokens, price_snapshots, game_states, signals, orders), indexes, WAL/FK pragmas, and a UNIQUE constraint on tokens(market_id, polymarket_market_id) for upserts. Implemented async `StateStore` class with typed CRUD for all tables, plus `is_fresh()` data freshness helper. 11 passing tests.

## Files Changed
- src/arb/schema.sql (new — full database schema)
- src/arb/store.py (new — StateStore class + is_fresh())
- tests/test_store.py (new — 11 async tests for all CRUD operations)
- .project/tasks/done/ARB-002.md (moved from tasks/)

## Context for Next Iteration
- venv is at `.venv/`, activate with `source .venv/Scripts/activate`
- Bash tool has issues with shell builtins (echo, etc.) — use absolute path to Python: `D:/development/basketball/.venv/Scripts/python.exe -m pytest ...` instead of `python -m uv run pytest`
- Task runner uses file-based state (not frontmatter): `.md` = open, `.progress.md` = in-progress, `done/*.md` = done. Use `python .project/task ARB-XXX done` to complete tasks.
- `python -m ruff check` for linting
- `is_fresh()` uses UTC-aware datetimes; SQLite stores times as `datetime('now')` (UTC without timezone)

## Remaining Work
IN PROGRESS: (none)

OPEN:
- ARB-003: Team Registry — NBA canonical alias mapping
- ARB-004: PolymarketClient — Gamma API and CLOB REST
- ARB-005: KambiClient — Offering API REST
- ARB-010: Test infrastructure — VCR.py config, conftest.py

BLOCKED:
- ARB-006 through ARB-009, ARB-011 through ARB-014 (various deps)
