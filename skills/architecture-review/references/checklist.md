# Architecture review — detailed prompts

Use the parts that apply. Skip the rest.

## Overengineering signals
- An abstraction, interface or plugin point with a single implementation.
- Configuration for values that never vary.
- A service, queue, cache or database introduced for a load nobody measured.
- Layers that only forward calls.
- A framework where the standard library covers the need.
- Generic "future-proofing" not linked to a requirement.

## Underengineering signals
- Business rules mixed into I/O or UI code where they cannot be tested.
- The same rule duplicated in several places that must stay in sync.
- No defined boundary for something that will be touched by several milestones.
- Data shape left implicit when multiple modules depend on it.

## Incoherent decisions
- Two libraries for the same job.
- A pattern that contradicts the one used elsewhere in the project.
- A constraint in the brief that the chosen design cannot satisfy.
- A decision taken by default by the Worker that the Master never made.

## Questions for a new dependency
- What exactly does it replace, and how many lines would the alternative be?
- Is it maintained, and what does it pull in transitively?
- What breaks if it is removed later?

## Questions for a data-model or interface change
- Who else reads or writes this?
- Is existing data or are existing callers affected, and is a migration needed?
- Is the migration reversible? If not, the Master runs it, not the Worker.

## Post-implementation drift checks
- Diff of the dependency manifest (requirements.txt, pyproject.toml, package.json, ...).
- Grep for imports that cross a decided boundary.
- Compare signatures of public functions/endpoints with the decision record.
- List new top-level files and directories and match each to the plan.
