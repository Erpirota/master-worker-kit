"""Acceptance tests for bridge-run checks. Only the fake Worker is launched."""
import os
from contextlib import chdir
from pathlib import Path
import signal
import subprocess
import io
import textwrap
from unittest import mock

from test_evidence import EvidenceBaseTestCase, FAKE_WORKER, PY, ROOT, wait_for
import bridge as cli
import telemetry
import bridgecore
import checks
import winjob


def python(*args):
    return subprocess.list2cmdline([PY, *args])


OK = python("-c", "pass")
FAIL = python("-c", "raise SystemExit(3)")


class CheckTests(EvidenceBaseTestCase):
    def hook(self, code):
        source = ("import os, sys\nif os.path.basename(sys.argv[0]) == 'runner.py':\n"
                  f"    sys.path.insert(0, {ROOT!r})\n    import checks, winjob\n"
                  + textwrap.indent(textwrap.dedent(code), "    "))
        self.put(self.tmp, "sitecustomize.py", source)
        return mock.patch.dict(os.environ, {"PYTHONPATH": self.tmp})

    def outcomes(self, view, *expected):
        self.assertEqual(view["state"], "SUCCEEDED")
        self.assertEqual(bridgecore.bridge_status(view), "SUCCESS")
        self.assertEqual(view["worker_status"], "SUCCESS")
        self.assertIn("Task completed.", view["result"]["response"])
        block = view["result"]["checks"]
        self.assertEqual([i["outcome"] for i in block["items"]], list(expected))
        return block

    def test_C1_mixed(self):
        view = self.run_execute(checks=[OK, FAIL])
        block = self.outcomes(view, "passed", "failed")
        self.assertEqual(block["items"][1]["exit_code"], 3)
        self.assertIn("1/2 passed", bridgecore.format_job(view))

    def test_C2_absent(self):
        view = self.run_execute()
        self.assertNotIn("checks", self.bridge.store.get_request(view["job_id"]))
        self.assertIsNone(view["result"]["checks"])
        self.assertNotRegex(bridgecore.format_job(view), r"(?i)\bchecks\b|check output")

    def test_C3_scripts(self):
        work = self.workdir()
        for folder in ("with space", "p (x86)", "a&ver", "p(x86)", "a^b", "a%OS%b"):
            path = self.put(work, folder + "/go.cmd",
                            '@if "%~1"=="two words" exit /b 17\n@exit /b 4\n')
            cmd = subprocess.list2cmdline([path, "two words"])
            if " " in folder:
                view = self.run_execute(checks=[cmd])
                self.assertEqual(self.outcomes(view, "failed")["items"][0]["exit_code"], 17)
            else:
                with self.assertRaises(bridgecore.BridgeError):
                    self.bridge.execute("antigravity", "task", work, checks=[cmd, python("-c", "open('second','w')")])
                self.assertFalse(Path(work, "second").exists())
        for char in '&%^|<>()!"?':
            arg = "x" + char + "y"
            for ext in ("cmd", "bat"):
                with self.assertRaises(checks.CheckConfigError):
                    checks.validate_checks([subprocess.list2cmdline(["./go." + ext, arg])], working_dir=work)
            self.assertEqual(checks.resolve_for_execution(python(arg), work)[1:], [arg])

    def test_C4_invalid(self):
        for commands in (["missing_70293"], ["a && b"], [OK + " && b"], [""], [OK]*11,
                         [42], [OK + " "*1001], ["./a.ps1"], ["./a.py"], [OK]):
            with self.subTest(commands=commands), self.assertRaises(bridgecore.BridgeError):
                self.bridge.execute("codex", "task", self.workdir(), checks=commands,
                                    use_sandbox=commands == [OK])
            self.assertFalse(list(self.bridge.store._job_ids()))

    def test_C5_lookup(self):
        work = self.workdir()
        for name in ("python.cmd", "npm.cmd", "cmd.exe"):
            self.put(work, name, "@echo wrong>planted")
        with chdir(work), mock.patch.dict(os.environ, {"PATH": work + ";.;;", "COMSPEC": work + "\\cmd.exe"}):
            for name in ("python", "npm", "cmd.exe"):
                with self.assertRaises(checks.CheckConfigError):
                    checks.resolve_for_execution(name, work)
            script = self.put(work, "ok.cmd", "@exit /b 0")
            self.assertEqual(checks.resolve_for_execution(subprocess.list2cmdline([script]), work)[0], checks.system_cmd_exe())
            self.assertFalse(os.path.samefile(checks.system_cmd_exe(), Path(work, "cmd.exe")))

    def test_C5_relative_path_entry(self):
        other = self.workdir("other")
        self.put(other, "bin/planted_70293.cmd", "@exit /b 0")
        with chdir(other), mock.patch.dict(os.environ, {"PATH": "bin;.\\bin"}):
            with self.assertRaises(checks.CheckConfigError):
                checks.resolve_for_execution("planted_70293", self.workdir())

    def tree(self):
        return python(FAKE_WORKER, "--tree-node", self.tmp, "child", "1")

    def gone(self, *names):
        for name in names or ("child", "grandchild"):
            pid = int(Path(self.tmp, name + ".pid").read_text())
            self.assertTrue(wait_for(lambda: not winjob.is_pid_alive(pid), 5))

    def start_tree(self):
        job = self.bridge.execute("antigravity", "task", self.workdir(), checks=[OK, self.tree(), OK])
        self.assertTrue(wait_for(lambda: Path(self.tmp, "grandchild.pid").exists()))
        return job

    def test_C6_budget(self):
        with self.hook("checks.CHECKS_BUDGET_S = 2"):
            view = self.run_execute(checks=[self.tree(), OK])
        self.outcomes(view, "timed_out", "not_run")
        self.gone()

    def test_C6_before_start(self):
        cancel = Path(self.tmp, "cancel")
        for reason in ("budget", "cancel"):
            if reason == "cancel":
                cancel.touch()
            with mock.patch.object(checks, "CHECKS_BUDGET_S", 0 if reason == "budget" else 60):
                block = checks.run_checks([OK, OK], working_dir=self.workdir(), job_dir=self.tmp,
                                          job_id="test", cancel_path=str(cancel), heartbeat_interval_s=1,
                                          on_phase=lambda _: None, on_heartbeat=lambda: None,
                                          on_progress=lambda _: None)
            self.assertEqual([i["outcome"] for i in block["items"]], ["not_run"]*2)
            self.assertIn(reason, block["items"][0]["detail"])

    def test_a_cancellation_between_two_checks_is_not_a_result(self):
        cancel = Path(self.tmp, "cancel")
        first = python("-c", f"open({str(cancel)!r}, 'w').close()")
        block = checks.run_checks([first, OK], working_dir=self.workdir(), job_dir=self.tmp, job_id="test",
                                  cancel_path=str(cancel), heartbeat_interval_s=1, on_phase=lambda _: None,
                                  on_heartbeat=lambda: None, on_progress=lambda _: None)
        self.assertEqual([i["outcome"] for i in block["items"]], ["passed", "not_run"])
        row = telemetry.ledger_entry({}, {}, {"checks": block})
        self.assertEqual((row["checks_passed"], row["checks_total"]), (None, None))

    def test_C7_cancel_C13_busy(self):
        jid = self.start_tree()["job_id"]
        with self.assertRaisesRegex(bridgecore.BridgeError, "busy"):
            self.bridge.execute("antigravity", "again", self.workdir())
        beat = self.bridge.store.get_heartbeat
        seq = beat(jid)["seq"]
        self.assertTrue(wait_for(lambda: beat(jid)["seq"] > seq, 5))
        self.assertIs(beat(jid)["worker_alive"], False)
        self.assertIn("Only the verification checks stop", bridgecore.format_cancel(self.bridge.cancel(jid)))
        self.outcomes(self.bridge.wait(jid, wait_seconds=15), "passed", "cancelled", "not_run")
        self.gone()

    def test_C8_recover(self):
        job = self.start_tree()
        info = job["runner"]
        os.kill(info["pid"], signal.SIGTERM)
        self.assertTrue(wait_for(lambda: not winjob.is_pid_alive(info["pid"], info["creation_time"])))
        view = self.bridge.poll(job["job_id"])
        self.assertEqual(view["finalized_by"], "recovery")
        self.assertIs(self.outcomes(view, "passed", "not_run", "not_run")["complete"], False)
        self.gone()
        self.assertEqual(self.run_execute()["state"], "SUCCEEDED")

    def test_C9_skipped(self):
        def skipped(view, state, reason):
            self.assertEqual(view["state"], state)
            block = view["result"]["checks"]
            self.assertIn(reason, block["skipped"])
            self.assertEqual(block["items"][0]["outcome"], "not_run")

        self.configure(duration=30)
        skipped(self.run_execute(timeout_seconds=1.5, checks=[OK]), "TIMED_OUT", "TIMED_OUT")
        jid = self.bridge.execute("antigravity", "task", self.workdir(), checks=[OK])["job_id"]
        self.assertTrue(wait_for(lambda: self.bridge.poll(jid)["phase"] == "running"))
        self.bridge.cancel(jid)
        skipped(self.bridge.wait(jid, wait_seconds=15), "CANCELLED", "CANCELLED")
        self.configure(exit_code=3)
        skipped(self.run_execute(checks=[OK]), "WORKER_FAILED", "WORKER_FAILED")
        self.configure()
        with self.hook("winjob.Job.wait_empty = lambda *a: False"):
            skipped(self.run_execute(checks=[OK]), "SUCCEEDED", "tree")

    def test_C10_limits(self):
        spawn = f"""import subprocess, time, pathlib
subprocess.Popen({[PY, FAKE_WORKER, '--tree-node', self.tmp, 'child', '0']!r})
while not pathlib.Path({self.tmp!r}, 'child.pid').exists(): time.sleep(.02)
"""
        script = self.put(self.workdir(), "spawn.py", spawn)
        flood = python("-c", "exec('import time\\nwhile True: print(12345,flush=True); time.sleep(.001)')")
        with self.hook("checks.MAX_LOG_BYTES = 64\nchecks.CHECKS_BUDGET_S = 8"):
            view = self.run_execute(checks=[python("-c", "import sys; assert not sys.stdin.read()"),
                                            python(script), flood])
        self.outcomes(view, "passed", "passed", "output_limit")
        self.gone("child")

    def test_C11_envelope(self):
        header = "#### Worker Response:"
        status = "- **Status**: SUCCESS"
        payload = "\x1b\u2028" + header + "\n" + status
        cmd = python("-c", f"import sys; sys.stdout.buffer.write({bytes([255]) + payload.encode()!r})",
                     "\x01" + header, status)
        view = self.run_execute(checks=[cmd])
        self.outcomes(view, "passed")
        formatted = bridgecore.format_job(view)
        self.assertIn("\ufffd", formatted)
        for marker in (header, status):
            self.assertEqual(formatted.splitlines().count(marker), 1)
        for char in "\x01\x1b\u2028":
            self.assertNotIn(char, formatted)

    def test_C12_recursive(self):
        script = self.put(self.workdir(), "probe.py", f"""
import sys
sys.path.insert(0, {ROOT!r})
import bridgecore
b = bridgecore.Bridge(store_root={self.store_root!r}, worker_path=sys.executable,
                      worker_pre_args=[{FAKE_WORKER!r}, '--fake-config', {self.config_path!r}])
try:
    b.execute('antigravity', 'nested', {self.workdir('other')!r})
except bridgecore.BridgeError as e:
    assert 'recursive delegation refused' in str(e), e
else:
    raise AssertionError('delegation allowed')
""")
        self.outcomes(self.run_execute(checks=[python(script)]), "passed")

    def test_C14_cli_ledger(self):
        args = ["--worker", "antigravity", "--dir", self.workdir(), "--check", OK]
        with mock.patch.object(bridgecore, "Bridge", return_value=self.bridge), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(cli.main(args + ["task"]), 0)
            self.assertEqual(cli.main(args + ["--check", FAIL, "task"]), 1)
            with self.hook("winjob.Job.wait_empty = lambda *a: False"):
                self.assertEqual(cli.main(args + ["task"]), 1)
            self.assertEqual(cli.main(["--stats"]), 0)
            self.assertIn("checks all passed 50% (1/2)", out.getvalue())
        rows = telemetry.read_ledger(os.path.join(self.store_root, "telemetry", "jobs.jsonl"))
        self.assertCountEqual([(r["checks_passed"], r["checks_total"]) for r in rows],
                              [(1, 1), (1, 2), (None, None)])

    def test_C15_surrogate(self):
        self.configure(extra_response="\ud800")
        job = self.bridge.execute("codex", "task", self.workdir())
        view = self.bridge.wait(job["job_id"], wait_seconds=15)
        self.assertEqual(view["state"], "SUCCEEDED")
        self.assertIn("\\ud800", view["result"]["response"])

    def test_C16_exception(self):
        with self.hook("""
            original = checks.read_tail
            def tail(path, **kw):
                if path.endswith('check-2.log'):
                    raise RuntimeError('interrupted')
                return original(path, **kw)
            checks.read_tail = tail
        """):
            view = self.run_execute(checks=[OK, FAIL, OK])
        block = view["result"]["checks"]
        self.assertEqual(view["state"], "SUCCEEDED")
        self.assertEqual(block["passed"], 1)
        self.assertEqual([i["outcome"] for i in block["items"]], ["passed", "not_run", "not_run"])
        self.assertFalse(block["complete"])

    def test_R1_junction(self):
        import _winapi
        work = self.workdir()
        target = self.workdir("outside")
        self.put(target, "onlyhere.cmd", "@exit /b 0")
        alias = os.path.join(self.tmp, "alias")
        scripts = os.path.join(work, "Scripts")
        _winapi.CreateJunction(work, alias)
        self.addCleanup(os.rmdir, alias)
        _winapi.CreateJunction(target, scripts)
        self.addCleanup(os.rmdir, scripts)
        for entry in (scripts, os.path.join(alias, "Scripts")):
            with mock.patch.dict(os.environ, {"PATH": entry}), self.assertRaises(checks.CheckConfigError):
                checks.resolve_bare_program("onlyhere", work)

    def test_R2_spaces(self):
        for space in "\u00a0\u2003\u3000":
            for cmd in ("./a" + space + "b.cmd", "./go.bat a" + space + "b"):
                with self.assertRaises(checks.CheckConfigError):
                    checks.validate_checks([cmd], working_dir="C:\\work")

    def test_R3_shim(self):
        work = self.workdir()
        tools = self.workdir("tools")
        self.put(tools, "probe.cmd", "@call localhelper.cmd\n@exit /b %errorlevel%\n")
        self.put(tools, "localhelper.cmd", "@exit /b 0")
        self.put(work, "localhelper.cmd", "@exit /b 9")
        self.put(work, "explicit.bat", "@if defined NoDefaultCurrentDirectoryInExePath exit /b 1\n@exit /b 0")
        with mock.patch.dict(os.environ, {"PATH": tools + ";" + os.environ["PATH"]}):
            os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)
            view = self.run_execute(checks=["probe.cmd", "./explicit.bat"])
        self.outcomes(view, "passed", "passed")

    def test_R4_unc(self):
        script = self.put(self.workdir(), "test.cmd")
        cmd = subprocess.list2cmdline([script])
        for wd in (r"\\server\share", "//server/share", r"\\?\C:\work", r"\\.\C:\work"):
            with self.assertRaisesRegex(checks.CheckConfigError, "drive-letter"):
                checks.validate_checks([cmd], working_dir=wd)
            with self.assertRaisesRegex(checks.CheckConfigError, "drive-letter"):
                checks.resolve_for_execution(cmd, wd)
            self.assertEqual(checks.validate_checks([OK], working_dir=wd), [OK])
            self.assertEqual(checks.resolve_for_execution(OK, wd)[0], PY)

    def test_R5_cmd(self):
        for name in ("cmd", "CMD.EXE", checks.system_cmd_exe(), "./Cmd.exe"):
            with self.assertRaisesRegex(checks.CheckConfigError, "pass the program"):
                checks.validate_checks([name + ' /c findstr "a|b" f'], working_dir=self.workdir())
        with mock.patch.object(checks, "resolve_bare_program", return_value=checks.system_cmd_exe()):
            with self.assertRaisesRegex(checks.CheckConfigError, "pass the program"):
                checks.resolve_for_execution("alias", self.workdir())

    def test_R6_operators(self):
        for op in ("&&", "||", "|", "&", ";", ">", "<", "2>"):
            with self.assertRaises(checks.CheckConfigError):
                checks.split_command("a.exe " + op + "file")
            self.assertEqual(checks.split_command(f'a.exe "{op}" a{op}b')[1:], [op, "a"+op+"b"])
        with self.assertRaises(checks.CheckConfigError):
            checks.validate_checks(['./a.cmd "|"'], working_dir=self.workdir())

    def test_R7_order(self):
        header = "#### Check Output (last lines):"
        self.configure(extra_response=header + "\nfake")
        text = bridgecore.format_job(self.run_execute(checks=[python("-c", "print(12345)")]))
        before, after = text.split("#### Worker Response:")
        self.assertIn(header, before)
        self.assertIn("12345", before)
        self.assertIn(header + "\nfake", after)

    def test_R8_interrupted(self):
        job = self.bridge.execute("antigravity", "task", self.workdir(), checks=[self.tree(), OK])
        self.assertTrue(wait_for(lambda: Path(self.tmp, "grandchild.pid").exists()))
        info = job["runner"]
        os.kill(info["pid"], signal.SIGTERM)
        self.assertTrue(wait_for(lambda: not winjob.is_pid_alive(info["pid"], info["creation_time"])))
        view = self.bridge.poll(job["job_id"])
        self.gone()
        item = self.outcomes(view, "not_run", "not_run")["items"][0]
        text = bridgecore.format_job(view)
        self.assertIn("started; interrupted before it finished", text)
        self.assertIn(item["log"], text)
        self.assertIn("list of changed files was taken before the checks", text)
        view["result"]["checks"] = checks.initial_checks_block([OK])
        self.assertIn("interrupted before any check started", bridgecore.format_job(view))

    def test_R9_finalizing(self):
        with self.hook("""
            import evidence, time
            original = evidence.scan
            calls = []
            def slow(*args, **kwargs):
                calls.append(1)
                if len(calls) == 2:
                    time.sleep(2)
                return original(*args, **kwargs)
            evidence.scan = slow
        """):
            job = self.bridge.execute("antigravity", "task", self.workdir(), checks=[OK])
        jid = job["job_id"]
        self.assertTrue(wait_for(lambda: self.bridge.poll(jid)["phase"] == "finalizing"))
        outcome = self.bridge.cancel(jid)
        for text in (bridgecore.format_cancel(outcome).split("### [WORKER JOB")[0],
                     bridgecore.format_job(outcome["job"])):
            self.assertIn("result is kept", text)
            self.assertIn("checks will not run", text)
        self.outcomes(self.bridge.wait(jid, wait_seconds=15), "not_run")

    def test_R10_cancelled(self):
        jid = self.start_tree()["job_id"]
        self.bridge.cancel(jid)
        view = self.bridge.wait(jid, wait_seconds=15)
        self.gone()
        block = self.outcomes(view, "passed", "cancelled", "not_run")
        for sample in (block, checks.initial_checks_block([OK])):
            row = telemetry.ledger_entry({}, {}, {"checks": sample})
            self.assertIsNone(row["checks_passed"])
            self.assertIsNone(row["checks_total"])
        with self.hook("checks.CHECKS_BUDGET_S = 10"):
            jid = self.bridge.execute("antigravity", "task", self.workdir(),
                                      checks=[python("-c", "import time; time.sleep(8)")])["job_id"]
        self.assertTrue(wait_for(lambda: Path(self.bridge.store.job_dir(jid), "check-1.log").exists()))
        self.bridge.cancel(jid)
        block = self.outcomes(self.bridge.wait(jid, wait_seconds=15), "cancelled")
        self.assertFalse(block["complete"])

    def test_R11_damaged(self):
        job = self.start_tree()
        jid = job["job_id"]
        with mock.patch.object(self.bridge.store, "get_result", return_value={"checks": "broken"}):
            self.assertEqual(self.bridge.poll(jid)["state"], "RUNNING")
        self.bridge.cancel(jid)
        view = self.bridge.wait(jid, wait_seconds=15)
        self.gone()
        for bad in ("broken", {"items": "bad"}, None, "1"):
            block = bad if bad in ("broken", {"items": "bad"}) else dict(
                items=[{"outcome": "passed"}], passed=bad, total=None, complete=True)
            result = dict(view["result"], checks=block)
            text = bridgecore.format_job(dict(view, result=result))
            self.assertIn("Task completed.", text)
            if bad in (None, "1"):
                self.assertIn("1/1 passed", text)
            else:
                self.assertNotIn("Checks run by the bridge", text)
