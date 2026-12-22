"""Isolated tests for winjob.py. Run from the repository root:

    python -m unittest discover -s tests -p "test_winjob.py" -v

Every process touched here is created by the tests themselves.
"""
import ctypes
import json
import msvcrt
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from ctypes import wintypes

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import winjob  # noqa: E402

CHILD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "winjob_child.py")
PY = getattr(sys, "_base_executable", None) or sys.executable    # in a venv sys.executable is a redirector with its own PID
TREE_NAMES = ("t", "tx", "txx")  # process, child, detached grandchild


def wait_for(predicate, timeout=15.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def handle_count():
    count = wintypes.DWORD()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    assert kernel32.GetProcessHandleCount(kernel32.GetCurrentProcess(), ctypes.byref(count))
    return count.value


class WinJobTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="winjob_test_")
        self.jobs = []
        self.processes = []
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for process in self.processes:
            process.close()
        for job in self.jobs:
            if not job.closed:
                job.close()  # kill-on-close ends anything still running
        wait_for(lambda: self._rmtree(), timeout=5)

    def _rmtree(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        return not os.path.exists(self.tmp)

    def job(self):
        job = winjob.create_job()
        self.jobs.append(job)
        return job

    def track(self, process):
        self.processes.append(process)
        return process

    def read_pid(self, name):
        with open(os.path.join(self.tmp, name + ".pid")) as f:
            return int(f.read())

    def start_tree(self, job):
        """Process -> child -> detached grandchild, all recorded with their creation times."""
        process = self.track(winjob.launch_in_job(job, [PY, CHILD, "tree", self.tmp, "t", "2"]))
        self.assertTrue(wait_for(lambda: all(os.path.exists(os.path.join(self.tmp, n + ".pid"))
                                             for n in TREE_NAMES)), "process tree did not start")
        pids = {name: self.read_pid(name) for name in TREE_NAMES}
        self.assertEqual(pids["t"], process.pid)
        self.assertEqual(len(set(pids.values())), 3)
        times = {name: winjob.process_creation_time(pid) for name, pid in pids.items()}
        self.assertTrue(all(times.values()))
        return process, pids, times

    def assert_tree_dead(self, pids, times, timeout=5.0):
        def all_dead():
            return not any(winjob.is_pid_alive(pids[n], times[n]) for n in pids)
        self.assertTrue(wait_for(all_dead, timeout=timeout),
                        "still alive: %s" % [n for n in pids if winjob.is_pid_alive(pids[n], times[n])])


class JobCreationTests(WinJobTestCase):
    def test_job_has_kill_on_close_limit(self):
        job = self.job()
        self.assertTrue(job.limit_flags() & winjob.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
        self.assertEqual(job.active_pids(), [])

    def test_closed_job_rejects_use(self):
        job = self.job()
        job.close()
        self.assertTrue(job.closed)
        job.close()  # idempotent
        with self.assertRaises(ValueError):
            job.terminate()


class LaunchTests(WinJobTestCase):
    def test_suspended_process_does_not_run_until_resumed(self):
        marker = os.path.join(self.tmp, "marker.txt")
        process = self.track(winjob.launch_suspended([PY, CHILD, "marker", marker]))
        self.assertGreater(process.pid, 0)
        self.assertTrue(winjob.is_pid_alive(process.pid, process.creation_time))
        time.sleep(1.5)
        self.assertFalse(os.path.exists(marker), "process ran while suspended")
        self.assertIsNone(process.exit_code())
        process.resume()
        self.assertEqual(process.wait(15), 0)
        self.assertTrue(os.path.exists(marker))
        with self.assertRaises(ValueError):
            process.resume()

    def test_process_is_in_the_job_before_it_runs(self):
        job = self.job()
        marker = os.path.join(self.tmp, "marker.txt")
        process = self.track(winjob.launch_suspended([PY, CHILD, "marker", marker]))
        self.assertFalse(winjob.is_pid_in_job(process.pid, job))
        job.assign(process)
        self.assertTrue(winjob.is_pid_in_job(process.pid, job))
        self.assertTrue(winjob.is_pid_in_job(process.pid))
        self.assertEqual(job.active_pids(), [process.pid])
        self.assertFalse(os.path.exists(marker))
        process.resume()
        self.assertEqual(process.wait(15), 0)
        self.assertTrue(job.wait_empty(5))

    def test_stdio_arguments_environment_cwd_and_exit_code(self):
        job = self.job()
        tricky = ["plain", "with space", 'quo"te', "back\\slash\\", "", "àè€", "a&b|c>d", "%PATH%"]
        in_path, out_path, err_path = (os.path.join(self.tmp, n) for n in ("in.txt", "out.txt", "err.txt"))
        with open(in_path, "w") as f:
            f.write("stdin-payload")
        env = dict(os.environ, WINJOB_TEST_VAR="value with space", PYTHONIOENCODING="utf-8")
        with open(in_path, "rb") as fin, open(out_path, "wb") as fout, open(err_path, "wb") as ferr:
            process = self.track(winjob.launch_in_job(job, [PY, CHILD, "echo", *tricky], cwd=self.tmp, env=env,
                                                      stdin=fin, stdout=fout, stderr=ferr.fileno()))
        self.assertEqual(process.wait(15), 7)
        self.assertEqual(process.exit_code(), 7)
        with open(out_path, encoding="utf-8") as f:
            report = json.load(f)
        self.assertEqual(report["argv"], tricky)
        self.assertEqual(report["env"], "value with space")
        self.assertEqual(os.path.normcase(os.path.realpath(report["cwd"])),
                         os.path.normcase(os.path.realpath(self.tmp)))
        self.assertEqual(report["stdin"], "stdin-payload")
        self.assertEqual(report["console_window"], 0, "child has a visible console window")
        with open(err_path) as f:
            self.assertEqual(f.read(), "stderr-marker")

    def test_default_stdio_is_nul(self):
        job = self.job()
        process = self.track(winjob.launch_in_job(job, [PY, CHILD, "echo"]))
        self.assertEqual(process.wait(15), 7)

    def test_only_the_three_std_handles_are_inherited(self):
        # A file handle inherited by a live child cannot be deleted on Windows.
        def leaked(spawn):
            path = os.path.join(self.tmp, "leak-%d.bin" % time.monotonic_ns())
            f = open(path, "wb")
            os.set_handle_inheritable(msvcrt.get_osfhandle(f.fileno()), True)
            stop = spawn()
            f.close()
            try:
                os.remove(path)
                return False
            except PermissionError:
                return True
            finally:
                stop()

        def with_winjob():
            job = winjob.create_job()
            process = winjob.launch_in_job(job, [PY, "-c", "import time; time.sleep(60)"])

            def stop():
                job.terminate()
                process.close()
                job.close()
            return stop

        def with_inheriting_popen():
            popen = subprocess.Popen([PY, "-c", "import time; time.sleep(60)"], close_fds=False)

            def stop():
                popen.kill()
                popen.wait()
            return stop

        self.assertTrue(leaked(with_inheriting_popen), "control failed: the check cannot detect inheritance")
        self.assertFalse(leaked(with_winjob), "an unrelated inheritable handle reached the child")


class TreeTerminationTests(WinJobTestCase):
    def test_terminate_job_ends_child_and_detached_grandchild(self):
        job = self.job()
        process, pids, times = self.start_tree(job)
        for name, pid in pids.items():
            self.assertTrue(winjob.is_pid_alive(pid, times[name]), name)
            self.assertTrue(winjob.is_pid_in_job(pid, job), "%s escaped the job" % name)
        self.assertTrue(set(pids.values()) <= set(job.active_pids()))
        started = time.monotonic()
        job.terminate(42)
        self.assertTrue(job.wait_empty(5))
        self.assert_tree_dead(pids, times)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(process.wait(5), 42)
        self.assertEqual(job.active_pids(), [])

    def test_closing_the_job_handle_ends_the_tree(self):
        job = self.job()
        _process, pids, times = self.start_tree(job)
        job.close()
        self.assert_tree_dead(pids, times)

    def test_tree_dies_when_the_owner_process_is_killed(self):
        owner = subprocess.Popen([PY, CHILD, "owner", self.tmp], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            names = TREE_NAMES + ("owner",)
            self.assertTrue(wait_for(lambda: all(os.path.exists(os.path.join(self.tmp, n + ".pid"))
                                                 for n in names)), "owner tree did not start")
            pids = {n: self.read_pid(n) for n in TREE_NAMES}
            times = {n: winjob.process_creation_time(p) for n, p in pids.items()}
            self.assertTrue(all(winjob.is_pid_alive(pids[n], times[n]) for n in pids))
            self.assertEqual(self.read_pid("owner"), owner.pid)
        finally:
            owner.kill()
            owner.wait()
        self.assert_tree_dead(pids, times)

    def test_killing_only_the_process_leaves_descendants_until_job_terminates(self):
        job = self.job()
        process, pids, times = self.start_tree(job)
        process.kill(9)
        self.assertEqual(process.wait(5), 9)
        time.sleep(1)
        self.assertTrue(winjob.is_pid_alive(pids["tx"], times["tx"]))
        self.assertTrue(winjob.is_pid_alive(pids["txx"], times["txx"]))
        job.terminate()
        self.assert_tree_dead(pids, times)


class PidInspectionTests(WinJobTestCase):
    def test_alive_and_creation_time_guard_against_pid_reuse(self):
        own_time = winjob.process_creation_time(os.getpid())
        self.assertIsInstance(own_time, int)
        self.assertTrue(winjob.is_pid_alive(os.getpid()))
        self.assertTrue(winjob.is_pid_alive(os.getpid(), own_time))
        self.assertFalse(winjob.is_pid_alive(os.getpid(), own_time + 1))

    def test_exited_process_is_not_alive(self):
        job = self.job()
        process = self.track(winjob.launch_in_job(job, [PY, "-c", "pass"]))
        self.assertIsInstance(process.creation_time, int)
        self.assertEqual(process.creation_time, winjob.process_creation_time(process.pid))
        self.assertEqual(process.wait(15), 0)
        self.assertFalse(winjob.is_pid_alive(process.pid))
        self.assertFalse(winjob.is_pid_alive(process.pid, process.creation_time))

    def test_invalid_pids(self):
        for pid in (0, -1, 0x7FFFFFF0):
            self.assertFalse(winjob.is_pid_alive(pid))
            self.assertIsNone(winjob.process_creation_time(pid))
        with self.assertRaises(OSError) as ctx:
            winjob.is_pid_in_job(0x7FFFFFF0)
        self.assertEqual(ctx.exception.winerror, 87)

    def test_is_pid_in_job_reports_membership(self):
        job = self.job()
        self.assertIsInstance(winjob.is_pid_in_job(os.getpid()), bool)
        self.assertFalse(winjob.is_pid_in_job(os.getpid(), job))

    def test_ancestor_processes_includes_verified_parents_and_rejects_reused_pids(self):
        chain = winjob.ancestor_processes()
        self.assertGreaterEqual(len(chain), 1)
        self.assertEqual(chain[0], (os.getpid(), winjob.process_creation_time(os.getpid())))

        job = self.job()
        process, pids, times = self.start_tree(job)
        child_chain = winjob.ancestor_processes(pids["tx"])
        self.assertIn((pids["tx"], times["tx"]), child_chain)
        self.assertIn((pids["t"], times["t"]), child_chain)
        self.assertIn((os.getpid(), winjob.process_creation_time(os.getpid())), child_chain)

        # Simulate PID reuse: parent's reported creation_time is newer than child's creation_time
        real_ct = winjob.process_creation_time

        def fake_ct(pid):
            if pid == pids["t"]:
                return times["tx"] + 10_000_000
            return real_ct(pid)

        with unittest.mock.patch.object(winjob, "process_creation_time", side_effect=fake_ct):
            cut_chain = winjob.ancestor_processes(pids["tx"])
        self.assertEqual(cut_chain, [(pids["tx"], times["tx"])])
        self.assertEqual(winjob.ancestor_processes(-1), [])
        self.assertEqual(winjob.ancestor_processes(0), [])


class ErrorHandlingTests(WinJobTestCase):
    def test_rejects_command_lines_and_non_executables(self):
        with self.assertRaises(TypeError):
            winjob.launch_suspended("python -c pass")
        with self.assertRaises(TypeError):
            winjob.launch_suspended([])
        with self.assertRaises(TypeError):
            winjob.launch_suspended([PY, 1])
        script = os.path.join(self.tmp, "run.bat")
        with open(script, "w") as f:
            f.write("@echo off\n")
        with self.assertRaises(ValueError):
            winjob.launch_suspended([script])

    def test_missing_executable_and_cwd_report_winerror(self):
        with self.assertRaises(FileNotFoundError) as ctx:
            winjob.launch_suspended([os.path.join(self.tmp, "nope.exe")])
        self.assertEqual(ctx.exception.winerror, 2)
        with self.assertRaises(OSError) as ctx:
            winjob.launch_suspended([PY, "-c", "pass"], cwd=os.path.join(self.tmp, "missing"))
        self.assertEqual(ctx.exception.winerror, 267)

    def test_create_process_failure_carries_winerror_and_leaks_nothing(self):
        fake = os.path.join(self.tmp, "fake.exe")
        with open(fake, "wb") as f:
            f.write(b"not a real executable")
        winjob.create_job().close()
        before = handle_count()
        for _ in range(20):
            with self.assertRaises(OSError) as ctx:
                winjob.launch_suspended([fake])
            # ERROR_BAD_EXE_FORMAT or ERROR_EXE_MACHINE_TYPE_MISMATCH, depending on the Windows build
            self.assertIn(ctx.exception.winerror, (193, 216))
            self.assertIn("CreateProcessW failed", str(ctx.exception))
        self.assertLessEqual(handle_count() - before, 2)

    def test_process_is_in_the_job_before_it_starts(self):
        """An owner that dies between creation and resume must not leave a suspended process."""
        owner = (f"import os, sys; sys.path.insert(0, {os.path.dirname(CHILD)!r} + '/..'); import winjob\n"
                 "# the first call after CreateProcessW, before launch_in_job gets the process\n"
                 "winjob._creation_time_of = lambda handle: ("
                 "print(winjob._k32.GetProcessId(winjob.w.HANDLE(handle)), flush=True), os._exit(0))\n"
                 "winjob.launch_in_job(winjob.create_job(), [sys.executable, '-c', 'import time; time.sleep(60)'])")
        done = subprocess.run([PY, "-c", owner], capture_output=True, text=True, timeout=30)
        pid = int(done.stdout)
        try:
            self.assertTrue(wait_for(lambda: not winjob.is_pid_alive(pid), 5), "a suspended process was left behind")
        finally:
            if winjob.is_pid_alive(pid):
                subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)

    def test_closed_job_launches_nothing(self):
        job = self.job()
        job.close()
        marker = os.path.join(self.tmp, "marker.txt")
        before = handle_count()
        with self.assertRaises(ValueError):
            winjob.launch_in_job(job, [PY, CHILD, "marker", marker])
        time.sleep(1.5)
        self.assertFalse(os.path.exists(marker), "process ran although its job was closed")
        self.assertLessEqual(handle_count() - before, 2)

    def test_repeated_cycles_do_not_leak_handles(self):
        def cycle():
            job = winjob.create_job()
            process = winjob.launch_in_job(job, [PY, "-c", "import time; time.sleep(30)"])
            job.terminate()
            self.assertIsNotNone(process.wait(5))
            process.close()
            job.close()

        cycle()
        before = handle_count()
        for _ in range(15):
            cycle()
        self.assertLessEqual(handle_count() - before, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
