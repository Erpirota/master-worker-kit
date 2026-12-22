"""
Comprehensive test suite for Telemetry & Measurement.
"""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import bridgecore  # noqa: E402
from bridgecore import BridgeError, RUNNING, SUCCEEDED  # noqa: E402
import jobstore  # noqa: E402
from jobstore import WORKER_FAILED  # noqa: E402
import runner  # noqa: E402
import telemetry  # noqa: E402

PY = sys.executable
FAKE_WORKER = os.path.join(ROOT, "tests", "fake_worker.py")


def wait_for(predicate, timeout=20.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class BaseTelemetryTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="telemetry_test_")
        self._env_patch = mock.patch.dict(os.environ, {"CODEX_HOME": os.path.join(self.tmp, "codex_home")})
        self._env_patch.start()
        self.config_path = os.path.join(self.tmp, "fake.json")
        self.sessions_file = os.path.join(self.tmp, "sessions.json")
        self.store_root = os.path.join(self.tmp, "store")
        self.work_dir = os.path.join(self.tmp, "work")
        os.makedirs(self.work_dir, exist_ok=True)
        self.configure_fake()
        self.bridge = self.new_bridge()
        self.addCleanup(self._cleanup)
        self.addCleanup(self._env_patch.stop)

    def configure_fake(self, **kwargs):
        config = {
            "duration": 0,
            "exit_code": 0,
            "worker_status": "SUCCESS",
            "output": "valid",
        }
        config.update(kwargs)
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(config, f)

    def new_bridge(self):
        b = bridgecore.Bridge(
            store_root=self.store_root,
            sessions_file=self.sessions_file,
            worker_path=PY,
            worker_pre_args=[FAKE_WORKER, "--fake-config", self.config_path],
            heartbeat_interval_s=0.5,
        )
        b.store.worker_exit_grace_s = 0.5
        return b

    def _cleanup(self):     # a runner that is still ending keeps its files open
        self.assertTrue(wait_for(self._rmtree, timeout=10), f"left behind: {self.tmp}")

    def _rmtree(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        return not os.path.exists(self.tmp)


class A1UsageTests(unittest.TestCase):
    """A1 usage: present / absent / partial / wrong types / num_turns; nulls, never 0."""

    def test_full_usage_and_num_turns(self):
        parsed = {
            "num_turns": 4,
            "usage": {
                "input_tokens": 100,
                "output_tokens": 50,
                "thinking_tokens": 20,
                "cache_read_tokens": 10,
                "total_tokens": 180,
                "extra_key": 999,
            },
        }
        t = telemetry.build_telemetry(parsed, 10, 20, 30, 40)
        self.assertEqual(t["schema"], 1)
        self.assertEqual(t["num_turns"], 4)
        self.assertEqual(t["prompt_chars"], 10)
        self.assertEqual(t["response_chars"], 20)
        self.assertEqual(t["stdout_bytes"], 30)
        self.assertEqual(t["stderr_bytes"], 40)
        self.assertEqual(
            t["usage"],
            {
                "input_tokens": 100,
                "output_tokens": 50,
                "thinking_tokens": 20,
                "cache_read_tokens": 10,
                "total_tokens": 180,
            },
        )
        self.assertNotIn("extra_key", t["usage"])

    def test_missing_and_none_parsed(self):
        for raw in (None, {}, {"other": 1}):
            t = telemetry.build_telemetry(raw)
            self.assertIsNone(t["num_turns"])
            for f in telemetry.USAGE_FIELDS:
                self.assertIsNone(t["usage"][f])
                self.assertNotEqual(t["usage"][f], 0)

    def test_partial_usage(self):
        parsed = {"usage": {"input_tokens": 10}}
        t = telemetry.build_telemetry(parsed)
        self.assertEqual(t["usage"]["input_tokens"], 10)
        self.assertIsNone(t["usage"]["output_tokens"])
        self.assertIsNone(t["usage"]["thinking_tokens"])
        self.assertIsNone(t["usage"]["cache_read_tokens"])
        self.assertIsNone(t["usage"]["total_tokens"])
        self.assertIsNone(t["num_turns"])

    def test_wrong_types_never_zero_and_no_bools(self):
        parsed = {
            "num_turns": "3",  # str -> None
            "usage": {
                "input_tokens": True,  # bool -> None
                "output_tokens": -5,  # negative -> None
                "thinking_tokens": 12.5,  # float -> None
                "cache_read_tokens": [10],  # list -> None
                "total_tokens": 0,  # 0 is valid int >= 0
            },
        }
        t = telemetry.build_telemetry(parsed)
        self.assertIsNone(t["num_turns"])
        self.assertIsNone(t["usage"]["input_tokens"])
        self.assertIsNone(t["usage"]["output_tokens"])
        self.assertIsNone(t["usage"]["thinking_tokens"])
        self.assertIsNone(t["usage"]["cache_read_tokens"])
        self.assertEqual(t["usage"]["total_tokens"], 0)

    def test_usage_not_a_dict(self):
        for bad_usage in ("str", 123, [1, 2, 3], True):
            t = telemetry.build_telemetry({"usage": bad_usage})
            for f in telemetry.USAGE_FIELDS:
                self.assertIsNone(t["usage"][f])


class A2EndToEndRunnerTests(BaseTelemetryTestCase):
    """A2 end to end with fake_worker through a real runner: result.json has telemetry."""

    def test_runner_produces_telemetry_and_retains_core_keys(self):
        expected_usage = {
            "input_tokens": 250,
            "output_tokens": 80,
            "thinking_tokens": 30,
            "cache_read_tokens": 15,
            "total_tokens": 375,
        }
        self.configure_fake(usage=expected_usage, num_turns=2)
        started = self.bridge.execute("antigravity", "Fai il lavoro", self.work_dir)
        view = self.bridge.wait(started["job_id"], wait_seconds=30)
        self.assertEqual(view["state"], SUCCEEDED)

        result = self.bridge.store.get_result(started["job_id"])
        self.assertIn("telemetry", result)
        telem = result["telemetry"]
        self.assertEqual(telem["schema"], 1)
        self.assertEqual(telem["num_turns"], 2)
        self.assertEqual(telem["usage"], expected_usage)

        core_keys = (
            "schema",
            "job_id",
            "worker",
            "state",
            "worker_status",
            "conversation_id",
            "conversation_resumed",
            "transport",
            "exit",
            "turn_duration_s",
            "session_lifetime_s",
            "response",
            "response_chars",
            "prompt_transport",
            "prompt_chars",
            "stdout_bytes",
            "stderr_bytes",
            "stderr_tail",
            "telemetry",
            "changes",
        )
        for key in core_keys:
            self.assertIn(key, result)


class A3FailureToleranceTests(BaseTelemetryTestCase):
    """A3 telemetry failure does not fail the job."""

    def test_build_telemetry_exception_leaves_telemetry_null_and_job_succeeded(self):
        with mock.patch("telemetry.build_telemetry", side_effect=RuntimeError("telemetry boom")):
            r = runner.Runner(self.bridge.store.job_dir(
                self.bridge.execute("antigravity", "Test prompt", self.work_dir)["job_id"]
            ))
            r.request = runner.load_request(r.job_dir)
            r.job_id = r.request["job_id"]
            r.prompt_info = {"prompt_transport": "auto", "prompt_chars": 11}
            r.log_files = []
            ret = r.finish(SUCCEEDED, "exited", exit_code=0, parsed={"response": "ok"})
            self.assertEqual(ret, runner.EXIT_OK)
            res = jobstore.read_json(r.paths["result"])
            self.assertIsNone(res["telemetry"])
            self.assertEqual(res["state"], SUCCEEDED)


class A4LedgerTests(BaseTelemetryTestCase):
    """A4 ledger: creation, locking, concurrency, corruption recovery, cleanup refusal."""

    def test_terminal_job_creates_ledger_entry(self):
        started = self.bridge.execute("antigravity", "Test ledger", self.work_dir)
        view = self.bridge.wait(started["job_id"], wait_seconds=30)
        self.assertEqual(view["state"], SUCCEEDED)

        ledger_path = os.path.join(self.store_root, "telemetry", "jobs.jsonl")
        self.assertTrue(os.path.isfile(ledger_path))
        entries = telemetry.read_ledger(ledger_path)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["job_id"], started["job_id"])
        self.assertEqual(entries[0]["worker"], "antigravity")
        self.assertEqual(tuple(entries[0].keys())[:5], ("schema", "recorded_at", "job_id", "kind", "worker"))
        self.assertEqual(set(entries[0].keys()), set(telemetry.LEDGER_KEYS))

        # Repeated poll does not duplicate entry
        self.bridge.poll(started["job_id"])
        self.bridge.sync_ledger()
        entries_after = telemetry.read_ledger(ledger_path)
        self.assertEqual(len(entries_after), 1)

    def test_several_consecutive_jobs(self):
        ids = []
        for i in range(3):
            s = self.bridge.execute("antigravity", f"Job {i}", self.work_dir)
            self.bridge.wait(s["job_id"], wait_seconds=30)
            ids.append(s["job_id"])

        ledger_path = os.path.join(self.store_root, "telemetry", "jobs.jsonl")
        entries = telemetry.read_ledger(ledger_path)
        self.assertEqual([e["job_id"] for e in entries], ids)

    def test_corrupt_ledger_tolerated(self):
        ledger_path = os.path.join(self.store_root, "telemetry", "jobs.jsonl")
        lock_path = os.path.join(self.store_root, "locks", ".ledger")
        os.makedirs(os.path.dirname(ledger_path), exist_ok=True)
        with open(ledger_path, "wb") as f:
            f.write(b'{"job_id": "corrupt1"}\nnot valid json\n{"job_id": "torn"')

        entry = {"schema": 1, "job_id": "valid1"}
        telemetry.append_ledger(ledger_path, lock_path, entry)

        entries = telemetry.read_ledger(ledger_path)
        job_ids = [e.get("job_id") for e in entries]
        self.assertIn("corrupt1", job_ids)
        self.assertIn("valid1", job_ids)

    def test_a_lone_surrogate_does_not_block_the_ledger(self):
        path, lock = os.path.join(self.tmp, "l", "jobs.jsonl"), os.path.join(self.tmp, "l", "lock")
        telemetry.append_ledger(path, lock, {"job_id": "a", "purpose": "x\ud800"})
        telemetry.append_ledger(path, lock, {"job_id": "b"})
        with open(path, encoding="utf-8") as f:
            rows = [json.loads(line) for line in f]
        self.assertEqual(rows, [{"job_id": "a", "purpose": "x\ud800"}, {"job_id": "b"}])

    def test_concurrent_appends_multithread_and_multiprocess(self):
        ledger_path = os.path.join(self.store_root, "telemetry", "jobs.jsonl")
        lock_path = os.path.join(self.store_root, "locks", ".ledger")

        def worker_append(idx):
            e = {"schema": 1, "job_id": f"thread_{idx}"}
            telemetry.append_ledger(ledger_path, lock_path, e, lock_timeout_s=10.0)

        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(worker_append, range(16)))

        script = (
            "import sys; sys.path.insert(0, %r); import telemetry\n"
            "for i in range(10):\n"
            "    telemetry.append_ledger(%r, %r, {'schema': 1, 'job_id': f'{sys.argv[1]}_{i}'}, lock_timeout_s=10.0)\n"
            % (ROOT, ledger_path, lock_path)
        )
        p1 = subprocess.Popen([PY, "-c", script, "proc1"])
        p2 = subprocess.Popen([PY, "-c", script, "proc2"])
        p1.wait(timeout=20)
        p2.wait(timeout=20)
        self.assertEqual(p1.returncode, 0)
        self.assertEqual(p2.returncode, 0)

        entries = telemetry.read_ledger(ledger_path)
        self.assertEqual(len(entries), 36)

    def test_unusable_ledger_refuses_cleanup(self):
        started = self.bridge.execute("antigravity", "Job cleanup test", self.work_dir)
        self.bridge.wait(started["job_id"], wait_seconds=30)

        ledger_path = os.path.join(self.store_root, "telemetry", "jobs.jsonl")
        if os.path.isfile(ledger_path):
            os.remove(ledger_path)
        os.makedirs(ledger_path, exist_ok=True)
        marker = os.path.join(self.bridge.store.job_dir(started["job_id"]), "ledger.applied")
        if os.path.exists(marker):
            os.remove(marker)

        status_path = os.path.join(self.bridge.store.job_dir(started["job_id"]), "status.json")
        st = jobstore.read_json(status_path)
        st["ended_at"] = "2020-01-01T00:00:00.000Z"
        jobstore.write_json_atomic(status_path, st)

        failed = self.bridge.sync_ledger()
        self.assertIn(started["job_id"], failed)

        view = self.bridge.poll(started["job_id"])
        self.assertEqual(view["state"], SUCCEEDED)

        with self.assertRaises(BridgeError) as ctx:
            self.bridge.cleanup(older_than_days=30, dry_run=False)
        self.assertIn("cleanup refused: the telemetry ledger entry", str(ctx.exception))


class A5MetadataTests(BaseTelemetryTestCase):
    """A5 metadata: validation, storage in request.json and ledger, refusal on invalid."""

    def test_valid_metadata_stored_in_request_and_ledger(self):
        started = self.bridge.execute(
            "antigravity",
            "Metadata test",
            self.work_dir,
            purpose="bugfix",
            milestone="v3.0-launch",
            round_number=1,
            task_class="testing",
            parent_job_id="0123456789abcdef0123456789abcdef",
        )
        view = self.bridge.wait(started["job_id"], wait_seconds=30)
        self.assertEqual(view["state"], SUCCEEDED)

        req = self.bridge.store.get_request(started["job_id"])
        meta = req["metadata"]
        self.assertEqual(meta["purpose"], "bugfix")
        self.assertEqual(meta["milestone"], "v3.0-launch")
        self.assertEqual(meta["round"], 1)
        self.assertEqual(meta["task_class"], "testing")
        self.assertEqual(meta["parent_job_id"], "0123456789abcdef0123456789abcdef")

        ledger_path = os.path.join(self.store_root, "telemetry", "jobs.jsonl")
        entries = telemetry.read_ledger(ledger_path)
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e["worker"], "antigravity")
        self.assertEqual(e["purpose"], "bugfix")
        self.assertEqual(e["milestone"], "v3.0-launch")
        self.assertEqual(e["round"], 1)
        self.assertEqual(e["task_class"], "testing")
        self.assertEqual(e["parent_job_id"], "0123456789abcdef0123456789abcdef")

    def test_null_metadata_when_omitted(self):
        started = self.bridge.execute("antigravity", "No metadata", self.work_dir)
        self.bridge.wait(started["job_id"], wait_seconds=30)
        req = self.bridge.store.get_request(started["job_id"])
        self.assertEqual(
            req["metadata"],
            {"purpose": None, "milestone": None, "round": None, "task_class": None, "parent_job_id": None},
        )

    def test_invalid_metadata_refused_no_job_created(self):
        invalid_cases = [
            {"round_number": -1},
            {"round_number": True},
            {"purpose": "a" * 65},
            {"purpose": "invalid\nline"},
            {"purpose": "invalid\x00null"},
            {"parent_job_id": "not-32-chars"},
            {"parent_job_id": "0123456789ABCDEF0123456789ABCDEF"},  # uppercase
        ]
        for kwargs in invalid_cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(BridgeError):
                    self.bridge.execute("antigravity", "Bad metadata", self.work_dir, **kwargs)
        self.assertEqual(self.bridge.store._job_ids(), [])


class A6PollFormatTests(BaseTelemetryTestCase):
    """A6 poll/format: telemetry line on SUCCEEDED, WORKER_FAILED, CRASHED, and not RUNNING."""

    def test_format_succeeded_job(self):
        self.configure_fake(
            usage={"input_tokens": 100, "output_tokens": 50, "thinking_tokens": 10, "cache_read_tokens": 5, "total_tokens": 165},
            num_turns=1,
        )
        started = self.bridge.execute("antigravity", "Format test", self.work_dir, purpose="feat", round_number=0)
        view = self.bridge.wait(started["job_id"], wait_seconds=30)
        formatted = bridgecore.format_job(view)
        self.assertIn("- **Telemetry**: turns 1 | tokens in 100, out 50, thinking 10, cache-read 5, total 165 |", formatted)
        self.assertIn("- **Job Metadata**: purpose=feat, round=0", formatted)

    def test_format_worker_failed_job(self):
        self.configure_fake(exit_code=1, stderr_bytes=100)
        started = self.bridge.execute("antigravity", "Failed job", self.work_dir)
        view = self.bridge.wait(started["job_id"], wait_seconds=30)
        self.assertEqual(view["state"], WORKER_FAILED)
        formatted = bridgecore.format_job(view)
        self.assertIn("- **Telemetry**:", formatted)

    def test_format_crashed_job(self):
        created = self.bridge.store.create_job(self.work_dir, "crash", PY, worker="antigravity")
        self.bridge.store.startup_grace_s = 0
        view = self.bridge.poll(created["job_id"])
        formatted = bridgecore.format_job(view)
        self.assertIn("- **Telemetry**: not recorded", formatted)

    def test_running_job_has_no_telemetry_line(self):
        self.configure_fake(duration=10)
        started = self.bridge.execute("antigravity", "Long job", self.work_dir)
        view = self.bridge.poll(started["job_id"])
        self.assertEqual(view["state"], RUNNING)
        formatted = bridgecore.format_job(view)
        self.assertNotIn("- **Telemetry**:", formatted)
        self.bridge.cancel(started["job_id"])


class A7CompatibilityTests(BaseTelemetryTestCase):
    """A7 compatibility: job directories without telemetry/metadata blocks."""

    def test_job_directory_without_telemetry_polls_and_formats_cleanly(self):
        created = self.bridge.store.create_job(self.work_dir, "legacy", PY, worker="antigravity")
        job_id = created["job_id"]
        job_dir = created["job_dir"]

        jobstore.write_json_atomic(
            os.path.join(job_dir, "result.json"),
            {
                "schema": 1,
                "job_id": job_id,
                "worker": "antigravity",
                "state": SUCCEEDED,
                "worker_status": "SUCCESS",
                "conversation_id": "c1",
                "prompt_chars": 6,
                "response_chars": 12,
                "stdout_bytes": 100,
                "stderr_bytes": 0,
            },
        )
        jobstore.write_json_atomic(
            os.path.join(job_dir, "status.json"),
            {
                "schema": 1,
                "job_id": job_id,
                "worker": "antigravity",
                "state": SUCCEEDED,
                "created_at": jobstore.now_iso(),
                "ended_at": jobstore.now_iso(),
                "conversation_id": "c1",
            },
        )

        view = self.bridge.poll(job_id)
        self.assertEqual(view["state"], SUCCEEDED)
        self.assertIsNone(view["telemetry"])
        self.assertIsNone(view["metadata"])

        formatted = bridgecore.format_job(view)
        self.assertIn("- **Telemetry**: not recorded", formatted)

        self.bridge.sync_ledger()
        ledger_path = os.path.join(self.store_root, "telemetry", "jobs.jsonl")
        entries = telemetry.read_ledger(ledger_path)
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e["worker"], "antigravity")
        self.assertIsNone(e["input_tokens"])
        self.assertIsNone(e["num_turns"])
        self.assertEqual(e["prompt_chars"], 6)
        self.assertEqual(e["response_chars"], 12)


class A8SecurityTests(BaseTelemetryTestCase):
    """A8 security: ledger never leaks prompts, responses, or full directory paths."""

    def test_ledger_excludes_sensitive_text_and_full_path(self):
        prompt = "SECRET-PROMPT-MARKER and token sk-proj-12345"
        self.configure_fake()
        started = self.bridge.execute("antigravity", prompt, self.work_dir)
        self.bridge.wait(started["job_id"], wait_seconds=30)

        ledger_path = os.path.join(self.store_root, "telemetry", "jobs.jsonl")
        with open(ledger_path, "rb") as f:
            raw_bytes = f.read()

        self.assertNotIn(b"SECRET-PROMPT-MARKER", raw_bytes)
        self.assertNotIn(b"sk-proj-12345", raw_bytes)
        self.assertNotIn(b"Task completed", raw_bytes)  # response text
        self.assertNotIn(self.work_dir.encode("utf-8"), raw_bytes)

        entries = telemetry.read_ledger(ledger_path)
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e["working_dir_name"], os.path.basename(self.work_dir))
        self.assertEqual(len(e["working_dir_hash"]), 16)
        self.assertEqual(set(e.keys()), set(telemetry.LEDGER_KEYS))


class MasterAcceptanceTests(BaseTelemetryTestCase):
    """Cross-checks and the edges of sync_ledger."""

    USAGE = {"input_tokens": 98826, "output_tokens": 4089, "thinking_tokens": 3018,
             "cache_read_tokens": 256500, "total_tokens": 102915}

    def ledger(self):
        return telemetry.read_ledger(os.path.join(self.store_root, "telemetry", "jobs.jsonl"))

    def test_worker_json_result_and_ledger_agree(self):
        self.configure_fake(usage=self.USAGE, num_turns=1)
        started = self.bridge.execute("antigravity", "Cross-check", self.work_dir)
        view = self.bridge.wait(started["job_id"], wait_seconds=30)
        job_dir = self.bridge.store.job_dir(started["job_id"])
        with open(os.path.join(job_dir, "stdout.log"), "r", encoding="utf-8") as f:
            raw_out = json.load(f)
        result = self.bridge.store.get_result(started["job_id"])
        entry = self.ledger()[0]
        self.assertEqual(result["telemetry"]["usage"], raw_out["usage"])
        self.assertEqual(result["telemetry"]["num_turns"], raw_out["num_turns"])
        for field in telemetry.USAGE_FIELDS:
            self.assertEqual(entry[field], raw_out["usage"][field])
        self.assertEqual(entry["num_turns"], raw_out["num_turns"])
        for field in ("prompt_chars", "response_chars", "stdout_bytes", "stderr_bytes"):
            self.assertEqual(result["telemetry"][field], result[field])
            self.assertEqual(entry[field], result[field])
        self.assertEqual(entry["worker"], "antigravity")
        self.assertEqual(entry["state"], view["state"])
        self.assertEqual(entry["worker_status"], "SUCCESS")
        self.assertIs(entry["continue_session"], False)
        self.assertRegex(entry["recorded_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")

    def test_cancelled_job_has_null_usage_not_zero(self):
        self.configure_fake(duration=30, usage=self.USAGE, num_turns=1)
        started = self.bridge.execute("antigravity", "To be cancelled", self.work_dir)
        self.assertTrue(wait_for(lambda: self.bridge.poll(started["job_id"])["phase"] == "running"))
        self.bridge.cancel(started["job_id"])
        view = self.bridge.wait(started["job_id"], wait_seconds=30)
        self.assertEqual(view["state"], jobstore.CANCELLED)
        self.assertEqual(view["telemetry"]["usage"], dict.fromkeys(telemetry.USAGE_FIELDS))
        self.assertIsNone(view["telemetry"]["num_turns"])
        self.assertIn("- **Telemetry**: turns n/a | tokens in n/a,", bridgecore.format_job(view))
        entry = self.ledger()[0]
        self.assertEqual(entry["state"], jobstore.CANCELLED)
        self.assertEqual(entry["exit_reason"], "cancel")
        self.assertIsNone(entry["input_tokens"])

    def test_unreadable_request_is_recorded_and_does_not_block_cleanup(self):
        started = self.bridge.execute("antigravity", "Damaged afterwards", self.work_dir)
        self.bridge.wait(started["job_id"], wait_seconds=30)
        job_dir = self.bridge.store.job_dir(started["job_id"])
        os.remove(os.path.join(job_dir, "ledger.applied"))
        os.remove(os.path.join(self.store_root, "telemetry", "jobs.jsonl"))
        with open(os.path.join(job_dir, "request.json"), "w", encoding="utf-8") as f:
            f.write("{ not json")
        self.assertEqual(self.bridge.sync_ledger(), [])
        entry = self.ledger()[0]
        self.assertEqual(entry["job_id"], started["job_id"])
        self.assertEqual(entry["state"], SUCCEEDED)
        self.assertIsNone(entry["kind"])
        self.assertEqual(entry["worker"], "antigravity")           # still known from status.json
        self.assertEqual(entry["working_dir_name"], "work")        # still known from status.json
        self.assertEqual(set(entry), set(telemetry.LEDGER_KEYS))
        self.bridge.cleanup(older_than_days=30, dry_run=False)     # not refused

    def test_refused_cleanup_deletes_nothing_and_recovers_later(self):
        started = self.bridge.execute("antigravity", "Kept", self.work_dir)
        self.bridge.wait(started["job_id"], wait_seconds=30)
        job_dir = self.bridge.store.job_dir(started["job_id"])
        ledger_path = os.path.join(self.store_root, "telemetry", "jobs.jsonl")
        os.remove(os.path.join(job_dir, "ledger.applied"))
        os.remove(ledger_path)
        os.makedirs(ledger_path)
        status_path = os.path.join(job_dir, "status.json")
        status = jobstore.read_json(status_path)
        status["ended_at"] = "2020-01-01T00:00:00.000Z"
        jobstore.write_json_atomic(status_path, status)
        with self.assertRaises(BridgeError):
            self.bridge.cleanup(older_than_days=1, dry_run=False)
        self.assertTrue(os.path.isdir(job_dir))
        self.assertEqual(bridgecore.format_cleanup(self.bridge.cleanup(older_than_days=1, dry_run=True)).count(
            started["job_id"]), 1)                                  # a dry run is never refused
        os.rmdir(ledger_path)
        self.assertEqual(self.bridge.sync_ledger(), [])             # retried once the ledger is usable
        self.assertEqual([e["job_id"] for e in self.ledger()], [started["job_id"]])
        self.bridge.cleanup(older_than_days=1, dry_run=False)
        self.assertFalse(os.path.isdir(job_dir))
        self.assertEqual(len(self.ledger()), 1)                     # the ledger outlives the job directory

    def test_sync_ledger_never_raises(self):
        started = self.bridge.execute("antigravity", "Scan failure", self.work_dir)
        self.bridge.wait(started["job_id"], wait_seconds=30)
        with mock.patch.object(self.bridge, "_job_dirs", side_effect=OSError("store gone")):
            self.assertEqual(self.bridge.sync_ledger(), ["(job store scan failed)"])
        with mock.patch("telemetry.ledger_entry", side_effect=RuntimeError("boom")):
            os.remove(os.path.join(self.bridge.store.job_dir(started["job_id"]), "ledger.applied"))
            self.assertEqual(self.bridge.sync_ledger(), [started["job_id"]])
            self.assertEqual(self.bridge.poll(started["job_id"])["state"], SUCCEEDED)

    def test_metadata_rejects_unknown_arguments_and_wrong_types(self):
        with self.assertRaises(TypeError):
            telemetry.normalize_metadata(round=1)
        for bad in ({"round_number": 1.0}, {"round_number": "1"}, {"purpose": 5}, {"parent_job_id": 5}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                telemetry.normalize_metadata(**bad)
        self.assertEqual(telemetry.normalize_metadata(purpose="  rework  ", round_number=0)["purpose"], "rework")
        self.assertEqual(telemetry.normalize_metadata(round_number=0)["round"], 0)


class SummaryTests(unittest.TestCase):
    def test_execute_jobs_are_summarized_per_worker_and_unknown_values_are_skipped(self):
        def row(worker, **extra):
            return dict({"kind": "execute", "worker": worker, "state": "SUCCEEDED", "worker_status": "SUCCESS"}, **extra)
        got = telemetry.summarize([
            row("codex", round=0, turn_duration_s=10.0, total_tokens=100),
            row("codex", round=1, turn_duration_s=20.0, total_tokens=None),
            row("codex", state="TIMED_OUT", worker_status=None, round=None),
            dict(row("codex"), kind="plan"), {"kind": "execute", "worker": None}])
        self.assertEqual(got, {"codex": {"jobs": 3, "success": 2, "with_round": 2, "rework": 1,
                                         "with_checks": 0, "checks_all_passed": 0,
                                         "avg_duration_s": 15.0, "avg_tokens": 100.0}})
        self.assertEqual(telemetry.summarize([]), {})


if __name__ == "__main__":
    unittest.main()
