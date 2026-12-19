---
name: architecture-review
description: Master-side critique of an architecture or technical decision - before delegating (is this the simplest design that meets the requirements, and is it consistent with the existing project?) and after the Worker delivers (did the implementation keep the decided structure?). Use for new modules, new dependencies, data-model or interface changes, and cross-module refactors. Not for single-file changes.
---

# Architecture Review (Master)

The Master owns architecture decisions; the Worker implements inside them. This skill reviews decisions, it does not restate generic layering rules (the Worker has its own implementation guidelines).

## Before implementation

1. **Fit to requirements**: every component maps to a stated requirement. Anything that maps to none is removed.
2. **Simplest viable design**: name the simpler alternative and say why it is not enough. If there is no answer, take the simpler one.
3. **Consistency**: follow the stack, structure and conventions already in the project. A deviation needs a reason tied to a requirement.
4. **Cost of each new dependency or pattern**: what it replaces, what it adds to maintain, how hard it is to undo.
5. **Reversibility**: flag decisions that are expensive to change later (data model, public interface, storage, external service). These get the most scrutiny and, if they are business choices, go to the user.
6. **Testability**: the design can be verified with commands the Master can run.

Outcome: `PROCEED`, `SIMPLIFY` (state what to cut), or `DECIDE` (open choice, with options and a recommendation).

Record only decisions that constrain the Worker, and put them in the task brief:

```text
DECISION: <what>
Why: <requirement it serves>
Rejected: <alternative> - <reason>
Constraint for Worker: <boundary / interface / dependency rule>
```

## After implementation

Check drift with targeted searches, not full reads:
- dependency manifest diff: anything added that was not approved;
- imports across the decided boundaries;
- public interfaces and data model against the recorded decisions;
- new abstraction layers, config or options with no requirement behind them.

Drift is a finding for `worker-acceptance` (usually REWORK). If the Worker's deviation is better than the original decision, accept it explicitly and update the decision.

Detailed prompts: `references/checklist.md`.
