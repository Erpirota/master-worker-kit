"""Helper processes for test_winjob.py. Not a test module."""
import ctypes
import json
import os
import subprocess
import sys
import time

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
LIFETIME_SECONDS = 120


def record_pid(out_dir, name):
    tmp = os.path.join(out_dir, name + ".pid.tmp")
    with open(tmp, "w") as f:
        f.write(str(os.getpid()))
    os.replace(tmp, os.path.join(out_dir, name + ".pid"))


def tree(out_dir, name, depth):
    """Records its PID, spawns one child (the last level is spawned detached), then idles."""
    if depth > 0:
        flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP if depth == 1 else 0
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "tree", out_dir, name + "x", str(depth - 1)],
                         creationflags=flags, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True)
    record_pid(out_dir, name)
    time.sleep(LIFETIME_SECONDS)


def echo(args):
    """Reports argv, environment, cwd, console window and stdin; writes to stderr; exits with 7."""
    report = dict(argv=args, env=os.environ.get("WINJOB_TEST_VAR"), cwd=os.getcwd(),
                  console_window=ctypes.windll.kernel32.GetConsoleWindow(), stdin=sys.stdin.read())
    sys.stdout.write(json.dumps(report))
    sys.stderr.write("stderr-marker")
    sys.exit(7)


def marker(path):
    with open(path, "w") as f:
        f.write("ran")


def owner(out_dir):
    """Stands in for the runner: owns a job with a process tree, then idles until killed."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import winjob
    job = winjob.create_job()
    winjob.launch_in_job(job, [sys.executable, os.path.abspath(__file__), "tree", out_dir, "t", "2"])
    record_pid(out_dir, "owner")
    time.sleep(LIFETIME_SECONDS)


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "tree":
        tree(sys.argv[2], sys.argv[3], int(sys.argv[4]))
    elif mode == "echo":
        echo(sys.argv[2:])
    elif mode == "marker":
        marker(sys.argv[2])
    elif mode == "owner":
        owner(sys.argv[2])
