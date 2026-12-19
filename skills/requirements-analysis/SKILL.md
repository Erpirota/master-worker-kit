---
name: requirements-analysis
description: Turn a vague or underspecified build/change request into verifiable requirements and acceptance criteria, before any design or delegation to a Worker. Use when a request lacks scope, inputs/outputs, constraints, or a testable definition of done. Skip when the request is already precise or trivial.
---

# Requirements Analysis (Master)

Goal: a short list of requirements where each one can be checked by a command, a test, or an observable behavior. This is not a PRD.

## Procedure

1. **Restate** the goal in one sentence: who needs what, and what observable outcome proves it works.
2. **Discover before asking.** Anything the project can answer (stack, conventions, existing modules, test runner) is found with targeted search, not asked to the user.
3. **Classify each unknown**:
   - discoverable in the project → look it up;
   - has a conventional default → assume it and state the assumption;
   - a real user/business decision → ask. One batched round, only questions whose answer changes what gets built.
4. **Write requirements** as checkable statements. Reject wording like "robust", "fast", "user friendly" unless tied to a measurable check.
5. **State non-goals and constraints** explicitly (files not to touch, dependencies not to add, compatibility to keep).
6. **Emit the Requirements Brief** using `references/brief-template.md`.

## Sizing

- Small change: 3–7 acceptance criteria, no questions unless blocking.
- Large project: requirements grouped by capability; hand off to `project-planning`.

## Hand-off

The acceptance criteria are reused verbatim twice: in the Worker task (`master-delegation`) and as the checklist in `worker-acceptance`. Write them once, keep them stable.

See `references/brief-template.md` for the template and for weak → verifiable rewrites.
