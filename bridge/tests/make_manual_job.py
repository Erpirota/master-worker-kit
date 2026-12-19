"""Prepares a job directory for the MANUAL runner survival test (fake worker, no real CLI).

Goal: show that runner + worker keep going when the terminal / bridge / Master session
that started them is closed.

    1. Prepare a job (prints the job directory and the commands below):
           python tests\\make_manual_job.py --duration 180

    2. Start the runner the way the bridge will (independent process, returns at once):
           python -c "import runner; print(runner.start_runner(r'<JOB_DIR>'))"
       or attached to the current terminal, to compare:
           python runner.py --job-dir <JOB_DIR>

    3. Watch the heartbeat from ANOTHER terminal (seq grows about every 5 s):
           python tests\\make_manual_job.py --watch <JOB_DIR>

    4. Close the terminal used in step 2 (or the Master session whose bridge started it).

    5. In the watching terminal the heartbeat must keep growing, with worker_alive true.

    6. When the fake worker ends, the watcher prints status.json and result.json:
       state must be SUCCEEDED with exit.reason "exited".

The job lives in %LOCALAPPDATA%\\master-worker-bridge\\manual-jobs\\; delete it when done.
"""
import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import runner  # noqa: E402
import workers  # noqa: E402


def make(worker: str, duration: float, timeout: float) -> str:
    base = os.path.join(os.environ["LOCALAPPDATA"], "master-worker-bridge", "manual-jobs")
    job_id = time.strftime("manual-%Y%m%dT%H%M%S")
    job_dir = os.path.join(base, job_id)
    work_dir = os.path.join(job_dir, "workdir")
    tree_dir = os.path.join(job_dir, "tree")
    os.makedirs(work_dir)
    os.makedirs(tree_dir)
    config_path = os.path.join(job_dir, "fake_worker.json")
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump({"duration": duration, "progressive": True, "tree_dir": tree_dir}, f)
    with open(os.path.join(job_dir, "request.json"), "w", encoding="utf-8") as f:
        json.dump({"schema": 1, "job_id": job_id, "worker": worker, "working_dir": work_dir,
                   "continue_session": False, "timeout_seconds": timeout, "worker_path": sys.executable,
                   "worker_pre_args": [os.path.join(ROOT, "tests", "fake_worker.py"), "--fake-config", config_path]},
                  f, indent=2)
    with open(os.path.join(job_dir, "prompt.txt"), "w", encoding="utf-8") as f:
        f.write("Manual survival test: no real work.")
    with open(os.path.join(job_dir, "status.json"), "w", encoding="utf-8") as f:
        json.dump({"schema": 1, "job_id": job_id, "worker": worker, "state": "RUNNING", "phase": "starting",
                   "created_at": runner.now_iso()}, f, indent=2)
    return job_dir


def watch(job_dir: str) -> None:
    last = None
    while True:
        try:
            status = runner.read_json(os.path.join(job_dir, "status.json"))
        except (OSError, ValueError):
            status = {}
        try:
            beat = runner.read_json(os.path.join(job_dir, "heartbeat.json"))
        except (OSError, ValueError):
            beat = {}
        line = "state=%s phase=%s seq=%s elapsed_s=%s worker_alive=%s stderr_bytes=%s" % (
            status.get("state"), status.get("phase"), beat.get("seq"), beat.get("elapsed_s"),
            beat.get("worker_alive"), beat.get("stderr_bytes"))
        if line != last:
            print(time.strftime("%H:%M:%S"), line, flush=True)
            last = line
        if status.get("state") in runner.TERMINAL_STATES:
            print(json.dumps(status, indent=2))
            result = runner.read_json(os.path.join(job_dir, "result.json"))
            result["response"] = result["response"][:200]
            print(json.dumps(result, indent=2))
            return
        time.sleep(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--worker", choices=workers.VALID_WORKERS, default="claude", help="worker format to simulate")
    parser.add_argument("--duration", type=float, default=180, help="seconds the fake worker stays alive")
    parser.add_argument("--timeout", type=float, default=900, help="timeout_seconds of the job")
    parser.add_argument("--watch", metavar="JOB_DIR", help="watch an existing job instead of creating one")
    args = parser.parse_args()
    if args.watch:
        watch(args.watch)
    else:
        job = make(args.worker, args.duration, args.timeout)
        print("JOB_DIR:", job)
        print("start :  python -c \"import runner; print(runner.start_runner(r'%s'))\"" % job)
        print("watch :  python tests\\make_manual_job.py --watch \"%s\"" % job)
