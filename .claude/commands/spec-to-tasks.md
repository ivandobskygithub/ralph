# Spec to Tasks

Read `.project/SPEC.md` and decompose it into individual task files in `.project/tasks/`.

## Task File Format

Each task is a markdown file with YAML frontmatter:

```
---
id: PREFIX-NNN
priority: N
complexity: s|m|l
depends: [PREFIX-001, PREFIX-002]
---
# Task title

Description with enough context for a fresh agent (no prior context from other tasks).

## Acceptance Criteria

- [ ] Specific, verifiable criterion
- [ ] Another criterion
- [ ] Quality checks pass
```

## Naming Convention

- Derive a short prefix from the spec topic (e.g., AUTH, API, UI, DATA — 2-5 chars)
- Number sequentially: PREFIX-001, PREFIX-002, etc.
- Filename matches the ID: `PREFIX-001.md`

## Decomposition Rules

1. **One task = one iteration.** Each task must be completable in a single context window by an agent with no memory of previous tasks.
2. **Dependency order:** schema/data first, then backend logic, then UI. A task must never depend on a higher-numbered task.
3. **Size guide:**
   - `s` (small): < 50 lines changed
   - `m` (medium): < 200 lines changed
   - `l` (large): < 500 lines changed — consider splitting
4. **Self-contained descriptions.** The agent reading this task has zero prior context. Include file paths, function names, and enough detail to implement without guessing.
5. **Verifiable acceptance criteria.** Not "works correctly" — instead "GET /api/users returns 200 with JSON array". Every task should include "Quality checks pass" (lint/typecheck/test as appropriate).
6. **Don't over-decompose.** If something is naturally one change (add a column + update the query that uses it), keep it as one task.

## Process

1. Read `.project/SPEC.md`
2. Identify the logical units of work
3. Order by dependency (what must exist before what?)
4. Write each task as `.project/tasks/PREFIX-NNN.md`
5. Print a summary showing all tasks, their priorities, dependencies, and complexity

## Output Summary Format

After generating tasks, print:

```
Tasks generated:
  1. PREFIX-001 (s) — Title
  2. PREFIX-002 (m) — Title [depends: PREFIX-001]
  3. PREFIX-003 (m) — Title [depends: PREFIX-001]
  4. PREFIX-004 (l) — Title [depends: PREFIX-002, PREFIX-003]

Dependency graph:
  PREFIX-001 -> PREFIX-002 -> PREFIX-004
  PREFIX-001 -> PREFIX-003 -> PREFIX-004
```

Do NOT start the loop or implement any tasks. Just generate the task files and show the summary.
