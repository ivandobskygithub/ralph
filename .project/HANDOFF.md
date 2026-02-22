# Handoff

## Last Completed
ARB-009 — Async pipeline, producers/consumers, and main application loop. Created `PolymarketWSClient` (ws_client.py) with exponential backoff reconnect, `pipeline.py` with kambi_poller, polymarket_discovery_poller, signal_consumer, order_consumer, and updated `main.py` with full startup sequence including graceful shutdown. 20 new tests, 167 total passing.

## Files Changed
- src/arb/ws_client.py (new — PolymarketWSClient with reconnect)
- src/arb/pipeline.py (new — pollers, consumers, queue constants)
- src/arb/main.py (updated — full startup/shutdown sequence)
- tests/test_ws_client.py (new — 10 tests)
- tests/test_pipeline.py (new — 10 tests)
- .project/tasks/done/ARB-009.md (moved from tasks/)

## Context for Next Iteration
- venv is at `.venv/`, activate with `source .venv/Scripts/activate`
- Bash tool has issues with shell builtins — use absolute path: `D:/development/basketball/.venv/Scripts/python.exe`
- Task runner uses file-based state: `.md` = open, `.progress.md` = in-progress, `done/*.md` = done
- Next open task: ARB-010 (Test infrastructure — VCR.py config, conftest.py, fixture files)
- ARB-011, ARB-012, ARB-013 are blocked by ARB-010
- ARB-014 (end-to-end test) is blocked by ARB-009 (done) + ARB-011–013
- Pipeline uses asyncio.Queue with put_nowait + QueueFull logging for backpressure
- KambiClient is an async context manager (async with kambi_client)
- WebSocket tests use _FakeWS helper class for mocking async iteration
- All 167 tests passing, ruff lint clean

## Remaining Work
OPEN:
- ARB-010: Test infrastructure — VCR.py config, conftest.py, and fixture files
- ARB-011: Tests for PolymarketClient, KambiClient, and odds conversion (blocked by ARB-010)
- ARB-012: Tests for TeamRegistry and GameMatcher (blocked by ARB-010)
- ARB-013: Tests for SignalEngine and OrderManager (blocked by ARB-010)
- ARB-014: End-to-end pipeline test (blocked by ARB-009, ARB-011–013)

DONE:
- ARB-001: Project setup
- ARB-002: SQLite schema and StateStore
- ARB-003: Team Registry
- ARB-004: PolymarketClient and odds conversion
- ARB-005: KambiClient and Offering API
- ARB-006: GameMatcher — cross-platform alignment
- ARB-007: SignalEngine — arbitrage detection and signal generation
- ARB-008: OrderManager — py-clob-client order creation with dry-run mode
- ARB-009: Async pipeline, producers/consumers, and main application loop
