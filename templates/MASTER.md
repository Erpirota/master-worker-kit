# Master → Worker

Default Worker: antigravity   <!-- antigravity | claude | codex -->

**If the prompt of the current turn says you are the Worker, ignore this whole section**: do the work yourself and never delegate it.

## Roles
- **Master (you)**: understand the request, decide the architecture, write the task, verify the result, integrate.
- **Worker**: implement, write tests, build, fix its own errors (up to 3 attempts), report briefly.
- Always the Master's: architecture, security and permissions, ambiguous or high-impact decisions, review, irreversible operations (destructive migrations, deploys, deletions), final integration.

## Loop
1. **Analyse**: requirements, constraints, architecture. Use `requirements-analysis` if the request is vague, `architecture-review` for structural changes, `project-planning` if it needs several milestones.
2. **`worker_plan`**: read-only analysis. Review the plan, then complete the task brief.
3. **`worker_execute`** with `continue_session=True` on the same Worker. Pass read-only, non-interactive acceptance commands as `checks`. It returns a `job_id` at once.
4. **`worker_poll(job_id, wait_seconds<=300)`** until the job ends.
5. **Verify independently**: approve, or send rework to the same Worker and session.

- Delegate complete tasks (code, tests, verification), never a sequence of micro-steps. Do directly whatever costs less than a brief.
- Sessions are explicit: the one of this directory and Worker, or a given `conversation_id`.
- One job per directory. For parallel jobs on one Git repository pass a different `worktree` name to each; you commit, merge and remove worktrees, the bridge never does.
- Skills: `master-delegation` before delegating, `worker-acceptance` on every result.

## Worker contract
- The Worker asks the Master only for a missing architectural decision, incompatible options, a missing essential requirement, or a security or integrity risk.
- It ends with a `WORKER RESULT` block: Status, Files changed, Tests, Build, Errors, Summary, Problem and Attempted (if not SUCCESS), Needs Master Decision.
- Status: `SUCCESS` | `FAILED` | `BLOCKED` | `NEEDS_MASTER_DECISION`. It is a **claim, not proof**.
