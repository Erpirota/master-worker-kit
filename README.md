# Master → Worker kit

[![Tests](https://github.com/Erpirota/master-worker-kit/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/Erpirota/master-worker-kit/actions/workflows/tests.yml)
[![Release](https://img.shields.io/github/v/release/Erpirota/master-worker-kit)](https://github.com/Erpirota/master-worker-kit/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**An AI that says "done" is making a claim, not giving proof.** While this kit was being built, a Worker reported that it had edited two files. It had not touched them. The Master caught it because it checks the result itself. The bridge now shows such a claim beside what really changed:

```text
- **State**: SUCCEEDED
- **Status**: SUCCESS
- **Observed Changes** (by the Worker or anyone else): no file changed in the scanned folders | Worker claim: "Files changed: 2 (src/export.py, tests/test_export.py)"
```

`Status` is what the Worker says. The last line is what the bridge saw on disk.

Let one coding AI manage another. The **Master** handles requirements, architecture and review. The **Worker** implements, tests and fixes its own errors. Any of the three can play either role:

| Master ↓ / Worker → | Antigravity | Claude Code | Codex |
|---|---|---|---|
| **Claude Code** | ✓ | ✓ | ✓ |
| **Codex** | ✓ | ✓ | ✓ |
| **Antigravity** | ✓ | ✓ | ✓ |

```mermaid
flowchart LR
    U([You]) --> M[Master<br/>requirements, design, brief]
    M -->|worker_plan, worker_execute| W[Worker<br/>code, tests, self-repair]
    W -->|SUCCESS: a claim| V{Master re-runs<br/>the checks}
    V -->|fails: rework, same session| W
    V -->|passes| D([Approved])
```

## What's inside

| Folder | Content |
|---|---|
| `skills/` | Five skills for the Master |
| `bridge/` | MCP server that runs the Worker's CLI as a persistent background job |
| `templates/MASTER.md` | Global instructions for the Master, the same for every client |
| `install.py` | Installer for the three clients |

| Skill | Purpose |
|---|---|
| `requirements-analysis` | Turn a vague request into verifiable acceptance criteria |
| `architecture-review` | Challenge a design before delegating, check for drift afterwards |
| `project-planning` | Split a large project into milestones with regression gates |
| `master-delegation` | Decide what to delegate, to which Worker, and write a self-contained brief |
| `worker-acceptance` | Verify the result independently: APPROVE, REWORK, BLOCKED or NEEDS_MASTER_DECISION |

## Security: read this first

`worker_execute` starts the Worker's CLI **with permission prompts turned off**, because nobody is there to answer them. The Worker can edit files and run commands in your account without asking.

- Use it only on projects you trust, under version control, with a clean working tree.
- [Checks](#checks) run with your full rights too, outside any sandbox, and they execute files the Worker just wrote.
- `use_sandbox=True` works with Codex only: its sandbox blocks writes outside the project, except in the temporary folder. The bridge refuses the option for the others instead of giving false protection. Claude Code has no sandbox on native Windows, and in our tests Antigravity's did not stop writes outside the project.
- `worker_plan` is for analysis. Claude gets read-only tools and Codex a read-only sandbox. For every Worker, files changed in the working directory are restored after the turn. Changes outside that directory, in `.git`, behind links, or in caches and build output, are not.
- **Do not edit the project while a plan is running.** The bridge cannot tell your changes from the Worker's and reverts both. The reverted versions are kept in the job folder, and the result says where.
- `worker_execute` is never rolled back. If a job is cancelled, times out or crashes, check the working tree before going on.
- Each Worker uses its own account, limits and credits.

### What is stored on your computer

Jobs are saved in `%LOCALAPPDATA%\master-worker-bridge`: prompts, Worker answers, the output of checks, logs and project paths, as plain text. During a plan this also includes a temporary copy of the project, `.env` files included. The bridge itself sends nothing over the network; the Worker's CLI sends your code to its own provider, as it always does.

No job is deleted automatically: use `worker_jobs_cleanup`. The folder also holds the backups of the installer.

### No delegation loops

A Worker also reads your global instructions, which may tell it that it is the Master. To stop it from delegating again, the bridge tells it that it is the Worker, starts Claude and Codex Workers without your MCP servers, and refuses calls coming from inside a running Worker. It recognises them by the process tree and by a variable set for the Worker.

Antigravity can start MCP servers from a shared background process, where that last check may not see them. There the protection is the prompt and the lock that allows one job per directory.

## Requirements

- Windows (the bridge uses Windows Job Objects)
- Python 3.14, the only version tested so far. Older ones may work, but not below 3.12
- The CLIs you want to use, installed and signed in: `claude`, `codex`, `agy`
- Git, for worktrees and for the Git lines of the reports. The rest works without it

If a CLI is not found, set `MASTER_WORKER_CLAUDE_PATH`, `MASTER_WORKER_CODEX_PATH` or `MASTER_WORKER_ANTIGRAVITY_PATH` to its `.exe`.

The skills are plain Markdown and work on any system, but they refer to the bridge's tools.

## Install

Run in PowerShell from the root of this repository:

```powershell
python install.py --dry-run   # shows the plan and changes nothing
python install.py
```

The installer sets up every client it finds: the five skills, the instructions and the registration of the bridge. It installs what is missing. If something of yours would be replaced, such as a different skill with the same name, it asks first and keeps your version in `%LOCALAPPDATA%\master-worker-bridge\backups`. Text outside its own block in your instruction file is never changed. What it cannot change safely is shown as `CONFLICT` and left alone. If the `mcp` package is missing, it asks before running `pip`.

| Option | Effect |
|---|---|
| `--client claude` | Only this client (`claude`, `codex` or `antigravity`); repeat it for more than one |
| `--default-worker codex` | Sets the `Default Worker` line; without it, your present choice is kept |
| `--yes` | Answers yes to every question |

The exit code is 0 when all is done, 1 after an error and 2 when something was skipped. Then restart the client and ask it to call `worker_status`. To update, pull the new version, run the installer again and restart the client.

The bridge is registered with the Python that runs the installer. A virtual environment works too: run `install.py` with its `python.exe`, and keep both that environment and this folder where they are.

### By hand

Run `python -m pip install -r bridge/requirements.txt`, then for each client:

1. Copy the folders in `skills/` to the client's skills folder.
2. Add `templates/MASTER.md` to its instruction file, between the lines `<!-- master-worker-kit:start -->` and `<!-- master-worker-kit:end -->`, and set the `Default Worker` line.
3. Register the bridge and restart the client.

| Client | Skills | Instructions | Registration |
|---|---|---|---|
| Claude Code | `~/.claude/skills` | `~/.claude/CLAUDE.md` | `claude mcp add --scope user master-worker -- python "$PWD\bridge\server.py"` |
| Codex | `~/.agents/skills` | `~/.codex/AGENTS.md` | `codex mcp add master-worker -- python "$PWD\bridge\server.py"` |
| Antigravity | `~/.gemini/config/skills` | `~/.gemini/GEMINI.md` | `agy mcp add master-worker python "$PWD\bridge\server.py"` |

### Uninstall

Run `claude mcp remove --scope user master-worker`, `codex mcp remove master-worker` or `agy mcp remove master-worker`. Then delete the five skill folders and the text between the two `master-worker-kit` lines, those lines included. `%LOCALAPPDATA%\master-worker-bridge` holds the jobs and the installer's backups: take what you need from `backups` before deleting it.

## Use

Ask in plain language, for example:

> Add CSV export to this project. Use Codex as the Worker.

1. The Master analyses the request and sets the acceptance criteria.
2. `worker_plan` returns a plan, which the Master reviews.
3. `worker_execute` starts the job and returns a `job_id`.
4. `worker_poll` is called until the job ends.
5. The Master verifies the result, then approves it or sends rework to the same session.

The bridge allows one job per directory, subdirectories included. To run several jobs on one repository at once, give each its own [Git worktree](#parallel-jobs-with-git-worktrees).

`worker_status` also compares the Workers on your own past jobs: claimed success, rework rounds, passed checks, average time and tokens.

The same jobs can be started and followed from a terminal, for example `python bridge/bridge.py --stats`. `--help` lists the options.

### Observed changes

After every `worker_execute` job, `worker_poll` reports which files in the working directory were created, modified or deleted while the job ran, next to the Worker's own claim. Files that Git ignores are listed apart, and a new commit or another branch is reported too. See the [known limits](#known-limits).

### Checks

The Master can pass verification commands, such as `checks=["python -m pytest -q"]`, to `worker_execute`; from a terminal repeat `--check`. After a turn that completed, the bridge runs up to ten commands itself and reports their exit codes and last output lines. A failed check does not change the Worker's `Status`. The rules for the commands are in [`bridge/README.md`](bridge/README.md#verification-checks).

### Model and effort

To choose the model or the reasoning effort, ask for it ("use Codex with high effort"). The Master passes `model` and `effort` to `worker_plan` and `worker_execute`; from a terminal use `--model` and `--effort`. Without them the CLI decides. The report shows what was requested. Only Claude also reports the models it used.

### Parallel jobs with Git worktrees

Pass `worktree="export"` to `worker_plan` and `worker_execute`, or use `--worktree export` from a terminal. The job then runs in its own folder, `<project>.worktrees\export`, on the branch `worker/export`. `working_dir` stays the project path. The first call creates the worktree from the last commit of the checkout; later calls with the same name reuse it, and `continue_session=True` finds its session. Without the parameter nothing changes.

- Commit or stash first: a worktree is not created while tracked files have uncommitted changes.
- Untracked and ignored files, such as `node_modules`, a virtual environment or `.env`, are not in the worktree. The answer lists them.
- The bridge never commits, merges or removes anything. Review and commit in the worktree, merge one branch at a time, and run the full tests again on the merged result.
- A worktree separates changes. **It does not confine the Worker**, which can still write anywhere in your account, the main checkout included.
- The worktrees share `.git` (branches, stash, configuration), and also ports, databases and caches of your computer.
- Creating a worktree runs the clean and smudge filters configured in Git, such as Git LFS. Hooks do not run.

To remove a worktree, run these from the project folder. The first must list no job:

```powershell
python <kit>\bridge\bridge.py --jobs --state RUNNING --dir "<worktree>"
git -C "<worktree>" status --porcelain --ignored
git worktree remove "<worktree>"
git branch -d worker/<name>
```

If the jobs ran in a subdirectory, pass that subdirectory of the worktree to `--dir`. Do not add `--force`: without it Git refuses to remove uncommitted work, and `-d` refuses to delete a branch that is not merged. **Ignored files are deleted without a warning**, `.env` included. They are the lines starting with `!!` in the output of the second command: copy what you need first.

### Large projects

`worker_plan` copies the project first, so it can undo changes. Caches and dependencies such as `node_modules` are left out. Build folders such as `target`, `build` or `bin` are left out when Git ignores them. Above 1 GB the plan is refused with the largest folders listed; to change the limit, set `MASTER_WORKER_SNAPSHOT_MAX_MB`.

## Known limits

What is not protected is listed under [Security](#security-read-this-first).

- **Observed changes** cover the job's working directory only. Dependency folders, caches, `.git` and linked folders are skipped. If a scan takes more than 30 seconds, there is no file list.
- Your own edits during a job cannot be told apart from the Worker's. A file rewritten with identical content counts as modified. A change that keeps both size and modification time is missed.
- **Checks** run after the file list is made, so files they write are not in it. They share 10 minutes and cannot be combined with `use_sandbox=True`. A passed check proves only what it tests: the Worker may have changed the tests.
- **Models**: Codex and Antigravity do not report which model they used.
- **Worktrees** do not work with submodules. In a sparse checkout, a `working_dir` that is left out is refused before anything is created with Git 2.41 or later; with an older Git the error comes afterwards and says how to clear the new worktree.
- **Statistics** count the success that the Workers claim, not the Master's verdict.

Bridge internals are documented in [`bridge/README.md`](bridge/README.md).

## Tests

```powershell
python -m pip install pytest
cd bridge
python -m pytest -q
```

The tests use fake CLIs, so they need no account and spend no credits.

This is an unofficial project, not affiliated with Anthropic, OpenAI or Google.

## Versions

See the [changelog](CHANGELOG.md).

## License

[MIT](LICENSE)
