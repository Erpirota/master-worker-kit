#!/usr/bin/env python3
"""
CLI helper for manually delegating tasks from the terminal to a Worker CLI.
Thin client of bridgecore.py: same jobs, locks, sessions and recovery as the MCP server.

Usage:
    python bridge.py --worker claude "Task description"              (starts the job and follows it)
    python bridge.py --worker codex --no-wait "Task description"     (starts the job, prints job id)
    python bridge.py --worker antigravity -c "Continue with feedback"
    python bridge.py --worker claude --plan "Plan architecture"
    python bridge.py --worker codex --dir "C:\\path\\to\\project" --check "pytest -q" "Add tests"
    python bridge.py --worker claude --prompt-transport file "Very long task"
    python bridge.py --worker claude --model opus --effort high "Hard task"
    python bridge.py --worker codex --worktree export "Add CSV export"   (own Git worktree and branch)
    python bridge.py --poll <job_id> [--wait 60]
    python bridge.py --cancel <job_id>
    python bridge.py --jobs [--state RUNNING] [--dir <path>] [--limit 20]
    python bridge.py --cleanup [--older-than-days 30] [--delete]
    python bridge.py --status
    python bridge.py --stats

--dir is the current directory if left out; --jobs then lists every directory. --help lists every option.
Ctrl+C while following a job only stops following it: the job keeps running.
"""

import argparse
import sys

import bridgecore
import workers
from bridgecore import RUNNING, BridgeError


def follow(bridge: bridgecore.Bridge, job_id: str) -> dict:
    last = None
    while True:
        view = bridge.wait(job_id, 30)
        if view["state"] != RUNNING:
            return view
        beat = view.get("heartbeat") or {}
        line = f"[{view['state']}] worker={view.get('worker')} phase={view.get('phase')} elapsed={beat.get('elapsed_s')}s"
        if line != last:
            print(line, flush=True)
            last = line


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Master-Worker CLI Bridge")
    parser.add_argument("task", nargs="*", help="Task prompt for the Worker")
    parser.add_argument("-w", "--worker", type=str, default="",
                        help=f"Worker CLI to invoke ({', '.join(workers.VALID_WORKERS)}); required for task/plan")
    parser.add_argument("-c", "--continue-session", action="store_true",
                        help="Continue previous conversation of this Worker in the target directory")
    parser.add_argument("--conversation", type=str, default="", help="Resume specific conversation/session/thread ID")
    parser.add_argument("--plan", action="store_true", help="Run in plan mode (with snapshot rollback guard)")
    parser.add_argument("--dir", type=str, default="", help="Target working directory (default: the current one; for --jobs: all)")
    parser.add_argument("--sandbox", action="store_true", help="Confine writes to the project and the temporary folder (codex only)")
    parser.add_argument("--timeout", type=float, default=None, help="Timeout of the turn in seconds")
    parser.add_argument("--prompt-transport", choices=bridgecore.jobstore.PROMPT_TRANSPORTS, default="auto",
                        help="How the prompt reaches the Worker CLI (default: auto)")
    parser.add_argument("--no-wait", action="store_true", help="Start the job and return its id")
    parser.add_argument("--poll", metavar="JOB_ID", help="Show a job")
    parser.add_argument("--wait", type=float, default=0, help="With --poll: wait up to this many seconds (max 300)")
    parser.add_argument("--cancel", metavar="JOB_ID", help="Ask a job to stop")
    parser.add_argument("--jobs", action="store_true", help="List jobs")
    parser.add_argument("--state", type=str, default="", help="With --jobs: filter by state")
    parser.add_argument("--limit", type=int, default=10, help="With --jobs: maximum number of jobs")
    parser.add_argument("--cleanup", action="store_true", help="Clean up old jobs (dry run unless --delete)")
    parser.add_argument("--older-than-days", type=float, default=30, help="With --cleanup: minimum age")
    parser.add_argument("--delete", action="store_true", help="With --cleanup: really delete")
    parser.add_argument("--status", action="store_true", help="Show the bridge status")
    parser.add_argument("--stats", action="store_true", help="Compare the Workers on the recorded jobs")
    parser.add_argument("--purpose", type=str, default="", help="Telemetry purpose (e.g. feature, bugfix, rework)")
    parser.add_argument("--milestone", type=str, default="", help="Telemetry milestone name")
    parser.add_argument("--round", type=int, default=None, help="Telemetry round number (0=first, 1=rework)")
    parser.add_argument("--task-class", type=str, default="", help="Telemetry task class")
    parser.add_argument("--parent-job", type=str, default="", help="Telemetry parent job ID (32 hex characters)")
    parser.add_argument("--check", action="append", default=None, metavar="COMMAND",
                        help="Verification command run by the bridge after execute (repeatable, up to 10)")
    parser.add_argument("--model", type=str, default="", help="Model for the Worker CLI (default: the CLI decides)")
    parser.add_argument("--effort", type=str, default="",
                        help="Reasoning effort for the Worker CLI, one lowercase word (default: the CLI decides)")
    parser.add_argument("--worktree", type=str, default="", metavar="NAME",
                        help="Run in the Git worktree NAME of the project (created if missing, else reused)")
    args = parser.parse_args(argv)

    bridge = bridgecore.Bridge()
    try:
        if args.status:
            print(bridgecore.format_health(bridge.health()))
            return 0
        if args.stats:
            print(bridgecore.format_stats(bridge.stats()), end="")
            return 0
        if args.poll:
            view = bridge.wait(args.poll, args.wait)
            print(bridgecore.format_job(view))
            return 0
        if args.cancel:
            print(bridgecore.format_cancel(bridge.cancel(args.cancel)))
            return 0
        if args.jobs:
            print(bridgecore.format_jobs(bridge.jobs(args.state, args.dir, args.limit)))
            return 0
        if args.cleanup:
            print(bridgecore.format_cleanup(bridge.cleanup(args.older_than_days, dry_run=not args.delete)))
            return 0

        raw_task = " ".join(args.task)
        if not raw_task.strip():
            parser.error("a task is required")
        if not args.worker.strip():
            raise BridgeError(f"--worker is required when starting a task or plan "
                              f"(valid workers: {', '.join(workers.VALID_WORKERS)})")
        workers.get_worker(args.worker)
        print(f"[Master -> Worker {args.worker}] Task: {raw_task}\n" + "-" * 60)
        if args.plan:
            if args.check:
                raise BridgeError("--check cannot be used with --plan")
            view = bridge.plan(args.worker, raw_task, args.dir, args.continue_session, args.conversation,
                               args.timeout if args.timeout is not None else 300,
                               model=args.model, effort=args.effort, worktree=args.worktree)
            print(bridgecore.format_plan(view))
        else:
            started = bridge.execute(args.worker, raw_task, args.dir, args.continue_session, args.conversation,
                                     args.sandbox, args.timeout if args.timeout is not None else 900,
                                     args.prompt_transport, purpose=args.purpose, milestone=args.milestone,
                                     round_number=args.round, task_class=args.task_class,
                                     parent_job_id=args.parent_job, checks=args.check,
                                     model=args.model, effort=args.effort, worktree=args.worktree)
            print(bridgecore.format_started(started))
            if args.no_wait:
                return 0
            try:
                view = follow(bridge, started["job_id"])
            except KeyboardInterrupt:
                print(f"\nStopped following; job {started['job_id']} keeps running. "
                      f"Use --poll or --cancel with that id.")
                return 130
            print(bridgecore.format_job(view))
        ok = bridgecore.bridge_status(view) == "SUCCESS"
        if not args.plan and args.check:
            chk = (view.get("result") or {}).get("checks")
            ok = ok and bool(
                isinstance(chk, dict)
                and chk.get("complete") is True
                and chk.get("skipped") is None
                and chk.get("total", 0) > 0
                and chk.get("passed") == chk.get("total")
            )
        return 0 if ok else 1
    except BridgeError as error:
        print(f"[ERROR]: {error}")
        return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")    # a redirected stdout defaults to the ANSI code page
    sys.exit(main())
