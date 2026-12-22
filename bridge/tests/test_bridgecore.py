"""Integration tests for bridgecore.py, server.py and bridge.py. Run from the repository root:

    python -m unittest discover -s tests -p "test_bridgecore.py" -v

The Worker is tests/fake_worker.py, run by the real runner. Each test uses its own temporary job
store and session map; the real %LOCALAPPDATA% store and sessions.json are never touched.
Every process touched here is created by the tests themselves.
"""
import contextlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import anyio

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import bridge as bridge_cli  # noqa: E402
import bridgecore  # noqa: E402
import jobstore  # noqa: E402
# Importing server creates its Bridge, and with it the store directories: not in the real store.
_import_store = tempfile.TemporaryDirectory()
with mock.patch.dict(os.environ, LOCALAPPDATA=_import_store.name):
    import server  # noqa: E402
import winjob  # noqa: E402
from bridgecore import BridgeError  # noqa: E402

PY = getattr(sys, "_base_executable", None) or sys.executable    # in a venv sys.executable is a redirector with its own PID
FAKE_WORKER = os.path.join(ROOT, "tests", "fake_worker.py")
OLD = "2020-01-01T00:00:00.000Z"
JOB_ID_RE = re.compile(r"Job ID\*\*: `([0-9a-f]{32})`")

# A bridge process that is killed in the middle of a plan turn (see PlanRecoveryTests).
PLAN_SCRIPT = """
import json, sys
sys.path.insert(0, {root!r})
import bridgecore
args = json.loads(sys.argv[1])
bridge = bridgecore.Bridge(**args["bridge"])
bridge.store.worker_exit_grace_s = 0.5
bridge.plan("antigravity", "Analizza il progetto", args["work"], timeout_seconds=60)
"""


def wait_for(predicate, timeout=20.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class BridgeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bridge_test_")
        self._env_patch = mock.patch.dict(os.environ, {"CODEX_HOME": os.path.join(self.tmp, "codex_home")})
        self._env_patch.start()
        self.config_path = os.path.join(self.tmp, "fake.json")
        self.record_path = os.path.join(self.tmp, "record.json")
        self.sessions_file = os.path.join(self.tmp, "store", "sessions.json")
        self.sleepers = []
        self.configure()
        self.bridge = self.new_bridge()
        self.addCleanup(self._cleanup)
        self.addCleanup(self._env_patch.stop)

    def bridge_args(self):
        return {"store_root": os.path.join(self.tmp, "store"), "sessions_file": self.sessions_file,
                "worker_path": PY, "worker_pre_args": [FAKE_WORKER, "--fake-config", self.config_path],
                "heartbeat_interval_s": 0.5}

    def new_bridge(self):
        """A bridge on the same store and session map: what a restarted server would be."""
        bridge = bridgecore.Bridge(**self.bridge_args())
        bridge.store.worker_exit_grace_s = 0.5
        return bridge

    def _runner_refs(self):
        refs = []
        store = jobstore.JobStore(os.path.join(self.tmp, "store"))
        for job_id in store._job_ids():
            try:
                ref = jobstore._process_ref(store.get_status(job_id).get("runner"))
            except jobstore.JobStoreError:
                continue
            if ref:
                refs.append(ref)
        return refs

    def _cleanup(self):
        for popen in self.sleepers:
            if popen.poll() is None:
                popen.kill()
            popen.wait()
        refs = self._runner_refs()
        for pid, created in refs:
            if winjob.is_pid_alive(pid, created):
                try:
                    os.kill(pid, signal.SIGTERM)    # the runner's Job Object ends the fake worker tree
                except OSError:
                    pass
        wait_for(lambda: not any(winjob.is_pid_alive(p, c) for p, c in refs), timeout=10)
        wait_for(self._rmtree, timeout=10)

    def _rmtree(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        return not os.path.exists(self.tmp)

    # ---- helpers -----------------------------------------------------------------------

    def configure(self, **config):
        """Behaviour of the next fake worker (it reads the file when it starts)."""
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(dict(config, record_path=self.record_path), f)

    def workdir(self, *parts):
        path = os.path.join(self.tmp, "work", *(parts or ("project",)))
        os.makedirs(path, exist_ok=True)
        return path

    def write(self, directory, name, content):
        with open(os.path.join(directory, name), "w", encoding="utf-8") as f:
            f.write(content)

    def read(self, directory, name):
        with open(os.path.join(directory, name), "r", encoding="utf-8") as f:
            return f.read()

    def record(self):
        with open(self.record_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def finished(self, job_id, bridge=None, timeout=40):
        view = (bridge or self.bridge).wait(job_id, timeout, interval=0.1)
        self.assertNotEqual(view["state"], "RUNNING", view)
        return view

    def run_job(self, work=None, task="Fai il lavoro.", worker="antigravity", **kwargs):
        started = self.bridge.execute(worker, task, work or self.workdir(), **kwargs)
        return self.finished(started["job_id"])

    def phase_running(self, job_id=None):
        """True once a job (the given one, or any) has launched its Worker."""
        store = self.bridge.store
        for candidate in ([job_id] if job_id else store._job_ids()):
            try:
                if store.get_status(candidate).get("phase") == "running":
                    return True
            except jobstore.JobStoreError:
                pass
        return False

    def sessions(self):
        return self.bridge.load_sessions()


class ExecuteTests(BridgeTestCase):
    def test_execute_returns_at_once_and_poll_follows_the_job(self):
        work = self.workdir()
        self.configure(duration=5)
        before = time.monotonic()
        started = self.bridge.execute("antigravity", "Fai il lavoro.", work)
        self.assertLess(time.monotonic() - before, 4.0)     # did not wait for the Worker
        job_id = started["job_id"]
        self.assertRegex(job_id, r"^[0-9a-f]{32}$")
        self.assertEqual((started["state"], started["worker"], started["conversation_id"]),
                         ("RUNNING", "antigravity", None))
        started_text = bridgecore.format_started(started)
        self.assertIn("[WORKER JOB STARTED]", started_text)
        self.assertIn("- **Worker**: antigravity", started_text)
        self.assertIn(job_id, started_text)

        self.assertTrue(wait_for(lambda: self.bridge.poll(job_id)["heartbeat"] is not None))
        view = self.bridge.poll(job_id)
        self.assertEqual((view["state"], view["phase"], view["liveness"], view["worker"]),
                         ("RUNNING", "running", "runner_alive", "antigravity"))
        self.assertEqual(view["kind"], "execute")
        self.assertIsNone(view["result"])
        self.assertEqual(bridgecore.bridge_status(view), "RUNNING")
        text = bridgecore.format_job(view)
        self.assertIn("[WORKER JOB RUNNING]", text)
        self.assertIn("- **Worker**: antigravity", text)
        self.assertIn("**Heartbeat**: #", text)

        view = self.finished(job_id)
        self.assertEqual((view["state"], view["worker_status"]), ("SUCCEEDED", "SUCCESS"))
        self.assertEqual(view["conversation_id"], "fake-new-conversation")
        self.assertEqual(view["exit"]["reason"], "exited")
        self.assertEqual(view["finalized_by"], "runner")
        self.assertEqual(bridgecore.bridge_status(view), "SUCCESS")
        text = bridgecore.format_job(view)
        self.assertIn("[WORKER RESULT ENVELOPE]", text)
        self.assertIn("- **Worker**: antigravity", text)
        self.assertIn("WORKER RESULT\nStatus: SUCCESS", text)
        self.assertEqual(self.record()["cwd"].lower(), work.lower())

    def test_new_task_gets_the_worker_prompt_and_no_conversation(self):
        view = self.run_job(task="Implementa il modulo.")
        prompt = self.read(view["job_dir"], "prompt.txt")
        self.assertEqual(prompt, bridgecore.WORKER_EXECUTE_PROMPT + "Implementa il modulo.")
        record = self.record()
        self.assertIsNone(record["conversation"])
        self.assertIn("--dangerously-skip-permissions", record["flags"])
        self.assertNotIn("--sandbox", record["flags"])

    def test_a_task_quoting_the_role_marker_still_gets_the_worker_rules(self):
        task = "Document the [ROLE: WORKER - AUTONOMOUS EXECUTION] prompt."
        view = self.run_job(task=task)
        self.assertEqual(self.read(view["job_dir"], "prompt.txt"), bridgecore.WORKER_EXECUTE_PROMPT + task)

    def test_cli_prints_unicode_to_a_redirected_stdout(self):
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
        env["LOCALAPPDATA"] = self.tmp
        done = subprocess.run([sys.executable, os.path.join(ROOT, "bridge.py"), "--poll", "\u2192"], env=env,
                              capture_output=True, timeout=60)
        self.assertEqual(done.stderr, b"")
        self.assertIn("\u2192", done.stdout.decode("utf-8"))

    def test_sandbox_reaches_codex_and_is_refused_where_it_would_not_protect(self):
        self.run_job(worker="codex", use_sandbox=True)
        self.assertIn("workspace-write", self.record()["flags"])
        for worker in ("antigravity", "claude"):
            with self.assertRaisesRegex(BridgeError, "use_sandbox=True is not supported"):
                self.bridge.execute(worker, "Fai il lavoro.", self.workdir(), use_sandbox=True)

    def test_completed_turn_without_a_worker_result_is_not_reported_as_success(self):
        self.configure(worker_status=None)
        view = self.run_job()
        self.assertEqual((view["state"], view["worker_status"]), ("SUCCEEDED", None))
        self.assertEqual(bridgecore.bridge_status(view), "NOT_DECLARED")

    def test_worker_declared_status_is_reported_for_a_completed_turn(self):
        self.configure(worker_status="NEEDS_MASTER_DECISION")
        view = self.run_job()
        self.assertEqual((view["state"], view["worker_status"]), ("SUCCEEDED", "NEEDS_MASTER_DECISION"))
        self.assertEqual(bridgecore.bridge_status(view), "NEEDS_MASTER_DECISION")

    def test_failed_worker_is_worker_failed_and_reports_the_transport(self):
        self.configure(exit_code=3, stderr_bytes=200)
        view = self.run_job()
        self.assertEqual(view["state"], "WORKER_FAILED")
        self.assertEqual(bridgecore.bridge_status(view), "FAILED")
        text = bridgecore.format_job(view)
        self.assertIn("**Transport**: exit code 3", text)
        self.assertIn("last stderr line", text)

    def test_timeout_ends_the_job_as_timed_out(self):
        self.configure(duration=60)
        view = self.run_job(timeout_seconds=1)
        self.assertEqual((view["state"], view["exit"]["reason"]), ("TIMED_OUT", "timeout"))
        self.assertIsNone(view["worker_status"])
        self.assertEqual(bridgecore.bridge_status(view), "FAILED")

    def test_invalid_requests_are_refused_before_any_job_exists(self):
        work = self.workdir()
        self.write(work, "file.txt", "x")
        for kwargs in ({"worker": ""}, {"worker": "unknown"}, {"worker": 123},
                       {"task": "   "}, {"task": "a\0b"}, {"timeout_seconds": 0}, {"timeout_seconds": "900"},
                       {"timeout_seconds": True}, {"prompt_transport": "stdin"}, {"conversation_id": "--mode"},
                       {"conversation_id": 7}, {"working_dir": os.path.join(work, "file.txt")},
                       {"working_dir": os.path.join(self.bridge.store.root, "jobs")}):
            with self.subTest(kwargs=kwargs), self.assertRaises(BridgeError):
                self.bridge.execute(**dict({"worker": "antigravity", "task": "Fai il lavoro.",
                                            "working_dir": work}, **kwargs))
        self.assertEqual(self.bridge.store._job_ids(), [])
        self.assertEqual(self.bridge.store.lock_owner(work), None)

    def test_missing_worker_executable_is_an_error_and_leaves_no_job(self):
        self.bridge.worker_path = os.path.join(self.tmp, "missing-worker.exe")
        with self.assertRaisesRegex(BridgeError, "executable not found"):
            self.bridge.execute("antigravity", "Fai il lavoro.", self.workdir())
        self.assertEqual(self.bridge.store._job_ids(), [])

    def test_runner_that_cannot_start_is_reported_and_frees_the_directory(self):
        work = self.workdir()
        with mock.patch.object(bridgecore.runner, "start_runner", side_effect=OSError("no process")):
            with self.assertRaisesRegex(BridgeError, "runner could not be started"):
                self.bridge.execute("antigravity", "Fai il lavoro.", work)
        job_id = self.bridge.store._job_ids()[0]
        view = self.bridge.poll(job_id)
        self.assertEqual((view["state"], view["exit"]["reason"]), ("CRASHED", "runner_not_started"))
        self.assertEqual(self.run_job(work)["state"], "SUCCEEDED")


class PromptTransportTests(BridgeTestCase):
    def test_file_transport_can_be_forced(self):
        view = self.run_job(task="Compito breve.", prompt_transport="file")
        self.assertEqual(view["state"], "SUCCEEDED", view)
        self.assertEqual(view["result"]["prompt_transport"], "file")
        prompt = self.read(view["job_dir"], "prompt.txt")
        self.assertEqual(self.record()["prompt_chars"], len(prompt))    # the Worker read the whole file
        self.assertLess(self.record()["prompt_arg_chars"], len(prompt))

    def test_auto_uses_argv_for_a_short_task_and_file_for_a_long_one(self):
        self.assertEqual(self.run_job(self.workdir("a"))["result"]["prompt_transport"], "argv")
        task = "".join("riga %06d con testo di riempimento àè\n" % i for i in range(3000))
        view = self.run_job(self.workdir("b"), task=task)
        self.assertEqual((view["state"], view["result"]["prompt_transport"]), ("SUCCEEDED", "file"))
        self.assertEqual(self.record()["prompt_chars"], len(bridgecore.WORKER_EXECUTE_PROMPT) + len(task))

    def test_argv_refuses_a_prompt_that_does_not_fit_the_command_line(self):
        view = self.run_job(task="x" * 40000, prompt_transport="argv")
        self.assertEqual((view["state"], view["exit"]["reason"]), ("WORKER_FAILED", "prompt_too_long"))


class DirectoryLockTests(BridgeTestCase):
    def test_second_job_on_a_busy_directory_is_refused_until_the_first_ends(self):
        work = self.workdir()
        self.configure(duration=4)
        first = self.bridge.execute("antigravity", "Primo.", work)["job_id"]
        for other in (work, self.workdir("project", "sub"), os.path.dirname(work)):
            with self.subTest(other=other), self.assertRaises(BridgeError) as ctx:
                self.bridge.execute("claude", "Secondo.", other)
            self.assertIn("busy", str(ctx.exception))
            self.assertIn(first, str(ctx.exception))
        self.assertEqual(len(self.bridge.store._job_ids()), 1)
        self.configure()
        elsewhere = self.bridge.execute("antigravity", "Altrove.", self.workdir("unrelated"))["job_id"]
        self.assertEqual(self.finished(elsewhere)["state"], "SUCCEEDED")
        self.assertEqual(self.finished(first)["state"], "SUCCEEDED")
        self.assertEqual(self.run_job(work)["state"], "SUCCEEDED")

    def test_lock_is_seen_by_another_bridge(self):
        work = self.workdir()
        self.configure(duration=4)
        first = self.bridge.execute("antigravity", "Primo.", work)["job_id"]
        with self.assertRaisesRegex(BridgeError, first):
            self.new_bridge().execute("codex", "Secondo.", work)


class SessionTests(BridgeTestCase):
    def test_finished_job_is_recorded_and_continue_session_resumes_it(self):
        work = self.workdir()
        self.assertEqual(self.sessions(), {})
        self.run_job(work)
        self.assertEqual(self.sessions(), {"antigravity": {bridgecore.normalize_path(work): "fake-new-conversation"}})

        view = self.run_job(work, task="Correggi il test.", continue_session=True)
        self.assertEqual(self.record()["conversation"], "fake-new-conversation")
        self.assertEqual(view["requested_conversation_id"], "fake-new-conversation")
        self.assertEqual(self.read(view["job_dir"], "prompt.txt"),
                         bridgecore.WORKER_CONTINUE_PROMPT + "Correggi il test.")
        self.assertNotIn("Session Warning", bridgecore.format_job(view))

    def test_continue_session_without_a_session_is_an_error_not_a_fallback(self):
        self.run_job(self.workdir("other"))
        with self.assertRaisesRegex(BridgeError, "No existing antigravity conversation session"):
            self.bridge.execute("antigravity", "Continua.", self.workdir("fresh"), continue_session=True)
        self.assertEqual(len(self.bridge.store._job_ids()), 1)

    def test_explicit_conversation_id_wins_over_the_directory_session(self):
        work = self.workdir()
        self.run_job(work)
        view = self.run_job(work, continue_session=True, conversation_id=" esplicita-123 ")
        self.assertEqual(self.record()["conversation"], "esplicita-123")
        self.assertEqual(view["conversation_id"], "esplicita-123")
        self.assertEqual(self.sessions()["antigravity"][bridgecore.normalize_path(work)], "esplicita-123")

    def test_session_survives_a_bridge_restart(self):
        work = self.workdir()
        self.run_job(work)
        restarted = self.new_bridge()
        started = restarted.execute("antigravity", "Continua.", work, continue_session=True)
        self.assertEqual(started["conversation_id"], "fake-new-conversation")
        self.finished(started["job_id"], restarted)

    def test_job_without_a_worker_answer_does_not_change_the_session(self):
        work = self.workdir()
        self.run_job(work)
        self.configure(duration=60)
        view = self.run_job(work, timeout_seconds=1, conversation_id="mai-confermata")
        self.assertEqual(view["state"], "TIMED_OUT")
        self.assertEqual(self.sessions()["antigravity"][bridgecore.normalize_path(work)], "fake-new-conversation")

    def test_damaged_session_map_is_treated_as_empty(self):
        os.makedirs(os.path.dirname(self.sessions_file), exist_ok=True)
        with open(self.sessions_file, "w", encoding="utf-8") as f:
            f.write("{ not json")
        self.assertEqual(self.sessions(), {})
        work = self.workdir()
        self.run_job(work)
        self.assertEqual(self.sessions(), {"antigravity": {bridgecore.normalize_path(work): "fake-new-conversation"}})


class CancelTests(BridgeTestCase):
    def test_cancel_ends_a_running_job(self):
        work = self.workdir()
        self.configure(duration=60)
        job_id = self.bridge.execute("antigravity", "Lavoro lungo.", work)["job_id"]
        self.assertTrue(wait_for(lambda: self.phase_running(job_id)))
        outcome = self.bridge.cancel(job_id)
        self.assertTrue(outcome["accepted"])
        self.assertIn("[WORKER CANCEL REQUESTED]", bridgecore.format_cancel(outcome))
        view = self.finished(job_id, timeout=20)
        self.assertEqual((view["state"], view["exit"]["reason"]), ("CANCELLED", "cancel"))
        self.assertTrue(view["exit"]["tree_empty"])
        self.assertEqual(bridgecore.bridge_status(view), "FAILED")

        again = self.bridge.cancel(job_id)
        self.assertFalse(again["accepted"])
        self.assertIn("[WORKER CANCEL NOT NEEDED]", bridgecore.format_cancel(again))
        self.configure()
        self.assertEqual(self.run_job(work)["state"], "SUCCEEDED")

    def test_cancel_and_poll_refuse_ids_that_are_not_jobs(self):
        for bad in ("", "nope", "..\\..\\x", "A" * 32, "0" * 32, None):
            with self.subTest(bad=bad):
                with self.assertRaises(BridgeError):
                    self.bridge.poll(bad)
                with self.assertRaises(BridgeError):
                    self.bridge.cancel(bad)

    def test_wait_seconds_is_validated_and_capped(self):
        for bad in (-1, "5", None, True, float("nan")):
            with self.subTest(bad=bad), self.assertRaises(BridgeError):
                bridgecore.check_wait_seconds(bad)
        self.assertEqual(bridgecore.check_wait_seconds(100000), bridgecore.MAX_WAIT_SECONDS)
        self.assertEqual(bridgecore.check_wait_seconds(0), 0)


class RecoveryTests(BridgeTestCase):
    def kill_runner(self, started):
        self.assertTrue(wait_for(lambda: self.phase_running(started["job_id"])))
        info = started["runner"]
        os.kill(info["pid"], signal.SIGTERM)
        self.assertTrue(wait_for(lambda: not winjob.is_pid_alive(info["pid"], info["creation_time"]), 5))

    def test_job_survives_the_bridge_that_started_it(self):
        work = self.workdir()
        self.configure(duration=3)
        job_id = self.bridge.execute("antigravity", "Fai il lavoro.", work)["job_id"]
        del self.bridge
        restarted = self.new_bridge()
        report = restarted.ensure_started()
        self.assertEqual([item["job_id"] for item in report["running"]], [job_id])
        self.assertEqual((report["recovered"], report["corrupt"], report["error"]), ([], [], None))
        self.bridge = restarted
        view = self.finished(job_id)
        self.assertEqual((view["state"], view["worker_status"]), ("SUCCEEDED", "SUCCESS"))
        self.assertEqual(self.sessions(), {"antigravity": {bridgecore.normalize_path(work): "fake-new-conversation"}})

    def test_poll_settles_a_job_whose_runner_was_killed(self):
        work = self.workdir()
        self.configure(duration=60)
        started = self.bridge.execute("antigravity", "Fai il lavoro.", work)
        self.kill_runner(started)
        self.assertTrue(wait_for(lambda: self.bridge.poll(started["job_id"])["state"] != "RUNNING", 10))
        view = self.bridge.poll(started["job_id"])
        self.assertEqual((view["state"], view["exit"]["reason"]), ("CRASHED", "runner_gone"))
        self.assertEqual((view["finalized_by"], view["worker_status"]), ("recovery", None))
        self.assertEqual(bridgecore.bridge_status(view), "FAILED")
        self.assertIn("(settled by recovery)", bridgecore.format_job(view))
        self.assertEqual(self.sessions(), {})       # no conversation was confirmed by the Worker
        self.configure()
        self.assertEqual(self.run_job(work)["state"], "SUCCEEDED")

    def test_startup_recovery_of_a_new_bridge_settles_crashed_jobs(self):
        work = self.workdir()
        self.configure(duration=60)
        started = self.bridge.execute("antigravity", "Fai il lavoro.", work)
        self.kill_runner(started)
        time.sleep(1.0)     # the runner's Job Object has ended the fake worker
        restarted = self.new_bridge()
        report = restarted.ensure_started()
        self.assertEqual([(item["job_id"], item["state"]) for item in report["recovered"]],
                         [(started["job_id"], "CRASHED")])
        self.assertIs(restarted.ensure_started(), report)      # once per bridge process
        self.assertIn("1 settled", bridgecore.format_health(restarted.health()))
        self.assertIsNone(restarted.store.lock_owner(work))

    def test_unreadable_job_is_reported_and_does_not_break_the_bridge(self):
        view = self.run_job()
        with open(os.path.join(view["job_dir"], "status.json"), "w", encoding="utf-8") as f:
            f.write("{ damaged")
        restarted = self.new_bridge()
        report = restarted.ensure_started()
        self.assertEqual([item["job_id"] for item in report["corrupt"]], [view["job_id"]])
        self.assertIsNone(report["error"])
        with self.assertRaisesRegex(BridgeError, "status.json"):
            restarted.poll(view["job_id"])
        self.assertEqual(restarted.jobs()[0]["state"], "CORRUPT")
        self.bridge = restarted
        self.assertEqual(self.run_job(self.workdir("other"))["state"], "SUCCEEDED")


class JobsAndCleanupTests(BridgeTestCase):
    def age(self, job_id):
        store = self.bridge.store
        status = store.get_status(job_id)
        status["ended_at"] = OLD
        jobstore.write_json_atomic(os.path.join(store.job_dir(job_id), "status.json"), status)

    def test_jobs_lists_and_filters(self):
        work_a, work_b = self.workdir("a"), self.workdir("b")
        first = self.run_job(work_a)["job_id"]
        self.configure(exit_code=1)
        second = self.run_job(work_b)["job_id"]
        self.assertEqual([job["job_id"] for job in self.bridge.jobs()], [second, first])
        self.assertEqual([job["job_id"] for job in self.bridge.jobs(state="succeeded")], [first])
        self.assertEqual([job["job_id"] for job in self.bridge.jobs(working_dir=work_b)], [second])
        self.assertEqual([job["job_id"] for job in self.bridge.jobs(limit=1)], [second])
        self.assertEqual(self.bridge.jobs(state="RUNNING"), [])
        text = bridgecore.format_jobs(self.bridge.jobs())
        self.assertIn("[WORKER JOBS]", text)
        self.assertIn(first, text)
        self.assertIn("**WORKER_FAILED**", text)
        self.assertIn("(no job matches)", bridgecore.format_jobs([]))

    def test_jobs_arguments_are_validated(self):
        for kwargs in ({"state": "BOGUS"}, {"state": 1}, {"limit": 0}, {"limit": 201}, {"limit": True},
                       {"limit": "5"}, {"working_dir": "a\0b"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(BridgeError):
                self.bridge.jobs(**kwargs)

    def test_cleanup_is_a_dry_run_unless_asked_and_keeps_recent_and_running_jobs(self):
        old = self.run_job(self.workdir("a"))
        recent = self.run_job(self.workdir("b"))["job_id"]
        self.configure(duration=60)
        running = self.bridge.execute("antigravity", "Lungo.", self.workdir("c"))["job_id"]
        self.age(old["job_id"])

        report = self.bridge.cleanup()
        self.assertEqual((report["dry_run"], report["deleted"]), (True, [old["job_id"]]))
        self.assertEqual(report["kept"], {recent: "recent", running: "not_terminal"})
        self.assertTrue(os.path.isdir(old["job_dir"]))
        self.assertIn("DRY RUN", bridgecore.format_cleanup(report))

        report = self.bridge.cleanup(30, dry_run=False)
        self.assertEqual(report["deleted"], [old["job_id"]])
        self.assertFalse(os.path.exists(old["job_dir"]))
        self.assertIn("EXECUTED", bridgecore.format_cleanup(report))
        self.assertEqual(sorted(job["job_id"] for job in self.bridge.jobs()), sorted([recent, running]))
        self.assertEqual(self.bridge.poll(running)["state"], "RUNNING")
        with self.assertRaises(BridgeError):
            self.bridge.poll(old["job_id"])

    def test_cleanup_arguments_are_validated(self):
        for args in ((0,), (0.5,), ("30",), (True,), (None,), (30, "no"), (30, 0)):
            with self.subTest(args=args), self.assertRaises(BridgeError):
                self.bridge.cleanup(*args)

    def test_health_reports_the_store_and_all_workers(self):
        self.run_job()
        info = self.bridge.health()
        self.assertTrue(info["online"])
        self.assertEqual(set(info["workers"].keys()), {"antigravity", "claude", "codex"})
        for w in info["workers"].values():
            self.assertTrue(w["found"])
            self.assertTrue(w["ok"])
            self.assertIn("fake-worker 1.0.0", w["version"])
        self.assertEqual(info["jobs"], {"SUCCEEDED": 1})
        self.assertEqual(info["store_root"], self.bridge.store.root)
        text = bridgecore.format_health(info)
        self.assertIn("Master-Worker Bridge is ONLINE", text)
        self.assertIn("fake-new-conversation", text)


class PlanTests(BridgeTestCase):
    def start_plan(self, work, worker="antigravity", **kwargs):
        """bridge.plan() in a thread, returned once its Worker is running."""
        outcome = {}

        def call():
            try:
                outcome["view"] = self.bridge.plan(worker, "Analizza il progetto.", work, **kwargs)
            except BaseException as error:  # reported by the test thread
                outcome["error"] = error

        thread = threading.Thread(target=call)
        thread.start()
        self.addCleanup(thread.join, 90)
        self.assertTrue(wait_for(lambda: self.phase_running() or "error" in outcome), outcome)
        return thread, outcome

    def end_plan(self, thread, outcome):
        thread.join(90)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", outcome)
        return outcome["view"]

    def test_clean_plan_is_verified_and_records_the_session(self):
        work = self.workdir()
        self.write(work, "keep.txt", "originale")
        view = self.bridge.plan("antigravity", "Analizza il progetto.", work)
        self.assertEqual((view["state"], view["kind"], view["worker"]), ("SUCCEEDED", "plan", "antigravity"))
        rollback = view["rollback"]
        self.assertEqual((rollback["created"], rollback["modified"], rollback["deleted"]), ([], [], []))
        self.assertTrue(rollback["immediate"])
        self.assertFalse(view["plan_unsettled"])
        self.assertFalse(os.path.exists(os.path.join(view["job_dir"], bridgecore.SNAPSHOT_DIR)))
        self.assertEqual(os.listdir(self.bridge.staging_root), [])
        text = bridgecore.format_plan(view)
        self.assertIn("[WORKER PROPOSED PLAN]", text)
        self.assertIn("- **Worker**: antigravity", text)
        self.assertIn("**Status**: SUCCESS", text)
        self.assertIn("Verified (0 modifications)", text)
        self.assertNotIn("INTEGRITY NOTICE", text)
        self.assertEqual(self.read(view["job_dir"], "prompt.txt"),
                         bridgecore.WORKER_PLAN_PROMPT + "Analizza il progetto.")
        self.assertIn("--disable-slash-commands", self.record()["flags"])
        self.assertEqual(self.sessions(), {"antigravity": {bridgecore.normalize_path(work): "fake-new-conversation"}})

        # worker_execute(continue_session=True) inherits the planning conversation.
        self.run_job(work, task="Esegui il piano.", continue_session=True)
        self.assertEqual(self.record()["conversation"], "fake-new-conversation")

    def test_changes_made_during_the_turn_are_reverted_and_reported(self):
        work = self.workdir()
        self.write(work, "keep.txt", "originale")
        self.write(work, "gone.txt", "da ripristinare")
        os.makedirs(os.path.join(work, "pkg"))
        self.write(os.path.join(work, "pkg"), "mod.py", "x = 1\n")
        self.configure(duration=3)
        thread, outcome = self.start_plan(work)

        with self.assertRaisesRegex(BridgeError, "busy"):       # the plan owns the directory
            self.bridge.execute("antigravity", "Intanto.", work)
        self.write(work, "keep.txt", "manomesso")
        self.write(os.path.join(work, "pkg"), "mod.py", "x = 2\n")
        os.remove(os.path.join(work, "gone.txt"))
        os.makedirs(os.path.join(work, "nuova"))
        self.write(os.path.join(work, "nuova"), "new.txt", "creato dal Worker")

        view = self.end_plan(thread, outcome)
        self.assertEqual(view["state"], "SUCCEEDED")
        rollback = view["rollback"]
        self.assertEqual(rollback["created"], [os.path.join("nuova", "new.txt")])
        self.assertEqual(sorted(rollback["modified"]), ["keep.txt", os.path.join("pkg", "mod.py")])
        self.assertEqual(rollback["deleted"], ["gone.txt"])
        self.assertEqual((rollback["skipped"], rollback["failed"]), ([], []))
        self.assertEqual(self.read(work, "keep.txt"), "originale")
        self.assertEqual(self.read(work, "gone.txt"), "da ripristinare")
        self.assertEqual(self.read(os.path.join(work, "pkg"), "mod.py"), "x = 1\n")
        self.assertFalse(os.path.exists(os.path.join(work, "nuova")))
        text = bridgecore.format_plan(view)
        self.assertIn("SECURITY / INTEGRITY NOTICE", text)
        self.assertIn("Protected (modifications reverted)", text)
        kept = os.path.join(view["job_dir"], "reverted")
        self.assertIn(kept, text)
        self.assertEqual(self.read(kept, "keep.txt"), "manomesso")
        self.assertEqual(self.read(os.path.join(kept, "nuova"), "new.txt"), "creato dal Worker")
        self.assertEqual(self.bridge.settle_plans(), [])
        self.assertEqual(self.run_job(work)["state"], "SUCCEEDED")

    def test_plan_is_refused_while_another_job_owns_the_directory(self):
        work = self.workdir()
        self.configure(duration=4)
        job_id = self.bridge.execute("antigravity", "Lungo.", work)["job_id"]
        with self.assertRaisesRegex(BridgeError, job_id):
            self.bridge.plan("antigravity", "Analizza.", work)
        self.assertEqual(len(self.bridge.store._job_ids()), 1)
        self.assertEqual(os.listdir(self.bridge.staging_root) if os.path.isdir(self.bridge.staging_root) else [], [])

    def test_failed_plan_is_reported_as_failed_and_still_rolled_back(self):
        work = self.workdir()
        self.write(work, "keep.txt", "originale")
        self.configure(duration=60)
        thread, outcome = self.start_plan(work, timeout_seconds=2)
        self.write(work, "keep.txt", "manomesso")
        view = self.end_plan(thread, outcome)
        self.assertEqual(view["state"], "TIMED_OUT")
        self.assertEqual(view["rollback"]["modified"], ["keep.txt"])
        self.assertEqual(self.read(work, "keep.txt"), "originale")
        self.assertIn("**Status**: FAILED", bridgecore.format_plan(view))

    def test_plan_refuses_a_directory_that_contains_the_job_store(self):
        with self.assertRaisesRegex(BridgeError, "cannot be snapshotted"):
            self.bridge.plan("antigravity", "Analizza.", self.tmp)


class SnapshotScopeTests(BridgeTestCase):
    """What a plan snapshot copies, and what it refuses to copy."""

    def snapshot(self, work):
        return bridgecore.DirectorySnapshot(work, os.path.join(self.tmp, "backup"))

    def put(self, work, rel, content="x"):
        path = os.path.join(work, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def git(self, work, *argv):
        subprocess.run(["git", *argv], cwd=work, check=True, capture_output=True, timeout=30)

    @staticmethod
    def names(snapshot):
        return {p.replace(os.sep, "/") for p in snapshot.initial_files}

    def test_caches_are_never_copied_and_unproven_build_dirs_are(self):
        work = self.workdir()
        for rel in ("src/a.py", ".gradle/c.bin", "web/.next/c.js", ".mypy_cache/c.json", "bin/tool.sh", "build/x.txt",
                    "target/CACHEDIR.TAG", "target/debug/big.bin", "venv/pyvenv.cfg", "venv/lib.py"):
            self.put(work, rel)
        self.assertEqual(self.names(self.snapshot(work)), {"src/a.py", "bin/tool.sh", "build/x.txt"})

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_git_ignored_build_dirs_are_skipped_but_other_ignored_files_stay_protected(self):
        work = self.workdir()
        self.git(work, "init", "-q")
        self.put(work, ".gitignore", "build/\nobj/\n.env\nprivate/\n")
        for rel in (".env", "private/key.txt", "build/out.bin", "app/obj/o.bin", "bin/tool.sh"):
            self.put(work, rel)
        snapshot = self.snapshot(work)
        self.assertEqual(self.names(snapshot), {".gitignore", ".env", "private/key.txt", "bin/tool.sh"})
        self.assertEqual(snapshot.skipped_dirs, {"build", os.path.join("app", "obj")})

    def test_rollback_leaves_skipped_dirs_alone_and_still_reverts_the_rest(self):
        work = self.workdir()
        self.put(work, "keep.txt", "before")
        self.put(work, "target/CACHEDIR.TAG")
        manifest = os.path.join(self.tmp, "snapshot.json")
        self.snapshot(work).save(manifest)
        self.put(work, "keep.txt", "after")
        self.put(work, "target/new.bin")
        self.put(work, "build/new.txt")                         # a build directory the turn created
        os.makedirs(os.path.join(work, "target", "empty"))
        changes = bridgecore.DirectorySnapshot.load(manifest, os.path.join(self.tmp, "backup")).rollback()
        self.assertEqual((changes["created"], changes["modified"], changes["failed"]),
                         ([os.path.join("build", "new.txt")], ["keep.txt"], []))
        self.assertFalse(os.path.exists(os.path.join(work, "build")))
        self.assertTrue(os.path.isdir(os.path.join(work, "target", "empty")))
        self.assertTrue(os.path.isfile(os.path.join(work, "target", "new.bin")))

    def test_links_to_other_folders_are_never_followed(self):
        work, outside = self.workdir(), os.path.join(self.tmp, "outside")
        self.put(work, "a.txt")
        self.put(outside, "old.txt", "old")
        for name, target in (("link", outside), ("loop", work)):
            subprocess.run(["cmd", "/c", "mklink", "/J", os.path.join(work, name), target], check=True,
                           capture_output=True)
        snapshot = self.snapshot(work)
        self.assertEqual(self.names(snapshot), {"a.txt"})
        self.put(outside, "old.txt", "changed by someone else")
        self.put(outside, "new.txt")
        snapshot.rollback()
        self.assertEqual(sorted(os.listdir(outside)), ["new.txt", "old.txt"])
        with open(os.path.join(outside, "old.txt"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "changed by someone else")
        self.assertTrue(os.path.isdir(os.path.join(work, "link")))

    def test_reverted_files_are_kept_because_the_user_may_have_made_the_change(self):
        work, kept = self.workdir(), os.path.join(self.tmp, "reverted")
        self.put(work, "src/mine.py", "before")
        snapshot = self.snapshot(work)
        self.put(work, "src/mine.py", "user edit")
        self.put(work, "notes/new.md", "user note")
        snapshot.rollback(keep_dir=kept)
        self.assertFalse(os.path.exists(os.path.join(work, "notes")))
        for path, text in ((os.path.join(work, "src", "mine.py"), "before"),
                           (os.path.join(kept, "src", "mine.py"), "user edit"),
                           (os.path.join(kept, "notes", "new.md"), "user note")):
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), text)

    def test_git_is_never_taken_from_the_current_directory(self):
        work = self.workdir()
        self.put(work, "build/x.txt")
        self.put(work, "git.exe")
        with mock.patch.object(bridgecore.subprocess, "run", side_effect=OSError) as run:
            with mock.patch.dict(os.environ, {"PATH": work + "-missing"}):
                self.snapshot(work)
            run.assert_not_called()
            fake_bin = os.path.join(self.tmp, "bin")
            git = self.put(fake_bin, "git.exe")
            with mock.patch.dict(os.environ, {"PATH": fake_bin}):
                bridgecore.DirectorySnapshot(work, os.path.join(self.tmp, "backup2"))
            self.assertEqual(os.path.normcase(run.call_args.args[0][0]), os.path.normcase(git))

    def test_a_workspace_over_the_limit_is_refused_before_anything_is_copied(self):
        work = self.workdir()
        self.put(work, "assets/big.bin", "x" * 300_000)
        with mock.patch.dict(os.environ, {bridgecore.SNAPSHOT_LIMIT_ENV: "0.1"}):
            with self.assertRaisesRegex(BridgeError, r"(?s)limit 0\.1 MB.*assets.*MASTER_WORKER_SNAPSHOT_MAX_MB"):
                self.bridge.plan("antigravity", "Analizza.", work)
        self.assertEqual(self.bridge.jobs(), [])
        staging = self.bridge.staging_root
        self.assertEqual(os.listdir(staging) if os.path.isdir(staging) else [], [])
        for bad in ("abc", "0", "-5", "inf", "nan"):
            with mock.patch.dict(os.environ, {bridgecore.SNAPSHOT_LIMIT_ENV: bad}):
                with self.assertRaisesRegex(BridgeError, "positive number"):
                    bridgecore.snapshot_limit_mb()


class PlanRecoveryTests(BridgeTestCase):
    """The bridge dies during a plan turn: the next bridge owes the workspace its rollback."""

    def orphan_plan(self, work, duration=3):
        self.configure(duration=duration)
        script = PLAN_SCRIPT.format(root=ROOT)
        popen = subprocess.Popen([PY, "-c", script, json.dumps({"bridge": self.bridge_args(), "work": work})],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.sleepers.append(popen)
        self.assertTrue(wait_for(lambda: self.phase_running() or popen.poll() is not None, 30))
        self.assertIsNone(popen.poll(), "the planning bridge ended before its Worker started")
        popen.kill()
        popen.wait()
        return self.bridge.store._job_ids()[0]

    def wait_terminal(self, job_id):
        store = self.bridge.store
        self.assertTrue(wait_for(lambda: store.get_status(job_id)["state"] in jobstore.TERMINAL_STATES, 40))

    def test_next_bridge_rolls_back_the_plan_of_a_dead_bridge(self):
        work = self.workdir()
        self.write(work, "keep.txt", "originale")
        job_id = self.orphan_plan(work)
        self.write(work, "keep.txt", "manomesso")
        self.write(work, "new.txt", "creato dal Worker")
        with self.assertRaisesRegex(BridgeError, "busy"):       # still running, rollback still owed
            self.bridge.execute("antigravity", "Intanto.", work)
        self.wait_terminal(job_id)                              # the runner did not need its bridge
        self.assertEqual(self.read(work, "keep.txt"), "manomesso")

        restarted = self.new_bridge()
        report = restarted.ensure_started()
        self.assertEqual((report["unsettled_plans"], report["error"]), ([], None))
        self.assertEqual(self.read(work, "keep.txt"), "originale")
        self.assertFalse(os.path.exists(os.path.join(work, "new.txt")))
        view = restarted.poll(job_id)
        self.assertEqual((view["state"], view["kind"], view["plan_unsettled"]), ("SUCCEEDED", "plan", False))
        self.assertEqual((view["rollback"]["modified"], view["rollback"]["created"]), (["keep.txt"], ["new.txt"]))
        self.assertFalse(view["rollback"]["immediate"])
        self.assertIn("Protected (modifications reverted)", bridgecore.format_job(view))
        self.assertEqual(restarted.load_sessions(),
                         {"antigravity": {bridgecore.normalize_path(work): "fake-new-conversation"}})

    def test_late_rollback_spares_files_changed_after_the_turn_ended(self):
        work = self.workdir()
        self.write(work, "keep.txt", "originale")
        job_id = self.orphan_plan(work, duration=2)
        self.write(work, "keep.txt", "manomesso")
        self.wait_terminal(job_id)
        time.sleep(1.5)
        self.write(work, "later.txt", "scritto dal Master dopo il turno")
        with mock.patch.object(bridgecore, "ROLLBACK_SLACK_S", 0.5):
            self.assertEqual(self.bridge.settle_plans(), [])
        rollback = self.bridge.poll(job_id)["rollback"]
        self.assertEqual((rollback["modified"], rollback["skipped"]), (["keep.txt"], ["later.txt"]))
        self.assertEqual(self.read(work, "keep.txt"), "originale")
        self.assertEqual(self.read(work, "later.txt"), "scritto dal Master dopo il turno")
        self.assertIn("Not reverted", bridgecore.format_plan(self.bridge.poll(job_id)))

    def test_execute_first_settles_a_finished_plan_then_runs(self):
        work = self.workdir()
        self.write(work, "keep.txt", "originale")
        job_id = self.orphan_plan(work, duration=2)
        self.write(work, "keep.txt", "manomesso")
        self.wait_terminal(job_id)
        self.configure()
        self.assertEqual(self.run_job(work)["state"], "SUCCEEDED")
        self.assertEqual(self.read(work, "keep.txt"), "originale")
        self.assertFalse(self.bridge.poll(job_id)["plan_unsettled"])

    def test_cleanup_never_deletes_a_snapshot_that_is_still_owed(self):
        work = self.workdir()
        self.write(work, "keep.txt", "originale")
        job_id = self.orphan_plan(work, duration=30)
        with self.assertRaisesRegex(BridgeError, job_id):
            self.bridge.cleanup(30, dry_run=False)
        self.assertTrue(self.bridge.cancel(job_id)["accepted"])
        self.assertEqual(self.finished(job_id, timeout=20)["state"], "CANCELLED")
        self.assertEqual(self.bridge.cleanup(30, dry_run=False)["deleted"], [])


class ServerToolTests(BridgeTestCase):
    """The MCP tools as a Master calls them: text in, text out, never an exception."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(server, "bridge", self.bridge)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_execute_poll_cancel_jobs_cleanup_status(self):
        work = self.workdir()
        self.configure(duration=2)
        text = server.worker_execute("antigravity", "Fai il lavoro.", work)
        self.assertIn("[WORKER JOB STARTED]", text)
        self.assertIn("- **Worker**: antigravity", text)
        job_id = JOB_ID_RE.search(text).group(1)

        self.assertIn("[WORKER JOB RUNNING]", anyio.run(server.worker_poll, job_id))
        self.assertIn(f"busy: job {job_id}", server.worker_execute("claude", "Altro.", work))
        before = time.monotonic()
        text = anyio.run(server.worker_poll, job_id, 60)
        self.assertLess(time.monotonic() - before, 30)      # long-polling ends with the job
        self.assertIn("[WORKER RESULT ENVELOPE]", text)
        self.assertIn("- **Worker**: antigravity\n", text)
        self.assertIn("- **State**: SUCCEEDED\n- **Status**: SUCCESS\n", text)
        self.assertIn("`fake-new-conversation`", text)

        self.assertIn(job_id, server.worker_jobs())
        self.assertIn("(no job matches)", server.worker_jobs(state="RUNNING"))
        self.assertIn("[WORKER CANCEL NOT NEEDED]", server.worker_cancel(job_id))
        self.assertIn("DRY RUN", server.worker_jobs_cleanup())
        self.assertIn("Master-Worker Bridge is ONLINE", server.worker_status())

    def test_cancel_through_the_tools(self):
        self.configure(duration=60)
        job_id = JOB_ID_RE.search(server.worker_execute("antigravity", "Lungo.", self.workdir())).group(1)
        self.assertTrue(wait_for(lambda: self.phase_running(job_id)))
        self.assertIn("[WORKER CANCEL REQUESTED]", server.worker_cancel(job_id))
        self.assertIn("- **State**: CANCELLED\n- **Status**: FAILED\n", anyio.run(server.worker_poll, job_id, 30))

    def test_plan_tool_returns_the_plan(self):
        work = self.workdir()
        text = anyio.run(server.worker_plan, "antigravity", "Analizza il progetto.", work)
        self.assertIn("[WORKER PROPOSED PLAN]", text)
        self.assertIn("- **Worker**: antigravity", text)
        self.assertIn("Verified (0 modifications)", text)
        self.assertIn("[WORKER JOB STARTED]", server.worker_execute("antigravity", "Esegui.", work, True))
        self.assertTrue(wait_for(lambda: os.path.exists(self.record_path) and
                                 self.record()["conversation"] == "fake-new-conversation"))

    def test_errors_come_back_as_error_text(self):
        work = self.workdir()
        self.assertTrue(server.worker_execute("bogus", "x", work).startswith("[ERROR]: unknown worker"))
        for unclear in ("", "some/project"):
            self.assertIn("absolute path", server.worker_execute("antigravity", "x", unclear))
            self.assertIn("absolute path", anyio.run(server.worker_plan, "antigravity", "x", unclear))
        self.assertTrue(server.worker_execute("claude", "x", work, use_sandbox=True).startswith("[ERROR]:"))
        self.assertTrue(server.worker_execute("antigravity", "  ", work).startswith("[ERROR]: task is empty"))
        self.assertTrue(server.worker_execute("antigravity", "x", work, True).startswith("[ERROR]: No existing"))
        self.assertTrue(server.worker_execute("antigravity", "x", work, prompt_transport="stdin").startswith("[ERROR]"))
        self.assertTrue(anyio.run(server.worker_poll, "nope").startswith("[ERROR]: invalid job id"))
        self.assertTrue(anyio.run(server.worker_poll, "0" * 32).startswith("[ERROR]: job not found"))
        self.assertTrue(anyio.run(server.worker_poll, "0" * 32, -5).startswith("[ERROR]: wait_seconds"))
        self.assertTrue(server.worker_cancel("nope").startswith("[ERROR]"))
        self.assertTrue(server.worker_jobs(state="BOGUS").startswith("[ERROR]"))
        self.assertTrue(server.worker_jobs_cleanup(0).startswith("[ERROR]"))
        self.assertTrue(anyio.run(server.worker_plan, "antigravity", "", work).startswith("[ERROR]"))
        self.assertTrue(anyio.run(server.worker_plan, "unknown", "x", work).startswith("[ERROR]: unknown worker"))

    def test_all_tools_are_registered_under_master_worker_server(self):
        self.assertEqual(server.app.name, "master-worker")
        tools = {tool.name for tool in anyio.run(server.app.list_tools)}
        self.assertEqual(tools, {"worker_execute", "worker_poll", "worker_cancel", "worker_jobs",
                                 "worker_jobs_cleanup", "worker_plan", "worker_status"})


class CliTests(BridgeTestCase):
    """bridge.py is a thin client of the same core."""

    def cli(self, *argv):
        out = io.StringIO()
        with mock.patch.object(bridgecore, "Bridge", return_value=self.bridge), contextlib.redirect_stdout(out):
            code = bridge_cli.main(list(argv))
        return code, out.getvalue()

    def test_task_is_started_and_followed_to_its_result(self):
        work = self.workdir()
        self.configure(duration=1)
        code, out = self.cli("--worker", "antigravity", "--dir", work, "Fai", "il", "lavoro")
        self.assertEqual(code, 0, out)
        self.assertIn("[WORKER JOB STARTED]", out)
        self.assertIn("[WORKER RESULT ENVELOPE]", out)
        self.assertIn("WORKER RESULT\nStatus: SUCCESS", out)

        self.configure(worker_status="FAILED")
        code, out = self.cli("--worker", "antigravity", "--dir", work, "-c", "Correggi")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.record()["conversation"], "fake-new-conversation")

    def test_no_wait_poll_cancel_jobs_cleanup_status(self):
        work = self.workdir()
        self.configure(duration=60)
        code, out = self.cli("--worker", "antigravity", "--dir", work, "--no-wait", "--prompt-transport", "file",
                             "--timeout", "120", "Lungo")
        self.assertEqual(code, 0, out)
        self.assertNotIn("RESULT ENVELOPE", out)
        job_id = JOB_ID_RE.search(out).group(1)
        self.assertEqual(self.bridge.store.get_request(job_id)["prompt_transport"], "file")
        self.assertEqual(self.bridge.store.get_request(job_id)["timeout_seconds"], 120)

        self.assertIn("[WORKER JOB RUNNING]", self.cli("--poll", job_id)[1])
        self.assertIn(job_id, self.cli("--jobs", "--state", "RUNNING", "--dir", work)[1])
        self.assertIn("[WORKER CANCEL REQUESTED]", self.cli("--cancel", job_id)[1])
        code, out = self.cli("--poll", job_id, "--wait", "30")
        self.assertEqual(code, 0)
        self.assertIn("- **State**: CANCELLED", out)
        self.assertIn("DRY RUN", self.cli("--cleanup")[1])
        self.assertIn("Master-Worker Bridge is ONLINE", self.cli("--status")[1])

    def test_stats_compare_the_workers(self):
        self.assertIn("none yet", self.cli("--stats")[1])
        work = self.workdir()
        self.assertEqual(self.cli("--worker", "Antigravity", "--dir", work, "--round", "0", "Fai")[0], 0)
        self.cli("--worker", "antigravity", "--dir", work, "--round", "1", "-c", "Correggi")
        self.cli("--worker", "antigravity", "--dir", work, "--plan", "Pianifica")
        code, out = self.cli("--stats")
        self.assertEqual(code, 0)
        self.assertIn("**antigravity**: 2 jobs | claimed SUCCESS 100% (2/2) | rework rounds 50% (1/2)", out)
        self.assertIn("**antigravity**: 2 jobs", self.cli("--status")[1])

    def test_plan_and_errors(self):
        work = self.workdir()
        code, out = self.cli("--worker", "antigravity", "--dir", work, "--plan", "Pianifica")
        self.assertEqual(code, 0, out)
        self.assertIn("[WORKER PROPOSED PLAN]", out)
        code, out = self.cli("--dir", work, "MissingWorkerFlag")
        self.assertEqual(code, 1)
        self.assertIn("[ERROR]: --worker is required", out)
        code, out = self.cli("--worker", "bogus", "--dir", work, "BadWorkerFlag")
        self.assertEqual(code, 1)
        self.assertIn("[ERROR]: unknown worker", out)
        code, out = self.cli("--poll", "nope")
        self.assertEqual(code, 1)
        self.assertIn("[ERROR]: invalid job id", out)
        code, out = self.cli("--worker", "antigravity", "--dir", self.workdir("fresh"), "-c", "Continua")
        self.assertEqual(code, 1)
        self.assertIn("[ERROR]: No existing", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
