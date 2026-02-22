# Handoff

## Last Completed
ARB-013 — Tests for SignalEngine and OrderManager. Tests were already implemented by a prior iteration (26 signal engine tests covering compute_edge, check_arb, compute_severity, is_actionable, SignalEngine.evaluate(), and check_stale_line; 14 order manager tests covering validation, dry-run, live mode, failure handling, and build_clob_client). Fixed unused `Signal` import lint error in test_signal_engine.py. All 239 tests passing, lint clean on modified files.

## Files Changed
- tests/test_signal_engine.py (lint fix — removed unused `Signal` import)
- .project/tasks/done/ARB-013.md (moved from tasks/)

## Context for Next Iteration
- venv is at `.venv/`, activate with `source .venv/Scripts/activate`
- Bash tool has issues with shell builtins — use absolute path: `D:/development/basketball/.venv/Scripts/python.exe`
- Task runner uses file-based state: `.md` = open, `.progress.md` = in-progress, `done/*.md` = done
- ARB-014 is now unblocked (was blocked by ARB-013)
- The sample_polymarket_event fixture uses `startTime` but `parse_event()` looks for `startDate`/`start_time`, so `start_time` will be `None` after parsing — must inject manually for integration tests
- The fixture markets lack `conditionId`, which maps to `condition_id` (NOT NULL in schema) — must backfill for DB-touching tests
- "GS Warriors" does NOT resolve in the registry (only "GSW Warriors" does) — the registry does exact-match lookup, not partial
- All 239 tests passing, lint clean on modified files
- There are pre-existing lint warnings in test_pipeline.py and test_ws_client.py (unused imports) — not part of ARB-013 scope

## Remaining Work
OPEN:
- ARB-014: End-to-end pipeline test

DONE:
- ARB-001 through ARB-013 all complete
