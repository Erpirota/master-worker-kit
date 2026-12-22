"""Tests of the Git worktree option (worktree.py and its use in bridgecore, server and bridge).

Every test makes its own Git repository, job store and worktrees in a temporary folder. The Worker is
fake_worker.py; most tests need no Worker at all and stop before the runner is started.
"""
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import anyio

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_bridgecore as base  # noqa: E402  (puts bridge/ on sys.path)
import bridge as bridge_cli  # noqa: E402
import bridgecore  # noqa: E402
import evidence  # noqa: E402
import jobstore  # noqa: E402
import runner  # noqa: E402
import server  # noqa: E402
import telemetry  # noqa: E402
import workers  # noqa: E402
import worktree  # noqa: E402
from bridgecore import BridgeError  # noqa: E402

README = os.path.join(os.path.dirname(base.ROOT), "README.md")
IDENTITY = ["-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false",
            "-c", "core.autocrlf=false", "-c", "protocol.file.allow=always"]


def git(cwd, *args, ok=True):
    done = subprocess.run(["git", *IDENTITY, *args], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, encoding="utf-8", timeout=60)
    if ok and done.returncode != 0:
        raise AssertionError(f"git {args}: {done.stderr}")
    return done.stdout.strip() if ok else done


def _writable_and_retry(function, path, _error):
    with contextlib.suppress(OSError):
        os.chmod(path, stat.S_IWRITE)
        function(path)


class WorktreeTestCase(base.BridgeTestCase):
    _template = None        # a committed repository, made once and copied for every test

    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.tmp, "work", "project")
        if WorktreeTestCase._template is None:
            WorktreeTestCase._template = tempfile.TemporaryDirectory(prefix="bridge_test_template_")
            folder = WorktreeTestCase._template.name        # removed when the test process ends
            git(folder, "init", "-q", "-b", "main", "--template=")
            git(folder, "config", "core.autocrlf", "false")
            self.commit({"app.txt": "app\n", "sub/mod.txt": "mod\n",
                         ".gitignore": "*.log\n.env\nnode_modules/\n"}, folder)
        shutil.copytree(WorktreeTestCase._template.name, self.repo)
        self.repo = os.path.realpath(self.repo)     # Git reports long names, TEMP can be a short one

    def _rmtree(self):      # Git writes its objects read-only
        shutil.rmtree(self.tmp, onexc=_writable_and_retry)
        return not os.path.exists(self.tmp)

    def put(self, directory, files):
        for name, content in files.items():
            path = os.path.join(directory, *name.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(content)

    def commit(self, files, directory=None, message="change"):
        directory = directory or self.repo
        self.put(directory, files)
        git(directory, "add", "-A")
        git(directory, "commit", "-q", "-m", message)
        return git(directory, "rev-parse", "HEAD")

    def tree(self, name):
        return os.path.join(self.repo + ".worktrees", name)

    def open(self, name="one", working_dir=None, continue_session=False):
        """Creates or reuses a worktree as execute and plan do, without a job."""
        place = self.bridge._locate_worktree(name, working_dir or self.repo)
        return self.bridge._open_worktree(place, continue_session)

    def start_only(self, name="one", working_dir=None, worker="antigravity", **kwargs):
        """execute() with the runner replaced: the job exists, no process is started."""
        with mock.patch.object(bridgecore.runner, "start_runner", return_value={}):
            return self.bridge.execute(worker, "Do it.", working_dir or self.repo, worktree=name, **kwargs)

    def trace(self, *extra_dirs):
        """Everything a refused call must leave as it was."""
        parent = self.repo + ".worktrees"
        listing = lambda path: sorted(os.listdir(path)) if os.path.isdir(path) else None   # noqa: E731
        refs = worktrees = None
        if os.path.isdir(os.path.join(self.repo, ".git")):
            refs = git(self.repo, "for-each-ref")
            worktrees = git(self.repo, "worktree", "list", "--porcelain")
        return (refs, worktrees, listing(os.path.dirname(self.repo)), listing(parent),
                [listing(path) for path in extra_dirs], self.bridge.store._job_ids())

    def assertRefused(self, pattern, name="one", working_dir=None, plan=True, worker="antigravity", **kwargs):
        before = self.trace()
        with self.assertRaisesRegex(BridgeError, pattern) as caught:
            self.bridge.execute(worker, "Do it.", working_dir or self.repo, worktree=name, **kwargs)
        self.assertEqual(self.trace(), before)
        if plan:
            with self.assertRaisesRegex(BridgeError, pattern):
                self.bridge.plan(worker, "Analyse.", working_dir or self.repo, worktree=name, **kwargs)
            self.assertEqual(self.trace(), before)
        return str(caught.exception)


class WithoutWorktreeTests(WorktreeTestCase):
    def test_e1_a_call_without_the_parameter_is_as_before(self):
        with (mock.patch.object(worktree, "locate", side_effect=AssertionError("not asked for")),
              mock.patch.object(bridgecore.runner, "start_runner", return_value={})):
            started = self.bridge.execute("antigravity", "Do it.", self.repo)
        request = self.bridge.store.get_request(started["job_id"])
        self.assertEqual(set(request), {
            "kind", "worker_pre_args", "metadata", "heartbeat_interval_s", "schema", "job_id", "worker",
            "working_dir", "working_dir_key", "conversation_id", "continue_session", "timeout_seconds",
            "worker_path", "use_sandbox", "prompt_transport", "prompt_chars", "created_at", "created_by",
            "model", "effort"})
        self.assertEqual(request["working_dir"], self.repo)
        self.assertEqual(self.read(started["job_dir"], "prompt.txt"), bridgecore.WORKER_EXECUTE_PROMPT + "Do it.")
        self.assertEqual(bridgecore.format_started(started),
                         f"### [WORKER JOB STARTED]\n- **Worker**: antigravity\n- **Job ID**: `{started['job_id']}`\n"
                         f"- **State**: RUNNING\n- **Directory**: `{self.repo}`\n"
                         f"- **Conversation ID**: (new session; reported when the job ends)\n- **Timeout**: 900s\n"
                         f"- **Next**: worker_poll(job_id=\"{started['job_id']}\", wait_seconds=60) until the State "
                         f"is no longer RUNNING. The Worker keeps running if this call or the bridge ends.\n")
        self.assertFalse(os.path.exists(self.repo + ".worktrees"))

    def test_e1_results_do_not_mention_worktrees(self):
        view = self.run_job(self.repo, checks=[f'"{sys.executable}" -c "raise SystemExit(1)"'])
        self.assertNotIn("orktree", bridgecore.format_job(view))
        plan = self.bridge.plan("antigravity", "Analyse.", self.repo)
        self.assertNotIn("orktree", bridgecore.format_plan(plan))
        self.assertEqual(self.read(plan["job_dir"], "prompt.txt"), bridgecore.WORKER_PLAN_PROMPT + "Analyse.")

    def test_e1_a_missing_working_dir_is_still_created(self):
        fresh = os.path.join(self.tmp, "work", "fresh")
        with mock.patch.object(bridgecore.runner, "start_runner", return_value={}):
            self.bridge.execute("antigravity", "Do it.", fresh)
        self.assertTrue(os.path.isdir(fresh))


class IsolationTests(WorktreeTestCase):
    def test_e2_the_job_works_in_the_worktree_and_the_main_checkout_does_not_change(self):
        self.put(self.repo, {"notes.txt": "mine"})
        before = (git(self.repo, "status", "--porcelain", "--ignored"), git(self.repo, "rev-parse", "HEAD"),
                  git(self.repo, "branch", "--show-current"))
        for name, source, inside in (("top", self.repo, ""), ("deep", os.path.join(self.repo, "sub"), "sub")):
            with self.subTest(name=name):
                self.configure(fs_actions=[{"op": "write", "path": "made.txt", "content": "x"},
                                           {"op": "write", "path": "pkg/new.txt", "content": "x"}])
                view = self.run_job(source, worktree=name)
                cwd = os.path.normpath(os.path.join(self.tree(name), inside))
                self.assertEqual(os.path.normcase(self.record()["cwd"]), os.path.normcase(cwd))
                self.assertEqual(os.path.normcase(view["working_dir"]), os.path.normcase(cwd))
                self.assertTrue(os.path.isfile(os.path.join(cwd, "made.txt")))
                self.assertEqual(view["changes"]["created"], ["made.txt", "pkg/new.txt"])
                self.assertFalse(os.path.exists(os.path.join(source, "made.txt")))
                self.assertEqual(git(self.tree(name), "branch", "--show-current"), f"worker/{name}")
                self.assertEqual(before, (git(self.repo, "status", "--porcelain", "--ignored"),
                                          git(self.repo, "rev-parse", "HEAD"),
                                          git(self.repo, "branch", "--show-current")))

    def test_request_prompt_and_location_of_a_worktree_job(self):
        head = git(self.repo, "rev-parse", "HEAD")
        started = self.start_only("one")
        info = self.bridge.store.get_request(started["job_id"])["worktree"]
        self.assertEqual({k: info[k] for k in ("name", "path", "branch", "base", "created", "source_dir")},
                         {"name": "one", "path": self.tree("one"), "branch": "worker/one", "base": head,
                          "created": True, "source_dir": self.repo})
        prompt = self.read(started["job_dir"], "prompt.txt")
        self.assertTrue(prompt.startswith(bridgecore.WORKER_EXECUTE_PROMPT + "[GIT WORKTREE]\n"))
        self.assertTrue(prompt.endswith("\n\nDo it."))
        for part in (self.tree("one"), "worker/one", f'main checkout is "{self.repo}"', "same relative path",
                     "not copied here", "Do not commit, switch branch, stash, push or run git worktree"):
            self.assertIn(part, prompt)

    def test_the_base_is_the_checkout_that_contains_working_dir(self):
        other = os.path.join(self.tmp, "work", "other")
        git(self.repo, "worktree", "add", "-q", "-b", "feature", other)
        tip = self.commit({"feature.txt": "f"}, other)
        info = self.open("two", other)
        self.assertEqual((info["base"], info["path"]), (tip, self.tree("two")))
        self.assertTrue(os.path.isfile(os.path.join(self.tree("two"), "feature.txt")))

    def test_the_bridge_runs_no_git_command_that_could_change_the_users_work(self):
        seen, real = [], evidence._run_git

        def spy(cwd, args, **kwargs):
            seen.append(tuple(args[:2]) if args[0] == "worktree" else args[0])
            return real(cwd, args, **kwargs)

        with mock.patch.object(evidence, "_run_git", spy):
            self.open("one")
            self.open("one")
        self.assertLessEqual(set(seen), {"rev-parse", ("worktree", "list"), ("worktree", "add"), "ls-tree",
                                         "show-ref", "status", "branch", "merge-base", "rev-list", "symbolic-ref",
                                         "ls-files"})
        self.assertEqual((seen.count("branch"), seen.count(("worktree", "add"))), (1, 1))

    def test_hooks_do_not_run_when_a_worktree_is_created(self):
        self.put(self.repo, {".git/hooks/post-checkout": "#!/bin/sh\necho ran > \"$(git rev-parse "
                                                         "--git-common-dir)/hook-ran\"\n"})
        self.open("one")
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".git", "hook-ran")))


class ParallelTests(WorktreeTestCase):
    def together(self, *calls):
        """Runs the calls from threads released at the same moment; returns results or errors."""
        barrier, results = threading.Barrier(len(calls)), [None] * len(calls)

        def run(index, call):
            barrier.wait()
            try:
                results[index] = call()
            except BaseException as error:  # reported by the test thread
                results[index] = error

        threads = [threading.Thread(target=run, args=item) for item in enumerate(calls)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(90)
        return results

    def test_e3_three_jobs_at_once_on_one_repository(self):
        self.configure(duration=6, fs_actions=[{"op": "write", "path": "made.txt", "content": "x"}])
        names = ("", "one", "two")
        started = self.together(*(lambda n=n: self.new_bridge().execute("antigravity", "Do it.", self.repo, worktree=n)
                                  for n in names))
        self.assertTrue(all(isinstance(s, dict) for s in started), started)
        ids = [s["job_id"] for s in started]
        self.assertTrue(base.wait_for(lambda: all(self.phase_running(j) for j in ids), timeout=5))
        with self.assertRaisesRegex(BridgeError, f"busy: job {ids[1]}"):
            self.bridge.execute("claude", "Another.", self.repo, worktree="one")
        for job_id, directory in zip(ids, (self.repo, self.tree("one"), self.tree("two"))):
            view = self.finished(job_id)
            self.assertEqual((view["state"], view["changes"]["created"]), ("SUCCEEDED", ["made.txt"]))
            self.assertTrue(os.path.isfile(os.path.join(directory, "made.txt")))

    def test_two_calls_with_the_same_new_name_create_one_worktree(self):
        self.configure(duration=3)
        results = self.together(*(lambda: self.new_bridge().execute("antigravity", "Do it.", self.repo,
                                                                    worktree="same") for _ in range(2)))
        started = [r for r in results if isinstance(r, dict)]
        errors = [r for r in results if isinstance(r, BridgeError)]
        self.assertEqual((len(started), len(errors)), (1, 1), results)
        self.assertRegex(str(errors[0]), f"busy: job {started[0]['job_id']}")
        self.assertEqual(len(self.bridge.store._job_ids()), 1)
        self.finished(started[0]["job_id"])

    def test_the_repository_lock_has_its_own_timeout_and_covers_every_checkout(self):
        self.assertGreaterEqual(worktree.LOCK_TIMEOUT_S, worktree.ADD_TIMEOUT_S + evidence.GIT_TIMEOUT_S)
        first = self.bridge._locate_worktree("one", self.repo)
        self.open("helper")
        second = self.bridge._locate_worktree("two", self.tree("helper"))
        self.assertEqual(jobstore.working_dir_key(first.common_dir), jobstore.working_dir_key(second.common_dir))
        entered, release = threading.Event(), threading.Event()

        def slow(*_args):
            entered.set()
            release.wait(30)
            return {}

        with mock.patch.object(worktree, "open_worktree", slow), mock.patch.object(worktree, "LOCK_TIMEOUT_S", 0.3):
            thread = threading.Thread(target=self.bridge._open_worktree, args=(first, False))
            thread.start()
            try:
                self.assertTrue(entered.wait(10))
                with self.assertRaisesRegex(BridgeError, "another call is still creating a worktree"):
                    self.new_bridge()._open_worktree(second, False)
            finally:
                release.set()
                thread.join(30)


class RefusalTests(WorktreeTestCase):
    """E4: every refusal says what to do and leaves no folder, branch or job."""

    def test_names(self):
        for name in ("Upper", "-x", "a_b", "a.b", "a/b", "..", "a b", " a", "a\n", "x" * 41, "con", "nul", "prn", "aux",
                     "com0", "lpt9", 7, None):
            with self.subTest(name=name):
                self.assertRefused("invalid worktree name", name, plan=False)
        for name in ("a", "0", "con1", "com10", "x" * 40, "fix-2"):
            self.assertEqual(worktree.check_name(name), name)

    def test_missing_working_dir_is_not_created(self):
        missing = os.path.join(self.tmp, "work", "missing")
        self.assertRefused("does not exist.*existing project directory", working_dir=missing)
        self.assertFalse(os.path.exists(missing))

    def test_directory_outside_any_repository(self):
        plain = self.workdir("plain")
        self.assertRefused("not in a Git repository. Run git init", working_dir=plain)
        self.assertEqual(os.listdir(plain), [])
        self.assertFalse(os.path.exists(plain + ".worktrees"))

    def test_repository_without_commits(self):
        empty = self.workdir("empty")
        git(empty, "init", "-q")
        self.assertRefused("no commits yet.*Commit the project first", working_dir=empty)
        self.assertFalse(os.path.exists(empty + ".worktrees"))

    def test_no_git_exe(self):
        real = workers._which_exe
        with mock.patch.object(workers, "_which_exe", lambda name: None if name == "git.exe" else real(name)):
            self.assertRefused("needs git.exe.*Install Git")

    def test_changed_or_staged_tracked_files_block_the_creation_only(self):
        self.commit({f"f{i:02}.txt": "x" for i in range(12)})
        self.open("old")
        self.put(self.repo, {"app.txt": "changed\n"})
        self.assertRefused("uncommitted changes.*: app.txt. Commit or stash")
        git(self.repo, "add", "app.txt")
        self.assertRefused("uncommitted changes.*: app.txt. Commit or stash")
        self.assertRefused("uncommitted changes.*: app.txt", working_dir=os.path.join(self.repo, "sub"), plan=False)
        self.assertFalse(self.open("old")["created"])       # reuse is not blocked
        git(self.repo, "reset", "-q", "--hard")
        for i in range(12):
            os.remove(os.path.join(self.repo, f"f{i:02}.txt"))
        message = self.assertRefused("uncommitted changes", plan=False)
        self.assertIn("f09.txt (+2 more)", message)
        self.assertNotIn("f10.txt", message)

    def test_submodules(self):
        library = self.workdir("library")
        git(library, "init", "-q")
        self.commit({"lib.txt": "x"}, library)
        git(self.repo, "submodule", "add", "-q", library, "vendor")
        git(self.repo, "commit", "-q", "-m", "submodule")
        self.assertRefused("uses submodules.*without worktree")
        self.assertRefused("inside a Git submodule.*without worktree", working_dir=os.path.join(self.repo, "vendor"))

    def test_working_dir_that_is_not_in_head(self):
        for name in ("scratch", "node_modules"):
            self.put(self.repo, {f"{name}/x.txt": "x"})
            self.assertRefused("is not in the last commit.*Commit it", working_dir=os.path.join(self.repo, name))

    def test_folder_that_is_not_the_registered_worktree(self):
        for files in ({}, {"keep.txt": "mine"}):
            os.makedirs(self.tree("one"), exist_ok=True)
            self.put(self.tree("one"), files)
            self.assertRefused("exists but is not a worktree of this repository.*move it away")
            self.assertEqual(os.listdir(self.tree("one")), list(files))

    def test_branch_without_a_worktree(self):
        git(self.repo, "branch", "worker/one")
        message = self.assertRefused("branch worker/one exists but has no worktree")
        self.assertIn(f'git -C "{self.repo}" worktree add "{self.tree("one")}" worker/one', message)

    def test_locked_worktree(self):
        self.open("one")
        git(self.repo, "worktree", "lock", "--reason", "on a stick", self.tree("one"))
        self.assertRefused(r"is locked \(on a stick\).*worktree unlock")

    def test_worktree_on_another_branch_or_detached(self):
        self.open("one")
        git(self.tree("one"), "switch", "-q", "-c", "elsewhere")
        self.assertRefused("is on elsewhere, not on worker/one.*switch worker/one")
        git(self.tree("one"), "switch", "-q", "--detach")
        self.assertRefused("is on a detached HEAD, not on worker/one")

    def test_registered_worktree_whose_folder_is_gone(self):
        self.open("one")
        shutil.rmtree(self.tree("one"), onexc=_writable_and_retry)
        self.assertRefused("is gone, but Git still lists it.*worktree prune")

    def test_worktree_whose_top_level_is_not_the_expected_path(self):
        self.open("one")
        sub = os.path.join(self.tree("one"), "sub")
        git(sub, "init", "-q")
        self.assertRefused("does not belong to the worktree", working_dir=os.path.join(self.repo, "sub"))
        os.remove(os.path.join(self.tree("one"), ".git"))
        self.assertRefused("does not belong to the worktree")

    def test_subdirectory_that_the_worktree_does_not_have(self):
        self.open("one")
        self.commit({"later/x.txt": "x"})
        self.assertRefused("has no directory 'later'", working_dir=os.path.join(self.repo, "later"))

    def test_continue_session_for_a_worktree_that_does_not_exist(self):
        self.assertRefused("continue_session=False", continue_session=True)
        key = bridgecore.normalize_path(self.tree("one"))
        jobstore.write_json_atomic(self.sessions_file, {"antigravity": {key: "stale"}})     # an earlier worktree's
        self.assertRefused("no worktree 'one' yet.*continue_session=False", continue_session=True)
        self.assertRefused("no worktree 'one' yet", continue_session=True, conversation_id="known", plan=False)

    def test_location_that_overlaps_the_job_store_or_the_checkout(self):
        self.bridge = bridgecore.Bridge(**dict(self.bridge_args(), store_root=os.path.join(self.tree("one"), "store")))
        self.assertRefused("overlaps the bridge job store")
        self.bridge = self.new_bridge()
        self.open("two")
        self.assertRefused("overlaps the checkout.*Pass the project path", "two", working_dir=self.tree("two"))

    def test_active_job_on_a_directory_that_would_contain_the_worktree(self):
        with mock.patch.object(bridgecore.runner, "start_runner", return_value={}):
            owner = self.bridge.execute("antigravity", "Long.", os.path.dirname(self.repo))["job_id"]
        self.assertRefused(f"cannot be created: job {owner} is still active", plan=False)
        self.assertRefused(owner)

    def test_other_invalid_arguments_are_found_before_the_worktree_is_created(self):
        self.assertRefused("invalid conversation_id", conversation_id="--mode")
        self.assertRefused("timeout_seconds", timeout_seconds=0)
        self.assertRefused("not found on PATH", checks=["no-such-program-anywhere"], plan=False)
        self.assertRefused("use_sandbox", use_sandbox=True, plan=False)
        self.bridge.worker_path = os.path.join(self.tmp, "missing.exe")
        self.assertRefused("executable not found")

    def test_a_call_that_fails_after_the_creation_says_that_the_worktree_stays(self):
        with (mock.patch.object(bridgecore, "snapshot_limit_mb", return_value=0.000001),
              self.assertRaisesRegex(BridgeError, r"would copy(.|\n)*was already created and is kept")):
            self.bridge.plan("antigravity", "Analyse.", self.repo, worktree="one")
        self.assertFalse(self.open("one")["created"])


class IdentityTests(WorktreeTestCase):
    """A folder at the right path is reused only when it is the worktree Git has registered there."""

    def replace_one(self):
        self.open("one")
        shutil.rmtree(self.tree("one"), onexc=_writable_and_retry)

    def assertForeign(self):
        self.put(self.tree("one"), {"keep.txt": "mine"})
        head = git(self.tree("one"), "symbolic-ref", "HEAD")
        self.assertRefused("does not belong to the worktree|not on worker/one")
        self.assertRefused("does not belong to the worktree|not on worker/one", continue_session=True,
                           conversation_id="known")
        self.assertEqual((self.read(self.tree("one"), "keep.txt"), git(self.tree("one"), "symbolic-ref", "HEAD")),
                         ("mine", head))

    def test_a_new_repository_in_its_place(self):
        self.replace_one()
        os.makedirs(self.tree("one"))
        git(self.tree("one"), "init", "-q", "-b", "worker/one")
        self.assertForeign()
        self.commit({"app.txt": "foreign\n"}, self.tree("one"))
        self.assertForeign()

    def test_a_clone_in_its_place(self):
        self.replace_one()
        git(self.repo, "clone", "-q", "-b", "worker/one", self.repo, self.tree("one"))
        self.assertForeign()

    def test_a_worktree_of_another_repository_in_its_place(self):
        self.replace_one()
        other = os.path.join(self.tmp, "work", "other")
        shutil.copytree(WorktreeTestCase._template.name, other)
        git(other, "worktree", "add", "-q", "-b", "worker/one", self.tree("one"))
        self.assertForeign()

    def test_a_copy_of_another_worktree_in_its_place(self):
        self.replace_one()
        self.open("two")
        shutil.copytree(self.tree("two"), self.tree("one"))
        self.assertForeign()
        git(self.tree("two"), "symbolic-ref", "HEAD", "refs/heads/worker/one")      # the branch alone proves nothing
        self.assertForeign()

    def test_the_branch_is_asked_from_inside_the_worktree(self):
        self.open("one")
        listed = worktree._worktrees(self.repo, time.monotonic() + 10)
        git(self.tree("one"), "switch", "-q", "-c", "elsewhere")
        with mock.patch.object(worktree, "_worktrees", return_value=listed):
            self.assertRefused("not on worker/one", plan=False)

    def test_a_worktree_configured_for_another_top_level(self):
        self.open("one")
        git(self.repo, "config", "extensions.worktreeConfig", "true")
        git(self.tree("one"), "config", "--worktree", "core.worktree", os.path.dirname(self.tree("one")))
        self.assertRefused("does not belong to the worktree", plan=False)

    def test_a_worktree_with_relative_links_is_reused(self):
        git(self.repo, "config", "worktree.useRelativePaths", "true")
        self.open("one")
        self.assertFalse(self.open("one")["created"])
        self.assertFalse(self.open("one", os.path.join(self.repo, "sub"))["created"])


class SparseCheckoutTests(WorktreeTestCase):
    def setUp(self):
        super().setUp()
        self.commit({"other/o.txt": "o\n"})
        git(self.repo, "sparse-checkout", "set", "other")
        self.sub = os.path.join(self.repo, "sub")

    def test_working_dir_outside_the_patterns_is_refused_before_the_creation(self):
        self.put(self.sub, {"left.log": "x"})               # keeps the folder alive
        self.assertRefused("sparse checkout.*sparse-checkout add", working_dir=self.sub)
        self.put(self.sub, {"mod.txt": "mod\n"})            # put back by hand: Git no longer marks it as skipped
        self.assertRefused("sparse checkout", working_dir=self.sub)
        git(self.repo, "sparse-checkout", "add", "sub")
        self.assertTrue(self.open("one", self.sub)["created"])

    def test_directories_inside_the_patterns_and_a_disabled_sparse_checkout_work(self):
        self.assertTrue(self.open("one", os.path.join(self.repo, "other"))["created"])
        self.assertTrue(self.open("two")["created"])
        git(self.repo, "sparse-checkout", "disable")        # Git keeps the old patterns on disk
        self.assertTrue(self.open("three", self.sub)["created"])


class AfterCreationTests(WorktreeTestCase):
    """Something goes wrong once the worktree exists: the error says so and how to clear it."""

    def assertKept(self, error, incomplete):
        message = str(error)
        self.assertIn(f"The worktree '{self.tree('one')}' (branch worker/one) was already created and is kept",
                      message)
        self.assertEqual("may be incomplete" in message, incomplete)
        commands = [shlex.split(line.replace("\\", "/")) for line in message.splitlines() if line.startswith("  git ")]
        self.assertEqual([command[3] for command in commands], ["worktree", "branch"])
        for command in commands:
            git(self.tmp, *command[1:])
        self.assertFalse(os.path.exists(self.tree("one")))
        self.assertTrue(self.open("one")["created"])

    def after_git(self, action):
        """Runs action between the end of git worktree add and the checks that follow it."""
        real = worktree._create

        def create(*args, **kwargs):
            real(*args, **kwargs)
            action()

        return mock.patch.object(worktree, "_create", create)

    def test_a_directory_that_is_missing_from_the_new_worktree(self):
        gone = lambda: shutil.rmtree(os.path.join(self.tree("one"), "sub"))     # noqa: E731
        with self.after_git(gone), self.assertRaises(BridgeError) as caught:
            self.start_only("one", os.path.join(self.repo, "sub"))
        self.assertEqual(self.bridge.store._job_ids(), [])
        self.assertIn("the new worktree has no directory", str(caught.exception))
        self.assertNotIn("Bring its branch up to date", str(caught.exception))
        self.assertKept(caught.exception, incomplete=True)

    def test_a_plan_on_a_parent_directory_that_removed_the_new_files(self):
        parent, backup = os.path.dirname(self.repo), os.path.join(self.tmp, "backup")
        snapshot = bridgecore.DirectorySnapshot(parent, backup)
        os.makedirs(self.repo + ".worktrees")       # so that only the files disappear
        with self.after_git(snapshot.rollback), self.assertRaises(BridgeError) as caught:
            self.start_only("one")
        self.assertEqual(self.bridge.store._job_ids(), [])
        self.assertIn("was already created and is kept", str(caught.exception))
        self.assertIn("may be incomplete", str(caught.exception))

    def test_deleted_tracked_files_count_as_damage_and_modified_ones_do_not(self):
        with self.after_git(lambda: self.put(self.tree("two"), {"app.txt": "changed\n"})):
            self.assertTrue(self.open("two")["created"])
        with self.after_git(lambda: os.remove(os.path.join(self.tree("one"), "app.txt"))):
            with self.assertRaisesRegex(BridgeError, "tracked files.*missing.*app.txt") as caught:
                self.open("one")
        self.assertKept(caught.exception, incomplete=True)

    def test_a_job_that_started_on_a_parent_directory_meanwhile(self):
        owner = []

        def other():
            owner.append(self.new_bridge().execute("claude", "Long.", os.path.dirname(self.repo))["job_id"])

        with self.after_git(other), self.assertRaises(BridgeError) as caught:
            self.start_only("one")
        self.assertIn(owner[0], str(caught.exception))
        self.assertEqual(self.bridge.store._job_ids(), owner)
        with mock.patch.object(self.bridge.store, "lock_owner", return_value=None):
            self.assertKept(caught.exception, incomplete=True)

    def unsettled_plan(self, call_number):
        """An overlapping plan that shows up at the given check made while the new worktree exists."""
        calls = []

        def settle_plans(directory=None):
            if os.path.isdir(self.tree("one")):
                calls.append(directory)
            return ["f" * 32] if len(calls) == call_number else []

        return mock.patch.object(self.bridge, "settle_plans", side_effect=settle_plans)

    def test_an_unsettled_plan_found_after_the_creation(self):
        with (self.unsettled_plan(1) as settle,
              self.assertRaisesRegex(BridgeError, "plan job " + "f" * 32) as caught):
            self.start_only("one")
        self.assertEqual(settle.call_args.args, (self.tree("one"),))
        self.assertKept(caught.exception, incomplete=True)

    def test_an_unsettled_plan_found_before_the_job_is_created(self):
        for call in (self.bridge.execute, self.bridge.plan):
            with (self.subTest(call=call.__name__),
                  self.unsettled_plan(2),
                  self.assertRaisesRegex(BridgeError, "plan job " + "f" * 32) as caught):
                call("antigravity", "x", self.repo, worktree="one")
            self.assertKept(caught.exception, incomplete=False)
            git(self.repo, "worktree", "remove", self.tree("one"))
            git(self.repo, "branch", "-d", "worker/one")

    def test_a_busy_directory_found_by_the_plan(self):
        with (mock.patch.object(self.bridge.store, "lock_owner", side_effect=[None, None, "e" * 32]),
              self.assertRaisesRegex(BridgeError, "is busy: job " + "e" * 32) as caught):
            self.bridge.plan("antigravity", "x", self.repo, worktree="one")
        self.assertKept(caught.exception, incomplete=False)

    def test_a_job_store_error_in_the_plan(self):
        errors = [None, None, jobstore.JobStoreError("store trouble")]
        with (mock.patch.object(self.bridge.store, "lock_owner", side_effect=errors),
              self.assertRaisesRegex(BridgeError, "store trouble") as caught):
            self.bridge.plan("antigravity", "x", self.repo, worktree="one")
        self.assertKept(caught.exception, incomplete=False)

    def test_a_job_that_used_the_directory_during_the_snapshot(self):
        with (mock.patch.object(self.bridge, "_jobs_created_since", return_value="e" * 32),
              self.assertRaisesRegex(BridgeError, "while it was being snapshotted") as caught):
            self.bridge.plan("antigravity", "x", self.repo, worktree="one")
        self.assertKept(caught.exception, incomplete=False)

    def test_a_runner_that_does_not_start(self):
        broken = mock.patch.object(bridgecore.runner, "start_runner", side_effect=OSError("no runner"))
        for call in (self.bridge.execute, self.bridge.plan):
            with (self.subTest(call=call.__name__), broken,
                  self.assertRaisesRegex(BridgeError, "runner could not be started: no runner") as caught):
                call("antigravity", "x", self.repo, worktree="one")
            self.assertKept(caught.exception, incomplete=False)
            with broken, self.assertRaises(BridgeError) as reused:
                call("antigravity", "x", self.repo, worktree="one")
            self.assertNotIn("already created", str(reused.exception))
            git(self.repo, "worktree", "remove", self.tree("one"))
            git(self.repo, "branch", "-d", "worker/one")

    def test_reuse_reports_missing_tracked_files_and_goes_on(self):
        self.commit({"a.txt": "a", "b.txt": "b"})
        self.assertNotIn("tracked files missing", bridgecore.format_started(self.start_only("two")))
        self.open("one")
        self.assertNotIn("tracked files missing", bridgecore._worktree_line(self.open("one")))
        for name in ("a.txt", "b.txt", "sub/mod.txt"):
            os.remove(os.path.join(self.tree("one"), name))
        started = self.start_only("one")
        self.assertIn("| 0 commits behind main | 3 tracked files missing\n", bridgecore.format_started(started))


class CheckProgramTests(WorktreeTestCase):
    """A bare check name never resolves to a program of the project, whichever checkout holds it."""

    def tool(self, directory, text):
        os.makedirs(directory, exist_ok=True)
        self.write(directory, "tool_70293.cmd", f"@echo {text}\n")
        return directory

    def path(self, *entries):
        system = [entry for entry in os.environ["PATH"].split(os.pathsep) if entry]
        return mock.patch.dict(os.environ, {"PATH": os.pathsep.join([*entries, *system])})

    def test_programs_of_the_main_and_of_the_source_checkout_are_refused_before_the_creation(self):
        other = os.path.join(self.tmp, "work", "other")
        git(self.repo, "worktree", "add", "-q", "-b", "feature", other)
        main_bin = self.tool(os.path.join(self.repo, "node_modules", "bin"), "main")
        other_bin = self.tool(os.path.join(other, "node_modules", "bin"), "other")
        link = os.path.join(self.tmp, "link")
        subprocess.run(["cmd", "/c", "mklink", "/J", link, main_bin], check=True, capture_output=True)
        for entry, source in ((main_bin, self.repo), (main_bin, os.path.join(self.repo, "sub")), (link, self.repo),
                              (main_bin, other), (other_bin, other)):
            with self.subTest(entry=entry, source=source), self.path(entry):
                self.assertRefused("unknown check program", working_dir=source, checks=["tool_70293"], plan=False)
        os.rmdir(link)

    def test_the_runner_applies_the_same_rule_when_the_check_runs(self):
        inside = os.path.join(self.repo, "node_modules", "bin")
        os.makedirs(inside)
        outside = self.tool(os.path.join(self.tmp, "tools"), "outside")
        # Not there when the call is checked: the Worker puts it into the main checkout.
        self.configure(fs_actions=[{"op": "write", "path": os.path.join(inside, "tool_70293.cmd"),
                                    "content": "@echo main\r\n"}])
        with self.path(inside, outside):
            view = self.run_job(self.repo, worktree="one", checks=["tool_70293"])
        self.assertTrue(os.path.isfile(os.path.join(inside, "tool_70293.cmd")))
        self.assertEqual((view["checks"]["items"][0]["outcome"], view["checks"]["items"][0]["tail"]),
                         ("passed", ["outside"]))

    def test_the_runner_validates_the_checkouts_of_the_request(self):
        job_dir = self.start_only("one")["job_dir"]
        path = os.path.join(job_dir, "request.json")
        request = jobstore.read_json(path)
        self.assertEqual(request["worktree"]["checkouts"], [self.repo])
        self.assertEqual(runner.load_request(job_dir)["checkouts"], [self.repo])
        inside = self.tool(os.path.join(self.repo, "node_modules", "bin"), "main")
        jobstore.write_json_atomic(path, dict(request, checks=["tool_70293"]))
        with self.path(inside), self.assertRaisesRegex(runner.RequestError, "unknown check program"):
            runner.load_request(job_dir)
        good = request["worktree"]
        for bad in ("one", [], {k: v for k, v in good.items() if k != "checkouts"},
                    *(dict(good, checkouts=value) for value in
                      (None, self.repo, [], ["project"], [self.repo, "..\\project"], [7], [self.repo + "\0"]))):
            with self.subTest(bad=bad):
                jobstore.write_json_atomic(path, dict(request, worktree=bad))
                with self.assertRaisesRegex(runner.RequestError, "worktree"):
                    runner.load_request(job_dir)
        jobstore.write_json_atomic(path, {k: v for k, v in request.items() if k != "worktree"})
        self.assertEqual(runner.load_request(job_dir)["checkouts"], [])


class MissingFilesTests(WorktreeTestCase):
    def test_e5_untracked_and_ignored_files_are_listed_and_do_not_block(self):
        self.put(self.repo, {".env": "KEY=1", "node_modules/a/b.js": "x", "draft.txt": "x",
                             **{f"sub/deep/{i:02}.log": "x" for i in range(12)}, **{f"sub/{i}.log": "x" for i in range(9)}})
        started = self.start_only("one")
        missing = started["worktree"]["missing"]
        self.assertEqual(missing["names"][:3], [".env", "draft.txt", "node_modules/"])
        self.assertEqual((missing["count"], len(missing["names"])), (13, 10))
        text = bridgecore.format_started(started)
        self.assertIn("- **Not in the worktree** (13 untracked or ignored): .env, draft.txt, node_modules/, ", text)
        self.assertIn("(+3 more)", text)
        for name in (".env", "node_modules", "draft.txt"):
            self.assertFalse(os.path.lexists(os.path.join(self.tree("one"), name)))

    def test_nothing_is_listed_when_nothing_is_missing(self):
        self.assertNotIn("Not in the worktree", bridgecore.format_started(self.start_only("one")))

    def test_a_plan_lists_them_too(self):
        self.put(self.repo, {".env": "KEY=1"})
        text = bridgecore.format_plan(self.bridge.plan("antigravity", "Analyse.", self.repo, worktree="one"))
        self.assertIn("- **Worktree**: `one` (created) | worker/one | base ", text)
        self.assertIn("- **Not in the worktree** (1 untracked or ignored): .env\n", text)


class WorktreeSessionTests(WorktreeTestCase):
    def test_e6_plan_execute_and_rework_share_the_session_and_a_new_worktree_has_none(self):
        for worker in workers.VALID_WORKERS:
            with self.subTest(worker=worker):
                name, session = f"s-{worker}", f"{worker}-session"
                self.configure(new_conversation_id=session)
                plan = self.bridge.plan(worker, "Analyse.", self.repo, worktree=name)
                self.assertIn("[GIT WORKTREE]", self.read(plan["job_dir"], "prompt.txt"))
                for task in ("Do it.", "Fix it."):
                    view = self.run_job(self.repo, task=task, worker=worker, worktree=name, continue_session=True)
                    self.assertEqual((self.record()["conversation"], view["state"]), (session, "SUCCEEDED"))
                    self.assertTrue(self.read(view["job_dir"], "prompt.txt").startswith(
                        bridgecore.WORKER_CONTINUE_PROMPT + "[GIT WORKTREE]"))
                self.assertEqual(self.sessions()[worker], {bridgecore.normalize_path(self.tree(name)): session})

                git(self.repo, "worktree", "remove", self.tree(name))
                git(self.repo, "branch", "-d", f"worker/{name}")
                self.assertRefused("no worktree", name, worker=worker, continue_session=True,
                                   plan=False)
                started = self.start_only(name, worker=worker)
                self.assertEqual((started["conversation_id"], started["worktree"]["created"]), (None, True))
                self.assertNotIn(worker, self.sessions())
                with self.assertRaisesRegex(BridgeError, "No existing"):
                    self.start_only(name, worker=worker, continue_session=True)

    def test_e6_a_finished_job_nobody_polled_cannot_bring_the_old_session_back(self):
        self.configure(new_conversation_id="old")
        job_id = self.bridge.execute("antigravity", "Do it.", os.path.join(self.repo, "sub"), worktree="one")["job_id"]
        self.assertTrue(base.wait_for(lambda: self.bridge.store.get_status(job_id)["state"] != "RUNNING"))
        self.assertEqual(self.sessions(), {})
        git(self.repo, "worktree", "remove", self.tree("one"))
        git(self.repo, "branch", "-d", "worker/one")
        self.open("one")
        self.bridge.poll(job_id)
        self.assertEqual(self.sessions(), {})

    def test_only_sessions_at_or_below_the_new_worktree_are_dropped(self):
        kept = {bridgecore.normalize_path(path): "keep" for path in (self.repo, self.tree("one-more"))}
        dropped = {bridgecore.normalize_path(path): "drop"
                   for path in (self.tree("one"), os.path.join(self.tree("one"), "sub"))}
        jobstore.write_json_atomic(self.sessions_file, {"codex": {**kept, **dropped}, "claude": dict(kept)})
        self.open("one")
        self.assertEqual(self.sessions(), {"codex": kept, "claude": kept})
        jobstore.write_json_atomic(self.sessions_file, {"codex": dropped})
        self.open("one")        # reuse keeps them
        self.assertEqual(self.sessions(), {"codex": dropped})


class WorktreePlanTests(WorktreeTestCase):
    def test_e7_a_plan_that_writes_in_the_worktree_is_rolled_back(self):
        self.configure(fs_actions=[{"op": "write", "path": "made.txt", "content": "x"},
                                   {"op": "write", "path": "app.txt", "content": "spoiled"}])
        view = self.bridge.plan("antigravity", "Analyse.", self.repo, worktree="one")
        self.assertEqual((view["rollback"]["created"], view["rollback"]["modified"]), (["made.txt"], ["app.txt"]))
        self.assertEqual(git(self.tree("one"), "status", "--porcelain"), "")
        self.assertEqual(os.path.normcase(self.record()["cwd"]), os.path.normcase(self.tree("one")))

    def test_e7_a_slow_snapshot_does_not_block_another_worktree(self):
        copying, go_on = threading.Event(), threading.Event()
        real, outcome = bridgecore.DirectorySnapshot, {}

        class Slow(real):
            def _capture(self):
                copying.set()
                go_on.wait(60)
                super()._capture()

        def plan():
            try:
                outcome["view"] = self.new_bridge().plan("antigravity", "Analyse.", self.repo, worktree="slow")
            except BaseException as error:  # reported by the test thread
                outcome["error"] = error

        with mock.patch.object(bridgecore, "DirectorySnapshot", Slow), \
                mock.patch.object(worktree, "LOCK_TIMEOUT_S", 0.5):
            thread = threading.Thread(target=plan)
            thread.start()
            try:
                self.assertTrue(copying.wait(30), outcome)
                self.assertEqual(self.run_job(self.repo, worktree="other")["state"], "SUCCEEDED")
                self.assertTrue(thread.is_alive())
            finally:
                go_on.set()
                thread.join(60)
        self.assertEqual(outcome.get("view", outcome)["state"], "SUCCEEDED")


class FailedCreationTests(WorktreeTestCase):
    def filter(self, smudge):
        """A smudge filter for *.dat: Git runs it while it fills a new worktree."""
        self.commit({"a.dat": "data\n"})
        self.put(self.repo, {".git/info/attributes": "*.dat filter=test\n"})
        git(self.repo, "config", "filter.test.clean", "cat")
        git(self.repo, "config", "filter.test.required", "true")
        git(self.repo, "config", "filter.test.smudge", smudge)

    def test_e8_an_interrupted_creation_is_refused_and_can_be_cleared(self):
        self.filter("sleep 60")
        with (mock.patch.object(worktree, "ADD_TIMEOUT_S", 3.0),
              self.assertRaisesRegex(BridgeError, "left an incomplete worktree") as caught):
            self.start_only("one")
        self.assertIn("worktree unlock", str(caught.exception))
        self.assertEqual(self.bridge.store._job_ids(), [])
        self.assertIn("locked initializing", git(self.repo, "worktree", "list", "--porcelain"))

        message = self.assertRefused("an earlier creation was interrupted")
        git(self.repo, "config", "filter.test.smudge", "cat")
        commands = [shlex.split(line.replace("\\", "/")) for line in message.splitlines() if line.startswith("  git ")]
        self.assertEqual(len(commands), 3)
        for command in commands:
            git(self.tmp, *command[1:])
        self.assertTrue(self.open("one")["created"])

    def test_e8_a_failing_worktree_add_leaves_nothing(self):
        self.filter("false")
        os.makedirs(self.repo + ".worktrees")
        self.assertRefused("git worktree add failed: .*smudge filter.*No worktree was created")
        os.rmdir(self.repo + ".worktrees")
        refs = git(self.repo, "for-each-ref")
        with self.assertRaisesRegex(BridgeError, "No worktree was created"):
            self.start_only("one")
        self.assertEqual(git(self.repo, "for-each-ref"), refs)
        self.assertFalse(os.path.exists(self.repo + ".worktrees"))      # made by this call, so removed again
        git(self.repo, "config", "filter.test.smudge", "cat")
        self.assertTrue(self.open("one")["created"])

    def test_the_branch_is_kept_when_it_no_longer_points_at_its_base(self):
        first = git(self.repo, "rev-parse", "HEAD")
        self.filter(f"git update-ref refs/heads/worker/one {first} && false")
        with self.assertRaisesRegex(BridgeError, "The branch worker/one is still there"):
            self.open("one")
        self.assertEqual(git(self.repo, "rev-parse", "worker/one"), first)

    def test_a_branch_made_by_somebody_else_meanwhile_is_never_deleted(self):
        real = worktree._check_new

        def raced(place, deadline):
            real(place, deadline)
            git(self.repo, "branch", "worker/one")

        with (mock.patch.object(worktree, "_check_new", raced),
              self.assertRaisesRegex(BridgeError, "could not create the branch worker/one")):
            self.open("one")
        self.assertEqual(git(self.repo, "rev-parse", "worker/one"), git(self.repo, "rev-parse", "HEAD"))
        self.assertFalse(os.path.exists(self.tree("one")))


class ReportTests(WorktreeTestCase):
    def check(self, code):
        return f'"{sys.executable}" -c "{code}"'

    def test_e9_checks_run_in_the_worktree_and_the_report_says_how_to_integrate(self):
        self.put(self.repo, {".env": "KEY=1"})
        self.configure(fs_actions=[{"op": "write", "path": "sub/made.txt", "content": "x"}])
        view = self.run_job(self.repo, worktree="one", checks=[
            self.check("import os; print(os.getcwd()); assert os.path.isfile('sub/made.txt')")])
        item = view["checks"]["items"][0]
        self.assertEqual((item["outcome"], os.path.normcase(item["tail"][0])),
                         ("passed", os.path.normcase(self.tree("one"))))
        self.assertEqual(view["changes"]["created"], ["sub/made.txt"])
        base_id = git(self.repo, "rev-parse", "HEAD")[:12]
        text = bridgecore.format_job(view)
        self.assertIn(f"- **Worktree**: `one` (created) | worker/one | base {base_id}\n", text)
        self.assertIn("- **Checks Caution**: the checks ran in the worktree; a package installed in editable mode", text)
        self.assertIn("- **Integration**: the bridge committed and merged nothing. Review with "
                      f"`git -C \"{self.tree('one')}\" status` and `git -C \"{self.tree('one')}\" diff {base_id}`, "
                      "commit there, then merge worker/one\n", text)
        self.assertIn(f"`git -C \"{self.repo}\" status` in the main checkout too\n", text)
        self.assertLess(text.index("**Integration**"), text.index("#### Worker Response"))
        self.assertNotIn("Worktree Warning", text)
        self.assertNotIn("Not in the worktree", text)       # every check passed

    def test_e9_reuse_reports_distance_and_a_failed_check_repeats_the_missing_files(self):
        first = git(self.repo, "rev-parse", "HEAD")
        self.open("one")
        self.commit({"app.txt": "newer\n"})
        self.commit({"app.txt": "newest\n"})
        self.put(self.repo, {".env": "KEY=1", "seen.log": "x"})
        self.put(self.tree("one"), {"seen.log": "x"})
        self.configure(duration=2)
        started = self.bridge.execute("antigravity", "Do it.", self.repo, worktree="one",
                                      checks=[self.check("raise SystemExit(1)")])
        line = f"- **Worktree**: `one` (reused) | worker/one | base {first[:12]} | 2 commits behind main\n"
        text = bridgecore.format_started(started)
        self.assertIn(line, text)
        self.assertNotIn("Not in the worktree", text)
        self.assertIn(line, bridgecore.format_job(self.bridge.poll(started["job_id"])))
        text = bridgecore.format_job(self.finished(started["job_id"]))
        self.assertIn(line, text)
        self.assertIn("- **Not in the worktree** (1 untracked or ignored): .env\n", text)

    def test_e9_a_commit_and_a_branch_switch_by_the_worker_are_warnings(self):
        write = {"op": "write", "path": "made.txt", "content": "x"}
        self.configure(fs_actions=[write, {"op": "git", "args": ["add", "-A"]},
                                   {"op": "git", "args": ["commit", "-q", "-m", "by the Worker"]}])
        text = bridgecore.format_job(self.run_job(self.repo, worktree="one"))
        self.assertIn("- **Worktree Warning**: HEAD of the worktree moved", text)
        self.assertNotIn("branch of the worktree was switched", text)
        self.configure(fs_actions=[{"op": "git", "args": ["switch", "-q", "-c", "own-idea"]}])
        text = bridgecore.format_job(self.run_job(self.repo, worktree="two"))
        self.assertIn("- **Worktree Warning**: the branch of the worktree was switched", text)
        self.assertNotIn("HEAD of the worktree moved", text)

    def test_e9_the_base_of_a_reused_worktree_leaves_out_what_is_already_merged(self):
        self.open("one")
        self.commit({"one.txt": "1"}, self.tree("one"))
        self.assertEqual(self.open("one")["base"], git(self.repo, "rev-parse", "HEAD"))
        git(self.repo, "merge", "-q", "--no-ff", "-m", "merge", "worker/one")
        info = self.open("one")
        self.assertEqual((info["base"], info["behind"]), (git(self.tree("one"), "rev-parse", "HEAD"), 1))

    def test_e10_the_ledger_names_the_project_and_marks_worktree_jobs(self):
        source = os.path.join(self.repo, "sub")
        self.finished(self.bridge.execute("antigravity", "Do it.", source)["job_id"])
        self.finished(self.bridge.execute("antigravity", "Do it.", source, worktree="one")["job_id"])
        path = os.path.join(self.bridge.store.root, "telemetry", "jobs.jsonl")
        plain, tree = telemetry.read_ledger(path)
        self.assertEqual((plain["worktree"], tree["worktree"]), (False, True))
        self.assertEqual((tree["working_dir_name"], tree["working_dir_hash"]), ("sub", plain["working_dir_hash"]))
        self.assertEqual(set(tree), set(telemetry.LEDGER_KEYS))
        with open(path, "r", encoding="utf-8") as f:
            self.assertNotIn("one", [part for part in re.split(r'[\\/"]+', f.read())])

        old = {key: value for key, value in plain.items() if key != "worktree"}
        old["job_id"] = "0" * 32
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(old) + "\n")
        self.assertEqual(self.bridge.stats()["antigravity"]["jobs"], 3)


class InterfaceTests(WorktreeTestCase):
    def test_tools_take_the_worktree_name(self):
        self.put(self.repo, {".env": "KEY=1"})
        with mock.patch.object(server, "bridge", self.bridge):
            text = anyio.run(server.worker_plan, "antigravity", "Analyse.", self.repo, False, "", 300, "", "", "one")
            self.assertIn("- **Worktree**: `one` (created) | worker/one", text)
            text = server.worker_execute("antigravity", "Do it.", self.repo, continue_session=True, worktree="one")
            self.assertIn("- **Worktree**: `one` (reused) | worker/one", text)
            self.assertIn("`fake-new-conversation` (resuming)", text)
            self.assertTrue(server.worker_execute("antigravity", "x", self.repo, worktree="NO").startswith(
                "[ERROR]: invalid worktree name"))
            self.finished(base.JOB_ID_RE.search(text).group(1))

    def test_cli_takes_the_worktree_name(self):
        def cli(*argv):
            out = io.StringIO()
            with mock.patch.object(bridgecore, "Bridge", return_value=self.bridge), contextlib.redirect_stdout(out):
                return bridge_cli.main(["--worker", "antigravity", "--dir", self.repo, *argv]), out.getvalue()

        code, out = cli("--worktree", "one", "--plan", "Analyse")
        self.assertEqual(code, 0, out)
        self.assertIn("`one` (created)", out)
        code, out = cli("--worktree", "one", "-c", "Do it")
        self.assertEqual(code, 0, out)
        self.assertIn("`one` (reused)", out)
        self.assertIn("**Integration**", out)


class RemovalTests(WorktreeTestCase):
    """E11: the four commands of the README, as they are written there."""

    def commands(self, name):
        with open(README, "r", encoding="utf-8") as f:
            section = f.read().split("### Parallel jobs with Git worktrees")[1].split("\n### ")[0]
        lines = re.search(r"```powershell\n(.*?)```", section, re.DOTALL).group(1).strip().splitlines()
        self.assertEqual(len(lines), 4)
        self.assertNotIn("--force", "".join(lines))
        return [shlex.split(line.replace("\\", "/").replace("<worktree>", self.tree(name).replace("\\", "/"))
                            .replace("<name>", name)) for line in lines]

    def run_line(self, command):
        self.assertEqual(command[0], "git")
        return git(self.repo, *command[1:], ok=False)

    def test_e11_uncommitted_and_unmerged_work_is_not_lost_and_ignored_files_are(self):
        self.open("one")
        tree = self.tree("one")
        _, status, remove, delete = self.commands("one")
        self.put(tree, {".env": "KEY=1", "app.txt": "changed\n", "new.txt": "x"})

        listed = self.run_line(status).stdout.splitlines()
        self.assertEqual({line[-7:] for line in listed}, {"app.txt", "new.txt", "!! .env"})
        self.assertNotEqual(self.run_line(remove).returncode, 0)            # uncommitted work
        self.assertEqual(self.read(tree, "app.txt"), "changed\n")
        self.assertNotEqual(self.run_line(delete).returncode, 0)            # branch still checked out

        tip = self.commit({"app.txt": "changed\n"}, tree)
        self.assertEqual(self.run_line(status).stdout.strip(), "!! .env")
        self.assertEqual(self.run_line(remove).returncode, 0)               # .env goes without a warning
        self.assertFalse(os.path.exists(tree))
        self.assertNotEqual(self.run_line(delete).returncode, 0)            # not merged
        self.assertEqual(git(self.repo, "rev-parse", "worker/one"), tip)

        git(self.repo, "merge", "-q", "worker/one")
        self.assertEqual(self.run_line(delete).returncode, 0)
        self.assertEqual(self.read(self.repo, "app.txt"), "changed\n")
        self.assertTrue(self.open("one")["created"])

    def test_e11_the_first_command_lists_a_job_that_still_runs_there(self):
        job_id = self.start_only("one")["job_id"]
        command = self.commands("one")[0]
        self.assertEqual((command[0], command[1]), ("python", "<kit>/bridge/bridge.py"))
        for directory, expected in ((self.tree("one"), True), (self.tree("two"), False)):
            out = io.StringIO()
            argv = [part.replace(self.tree("one").replace("\\", "/"), directory) for part in command[2:]]
            with mock.patch.object(bridgecore, "Bridge", return_value=self.bridge), contextlib.redirect_stdout(out):
                self.assertEqual(bridge_cli.main(argv), 0)
            self.assertEqual(job_id in out.getvalue(), expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
