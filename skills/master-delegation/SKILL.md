---
name: master-delegation
description: Decide what the Master does directly versus delegates to a Worker (Antigravity, Claude or Codex), and write one complete self-contained task for worker_plan / worker_execute. Use before calling any worker_ tool of the master-worker MCP server, or when choosing a Worker, sizing or splitting work. Complements the Master-Worker loop in the global instructions; does not replace it.
---

# Master Delegation

The loop itself (ANALYZE → PLAN → REVIEW → EXECUTE → REVIEW → APPROVE/REWORK) and the MCP tools are defined in the user's global instructions (CLAUDE.md, AGENTS.md or GEMINI.md). This skill only covers the decisions inside it: **what to delegate**, **to which Worker** and **how to brief it**.

If the current turn was itself started by a Master (the prompt says you are the Worker), this skill does not apply: do the work, never delegate it again.

## Direct or delegate

Master does directly:
- read-only analysis, requirements, architecture and technical decisions;
- review and acceptance of Worker output;
- irreversible operations (destructive migrations, deploys, deletions) and anything about secrets or permissions;
- an edit so small that writing the brief costs more than the edit (a few lines, one file, no tests to write).

Delegate to the Worker:
- implementation together with its tests, build and self-repair, as one unit.

## Which Worker

`worker` is `antigravity`, `claude` or `codex`.
- Use the one the user named, else the default in the global instructions. If neither exists, call `worker_status` and ask the user once.
- Prefer a Worker from a different vendor than the Master: a second model is less likely to repeat the Master's blind spots.
- Each Worker uses its own account and limits. Do not switch Worker because of a failure without telling the user.
- If writes must stay inside the project, use `codex` with `use_sandbox=True`: it is the only one that can enforce it.
- Sessions belong to one Worker. Changing Worker means a new session and a full brief.

## Sizing a task

One task = one coherent outcome the Master can verify independently.

Split only when:
- the parts have separate verification boundaries and no shared design;
- a Master decision is needed between the parts;
- the work will not fit the Worker turn timeout (default 900 s; raise `timeout_seconds` before splitting).

Never split by file or by step (create file → add function → write test → run test). If several delegations are unavoidable, use `project-planning`.

## The brief

The Worker does not share the Master's context. A brief must stand alone: goal, relevant paths, decisions already taken, scope in/out, constraints, acceptance criteria with their commands, verification to run, and the return format. Template: `references/task-brief.md`.

List acceptance commands in the brief and pass them as `checks` to `worker_execute`, one non-interactive command per entry. The bridge runs them with the user's full rights, outside any sandbox: never pass commands that modify files, and leave `checks` out with `use_sandbox=True`.

Before sending, note the baseline (current test result, `git status` if a repo) so acceptance can compare.

## Worktrees

Pass `worktree="<short-name>"` to `worker_plan` and `worker_execute` when several jobs must run on one Git repository at once, or when the work may be thrown away. For a single job on a clean checkout leave it out.

- `working_dir` stays the project path. Use the same name for plan, execute and rework: the session belongs to the worktree.
- Commit or stash first: tracked files with uncommitted changes block the creation. Create the worktrees before starting a job on the main checkout, which would change it.
- Dependencies, virtual environments and `.env` are not in the worktree. Read the "Not in the worktree" line and put a SETUP line in the brief that says how to get what the task needs.
- `.git`, ports, databases and caches stay shared: give parallel jobs different ports and databases.
- A worktree separates changes, it does not confine the Worker. For that use `codex` with `use_sandbox=True`.

## Sessions

- Always pass `working_dir` as an absolute path. While a plan runs, nobody should edit that directory: every change in it is reverted.
- `worker_plan` first for anything non-trivial, then `worker_execute` on the same Worker with `continue_session=True` so the Worker keeps the analysis.
- Label every `worker_execute`: `purpose` (feature, bugfix, refactor), `round=0`, and `milestone` if there is one. `worker_status` uses `round` to show how often each Worker needed rework.
- Rework goes to the same session / `conversation_id` with targeted feedback, not a new full brief.
- A resumed session does not inherit `model` or `effort` from the earlier job: repeat them in every call, also from plan to execute.
- Pass `model` or `effort` only when the user asked for one or their instructions name one: it changes the cost.

## Context discipline

- Put paths and decisions in the brief instead of pasting file contents.
- Ask for the compact WORKER RESULT; request logs only for a blocking failure.
- After the Worker returns, do not re-read whole files: go to `worker-acceptance`.
