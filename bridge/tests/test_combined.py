"""All the options of a job together, through the MCP tools, and the case that opens the README.

The Worker is fake_worker.py. Repositories, job store and worktrees are in a temporary folder.
"""
import glob
import inspect
import os
import re
import sys
import unittest
from unittest import mock

import anyio

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_worktree as base  # noqa: E402  (puts bridge/ on sys.path)
import bridgecore  # noqa: E402
import server  # noqa: E402
import telemetry  # noqa: E402

# The project's own check: it fails until total() adds its numbers up.
VERIFY = """from total import total
result = total([1, 2, 3])
print("total is", result, "and should be 6")
raise SystemExit(result != 6)
"""


class CombinedTestCase(base.WorktreeTestCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(server, "bridge", self.bridge)
        patch.start()
        self.addCleanup(patch.stop)

    def job(self, **options):
        """worker_execute, then worker_poll until the end: (job id, first answer, report)."""
        started = server.worker_execute(working_dir=self.repo, **options)
        self.assertIn("[WORKER JOB STARTED]", started)
        job_id = base.base.JOB_ID_RE.search(started).group(1)
        return job_id, started, anyio.run(server.worker_poll, job_id, 40)


class ReworkTests(CombinedTestCase):
    def test_a_failed_check_and_a_rework_in_the_same_worktree_and_session(self):
        self.commit({"total.py": "def total(numbers):\n    return 0\n", "verify.py": VERIFY})
        before = (git_state(self.repo), self.read(self.repo, "total.py"))
        options = dict(worker="claude", worktree="total", model="opus", effort="high",
                       checks=[f'"{sys.executable}" -B verify.py', f'"{sys.executable}" --version'])
        session = "session-of-the-worktree"
        usage = {"claude-opus-test": {"outputTokens": 1}}

        # First turn: the Worker says SUCCESS, the bridge's own check says otherwise.
        self.configure(new_conversation_id=session, model_usage=usage, files_changed_claim="1 (total.py)", fs_actions=[
            {"op": "write", "path": "total.py", "content": "def total(numbers):\n    return len(numbers)\n"}])
        first, started, report = self.job(task="Implement total().", purpose="feature", round=0, **options)
        self.assertIn("- **Worktree**: `total` (created) | worker/total | base ", started)
        self.assertIn("- **Model**: requested opus, effort high\n", started)
        for line in ("- **State**: SUCCEEDED\n", "- **Status**: SUCCESS\n", f"- **Conversation ID**: `{session}`\n",
                     "- **Model**: requested opus, effort high | reported by the CLI: claude-opus-test\n",
                     "0 created, 1 modified, 0 deleted, 0 ignored | Worker claim: \"Files changed: 1 (total.py)\"\n",
                     "  - **Modified** (1): total.py\n", "- **Checks run by the bridge**: 1/2 passed (1 did not pass; ",
                     "  - [1/2] **failed** (exit code 1, ", "  - [2/2] **passed** (exit code 0, ",
                     "    total is 3 and should be 6\n", "- **Integration**: the bridge committed and merged nothing."):
            self.assertIn(line, report)
        self.assertNotIn("--resume", self.record()["raw_argv"])

        # Rework: same worktree, session, model and checks. Now they pass.
        self.configure(new_conversation_id="must-not-be-used", model_usage=usage, fs_actions=[
            {"op": "write", "path": "total.py", "content": "def total(numbers):\n    return sum(numbers)\n"}])
        second, started, report = self.job(task="total() counts the numbers: add them up.", continue_session=True,
                                           purpose="rework", round=1, parent_job_id=first, **options)
        self.assertIn("- **Worktree**: `total` (reused) | worker/total | base ", started)
        self.assertIn(f"- **Conversation ID**: `{session}` (resuming)\n", started)
        for line in ("- **Status**: SUCCESS\n", f"- **Conversation ID**: `{session}`\n",
                     "- **Model**: requested opus, effort high | reported by the CLI: claude-opus-test\n",
                     f"- **Job Metadata**: purpose=rework, round=1, parent_job_id={first}\n",
                     "  - **Modified** (1): total.py\n", "- **Checks run by the bridge**: 2/2 passed (",
                     "    total is 6 and should be 6\n"):
            self.assertIn(line, report)
        argv = self.record()["raw_argv"]
        for flag, value in (("--resume", session), ("--model", "opus"), ("--effort", "high")):
            self.assertEqual(argv[argv.index(flag) + 1], value)
        self.assertEqual(os.path.normcase(self.record()["cwd"]), os.path.normcase(self.tree("total")))
        prompt = self.read(self.bridge.store.job_dir(second), "prompt.txt")
        self.assertTrue(prompt.startswith(bridgecore.WORKER_CONTINUE_PROMPT + "[GIT WORKTREE]\n"))

        # The user's checkout saw nothing of it, and nothing was committed.
        self.assertEqual((git_state(self.repo), self.read(self.repo, "total.py")), before)
        self.assertEqual(base.git(self.tree("total"), "rev-parse", "HEAD"), base.git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(base.git(self.tree("total"), "status", "--porcelain"), "M total.py")

        rows = telemetry.read_ledger(os.path.join(self.bridge.store.root, "telemetry", "jobs.jsonl"))
        fields = ("job_id", "round", "parent_job_id", "conversation_id", "worktree", "model", "effort",
                  "models_reported", "files_changed", "checks_passed", "checks_total")
        same = (session, True, "opus", "high", ["claude-opus-test"], 1)
        self.assertEqual([tuple(row[field] for field in fields) for row in rows],
                         [(first, 0, None, *same, 1, 2), (second, 1, first, *same, 2, 2)])
        self.assertIn("claimed SUCCESS 100% (2/2) | rework rounds 50% (1/2) | checks all passed 50% (1/2)",
                      bridgecore.format_stats(self.bridge.stats()))


class DocumentationTests(CombinedTestCase):
    def text(self, *parts):
        with open(os.path.join(os.path.dirname(base.README), *parts), "r", encoding="utf-8") as f:
            return f.read()

    def test_a_worker_that_claims_edits_it_never_made(self):
        example = re.search(r"```text\n(- \*\*State.*?)```", self.text("README.md"), re.DOTALL).group(1)
        claim = "2 (src/export.py, tests/test_export.py)"
        self.assertIn(f'no file changed in the scanned folders | Worker claim: "Files changed: {claim}"', example)
        self.configure(files_changed_claim=claim)
        report = self.job(worker="codex", task="Add CSV export.")[2]
        for line in example.splitlines(keepends=True):
            self.assertIn(line, report)

    def test_every_parameter_is_documented(self):
        table = self.text("bridge", "README.md").split("### Parameters of `worker_plan` and `worker_execute`\n")[1]
        rows = [line.split("|")[1:3] for line in table.split("\n#")[0].splitlines() if line.startswith("| `")]
        for tool, others in ((server.worker_execute, "worker_plan"), (server.worker_plan, "worker_execute")):
            names = set(inspect.signature(tool).parameters)
            listed = {name for cell, tools in rows if others not in tools for name in re.findall(r"`(\w+)`", cell)}
            self.assertEqual(listed, names)
            default = inspect.signature(tool).parameters["timeout_seconds"].default
            self.assertIn(f"{default} for `{tool.__name__}`", table)
            self.assertEqual(set(re.findall(r"^    (\w+): ", inspect.getdoc(tool).split("Args:")[1], re.M)), names)

    def test_the_skills_and_the_instructions_name_only_tools_that_exist(self):
        tools = {tool.name for tool in anyio.run(server.app.list_tools)}
        root = os.path.dirname(base.README)
        files = glob.glob(os.path.join(root, "skills", "**", "*.md"), recursive=True)
        self.assertEqual(len([path for path in files if path.endswith("SKILL.md")]), 5)
        for path in [*files, os.path.join(root, "templates", "MASTER.md")]:
            with self.subTest(path=path):
                text = self.text(os.path.relpath(path, root))
                self.assertLessEqual(set(re.findall(r"\b(?:worker|antigravity)_[a-z_]*[a-z]", text)), tools)

    def test_the_parameters_in_the_examples_exist(self):
        root = os.path.dirname(base.README)
        files = [os.path.join(root, *parts) for parts in (("README.md",), ("bridge", "README.md"), ("templates", "MASTER.md"))]
        files += glob.glob(os.path.join(root, "skills", "**", "*.md"), recursive=True)
        tools = [getattr(server, tool.name) for tool in anyio.run(server.app.list_tools)]
        every = {name for tool in tools for name in inspect.signature(tool).parameters}
        seen = 0
        for path in files:
            text = self.text(os.path.relpath(path, root))
            for tool, arguments in re.findall(r"\b(worker_\w+)\(([^)]*)\)", text):
                seen += 1
                with self.subTest(path=path, tool=tool):
                    self.assertLessEqual(set(re.findall(r"(\w+)=", arguments)),
                                         set(inspect.signature(getattr(server, tool)).parameters))
            for name in re.findall(r"`([a-z_]+)=[^`]*`", text):    # an option on its own, such as `round=0`
                with self.subTest(path=path, option=name):
                    self.assertIn(name, every)
        self.assertGreater(seen, 1)


def git_state(directory):
    return (base.git(directory, "status", "--porcelain", "--ignored"), base.git(directory, "rev-parse", "HEAD"),
            base.git(directory, "branch", "--show-current"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
