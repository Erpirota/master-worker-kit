"""Tests for the bootstrapper (bootstrap.py) and for the runner start it gives the bridge:

    bridge -> bootstrapper (exits) -> runner -> worker

Run from the repository root:

    python -m unittest discover -s tests -p "test_bootstrap.py" -v

The Worker is tests/fake_worker.py. Each test uses its own temporary job store; the only processes
killed here (taskkill included) are the ones the tests create.
"""
import contextlib
import ctypes
import functools
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import venv
from ctypes import wintypes as w
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
import bootstrap  # noqa: E402
import bridgecore  # noqa: E402
import jobstore  # noqa: E402
import runner  # noqa: E402
import winjob  # noqa: E402
from bridgecore import BridgeError  # noqa: E402
from test_bridgecore import BridgeTestCase, wait_for  # noqa: E402

PY = getattr(sys, "_base_executable", None) or sys.executable    # in a venv sys.executable is a redirector with its own PID
BOOTSTRAP = os.path.join(ROOT, "bootstrap.py")
SYSTEM32 = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32")
TASKKILL = os.path.join(SYSTEM32, "taskkill.exe")
NOT_PYTHON = os.path.join(SYSTEM32, "whoami.exe")      # a real program that is no bootstrapper
TREE = ("worker", "child", "grandchild")

# What the MCP server is to a Master client: a process that starts a job and stays alive.
SERVER_SCRIPT = """
import json, sys, time
sys.path.insert(0, {root!r})
import bridgecore
args = json.loads(sys.argv[1])
bridge = bridgecore.Bridge(**args["bridge"])
started = bridge.execute("antigravity", "Fai il lavoro.", args["work"], timeout_seconds=60)
print(json.dumps({{"job_id": started["job_id"], "runner": started["runner"]}}), flush=True)
time.sleep(300)
"""


class _ProcessEntry(ctypes.Structure):
    _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", w.DWORD), ("cntThreads", w.DWORD),
                ("th32ParentProcessID", w.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", w.DWORD),
                ("szExeFile", ctypes.c_wchar * 260)]


def parent_pid(pid):
    """Parent PID as the process table reports it (what taskkill /T follows), or None."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = w.HANDLE
    k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = [w.HANDLE, ctypes.POINTER(_ProcessEntry)]
    k32.CloseHandle.argtypes = [w.HANDLE]
    snapshot = k32.CreateToolhelp32Snapshot(0x2, 0)
    try:
        entry = _ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        more = k32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            if entry.th32ProcessID == pid:
                return int(entry.th32ParentProcessID)
            more = k32.Process32NextW(snapshot, ctypes.byref(entry))
        return None
    finally:
        k32.CloseHandle(snapshot)


def ref_of(info):
    return info["pid"], info["creation_time"]


class BootstrapTestCase(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.tree_dir = os.path.join(self.tmp, "tree")
        os.makedirs(self.tree_dir)

    def configure_tree(self, **config):
        self.configure(tree_dir=self.tree_dir, **config)

    def tree(self):
        self.assertTrue(wait_for(lambda: all(os.path.exists(os.path.join(self.tree_dir, n + ".pid")) for n in TREE)),
                        "fake worker tree did not start")
        refs = {}
        for name in TREE:
            with open(os.path.join(self.tree_dir, name + ".pid")) as f:
                pid = int(f.read())
            refs[name] = (pid, winjob.process_creation_time(pid))
        self.assertTrue(all(created for _, created in refs.values()), refs)
        return refs

    def alive(self, refs):
        return sorted(name for name, ref in refs.items() if winjob.is_pid_alive(*ref))

    def live_process(self):
        popen = subprocess.Popen([PY, "-c", "import time; time.sleep(120)"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.sleepers.append(popen)
        return popen, {"pid": popen.pid, "creation_time": winjob.process_creation_time(popen.pid)}

    def create_job(self, work=None, timeout_seconds=60):
        """A job as execute() creates it, without starting anything."""
        return self.bridge._create_job("execute", "antigravity", PY, work or self.workdir(), "Fai il lavoro.", None,
                                       timeout_seconds, False, "auto")

    def status(self, job_id):
        return self.bridge.store.get_status(job_id)

    def heartbeat_seq(self, job_id):
        return (self.bridge.store.get_heartbeat(job_id) or {}).get("seq", 0)


class TreeKillSurvivalTests(BootstrapTestCase):
    def test_runner_and_worker_survive_the_tree_kill_of_the_mcp_server(self):
        work = self.workdir()
        self.configure_tree(duration=6, progressive=True)
        server = subprocess.Popen(
            [PY, "-c", SERVER_SCRIPT.format(root=ROOT), json.dumps({"bridge": self.bridge_args(), "work": work})],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        self.sleepers.append(server)
        try:
            line = server.stdout.readline()
        finally:
            server.stdout.close()
        self.assertTrue(line.strip(), "the fake MCP server did not start a job")
        info = json.loads(line)
        job_id, runner_ref = info["job_id"], ref_of(info["runner"])
        bootstrapper = info["runner"]["bootstrapper"]
        refs = self.tree()

        # fake MCP server -> bootstrapper (already gone) -> runner -> fake worker
        self.assertFalse(winjob.is_pid_alive(*ref_of(bootstrapper)), "the bootstrapper is still running")
        self.assertEqual(bootstrapper["exit_code"], 0)
        self.assertEqual(parent_pid(runner_ref[0]), bootstrapper["pid"])
        self.assertNotEqual(parent_pid(runner_ref[0]), server.pid)
        self.assertEqual(parent_pid(refs["worker"][0]), runner_ref[0])
        self.assertEqual(ref_of(self.status(job_id)["runner"]), runner_ref)
        self.assertIsNone(server.poll())

        # Exactly what a host runs when it closes the MCP server.
        kill = subprocess.run([TASKKILL, "/PID", str(server.pid), "/T", "/F"], capture_output=True, text=True,
                              errors="replace")
        self.assertEqual(kill.returncode, 0, kill.stdout + kill.stderr)
        self.assertEqual(server.wait(10), 1)                                    # the MCP server is dead
        self.assertFalse(winjob.is_pid_alive(*ref_of(bootstrapper)))            # so is the bootstrapper
        killed = {int(pid) for pid in re.findall(r"\d+", kill.stdout)}
        self.assertIn(server.pid, killed)
        self.assertFalse(killed & ({runner_ref[0]} | {pid for pid, _ in refs.values()}), kill.stdout)

        seq = self.heartbeat_seq(job_id)
        time.sleep(1.5)
        self.assertTrue(winjob.is_pid_alive(*runner_ref), "the runner died with the MCP server")
        self.assertEqual(self.alive(refs), sorted(TREE))                        # fake worker and its children
        self.assertGreater(self.heartbeat_seq(job_id), seq, "the heartbeat stopped")

        # A new bridge follows the same job to its end.
        restarted = self.new_bridge()
        self.assertEqual(restarted.poll(job_id)["liveness"], "runner_alive")
        view = self.finished(job_id, bridge=restarted)
        self.assertEqual((view["state"], view["worker_status"]), ("SUCCEEDED", "SUCCESS"), view)
        self.assertEqual((view["exit"]["reason"], view["finalized_by"]), ("exited", "runner"))
        self.assertTrue(os.path.isfile(os.path.join(view["job_dir"], "result.json")))
        self.assertNotIn("written_by", view["result"])                         # the runner's own result
        self.assertEqual(bridgecore.bridge_status(view), "SUCCESS")

        # Nothing is left behind.
        self.assertTrue(wait_for(lambda: not winjob.is_pid_alive(*runner_ref), 10), "the runner did not exit")
        self.assertTrue(wait_for(lambda: not self.alive(refs), 6), "still alive: %s" % self.alive(refs))
        self.assertIsNone(restarted.store.lock_owner(work))

    def test_runner_started_directly_by_the_server_is_what_the_tree_kill_reaches(self):
        """The reason the bootstrapper exists: without it the same kill ends the job."""
        work = self.workdir()
        self.configure_tree(duration=30)
        created = self.create_job(work)
        code = ("import sys, time; sys.path.insert(0, %r); import winjob; "
                "p = winjob.launch_suspended([sys.executable, %r, '--job-dir', %r]); p.resume(); "
                "print(p.pid, flush=True); time.sleep(300)"
                % (ROOT, os.path.join(ROOT, "runner.py"), created["job_dir"]))
        server = subprocess.Popen([PY, "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        self.sleepers.append(server)
        try:
            runner_pid = int(server.stdout.readline())
        finally:
            server.stdout.close()
        runner_ref = (runner_pid, winjob.process_creation_time(runner_pid))
        refs = self.tree()
        self.assertEqual(parent_pid(runner_pid), server.pid)
        subprocess.run([TASKKILL, "/PID", str(server.pid), "/T", "/F"], capture_output=True)
        self.assertTrue(wait_for(lambda: not winjob.is_pid_alive(*runner_ref), 10))
        self.assertTrue(wait_for(lambda: not self.alive(refs), 6))
        view = self.finished(created["job_id"])
        self.assertEqual((view["state"], view["exit"]["reason"]), ("CRASHED", "runner_gone"))


class StartTests(BootstrapTestCase):
    def test_execute_returns_a_verified_runner_without_waiting_for_worker(self):
        self.configure(duration=5)
        before = time.monotonic()
        started = self.bridge.execute("antigravity", "Fai il lavoro.", self.workdir())
        self.assertLess(time.monotonic() - before, 4.0)
        info = started["runner"]
        self.assertEqual(info["confirmed"], "recorded")
        self.assertTrue(winjob.is_pid_alive(*ref_of(info)))
        self.assertFalse(winjob.is_pid_alive(*ref_of(info["bootstrapper"])))    # gone before execute returned
        self.assertNotEqual(info["pid"], info["bootstrapper"]["pid"])
        view = self.bridge.poll(started["job_id"])
        self.assertEqual((view["state"], view["liveness"]), ("RUNNING", "runner_alive"))    # never "starting"
        status = self.status(started["job_id"])
        self.assertEqual(ref_of(status["runner"]), ref_of(info))                # the runner, not the bootstrapper
        record = runner.read_bootstrap(started["job_dir"])
        self.assertEqual(ref_of(record["runner"]), ref_of(info))
        self.assertEqual(ref_of(record["bootstrapper"]), ref_of(info["bootstrapper"]))
        self.assertIsNone(record["error"])
        self.assertEqual(self.finished(started["job_id"])["state"], "SUCCEEDED")

    def test_bootstrapper_pid_cannot_be_reused_while_the_runner_lives(self):
        self.configure(duration=3)
        started = self.bridge.execute("antigravity", "Fai il lavoro.", self.workdir())
        info = started["runner"]
        boot_pid, boot_created = ref_of(info["bootstrapper"])
        self.assertTrue(runner.read_bootstrap(started["job_dir"])["pid_pinned"])
        # The process has ended, yet its PID still names it: Windows cannot give it to anyone else.
        self.assertFalse(winjob.is_pid_alive(boot_pid, boot_created))
        self.assertEqual(winjob.process_creation_time(boot_pid), boot_created)
        self.assertEqual(self.finished(started["job_id"])["state"], "SUCCEEDED")
        self.assertTrue(wait_for(lambda: not winjob.is_pid_alive(*ref_of(info)), 10))
        self.assertTrue(wait_for(lambda: winjob.process_creation_time(boot_pid) != boot_created, 10),
                        "the bootstrapper's PID is still pinned after the runner ended")

    def test_three_consecutive_executions(self):
        work = self.workdir()
        self.configure_tree(duration=0.5)
        runners, bootstrappers = [], []
        for _ in range(3):
            for name in TREE:
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(self.tree_dir, name + ".pid"))
            started = self.bridge.execute("antigravity", "Fai il lavoro.", work)
            runners.append(ref_of(started["runner"]))
            bootstrappers.append(ref_of(started["runner"]["bootstrapper"]))
            refs = self.tree()
            view = self.finished(started["job_id"])
            self.assertEqual((view["state"], view["worker_status"]), ("SUCCEEDED", "SUCCESS"), view)
            self.assertTrue(wait_for(lambda: not winjob.is_pid_alive(*runners[-1]), 10))
            self.assertTrue(wait_for(lambda: not self.alive(refs), 6))
            self.assertIsNone(self.bridge.store.lock_owner(work))
        self.assertEqual(len(set(runners)), 3)
        self.assertEqual(len(set(bootstrappers)), 3)
        self.assertFalse(any(winjob.is_pid_alive(*ref) for ref in runners + bootstrappers))
        self.assertEqual([j["state"] for j in self.bridge.jobs(working_dir=work)], ["SUCCEEDED"] * 3)


class BootstrapFailureTests(BootstrapTestCase):
    def assert_not_started(self, work, detail_text):
        job_id = self.bridge.store._job_ids()[0]
        view = self.bridge.poll(job_id)
        self.assertEqual((view["state"], view["exit"]["reason"]), ("CRASHED", "runner_not_started"), view)
        self.assertIn(detail_text, view["exit"]["detail"])
        self.assertIsNone(view["worker_status"])
        self.assertFalse(os.path.exists(self.record_path), "worker was launched")
        self.assertIsNone(self.bridge.store.lock_owner(work))
        return view

    def test_bootstrapper_records_its_own_failure(self):
        job_dir = tempfile.mkdtemp(dir=self.tmp)
        with mock.patch.object(bootstrap.winjob, "launch_suspended", side_effect=OSError("boom")), \
                mock.patch("sys.stderr"):
            self.assertEqual(bootstrap.main([job_dir]), 1)
        record = runner.read_bootstrap(job_dir)
        self.assertIsNone(record["runner"])
        self.assertIn("boom", record["error"])
        self.assertEqual(record["bootstrapper"]["pid"], os.getpid())
        self.assertEqual(bootstrap.main([]), 1)

    def test_bootstrapper_that_fails_leaves_a_crashed_job_with_the_reason(self):
        work = self.workdir()
        broken = functools.partial(runner.start_runner, python=NOT_PYTHON)
        with mock.patch.object(bridgecore.runner, "start_runner", broken):
            with self.assertRaisesRegex(BridgeError, "runner could not be started: the bootstrapper exited"):
                self.bridge.execute("antigravity", "Fai il lavoro.", work)
        view = self.assert_not_started(work, "the bootstrapper failed before a runner existed")
        status = self.status(view["job_id"])
        self.assertIsNone(status.get("runner"))
        self.assertEqual(status["recovery"]["bootstrap"]["written_by"], "bridge")
        self.assertFalse(os.path.exists(os.path.join(view["job_dir"], "runner.lock")))
        self.assertEqual(self.run_job(work)["state"], "SUCCEEDED")

    def test_bootstrapper_that_cannot_be_created(self):
        work = self.workdir()
        broken = functools.partial(runner.start_runner, python=os.path.join(self.tmp, "no-python.exe"))
        with mock.patch.object(bridgecore.runner, "start_runner", broken):
            with self.assertRaisesRegex(BridgeError, "the bootstrapper could not be created"):
                self.bridge.execute("antigravity", "Fai il lavoro.", work)
        self.assert_not_started(work, "could not be created")
        self.assertEqual(self.run_job(work)["state"], "SUCCEEDED")

    def test_runner_that_ends_before_recording_itself_is_not_a_started_job(self):
        work = self.workdir()
        real_start = runner.start_runner

        def refused(job_dir):
            with open(os.path.join(job_dir, "runner.lock"), "w") as f:     # the runner will refuse the job
                f.write("0")
            return real_start(job_dir)

        with mock.patch.object(bridgecore.runner, "start_runner", refused):
            with self.assertRaisesRegex(BridgeError, "ended before recording itself"):
                self.bridge.execute("antigravity", "Fai il lavoro.", work)
        view = self.assert_not_started(work, "was created by the bootstrapper but ended before recording itself")
        record = self.status(view["job_id"])["recovery"]["bootstrap"]
        self.assertFalse(winjob.is_pid_alive(*ref_of(record["runner"])))
        self.assertEqual(self.run_job(work)["state"], "SUCCEEDED")


class OutcomeTests(BootstrapTestCase):
    """Everything the runner did before the bootstrapper existed still works behind it."""

    def test_runner_crash_is_crashed_not_worker_failed(self):
        self.configure_tree(duration=40)
        started = self.bridge.execute("antigravity", "Fai il lavoro.", self.workdir())
        refs = self.tree()
        self.assertTrue(wait_for(lambda: self.phase_running(started["job_id"])))
        os.kill(started["runner"]["pid"], signal.SIGTERM)
        view = self.finished(started["job_id"])
        self.assertEqual((view["state"], view["exit"]["reason"], view["finalized_by"]),
                         ("CRASHED", "runner_gone", "recovery"))
        self.assertIsNone(view["worker_status"])
        self.assertEqual(self.alive(refs), [])                  # the runner's Job Object took the worker with it

    def test_worker_failure_is_worker_failed_not_crashed(self):
        self.configure(exit_code=3)
        view = self.run_job()
        self.assertEqual((view["state"], view["exit"]["reason"], view["finalized_by"]),
                         ("WORKER_FAILED", "exited", "runner"))
        self.assertEqual(view["result"]["transport"]["exit_code"], 3)

    def test_runner_started_but_worker_cannot_start(self):
        broken = os.path.join(self.tmp, "broken.exe")
        with open(broken, "wb") as f:
            f.write(b"not an executable")
        self.bridge.worker_path, self.bridge.worker_pre_args = broken, []
        started = self.bridge.execute("antigravity", "Fai il lavoro.", self.workdir())
        self.assertEqual(started["runner"]["confirmed"], "recorded")       # the runner did start
        view = self.finished(started["job_id"])
        self.assertEqual((view["state"], view["exit"]["reason"], view["finalized_by"]),
                         ("WORKER_FAILED", "launch_failed", "runner"))
        self.assertEqual(ref_of(self.status(started["job_id"])["runner"]), ref_of(started["runner"]))

    def test_cancel(self):
        self.configure_tree(duration=40)
        started = self.bridge.execute("antigravity", "Fai il lavoro.", self.workdir())
        refs = self.tree()
        self.assertTrue(wait_for(lambda: self.phase_running(started["job_id"])))
        self.assertTrue(self.bridge.cancel(started["job_id"])["accepted"])
        view = self.finished(started["job_id"], timeout=15)
        self.assertEqual((view["state"], view["exit"]["reason"]), ("CANCELLED", "cancel"))
        self.assertTrue(wait_for(lambda: not self.alive(refs), 3))

    def test_timeout(self):
        self.configure_tree(duration=40)
        started = self.bridge.execute("antigravity", "Fai il lavoro.", self.workdir(), timeout_seconds=2)
        refs = self.tree()
        view = self.finished(started["job_id"], timeout=20)
        self.assertEqual((view["state"], view["exit"]["reason"]), ("TIMED_OUT", "timeout"))
        self.assertTrue(wait_for(lambda: not self.alive(refs), 3))

    def test_directory_lock_and_single_runner_per_job(self):
        work = self.workdir()
        self.configure(duration=4)
        started = self.bridge.execute("antigravity", "Fai il lavoro.", work)
        with self.assertRaisesRegex(BridgeError, "is busy: job %s" % started["job_id"]):
            self.bridge.execute("antigravity", "Altro lavoro.", work)
        self.assertEqual(self.bridge.store._job_ids(), [started["job_id"]])
        # A second runner for the same job is refused by runner.lock and is not mistaken for the first.
        with self.assertRaisesRegex(runner.RunnerStartError, "ended before recording itself"):
            runner.start_runner(started["job_dir"])
        self.assertEqual(ref_of(self.status(started["job_id"])["runner"]), ref_of(started["runner"]))
        self.assertTrue(winjob.is_pid_alive(*ref_of(started["runner"])))
        view = self.finished(started["job_id"])
        self.assertEqual(view["state"], "SUCCEEDED")
        self.assertEqual(self.run_job(work)["state"], "SUCCEEDED")


class VirtualEnvironmentTests(BootstrapTestCase):
    def test_job_started_by_a_bridge_in_a_venv_succeeds(self):
        folder = os.path.join(self.tmp, "venv")
        venv.create(folder, with_pip=False)
        python = os.path.join(folder, "Scripts", "python.exe")
        code = "import sys; assert sys.prefix != sys.base_prefix\n" + SERVER_SCRIPT.format(root=ROOT)
        # The Worker is the venv's redirector too, as a Worker installed in a venv would be.
        args = {"bridge": dict(self.bridge_args(), worker_path=python), "work": self.workdir()}
        server = subprocess.Popen([python, "-c", code, json.dumps(args)], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(server.communicate)
        self.addCleanup(subprocess.run, [TASKKILL, "/PID", str(server.pid), "/T", "/F"], capture_output=True)
        line = server.stdout.readline()
        self.assertTrue(line.strip(), "no job was started")
        info = json.loads(line)
        self.assertEqual(info["runner"]["confirmed"], "recorded")
        self.assertEqual(ref_of(self.status(info["job_id"])["runner"]), ref_of(info["runner"]))
        view = self.finished(info["job_id"])
        self.assertEqual((view["state"], view["worker_status"]), ("SUCCEEDED", "SUCCESS"), view)


class RecoveryTests(BootstrapTestCase):
    def test_runner_is_followed_when_nobody_read_the_bootstrap_confirmation(self):
        """The bridge died between starting the bootstrapper and reading its answer."""
        self.configure(duration=3)
        created = self.create_job()
        done = subprocess.run([PY, BOOTSTRAP, created["job_dir"]], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        os.remove(os.path.join(created["job_dir"], bootstrap.RECORD_NAME))      # the confirmation is lost too
        restarted = self.new_bridge()
        self.assertEqual(restarted.poll(created["job_id"])["state"], "RUNNING")
        self.assertTrue(wait_for(lambda: restarted.poll(created["job_id"])["liveness"] == "runner_alive", 10))
        view = self.finished(created["job_id"], bridge=restarted)
        self.assertEqual((view["state"], view["worker_status"]), ("SUCCEEDED", "SUCCESS"), view)

    def test_live_runner_that_has_not_recorded_itself_keeps_the_job_running(self):
        work = self.workdir()
        created = self.create_job(work)
        job_id, store = created["job_id"], self.bridge.store
        store.startup_grace_s = 0
        process, ref = self.live_process()
        jobstore.write_json_atomic(os.path.join(created["job_dir"], bootstrap.RECORD_NAME),
                                   {"schema": 1, "runner": ref, "bootstrapper": ref, "error": None})
        report = store.recover(job_id)
        self.assertEqual((report["state"], report["liveness"], report["changed"]), ("RUNNING", "starting", False))
        self.assertIn(str(ref["pid"]), report["detail"])
        self.assertEqual(store.lock_owner(work), job_id)
        process.kill()
        process.wait()
        report = store.recover(job_id)
        self.assertEqual((report["state"], report["detail"]), ("CRASHED", "runner_not_started"))
        self.assertIn("ended before recording itself", self.status(job_id)["exit"]["detail"])
        self.assertIsNone(store.lock_owner(work))

    def test_pid_reuse_is_not_mistaken_for_the_started_runner(self):
        created = self.create_job()
        self.bridge.store.startup_grace_s = 0
        process, ref = self.live_process()
        reused = {"pid": ref["pid"], "creation_time": ref["creation_time"] - 10_000_000}
        jobstore.write_json_atomic(os.path.join(created["job_dir"], bootstrap.RECORD_NAME),
                                   {"schema": 1, "runner": reused, "bootstrapper": reused, "error": None})
        report = self.bridge.store.recover(created["job_id"])
        self.assertEqual((report["state"], report["detail"]), ("CRASHED", "runner_not_started"))
        self.assertIsNone(process.poll(), "the unrelated live process must not be touched")

    def test_bootstrapper_is_never_taken_for_the_runner(self):
        """A live bootstrapper and no runner is not a running job."""
        created = self.create_job()
        self.bridge.store.startup_grace_s = 0
        _, ref = self.live_process()
        jobstore.write_json_atomic(os.path.join(created["job_dir"], bootstrap.RECORD_NAME),
                                   {"schema": 1, "runner": None, "bootstrapper": ref, "error": "boom"})
        report = self.bridge.store.recover(created["job_id"])
        self.assertEqual((report["state"], report["detail"]), ("CRASHED", "runner_not_started"))
        self.assertIn("boom", self.status(created["job_id"])["exit"]["detail"])

    def test_job_without_bootstrap_evidence_still_gets_the_startup_grace(self):
        created = self.create_job()
        report = self.bridge.store.recover(created["job_id"])
        self.assertEqual((report["state"], report["liveness"]), ("RUNNING", "starting"))


class ConfirmRunnerTests(BootstrapTestCase):
    def test_confirmation_needs_pid_and_creation_time(self):
        created = self.create_job()
        job_dir, status_path = created["job_dir"], os.path.join(created["job_dir"], "status.json")
        process, ref = self.live_process()
        pid, created_at = ref["pid"], ref["creation_time"]
        self.assertEqual(runner.confirm_runner(job_dir, pid, created_at, timeout=0.3), "alive")
        status = runner.read_json(status_path)
        jobstore.write_json_atomic(status_path, dict(status, runner={"pid": pid, "creation_time": created_at - 1}))
        self.assertEqual(runner.confirm_runner(job_dir, pid, created_at, timeout=0.3), "alive")    # same PID only
        with self.assertRaisesRegex(runner.RunnerStartError, "ended before recording itself"):
            runner.confirm_runner(job_dir, pid, created_at - 2, timeout=0.3)    # not that process
        jobstore.write_json_atomic(status_path, dict(status, runner=ref))
        self.assertEqual(runner.confirm_runner(job_dir, pid, created_at, timeout=0.3), "recorded")
        process.kill()
        process.wait()
        self.assertEqual(runner.confirm_runner(job_dir, pid, created_at, timeout=0.3), "recorded")
        jobstore.write_json_atomic(status_path, status)
        with self.assertRaises(runner.RunnerStartError):
            runner.confirm_runner(job_dir, pid, created_at, timeout=0.3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
