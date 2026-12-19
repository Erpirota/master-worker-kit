# Requirements Brief — template

```text
REQUIREMENTS BRIEF
Goal: <one sentence>
Users / callers: <who or what consumes this>

Functional requirements:
  R1. <observable behavior>
  R2. ...

Acceptance criteria (each with its check):
  A1. <statement>  -> check: <command | test name | manual observation>
  A2. ...

Constraints: <must keep / must not touch / must not add>
Non-goals: <explicitly out of scope>
Assumptions: <defaults taken without asking>
Open questions: <only real user decisions; empty if none>
```

# Weak → verifiable

| Weak | Verifiable |
|---|---|
| "Handle errors properly" | "Dividing by zero returns the message `Error: division by zero` and exit code 1; no traceback is printed" |
| "Make it fast" | "Importing the 10k-row sample completes in under 2 s on this machine (`python bench.py`)" |
| "Add tests" | "`pytest -q` passes; new tests cover the happy path, empty input and invalid input for `parse()`" |
| "Support login" | "POST /login with valid credentials returns 200 and a token; invalid credentials return 401; token expires after 30 min" |
| "Clean up the module" | "Public functions of `utils.py` keep their signatures; existing test suite passes unchanged" |

# Questions worth asking

Ask only when the answer changes the build and cannot be discovered or defaulted:
- behavior on a business rule (rounding, limits, who is allowed);
- compatibility that must be preserved (data formats, public API);
- an irreversible choice (schema, storage, external service).

Do not ask about: naming, file layout, test framework, or style when the project already shows a convention.
