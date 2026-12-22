# Changelog

Versions follow [Semantic Versioning](https://semver.org).

## Unreleased

You can now ask the bridge to run verification commands after the Worker finishes. The report shows which commands passed and the last lines of output. Cancelling checks keeps the Worker's answer.

Fixed a bug in 1.0.0 where a lone UTF-16 surrogate in the Worker's answer could mark a completed job as crashed.

Security fix: when `claude.exe` or `codex.exe` was not directly on the PATH, as with an npm installation, 1.0.0 looked in the current directory first and could run a program of that name placed in a project. The bridge now searches absolute PATH folders only.

Fixed a bug in 1.0.0 where a runner that was killed at the moment it started the Worker could leave a suspended process behind.

After every execution job, the bridge now checks the project folder itself and reports which files were really created, modified or deleted while the job ran, alongside the Worker's own claim. Git-ignored changes and any branch or commit movement are shown separately, and hidden control characters or line breaks in file names and claims are made visible. The job ledger also records the number of non-ignored files changed by each execution job.

You can now choose the model and the reasoning effort of a job or a plan (`model` and `effort`, or `--model` and `--effort` from a terminal). The report shows what was requested next to the models the CLI says it used, which only Claude reports, and Claude's warning when it does not know the effort. Without them the CLI decides, as before.

Jobs can now run in their own Git worktree: pass `worktree="name"` to `worker_plan` and `worker_execute`, or `--worktree name` on the CLI. Several jobs can then work on one repository at the same time, each on its own branch and outside your checkout. The bridge never commits, merges or removes a worktree.

There is now an installer: `python install.py`. It sets up the skills, the instructions and the bridge for every client it finds, shows its plan first, asks before replacing anything of yours and keeps a backup.

The bridge now works from a Python virtual environment. Before, its jobs could not start there.

After an update, restart the client: until then it keeps using the old version of the bridge.

## 1.0.0 - 2026-12-19

First release.

- MCP bridge for Windows that runs Antigravity, Claude Code or Codex as a Worker, in persistent background jobs.
- Five skills for the Master: requirements, architecture review, planning, delegation and acceptance.
- One job per directory, with separate sessions for each Worker.
- Planning turns are rolled back. The reverted files are kept.
- Protection against a Worker that delegates again.
- Statistics per Worker: claimed success, rework rounds, time and tokens.

Known limits: Windows only, tested on Python 3.14 only, and `use_sandbox` works only with Codex.
