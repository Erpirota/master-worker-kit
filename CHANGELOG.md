# Changelog

Versions follow [Semantic Versioning](https://semver.org).

## 1.1.0 - 2026-12-22

**To update**: get the new version, run `python install.py`, then restart the client. Until the restart it keeps using the old version of the bridge. If you pasted the instructions by hand for 1.0.0, the installer tells you which section to delete first.

New:

- **Observed changes.** After every `worker_execute` job the bridge checks the project folder itself and reports which files were really created, modified or deleted, next to the Worker's own claim. Git-ignored files and any branch or commit movement are shown separately. Hidden characters in file names and claims are made visible.
- **Checks.** Pass `checks` to `worker_execute`, or `--check` from a terminal, and the bridge runs your verification commands after the Worker's turn. The report shows which passed and their last output lines. Cancelling them keeps the Worker's answer.
- **Model and effort.** Choose them for a job or a plan with `model` and `effort`, or `--model` and `--effort`. The report shows what was requested, the models used if the CLI reports them, which only Claude does, and Claude's warning about an effort it does not know. Without them the CLI decides, as before.
- **Git worktrees.** Pass `worktree="name"` to `worker_plan` and `worker_execute`, or `--worktree name`, and the job runs in its own folder and branch. Several jobs can then work on one repository at the same time. The bridge never commits, merges or removes a worktree.
- **Installer.** `python install.py` sets up the skills, the instructions and the bridge for every client it finds. It shows its plan first, asks before replacing anything of yours and keeps a backup.
- The bridge works from a Python virtual environment. Before, its jobs could not start there.
- The statistics also show how often all checks passed.
- The oldest Python that may work is now 3.12. Only 3.14 is tested.

Fixed:

- Security: when `claude.exe` or `codex.exe` was not directly on the PATH, as with an npm installation, 1.0.0 looked in the current directory first and could run a program of that name placed in a project. The bridge now searches absolute PATH folders only.
- A lone UTF-16 surrogate in the Worker's answer could mark a completed job as crashed.
- A runner that was killed at the moment it started the Worker could leave a suspended process behind.

The [known limits](README.md#known-limits) are listed in the README.

## 1.0.0 - 2026-12-19

First release.

- MCP bridge for Windows that runs Antigravity, Claude Code or Codex as a Worker, in persistent background jobs.
- Five skills for the Master: requirements, architecture review, planning, delegation and acceptance.
- One job per directory, with separate sessions for each Worker.
- Planning turns are rolled back. The reverted files are kept.
- Protection against a Worker that delegates again.
- Statistics per Worker: claimed success, rework rounds, time and tokens.

Known limits: Windows only, tested on Python 3.14 only, and `use_sandbox` works only with Codex.
