# Changelog

Versions follow [Semantic Versioning](https://semver.org).

## Unreleased

After every execution job, the bridge now checks the project folder itself and reports which files were really created, modified or deleted while the job ran, alongside the Worker's own claim. Git-ignored changes and any branch or commit movement are shown separately, and hidden control characters or line breaks in file names and claims are made visible. The job ledger also records the number of non-ignored files changed by each execution job.

## 1.0.0 - 2026-12-19

First release.

- MCP bridge for Windows that runs Antigravity, Claude Code or Codex as a Worker, in persistent background jobs.
- Five skills for the Master: requirements, architecture review, planning, delegation and acceptance.
- One job per directory, with separate sessions for each Worker.
- Planning turns are rolled back. The reverted files are kept.
- Protection against a Worker that delegates again.
- Statistics per Worker: claimed success, rework rounds, time and tokens.

Known limits: Windows only, tested on Python 3.14 only, and `use_sandbox` works only with Codex.
