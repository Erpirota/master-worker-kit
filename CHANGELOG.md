# Changelog

Versions follow [Semantic Versioning](https://semver.org).

## 1.0.0 - 2026-12-19

First release.

- MCP bridge for Windows that runs Antigravity, Claude Code or Codex as a Worker, in persistent background jobs.
- Five skills for the Master: requirements, architecture review, planning, delegation and acceptance.
- One job per directory, with separate sessions for each Worker.
- Planning turns are rolled back. The reverted files are kept.
- Protection against a Worker that delegates again.
- Statistics per Worker: claimed success, rework rounds, time and tokens.

Known limits: Windows only, tested on Python 3.14 only, and `use_sandbox` works only with Codex.
