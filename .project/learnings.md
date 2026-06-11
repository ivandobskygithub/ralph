# Learnings

Patterns and gotchas discovered during implementation.

## Windows environment
- `uv` is installed as a pip package, invoked via `python -m uv` (not bare `uv`)
- Python task runner has encoding issues with Unicode characters (e.g. ≥) on Windows cp1252 console — read task files directly with Read tool instead of `python .project/task <ID>`
- hatchling build-backend is `hatchling.build`, NOT `hatchling.backends`

## Bash tool workaround
- Shell builtins (`echo`, `printf`, etc.) may fail with exit code 1 in some sessions
- Workaround: use absolute path to Python executable for all commands: `D:/development/basketball/.venv/Scripts/python.exe -m pytest ...`
- `cd D:/development/basketball && D:/development/basketball/.venv/Scripts/python.exe ...` works reliably

## Task runner
- File-based state (NOT frontmatter): `.md` = open, `.progress.md` = in-progress, `done/*.md` = done
- Use `python .project/task ARB-XXX done` to complete (moves file to `done/`)
- Do NOT edit frontmatter `status` field — the runner ignores it

## Test fixtures
- `sample_polymarket_event.json` uses `startTime` but `parse_event()` looks for `startDate`/`start_time` — `start_time` will be `None` after parsing; inject manually for integration tests
- Fixture markets lack `conditionId` — maps to `condition_id` (NOT NULL in tokens table); backfill for DB-touching tests
- "GS Warriors" does NOT resolve in registry (only "GSW Warriors") — registry does exact-match lookup on full string

## Project setup
- Project uses `uv` with hatchling build system, src layout (`src/arb/`)
- Entry point: `basketball-arb = "arb.main:main_sync"`
- Dev deps are in `[dependency-groups] dev`
- `uv sync --all-groups` installs everything including dev deps
