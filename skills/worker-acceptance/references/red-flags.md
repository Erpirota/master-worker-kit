# Red flags in Worker output

Any of these blocks APPROVE until explained or fixed.

## Report vs reality
- A passing check relies on a test or script the Worker changed.
- The Worker committed or switched branches without being asked.
- An ignored file such as `.env` changed.
- Claimed test count differs from the Master's run.
- Files changed that the report does not list, or listed files that did not change.
- "Tests: PASS" with no test files added for new behavior.
- Status SUCCESS together with a non-empty "Needs Master Decision".

## Tests that prove nothing
- Tests with no assertions, or asserting only that no exception is raised.
- Tests skipped, marked xfail, deleted, or with expectations loosened to pass.
- The unit under test is mocked away, so the test checks the mock.
- Only the happy path covered when the criteria name error cases.

## Implementation shortcuts
- Outputs hard-coded to match the test inputs.
- Broad `except` / empty `catch` hiding the failure the criterion is about.
- Leftover debug prints, TODO stubs, commented-out code, temp files.
- Lint/type checks disabled or config relaxed to get a clean build.

## Scope and architecture
- New dependency the Master did not approve.
- Changed public interface, data model or directory structure outside the brief.
- Edits to files listed as out of scope.
- Extra abstraction layers, config systems or options nobody asked for.

## Safety
- Secrets or credentials written to files or logs.
- Destructive commands run (deletions, resets, migrations) not requested in the brief.
