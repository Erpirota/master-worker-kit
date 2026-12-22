"""Isolated tests for jobstore.py. Run from the repository root:

    python -m unittest discover -s tests -p "test_jobstore.py" -v

Each test uses its own temporary store root; the real %LOCALAPPDATA% store is never touched.
Every process touched here is created by the tests themselves.
"""
import _winapi
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import jobstore  # noqa: E402
import runner  # noqa: E402
import winjob  # noqa: E402

PY = getattr(sys, "_base_executable", None) or sys.executable    # in a venv sys.executable is a redirector with its own PID
FAKE_WORKER = os.path.join(ROOT, "tests", "fake_worker.py")
OLD = "2020-01-01T00:00:00.000Z"


def wait_for(predicate, timeout=20.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jobstore_test_")
        self._env_patch = mock.patch.dict(os.environ, {"CODEX_HOME": os.path.join(self.tmp, "codex_home")})
        self._env_patch.start()
        self.store = jobstore.JobStore(os.path.join(self.tmp, "store"))
        self.store.worker_exit_grace_s = 0.5
        self.sleepers = []
        self.background = []    # (pid, creation_time) of runners started by a test
        self.addCleanup(self._cleanup)
        self.addCleanup(self._env_patch.stop)

    def _cleanup(self):
        for popen in self.sleepers:
            if popen.poll() is None:
                popen.kill()
            popen.wait()
        for pid, created in self.background:
            if winjob.is_pid_alive(pid, created):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass  # it exited by itself between the check and the kill
        wait_for(lambda: not any(winjob.is_pid_alive(p, c) for p, c in self.background), timeout=10)
        wait_for(self._rmtree, timeout=10)

    def _rmtree(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        return not os.path.exists(self.tmp)

    # ---- helpers -----------------------------------------------------------------------

    def workdir(self, *parts):
        path = os.path.join(self.tmp, "work", *parts)
        os.makedirs(path, exist_ok=True)
        return path

    def new_job(self, working_dir=None, prompt="Fai il lavoro.", worker="antigravity", **kwargs):
        if working_dir is None:
            working_dir = self.workdir("p%d" % len(os.listdir(self.store.jobs_root)))
        return self.store.create_job(working_dir, prompt, PY, worker=worker, **kwargs)["job_id"]

    def set_status(self, job_id, **fields):
        status = self.store.get_status(job_id)
        status.update(fields)
        jobstore.write_json_atomic(os.path.join(self.store.job_dir(job_id), "status.json"), status)
        return status

    def write_file(self, job_id, name, content):
        with open(os.path.join(self.store.job_dir(job_id), name), "w", encoding="utf-8") as f:
            f.write(content)

    def status_bytes(self, job_id):
        with open(os.path.join(self.store.job_dir(job_id), "status.json"), "rb") as f:
            return f.read()

    def live_process(self):
        """A real running process and its {"pid", "creation_time"} reference."""
        popen = subprocess.Popen([PY, "-c", "import time; time.sleep(120)"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.sleepers.append(popen)
        created = winjob.process_creation_time(popen.pid)
        self.assertIsInstance(created, int)
        return popen, {"pid": popen.pid, "creation_time": created}

    def dead_process(self):
        """The reference of a process that existed and is now gone."""
        popen, ref = self.live_process()
        popen.kill()
        popen.wait()
        self.assertFalse(winjob.is_pid_alive(ref["pid"], ref["creation_time"]))
        return ref

    def lock_files(self):
        return [n for n in os.listdir(self.store.locks_root) if n.endswith(".lock")]


class JobCreationTests(StoreTestCase):
    def test_create_job(self):
        work = self.workdir("project")
        prompt = "Riga 1\r\nriga \"due\" àè€\n\n  fine  "
        created = self.store.create_job(work, prompt, PY, worker="antigravity", conversation_id="conv-1",
                                        continue_session=True, timeout_seconds=1234, use_sandbox=True)
        job_id, job_dir = created["job_id"], created["job_dir"]
        self.assertRegex(job_id, r"\A[0-9a-f]{32}\Z")
        self.assertEqual(job_dir, os.path.join(self.store.jobs_root, job_id))
        self.assertEqual(sorted(os.listdir(job_dir)), ["prompt.txt", "request.json", "status.json"])
        with open(os.path.join(job_dir, "prompt.txt"), encoding="utf-8", newline="") as f:
            self.assertEqual(f.read(), prompt)
        request = self.store.get_request(job_id)
        self.assertEqual(request["schema"], 1)
        self.assertEqual(request["job_id"], job_id)
        self.assertEqual(request["worker"], "antigravity")
        self.assertEqual(request["working_dir"], work)
        self.assertEqual(request["working_dir_key"], jobstore.working_dir_key(work))
        self.assertEqual((request["conversation_id"], request["continue_session"]), ("conv-1", True))
        self.assertEqual((request["timeout_seconds"], request["use_sandbox"], request["worker_path"]), (1234, True, PY))
        self.assertEqual((request["prompt_transport"], request["prompt_chars"]), ("auto", len(prompt)))
        self.assertEqual(request["created_by"]["pid"], os.getpid())
        status = self.store.get_status(job_id)
        self.assertEqual((status["state"], status["phase"], status["job_id"], status["worker"]),
                         ("RUNNING", "starting", job_id, "antigravity"))
        self.assertEqual(status["created_at"], request["created_at"])
        self.assertIsNotNone(jobstore.parse_iso(status["created_at"]))
        self.assertIsNone(self.store.get_result(job_id))
        self.assertIsNone(self.store.get_heartbeat(job_id))
        self.assertEqual(runner.load_request(job_dir)["job_id"], job_id)   # the runner accepts what the store writes

    def test_job_id_is_random_and_not_derived_from_the_directory(self):
        work = self.workdir("same")
        ids = set()
        for _ in range(5):
            job_id = self.new_job(work)
            self.assertNotIn("same", job_id)
            ids.add(job_id)
            self.set_status(job_id, state="SUCCEEDED", ended_at=jobstore.now_iso())
        self.assertEqual(len(ids), 5)

    def test_a_job_id_is_never_reused(self):
        first = self.new_job()
        fresh = "f" * 32
        with mock.patch.object(jobstore.JobStore, "_new_job_id", side_effect=[first, first, fresh]):
            second = self.new_job()
        self.assertEqual(second, fresh)
        self.assertEqual(self.store.get_request(first)["job_id"], first)

    def test_invalid_creation_arguments_leave_nothing_behind(self):
        for args in ((os.path.join(self.tmp, "missing"), "p"), (self.workdir("w"), "   "), (None, "p")):
            with self.assertRaises(jobstore.JobStoreError):
                self.store.create_job(args[0], args[1], PY, worker="antigravity")
        with self.assertRaises(jobstore.JobStoreError):
            self.store.create_job(self.workdir("w"), "p", PY, worker="antigravity", prompt_transport="stdin")
        with self.assertRaises(jobstore.JobStoreError):
            self.store.create_job(self.workdir("w"), "p", PY, worker="  ")
        self.assertEqual(os.listdir(self.store.jobs_root), [])
        self.assertEqual(self.lock_files(), [])

    def test_extra_fields_cannot_override_the_core_request(self):
        job_id = self.new_job(extra={"worker_pre_args": ["x"], "job_id": "evil", "working_dir": "C:\\"})
        request = self.store.get_request(job_id)
        self.assertEqual(request["worker_pre_args"], ["x"])
        self.assertEqual(request["job_id"], job_id)
        self.assertNotEqual(request["working_dir"], "C:\\")


class ReadWriteTests(StoreTestCase):
    def test_status_result_and_heartbeat_round_trip(self):
        job_id = self.new_job()
        job_dir = self.store.job_dir(job_id)
        self.set_status(job_id, phase="running", note="àè€")
        self.assertEqual(self.store.get_status(job_id)["note"], "àè€")
        jobstore.write_json_atomic(os.path.join(job_dir, "result.json"), {"schema": 1, "state": "SUCCEEDED"})
        jobstore.write_json_atomic(os.path.join(job_dir, "heartbeat.json"), {"seq": 3})
        self.assertEqual(self.store.get_result(job_id)["state"], "SUCCEEDED")
        self.assertEqual(self.store.get_heartbeat(job_id)["seq"], 3)
        job = self.store.get_job(job_id)
        self.assertEqual((job["job_id"], job["job_dir"]), (job_id, job_dir))
        self.assertEqual(job["status"]["phase"], "running")
        self.assertEqual(job["result"]["state"], "SUCCEEDED")
        self.assertEqual(job["heartbeat"]["seq"], 3)
        self.assertEqual(job["request"]["job_id"], job_id)

    def test_missing_job(self):
        missing = "0" * 32
        for call in (self.store.get_status, self.store.get_result, self.store.get_heartbeat, self.store.get_job,
                     self.store.request_cancel, self.store.recover, self.store.release_lock):
            with self.assertRaises(jobstore.JobNotFound):
                call(missing)

    def test_malformed_json_is_reported_not_guessed(self):
        job_id = self.new_job()
        self.write_file(job_id, "status.json", '{"state": "RUNN')
        self.write_file(job_id, "result.json", "[1, 2, 3]")
        self.write_file(job_id, "heartbeat.json", "\xff\xfe not json")
        for call in (self.store.get_status, self.store.get_result, self.store.get_heartbeat, self.store.get_job,
                     self.store.recover, self.store.request_cancel):
            with self.assertRaises(jobstore.JobCorrupt):
                call(job_id)
        listed = self.store.list_jobs()
        self.assertEqual([(j["job_id"], j["state"]) for j in listed], [(job_id, "CORRUPT")])
        self.assertIn("status.json", listed[0]["error"])
        self.assertEqual(self.store.recover_all()[0]["state"], "CORRUPT")
        self.assertEqual(self.store.cleanup_jobs(0, dry_run=False)["kept"], {job_id: "unreadable"})
        self.assertTrue(os.path.isdir(self.store.job_dir(job_id)))

    def test_missing_status_file_is_corrupt(self):
        job_id = self.new_job()
        os.remove(os.path.join(self.store.job_dir(job_id), "status.json"))
        with self.assertRaises(jobstore.JobCorrupt):
            self.store.get_status(job_id)


class AtomicJsonTests(StoreTestCase):
    def hammer(self, readers, writers, writes):
        path = os.path.join(self.tmp, "file.json")
        payload = {"filler": "x" * 150000}
        jobstore.write_json_atomic(path, dict(payload, writer=-1, seq=0))
        stop = threading.Event()
        problems, reads = [], [0]

        def reader():
            while not stop.is_set():
                try:
                    data = jobstore.read_json(path)
                    if len(data["filler"]) != 150000:
                        problems.append("short payload")
                    reads[0] += 1
                except Exception as error:
                    problems.append("reader: %r" % error)

        def writer(index):
            try:
                for seq in range(1, writes + 1):
                    jobstore.write_json_atomic(path, dict(payload, writer=index, seq=seq))
            except Exception as error:
                problems.append("writer: %r" % error)

        reader_threads = [threading.Thread(target=reader, daemon=True) for _ in range(readers)]
        writer_threads = [threading.Thread(target=writer, args=(i,), daemon=True) for i in range(writers)]
        for t in reader_threads + writer_threads:
            t.start()
        for t in writer_threads:
            t.join(120)
        stop.set()
        for t in reader_threads:
            t.join(10)
        self.assertEqual(problems, [])
        self.assertGreater(reads[0], 10)    # the readers really ran; how often depends on the machine load
        self.assertEqual(jobstore.read_json(path)["seq"], writes)
        self.assertEqual([n for n in os.listdir(self.tmp) if n.endswith(".tmp")], [])

    def test_four_concurrent_readers_never_see_partial_json(self):
        self.hammer(readers=4, writers=1, writes=300)

    def test_concurrent_writers_and_readers(self):
        self.hammer(readers=4, writers=3, writes=100)

    def test_blocked_write_fails_explicitly_after_the_retry_window(self):
        path = os.path.join(self.tmp, "blocked.json")
        jobstore.write_json_atomic(path, {"v": 1})
        with open(path, "r"):   # a plain open() blocks the rename on Windows
            started = time.monotonic()
            with self.assertRaises(OSError):
                jobstore.write_json_atomic(path, {"v": 2}, retry_seconds=0.3)
            self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(jobstore.read_json(path), {"v": 1})
        self.assertEqual([n for n in os.listdir(self.tmp) if n.endswith(".tmp")], [])
        jobstore.write_json_atomic(path, {"v": 3})
        self.assertEqual(jobstore.read_json(path), {"v": 3})


class ListingTests(StoreTestCase):
    def make_three(self):
        work_a, work_b = self.workdir("a"), self.workdir("b")
        first = self.new_job(work_a)
        self.set_status(first, state="SUCCEEDED", ended_at=jobstore.now_iso(), exit={"reason": "exited"})
        time.sleep(0.01)
        second = self.new_job(work_b)
        self.set_status(second, state="TIMED_OUT", ended_at=jobstore.now_iso(), exit={"reason": "timeout"})
        time.sleep(0.01)
        third = self.new_job(work_a)     # allowed: the first job on work_a is terminal
        return first, second, third, work_a, work_b

    def test_listing_is_newest_first(self):
        first, second, third, work_a, _ = self.make_three()
        jobs = self.store.list_jobs()
        self.assertEqual([j["job_id"] for j in jobs], [third, second, first])
        self.assertEqual(jobs[0]["state"], "RUNNING")       # just created: still inside the startup grace
        self.assertEqual(jobs[0]["working_dir"], work_a)
        self.assertEqual(jobs[2]["exit_reason"], "exited")

    def test_filter_by_state(self):
        first, second, third, _, _ = self.make_three()
        self.assertEqual([j["job_id"] for j in self.store.list_jobs(state="SUCCEEDED")], [first])
        self.assertEqual([j["job_id"] for j in self.store.list_jobs(state="TIMED_OUT")], [second])
        self.assertEqual([j["job_id"] for j in self.store.list_jobs(state="RUNNING")], [third])
        self.assertEqual(self.store.list_jobs(state="CANCELLED"), [])

    def test_filter_by_working_dir(self):
        first, second, third, work_a, work_b = self.make_three()
        self.assertEqual([j["job_id"] for j in self.store.list_jobs(working_dir=work_a)], [third, first])
        self.assertEqual([j["job_id"] for j in self.store.list_jobs(working_dir=work_b.upper() + "\\")], [second])
        self.assertEqual(self.store.list_jobs(working_dir=self.workdir("c")), [])
        self.assertEqual([j["job_id"] for j in self.store.list_jobs(working_dir=work_a, state="SUCCEEDED")], [first])

    def test_limit(self):
        _, second, third, _, _ = self.make_three()
        self.assertEqual([j["job_id"] for j in self.store.list_jobs(limit=2)], [third, second])
        self.assertEqual(len(self.store.list_jobs()), 3)
        for bad in (0, -1, "2", 1.5, True):
            with self.assertRaises(ValueError):
                self.store.list_jobs(limit=bad)

    def test_foreign_entries_in_the_jobs_folder_are_ignored(self):
        job_id = self.new_job()
        os.makedirs(os.path.join(self.store.jobs_root, "not-a-job"))
        with open(os.path.join(self.store.jobs_root, "a" * 32), "w") as f:   # a file, not a directory
            f.write("x")
        self.assertEqual([j["job_id"] for j in self.store.list_jobs()], [job_id])


class CancelTests(StoreTestCase):
    def test_cancel_request_is_persisted_for_the_runner(self):
        job_id = self.new_job()
        path = os.path.join(self.store.job_dir(job_id), "cancel.request")
        self.assertFalse(os.path.exists(path))
        self.assertTrue(self.store.request_cancel(job_id))
        data = jobstore.read_json(path)
        self.assertEqual(data["job_id"], job_id)
        self.assertIsNotNone(jobstore.parse_iso(data["requested_at"]))
        self.assertTrue(self.store.request_cancel(job_id))     # asking twice is harmless
        self.assertEqual([n for n in os.listdir(self.store.job_dir(job_id)) if n.endswith(".tmp")], [])

    def test_a_terminal_job_cannot_be_cancelled(self):
        job_id = self.new_job()
        self.set_status(job_id, state="SUCCEEDED", ended_at=jobstore.now_iso())
        self.assertFalse(self.store.request_cancel(job_id))
        self.assertFalse(os.path.exists(os.path.join(self.store.job_dir(job_id), "cancel.request")))


class PathSecurityTests(StoreTestCase):
    BAD_IDS = ["../" + "a" * 29, "..\\" + "a" * 29, "..", ".", "", "a" * 31, "a" * 33, "A" * 32, "g" * 32,
               "a" * 32 + "\n", " " + "a" * 31, "a" * 16 + "/" + "a" * 15, "a" * 16 + "\\" + "a" * 15,
               "C:\\Windows\\System32", "\\\\server\\share", "a" * 31 + ".", "a" * 30 + "::", "con", None, 123,
               b"a" * 32, ["a" * 32]]

    def test_job_ids_that_could_escape_the_store_are_rejected(self):
        outside = os.path.join(self.store.root, "outside")
        os.makedirs(outside)
        jobstore.write_json_atomic(os.path.join(outside, "status.json"), {"state": "RUNNING"})
        calls = (self.store.job_dir, self.store.get_status, self.store.get_result, self.store.get_heartbeat,
                 self.store.get_job, self.store.request_cancel, self.store.recover, self.store.release_lock)
        for bad in self.BAD_IDS:
            for call in calls:
                with self.subTest(job_id=bad, call=call.__name__):
                    with self.assertRaises(jobstore.InvalidJobId):
                        call(bad)
        self.assertEqual(os.listdir(outside), ["status.json"])

    def test_a_link_inside_the_jobs_folder_is_not_followed(self):
        outside = os.path.join(self.tmp, "outside-target")
        os.makedirs(outside)
        jobstore.write_json_atomic(os.path.join(outside, "status.json"),
                                   {"state": "SUCCEEDED", "ended_at": OLD})
        link_id = "b" * 32
        _winapi.CreateJunction(outside, os.path.join(self.store.jobs_root, link_id))
        with self.assertRaises(jobstore.InvalidJobId):
            self.store.get_status(link_id)
        with self.assertRaises(jobstore.InvalidJobId):
            self.store.request_cancel(link_id)
        self.assertEqual(self.store.list_jobs()[0]["state"], "CORRUPT")
        report = self.store.cleanup_jobs(0, dry_run=False)
        self.assertEqual(report["deleted"], [])
        self.assertTrue(os.path.exists(os.path.join(outside, "status.json")), "cleanup followed a link")

    def test_values_inside_json_are_not_trusted(self):
        job_id = self.new_job()
        self.set_status(job_id, runner={"pid": "../../x", "creation_time": [1]}, worker_process="rm -rf",
                        phase="running", result_path="C:\\Windows\\win.ini", created_at="not a date")
        report = self.store.recover(job_id)
        self.assertEqual((report["state"], report["detail"]), ("CRASHED", "recovery_ambiguous"))
        self.assertEqual(self.store.get_status(job_id)["result_path"],
                         os.path.join(self.store.job_dir(job_id), "result.json"))


class DirectoryLockTests(StoreTestCase):
    def test_same_directory_second_job_is_refused(self):
        work = self.workdir("project")
        first = self.new_job(work)
        for variant in (work, work + "\\", work.upper(), os.path.join(work, ".")):
            with self.assertRaises(jobstore.DirectoryBusy) as ctx:
                self.new_job(variant)
            self.assertEqual(ctx.exception.owner_job_id, first)
            self.assertEqual(ctx.exception.owner_working_dir, work)
            self.assertIn(first, str(ctx.exception))
        self.assertEqual(self.store._job_ids(), [first])      # refused jobs leave no directory behind
        self.assertEqual(self.store.lock_owner(work), first)

    def test_lock_file_content(self):
        work = self.workdir("project")
        job_id = self.new_job(work)
        self.assertEqual(len(self.lock_files()), 1)
        lock = jobstore.read_json(os.path.join(self.store.locks_root, self.lock_files()[0]))
        self.assertEqual(lock["schema"], 1)
        self.assertEqual(lock["job_id"], job_id)
        self.assertEqual(lock["working_dir"], work)
        self.assertEqual(lock["working_dir_key"], jobstore.working_dir_key(work))
        self.assertIsNotNone(jobstore.parse_iso(lock["acquired_at"]))
        self.assertEqual(lock["acquired_by"]["pid"], os.getpid())
        self.assertIsInstance(lock["acquired_by"]["creation_time"], int)

    def test_parent_busy_child_refused(self):
        parent = self.workdir("project")
        owner = self.new_job(parent)
        for child in (self.workdir("project", "src"), self.workdir("project", "src", "deep", "er")):
            with self.assertRaises(jobstore.DirectoryBusy) as ctx:
                self.new_job(child)
            self.assertEqual(ctx.exception.owner_job_id, owner)
            self.assertEqual(self.store.lock_owner(child), owner)

    def test_child_busy_parent_refused(self):
        child = self.workdir("project", "src")
        owner = self.new_job(child)
        with self.assertRaises(jobstore.DirectoryBusy) as ctx:
            self.new_job(self.workdir("project"))
        self.assertEqual(ctx.exception.owner_job_id, owner)
        self.new_job(self.workdir("project", "docs"))          # a sibling of the busy child is free

    def test_unrelated_directories_run_together(self):
        a = self.new_job(self.workdir("project-a"))
        b = self.new_job(self.workdir("project-b"))
        c = self.new_job(self.workdir("project"))              # "project" is not a parent of "project-a"
        self.assertEqual(len({a, b, c}), 3)
        self.assertEqual(len(self.lock_files()), 3)
        self.assertIsNone(self.store.lock_owner(self.workdir("other")))

    def test_stale_lock_of_a_dead_job_is_recovered(self):
        work = self.workdir("project")
        dead = self.new_job(work)
        self.set_status(dead, runner=self.dead_process(), worker_process=self.dead_process(), phase="running")
        replacement = self.new_job(work)
        self.assertEqual(self.store.get_status(dead)["state"], "CRASHED")
        self.assertEqual(self.store.get_status(dead)["exit"]["reason"], "runner_gone")
        self.assertEqual(self.store.lock_owner(work), replacement)
        self.assertEqual(len(self.lock_files()), 1)

    def test_lock_of_a_live_job_is_not_recovered(self):
        work = self.workdir("project")
        _, runner_ref = self.live_process()
        owner = self.new_job(work)
        self.set_status(owner, runner=runner_ref, phase="running")
        before = self.status_bytes(owner)
        for _ in range(3):
            with self.assertRaises(jobstore.DirectoryBusy) as ctx:
                self.new_job(work)
            self.assertEqual(ctx.exception.owner_job_id, owner)
        self.assertEqual(self.status_bytes(owner), before)
        self.assertEqual(self.store.lock_owner(work), owner)

    def test_terminal_job_releases_its_lock(self):
        work = self.workdir("project")
        for state in sorted(jobstore.TERMINAL_STATES):
            with self.subTest(state=state):
                owner = self.new_job(work)
                self.assertFalse(self.store.release_lock(owner))      # still RUNNING: the lock stays
                self.assertEqual(self.store.lock_owner(work), owner)
                self.set_status(owner, state=state, ended_at=jobstore.now_iso())
                self.assertIsNone(self.store.lock_owner(work))
        owner = self.new_job(work)
        self.set_status(owner, state="SUCCEEDED", ended_at=jobstore.now_iso())
        self.assertTrue(self.store.release_lock(owner))
        self.assertEqual(self.lock_files(), [])

    def test_job_whose_state_cannot_be_read_keeps_the_directory_protected(self):
        work = self.workdir("project")
        owner = self.new_job(work)
        self.write_file(owner, "status.json", "{broken")
        with self.assertRaises(jobstore.DirectoryBusy) as ctx:
            self.new_job(work)
        self.assertEqual(ctx.exception.owner_job_id, owner)

    def test_damaged_lock_files(self):
        work = self.workdir("project")
        owner = self.new_job(work)
        path = os.path.join(self.store.locks_root, self.lock_files()[0])
        with open(path, "w") as f:
            f.write("{garbage")
        with self.assertRaises(jobstore.DirectoryBusy) as ctx:      # rebuilt from the job itself
            self.new_job(work)
        self.assertEqual(ctx.exception.owner_job_id, owner)
        self.set_status(owner, state="CANCELLED", ended_at=jobstore.now_iso())
        with open(os.path.join(self.store.locks_root, "f" * 32 + ".lock"), "w") as f:
            f.write(json.dumps({"job_id": "0" * 32, "working_dir_key": "c:\\nowhere"}))   # no such job
        self.new_job(work)
        self.assertEqual(len(self.lock_files()), 1)

    def race(self, directories):
        code = ("import sys, time; sys.path.insert(0, %r); import jobstore\n"
                "store = jobstore.JobStore(sys.argv[1])\n"
                "time.sleep(max(0, float(sys.argv[3]) - time.time()))\n"
                "try:\n"
                "    print('OK', store.create_job(sys.argv[2], 'p', sys.executable, worker='antigravity')['job_id'])\n"
                "except jobstore.DirectoryBusy as busy:\n"
                "    print('BUSY', busy.owner_job_id)\n" % ROOT)
        start = time.time() + 1.5
        processes = [subprocess.Popen([PY, "-c", code, self.store.root, d, repr(start)], stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True) for d in directories]
        outputs = []
        for p in processes:
            out, err = p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0, err)
            outputs.append(out.split())
        return outputs

    def test_only_one_of_many_processes_gets_the_same_directory(self):
        work = self.workdir("project")
        outputs = self.race([work] * 8)
        winners = [o[1] for o in outputs if o[0] == "OK"]
        self.assertEqual(len(winners), 1, outputs)
        self.assertEqual({o[1] for o in outputs if o[0] == "BUSY"}, {winners[0]})
        self.assertEqual(self.store._job_ids(), winners)

    def test_only_one_of_parent_and_children_racing_processes_wins(self):
        parent = self.workdir("project")
        children = [self.workdir("project", "c%d" % i, "deep") for i in range(3)]
        outputs = self.race([parent, children[0], parent, os.path.dirname(children[0]), children[0]])
        self.assertEqual(len([o for o in outputs if o[0] == "OK"]), 1, outputs)


class RecoveryTests(StoreTestCase):
    def test_running_with_live_runner_stays_running(self):
        _, runner_ref = self.live_process()
        job_id = self.new_job()
        self.set_status(job_id, runner=runner_ref, worker_process=self.dead_process(), phase="running")
        jobstore.write_json_atomic(os.path.join(self.store.job_dir(job_id), "heartbeat.json"),
                                   {"schema": 1, "seq": 7, "at": OLD, "worker_alive": True})   # very stale heartbeat
        before = self.status_bytes(job_id)
        for _ in range(2):
            report = self.store.recover(job_id)
            self.assertEqual((report["state"], report["liveness"], report["changed"]),
                             ("RUNNING", "runner_alive", False))
        self.assertEqual([j["state"] for j in self.store.list_jobs()], ["RUNNING"])
        self.assertEqual(self.status_bytes(job_id), before)
        self.assertEqual(len(self.lock_files()), 1)
        self.assertIsNone(self.store.get_result(job_id))

    def test_new_job_is_given_time_to_start(self):
        job_id = self.new_job()
        before = self.status_bytes(job_id)
        report = self.store.recover(job_id)
        self.assertEqual((report["state"], report["liveness"]), ("RUNNING", "starting"))
        self.assertEqual(self.status_bytes(job_id), before)
        self.store.startup_grace_s = 0
        report = self.store.recover(job_id)
        self.assertEqual((report["state"], report["detail"], report["changed"]),
                         ("CRASHED", "runner_not_started", True))
        self.assertEqual(self.lock_files(), [])

    def test_dead_runner_and_dead_worker_is_crashed(self):
        work = self.workdir("project")
        job_id = self.new_job(work)
        runner_ref, worker_ref = self.dead_process(), self.dead_process()
        self.set_status(job_id, runner=runner_ref, worker_process=worker_ref, phase="running",
                        conversation_id="conv-9", prompt_transport="argv", prompt_chars=14)
        heartbeat = {"schema": 1, "job_id": job_id, "seq": 12, "at": jobstore.now_iso(), "worker_alive": True}
        jobstore.write_json_atomic(os.path.join(self.store.job_dir(job_id), "heartbeat.json"), heartbeat)
        report = self.store.recover(job_id)
        self.assertEqual((report["state"], report["liveness"], report["detail"], report["changed"]),
                         ("CRASHED", "crashed", "runner_gone", True))
        status = self.store.get_status(job_id)
        self.assertEqual(status["state"], "CRASHED")
        self.assertIsNone(status["phase"])
        self.assertIsNotNone(jobstore.parse_iso(status["ended_at"]))
        self.assertEqual(status["exit"]["reason"], "runner_gone")
        self.assertIsNone(status["exit"]["worker_exit_code"])
        self.assertEqual(status["finalized_by"], "recovery")
        recovery = status["recovery"]
        self.assertEqual(recovery["runner"], runner_ref)
        self.assertEqual(recovery["worker_process"], worker_ref)
        self.assertEqual((recovery["runner_alive"], recovery["worker_alive"]), (False, False))
        self.assertEqual(recovery["last_heartbeat"], heartbeat)
        self.assertEqual(recovery["result_json"], "written_by_recovery")
        self.assertEqual(recovery["by"]["pid"], os.getpid())
        self.assertEqual(status["worker_process"], worker_ref)  # the evidence stays in the status
        result = self.store.get_result(job_id)
        self.assertEqual(result["state"], "CRASHED")
        self.assertIsNone(result["worker_status"])             # never invented
        self.assertEqual((result["response"], result["conversation_id"]), ("", "conv-9"))
        self.assertEqual(result["exit"]["reason"], "runner_gone")
        self.assertEqual(self.lock_files(), [])
        self.assertEqual(self.store.recover(job_id)["changed"], False)    # terminal: nothing more happens
        self.new_job(work)

    def test_dead_runner_with_live_worker_is_not_declared_dead(self):
        work = self.workdir("project")
        worker_proc, worker_ref = self.live_process()
        job_id = self.new_job(work)
        self.set_status(job_id, runner=self.dead_process(), worker_process=worker_ref, phase="running")
        before = self.status_bytes(job_id)
        report = self.store.recover(job_id)
        self.assertEqual((report["state"], report["liveness"], report["changed"]),
                         ("RUNNING", "worker_orphaned", False))
        self.assertIn(str(worker_ref["pid"]), report["detail"])
        self.assertEqual(self.status_bytes(job_id), before)
        with self.assertRaises(jobstore.DirectoryBusy):
            self.new_job(work)
        worker_proc.kill()
        worker_proc.wait()
        self.assertEqual(self.store.recover(job_id)["detail"], "runner_gone")
        self.assertEqual(self.store.get_status(job_id)["state"], "CRASHED")

    def test_pid_reuse_is_not_mistaken_for_a_live_runner(self):
        live, live_ref = self.live_process()
        job_id = self.new_job()
        reused = {"pid": live_ref["pid"], "creation_time": live_ref["creation_time"] - 10_000_000}
        self.set_status(job_id, runner=reused, phase="starting")
        report = self.store.recover(job_id)
        self.assertEqual((report["state"], report["detail"]), ("CRASHED", "runner_gone"))
        self.assertIsNone(live.poll(), "the unrelated live process must not be touched")

    def test_ambiguous_evidence_is_crashed_as_recovery_ambiguous(self):
        cases = {
            "worker never recorded although the phase says running": dict(runner="dead", phase="running"),
            "worker entry unusable": dict(runner="dead", phase="running", worker_process={"pid": "x"}),
            "worker without creation time": dict(runner="dead", phase="finalizing", worker_process={"pid": 4242}),
            "runner entry unusable": dict(runner={"pid": -5, "creation_time": None}, phase="starting"),
            "runner without creation time": dict(runner={"pid": 4242}, phase="starting"),
        }
        for name, fields in cases.items():
            with self.subTest(case=name):
                job_id = self.new_job()
                if fields.get("runner") == "dead":
                    fields = dict(fields, runner=self.dead_process())
                self.set_status(job_id, **fields)
                report = self.store.recover(job_id)
                self.assertEqual((report["state"], report["detail"], report["changed"]),
                                 ("CRASHED", "recovery_ambiguous", True))
                status = self.store.get_status(job_id)
                self.assertEqual(status["exit"]["reason"], "recovery_ambiguous")
                self.assertTrue(status["exit"]["detail"])
                self.assertIsNone(self.store.get_result(job_id)["worker_status"])

    def test_inconsistent_result_file_is_ambiguous_and_left_untouched(self):
        contents = {
            "not json": "{half a result",
            "other job": json.dumps({"schema": 1, "job_id": "0" * 32, "state": "SUCCEEDED",
                                     "exit": {"reason": "exited"}, "worker_status": "SUCCESS"}),
            "non-final state": json.dumps({"schema": 1, "job_id": "@", "state": "RUNNING", "exit": {"reason": "x"}}),
            "no exit": json.dumps({"schema": 1, "job_id": "@", "state": "SUCCEEDED"}),
            "claims crashed": json.dumps({"schema": 1, "job_id": "@", "state": "CRASHED", "exit": {"reason": "x"}}),
        }
        for name, content in contents.items():
            with self.subTest(case=name):
                job_id = self.new_job()
                content = content.replace('"@"', json.dumps(job_id))
                self.set_status(job_id, runner=self.dead_process(), worker_process=self.dead_process(),
                                phase="finalizing")
                self.write_file(job_id, "result.json", content)
                report = self.store.recover(job_id)
                self.assertEqual((report["state"], report["detail"]), ("CRASHED", "recovery_ambiguous"))
                status = self.store.get_status(job_id)
                self.assertEqual(status["recovery"]["result_json"], "inconsistent")
                self.assertNotIn("worker_status", status)
                with open(os.path.join(self.store.job_dir(job_id), "result.json"), encoding="utf-8") as f:
                    self.assertEqual(f.read(), content)

    def test_consistent_result_left_by_a_dead_runner_is_adopted(self):
        for state, reason in (("SUCCEEDED", "exited"), ("WORKER_FAILED", "exited"), ("TIMED_OUT", "timeout"),
                              ("CANCELLED", "cancel")):
            with self.subTest(state=state):
                work = self.workdir("adopt-" + state)
                job_id = self.new_job(work)
                self.set_status(job_id, runner=self.dead_process(), worker_process=self.dead_process(),
                                phase="finalizing")
                result = {"schema": 1, "job_id": job_id, "state": state, "worker_status": "SUCCESS",
                          "conversation_id": "conv-from-result", "transport": {"exit_code": 0},
                          "exit": {"reason": reason, "worker_exit_code": 0, "tree_empty": True},
                          "response": "fatto", "response_chars": 5, "stderr_tail": []}
                path = os.path.join(self.store.job_dir(job_id), "result.json")
                jobstore.write_json_atomic(path, result)
                with open(path, "rb") as f:
                    before = f.read()
                report = self.store.recover(job_id)
                self.assertEqual((report["state"], report["liveness"], report["changed"]),
                                 (state, "recovered_result", True))
                status = self.store.get_status(job_id)
                self.assertEqual((status["state"], status["phase"]), (state, None))
                self.assertEqual(status["exit"], result["exit"])
                self.assertEqual(status["conversation_id"], "conv-from-result")
                self.assertEqual((status["finalized_by"], status["recovery"]["result_json"]), ("recovery", "adopted"))
                self.assertIsNotNone(jobstore.parse_iso(status["ended_at"]))
                with open(path, "rb") as f:
                    self.assertEqual(f.read(), before)          # the runner's result is not rewritten
                self.assertIsNone(self.store.lock_owner(work))

    def test_result_is_not_adopted_while_the_runner_is_alive(self):
        _, runner_ref = self.live_process()
        job_id = self.new_job()
        self.set_status(job_id, runner=runner_ref, phase="finalizing")
        jobstore.write_json_atomic(os.path.join(self.store.job_dir(job_id), "result.json"),
                                   {"schema": 1, "job_id": job_id, "state": "SUCCEEDED", "exit": {"reason": "exited"}})
        self.assertEqual(self.store.recover(job_id)["liveness"], "runner_alive")
        self.assertEqual(self.store.get_status(job_id)["state"], "RUNNING")

    def test_terminal_jobs_are_never_changed(self):
        for state in sorted(jobstore.TERMINAL_STATES):
            with self.subTest(state=state):
                job_id = self.new_job()
                self.set_status(job_id, state=state, phase=None, ended_at=OLD, runner=self.dead_process(),
                                worker_process=self.dead_process(), exit={"reason": "whatever"})
                self.write_file(job_id, "result.json", "{broken")
                before = self.status_bytes(job_id)
                self.store.startup_grace_s = 0
                report = self.store.recover(job_id)
                self.assertEqual((report["state"], report["liveness"], report["changed"]), (state, "terminal", False))
                self.store.recover_all()
                self.store.list_jobs(limit=100)
                self.store.request_cancel(job_id)
                self.store.cleanup_jobs(99999, dry_run=False)
                self.assertEqual(self.status_bytes(job_id), before)
                with open(os.path.join(self.store.job_dir(job_id), "result.json")) as f:
                    self.assertEqual(f.read(), "{broken")

    def test_unknown_state_is_corrupt_not_recovered(self):
        job_id = self.new_job()
        self.set_status(job_id, state="PAUSED")
        before = self.status_bytes(job_id)
        with self.assertRaises(jobstore.JobCorrupt):
            self.store.recover(job_id)
        self.assertEqual(self.status_bytes(job_id), before)

    def test_recover_all_reports_every_job(self):
        _, runner_ref = self.live_process()
        alive = self.new_job()
        self.set_status(alive, runner=runner_ref)
        done = self.new_job()
        self.set_status(done, state="SUCCEEDED", ended_at=OLD)
        dead = self.new_job()   # created last: taking a lock already recovers the other lock owners
        self.set_status(dead, runner=self.dead_process())
        reports = {r["job_id"]: r for r in self.store.recover_all()}
        self.assertEqual({k: (v["state"], v["changed"]) for k, v in reports.items()},
                         {alive: ("RUNNING", False), dead: ("CRASHED", True), done: ("SUCCEEDED", False)})


class CleanupTests(StoreTestCase):
    def populate(self):
        _, runner_ref = self.live_process()
        jobs = {}
        jobs["old_ok"] = self.new_job()
        self.set_status(jobs["old_ok"], state="SUCCEEDED", ended_at=OLD)
        jobs["old_crashed"] = self.new_job()
        self.set_status(jobs["old_crashed"], state="CRASHED", ended_at=OLD)
        jobs["recent"] = self.new_job()
        self.set_status(jobs["recent"], state="TIMED_OUT", ended_at=jobstore.now_iso())
        jobs["running"] = self.new_job()
        self.set_status(jobs["running"], runner=runner_ref, created_at=OLD)
        jobs["no_end"] = self.new_job()
        self.set_status(jobs["no_end"], state="CANCELLED")
        jobs["bad_end"] = self.new_job()
        self.set_status(jobs["bad_end"], state="CANCELLED", ended_at="yesterday")
        jobs["dead_running"] = self.new_job()   # created last: nothing recovers it before the cleanup
        self.set_status(jobs["dead_running"], runner=self.dead_process(), created_at=OLD)
        return jobs

    def test_dry_run_is_the_default_and_deletes_nothing(self):
        jobs = self.populate()
        before = sorted(self.store._job_ids())
        locks = sorted(self.lock_files())
        report = self.store.cleanup_jobs(30)
        self.assertTrue(report["dry_run"])
        self.assertEqual(sorted(report["deleted"]), sorted([jobs["old_ok"], jobs["old_crashed"]]))
        self.assertEqual(sorted(self.store._job_ids()), before)
        self.assertEqual(sorted(self.lock_files()), locks)
        self.assertEqual(self.store.get_status(jobs["dead_running"])["state"], "RUNNING")   # no recovery either

    def test_cleanup_deletes_only_old_terminal_jobs(self):
        jobs = self.populate()
        report = self.store.cleanup_jobs(30, dry_run=False)
        self.assertFalse(report["dry_run"])
        self.assertEqual(sorted(report["deleted"]), sorted([jobs["old_ok"], jobs["old_crashed"]]))
        self.assertEqual(report["kept"], {jobs["recent"]: "recent", jobs["running"]: "not_terminal",
                                          jobs["dead_running"]: "not_terminal", jobs["no_end"]: "no_end_time",
                                          jobs["bad_end"]: "no_end_time"})
        remaining = set(self.store._job_ids())
        self.assertEqual(remaining, set(jobs.values()) - {jobs["old_ok"], jobs["old_crashed"]})
        for gone in (jobs["old_ok"], jobs["old_crashed"]):
            with self.assertRaises(jobstore.JobNotFound):
                self.store.get_status(gone)
        self.assertEqual([n for n in os.listdir(self.store.jobs_root) if n.startswith(".deleting")], [])
        lock_owners = {jobstore.read_json(os.path.join(self.store.locks_root, n))["job_id"]
                       for n in self.lock_files()}
        self.assertFalse(lock_owners & {jobs["old_ok"], jobs["old_crashed"]})
        self.assertIn(jobs["running"], lock_owners)            # the active job keeps its directory

    def test_age_threshold(self):
        job_id = self.new_job()
        ten_days_ago = (jobstore.parse_iso(jobstore.now_iso()) - jobstore.timedelta(days=10)).isoformat()
        self.set_status(job_id, state="SUCCEEDED", ended_at=ten_days_ago)
        self.assertEqual(self.store.cleanup_jobs(11, dry_run=False)["kept"], {job_id: "recent"})
        self.assertEqual(self.store.cleanup_jobs(10.5, dry_run=False)["deleted"], [])
        self.assertEqual(self.store.cleanup_jobs(9, dry_run=False)["deleted"], [job_id])
        self.assertEqual(self.store._job_ids(), [])

    def test_invalid_threshold(self):
        for bad in (-1, "30", None, True):
            with self.assertRaises(ValueError):
                self.store.cleanup_jobs(bad)


class RunnerIntegrationTests(StoreTestCase):
    """The store and the real runner together, with tests/fake_worker.py as the Worker."""

    def create(self, work, config, prompt="Fai il lavoro.", worker="antigravity", **kwargs):
        tree_dir = os.path.join(self.tmp, "tree-%d" % len(os.listdir(self.tmp)))
        os.makedirs(tree_dir)
        config = dict(config, tree_dir=tree_dir)
        config_path = os.path.join(tree_dir, "fake.json")
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(config, f)
        created = self.store.create_job(work, prompt, PY, worker=worker, extra={
            "worker_pre_args": [FAKE_WORKER, "--fake-config", config_path], "heartbeat_interval_s": 0.5}, **kwargs)
        info = runner.start_runner(created["job_dir"])
        self.background.append((info["pid"], info["creation_time"]))
        return created["job_id"], info, tree_dir

    def tree(self, tree_dir):
        names = ("worker", "child", "grandchild")
        self.assertTrue(wait_for(lambda: all(os.path.exists(os.path.join(tree_dir, n + ".pid")) for n in names)))
        refs = []
        for name in names:
            with open(os.path.join(tree_dir, name + ".pid")) as f:
                pid = int(f.read())
            refs.append((pid, winjob.process_creation_time(pid)))
        return refs

    def wait_state(self, job_id, timeout=40):
        self.assertTrue(wait_for(lambda: self.store.get_status(job_id)["state"] in jobstore.TERMINAL_STATES, timeout),
                        self.store.get_status(job_id))
        return self.store.get_status(job_id)

    def test_full_job_keeps_the_directory_until_it_ends(self):
        work = self.workdir("project")
        job_id, info, _ = self.create(work, {"duration": 3})
        self.assertTrue(wait_for(lambda: self.store.get_status(job_id).get("phase") == "running"))
        report = self.store.recover(job_id)
        self.assertEqual((report["state"], report["liveness"]), ("RUNNING", "runner_alive"))
        with self.assertRaises(jobstore.DirectoryBusy) as ctx:
            self.store.create_job(work, "altro", PY, worker="antigravity")
        self.assertEqual(ctx.exception.owner_job_id, job_id)
        self.assertGreaterEqual(self.store.get_heartbeat(job_id)["seq"], 1)
        status = self.wait_state(job_id)
        self.assertEqual(status["state"], "SUCCEEDED")
        self.assertEqual((status["prompt_transport"], status["prompt_chars"]), ("argv", len("Fai il lavoro.")))
        self.assertEqual(self.store.get_result(job_id)["worker_status"], "SUCCESS")
        self.assertEqual(self.store.list_jobs(working_dir=work)[0]["state"], "SUCCEEDED")
        self.assertIsNone(self.store.lock_owner(work))
        self.store.create_job(work, "altro", PY, worker="antigravity")

    def test_killed_runner_is_recovered_as_crashed_and_frees_the_directory(self):
        work = self.workdir("project")
        job_id, info, tree_dir = self.create(work, {"duration": 40})
        refs = self.tree(tree_dir)
        self.assertTrue(wait_for(lambda: self.store.get_status(job_id).get("phase") == "running"))
        os.kill(info["pid"], signal.SIGTERM)
        self.assertTrue(wait_for(lambda: not winjob.is_pid_alive(info["pid"], info["creation_time"]), 5))
        self.assertTrue(wait_for(lambda: not any(winjob.is_pid_alive(*r) for r in refs), 6))
        self.assertEqual(self.store.get_status(job_id)["state"], "RUNNING")     # nobody has looked yet
        report = self.store.recover(job_id)
        self.assertEqual((report["state"], report["detail"]), ("CRASHED", "runner_gone"))
        status = self.store.get_status(job_id)
        self.assertEqual(status["worker_process"]["pid"], refs[0][0])
        self.assertEqual(status["recovery"]["runner"]["pid"], info["pid"])
        self.assertGreaterEqual(status["recovery"]["last_heartbeat"]["seq"], 1)
        self.assertIsNone(self.store.get_result(job_id)["worker_status"])
        self.store.create_job(work, "altro", PY, worker="antigravity")

    def test_cancel_request_reaches_the_runner(self):
        work = self.workdir("project")
        job_id, _, tree_dir = self.create(work, {"duration": 40})
        refs = self.tree(tree_dir)
        self.assertTrue(self.store.request_cancel(job_id))
        status = self.wait_state(job_id, timeout=15)
        self.assertEqual((status["state"], status["exit"]["reason"]), ("CANCELLED", "cancel"))
        self.assertTrue(wait_for(lambda: not any(winjob.is_pid_alive(*r) for r in refs), 3))
        self.assertFalse(self.store.request_cancel(job_id))
        self.assertIsNone(self.store.lock_owner(work))

    def test_long_prompt_goes_through_the_file_transport_and_is_recorded(self):
        prompt = "".join("riga %06d con testo di riempimento àè\n" % i for i in range(3000))
        job_id, _, _ = self.create(self.workdir("project"), {}, prompt=prompt)
        status = self.wait_state(job_id)
        result = self.store.get_result(job_id)
        self.assertEqual(status["state"], "SUCCEEDED", result)
        self.assertEqual(self.store.get_request(job_id)["prompt_transport"], "auto")
        self.assertEqual(self.store.get_request(job_id)["prompt_chars"], len(prompt))
        self.assertEqual((status["prompt_transport"], status["prompt_chars"]), ("file", len(prompt)))
        self.assertEqual((result["prompt_transport"], result["prompt_chars"]), ("file", len(prompt)))
        self.assertIn("prompt_chars=%d " % len(prompt), result["response"])
        with open(os.path.join(self.store.job_dir(job_id), "prompt.txt"), encoding="utf-8", newline="") as f:
            self.assertEqual(f.read(), prompt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
