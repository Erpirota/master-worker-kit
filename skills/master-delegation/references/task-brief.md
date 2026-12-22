# Worker task brief — template

List acceptance commands in the brief and pass them as `checks` to `worker_execute`, one non-interactive command per entry. Never pass commands that modify files.

Pass this as the `task` argument. Keep it as short as completeness allows.

```text
GOAL
<one or two sentences: the outcome, not the steps>

CONTEXT
- Project: <what it is, stack, how tests/build are run>
- Relevant paths: <files/dirs to read or change>
- Decisions already taken by Master: <architecture, libraries, interfaces, naming>

SETUP (only with worktree)
- <how to get what the worktree lacks: install command, test configuration, own port or database>

SCOPE
- In: <what to implement, including tests>
- Out: <what must not be changed or added>

CONSTRAINTS
- <no new dependencies | keep public API | do not touch X | ...>

ACCEPTANCE CRITERIA
- A1. <statement> -> check: <command>
- A2. ...

VERIFICATION YOU MUST RUN
- <test command>, <build/lint command>
- Fix failures autonomously (up to 3 attempts) before reporting.

RETURN
The compact WORKER RESULT block (Status, Files changed, Tests, Build, Errors,
Summary, Needs Master Decision). No raw logs unless Status is not SUCCESS.
If a decision outside this brief is required, stop and return
NEEDS_MASTER_DECISION with the options.
```

# Plan request (worker_plan)

```text
GOAL
<the outcome to plan for>

CONTEXT
<relevant paths, constraints, decisions already taken>
```

The bridge already asks for a read-only answer of at most 30 lines: files, approach, risks, open decisions. Do not repeat or change the format here.

Review the plan against the requirements and the architecture decisions before executing. Correct it in the execute brief rather than running a second plan round, unless the plan missed the point.

# Anti-patterns

- Brief that says "as discussed" or relies on Master-side context.
- Steps instead of an outcome ("create file X, then add function Y").
- No acceptance commands, so SUCCESS cannot be checked.
- Leaving an architectural choice implicit and hoping the Worker picks the intended one.
- Delegating a destructive or irreversible operation.
