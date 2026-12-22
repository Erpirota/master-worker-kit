"""Tests for runner.py with tests/fake_worker.py. Run from the repository root:

    python -m unittest discover -s tests -p "test_runner.py" -v

Every process touched here is created by the tests themselves.
"""
import hashlib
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
import runner  # noqa: E402
import winjob  # noqa: E402

PY = getattr(sys, "_base_executable", None) or sys.executable    # in a venv sys.executable is a redirector with its own PID
RUNNER = os.path.join(ROOT, "runner.py")
FAKE_WORKER = os.path.join(ROOT, "tests", "fake_worker.py")
TREE = ("worker", "child", "grandchild")


def wait_for(predicate, timeout=20.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class RunnerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="runner_test_")
        self._env_patch = mock.patch.dict(os.environ, {"CODEX_HOME": os.path.join(self.tmp, "codex_home")})
        self._env_patch.start()
        self.started = []  # (pid, creation_time) of runners and helper processes started in background
        self.addCleanup(self._cleanup)
        self.addCleanup(self._env_patch.stop)

    def _cleanup(self):
        for pid, created in self.started:
            if winjob.is_pid_alive(pid, created):
                try:
                    os.kill(pid, signal.SIGTERM)  # a dead runner closes its job: the fake worker tree dies with it
                except OSError:
                    pass  # it exited by itself between the check and the kill
        wait_for(lambda: not any(winjob.is_pid_alive(p, c) for p, c in self.started), timeout=10)
        wait_for(self._rmtree, timeout=10)

    def _rmtree(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        return not os.path.exists(self.tmp)

    # ---- helpers -----------------------------------------------------------------------

    def make_job(self, config=None, prompt="Fai il lavoro.", name="job", worker="antigravity", **request):
        job_dir = os.path.join(self.tmp, name)
        project = os.path.join(self.tmp, name + "-project")
        tree_dir = os.path.join(self.tmp, name + "-tree")
        for d in (job_dir, project, tree_dir):
            os.makedirs(d)
        config = dict(config or {})
        config.setdefault("record_path", os.path.join(self.tmp, name + "-record.json"))
        if config.pop("tree", False):
            config["tree_dir"] = tree_dir
        config_path = os.path.join(self.tmp, name + "-fake.json")
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(config, f)
        data = {"schema": 1, "job_id": "test-" + name, "worker": worker, "working_dir": project,
                "continue_session": False, "timeout_seconds": 30, "worker_path": PY,
                "worker_pre_args": [FAKE_WORKER, "--fake-config", config_path]}
        data.update(request)
        for key in [k for k, v in data.items() if v is None]:
            del data[key]
        with open(os.path.join(job_dir, "request.json"), "w", encoding="utf-8") as f:
            json.dump(data, f)
        with open(os.path.join(job_dir, "prompt.txt"), "w", encoding="utf-8", newline="") as f:
            f.write(prompt)
        with open(os.path.join(job_dir, "status.json"), "w", encoding="utf-8") as f:
            json.dump({"schema": 1, "job_id": data.get("job_id"), "worker": data.get("worker"),
                       "state": "RUNNING", "phase": "starting", "created_at": runner.now_iso()}, f)
        self.record_path = config["record_path"]
        self.tree_dir = tree_dir
        return job_dir

    def run_sync(self, job_dir, timeout=60):
        return subprocess.run([PY, RUNNER, "--job-dir", job_dir], timeout=timeout, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True)

    def run_background(self, job_dir):
        info = runner.start_runner(job_dir)
        self.started.append((info["pid"], info["creation_time"]))
        return info

    def status(self, job_dir):
        return runner.read_json(os.path.join(job_dir, "status.json"))

    def result(self, job_dir):
        return runner.read_json(os.path.join(job_dir, "result.json"))

    def wait_terminal(self, job_dir, timeout=40):
        self.assertTrue(wait_for(lambda: self.status(job_dir).get("state") in runner.TERMINAL_STATES, timeout),
                        "job did not reach a terminal state: %s" % self.status(job_dir))
        return self.status(job_dir)

    def wait_tree(self):
        self.assertTrue(wait_for(lambda: all(os.path.exists(os.path.join(self.tree_dir, n + ".pid"))
                                             for n in TREE)), "fake worker tree did not start")
        pids = {}
        for name in TREE:
            with open(os.path.join(self.tree_dir, name + ".pid")) as f:
                pids[name] = int(f.read())
        times = {n: winjob.process_creation_time(p) for n, p in pids.items()}
        self.assertTrue(all(times.values()), "tree processes vanished before they could be inspected")
        self.assertEqual(len(set(pids.values())), 3)
        return pids, times

    def alive(self, pids, times):
        return [n for n in pids if winjob.is_pid_alive(pids[n], times[n])]

    def assert_tree_dead(self, pids, times, timeout=6.0):
        self.assertTrue(wait_for(lambda: not self.alive(pids, times), timeout),
                        "still alive: %s" % self.alive(pids, times))


class OutcomeTests(RunnerTestCase):
    def test_success(self):
        job_dir = self.make_job()
        completed = self.run_sync(job_dir)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        status, result = self.status(job_dir), self.result(job_dir)
        self.assertEqual(status["state"], "SUCCEEDED")
        self.assertIsNone(status["phase"])
        self.assertEqual(status["exit"]["reason"], "exited")
        self.assertEqual(status["exit"]["worker_exit_code"], 0)
        self.assertTrue(status["exit"]["tree_empty"])
        self.assertTrue(status["started_at"] and status["ended_at"] and status["created_at"])
        self.assertIsInstance(status["duration_s"], float)
        self.assertEqual(status["conversation_id"], "fake-new-conversation")
        self.assertEqual(status["result_path"], os.path.join(job_dir, "result.json"))
        for path in status["logs"].values():
            self.assertTrue(os.path.isfile(path), path)
        self.assertEqual(status["runner"]["pid"] > 0, True)
        self.assertEqual(result["schema"], 1)
        self.assertEqual(result["job_id"], "test-job")
        self.assertEqual(result["worker"], "antigravity")
        self.assertEqual(result["state"], "SUCCEEDED")
        self.assertEqual(result["worker_status"], "SUCCESS")
        self.assertEqual(result["conversation_id"], "fake-new-conversation")
        self.assertEqual(result["transport"]["exit_code"], 0)
        self.assertEqual(result["exit"]["reason"], "exited")
        self.assertIn("Task completed.", result["response"])
        self.assertEqual(result["response_chars"], len(result["response"]))
        self.assertEqual(result["stderr_tail"], [])
        heartbeat = runner.read_json(os.path.join(job_dir, "heartbeat.json"))
        self.assertFalse(heartbeat["worker_alive"])
        self.assertEqual(heartbeat["job_id"], "test-job")

    def test_command_form_matches_the_antigravity_adapter(self):
        prompt = "Riga uno\nriga \"due\" con spazi, àè€ e %PATH% & | > <\n"
        job_dir = self.make_job(prompt=prompt)
        self.run_sync(job_dir)
        record = runner.read_json(self.record_path)
        self.assertEqual(record["argv_order"], ["-p", "--output-format", "--dangerously-skip-permissions"])
        self.assertEqual(record["output_format"], "json")
        self.assertIsNone(record["conversation"])
        self.assertEqual(record["prompt_sha256"], hashlib.sha256(prompt.encode("utf-8")).hexdigest())
        self.assertEqual(os.path.normcase(record["cwd"]), os.path.normcase(os.path.join(self.tmp, "job-project")))

    def test_continue_session_uses_the_given_conversation(self):
        job_dir = self.make_job(continue_session=True, conversation_id="conv-123")
        self.run_sync(job_dir)
        record = runner.read_json(self.record_path)
        self.assertEqual(record["conversation"], "conv-123")
        self.assertEqual(record["argv_order"],
                         ["-p", "--output-format", "--dangerously-skip-permissions", "--conversation"])
        result = self.result(job_dir)
        self.assertEqual(result["conversation_id"], "conv-123")
        self.assertTrue(result["conversation_resumed"])

    def test_conversation_id_without_continue_session_starts_fresh(self):
        job_dir = self.make_job(continue_session=False, conversation_id="conv-123")
        self.run_sync(job_dir)
        self.assertIsNone(runner.read_json(self.record_path)["conversation"])

    def test_worker_declared_failure_is_still_a_completed_job(self):
        job_dir = self.make_job({"worker_status": "NEEDS_MASTER_DECISION"})
        self.run_sync(job_dir)
        result = self.result(job_dir)
        self.assertEqual(result["state"], "SUCCEEDED")
        self.assertEqual(result["worker_status"], "NEEDS_MASTER_DECISION")

    def test_worker_failure_on_non_zero_exit(self):
        job_dir = self.make_job({"exit_code": 3, "stderr_bytes": 500})
        self.assertEqual(self.run_sync(job_dir).returncode, 0)
        status, result = self.status(job_dir), self.result(job_dir)
        self.assertEqual(status["state"], "WORKER_FAILED")
        self.assertEqual(status["exit"], result["exit"])
        self.assertEqual(result["exit"]["reason"], "exited")
        self.assertEqual(result["transport"]["exit_code"], 3)
        self.assertEqual(result["stderr_tail"][-1], "last stderr line")

    def test_empty_or_uninterpretable_output_is_worker_failed(self):
        for index, config in enumerate(({"output": "empty"}, {"output": "garbage"}, {"output": "empty_response"},
                                        {"denied": True}, {"worker_status": None, "cli_status": "ERROR"})):
            with self.subTest(config=config):
                job_dir = self.make_job(config, name="job%d" % index)
                self.run_sync(job_dir)
                result = self.result(job_dir)
                self.assertEqual(result["state"], "WORKER_FAILED")
                self.assertEqual(result["transport"]["exit_code"], 0)
                self.assertEqual(self.status(job_dir)["state"], "WORKER_FAILED")

    def test_json_after_a_preamble_is_accepted(self):
        job_dir = self.make_job({"output": "preamble"})
        self.run_sync(job_dir)
        self.assertEqual(self.result(job_dir)["state"], "SUCCEEDED")


class TimeoutAndCancelTests(RunnerTestCase):
    def test_timeout_kills_the_whole_tree(self):
        job_dir = self.make_job({"duration": 20, "tree": True, "progressive": True}, timeout_seconds=2)
        started = time.monotonic()
        self.run_background(job_dir)
        pids, times = self.wait_tree()
        self.assertEqual(sorted(self.alive(pids, times)), sorted(TREE))
        status = self.wait_terminal(job_dir)
        self.assertLess(time.monotonic() - started, 12)
        self.assertEqual(status["state"], "TIMED_OUT")
        self.assertEqual(status["exit"]["reason"], "timeout")
        self.assertIsNone(status["exit"]["worker_exit_code"])
        self.assertTrue(status["exit"]["tree_empty"])
        self.assertEqual(status["worker_process"]["pid"], pids["worker"])
        self.assert_tree_dead(pids, times, timeout=1.0)
        result = self.result(job_dir)
        self.assertEqual(result["state"], "TIMED_OUT")
        self.assertIsNone(result["worker_status"])
        self.assertGreaterEqual(result["turn_duration_s"], 2.0)
        self.assertTrue(result["stderr_tail"] and result["stderr_tail"][-1].startswith("progress"))

    def test_cancel_request_kills_the_whole_tree(self):
        job_dir = self.make_job({"duration": 20, "tree": True}, timeout_seconds=30)
        self.run_background(job_dir)
        pids, times = self.wait_tree()
        time.sleep(1.0)
        self.assertEqual(self.status(job_dir)["state"], "RUNNING")
        self.assertEqual(self.status(job_dir)["phase"], "running")
        requested = time.monotonic()
        with open(os.path.join(job_dir, "cancel.request"), "w") as f:
            f.write("cancel")
        status = self.wait_terminal(job_dir)
        self.assertLess(time.monotonic() - requested, 5)
        self.assertEqual(status["state"], "CANCELLED")
        self.assertEqual(status["exit"]["reason"], "cancel")
        self.assertTrue(status["exit"]["tree_empty"])
        self.assert_tree_dead(pids, times, timeout=1.0)
        self.assertEqual(self.result(job_dir)["state"], "CANCELLED")

    def test_children_left_behind_by_a_finished_turn_are_removed(self):
        job_dir = self.make_job({"duration": 1.5, "tree": True})
        self.run_background(job_dir)
        pids, times = self.wait_tree()
        status = self.wait_terminal(job_dir)
        self.assertEqual(status["state"], "SUCCEEDED")
        self.assertGreaterEqual(status["exit"]["leftover_processes"], 2)  # child, grandchild (+ console host)
        self.assert_tree_dead(pids, times, timeout=1.0)


class RunnerLifetimeTests(RunnerTestCase):
    def test_runner_crash_takes_worker_and_its_descendants_down(self):
        job_dir = self.make_job({"duration": 40, "tree": True}, timeout_seconds=60)
        info = self.run_background(job_dir)
        pids, times = self.wait_tree()
        self.assertTrue(wait_for(lambda: self.status(job_dir).get("phase") == "running"))
        self.assertEqual(sorted(self.alive(pids, times)), sorted(TREE))
        self.assertTrue(winjob.is_pid_alive(info["pid"], info["creation_time"]))
        os.kill(info["pid"], signal.SIGTERM)  # TerminateProcess: no cleanup code runs in the runner
        self.assertTrue(wait_for(lambda: not winjob.is_pid_alive(info["pid"], info["creation_time"]), 5))
        self.assert_tree_dead(pids, times)
        # The runner had no chance to record anything: recovery (jobstore) will mark this CRASHED.
        self.assertEqual(self.status(job_dir)["state"], "RUNNING")
        self.assertFalse(os.path.exists(os.path.join(job_dir, "result.json")))

    def test_runner_survives_the_death_of_the_process_that_started_it(self):
        job_dir = self.make_job({"duration": 4, "tree": True, "progressive": True}, heartbeat_interval_s=0.5)
        code = ("import sys, time; sys.path.insert(0, %r); import runner; "
                "print(runner.start_runner(%r)['pid'], flush=True); time.sleep(60)" % (ROOT, job_dir))
        bridge = subprocess.Popen([PY, "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        try:
            runner_pid = int(bridge.stdout.readline())
            created = winjob.process_creation_time(runner_pid)
            self.started.append((runner_pid, created))
            pids, times = self.wait_tree()
        finally:
            bridge.kill()
            bridge.wait()
            bridge.stdout.close()
        seq = runner.read_json(os.path.join(job_dir, "heartbeat.json"))["seq"]
        time.sleep(1.5)
        self.assertTrue(winjob.is_pid_alive(runner_pid, created), "runner died with its parent")
        self.assertGreater(runner.read_json(os.path.join(job_dir, "heartbeat.json"))["seq"], seq)
        self.assertEqual(sorted(self.alive(pids, times)), sorted(TREE))
        status = self.wait_terminal(job_dir)
        self.assertEqual(status["state"], "SUCCEEDED")
        self.assertEqual(self.result(job_dir)["worker_status"], "SUCCESS")
        self.assert_tree_dead(pids, times)

    def test_a_job_directory_runs_only_once(self):
        job_dir = self.make_job()
        self.assertEqual(self.run_sync(job_dir).returncode, 0)
        before = self.status(job_dir)
        self.assertEqual(self.run_sync(job_dir).returncode, runner.EXIT_REFUSED)
        os.remove(os.path.join(job_dir, "runner.lock"))
        self.assertEqual(self.run_sync(job_dir).returncode, runner.EXIT_REFUSED)  # status is terminal
        self.assertEqual(self.status(job_dir), before)


class HeartbeatTests(RunnerTestCase):
    def test_heartbeat_is_updated_about_every_five_seconds(self):
        job_dir = self.make_job({"duration": 12, "progressive": True})
        self.run_background(job_dir)
        path = os.path.join(job_dir, "heartbeat.json")
        self.assertTrue(wait_for(lambda: os.path.exists(path)))
        first = runner.read_json(path)
        self.assertEqual(first["schema"], 1)
        self.assertEqual(first["job_id"], "test-job")
        self.assertTrue(first["worker_alive"])
        observed = [(time.monotonic(), first)]
        while len(observed) < 3:
            self.assertTrue(wait_for(lambda: runner.read_json(path)["seq"] > observed[-1][1]["seq"], 9),
                            "heartbeat stopped at seq %d" % observed[-1][1]["seq"])
            observed.append((time.monotonic(), runner.read_json(path)))
        beats = [b for _, b in observed]
        self.assertEqual([b["seq"] for b in beats], [1, 2, 3])
        for (t0, _), (t1, _) in zip(observed, observed[1:]):
            self.assertTrue(3.0 <= t1 - t0 <= 7.5, "interval %.1fs" % (t1 - t0))
        self.assertTrue(beats[0]["elapsed_s"] < beats[1]["elapsed_s"] < beats[2]["elapsed_s"])
        self.assertTrue(beats[0]["stderr_bytes"] < beats[1]["stderr_bytes"] < beats[2]["stderr_bytes"])
        self.assertLessEqual(beats[2]["stderr_bytes"], os.path.getsize(os.path.join(job_dir, "stderr.log")))
        self.assertEqual(beats[2]["stdout_bytes"], 0)  # the JSON arrives only at the end of the turn
        self.assertTrue(all(b["worker_alive"] for b in beats))
        self.assertEqual(self.wait_terminal(job_dir)["state"], "SUCCEEDED")
        final = runner.read_json(path)
        self.assertFalse(final["worker_alive"])
        self.assertGreater(final["stdout_bytes"], 0)


class OutputHandlingTests(RunnerTestCase):
    def test_output_is_streamed_to_files_not_held_in_memory(self):
        with open(RUNNER, encoding="utf-8") as f:
            source = f.read()
        for forbidden in ("capture_output", "PIPE", "communicate(", "check_output", "shell=True"):
            self.assertNotIn(forbidden, source)
        size = 6 * 1024 * 1024
        job_dir = self.make_job({"stderr_bytes": size, "exit_code": 1})
        self.run_sync(job_dir)
        result = self.result(job_dir)
        self.assertGreaterEqual(os.path.getsize(os.path.join(job_dir, "stderr.log")), size - 100)
        self.assertEqual(result["stderr_bytes"], os.path.getsize(os.path.join(job_dir, "stderr.log")))
        self.assertEqual(result["stdout_bytes"], os.path.getsize(os.path.join(job_dir, "stdout.log")))
        self.assertLessEqual(len(result["stderr_tail"]), runner.STDERR_TAIL_LINES)
        self.assertEqual(result["stderr_tail"][-1], "last stderr line")
        self.assertLess(os.path.getsize(os.path.join(job_dir, "result.json")), 64 * 1024)


class PromptTests(RunnerTestCase):
    LONG = "".join("riga %06d: istruzione con accenti àèìòù e simboli \"%%PATH%%\" & | <>\n" % i
                   for i in range(2000))

    def test_long_prompt_through_file_transport(self):
        self.assertGreater(len(self.LONG), 100000)
        job_dir = self.make_job(prompt=self.LONG, prompt_transport="file")
        self.run_sync(job_dir)
        self.assertEqual(self.result(job_dir)["state"], "SUCCEEDED", self.result(job_dir))
        record = runner.read_json(self.record_path)
        self.assertEqual(record["prompt_chars"], len(self.LONG))
        self.assertEqual(record["prompt_sha256"], hashlib.sha256(self.LONG.encode("utf-8")).hexdigest())
        self.assertLess(record["prompt_arg_chars"], 1000)
        self.assertIn(record["prompt_sha256"], self.result(job_dir)["response"])

    def test_long_prompt_on_the_command_line_is_refused_before_launch(self):
        job_dir = self.make_job(prompt=self.LONG, prompt_transport="argv")
        self.assertEqual(self.run_sync(job_dir).returncode, 0)
        status = self.status(job_dir)
        self.assertEqual(status["state"], "WORKER_FAILED")
        self.assertEqual(status["exit"]["reason"], "prompt_too_long")
        self.assertIn("prompt_transport 'file'", status["exit"]["detail"])
        self.assertFalse(os.path.exists(self.record_path), "worker was launched")

    def test_auto_transport_keeps_normal_prompts_on_the_command_line(self):
        prompt = self.LONG[:5000]
        job_dir = self.make_job(prompt=prompt)  # default transport: auto
        self.run_sync(job_dir)
        status, result = self.status(job_dir), self.result(job_dir)
        self.assertEqual(result["state"], "SUCCEEDED", result)
        self.assertEqual((result["prompt_transport"], result["prompt_chars"]), ("argv", len(prompt)))
        self.assertEqual((status["prompt_transport"], status["prompt_chars"]), ("argv", len(prompt)))
        self.assertEqual(status["prompt_transport_requested"], "auto")
        record = runner.read_json(self.record_path)
        self.assertEqual(record["prompt_arg_chars"], len(prompt))
        self.assertEqual(record["prompt_sha256"], hashlib.sha256(prompt.encode("utf-8")).hexdigest())

    def test_auto_transport_switches_to_file_above_the_safe_limit(self):
        job_dir = self.make_job(prompt=self.LONG)  # default transport: auto
        self.run_sync(job_dir)
        status, result = self.status(job_dir), self.result(job_dir)
        self.assertEqual(result["state"], "SUCCEEDED", result)
        self.assertEqual((result["prompt_transport"], result["prompt_chars"]), ("file", len(self.LONG)))
        self.assertEqual((status["prompt_transport"], status["prompt_chars"]), ("file", len(self.LONG)))
        record = runner.read_json(self.record_path)
        self.assertLess(record["prompt_arg_chars"], 1000)
        self.assertEqual(record["prompt_chars"], len(self.LONG))                 # nothing truncated
        self.assertEqual(record["prompt_sha256"], hashlib.sha256(self.LONG.encode("utf-8")).hexdigest())
        with open(os.path.join(job_dir, "prompt.txt"), encoding="utf-8", newline="") as f:
            self.assertEqual(f.read(), self.LONG)                                # prompt.txt untouched

    def test_auto_transport_measures_the_whole_command_line(self):
        # The same prompt fits or not depending on the rest of the command line.
        prompt = "x" * (runner.SAFE_COMMAND_LINE_CHARS - 2000)
        base = {"worker": "antigravity", "kind": "execute", "worker_path": PY, "worker_pre_args": [],
                "continue_session": False, "conversation_id": None, "use_sandbox": False, "prompt_transport": "auto"}
        self.assertEqual(runner.choose_prompt_transport(base, prompt, "p.txt"), "argv")
        padded = dict(base, worker_pre_args=["y" * 3000])
        self.assertEqual(runner.choose_prompt_transport(padded, prompt, "p.txt"), "file")
        quotes = '"' * 9000   # each quote is escaped on the command line: longer than len(prompt)
        self.assertLess(len(quotes) + 2000, runner.SAFE_COMMAND_LINE_CHARS)
        self.assertEqual(runner.choose_prompt_transport(base, quotes * 2, "p.txt"), "file")
        self.assertLess(runner.SAFE_COMMAND_LINE_CHARS, 32767 - 5000)

    def test_prompt_just_under_the_command_line_limit_arrives_intact(self):
        prompt = self.LONG[:28000]
        job_dir = self.make_job(prompt=prompt, prompt_transport="argv")
        self.run_sync(job_dir)
        self.assertEqual(self.result(job_dir)["state"], "SUCCEEDED", self.result(job_dir))
        record = runner.read_json(self.record_path)
        self.assertEqual(record["prompt_arg_chars"], len(prompt))
        self.assertEqual(record["prompt_sha256"], hashlib.sha256(prompt.encode("utf-8")).hexdigest())


class RequestValidationTests(RunnerTestCase):
    def assert_refused(self, job_dir, reason, text):
        self.assertEqual(self.run_sync(job_dir).returncode, 0)
        status = self.status(job_dir)
        self.assertEqual(status["state"], "WORKER_FAILED")
        self.assertEqual(status["exit"]["reason"], reason)
        self.assertIn(text, status["exit"]["detail"])
        self.assertEqual(self.result(job_dir)["state"], "WORKER_FAILED")
        self.assertFalse(os.path.exists(self.record_path), "worker was launched")

    def test_invalid_requests_never_launch_worker(self):
        cases = [
            (dict(continue_session=True), "conversation_id is missing"),
            (dict(working_dir=os.path.join(self.tmp, "missing")), "working_dir does not exist"),
            (dict(worker_path=os.path.join(self.tmp, "worker.exe")), "worker_path does not exist"),
            (dict(worker="unknown-cli"), "unknown worker"),
            (dict(worker=None), "missing field 'worker'"),
            (dict(timeout_seconds=0), "timeout_seconds"),
            (dict(timeout_seconds="30"), "timeout_seconds"),
            (dict(job_id=None), "job_id"),
            (dict(schema=2), "unsupported schema"),
            (dict(prompt_transport="stdin"), "prompt_transport"),
        ]
        for index, (override, text) in enumerate(cases):
            with self.subTest(override=override):
                self.assert_refused(self.make_job(name="job%d" % index, **override), "invalid_request", text)

    def test_empty_prompt_is_refused(self):
        self.assert_refused(self.make_job(prompt="  \n"), "invalid_request", "prompt.txt is empty")

    def test_default_timeout_is_900_seconds_without_an_upper_limit(self):
        job_dir = self.make_job(timeout_seconds=None)
        self.assertEqual(runner.load_request(job_dir)["timeout_seconds"], 900.0)
        job_dir = self.make_job(name="long", timeout_seconds=86400)
        self.assertEqual(runner.load_request(job_dir)["timeout_seconds"], 86400.0)

    def test_launch_failure_is_reported_with_the_windows_error(self):
        fake_exe = os.path.join(self.tmp, "broken.exe")
        with open(fake_exe, "wb") as f:
            f.write(b"not an executable")
        job_dir = self.make_job(worker_path=fake_exe, worker_pre_args=[])
        self.assertEqual(self.run_sync(job_dir).returncode, 0)
        status = self.status(job_dir)
        self.assertEqual(status["state"], "WORKER_FAILED")
        self.assertEqual(status["exit"]["reason"], "launch_failed")
        self.assertIn("CreateProcessW failed", status["exit"]["detail"])


class AtomicWriteTests(RunnerTestCase):
    def hammer(self, read, readers, writes=300):
        """Rewrites a 200 KB JSON file while reader threads load it in a tight loop."""
        path = os.path.join(self.tmp, "file.json")
        payload = {"filler": "x" * 200000}
        runner.write_json_atomic(path, dict(payload, seq=0))
        stop = threading.Event()
        problems, reads = [], [0]

        def reader():
            while not stop.is_set():
                try:
                    data = read(path)
                    if len(data["filler"]) != 200000:
                        problems.append("short payload")
                    reads[0] += 1
                except PermissionError:
                    if read is runner.read_json:
                        problems.append("sharing violation")
                except Exception as error:  # JSONDecodeError, FileNotFoundError, ...
                    problems.append(repr(error))

        threads = [threading.Thread(target=reader, daemon=True) for _ in range(readers)]
        for t in threads:
            t.start()
        try:
            for seq in range(1, writes + 1):
                runner.write_json_atomic(path, dict(payload, seq=seq))
        finally:
            stop.set()
            for t in threads:
                t.join(10)
        self.assertEqual(problems, [])
        self.assertGreater(reads[0], 50)
        self.assertEqual(runner.read_json(path)["seq"], writes)
        self.assertEqual([n for n in os.listdir(self.tmp) if n.endswith(".tmp")], [])

    def test_bridge_readers_never_block_the_writer_or_see_partial_json(self):
        self.hammer(runner.read_json, readers=4)

    def test_a_plain_open_reader_delays_the_writer_but_never_sees_partial_json(self):
        def plain_read(path):
            time.sleep(0.002)   # a reader that never lets go would starve the writer, not delay it
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        self.hammer(plain_read, readers=1, writes=100)

    def test_job_files_are_always_valid_json_during_a_run(self):
        job_dir = self.make_job({"duration": 3, "progressive": True}, heartbeat_interval_s=0.1)
        names = ("status.json", "heartbeat.json", "result.json")
        problems, reads = [], dict.fromkeys(names, 0)
        self.run_background(job_dir)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            for name in names:
                try:
                    runner.read_json(os.path.join(job_dir, name))
                    reads[name] += 1
                except FileNotFoundError:
                    pass
                except Exception as error:
                    problems.append((name, repr(error)))
            if reads["result.json"] > 20 and self.status(job_dir).get("state") in runner.TERMINAL_STATES:
                break
        self.assertEqual(problems, [])
        self.assertTrue(all(count > 20 for count in reads.values()), reads)
        self.assertGreater(runner.read_json(os.path.join(job_dir, "heartbeat.json"))["seq"], 10)
        self.assertEqual([n for n in os.listdir(job_dir) if n.endswith(".tmp")], [])
        with open(os.path.join(job_dir, "runner.log"), encoding="utf-8") as f:
            self.assertNotIn("not written", f.read())


if __name__ == "__main__":
    unittest.main(verbosity=2)
