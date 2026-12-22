"""Tests for multi-worker adapters (workers.py) and acceptance criteria A2-A5 & D1-D12."""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import bridgecore  # noqa: E402
from bridgecore import BridgeError, RUNNING, SUCCEEDED  # noqa: E402
from jobstore import WORKER_FAILED  # noqa: E402
import runner  # noqa: E402
import telemetry  # noqa: E402
import workers  # noqa: E402

PY = sys.executable
FAKE_WORKER = os.path.join(ROOT, "tests", "fake_worker.py")
FIXTURES = os.path.join(ROOT, "tests", "fixtures")


def wait_for(predicate, timeout=20.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def home_expander(home):
    """Stand-in for os.path.expanduser: only a leading ~ is the home (short names like RUNNER~1 are not)."""
    return lambda p: home + p[1:] if p.startswith("~") else p


def touch(path: str, content: bytes = b"MZ") -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)
    return path


class WorkersUnitTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="workers_unit_")
        self.codex_home = os.path.join(self.tmp, "codex_home")
        os.makedirs(self.codex_home, exist_ok=True)
        self._env_patch = mock.patch.dict(os.environ, {"CODEX_HOME": self.codex_home})
        self._env_patch.start()
        self.addCleanup(self._cleanup)
        self.addCleanup(self._env_patch.stop)

    def _cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class CommandConstructionTests(WorkersUnitTestCase):
    """A2: exact argv for execute, plan, resume, sandbox and file transport across all 3 Workers."""

    def _req(self, worker, kind="execute", continue_session=False, conversation_id=None,
             use_sandbox=False, pre_args=None, exe="C:\\bin\\cli.exe"):
        return {
            "worker": worker,
            "kind": kind,
            "worker_path": exe,
            "worker_pre_args": list(pre_args or []),
            "continue_session": continue_session,
            "conversation_id": conversation_id,
            "use_sandbox": use_sandbox,
            "prompt_transport": "auto",
        }

    def test_antigravity_exact_argv(self):
        w = workers.get_worker("antigravity")
        exe = "C:\\tools\\agy.exe"
        # execute
        self.assertEqual(
            w.build_command(self._req("antigravity", exe=exe, pre_args=["--pre"]), "HELLO", "argv", "C:\\job"),
            [exe, "--pre", "-p", "HELLO", "--output-format", "json", "--dangerously-skip-permissions"],
        )
        # plan
        self.assertEqual(
            w.build_command(self._req("antigravity", kind="plan", exe=exe), "PLAN", "argv", "C:\\job"),
            [exe, "-p", "PLAN", "--output-format", "json", "--dangerously-skip-permissions",
             "--disable-slash-commands"],
        )
        # resume + file transport
        self.assertEqual(
            w.build_command(
                self._req("antigravity", continue_session=True, conversation_id="cid-1", exe=exe),
                "[BRIDGE] file", "file", "C:\\job",
            ),
            [exe, "-p", "[BRIDGE] file", "--output-format", "json", "--dangerously-skip-permissions",
             "--conversation", "cid-1"],
        )

    def test_claude_exact_argv_and_sandbox_refusal(self):
        w = workers.get_worker("claude")
        exe = "C:\\tools\\claude.exe"
        # execute
        self.assertEqual(
            w.build_command(self._req("claude", exe=exe, pre_args=["--pre"]), "HELLO", "argv", "C:\\job"),
            [exe, "--pre", "-p", "HELLO", "--output-format", "json", "--strict-mcp-config",
             "--dangerously-skip-permissions"],
        )
        # plan (no --dangerously-skip-permissions; --tools Read,Glob,Grep --disable-slash-commands)
        self.assertEqual(
            w.build_command(self._req("claude", kind="plan", exe=exe), "PLAN", "argv", "C:\\job"),
            [exe, "-p", "PLAN", "--output-format", "json", "--strict-mcp-config",
             "--tools", "Read,Glob,Grep", "--disable-slash-commands"],
        )
        # resume + file transport (--add-dir <job_dir>)
        self.assertEqual(
            w.build_command(
                self._req("claude", kind="plan", continue_session=True, conversation_id="ses-9", exe=exe),
                "[BRIDGE] prompt", "file", "C:\\store\\jobs\\j1",
            ),
            [exe, "-p", "[BRIDGE] prompt", "--output-format", "json", "--strict-mcp-config",
             "--resume", "ses-9", "--tools", "Read,Glob,Grep", "--disable-slash-commands",
             "--add-dir", "C:\\store\\jobs\\j1"],
        )
        # sandbox refused for claude
        with self.assertRaisesRegex(BridgeError, "use_sandbox"):
            w.validate_options("execute", True)

    def test_codex_exact_argv_and_mcp_server_disabling(self):
        w = workers.get_worker("codex")
        exe = "C:\\tools\\codex.exe"
        # No config.toml yet -> no -c mcp_servers flags
        self.assertEqual(
            w.build_command(self._req("codex", exe=exe, pre_args=["--pre"]), "DO WORK", "argv", "C:\\job"),
            [exe, "--pre", "exec", "--json", "--skip-git-repo-check",
             "--dangerously-bypass-approvals-and-sandbox", "DO WORK"],
        )
        # execute with sandbox + resume: -s and -c BEFORE resume, prompt last
        self.assertEqual(
            w.build_command(
                self._req("codex", continue_session=True, conversation_id="thr-7", use_sandbox=True, exe=exe),
                "DO WORK", "argv", "C:\\job",
            ),
            [exe, "exec", "--json", "--skip-git-repo-check",
             "-s", "workspace-write", "-c", 'approval_policy="never"',
             "resume", "thr-7", "DO WORK"],
        )
        # plan + config.toml with bare and non-bare MCP server keys + resume
        config_toml = (
            '[mcp_servers.master-worker]\ncommand = "python"\n'
            '[mcp_servers."my.server name"]\ncommand = "node"\n'
            '[mcp_servers."quote\\"back\\\\key"]\ncommand = "x"\n'
        )
        with open(os.path.join(self.codex_home, "config.toml"), "w", encoding="utf-8") as f:
            f.write(config_toml)

        cmd = w.build_command(
            self._req("codex", kind="plan", continue_session=True, conversation_id="thr-plan", exe=exe),
            "[BRIDGE] file prompt", "file", "C:\\job",
        )
        self.assertEqual(
            cmd,
            [
                exe, "exec", "--json", "--skip-git-repo-check",
                "-s", "read-only", "-c", 'approval_policy="never"',
                "-c", "mcp_servers.master-worker.enabled=false",
                "-c", 'mcp_servers."my.server name".enabled=false',
                "-c", 'mcp_servers."quote\\"back\\\\key".enabled=false',
                "resume", "thr-plan", "[BRIDGE] file prompt",
            ],
        )
        # Invalid TOML in config.toml -> silently treated as no servers
        with open(os.path.join(self.codex_home, "config.toml"), "w", encoding="utf-8") as f:
            f.write("[[[ broken toml")
        self.assertEqual(
            w.build_command(self._req("codex", exe=exe), "DO WORK", "argv", "C:\\job"),
            [exe, "exec", "--json", "--skip-git-repo-check",
             "--dangerously-bypass-approvals-and-sandbox", "DO WORK"],
        )

    def test_user_home_codex_config_is_never_read_when_codex_home_is_set(self):
        """Proves tests with CODEX_HOME set never touch the real user's ~/.codex/config.toml."""
        fake_user_home = os.path.join(self.tmp, "fake_user_home")
        user_codex_cfg = os.path.join(fake_user_home, ".codex", "config.toml")
        os.makedirs(os.path.dirname(user_codex_cfg), exist_ok=True)
        with open(user_codex_cfg, "w", encoding="utf-8") as f:
            f.write('[mcp_servers.leaked_from_user_home]\ncommand = "bad"\n')

        real_open = open
        opened_paths = []

        def tracking_open(file, *args, **kwargs):
            opened_paths.append(os.path.normcase(os.path.abspath(str(file))))
            return real_open(file, *args, **kwargs)

        w = workers.get_worker("codex")
        with mock.patch("os.path.expanduser", side_effect=home_expander(fake_user_home)), \
                mock.patch("builtins.open", side_effect=tracking_open):
            cmd = w.build_command(self._req("codex"), "PROMPT", "argv", "C:\\job")

        self.assertNotIn("mcp_servers.leaked_from_user_home.enabled=false", cmd)
        self.assertNotIn(os.path.normcase(os.path.abspath(user_codex_cfg)), opened_paths)

        # And when CODEX_HOME is unset, ~/.codex/config.toml (in the fake home) IS used
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CODEX_HOME", None)
            with mock.patch("os.path.expanduser", side_effect=home_expander(fake_user_home)):
                cmd_default = w.build_command(self._req("codex"), "PROMPT", "argv", "C:\\job")
        self.assertIn("mcp_servers.leaked_from_user_home.enabled=false", cmd_default)

    def test_transport_choice_measures_full_codex_command_line(self):
        with open(os.path.join(self.codex_home, "config.toml"), "w", encoding="utf-8") as f:
            for idx in range(80):
                f.write(f'[mcp_servers.server_{idx:03d}_with_long_identifier]\ncommand = "x"\n')
        req = self._req("codex")
        prompt = "p" * (runner.SAFE_COMMAND_LINE_CHARS - 2500)
        # Without the 80 MCP disable flags it would fit; with them it switches to "file"
        self.assertEqual(runner.choose_prompt_transport(req, prompt, "C:\\job\\prompt.txt", "C:\\job"), "file")


class OutputParsingAndStateResolutionTests(WorkersUnitTestCase):
    """A2 + Master Correction: fixture parsing, error outputs, denials, and per-worker error-status rules."""

    def test_parse_claude_fixture(self):
        with open(os.path.join(FIXTURES, "claude_result.json"), "r", encoding="utf-8") as f:
            raw = f.read()
        parsed = workers.get_worker("claude").parse_output(raw)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["conversation_id"], "11111111-2222-4333-8444-555555555555")
        self.assertEqual(parsed["status"], "SUCCESS")
        self.assertEqual(parsed["response"], "MANGO")
        self.assertIsNone(parsed["error"])
        self.assertEqual(parsed["denied_actions"], [])
        self.assertAlmostEqual(parsed["duration_seconds"], 1.833)
        self.assertEqual(parsed["num_turns"], 2)
        self.assertEqual(
            parsed["usage"],
            {
                "input_tokens": 4 + 5322 + 11807,
                "output_tokens": 99,
                "thinking_tokens": 0,
                "cache_read_tokens": 11807,
                "total_tokens": (4 + 5322 + 11807) + 99,
            },
        )

    def test_parse_codex_fixture(self):
        with open(os.path.join(FIXTURES, "codex_events.jsonl"), "r", encoding="utf-8") as f:
            raw = f.read()
        parsed = workers.get_worker("codex").parse_output(raw)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["conversation_id"], "01a00000-0000-7000-8000-000000000001")
        self.assertEqual(parsed["status"], "SUCCESS")
        self.assertEqual(parsed["response"], "MANGO")  # final_answer preferred over commentary
        self.assertIsNone(parsed["error"])
        self.assertIsNone(parsed["denied_actions"])
        self.assertIsNone(parsed["duration_seconds"])
        self.assertIsNone(parsed["num_turns"])
        self.assertEqual(
            parsed["usage"],
            {
                "input_tokens": 112393,
                "output_tokens": 380,
                "thinking_tokens": 0,
                "cache_read_tokens": 102174,
                "total_tokens": 112393 + 380,
            },
        )

    def test_claude_error_and_denial_behaviours(self):
        claude = workers.get_worker("claude")
        valid_block = "Done.\n\nWORKER RESULT\nStatus: SUCCESS\nSummary:\n- ok\nNeeds Master Decision: NO\n"

        # is_error=True ALWAYS fails for claude, even when a WORKER RESULT block is present
        err_payload = json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "session_id": "s1",
            "result": valid_block,
            "permission_denials": [],
        })
        parsed_err = claude.parse_output(err_payload)
        self.assertNotEqual(parsed_err["status"], "SUCCESS")
        self.assertTrue(parsed_err["error"])
        self.assertEqual(runner.resolve_state(claude, 0, parsed_err)[0], WORKER_FAILED)

        # subtype != "success" ALWAYS fails for claude, even when WORKER RESULT block is present
        max_turns_payload = json.dumps({
            "type": "result",
            "subtype": "error_max_turns",
            "is_error": False,
            "session_id": "s2",
            "result": valid_block,
        })
        parsed_sub = claude.parse_output(max_turns_payload)
        self.assertEqual(parsed_sub["status"], "error_max_turns")
        self.assertTrue(parsed_sub["error"])
        self.assertEqual(runner.resolve_state(claude, 0, parsed_sub)[0], WORKER_FAILED)

        # permission_denials NEVER fail a claude turn by themselves, in execute (with block) or plan (without block)
        for text, expected_ws in ((valid_block, "SUCCESS"), ("Read-only architectural plan.", None)):
            denial_payload = json.dumps({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": "s3",
                "result": text,
                "permission_denials": [{"tool": "Bash"}],
            })
            parsed_den = claude.parse_output(denial_payload)
            self.assertEqual(parsed_den["status"], "SUCCESS")
            self.assertEqual(parsed_den["denied_actions"], [{"tool": "Bash"}])
            self.assertEqual(runner.resolve_state(claude, 0, parsed_den), (SUCCEEDED, expected_ws))

    def test_antigravity_transient_error_with_worker_result_succeeds_while_denial_fails(self):
        agy = workers.get_worker("antigravity")
        valid_block = "Done.\n\nWORKER RESULT\nStatus: SUCCESS\nSummary:\n- ok\nNeeds Master Decision: NO\n"

        # Transient agy error (e.g. retried 503) + valid WORKER RESULT -> SUCCEEDED (shown in Transport line)
        transient_payload = json.dumps({
            "conversation_id": "c-503",
            "status": "ERROR",
            "error": "503 Service Unavailable (retried)",
            "response": valid_block,
        })
        parsed_tr = agy.parse_output(transient_payload)
        self.assertEqual(parsed_tr["status"], "ERROR")
        self.assertEqual(runner.resolve_state(agy, 0, parsed_tr), (SUCCEEDED, "SUCCESS"))

        # Same status="ERROR" WITHOUT a WORKER RESULT block -> WORKER_FAILED
        no_block_payload = json.dumps({
            "conversation_id": "c-503",
            "status": "ERROR",
            "error": "503 Service Unavailable",
            "response": "Partial text without result block",
        })
        self.assertEqual(runner.resolve_state(agy, 0, agy.parse_output(no_block_payload)), (WORKER_FAILED, None))

        # Denied action on antigravity -> WORKER_FAILED even with WORKER RESULT block
        denied_payload = json.dumps({
            "conversation_id": "c-den",
            "status": "SUCCESS",
            "response": valid_block,
            "denied_actions": [{"action": "RunCommand"}],
        })
        self.assertEqual(runner.resolve_state(agy, 0, agy.parse_output(denied_payload))[0], WORKER_FAILED)

    def test_codex_transient_error_before_a_completed_turn_is_not_a_failure(self):
        codex = workers.get_worker("codex")
        events = [
            {"type": "thread.started", "thread_id": "t-retry"},
            {"type": "error", "message": "Reconnecting... 1/5"},
            {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer",
                                                "text": "WORKER RESULT\nStatus: SUCCESS\n"}},
            {"type": "turn.completed", "usage": {"input_tokens": 2, "output_tokens": 1}},
        ]
        parsed = codex.parse_output("\n".join(json.dumps(e) for e in events))
        self.assertEqual((parsed["status"], parsed["error"]), ("SUCCESS", "Reconnecting... 1/5"))
        self.assertEqual(runner.resolve_state(codex, 0, parsed), (SUCCEEDED, "SUCCESS"))

    def test_codex_turn_failed_top_level_error_and_truncated_jsonl(self):
        codex = workers.get_worker("codex")
        valid_block = "Done.\n\nWORKER RESULT\nStatus: SUCCESS\nSummary:\n- ok\nNeeds Master Decision: NO\n"

        # turn.failed -> FAILED even if an earlier agent_message had a WORKER RESULT block
        turn_failed_jsonl = "\n".join([
            "not json noise line",
            json.dumps({"type": "thread.started", "thread_id": "t-fail"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": valid_block}}),
            json.dumps({"type": "turn.failed", "error": {"message": "rate limit exceeded"}}),
        ])
        parsed_tf = codex.parse_output(turn_failed_jsonl)
        self.assertEqual(parsed_tf["conversation_id"], "t-fail")
        self.assertEqual(parsed_tf["status"], "FAILED")
        self.assertIn("rate limit exceeded", parsed_tf["error"])
        self.assertEqual(runner.resolve_state(codex, 0, parsed_tf)[0], WORKER_FAILED)

        # top-level error event -> FAILED
        top_err_jsonl = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t-err"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": valid_block}}),
            json.dumps({"type": "error", "message": "stream disconnected"}),
        ])
        parsed_te = codex.parse_output(top_err_jsonl)
        self.assertEqual(parsed_te["status"], "FAILED")
        self.assertIn("stream disconnected", parsed_te["error"])
        self.assertEqual(runner.resolve_state(codex, 0, parsed_te)[0], WORKER_FAILED)

        # truncated JSONL (no turn.completed) -> FAILED
        truncated_jsonl = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t-trunc"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": valid_block}}),
        ])
        parsed_tr = codex.parse_output(truncated_jsonl)
        self.assertEqual(parsed_tr["conversation_id"], "t-trunc")
        self.assertEqual(parsed_tr["status"], "FAILED")
        self.assertTrue(parsed_tr["error"])
        self.assertEqual(runner.resolve_state(codex, 0, parsed_tr)[0], WORKER_FAILED)

        # Fallback to last agent_message when no final_answer phase exists
        commentary_only = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t-comm"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "first", "phase": "commentary"}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "second"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}),
        ])
        parsed_co = codex.parse_output(commentary_only)
        self.assertEqual((parsed_co["status"], parsed_co["response"]), ("SUCCESS", "second"))
        self.assertEqual(parsed_co["usage"]["total_tokens"], 15)

        # Empty or completely unparsable text -> None
        self.assertIsNone(codex.parse_output(""))
        self.assertIsNone(codex.parse_output("garbage\n{broken"))


class ExecutableLookupTests(WorkersUnitTestCase):
    """A2 & D4 & Master Decisions 2-3: executable discovery, .cmd rejection, env overrides, vendor globs."""

    def _clean_lookup_env(self, path_dir: str, localappdata: str = "", fake_home: str = ""):
        env = {
            "PATH": path_dir,
            "PATHEXT": ".COM;.EXE;.BAT;.CMD",
            "LOCALAPPDATA": localappdata or os.path.join(self.tmp, "empty_localappdata"),
        }
        for var in ("MASTER_WORKER_ANTIGRAVITY_PATH", "MASTER_WORKER_CLAUDE_PATH", "MASTER_WORKER_CODEX_PATH"):
            env[var] = ""
        return env, (fake_home or os.path.join(self.tmp, "empty_home"))

    def test_only_cmd_shim_exists_raises_bridge_error_for_every_worker(self):
        bin_dir = os.path.join(self.tmp, "shims_only")
        os.makedirs(bin_dir)
        for cli in ("agy", "claude", "codex"):
            touch(os.path.join(bin_dir, f"{cli}.cmd"), b"@echo off\r\n")
            touch(os.path.join(bin_dir, f"{cli}.ps1"), b"echo hi\n")
        env, fake_home = self._clean_lookup_env(bin_dir)
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch("os.path.expanduser", side_effect=home_expander(fake_home)):
            for worker_name, expected_var in (
                ("antigravity", "MASTER_WORKER_ANTIGRAVITY_PATH"),
                ("claude", "MASTER_WORKER_CLAUDE_PATH"),
                ("codex", "MASTER_WORKER_CODEX_PATH"),
            ):
                with self.subTest(worker=worker_name):
                    with self.assertRaises(BridgeError) as ctx:
                        workers.get_worker(worker_name).resolve()
                    self.assertIn(worker_name, str(ctx.exception))
                    self.assertIn(expected_var, str(ctx.exception))

    def test_env_override_valid_exe_wins_and_bad_override_never_falls_back(self):
        path_dir = os.path.join(self.tmp, "path_with_real_exes")
        for cli in ("agy.exe", "claude.exe", "codex.exe"):
            touch(os.path.join(path_dir, cli))
        custom_exe = touch(os.path.join(self.tmp, "custom", "my_worker.exe"))
        bad_cmd = touch(os.path.join(self.tmp, "custom", "shim.cmd"), b"@echo off\r\n")
        missing_exe = os.path.join(self.tmp, "custom", "missing.exe")

        env, fake_home = self._clean_lookup_env(path_dir)
        for worker_name, var in (
            ("antigravity", "MASTER_WORKER_ANTIGRAVITY_PATH"),
            ("claude", "MASTER_WORKER_CLAUDE_PATH"),
            ("codex", "MASTER_WORKER_CODEX_PATH"),
        ):
            with self.subTest(worker=worker_name):
                w = workers.get_worker(worker_name)
                with mock.patch.dict(os.environ, {**env, var: custom_exe}, clear=False), \
                        mock.patch("os.path.expanduser", side_effect=home_expander(fake_home)):
                    self.assertEqual(w.resolve(), custom_exe)

                # Non-.exe override -> immediate BridgeError even though valid .exe is on PATH
                with mock.patch.dict(os.environ, {**env, var: bad_cmd}, clear=False), \
                        mock.patch("os.path.expanduser", side_effect=home_expander(fake_home)):
                    with self.assertRaisesRegex(BridgeError, var):
                        w.resolve()

                # Missing .exe override -> immediate BridgeError, no fallback
                with mock.patch.dict(os.environ, {**env, var: missing_exe}, clear=False), \
                        mock.patch("os.path.expanduser", side_effect=home_expander(fake_home)):
                    with self.assertRaisesRegex(BridgeError, var):
                        w.resolve()

    def test_antigravity_resolution_order(self):
        path_dir = os.path.join(self.tmp, "agy_path")
        local_dir = os.path.join(self.tmp, "agy_local")
        path_exe = touch(os.path.join(path_dir, "agy.exe"))
        env, fake_home = self._clean_lookup_env(path_dir, localappdata=local_dir)
        w = workers.get_worker("antigravity")

        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch("os.path.expanduser", side_effect=home_expander(fake_home)):
            # Falls back to PATH when %LOCALAPPDATA%\agy\bin\agy.exe is absent
            self.assertEqual(w.resolve(), path_exe)
            # Known location in %LOCALAPPDATA% wins over PATH
            known_exe = touch(os.path.join(local_dir, "agy", "bin", "agy.exe"))
            self.assertEqual(w.resolve(), known_exe)

    def test_claude_resolution_order(self):
        npm_dir = os.path.join(self.tmp, "claude_npm")
        fake_home = os.path.join(self.tmp, "claude_home")
        touch(os.path.join(npm_dir, "claude.cmd"), b"@echo off\r\n")
        npm_exe = touch(os.path.join(npm_dir, "node_modules", "@anthropic-ai", "claude-code", "bin", "claude.exe"))
        env, _ = self._clean_lookup_env(npm_dir, fake_home=fake_home)
        w = workers.get_worker("claude")

        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch("os.path.expanduser", side_effect=home_expander(fake_home)):
            # 3rd priority: next to npm shim
            self.assertEqual(w.resolve(), npm_exe)
            # 2nd priority: ~\.local\bin\claude.exe wins over npm shim
            local_bin_exe = touch(os.path.join(fake_home, ".local", "bin", "claude.exe"))
            self.assertEqual(w.resolve(), local_bin_exe)
            # 1st priority (after env var): claude.exe directly on PATH
            path_exe = touch(os.path.join(npm_dir, "claude.exe"))
            self.assertEqual(w.resolve(), path_exe)

    def test_codex_resolution_order_vendor_fallbacks_and_hidden_leftovers_ignored(self):
        npm_dir = os.path.join(self.tmp, "codex_npm")
        touch(os.path.join(npm_dir, "codex.cmd"), b"@echo off\r\n")
        # Hidden leftover directories that MUST be ignored
        touch(os.path.join(
            npm_dir, "node_modules", "@openai", "codex", "node_modules", "@openai",
            ".codex-win32-x64-leftover", "vendor", "x86_64-pc-windows-msvc", "bin", "codex.exe",
        ))
        touch(os.path.join(
            npm_dir, "node_modules", "@openai", "codex", "node_modules", "@openai",
            "codex-win32-x64", "vendor", ".hidden-arch", "bin", "codex.exe",
        ))
        env, fake_home = self._clean_lookup_env(npm_dir)
        w = workers.get_worker("codex")

        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch("os.path.expanduser", side_effect=home_expander(fake_home)):
            # Only hidden leftovers exist -> error
            with self.assertRaises(BridgeError):
                w.resolve()

            # vendor\*\codex\codex.exe is found as fallback
            vendor_codex_exe = touch(os.path.join(
                npm_dir, "node_modules", "@openai", "codex", "node_modules", "@openai",
                "codex-win32-x64", "vendor", "x86_64-pc-windows-msvc", "codex", "codex.exe",
            ))
            self.assertEqual(w.resolve(), vendor_codex_exe)

            # vendor\*\bin\codex.exe wins over vendor\*\codex\codex.exe
            vendor_bin_exe = touch(os.path.join(
                npm_dir, "node_modules", "@openai", "codex", "node_modules", "@openai",
                "codex-win32-x64", "vendor", "x86_64-pc-windows-msvc", "bin", "codex.exe",
            ))
            self.assertEqual(w.resolve(), vendor_bin_exe)

            # codex.exe directly on PATH wins over npm vendor paths
            path_exe = touch(os.path.join(npm_dir, "codex.exe"))
            self.assertEqual(w.resolve(), path_exe)


class MultiWorkerEndToEndTests(unittest.TestCase):
    """A3, A4, A5, D12: end-to-end execution across all 3 Workers, session isolation, recursion block, clean env."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="multi_worker_e2e_")
        self.codex_home = os.path.join(self.tmp, "codex_home")
        os.makedirs(self.codex_home, exist_ok=True)
        self._env_patch = mock.patch.dict(os.environ, {"CODEX_HOME": self.codex_home})
        self._env_patch.start()
        self.config_path = os.path.join(self.tmp, "fake.json")
        self.record_path = os.path.join(self.tmp, "record.json")
        self.store_root = os.path.join(self.tmp, "store")
        self.work_dir = os.path.join(self.tmp, "project")
        os.makedirs(self.work_dir, exist_ok=True)
        self.configure()
        self.bridge = self.new_bridge()
        self.addCleanup(self._cleanup)
        self.addCleanup(self._env_patch.stop)

    def _cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def configure(self, **kwargs):
        cfg = dict(kwargs, record_path=self.record_path)
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)

    def new_bridge(self):
        b = bridgecore.Bridge(
            store_root=self.store_root,
            worker_path=PY,
            worker_pre_args=[FAKE_WORKER, "--fake-config", self.config_path],
            heartbeat_interval_s=0.5,
        )
        b.store.worker_exit_grace_s = 0.5
        return b

    def record(self):
        with open(self.record_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def test_a3_e2e_each_worker_and_sessions_on_one_directory_never_mix(self):
        expected_ids = {
            "antigravity": "agy-conv-101",
            "claude": "claude-sess-202",
            "codex": "codex-thread-303",
        }
        expected_formats = {
            "antigravity": "antigravity",
            "claude": "claude",
            "codex": "codex",
        }

        # Before running claude/codex, starting antigravity does NOT create sessions for claude or codex
        self.configure(
            new_conversation_id=expected_ids["antigravity"],
            usage={"input_tokens": 50, "output_tokens": 10, "thinking_tokens": 0,
                   "cache_read_tokens": 5, "total_tokens": 60},
            num_turns=1,
        )
        s_agy = self.bridge.execute("antigravity", "Implement part A", self.work_dir)
        v_agy = self.bridge.wait(s_agy["job_id"], wait_seconds=30)
        self.assertEqual((v_agy["state"], v_agy["worker_status"], v_agy["conversation_id"]),
                         (SUCCEEDED, "SUCCESS", expected_ids["antigravity"]))
        self.assertEqual(self.record()["worker_format"], "antigravity")

        # Claude has no session on self.work_dir yet -> continue_session=True is refused!
        with self.assertRaisesRegex(BridgeError, "No existing claude conversation session"):
            self.bridge.execute("claude", "Try continue", self.work_dir, continue_session=True)

        # Fresh execute for claude and codex on the SAME working directory
        for worker_name in ("claude", "codex"):
            self.configure(
                new_conversation_id=expected_ids[worker_name],
                usage={"input_tokens": 120, "output_tokens": 30, "thinking_tokens": 5,
                       "cache_read_tokens": 20, "total_tokens": 150},
                num_turns=2,
            )
            started = self.bridge.execute(worker_name, f"Task for {worker_name}", self.work_dir)
            view = self.bridge.wait(started["job_id"], wait_seconds=30)
            self.assertEqual(view["state"], SUCCEEDED, view)
            self.assertEqual(view["worker"], worker_name)
            self.assertEqual(view["worker_status"], "SUCCESS")
            self.assertEqual(view["conversation_id"], expected_ids[worker_name])
            self.assertEqual(self.record()["worker_format"], expected_formats[worker_name])
            self.assertIsNone(self.record()["conversation"])
            formatted = bridgecore.format_job(view)
            self.assertIn("[WORKER RESULT ENVELOPE]", formatted)
            self.assertIn(f"- **Worker**: {worker_name}\n", formatted)

            # Verify raw stdout.log on disk matches each Worker's native format
            stdout_path = os.path.join(view["job_dir"], "stdout.log")
            with open(stdout_path, "r", encoding="utf-8") as f:
                raw_stdout = f.read()
            if worker_name == "claude":
                self.assertEqual(json.loads(raw_stdout)["type"], "result")
            elif worker_name == "codex":
                first_ev = json.loads(raw_stdout.splitlines()[0])
                self.assertEqual(first_ev["type"], "thread.started")

        # Verify sessions.json lives inside store_root and isolates all 3 Workers on self.work_dir
        sessions_path = os.path.join(self.store_root, "sessions.json")
        self.assertTrue(os.path.isfile(sessions_path))
        norm_wd = bridgecore.normalize_path(self.work_dir)
        self.assertEqual(
            self.bridge.load_sessions(),
            {w: {norm_wd: cid} for w, cid in expected_ids.items()},
        )

        # Now continue_session=True on each Worker resumes ONLY that Worker's own session ID!
        resume_flags = {"antigravity": "--conversation", "claude": "--resume", "codex": "resume"}
        for worker_name, expected_cid in expected_ids.items():
            self.configure()
            started = self.bridge.execute(worker_name, f"Continue {worker_name}", self.work_dir,
                                          continue_session=True)
            self.assertEqual(started["conversation_id"], expected_cid)
            view = self.bridge.wait(started["job_id"], wait_seconds=30)
            self.assertEqual(view["state"], SUCCEEDED)
            self.assertEqual(view["conversation_id"], expected_cid)
            self.assertTrue(view["result"]["conversation_resumed"])
            rec = self.record()
            self.assertEqual(rec["conversation"], expected_cid)
            self.assertIn(resume_flags[worker_name], rec["argv_order"])

        # Claude plan with permission_denials succeeds and displays Denied Actions
        self.configure(denied=True, worker_status=None)
        plan_view = self.bridge.plan("claude", "Analyze architecture", self.work_dir)
        self.assertEqual(plan_view["state"], SUCCEEDED)
        plan_text = bridgecore.format_plan(plan_view)
        self.assertIn("[WORKER PROPOSED PLAN]", plan_text)
        self.assertIn("- **Worker**: claude\n", plan_text)
        self.assertIn("- **Denied Actions**:", plan_text)

        # Ledger recorded the worker name for every job
        entries = telemetry.read_ledger(os.path.join(self.store_root, "telemetry", "jobs.jsonl"))
        self.assertGreaterEqual(len(entries), 7)
        self.assertEqual({e["worker"] for e in entries}, {"antigravity", "claude", "codex"})

    def test_a4_recursive_delegation_from_inside_worker_tree_is_refused_while_outside_is_allowed(self):
        probe_result_path = os.path.join(self.tmp, "recursive_probe_result.json")
        nested_work_dir = os.path.join(self.tmp, "nested_project")
        outside_work_dir = os.path.join(self.tmp, "outside_project")
        os.makedirs(nested_work_dir, exist_ok=True)
        os.makedirs(outside_work_dir, exist_ok=True)

        bridge_args = {
            "store_root": self.store_root,
            "worker_path": PY,
            "worker_pre_args": [FAKE_WORKER, "--fake-config", self.config_path],
            "heartbeat_interval_s": 0.5,
        }
        self.configure(
            duration=4,
            recursive_probe={
                "bridge_args": bridge_args,
                "worker": "codex",
                "work_dir": nested_work_dir,
                "result_path": probe_result_path,
            },
        )
        running_job = self.bridge.execute("codex", "Outer Worker task", self.work_dir)

        # Wait until the grandchild inside the running Worker's process tree has attempted execute & plan
        self.assertTrue(wait_for(lambda: os.path.isfile(probe_result_path), timeout=25),
                        "recursive probe inside fake_worker did not complete")
        with open(probe_result_path, "r", encoding="utf-8") as f:
            probe_out = json.load(f)
        self.assertTrue(probe_out["execute"].startswith("REFUSED: recursive delegation refused"), probe_out)
        self.assertTrue(probe_out["plan"].startswith("REFUSED: recursive delegation refused"), probe_out)
        self.assertIn(running_job["job_id"], probe_out["execute"])
        self.assertIn(running_job["job_id"], probe_out["plan"])

        # While the outer Worker is STILL RUNNING, a bridge outside its tree CAN start another job!
        self.assertEqual(self.bridge.poll(running_job["job_id"])["state"], RUNNING)
        self.configure(duration=0)
        outside_bridge = self.new_bridge()
        outside_started = outside_bridge.execute("claude", "Parallel task outside tree", outside_work_dir)
        outside_view = outside_bridge.wait(outside_started["job_id"], wait_seconds=30)
        self.assertEqual(outside_view["state"], SUCCEEDED)

        final_outer = self.bridge.wait(running_job["job_id"], wait_seconds=30)
        self.assertEqual(final_outer["state"], SUCCEEDED)

    def test_the_active_job_variable_refuses_delegation_only_while_that_job_runs(self):
        other_dir = os.path.join(self.tmp, "other_project")
        os.makedirs(other_dir)
        self.configure(duration=3)
        # A value inherited by this bridge is replaced: the Worker gets the id of its own job.
        with mock.patch.dict(os.environ, {workers.ACTIVE_JOB_ENV: "0" * 32}):
            outer = self.bridge.execute("codex", "Outer task", self.work_dir)["job_id"]
        with mock.patch.dict(os.environ, {workers.ACTIVE_JOB_ENV: outer}):
            with self.assertRaisesRegex(BridgeError, f"recursive delegation refused.*{outer}"):
                self.bridge.execute("claude", "Nested task", other_dir)
            with self.assertRaisesRegex(BridgeError, "recursive delegation refused"):
                self.bridge.plan("claude", "Nested plan", other_dir)
            self.assertEqual(self.bridge.wait(outer, 30)["state"], SUCCEEDED)
            recorded = {k.upper(): v for k, v in self.record()["env"].items()}
            self.assertEqual(recorded[workers.ACTIVE_JOB_ENV], outer)
            self.configure(duration=0)
            later = self.bridge.execute("claude", "Task after the job ended", other_dir)["job_id"]
            self.assertEqual(self.bridge.wait(later, 30)["state"], SUCCEEDED)

    def test_worker_names_ignore_case_and_spaces(self):
        self.assertIs(workers.get_worker(" Codex "), workers.WORKERS["codex"])
        with self.assertRaisesRegex(BridgeError, "unknown worker"):
            workers.get_worker("gemini")

    def test_a5_master_session_env_vars_are_stripped_and_auth_vars_survive(self):
        poisoned_env = {
            "CLAUDECODE": "1",
            "CLAUDE_PID": "9999",
            "CLAUDE_EFFORT": "high",
            "CODEX_THREAD_ID": "019-thread",
            "CLAUDE_CODE_CHILD_TOKEN": "secret-child",
            "CLAUDE_CODE_MESSAGING_PORT": "12345",
            "CLAUDE_CODE_SESSION_ID": "sess-abc",
            "CLAUDE_CODE_ENTRYPOINT": "cli",
            "CLAUDE_CODE_EXECPATH": "C:\\claude.exe",
            "CLAUDE_CODE_STARTER_PID": "111",
            "CLAUDE_CODE_SSE_PORT": "8888",
            "CODEX_SANDBOX": "seatbelt",
            "CODEX_SANDBOX_NETWORK_DISABLED": "1",
            # Authentication & provider settings that MUST survive
            "ANTHROPIC_API_KEY": "sk-ant-test-survives",
            "OPENAI_API_KEY": "sk-proj-test-survives",
            "CUSTOM_PROVIDER_TOKEN": "keep-me-123",
        }
        forbidden_keys = {
            "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CODEX_THREAD_ID",
            "CLAUDE_CODE_CHILD_TOKEN", "CLAUDE_CODE_MESSAGING_PORT", "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_EXECPATH", "CLAUDE_CODE_STARTER_PID",
            "CLAUDE_CODE_SSE_PORT", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED",
        }
        version_rec_dir = os.path.join(self.tmp, "version_envs")
        self.configure(version_record_dir=version_rec_dir)

        with mock.patch.dict(os.environ, poisoned_env, clear=False):
            started = self.bridge.execute("claude", "Check environment", self.work_dir)
            view = self.bridge.wait(started["job_id"], wait_seconds=30)
            self.assertEqual(view["state"], SUCCEEDED)
            health = self.bridge.health()
            self.assertTrue(health["online"])

        worker_env_upper = {k.upper(): v for k, v in self.record()["env"].items()}
        for key in forbidden_keys:
            self.assertNotIn(key, worker_env_upper, f"{key} leaked into Worker environment")
        self.assertEqual(worker_env_upper.get("ANTHROPIC_API_KEY"), "sk-ant-test-survives")
        self.assertEqual(worker_env_upper.get("OPENAI_API_KEY"), "sk-proj-test-survives")
        self.assertEqual(worker_env_upper.get("CUSTOM_PROVIDER_TOKEN"), "keep-me-123")

        # Also verify worker_status (--version) ran with the cleaned environment
        version_files = os.listdir(version_rec_dir)
        self.assertEqual(len(version_files), 3)
        for fname in version_files:
            with open(os.path.join(version_rec_dir, fname), "r", encoding="utf-8") as f:
                v_env = {k.upper(): v for k, v in json.load(f)["env"].items()}
            for key in forbidden_keys:
                self.assertNotIn(key, v_env)
            self.assertEqual(v_env.get("ANTHROPIC_API_KEY"), "sk-ant-test-survives")

    def test_d12_worker_status_runs_concurrently_and_is_online_if_at_least_one_works(self):
        # 3 workers each sleeping 1.2s in --version -> concurrent execution finishes well under 3.6s
        self.configure(version_delay=1.2)
        t0 = time.monotonic()
        info = self.bridge.health()
        elapsed = time.monotonic() - t0
        self.assertTrue(info["online"])
        self.assertLess(elapsed, 3.0, f"worker_status probes ran sequentially ({elapsed:.2f}s)")

        # If only one Worker is installed (e.g. claude works, antigravity & codex missing), status is still ONLINE
        prod_bridge = bridgecore.Bridge(store_root=self.store_root)
        env = {
            "PATH": os.path.join(self.tmp, "empty_path"),
            "LOCALAPPDATA": os.path.join(self.tmp, "empty_local"),
            "MASTER_WORKER_ANTIGRAVITY_PATH": "",
            "MASTER_WORKER_CLAUDE_PATH": PY,
            "MASTER_WORKER_CODEX_PATH": "",
        }
        fake_home = os.path.join(self.tmp, "empty_home")
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch("os.path.expanduser", side_effect=home_expander(fake_home)):
            partial = prod_bridge.health()
        self.assertTrue(partial["online"])
        self.assertTrue(partial["workers"]["claude"]["ok"])
        self.assertFalse(partial["workers"]["antigravity"]["found"])
        self.assertFalse(partial["workers"]["codex"]["found"])

        # If none is found, status is DEGRADED (online=False)
        env["MASTER_WORKER_CLAUDE_PATH"] = ""
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch("os.path.expanduser", side_effect=home_expander(fake_home)):
            degraded = prod_bridge.health()
        self.assertFalse(degraded["online"])
        self.assertIn("DEGRADED", bridgecore.format_health(degraded))



class CurrentDirectoryTests(unittest.TestCase):
    @staticmethod
    def resolve(name):
        try:
            return os.path.normcase(workers.get_worker(name).resolve())
        except BridgeError:
            return None

    def test_a_program_in_the_current_directory_is_never_chosen(self):
        with tempfile.TemporaryDirectory() as tmp:
            planted, real, home = (os.path.join(tmp, name) for name in ("planted", "real", "home"))
            os.makedirs(home)
            packages = {"claude": "@anthropic-ai/claude-code/bin/claude.exe"}
            for name in ("agy", "claude", "codex"):
                touch(os.path.join(planted, name + ".exe"))
                touch(os.path.join(planted, name + ".cmd"))
            touch(os.path.join(real, "claude.cmd"))
            wanted = touch(os.path.join(real, "node_modules", *packages["claude"].split("/")))
            before = os.getcwd()
            os.chdir(planted)
            try:
                for path, expected in ((real, wanted), (os.pathsep.join(["", ".", "sub\\..", real]), wanted),
                                       (home, None), ("", None)):
                    env = {"PATH": path, "LOCALAPPDATA": home, "APPDATA": home, "MASTER_WORKER_CLAUDE_PATH": "",
                           "MASTER_WORKER_CODEX_PATH": "", "MASTER_WORKER_ANTIGRAVITY_PATH": ""}
                    with self.subTest(path=path), mock.patch.dict(os.environ, env), \
                            mock.patch("os.path.expanduser", side_effect=home_expander(home)):
                        # Claude Code sets this variable in its own shells, which would hide the fault.
                        os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)
                        self.assertEqual(self.resolve("claude"), expected and os.path.normcase(expected))
                        self.assertIsNone(self.resolve("codex"))
                        self.assertIsNone(self.resolve("antigravity"))
            finally:
                os.chdir(before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
