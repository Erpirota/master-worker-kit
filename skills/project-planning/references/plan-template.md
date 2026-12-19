# Project plan — template

```text
PROJECT PLAN: <name>
Goal: <one sentence>
Architecture decisions: <the few that constrain every milestone>
Baseline: <tests passing now, build state>

M1. <name>                                   owner: Worker
  Goal: <working increment>
  Deliverables: <modules, tests>
  Acceptance: <criterion -> command>
  Depends on: -
  Risk: <low | medium | high - why>

M2. <name>                                   owner: Worker
  ...
  Depends on: M1

D1. <decision or irreversible step>          owner: Master | User
  Needed before: M3

Regression gate (every milestone): <full suite command>; passing count >= previous.
Done when: <project-level completion criteria>
```

# Status line (update after each acceptance)

```text
M1 APPROVED (24 tests) | M2 REWORK 1 | M3 pending | D1 open
```

# Cutting milestones — examples

Poor (horizontal, nothing runnable until the end):
1. All database models  2. All API endpoints  3. All UI  4. All tests

Better (each step runs and is verifiable):
1. Skeleton + one end-to-end path (create and list one entity) with tests
2. Remaining entity operations + validation, tests
3. Authentication on the existing endpoints, tests
4. Reporting/export feature, tests

# Regression handling

- A previously passing test fails after a milestone: REWORK on that milestone, with the failing test as evidence.
- A test was changed to pass: check whether the requirement really changed. If not, it is a red flag (see `worker-acceptance`).
- A regression found late: fix it in its own small task before continuing; do not fold it into the next milestone.
