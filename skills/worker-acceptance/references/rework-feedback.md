# Rework feedback — template

Send with `worker_execute` on the same Worker and session (`continue_session=True` or the same `conversation_id`). Only the gaps, with evidence. Do not resend the original brief.

```text
REWORK <n>
Accepted so far: <criteria that pass, one line>

Gaps:
1. <criterion id> - <what is wrong>
   Evidence: <command -> short output, or file:line>
   Expected: <the verifiable outcome>
2. ...

Keep unchanged: <what must not be touched while fixing>
Verify with: <commands>
Return: compact WORKER RESULT.
```

Also pass `purpose="rework"`, `round=<n>` and `parent_job_id=<previous job id>`. Repeat the `worktree`, `checks`, `model` and `effort` of the job you are correcting: nothing is inherited, and without `worktree` the rework edits the main checkout.

Rules:
- One rework message covers all known gaps; do not drip them one at a time.
- Quote the minimal failing output, not the whole log.
- State the expected outcome, not the patch. If the Master already knows the exact one-line fix, apply it directly instead of delegating.
- If the gap comes from an ambiguous brief, say so and fix the requirement, do not blame the implementation.
