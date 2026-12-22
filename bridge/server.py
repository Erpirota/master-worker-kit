"""
Master-Worker MCP Server.

Every tool is a thin wrapper over bridgecore.Bridge:

    worker_execute       creates a persistent job for the chosen Worker, starts its runner, returns job_id
    worker_poll          state / progress / result of a job (optional long-polling)
    worker_cancel        asks the runner to end the Worker process tree
    worker_jobs          lists persistent jobs
    worker_jobs_cleanup  deletes old terminal jobs (dry run by default)
    worker_plan          read-only planning turn with snapshot/rollback guard
    worker_status        health of the bridge and availability/versions of all Workers

The server holds no job state in memory: a restart loses nothing (see bridgecore.py).
"""

import functools
import os
import time
from typing import List, Optional

import anyio
from mcp.server.mcpserver import MCPServer

import bridgecore
from bridgecore import BridgeError

app = MCPServer("master-worker")
bridge = bridgecore.Bridge()


def _error(error: Exception) -> str:
    return f"[ERROR]: {error}"


def _check_project_dir(working_dir: str) -> None:
    """The server's own current directory depends on the client that started it: never guess."""
    if not isinstance(working_dir, str) or not os.path.isabs(os.path.expanduser(working_dir.strip())):
        raise BridgeError("working_dir is required and must be an absolute path")


@app.tool()
def worker_execute(
    worker: str,
    task: str,
    working_dir: str = "",
    continue_session: bool = False,
    conversation_id: str = "",
    use_sandbox: bool = False,
    timeout_seconds: int = 900,
    prompt_transport: str = "auto",
    purpose: str = "",
    milestone: str = "",
    round: Optional[int] = None,
    task_class: str = "",
    parent_job_id: str = "",
    checks: Optional[List[str]] = None,
    model: str = "",
    effort: str = "",
    worktree: str = ""
) -> str:
    """Starts a development, coding, or testing task on the chosen Worker CLI and returns AT ONCE.

    The task runs as a persistent background job: this call does not wait for the Worker. It returns a
    job_id; use worker_poll(job_id, wait_seconds) to follow the job and to get the WORKER RESULT,
    and worker_cancel(job_id) to stop it. The job survives the end of this call, of the MCP server
    and of the Master session.

    Only one job at a time can be active on a working directory (or on a parent / child of it) across
    all Workers: a second call is refused with the id of the job that owns the directory. To run several
    jobs on one Git repository at once, give each its own worktree name.

    Session Management:
        - Sessions are tracked per Worker and per working directory: sessions of different Workers never mix.
        - If conversation_id is provided, it is used directly (highest priority).
        - If continue_session is True, the session mapped to (worker, working_dir) is resumed.
        - If no session exists for (worker, working_dir), an explicit error is returned.
        - If continue_session is False and conversation_id is empty, a fresh session is started.

    Args:
        worker: Required Worker CLI name: "antigravity", "claude", or "codex".
        task: Clear and comprehensive instruction of what the Worker should do, files to edit, and tests to run.
        working_dir: Absolute path of the target project directory (required).
        continue_session: Set to True to continue the previous session of this Worker in working_dir.
        conversation_id: Optional explicit conversation/session/thread ID to resume. Overrides continue_session lookup.
            With a worktree that does not exist yet, continue_session=True is refused all the same.
        use_sandbox: Confine writes to the project directory and the temporary folder. Only "codex" can enforce it;
            refused for the others.
        timeout_seconds: Time the Worker gets before the job is ended as TIMED_OUT (default 900 / 15 minutes).
        prompt_transport: "auto" (default), "argv" or "file": how the prompt reaches the Worker CLI.
        purpose: Optional purpose label, free text of at most 64 characters (e.g. feature, bugfix, rework, refactor).
        milestone: Optional milestone name (at most 64 characters).
        round: Optional round/attempt number (e.g. 0 = first attempt, 1 = first rework).
        task_class: Optional categorization for the task (at most 64 characters).
        parent_job_id: Optional 32-character hex ID of the job a rework derives from.
        checks: Optional list of up to 10 non-interactive verification commands (at most 1000 characters
            each; no cmd.exe or unquoted shell operators, .ps1/.py must call the interpreter, incompatible with use_sandbox=True)
            that the bridge runs itself after a SUCCEEDED Worker turn, with the user's full rights and within a
            shared 600s budget. A failed check does not change the Worker's Status.
        model: Optional model name, passed to the Worker CLI as it is. Empty: the CLI decides. Pass model and
            effort only when the user asked for them or their instructions name them: they change the cost.
            A resumed session does not inherit them from the earlier job: repeat them for a rework. Only
            "claude" reports the models it really used.
        effort: Optional reasoning effort, one lowercase word (e.g. low, medium, high). Empty: the CLI decides.
        worktree: Optional name (lowercase letters, digits, hyphens; at most 40). The job then runs in the Git
            worktree <main worktree>.worktrees\\<name> on branch worker/<name>, created from the HEAD of
            working_dir if missing and reused if it exists. working_dir stays the project path. Creating it
            needs a checkout without uncommitted changes to tracked files; untracked and ignored files are not
            copied. Sessions belong to the worktree: pass the same name to continue or rework. The bridge
            never commits, merges or removes a worktree. A worktree does not confine the Worker.

    Returns:
        The job_id of the started job, or an [ERROR] line if the job could not be started.
    """
    try:
        _check_project_dir(working_dir)
        return bridgecore.format_started(bridge.execute(
            worker, task, working_dir, continue_session, conversation_id, use_sandbox, timeout_seconds,
            prompt_transport, purpose=purpose, milestone=milestone, round_number=round, task_class=task_class,
            parent_job_id=parent_job_id, checks=checks, model=model, effort=effort,
            worktree=worktree))
    except BridgeError as error:
        return _error(error)


@app.tool()
async def worker_poll(job_id: str, wait_seconds: float = 0) -> str:
    """Returns the state, progress and (once it has ended) the result of a Worker job.

    States: RUNNING, SUCCEEDED (the turn completed: read the Worker Status), WORKER_FAILED (the Worker
    CLI failed or gave no usable answer), TIMED_OUT, CANCELLED, CRASHED (the runner died; no Worker
    result exists).

    Args:
        job_id: The id returned by worker_execute.
        wait_seconds: Long-polling: wait up to this many seconds (maximum 300) for the job to end before
            answering. 0 answers immediately.

    Returns:
        While RUNNING: phase (including verification check progress) and heartbeat. Once ended: worker,
        status, conversation_id, timestamps, telemetry metrics, exit reason, the file changes and
        verification check results observed by the bridge next to the Worker's own claim (for execute
        jobs), and the Worker's response.
    """
    try:
        deadline = time.monotonic() + bridgecore.check_wait_seconds(wait_seconds)
        while True:
            view = await anyio.to_thread.run_sync(bridge.poll, job_id)
            remaining = deadline - time.monotonic()
            if view["state"] != bridgecore.RUNNING or remaining <= 0:
                return bridgecore.format_job(view)
            await anyio.sleep(min(bridgecore.POLL_INTERVAL_S, remaining))
    except BridgeError as error:
        return _error(error)


@app.tool()
def worker_cancel(job_id: str) -> str:
    """Asks a RUNNING Worker job to stop. The job's runner ends the whole Worker process tree and the
    job becomes CANCELLED; poll it to confirm. If the Worker has already ended and verification checks
    are running, only the checks stop. During finalizing the Worker's result is kept
    and requested checks will not run. The job keeps its own final state.

    Args:
        job_id: The id returned by worker_execute.
    """
    try:
        return bridgecore.format_cancel(bridge.cancel(job_id))
    except BridgeError as error:
        return _error(error)


@app.tool()
def worker_jobs(state: str = "", working_dir: str = "", limit: int = 10) -> str:
    """Lists the persistent Worker jobs, newest first.

    Args:
        state: Optional filter: RUNNING, SUCCEEDED, WORKER_FAILED, TIMED_OUT, CANCELLED, CRASHED or CORRUPT.
        working_dir: Optional filter: only the jobs of this project directory.
        limit: Maximum number of jobs (default 10, maximum 200).
    """
    try:
        return bridgecore.format_jobs(bridge.jobs(state, working_dir, limit))
    except BridgeError as error:
        return _error(error)


@app.tool()
def worker_jobs_cleanup(older_than_days: float = 30, dry_run: bool = True) -> str:
    """Deletes the directories of old, ended Worker jobs. By default it only reports what it would delete.

    Never deleted: RUNNING jobs, jobs that ended less than older_than_days ago (minimum 1 day), jobs
    without an end time and jobs whose state cannot be read.

    Args:
        older_than_days: Only jobs that ended at least this many days ago (default 30, minimum 1).
        dry_run: True (default) to list what would be deleted; False to delete.
    """
    try:
        return bridgecore.format_cleanup(bridge.cleanup(older_than_days, dry_run))
    except BridgeError as error:
        return _error(error)


@app.tool()
async def worker_plan(
    worker: str,
    task: str,
    working_dir: str = "",
    continue_session: bool = False,
    conversation_id: str = "",
    timeout_seconds: int = 300,
    model: str = "",
    effort: str = "",
    worktree: str = ""
) -> str:
    """Asks the chosen Worker to analyze a codebase and formulate a detailed execution plan without modifying files.

    Unlike worker_execute this call waits for the plan and returns it.

    Integrity & Safety:
        - Read-only flags are passed where the Worker CLI supports them, AND the bridge takes a
          persistent DirectorySnapshot before invocation and automatically reverts any files created,
          modified, or deleted during the planning turn (even after an interrupted bridge restarts).
          This includes edits by the user: nobody should work in the directory meanwhile. Reverted
          versions are kept in the job directory.
        - The working directory is locked for the whole turn, like for worker_execute.

    Session Management:
        - If conversation_id is provided, it resumes that conversation.
        - If continue_session is True, it resumes the session associated with (worker, working_dir).
        - Saves the resulting conversation_id into the session map under (worker, working_dir) so
          subsequent calls to worker_execute(worker=..., continue_session=True) inherit this context.

    Args:
        worker: Required Worker CLI name: "antigravity", "claude", or "codex".
        task: Feature, architecture, or codebase to analyze and plan.
        working_dir: Absolute path of the target project directory (required).
        continue_session: Set to True to refine an existing planning conversation of this Worker in working_dir.
        conversation_id: Optional explicit conversation/session/thread ID to resume.
        timeout_seconds: Timeout for plan generation in seconds (default 300 / 5 minutes).
        model: Optional model name, as in worker_execute. The worker_execute that continues this session
            does not inherit model or effort: repeat them there.
        effort: Optional reasoning effort, as in worker_execute.
        worktree: Optional Git worktree name, as for worker_execute. Pass the same name to worker_execute to
            continue this plan.

    Returns:
        Structured plan from the Worker with conversation_id and filesystem integrity verification.
    """
    call = functools.partial(bridge.plan, worker, task, working_dir, continue_session, conversation_id, timeout_seconds,
                             model=model, effort=effort, worktree=worktree)
    try:
        _check_project_dir(working_dir)
        # In a worker thread that outlives a cancelled request: once the turn has started, the
        # rollback must still happen.
        return bridgecore.format_plan(await anyio.to_thread.run_sync(call, abandon_on_cancel=True))
    except BridgeError as error:
        return _error(error)


@app.tool()
def worker_status() -> str:
    """Reports bridge health, every Worker CLI (found or not, path, --version output; ONLINE if at least
    one works), job store counts, startup recovery summary, and active per-worker cached sessions."""
    try:
        return bridgecore.format_health(bridge.health())
    except Exception as error:
        return f"Status check failed: {error}"


if __name__ == "__main__":
    bridge.ensure_started()     # recovery of the jobs left by the previous bridge, before serving
    app.run()
