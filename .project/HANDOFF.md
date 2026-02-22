# Handoff

## Last Completed
ARB-006 — GameMatcher with cross-platform event and market alignment. Created `GameMatcher` class with helpers: `utc_to_et_date()` (UTC→ET date), `make_game_key()` (composite key with sorted teams), `extract_poly_teams()`/`extract_kambi_teams()` (team extraction via registry), `align_markets()` (type+line matching), and `match_and_persist()` (inner-join + DB upsert). 20 new tests, 107 total passing.

## Files Changed
- src/arb/matcher.py (new — GameMatcher class + helper functions)
- tests/test_matcher.py (new — 20 tests)
- .project/tasks/done/ARB-006.md (moved from tasks/)

## Context for Next Iteration
- venv is at `.venv/`, activate with `source .venv/Scripts/activate`
- Bash tool has issues with shell builtins — use absolute path: `D:/development/basketball/.venv/Scripts/python.exe`
- Task runner uses file-based state: `.md` = open, `.progress.md` = in-progress, `done/*.md` = done
- Next open tasks: ARB-007 (SignalEngine) and ARB-010 (Test infrastructure) — both independent
- GameMatcher uses schema columns: `polymarket_event_id`, `polymarket_event_slug`, `kambi_event_id`, `home_team_canonical`, `away_team_canonical`, `game_start_time` (must match schema.sql exactly)
- respx is used for mocking httpx in tests
- Store's `upsert_market`/`upsert_token` accept arbitrary **fields kwargs mapped to column names

## Remaining Work
IN PROGRESS: (none)

OPEN:
- ARB-007: SignalEngine — arbitrage detection and signal generation
- ARB-008: OrderManager (blocked by ARB-007)
- ARB-009: Async pipeline (blocked by ARB-004-008)
- ARB-010: Test infrastructure — VCR.py config, conftest.py
- ARB-011 through ARB-014: Various test tasks (blocked)

DONE:
- ARB-001: Project setup
- ARB-002: SQLite schema and StateStore
- ARB-003: Team Registry
- ARB-004: PolymarketClient and odds conversion
- ARB-005: KambiClient and Offering API
- ARB-006: GameMatcher — cross-platform alignment
