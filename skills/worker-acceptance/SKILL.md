---
name: worker-acceptance
description: Independently verify a WORKER RESULT returned by any Worker (Antigravity, Claude or Codex) before accepting it, and issue a verdict - APPROVE, REWORK, BLOCKED or NEEDS_MASTER_DECISION. Use every time a worker_execute job ends, including when it reports SUCCESS. For generic review of a diff or PR with no Worker involved, use the built-in code-review instead.
---

# Worker Acceptance (Master quality gate)

A WORKER RESULT is a claim. Acceptance is based on evidence the Master collects itself.

## Procedure

1. **Parse the claim**: status, files changed, test counts, open decisions. A missing or malformed block means nothing is verified yet. The bridge envelope `Status` mirrors the Worker's `Status:` line; `NOT_DECLARED` means the turn ended without a result block, often half-way: send it back to the same session to finish; a `Transport` line means the Worker's CLI itself reported an error, so check the work was not cut short.
   **If `State` is `TIMED_OUT`, `CANCELLED`, `CRASHED` or `WORKER_FAILED`**, files may be half-written: only plans are rolled back, never an execute. Look at `git status` and `git diff --stat` first, then choose: resume the session to finish, or undo the partial edits. Undo only what this job changed; if the tree was not clean before, ask the user.
2. **Check scope.** Compare the bridge's Observed Changes with the brief and the Worker's claim. Check Git status and the diff or inspect files directly for gaps in the scan. Unexpected files, removed tests, or touched out-of-scope paths are findings.
3. **Verify each criterion.** Run the brief's commands and compare results with the baseline and claim. A bridge check can replace an identical rerun only if the Master chose that exact command, the output shows the expected test count, the diff confirms no test, test configuration or underlying script was weakened, and the check covers the criterion. Green checks alone never mean APPROVE.
4. **Read the diff, not the files**: check each acceptance criterion, then test quality and the red flags in `references/red-flags.md`. For a large or risky diff use the built-in `/code-review`; for auth, input handling or secrets also `/security-review`. Do not re-implement those reviews here.
5. **Architecture drift**: if the Master fixed boundaries, interfaces or dependencies, confirm they held (`architecture-review`, post-implementation part).
6. **Fill the criteria matrix** and decide.

## Work done in a worktree

- Inspect it with `git -C "<worktree>" status` and `git -C "<worktree>" diff <base>`; the result gives both. `diff` does not show untracked files. Also run `git status` in the main checkout: writes outside the worktree are not reported.
- A failing check can come from a dependency or `.env` that is not in the worktree. A passing one can have tested the main checkout if the package is installed in editable mode.
- After APPROVE, commit in the worktree, then merge one branch at a time into the main checkout and run the full suite again on the merged result before the next merge.
- Remove the worktree only when the user agrees or it was yours to throw away, with these commands from the main checkout and never with `--force`:
  1. `worker_jobs(state="RUNNING", working_dir="<Directory of its jobs>")` lists nothing;
  2. `git -C "<worktree>" status --porcelain --ignored` shows nothing worth keeping: step 3 deletes ignored files (`!!`) such as `.env` without a warning;
  3. `git worktree remove "<worktree>"`;
  4. `git branch -d worker/<name>`.

## Verdict

| Verdict | When | Next action |
|---|---|---|
| APPROVE | The Master verified every criterion under step 3 and found no red flags | Report to the user |
| REWORK | A fixable gap: failing or missing criterion, weak tests, scope violation | Feedback on the same session, see `references/rework-feedback.md` |
| BLOCKED | External dependency, permission or resource missing | Report to the user with what is needed |
| NEEDS_MASTER_DECISION | An architectural or requirement choice is open | Decide (ask the user only for business choices), then re-delegate |

A Worker `SUCCESS` that the Master cannot reproduce is REWORK, not APPROVE.
After 2 rework rounds on the same gap, stop: change the approach, take the fix over, or escalate to the user.

## Record

```text
ACCEPTANCE
Verdict: APPROVE | REWORK | BLOCKED | NEEDS_MASTER_DECISION
Verified by Master: <commands run -> result>
Criteria: A1 pass | A2 fail (<evidence>) | ...
Findings: <only what matters>
```

## Context discipline

Quiet test flags, `--stat` before any full diff, targeted reads of changed hunks only, and reuse results only under step 3.
