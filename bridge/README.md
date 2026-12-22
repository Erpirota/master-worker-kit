# Master-Worker MCP Bridge

Windows-native MCP server (`master-worker`) and CLI that allow any MCP client acting as **Master** to delegate planning and execution tasks to any of three headless **Worker** CLIs through one persistent job system:

- `antigravity` — Antigravity CLI (`agy.exe`)
- `claude` — Claude Code CLI (`claude.exe`)
- `codex` — OpenAI Codex CLI (`codex.exe`)

Built on the Python standard library plus `mcp` 2.x.

The bridge can run from a virtual environment. There `python.exe` is a redirector that starts the base Python as a second process, so its PID is not the one that runs the script. `bootstrap.py` and `runner.py` are therefore started with the base Python (`sys._base_executable`): they use only the standard library.

---

## Architecture

```text
Master (any MCP client)
  │  worker_plan / worker_execute / worker_poll / worker_cancel
  ▼
MCP Server (`server.py` -> `bridgecore.Bridge`)
  │  stateless in RAM; persists job dir & locks in %LOCALAPPDATA%\master-worker-bridge
  │  spawns short-lived bootstrap.py (breaks parent-PID tree kills)
  ▼
Runner (`runner.py`, one independent process per job)
  │  owns the Worker process tree via a Windows Job Object (KILL_ON_JOB_CLOSE)
  │  writes heartbeat.json, enforces timeout & cancel.request, writes result.json
  ▼
Worker CLI (`agy.exe` | `claude.exe` | `codex.exe`)
```

### Key Guarantees

- **One Active Job per Directory**: Overlapping working directories (same path, parent, or child) share one lock across all Workers.
- **Opt-in Git Worktree per Job**: `worktree="<name>"` runs a job in its own [Git worktree](#git-worktrees). Without it nothing changes.
- **Per-Worker Session Isolation**: Sessions live in `%LOCALAPPDATA%\master-worker-bridge\sessions.json` with shape `{worker: {normalized_dir: conversation_id}}`. Sessions of different Workers on the same directory never mix.
- **Read-Only Planning with Persistent Snapshot Guard**: `worker_plan` passes CLI read-only flags where available and takes a `DirectorySnapshot` before launching the Worker, automatically reverting any created, modified, or deleted files (including on restart if the bridge dies mid-turn). Caches and dependencies are never copied. Build directories (`build`, `dist`, `out`, `bin`, `obj`, `target`, `venv`, `env`, `coverage`) are skipped only when git ignores them or they contain `CACHEDIR.TAG` or `pyvenv.cfg`. Other git-ignored files, such as `.env`, stay protected. A copy above `MASTER_WORKER_SNAPSHOT_MAX_MB` (default 1024) is refused before it starts. Symbolic links and junctions are never followed. Created and modified files are moved to `reverted\` in the job directory, not destroyed, because the user may have changed them during the turn.
- **Observed Change Evidence for Execute Jobs**: Around every `worker_execute` turn, `runner.py` walks `working_dir` via `evidence.scan` (extended-length `os.scandir` + `os.lstat` recording `(size, mtime_ns)`, 30 s limit per scan, never following symlinks or junctions, skipping `IGNORED_DIRS` and any in-tree job store, and leaving paths under unreadable folders or one-sided directory links out of the diff). Scan time counts towards neither `timeout_seconds` nor `turn_duration_s`. Git runs inside a dedicated Job Object using temporary files (never pipes, 10 s shared deadline per side, hooks and `fsmonitor` disabled, `GIT_*` stripped) to add read-only facts (`check-ignore -z --stdin`, repository identity, `HEAD`/branch before and after, `commits_ahead`). Before the second scan starts, `runner.py` writes a `worker_alive: false` heartbeat and a provisional `result.json` (`changes.reason = "interrupted"`) so crash recovery preserves the Worker's answer if the runner dies mid-scan. `worker_poll` prints the observed changes alongside the Worker's quoted `Files changed:` claim without issuing an automatic verdict. What this cannot see is listed in the [known limits](../README.md#known-limits).
- **No Recursive Delegation**:
  1. MCP servers are disabled for `claude` (`--strict-mcp-config`) and `codex` (`-c mcp_servers.<name>.enabled=false` from `$CODEX_HOME/config.toml`).
  2. `Bridge.execute` and `Bridge.plan` walk the Windows process tree (`CreateToolhelp32Snapshot` with creation-time verification against PID reuse) and refuse calls originating inside a `RUNNING` Worker's process tree. They also refuse when `MASTER_WORKER_ACTIVE_JOB`, which the runner sets for its Worker, names a job that is still `RUNNING`.
  3. All Worker prompts instruct the agent to act strictly as Worker even if global instructions (`CLAUDE.md`, `AGENTS.md`, `GEMINI.md`) assign it the Master role.
- **Clean Worker Environment**: Master session variables (`CLAUDECODE`, `CLAUDE_PID`, `CLAUDE_EFFORT`, `CODEX_THREAD_ID`, `CLAUDE_CODE_*` session prefixes, `CODEX_SANDBOX*`) are stripped before launching the Worker while keeping authentication and provider variables intact.
- **Direct `.exe` Execution of the Worker CLIs**: their `.cmd`, `.bat`, and `.ps1` shims are never executed, so `cmd.exe` quoting can never corrupt or interpret prompt text. A CLI is looked for in its usual folders and in the absolute folders of `PATH`, never in the current directory. Override paths via `MASTER_WORKER_ANTIGRAVITY_PATH`, `MASTER_WORKER_CLAUDE_PATH`, or `MASTER_WORKER_CODEX_PATH`.

---

## Exposed MCP Tools

| Tool | Purpose | Notes |
|---|---|---|
| `worker_plan` | Read-only architectural analysis and planning. | Waits for the plan and returns it. Protected by `DirectorySnapshot` rollback. Stores its `conversation_id` for `continue_session=True`. |
| `worker_execute` | Task execution (code, tests, build, up to 3 self-repair attempts). | Returns a `job_id` immediately; the job goes on in the background. |
| `worker_poll` | Returns state, heartbeat progress, and terminal `WORKER RESULT`. | `wait_seconds` supports long-polling (0 to 300s). Repeat until `State` is no longer `RUNNING`. |
| `worker_cancel` | Requests cancellation of a `RUNNING` job. | Runner terminates the entire Worker Job Object tree and state becomes `CANCELLED`. If the Worker has already ended, only the checks stop or do not start, and the job keeps its own final state. |
| `worker_jobs` | Lists persistent jobs, newest first. | Optional filters: `state`, `working_dir`, `limit` (default 10, max 200). |
| `worker_jobs_cleanup` | Deletes old terminal job directories. | `dry_run=True` by default; `older_than_days` default 30 (min 1). Synchronizes telemetry ledger before deleting. |
| `worker_status` | Checks every Worker CLI concurrently (`--version`), job store counts, per-Worker statistics, recovery summary, and cached sessions. | Reports `ONLINE` if at least one Worker CLI works. |

### Parameters of `worker_plan` and `worker_execute`

| Parameter | Tool | Meaning |
|---|---|---|
| `worker` | both | Required: `"antigravity"`, `"claude"` or `"codex"`. |
| `task` | both | Required: the brief. |
| `working_dir` | both | Required: absolute path of the project. A missing folder is created, except with `worktree`. |
| `continue_session` | both | `True` resumes the last session of this Worker in this directory; an error if there is none. |
| `conversation_id` | both | Resumes this session and wins over `continue_session`. With a `worktree` that does not exist yet, `continue_session=True` is refused all the same. |
| `timeout_seconds` | both | Time for the Worker's turn: 900 for `worker_execute`, 300 for `worker_plan`. Scans and checks do not count. |
| `model`, `effort` | both | See [Model and effort](#model-and-effort). |
| `worktree` | both | See [Git worktrees](#git-worktrees). |
| `checks` | `worker_execute` | See [Verification checks](#verification-checks). |
| `use_sandbox` | `worker_execute` | `True` confines writes to the project and the temporary folder. `codex` only, refused for the others. |
| `prompt_transport` | `worker_execute` | `"argv"` passes the prompt on the command line, `"file"` lets the Worker read it from `prompt.txt`. `"auto"` (default) takes the file when the prompt is too long. |
| `purpose`, `milestone`, `task_class` | `worker_execute` | Free labels for the ledger, at most 64 characters each. |
| `round` | `worker_execute` | 0 for the first attempt, 1 for the first rework, and so on. |
| `parent_job_id` | `worker_execute` | `job_id` of the job that this one reworks. |

`python bridge.py --help` lists the same options for the terminal. There `--dir` is the current directory if left out.

### Model and effort

`worker_execute` and `worker_plan` take an optional `model` and `effort` (`--model` and `--effort` on the CLI). Empty means that no flag is passed and the CLI decides.
Only the shape is checked, before a job exists and again in the runner, because the CLIs change their names often. `model`: 1 to 128 characters, first a letter or digit, then letters, digits, `. _ : / @ [ ] ( ) -` and spaces inside. `effort`: one lowercase word of up to 16 letters.

| Worker | Flags |
|---|---|
| `antigravity`, `claude` | `--model M`, `--effort E` |
| `codex` | `--model M`, `-c model_reasoning_effort="E"`, before `resume` |

When `effort` is passed to `claude`, `CLAUDE_CODE_EFFORT_LEVEL` is removed from the Worker's environment, because it can win over the flag.
A resumed session does not inherit `model` or `effort` from the earlier job: repeat them.

The values are what was requested, not proof of what was used. `result.json` has `model`: `{requested, effort, reported, warning}`, or `null` when nothing was requested or reported.
`reported` lists the models in the `modelUsage` of the `claude` result and is `null` for the other CLIs. `warning` is the line of `stderr.log` in which `claude` says that it does not know the effort: it then goes on with its default.
The ledger stores `model`, `effort` and `models_reported`.

### Verification checks

Use `worker_execute(..., checks=["python -m pytest -q", "npm test"])` or repeat `--check "COMMAND"` on the CLI.
Supply up to 10 non-interactive commands of at most 1,000 characters each. Checks are incompatible with `use_sandbox=True`.
They run with your full rights, outside any sandbox, in `working_dir` after the change scan. Only use commands you trust.

Windows splits each command into arguments. Line breaks and unquoted shell operators at word starts are rejected. Quote literal operators.
Pass the program or batch file directly. Calling cmd.exe is refused.
Bare names resolve on absolute PATH entries outside the project, excluding project junctions and aliases. For a job in a Git worktree, the main worktree and the checkout that contains `working_dir` count as the project too. Give an explicit path for local tools.
Run .exe and .com directly and name the interpreter for .py and .ps1 files.

The bridge runs .cmd and .bat files, such as `npm`, through the system cmd.exe with AutoRun disabled. Only for them:

- Use a drive-letter working directory.
- For scripts found by bare name the bridge sets `NoDefaultCurrentDirectoryInExePath=1` so helper lookup skips the current directory.
- Paths cannot contain `%` or `^`. Paths without spaces or tabs also exclude other whitespace and `&|<>(),;=`.
- Arguments allow letters, digits, spaces and `_-./\:=@,+~*`. Quote arguments containing spaces.

After `SUCCEEDED` with an empty Worker process tree, checks run sequentially in separate Windows Job Objects.
They share 600 seconds and each log has a 50 MiB limit. The directory stays busy and heartbeats continue.
Cancellation during the final scan prevents checks from starting. Cancellation during checks stops the current process tree and remaining checks. The Worker answer, State, Status and Worker Status stay intact.
The waiting CLI exits with 1 if requested checks fail, are skipped or remain incomplete.

Without checks, `result.json` has `"checks": null`. Otherwise the block contains `complete`, `skipped` (reason or null),
`passed`, `total`, `duration_s` and `items`. Each item records `command`, `outcome`, `exit_code`, `duration_s`,
`log`, `tail` and `detail`. Outcomes are `passed`, `failed`, `not_started` (launch error), `output_limit`,
`timed_out`, `cancelled` or `not_run`. The runner saves progress before and after each command. An interrupted command retains
`not_run` with its log path and a start note. Cancelled checks leave `complete` false.
Check Output appears before Worker Response. Treat everything after Worker Response as Worker content.
The ledger stores `checks_passed` and `checks_total` (null when none started or any was cancelled). `--stats` reports the share of checked jobs where all passed.

### Git worktrees

`worker_execute`, `worker_plan` and `--worktree NAME` accept a name matching `[a-z0-9][a-z0-9-]{0,39}`; Windows device names are refused. All Git logic is in `worktree.py`.

- **Creation**: `git branch worker/<name> <HEAD of the checkout that contains working_dir>`, then `git worktree add`. If `working_dir` is a tracked subdirectory, the job runs in the same subdirectory of the worktree. An existing worktree is reused as it is; the answer says how many commits it is behind.
- **Never done by the bridge**: commit, merge, reset, removal of a worktree, change of a user's branch. The only deletion is the branch this very call created, still at its base, when `git worktree add` failed. The folder `<main worktree>.worktrees` is then removed too, if this call made it and it is empty.
- **Refused before anything is created**: missing `working_dir`, no Git repository, no commits, no `git.exe`, tracked files changed or staged (new worktrees only), submodules, `working_dir` not in `HEAD` or outside the sparse checkout (found before the creation with Git 2.41 or later), a folder at that path that is not the registered worktree, a branch without its worktree, a worktree that is locked, incomplete, missing or on another branch, a folder that Git, asked from inside it, does not report as that very worktree of this repository, `continue_session=True` for a new worktree, and a location that overlaps the checkout, the job store or an active job. Each message says what to do.
- **Interrupted creation**: Git keeps such a worktree locked as `initializing`. It is refused for reuse, with the commands that clear it.
- **After the creation** the bridge checks that no overlapping job or plan started meanwhile and that no tracked file is missing. An error from there on says that the worktree and its branch are kept, and how to clear them. When a reused worktree lacks tracked files, the answer gives their number and the job starts, because a Worker may have deleted them on purpose.
- **Git calls** use the runner of `evidence.py`: no hooks, no `fsmonitor`, `GIT_*` stripped, 10 s for the checks and 300 s for `git worktree add`. The clean and smudge filters configured for the repository can run.
- **Locks**: one lock per repository covers only the check and the creation. The usual directory lock then protects the job, so a second job on the same worktree is refused with the id of the first.
- **Sessions** are keyed by the job's directory in the worktree. Creating a worktree drops the sessions stored at or below its path, so a reused name never resumes an old conversation.
- **`request.json`** gets a `worktree` object: `name`, `path`, `branch`, `base`, `created`, `source_dir`, and for the report `missing` (untracked and ignored files that were not copied: `count` and up to 10 `names`), `behind`, `source_branch` and `lost` (number of missing tracked files). `checkouts` lists the main worktree and the checkout that contains `working_dir`, for the lookup of checks; the runner refuses a `worktree` object without it. For a reused worktree `base` is the merge base with the checkout. The ledger records the name and hash of the project, not of the worktree, and `worktree` true or false.
- **Checks** run in the job's directory in the worktree. A package installed in editable mode can still import the code of the main checkout.
- **What a worktree does not do** (confine the Worker, separate ports or databases) and how to remove one: see the [main README](../README.md#parallel-jobs-with-git-worktrees).

## Job Store & Lifecycle

Store root: `%LOCALAPPDATA%\master-worker-bridge\`

Each job resides in `jobs\<job_id>\`:

| File | Writer | Contents |
|---|---|---|
| `request.json`, `prompt.txt` | bridge | Worker name, kind, parameters (with `checks` and `worktree` if given), and full UTF-8 prompt. |
| `bootstrap.json`, `bootstrap.log` | bootstrapper | Detached runner PID + creation time, pinned bootstrapper PID flag. |
| `status.json` | runner / recovery | State, phase (`starting`, `scanning`, `running`, `finalizing`, `checks <n>/<total>`), `runner` and `worker_process` `(pid, creation_time)`, exit info. |
| `heartbeat.json` | runner | Beat every ~5s: elapsed time, stdout/stderr byte sizes, `worker_alive`. |
| `result.json` | runner / recovery | Terminal state, `worker_status`, `conversation_id`, `transport` details, `telemetry`, `changes` (`execute` evidence block; `null` for plans), `checks`, `model`, response text. |
| `stdout.log`, `stderr.log`, `runner.log` | Worker / runner | Streamed raw output logs (never buffered in memory). |
| `check-<n>.log` | runner | Output of each check, stdout and stderr together. |
| `snapshot\`, `snapshot.json`, `rollback.json`, `reverted\` | bridge | Plans only: workspace copy (deleted after the rollback), its manifest, the rollback record, and the files it took away. |
| `cancel.request` | bridge | Persistent cancellation signal read by the runner loop. |
| `session.applied`, `ledger.applied` | bridge | Marks: the session and the ledger entry of the job are recorded. |

### Job States

| State | Meaning |
|---|---|
| `RUNNING` | Runner is alive (or within startup grace / `worker_orphaned` if runner died while Worker still lives). |
| `SUCCEEDED` | Worker CLI turn finished cleanly; inspect `Status` (`SUCCESS`, `FAILED`, `BLOCKED`, `NEEDS_MASTER_DECISION`, or `NOT_DECLARED` when the Worker ended without a `WORKER RESULT` block). |
| `WORKER_FAILED` | Worker CLI exited non-zero, produced unparsable/empty output, or failed transport validation. |
| `TIMED_OUT` | Exceeded `timeout_seconds`; runner terminated the Worker process tree. |
| `CANCELLED` | Terminated on `worker_cancel`. |
| `CRASHED` | Runner died without leaving a valid `result.json`; settled conservatively by recovery. |
| `CORRUPT` | Only in `worker_jobs`: the files of the job cannot be read. |

### Recovery & Windows Job Objects

The MCP server holds no in-memory job state. On startup and on every `worker_poll`, `RUNNING` jobs are verified by `(pid, creation_time)` against the Windows process table. Because `bootstrap.py` spawns `runner.py` and exits immediately (while gifting `runner.py` a non-inheritable handle to keep the bootstrapper PID pinned against reuse), host parent-PID tree kills (`taskkill /T`) targeting the MCP server do not kill active runners. Meanwhile, each runner places its Worker CLI in a dedicated Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, ensuring zero orphan processes if a runner crashes, cancels, or times out.

---

## Telemetry

- **`telemetry` block in `result.json`**: Records normalized `num_turns`, `usage` (`input_tokens`, `output_tokens`, `thinking_tokens`, `cache_read_tokens`, `total_tokens`; unknown values are `null`, never `0`), character lengths, and stream byte counts.
- **Append-only Ledger**: `<store_root>\telemetry\jobs.jsonl` records metadata-only keys (including `kind`, `worker`, and `files_changed` — the exact count of non-ignored changed files when complete and readable, or `null` when unknown; never prompts, responses, or full directory paths) under a byte-range file lock with deduplication on read. `python bridge.py --stats` and `worker_status` summarize it per Worker; the rework share counts only jobs started with `round`.

---

## Module Layout

- `server.py` — MCP server (`master-worker`) exposing `worker_*` tools.
- `bridgecore.py` — Core job orchestration, session map, `DirectorySnapshot`, prompts, and formatting.
- `workers.py` — `AntigravityWorker`, `ClaudeWorker`, `CodexWorker` adapters and environment sanitizer.
- `checks.py` — Validates commands, runs checks and captures output.
- `runner.py` — Independent per-job runner process.
- `worktree.py` — Location, checks and creation of the Git worktrees of jobs.
- `evidence.py` — Observed filesystem (`os.scandir` + `os.lstat`) and read-only Git change evidence for `execute` jobs.
- `bootstrap.py` — Short-lived intermediate launcher isolating runner parent PIDs.
- `jobstore.py` — Atomic JSON persistence, directory locks, conservative crash recovery, and cleanup.
- `winjob.py` — `ctypes` Windows Job Objects, suspended process creation, and Toolhelp32 ancestor walk.
- `telemetry.py` — Usage normalization, metadata validation, and `jobs.jsonl` ledger.
- `bridge.py` — Standalone CLI client (`python bridge.py --worker <name> ...`).

Run tests from `bridge\`:

```powershell
python -m pytest -q
```
