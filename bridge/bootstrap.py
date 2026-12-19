"""
Bootstrapper for the master-worker job runner.

    python bootstrap.py <job directory>

It starts the real runner (runner.py --job-dir <job directory>), reports it in bootstrap.json
and exits at once. The runner is therefore the child of a process that no longer exists:

    bridge -> bootstrapper (gone) -> runner -> worker

Why: a host that ends the bridge with a recursive tree kill (Claude Code runs
"taskkill /PID <bridge> /T /F" when it closes) follows parent PIDs, not Job Objects. A runner
started by the bridge itself is reached and killed however detached it is; a runner whose parent
is gone is not part of that tree.

The bootstrapper's own PID must not be handed to another process while the runner lives, or a
later tree kill of that process would reach the runner. So the runner is given a handle to the
bootstrapper's process object: Windows does not reuse a PID while a handle to it is open.

bootstrap.json (written once, atomically, when the bootstrapper is done):
    {"schema": 1, "at": ..., "bootstrapper": {"pid", "creation_time"},
     "runner": {"pid", "creation_time"} | null, "pid_pinned": bool, "error": str | null}

Exit code 0 when the runner was started, 1 otherwise. Pure stdlib + winjob.
"""

import ctypes
import json
import os
import sys
from ctypes import wintypes as w
from datetime import datetime, timezone

import winjob

SCHEMA = 1
RECORD_NAME = "bootstrap.json"
RUNNER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runner.py")
_SYNCHRONIZE = 0x00100000


def _pin_own_pid(process: "winjob.Process") -> bool:
    """Gives `process` a handle to this process, so that this PID stays taken until it exits.
    The handle is not inheritable (the worker never gets it) and nobody ever uses it."""
    current = winjob._GetCurrentProcess()
    target = w.HANDLE()
    return bool(winjob._DuplicateHandle(current, current, process.handle, ctypes.byref(target), _SYNCHRONIZE,
                                        False, 0))


def write_record(job_dir: str, record: dict) -> None:
    path = os.path.join(job_dir, RECORD_NAME)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(record, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: bootstrap.py <job directory>", file=sys.stderr)
        return 1
    job_dir = os.path.abspath(argv[0])
    record = {"schema": SCHEMA, "at": None, "runner": None, "pid_pinned": False, "error": None,
              "bootstrapper": {"pid": os.getpid(), "creation_time": winjob.process_creation_time(os.getpid())}}
    try:
        # Same launch as before the bootstrapper existed: hidden console, NUL standard handles,
        # no Job Object of ours. The runner creates the Job Object that owns the worker.
        process = winjob.launch_suspended([sys.executable, RUNNER_SCRIPT, "--job-dir", job_dir], cwd=job_dir)
        try:
            record["pid_pinned"] = _pin_own_pid(process)
            process.resume()
            record["runner"] = {"pid": process.pid, "creation_time": process.creation_time}
        except BaseException:
            process.kill()
            raise
        finally:
            process.close()
    except Exception as error:
        record["error"] = f"{type(error).__name__}: {error}"
        print(f"bootstrap: the runner could not be started: {record['error']}", file=sys.stderr)
    record["at"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    try:
        write_record(job_dir, record)
    except OSError as error:
        # The runner (if any) records itself in status.json; the bridge reads that as well.
        print(f"bootstrap: {RECORD_NAME} could not be written: {error}", file=sys.stderr)
    return 0 if record["runner"] else 1


if __name__ == "__main__":
    sys.exit(main())
