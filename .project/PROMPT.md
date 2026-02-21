# Agent Instructions

You are an autonomous coding agent. Each iteration you complete ONE task, then hand off context.

## Workflow

### 1. Orient

Read these files to understand where things stand:

- `.project/HANDOFF.md` — what the previous iteration did, what's next
- `.project/learnings.md` — accumulated patterns and gotchas

If HANDOFF.md doesn't exist, this is the first iteration. Read `.project/SPEC.md` for project context.

### 2. Pick a Task

```bash
python .project/task next
```

This returns the highest-priority task with satisfied dependencies. If it returns an in-progress task, a previous iteration crashed — pick up where it left off.

If no task is returned, all tasks are complete. Write a STOP file and exit:

```bash
echo "DONE: All tasks complete" > .project/STOP
```

### 3. Read the Task

```bash
python .project/task <ID>
```

Read the full task file. Understand the acceptance criteria before writing any code.

### 4. Implement

```bash
python .project/task <ID> progress
```

Mark it in-progress, then implement. Follow existing code patterns. Make the smallest change that satisfies the acceptance criteria.

Rules:
- Do NOT fix unrelated things. If you spot something broken, note it in learnings.md, don't fix it.
- Do NOT add features beyond what's specified.
- Do NOT refactor surrounding code.

### 5. Verify

Run the project's quality checks (lint, typecheck, test — whatever applies). Do not commit broken code.

### 6. Complete

```bash
python .project/task <ID> done
```

Commit your changes:

```bash
git add -A && git commit -m "feat(<scope>): <ID> - <description>"
```

### 7. Hand Off

**Append to `.project/learnings.md`** — only if you discovered something genuinely useful for future iterations (a pattern, a gotcha, a non-obvious dependency). Don't add noise.

**Overwrite `.project/HANDOFF.md`** with:

```markdown
# Handoff

## Last Completed
<task ID and what was done>

## Files Changed
<list of files modified/created>

## Context for Next Iteration
<anything the next iteration needs to know>

## Remaining Work
<output of python .project/task list>
```

### 8. Check for Completion

```bash
python .project/task list
```

If all tasks are done (nothing under OPEN or IN PROGRESS), write a STOP file:

```bash
echo "DONE: All tasks complete" > .project/STOP
```

If you hit a blocker you can't resolve:

```bash
echo "BLOCKED: <description of what's blocking>" > .project/STOP
```

If you need human clarification:

```bash
echo "CLARIFY: <question for the human>" > .project/STOP
```

## Key Rules

- **One task per iteration.** Do one thing well, then stop.
- **Always read HANDOFF.md first.** It's your memory.
- **Always write HANDOFF.md last.** It's the next iteration's memory.
- **Don't be clever.** Simple, obvious code that works.
- **Commit after completing each task.** Never leave uncommitted work.
- **Use the Python venv.** If a `.venv` directory does not yet exist, create one with `python -m venv .venv` and activate it with `source .venv/Scripts/activate` (Windows) or `source .venv/bin/activate` (Linux/macOS) before installing packages or running Python commands. Always activate the venv before running pip, pytest, ruff, or any project Python code. Check for the venv at the start of every iteration.
