---
name: project-planning
description: Plan a large project as ordered milestones for sequential delegation to a Worker - dependencies, implementation order, per-milestone completion criteria and regression gates. Use when the work cannot fit one coherent Worker task (several subsystems, or more than one delegation needed). Skip for anything a single task brief covers.
---

# Project Planning (Master)

Produces the sequence of Worker tasks for a project too large for one delegation. Each milestone then goes through the normal loop from the global instructions: brief (`master-delegation`) → execute → `worker-acceptance`.

## Procedure

1. **Inputs**: a Requirements Brief (`requirements-analysis`) and the architecture decisions (`architecture-review`). Do not plan on unstated requirements.
2. **Cut milestones as working increments**: after each one the project builds, its tests pass, and something new is verifiable. Avoid horizontal milestones ("all models", "all tests") that leave nothing runnable.
3. **Order** by dependency first, then by risk: the uncertain or foundational piece goes early, while changing course is cheap.
4. **Size** each milestone to one Worker task. Too big for one turn → split along a verification boundary. Trivially small → merge with its neighbor.
5. **Give each milestone** a goal, deliverables, acceptance criteria with commands, and what it depends on.
6. **Regression gate**: at every acceptance the Master re-runs the full suite, not only the new tests. The passing count never drops from the previous milestone; a drop is REWORK before moving on.
7. **Mark Master-only steps** (irreversible operations, decisions awaiting the user) as their own entries, not hidden inside Worker tasks.

Template: `references/plan-template.md`.

## Running the plan

- One milestone in flight at a time unless two are independent in files and in verification.
- The bridge runs one job per directory, parents and children included. Parallel milestones on one Git repository each need their own `worktree` name (see `master-delegation`); otherwise use sibling directories that do not contain each other. Each can use a different Worker. Start them from the same committed baseline. Commit and merge them one at a time, with the full regression gate on the merged result after each merge.
- Do not start milestone N+1 on a milestone N that is not APPROVED.
- Carry forward between milestones only: decisions, the current baseline (test count, build state), and open issues. Not the transcripts.
- Replan when an acceptance reveals a wrong assumption; update the remaining milestones instead of patching around it.
- Keep the plan in the conversation. Write it to a file in the project only if the work spans sessions or the user asks.
