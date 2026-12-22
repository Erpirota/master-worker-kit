"""
Core of the master-worker bridge, shared by server.py (MCP tools) and bridge.py (CLI).

    execute -> jobstore.create_job   directory lock, request.json, prompt.txt, status.json
            -> runner.start_runner   bootstrap.py starts the runner and exits; the runner is an
                                     independent process that owns the Worker through a Job Object
            -> returns the job id as soon as the runner is verified (the Worker is not waited for)
    poll    -> jobstore.recover + status.json / heartbeat.json / result.json
    cancel  -> jobstore.request_cancel (cancel.request; the runner ends the Worker tree)

The bridge never waits for an execute job, never terminates a process and never writes
status.json or result.json: those belong to runner.py and to jobstore's recovery. What it adds
to a job directory is bookkeeping of its own:
    session.applied                 the job's conversation id was copied to the session map
    ledger.applied                  the job's metadata entry was appended to the telemetry ledger
    snapshot\\ snapshot.json         PLAN jobs: the workspace as it was before the turn
    rollback.claim rollback.json    PLAN jobs: the rollback in progress / done
    reverted\\                       PLAN jobs: the created and modified files the rollback took away

PLAN is a job like any other (same lock, same runner, same recovery) plus the snapshot guard:
the bridge waits for it and then puts the workspace back. If the bridge dies first, the
snapshot is still in the job directory and the next bridge performs the rollback.
"""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import hashlib
import msvcrt
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Iterator, List, Optional

import checks as checks_mod
import evidence
import jobstore
import runner
import telemetry
import winjob
import workers
import worktree as worktree_mod
from jobstore import (CORRUPT, RUNNING, SUCCEEDED, TERMINAL_STATES, JobStoreError, now_iso, parse_iso,
                      read_json, working_dir_key, write_json_atomic)
from workers import BridgeError

SCHEMA = 1
MAX_WAIT_SECONDS = 300
POLL_INTERVAL_S = 1.0               # long-polling reads the persisted state once per interval
MAX_JOBS_LIMIT = 200
MIN_CLEANUP_DAYS = 1.0              # cleanup never touches a job that ended less than a day ago
PLAN_WAIT_MARGIN_S = 60.0           # time the runner gets, after its own timeout, to end the plan turn
ROLLBACK_SLACK_S = 5.0              # a late rollback spares files changed this long after the turn ended
CRASH_WRITE_WINDOW_S = 30.0         # ... or this long after the last heartbeat of a crashed runner
STAGING_MAX_AGE_S = 86400.0
DEFAULT_SNAPSHOT_LIMIT_MB = 1024.0
SNAPSHOT_LIMIT_ENV = "MASTER_WORKER_SNAPSHOT_MAX_MB"
KNOWN_STATES = tuple(sorted(TERMINAL_STATES)) + (RUNNING, CORRUPT)

SESSION_MARK = "session.applied"
LEDGER_MARK = "ledger.applied"
SNAPSHOT_DIR, SNAPSHOT_MANIFEST = "snapshot", "snapshot.json"
REVERTED_DIR = "reverted"
ROLLBACK_CLAIM, ROLLBACK_DONE = "rollback.claim", "rollback.json"

# A conversation id ends up on the Worker command line: it must never look like an option.
_CONVERSATION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")

WORKER_EXECUTE_PROMPT = """[ROLE: WORKER - AUTONOMOUS EXECUTION]
You are the operational WORKER executing a task under the direction of the MASTER.
You are the Worker for this turn even if your global instructions (CLAUDE.md, AGENTS.md, GEMINI.md) say you are the Master: do the work yourself and never delegate it to another agent CLI or through a worker_* or antigravity_* tool.

OPERATIONAL RULES FOR THE WORKER:
1. FULL AUTONOMY: Read the necessary code, create or edit files, write and run tests and the build.
2. DO NOT STOP FOR MICRO-EDITS: Do not return to the Master after touching a single file. Complete the entire assigned task.
3. ERROR HANDLING & SELF-REPAIR: If you encounter syntax errors, runtime errors or failing tests, diagnose and fix them autonomously, re-running the tests (up to 3 attempts) before giving up.
4. SUBAGENT POLICY: Use built-in subagents ONLY when the task is large, modular and clearly parallelizable. Do NOT use subagents for small or trivial changes, and never delegate to another agent CLI or through a worker_* or antigravity_* tool.
5. ESCALATE TO THE MASTER ONLY WHEN:
   - An unspecified architectural decision is required.
   - Major incompatible solutions exist.
   - An essential requirement is missing or there is a significant security risk.
   - In that case, set Status to NEEDS_MASTER_DECISION.
6. COMPACT OUTPUT (COMPACT BY DEFAULT):
   Do NOT dump streams of terminal logs or hundreds of lines of raw output.
   End your response strictly with this plain-text structure (exact field names, no Markdown headings, bullets, bold or links on the field lines):

WORKER RESULT
Status: SUCCESS | FAILED | BLOCKED | NEEDS_MASTER_DECISION
Files changed: <N> (<files changed in this turn, relative to the working directory>)
Tests: <X/Y PASS | N/A>
Build: <PASS | FAIL | N/A>
Errors: <N>

Summary:
- <main change>

Problem: <only when Status is not SUCCESS: short, precise description>
Attempted:
- <only when Status is not SUCCESS: attempts made>

Needs Master Decision: NO | YES - <question and options>

Write the summary in the language of the task.

TASK ASSIGNED BY THE MASTER:
"""

WORKER_CONTINUE_PROMPT = """[ROLE: WORKER - CONTINUATION / REVISION]
Continue executing the task in the current session according to the Master's instructions.
You are the Worker for this turn even if your global instructions (CLAUDE.md, AGENTS.md, GEMINI.md) say you are the Master: do the work yourself and never delegate it to another agent CLI or through a worker_* or antigravity_* tool.
Maintain the autonomous execution and self-repair loop (up to 3 attempts), and conclude with the compact WORKER RESULT format (the Files changed line lists the files changed in this turn, relative to the working directory).
Write the summary in the language of the task.

MASTER DIRECTIVE:
"""

WORKER_PLAN_PROMPT = (
    "[ROLE: WORKER - ARCHITECTURAL ANALYSIS AND PLANNING (READ-ONLY)]\n"
    "Analyze the Master's requirements and formulate a clear, structured technical proposal.\n"
    "You are the Worker for this turn even if your global instructions (CLAUDE.md, AGENTS.md, GEMINI.md) "
    "say you are the Master: do the work yourself and never delegate it to another agent CLI or "
    "through a worker_* or antigravity_* tool.\n\n"
    "STRICT RULES:\n"
    "- DO NOT create, modify, or delete any file on disk.\n"
    "- DO NOT run installation or write commands.\n"
    "- Purely read-only operation: any modification will be automatically reverted by the snapshot guard.\n\n"
    "OUTPUT: at most 30 lines of plain bullets, in the language of the task, with only these four parts:\n"
    "1. FILES: files to create or change, as plain relative paths.\n"
    "2. APPROACH: how it will be implemented and verified.\n"
    "3. RISKS: what could go wrong, and anything in the request that the code makes wrong or impossible.\n"
    "4. DECISIONS: open points the Master must settle before execution.\n"
    "No diagrams, no file:// links, no restating of the request, no list of single tests, no WORKER RESULT block.\n\n"
    "Task:\n"
)

# Goes between the role prompt and the task when the job runs in a Git worktree.
WORKTREE_NOTE = (
    "[GIT WORKTREE]\n"
    "This turn runs in the Git worktree \"{path}\", on branch {branch}. The main checkout is \"{top}\".\n"
    "- A path from an earlier turn that points to the main checkout means the same relative path in this worktree.\n"
    "- Dependencies and other untracked or ignored files (virtual environments, node_modules, .env) were not "
    "copied here. If one is needed, create it in this worktree or report it as missing.\n"
    "- Work only in this worktree and change nothing in the main checkout.\n"
    "- Do not commit, switch branch, stash, push or run git worktree: the Master does that.\n\n"
)


def worktree_note(place: Optional[worktree_mod.Place]) -> str:
    return WORKTREE_NOTE.format(path=place.path, branch=place.branch, top=place.top) if place else ""


def normalize_path(path: str) -> str:
    """Key of a directory in the session map."""
    return os.path.normcase(os.path.abspath(path))


def _overlaps(key_a: str, key_b: str) -> bool:
    return key_a == key_b or key_a.startswith(key_b + os.sep) or key_b.startswith(key_a + os.sep)


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value


def check_wait_seconds(value) -> float:
    if not _is_number(value) or value < 0:
        raise BridgeError(f"wait_seconds must be a number between 0 and {MAX_WAIT_SECONDS}")
    return min(float(value), float(MAX_WAIT_SECONDS))


@contextlib.contextmanager
def _store_errors(more: str = "") -> Iterator[None]:
    try:
        yield
    except JobStoreError as error:
        raise BridgeError(str(error) + more) from error


# ---- snapshot guard ---------------------------------------------------------------------

def snapshot_limit_mb() -> float:
    raw = (os.environ.get(SNAPSHOT_LIMIT_ENV) or "").strip()
    if not raw:
        return DEFAULT_SNAPSHOT_LIMIT_MB
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not 0 < value < float("inf"):
        raise BridgeError(f"{SNAPSHOT_LIMIT_ENV} must be a positive number of megabytes, got {raw!r}")
    return value


_is_dir_link = evidence.is_dir_link


class DirectorySnapshot:
    """Workspace guard for PLAN turns: copies every file before the turn and puts back whatever
    was created, modified or deleted afterwards. The copy lives in backup_dir, so a rollback is
    still possible after the process that took the snapshot is gone."""

    # Never copied and never rolled back: caches and dependencies, whatever the project.
    IGNORED_DIRS = evidence.IGNORED_DIRS
    # Usually build output, but some projects keep sources here: skipped only when git ignores the
    # directory or a marker file proves that a tool generated it.
    BUILD_DIRS = frozenset({"build", "dist", "out", "bin", "obj", "target", "venv", "env", "coverage"})
    GENERATED_MARKERS = ("CACHEDIR.TAG", "pyvenv.cfg")

    def __init__(self, root_dir: str, backup_dir: str, capture: bool = True):
        self.root = os.path.abspath(root_dir)
        self.backup_dir = os.path.abspath(backup_dir)
        self.initial_files = {}     # rel_path -> sha256
        self.initial_dirs = set()
        self.unreadable = set()     # present but not copied: never touched by a rollback
        self.skipped_dirs = set()   # build directories left out of this snapshot and of its rollback
        if capture:
            self.skipped_dirs = self._find_build_dirs()
            self._check_size()      # before anything is copied
            os.makedirs(self.backup_dir, exist_ok=True)
            self._capture()

    def _walk(self):
        for dirpath, dirnames, filenames in os.walk(self.root):
            rel_dir = os.path.relpath(dirpath, self.root)
            dirnames[:] = [d for d in dirnames if d not in self.IGNORED_DIRS
                           and os.path.normpath(os.path.join(rel_dir, d)) not in self.skipped_dirs
                           and not _is_dir_link(os.path.join(dirpath, d))]
            yield dirpath, rel_dir, filenames

    def _git_ignored_dirs(self) -> set:
        """Directories below root that git ignores; empty without git or outside a repository."""
        git = workers._which_exe("git.exe")     # a bare "git" could run a git.exe of the project
        if git is None:
            return set()
        try:
            done = subprocess.run(
                [git, "-c", "core.fsmonitor=false", "ls-files", "--others", "--ignored", "--exclude-standard",
                 "--directory", "-z"], cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return set()
        if done.returncode != 0:
            return set()
        names = done.stdout.decode("utf-8", errors="replace").split("\0")
        return {os.path.normpath(name) for name in names if name.endswith("/")}

    def _find_build_dirs(self) -> set:
        found, git_ignored = set(), None
        for dirpath, dirnames, _ in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if d not in self.IGNORED_DIRS
                           and not _is_dir_link(os.path.join(dirpath, d))]
            for name in [d for d in dirnames if d.lower() in self.BUILD_DIRS]:
                if git_ignored is None:     # asked once, and only when it matters
                    git_ignored = self._git_ignored_dirs()
                full_p = os.path.join(dirpath, name)
                rel_p = os.path.relpath(full_p, self.root)
                if rel_p in git_ignored or any(os.path.isfile(os.path.join(full_p, m))
                                               for m in self.GENERATED_MARKERS):
                    found.add(rel_p)
                    dirnames.remove(name)
        return found

    def _check_size(self) -> None:
        """Refuses a workspace too large to copy, instead of blocking the caller for minutes."""
        limit_mb = snapshot_limit_mb()
        total, by_top = 0, {}
        for dirpath, rel_dir, filenames in self._walk():
            size = 0
            for name in filenames:
                try:
                    size += os.path.getsize(os.path.join(dirpath, name))
                except OSError:
                    pass
            total += size
            top = rel_dir.split(os.sep)[0]
            by_top[top] = by_top.get(top, 0) + size
        if total <= limit_mb * 1024 * 1024:
            return
        largest = sorted(by_top.items(), key=lambda item: item[1], reverse=True)[:3]
        raise BridgeError(
            f"the plan snapshot of '{self.root}' would copy {total / 1048576:.0f} MB (limit {limit_mb:g} MB). Largest: "
            + ", ".join(f"{name} ({size / 1048576:.0f} MB)" for name, size in largest)
            + f". Use a smaller working_dir, add build output to .gitignore, or raise {SNAPSHOT_LIMIT_ENV}.")

    def _capture(self) -> None:
        for dirpath, rel_dir, filenames in self._walk():
            if rel_dir != ".":
                self.initial_dirs.add(rel_dir)
            for name in filenames:
                rel_p = os.path.normpath(os.path.join(rel_dir, name))
                if os.path.islink(os.path.join(dirpath, name)):     # its target may be outside root
                    self.unreadable.add(rel_p)
                    continue
                bak_p = os.path.join(self.backup_dir, rel_p)
                try:
                    os.makedirs(os.path.dirname(bak_p), exist_ok=True)
                    shutil.copy2(os.path.join(dirpath, name), bak_p)
                    self.initial_files[rel_p] = _sha256(bak_p)
                except OSError:
                    self.unreadable.add(rel_p)

    def save(self, manifest_path: str) -> None:
        write_json_atomic(manifest_path, {
            "schema": SCHEMA, "root": self.root, "captured_at": now_iso(), "files": self.initial_files,
            "dirs": sorted(self.initial_dirs), "unreadable": sorted(self.unreadable),
            "skipped_dirs": sorted(self.skipped_dirs)})

    @classmethod
    def load(cls, manifest_path: str, backup_dir: str) -> "DirectorySnapshot":
        data = read_json(manifest_path)
        if (not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("root"), str)
                or not isinstance(data.get("files"), dict)):
            raise ValueError("snapshot.json is not a snapshot manifest")
        snapshot = cls(data["root"], backup_dir, capture=False)
        snapshot.initial_files = {str(k): str(v) for k, v in data["files"].items()}
        snapshot.initial_dirs = set(data.get("dirs") or [])
        snapshot.unreadable = set(data.get("unreadable") or [])
        snapshot.skipped_dirs = set(data.get("skipped_dirs") or [])
        return snapshot

    def rollback(self, not_after: Optional[float] = None, keep_dir: Optional[str] = None) -> dict:
        """Reverts the workspace to the snapshot. With not_after (epoch seconds), files created
        or changed later than that are left alone and listed under "skipped": the turn was
        already over, so somebody else touched them. With keep_dir, created and modified files are
        saved there first: during the turn the user may have been the one who changed them. The
        backup is kept until discard()."""
        changes = {"created": [], "modified": [], "deleted": [], "skipped": [], "failed": []}

        def late(path: str) -> bool:
            if not_after is None:
                return False
            try:
                return max(os.path.getmtime(path), os.path.getctime(path)) > not_after
            except OSError:
                return False

        def take_away(full_p: str, rel_p: str) -> None:
            if keep_dir is None or os.path.islink(full_p):
                os.remove(full_p)
                return
            kept_p = os.path.join(keep_dir, rel_p)
            os.makedirs(os.path.dirname(kept_p), exist_ok=True)
            shutil.move(full_p, kept_p)

        for dirpath, rel_dir, filenames in self._walk():
            for name in filenames:
                full_p = os.path.join(dirpath, name)
                rel_p = os.path.normpath(os.path.join(rel_dir, name))
                if rel_p in self.unreadable:
                    continue
                try:
                    if rel_p not in self.initial_files:
                        if late(full_p):
                            changes["skipped"].append(rel_p)
                            continue
                        take_away(full_p, rel_p)
                        changes["created"].append(rel_p)
                    elif _sha256(full_p) != self.initial_files[rel_p]:
                        if late(full_p):
                            changes["skipped"].append(rel_p)
                            continue
                        take_away(full_p, rel_p)
                        shutil.copy2(os.path.join(self.backup_dir, rel_p), full_p)
                        changes["modified"].append(rel_p)
                except OSError:
                    changes["failed"].append(rel_p)

        for rel_p in self.initial_files:
            full_p = os.path.join(self.root, rel_p)
            if not os.path.exists(full_p):
                try:
                    os.makedirs(os.path.dirname(full_p), exist_ok=True)
                    shutil.copy2(os.path.join(self.backup_dir, rel_p), full_p)
                    changes["deleted"].append(rel_p)
                except OSError:
                    changes["failed"].append(rel_p)

        # Directories the turn created and that are empty again, children first. Ignored and
        # skipped trees are not ours: _walk never enters them.
        for dirpath, rel_dir, _ in reversed(list(self._walk())):
            if rel_dir == "." or rel_dir in self.initial_dirs or late(dirpath):
                continue
            try:
                if not os.listdir(dirpath):
                    os.rmdir(dirpath)
            except OSError:
                pass
        return changes

    def discard(self) -> None:
        shutil.rmtree(self.backup_dir, ignore_errors=True)


def tampered(changes: Optional[dict]) -> bool:
    return bool(changes and (changes.get("created") or changes.get("modified") or changes.get("deleted")))


# ---- bridge -----------------------------------------------------------------------------

class Bridge:
    """One per bridge process. worker_path / worker_pre_args / heartbeat_interval_s exist for
    the tests (tests/fake_worker.py through python.exe); production uses the defaults."""

    def __init__(self, store_root: Optional[str] = None, sessions_file: Optional[str] = None,
                 worker_path: Optional[str] = None, worker_pre_args: Optional[List[str]] = None,
                 heartbeat_interval_s: Optional[float] = None):
        self.store = jobstore.JobStore(store_root)
        self.sessions_file = os.path.abspath(sessions_file or os.path.join(self.store.root, "sessions.json"))
        self.worker_path = worker_path
        self.worker_pre_args = list(worker_pre_args or [])
        self.heartbeat_interval_s = heartbeat_interval_s
        self.staging_root = os.path.join(self.store.root, "staging")
        self.startup_report = None
        self._start_lock = threading.Lock()

    # ---- startup -----------------------------------------------------------------------

    def ensure_started(self) -> dict:
        """Runs the startup recovery once per bridge process."""
        with self._start_lock:
            if self.startup_report is None:
                self.startup_report = self.startup_recovery()
            return self.startup_report

    def startup_recovery(self) -> dict:
        """Checks every job left by earlier bridges against the process table. Nothing is
        declared successful here: a job only becomes what its evidence proves (see jobstore)."""
        report = {"at": now_iso(), "running": [], "recovered": [], "corrupt": [], "unsettled_plans": [],
                  "error": None}
        try:
            for item in self.store.recover_all():
                if item["state"] == CORRUPT:
                    report["corrupt"].append(item)
                elif item["changed"]:
                    report["recovered"].append(item)
                elif item["state"] == RUNNING:
                    report["running"].append(item)
            self._clean_staging()
            report["unsettled_plans"] = self.settle_plans()
            self.sync_sessions()
            try:
                self.sync_ledger()
            except Exception:
                pass
        except (JobStoreError, OSError) as error:
            report["error"] = str(error)
        return report

    def _clean_staging(self) -> None:
        """Snapshots whose job was never created (the bridge died while copying)."""
        try:
            names = os.listdir(self.staging_root)
        except OSError:
            return
        for name in names:
            path = os.path.join(self.staging_root, name)
            try:
                if time.time() - os.path.getmtime(path) > STAGING_MAX_AGE_S:
                    shutil.rmtree(path, ignore_errors=True)
            except OSError:
                pass

    def _job_dirs(self) -> Iterator[tuple]:
        for name in os.listdir(self.store.jobs_root):
            try:
                yield name, self.store.job_dir(name)
            except JobStoreError:
                continue

    # ---- sessions ----------------------------------------------------------------------

    def _sessions_lock(self):
        return self._file_lock(".sessions", 10.0, "the session map is locked by another process")

    @contextlib.contextmanager
    def _file_lock(self, name: str, timeout_s: float, busy: str) -> Iterator[None]:
        """Mutex across threads and processes: a byte-range lock on locks\\<name>. Windows
        releases it by itself if the holder dies."""
        handle = open(os.path.join(self.store.locks_root, name), "a+b")
        try:
            deadline = time.monotonic() + timeout_s
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise BridgeError(busy) from None
                    time.sleep(0.01)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            handle.close()

    def load_sessions(self) -> dict:
        """Session map: {worker: {normalized directory: conversation id}}."""
        try:
            data = read_json(self.sessions_file)
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        sessions = {}
        for worker_name, mapping in data.items():
            if worker_name in workers.WORKERS and isinstance(mapping, dict):
                cleaned = {normalize_path(k): v for k, v in mapping.items()
                           if isinstance(k, str) and isinstance(v, str)}
                if cleaned:
                    sessions[worker_name] = cleaned
        return sessions

    def _job_conversation(self, job_id: str, job_dir: str) -> tuple:
        """(worker, working_dir, conversation id the Worker CLI itself reported) for a finished
        job; the id is None when the Worker reported none. An id the bridge only asked for is
        never returned."""
        try:
            request = self.store.get_request(job_id)
        except JobStoreError:
            return None, None, None
        worker_name = request.get("worker")
        working_dir = request.get("working_dir")
        adapter = workers.WORKERS.get(worker_name) if isinstance(worker_name, str) else None
        if adapter is None:
            return worker_name, working_dir, None
        stdout_path = os.path.join(job_dir, "stdout.log")
        try:
            if not 0 < os.path.getsize(stdout_path) <= runner.MAX_STDOUT_PARSE_BYTES:
                return worker_name, working_dir, None
            with open(stdout_path, "r", encoding="utf-8", errors="replace") as f:
                parsed = adapter.parse_output(f.read())
        except OSError:
            return worker_name, working_dir, None
        conversation_id = (parsed or {}).get("conversation_id")
        if not isinstance(conversation_id, str) or not _CONVERSATION_ID_RE.fullmatch(conversation_id):
            return worker_name, working_dir, None
        return worker_name, working_dir, conversation_id

    def sync_sessions(self) -> None:
        """Copies the conversation id of every finished job to the per-worker session map, oldest
        first, once per job. Sessions of different Workers on one directory never mix."""
        pending = []
        for job_id, job_dir in self._job_dirs():
            if os.path.exists(os.path.join(job_dir, SESSION_MARK)):
                continue
            try:
                status = self.store.get_status(job_id)
            except JobStoreError:
                continue
            if status.get("state") in TERMINAL_STATES:
                pending.append((str(status.get("ended_at") or ""), job_id, job_dir))
        if not pending:
            return
        with self._sessions_lock():
            sessions, applied, changed = self.load_sessions(), [], False
            for _, job_id, job_dir in sorted(pending):
                if os.path.exists(os.path.join(job_dir, SESSION_MARK)):
                    continue
                worker_name, working_dir, conversation_id = self._job_conversation(job_id, job_dir)
                if worker_name in workers.WORKERS and isinstance(working_dir, str) and conversation_id:
                    sessions.setdefault(worker_name, {})[normalize_path(working_dir)] = conversation_id
                    changed = True
                applied.append((job_dir, conversation_id))
            if changed:
                write_json_atomic(self.sessions_file, sessions)
            for job_dir, conversation_id in applied:
                try:
                    write_json_atomic(os.path.join(job_dir, SESSION_MARK),
                                      {"schema": SCHEMA, "at": now_iso(), "conversation_id": conversation_id})
                except OSError:
                    pass    # the job directory was removed meanwhile

    def sync_ledger(self) -> List[str]:
        """Appends one metadata-only line to the telemetry ledger for every finished job, oldest
        first, once per job (marker LEDGER_MARK). Returns the ids of the jobs whose entry could
        not be written; they are retried at the next call. Never raises and never changes a job:
        the ledger is bookkeeping, not part of the job's lifecycle."""
        failures = []
        try:
            pending = []
            for job_id, job_dir in self._job_dirs():
                if os.path.exists(os.path.join(job_dir, LEDGER_MARK)):
                    continue
                try:
                    status = self.store.get_status(job_id)
                except JobStoreError:
                    continue
                if status.get("state") in TERMINAL_STATES:
                    pending.append((str(status.get("ended_at") or ""), job_id, job_dir, status))
            ledger_path = os.path.join(self.store.root, "telemetry", "jobs.jsonl")
            lock_path = os.path.join(self.store.locks_root, ".ledger")
            writable = True
            for _, job_id, job_dir, status in sorted(pending, key=lambda item: item[:2]):
                if os.path.exists(os.path.join(job_dir, LEDGER_MARK)):
                    continue
                if not writable:    # the ledger just refused a line: do not wait for the lock again
                    failures.append(job_id)
                    continue

                def optional(read):
                    # A job whose request or result cannot be read is still recorded, with nulls.
                    try:
                        return read(job_id)
                    except JobStoreError:
                        return None

                try:
                    entry = telemetry.ledger_entry(optional(self.store.get_request), status,
                                                   optional(self.store.get_result))
                    entry["job_id"] = job_id
                    telemetry.append_ledger(ledger_path, lock_path, entry)
                except Exception:
                    failures.append(job_id)
                    writable = False
                    continue
                try:
                    write_json_atomic(os.path.join(job_dir, LEDGER_MARK), {"schema": SCHEMA, "at": now_iso()})
                except OSError:
                    pass    # recorded; a second line may follow, readers keep the first per job
        except Exception:
            failures.append("(job store scan failed)")
        return failures

    def _resolve_session(self, worker: str, cwd: str, continue_session: bool, conversation_id: str,
                         what: str) -> Optional[str]:
        """Explicit id first, then the directory's session for this Worker; never a global fallback."""
        if not isinstance(conversation_id, str):
            raise BridgeError("conversation_id must be a string")
        if conversation_id.strip():
            if not _CONVERSATION_ID_RE.fullmatch(conversation_id.strip()):
                raise BridgeError(f"invalid conversation_id: {conversation_id.strip()!r}")
            return conversation_id.strip()
        if not continue_session:
            return None
        self.sync_sessions()
        resume_id = self.load_sessions().get(worker, {}).get(normalize_path(cwd))
        if not resume_id:
            raise BridgeError(
                f"No existing {worker} conversation session found for directory '{cwd}'.\n"
                f"Cannot continue session. Please run with continue_session=False to start a new {what}, "
                f"or provide an explicit conversation_id.")
        if not _CONVERSATION_ID_RE.fullmatch(resume_id):
            raise BridgeError(
                f"the session stored for '{cwd}' ({worker}) is not a valid conversation id: {resume_id!r}")
        return resume_id

    # ---- validation --------------------------------------------------------------------

    def _resolve_cwd(self, working_dir: str, for_plan: bool = False, must_exist: bool = False) -> str:
        if not isinstance(working_dir, str) or "\0" in working_dir:
            raise BridgeError("working_dir must be a path")
        cwd = os.path.abspath(os.path.expanduser(working_dir.strip())) if working_dir.strip() else os.getcwd()
        if os.path.exists(cwd) and not os.path.isdir(cwd):
            raise BridgeError(f"working_dir is not a directory: '{cwd}'")
        key, store_key = working_dir_key(cwd), working_dir_key(self.store.root)
        if key == store_key or key.startswith(store_key + os.sep):
            raise BridgeError(f"working_dir is inside the bridge job store: '{cwd}'")
        if for_plan and store_key.startswith(key + os.sep):
            raise BridgeError(f"working_dir contains the bridge job store and cannot be snapshotted: '{cwd}'")
        if must_exist and not os.path.isdir(cwd):
            raise BridgeError(f"working_dir does not exist: '{cwd}'. With worktree, pass the existing project directory.")
        try:
            os.makedirs(cwd, exist_ok=True)
        except OSError as error:
            raise BridgeError(f"working_dir cannot be created: {error}") from error
        return cwd

    @staticmethod
    def _check_task(task: str) -> str:
        if not isinstance(task, str) or not task.strip():
            raise BridgeError("task is empty")
        if "\0" in task:
            raise BridgeError("task contains NUL characters")
        return task

    @staticmethod
    def _check_timeout(timeout_seconds) -> float:
        if not _is_number(timeout_seconds) or timeout_seconds <= 0 or timeout_seconds == float("inf"):
            raise BridgeError("timeout_seconds must be a positive number")
        return timeout_seconds

    def _worker_executable(self, adapter: workers.WorkerAdapter) -> str:
        if self.worker_path is not None:
            if not os.path.isfile(self.worker_path):
                raise BridgeError(f"{adapter.name} executable not found: '{self.worker_path}'")
            return self.worker_path
        return adapter.resolve()

    def _refuse_recursive_delegation(self) -> None:
        """Refuses execute/plan when this bridge belongs to a RUNNING job's Worker: it descends from
        the Worker process, or it inherited the variable the runner sets for its Worker. The
        variable counts only while that job runs: a process that outlives the job may keep it."""
        ancestors = set(winjob.ancestor_processes())
        for job_id, _ in self._job_dirs():
            try:
                status = self.store.get_status(job_id)
            except JobStoreError:
                continue
            if status.get("state") != RUNNING:
                continue
            worker_ref = jobstore._process_ref(status.get("worker_process"))
            if worker_ref is not None and worker_ref in ancestors and winjob.is_pid_alive(*worker_ref):
                worker_name = status.get("worker") or "unknown"
                raise BridgeError(
                    f"recursive delegation refused: this bridge process is inside the process tree of "
                    f"running {worker_name} worker job {job_id} (pid {worker_ref[0]}). "
                    f"A Worker must perform the task itself and never delegate."
                )
        active_job = os.environ.get(workers.ACTIVE_JOB_ENV)
        if active_job:
            try:
                state = self.store.recover(active_job)["state"]
            except JobStoreError:
                return      # not a job of this store
            if state == RUNNING:
                raise BridgeError(f"recursive delegation refused: this bridge was started by the Worker of running "
                                  f"job {active_job}. A Worker must perform the task itself and never delegate.")

    # ---- worktrees ---------------------------------------------------------------------

    def _locate_worktree(self, worktree: str, working_dir: str) -> Optional[worktree_mod.Place]:
        """Place of the requested worktree, None when the job does not use one. Creates nothing."""
        if worktree == "":
            return None
        worktree_mod.check_name(worktree)
        return worktree_mod.locate(self._resolve_cwd(working_dir, must_exist=True), worktree, self.store.root)

    def _open_worktree(self, place: Optional[worktree_mod.Place], continue_session: bool) -> Optional[dict]:
        """Creates or reuses the worktree, one call at a time per repository. The lock ends here:
        from then on the directory lock of the job protects the worktree."""
        if place is None:
            return None

        self._refuse_unsettled_plan(place.cwd)     # a late rollback can write at this path

        def before_create() -> None:
            with _store_errors():
                owner = self.store.lock_owner(place.path)
            if owner:
                raise BridgeError(f"the worktree '{place.path}' cannot be created: job {owner} is still active on "
                                  f"an overlapping directory. Poll or cancel that job first.")
            self._forget_sessions(place.path)

        def after_create() -> None:
            # A plan on a parent directory that started meanwhile rolls the new files back.
            with _store_errors():
                owner = self.store.lock_owner(place.path)
            if owner:
                raise BridgeError(f"job {owner} started on an overlapping directory while the worktree "
                                  f"'{place.path}' was being created. Poll or cancel that job first.")
            self._refuse_unsettled_plan(place.path)

        lock_name = ".worktree-" + hashlib.sha256(working_dir_key(place.common_dir).encode("utf-8")).hexdigest()[:32]
        with self._file_lock(lock_name, worktree_mod.LOCK_TIMEOUT_S,
                             f"another call is still creating a worktree of '{place.top}'. Try again later."):
            return worktree_mod.open_worktree(place, bool(continue_session), before_create, after_create)

    def _forget_sessions(self, path: str) -> None:
        """Drops the sessions at or below path: they belong to an earlier worktree with the same
        name. Finished jobs are applied first, or a later sync would bring their session back."""
        self.sync_sessions()
        key = normalize_path(path)
        with self._sessions_lock():
            sessions = self.load_sessions()
            kept = {name: {directory: cid for directory, cid in mapping.items()
                           if directory != key and not directory.startswith(key + os.sep)}
                    for name, mapping in sessions.items()}
            if kept != sessions:
                write_json_atomic(self.sessions_file, kept)

    @staticmethod
    def _worktree_kept(tree: Optional[dict]) -> str:
        """Addition to the error of a call that failed after it had created its worktree."""
        if not tree or not tree["created"]:
            return ""
        return worktree_mod.kept_text(tree)

    # ---- job creation ------------------------------------------------------------------

    def _create_job(self, kind: str, worker_name: str, worker_exe: str, cwd: str, prompt: str,
                    resume_id: Optional[str], timeout_seconds, use_sandbox: bool,
                    prompt_transport: str, metadata: Optional[dict] = None,
                    checks_list: Optional[List[str]] = None,
                    model: Optional[str] = None, effort: Optional[str] = None,
                    tree: Optional[dict] = None) -> dict:
        extra = {"kind": kind, "worker_pre_args": list(self.worker_pre_args)}
        extra.update(model=model, effort=effort)
        if metadata is not None:
            extra["metadata"] = metadata
        if checks_list:
            extra["checks"] = list(checks_list)
        if tree is not None:
            extra["worktree"] = tree
        if self.heartbeat_interval_s is not None:
            extra["heartbeat_interval_s"] = self.heartbeat_interval_s
        try:
            return self.store.create_job(cwd, prompt, worker_exe, worker=worker_name,
                                         conversation_id=resume_id, continue_session=bool(resume_id),
                                         timeout_seconds=timeout_seconds, use_sandbox=bool(use_sandbox),
                                         prompt_transport=prompt_transport, extra=extra)
        except jobstore.DirectoryBusy as busy:
            raise BridgeError(
                f"working directory '{cwd}' is busy: job {busy.owner_job_id} is still active on "
                f"'{busy.owner_working_dir}'. Poll or cancel that job first."
                + self._worktree_kept(tree)) from busy
        except JobStoreError as error:
            raise BridgeError(str(error) + self._worktree_kept(tree)) from error

    def _abandon(self, job_id: str) -> None:
        """A job whose runner was never started: let recovery say so now instead of after the
        startup grace, which also frees the directory."""
        strict = jobstore.JobStore(self.store.root)
        strict.startup_grace_s = 0
        try:
            strict.recover(job_id)
        except JobStoreError:
            pass

    def _start_runner(self, job_id: str, job_dir: str, tree: Optional[dict] = None) -> dict:
        """Bootstrapper -> runner, verified by pid + creation time. On failure the job is settled
        at once (CRASHED / runner_not_started, with the reason from bootstrap.json)."""
        try:
            return runner.start_runner(job_dir)
        except Exception as error:
            self._abandon(job_id)
            raise BridgeError(f"job {job_id} was created but its runner could not be started: {error}"
                              + self._worktree_kept(tree)) from error

    def execute(self, worker: str, task: str, working_dir: str = "", continue_session: bool = False,
                conversation_id: str = "", use_sandbox: bool = False, timeout_seconds=900,
                prompt_transport: str = "auto", purpose: str = "", milestone: str = "",
                round_number: Optional[int] = None, task_class: str = "", parent_job_id: str = "",
                checks: Optional[List[str]] = None,
                model: str = "", effort: str = "", worktree: str = "") -> dict:
        """Creates the job, starts its runner and returns without waiting for the Worker.
        A resumed session does not inherit model or effort from the earlier job. With worktree
        the job runs in that Git worktree of the project (worktree.py)."""
        self.ensure_started()
        adapter = workers.get_worker(worker)
        if not isinstance(use_sandbox, bool):
            raise BridgeError("use_sandbox must be true or false")
        adapter.validate_options("execute", use_sandbox)
        model, effort = workers.check_model_options(model, effort)
        task = self._check_task(task)
        timeout_seconds = self._check_timeout(timeout_seconds)
        if prompt_transport not in jobstore.PROMPT_TRANSPORTS:
            raise BridgeError(f"prompt_transport must be one of {jobstore.PROMPT_TRANSPORTS}")
        try:
            metadata = telemetry.normalize_metadata(
                purpose=purpose,
                milestone=milestone,
                round_number=round_number,
                task_class=task_class,
                parent_job_id=parent_job_id,
            )
        except ValueError as error:
            raise BridgeError(str(error)) from error
        self._refuse_recursive_delegation()
        place = self._locate_worktree(worktree, working_dir)
        cwd = place.cwd if place else self._resolve_cwd(working_dir)
        try:
            validated_checks = checks_mod.validate_checks(
                checks, working_dir=cwd, use_sandbox=use_sandbox, kind="execute",
                excluded=worktree_mod.checkouts(place) if place else ()
            )
        except checks_mod.CheckConfigError as error:
            raise BridgeError(str(error)) from error
        resume_id = self._resolve_session(adapter.name, cwd, continue_session, conversation_id, "session")
        worker_exe = self._worker_executable(adapter)
        tree = self._open_worktree(place, continue_session)
        prompt = (WORKER_CONTINUE_PROMPT if resume_id else WORKER_EXECUTE_PROMPT) + worktree_note(place) + task
        self._refuse_unsettled_plan(cwd, tree)
        created = self._create_job("execute", adapter.name, worker_exe, cwd, prompt, resume_id, timeout_seconds,
                                   use_sandbox, prompt_transport, metadata=metadata,
                                   checks_list=validated_checks,
                                   model=model, effort=effort, tree=tree)
        runner_info = self._start_runner(created["job_id"], created["job_dir"], tree)
        return {"job_id": created["job_id"], "job_dir": created["job_dir"], "worker": adapter.name,
                "state": RUNNING, "working_dir": cwd, "conversation_id": resume_id,
                "timeout_seconds": timeout_seconds, "runner": runner_info, "metadata": metadata,
                "checks": validated_checks,
                "model": _model_block({"model": model, "effort": effort}, None),
                "worktree": tree}

    # ---- poll / cancel / list / cleanup ------------------------------------------------

    def poll(self, job_id: str) -> dict:
        """The job as its files and the process table describe it now. A RUNNING job whose
        runner died is settled here (jobstore.recover), never guessed."""
        self.ensure_started()
        with _store_errors():
            report = self.store.recover(job_id)
            job_dir = self.store.job_dir(job_id)
            status = self.store.get_status(job_id)
        terminal = status.get("state") in TERMINAL_STATES

        def optional(read):
            try:
                return read(job_id)
            except JobStoreError:
                return None

        request = optional(self.store.get_request) or {}
        heartbeat = optional(self.store.get_heartbeat)
        result = optional(self.store.get_result) if terminal else None
        phase = status.get("phase")
        worker_finished = None
        if not terminal and isinstance(phase, str) and phase.startswith("checks "):
            provisional = optional(self.store.get_result)
            if isinstance(provisional, dict):
                w_state = provisional.get("state") or SUCCEEDED
                w_status = provisional.get("worker_status")
                cur_cmd = None
                parts = phase[len("checks "):].split("/", 1)
                if len(parts) == 2 and parts[0].isdigit():
                    idx = int(parts[0]) - 1
                    chk_items = (_checks_block(provisional) or {}).get("items") or []
                    if 0 <= idx < len(chk_items) and isinstance(chk_items[idx], dict):
                        cur_cmd = chk_items[idx].get("command")
                worker_finished = {
                    "state": w_state,
                    "worker_status": w_status,
                    "status": w_status or "NOT_DECLARED",
                    "current_command": cur_cmd,
                }
        rollback = None
        if terminal:
            if request.get("kind") == "plan":
                rollback = self._settle_plan(job_id, job_dir)
            self.sync_sessions()
            try:
                self.sync_ledger()
            except Exception:
                pass

        if heartbeat:
            beat_at = parse_iso(heartbeat.get("at"))
            heartbeat = dict(heartbeat, age_s=round((datetime.now(timezone.utc) - beat_at).total_seconds(), 1)
                             if beat_at else None)
        runner_info = status.get("runner") if isinstance(status.get("runner"), dict) else {}
        exit_info = status.get("exit") if isinstance(status.get("exit"), dict) else None
        telemetry_block = result.get("telemetry") if result else None
        changes_block = result.get("changes") if result else None
        checks_block = _checks_block(result)
        if result and "checks" in result:
            result = dict(result, checks=checks_block)
        return {
            "job_id": job_id, "job_dir": job_dir, "kind": request.get("kind"),
            "worker": request.get("worker") or status.get("worker"),
            "state": status.get("state"), "phase": phase,
            "liveness": report["liveness"], "liveness_detail": report["detail"],
            "working_dir": request.get("working_dir") or status.get("working_dir"),
            "conversation_id": status.get("conversation_id"),
            "requested_conversation_id": request.get("conversation_id") if request.get("continue_session") else None,
            "worker_status": result.get("worker_status") if result else None,
            "created_at": status.get("created_at"), "started_at": status.get("started_at"),
            "ended_at": status.get("ended_at"), "timeout_seconds": request.get("timeout_seconds"),
            "heartbeat": heartbeat, "exit": exit_info, "result": result,
            "finalized_by": status.get("finalized_by", "runner" if terminal else None),
            "cancel_requested": os.path.exists(os.path.join(job_dir, "cancel.request")),
            "runner_in_job": bool(runner_info.get("in_job")), "rollback": rollback,
            "plan_unsettled": self._plan_unsettled(job_dir),
            "telemetry": telemetry_block if isinstance(telemetry_block, dict) else None,
            "changes": changes_block if isinstance(changes_block, dict) else None,
            "checks": checks_block, "checks_requested": bool(request.get("checks")),
            "worker_finished": worker_finished,
            "model": _model_block(request, result),
            "metadata": request.get("metadata") if isinstance(request.get("metadata"), dict) else None,
            "worktree": request.get("worktree") if isinstance(request.get("worktree"), dict) else None,
        }

    def wait(self, job_id: str, wait_seconds=0, interval: float = POLL_INTERVAL_S) -> dict:
        """poll(), repeated until the job is terminal or wait_seconds (at most 300) have passed."""
        deadline = time.monotonic() + check_wait_seconds(wait_seconds)
        while True:
            view = self.poll(job_id)
            remaining = deadline - time.monotonic()
            if view["state"] != RUNNING or remaining <= 0:
                return view
            time.sleep(min(interval, remaining))

    def cancel(self, job_id: str) -> dict:
        """Persists the cancel request. Ending the Worker is the runner's job, not ours."""
        self.ensure_started()
        with _store_errors():
            accepted = self.store.request_cancel(job_id)
        return {"accepted": accepted, "job": self.poll(job_id)}

    def jobs(self, state: str = "", working_dir: str = "", limit: int = 10) -> List[dict]:
        self.ensure_started()
        if not isinstance(state, str) or (state.strip() and state.strip().upper() not in KNOWN_STATES):
            raise BridgeError(f"state must be one of {', '.join(KNOWN_STATES)}")
        if not isinstance(working_dir, str) or "\0" in working_dir:
            raise BridgeError("working_dir must be a path")
        if type(limit) is not int or not 1 <= limit <= MAX_JOBS_LIMIT:
            raise BridgeError(f"limit must be an integer between 1 and {MAX_JOBS_LIMIT}")
        directory = os.path.abspath(os.path.expanduser(working_dir.strip())) if working_dir.strip() else None
        with _store_errors():
            listed = self.store.list_jobs(working_dir=directory, state=state.strip().upper() or None, limit=limit)
        self.sync_sessions()
        try:
            self.sync_ledger()
        except Exception:
            pass
        return listed

    def cleanup(self, older_than_days=30, dry_run: bool = True) -> dict:
        """Deletes old terminal jobs (jobstore.cleanup_jobs). Kept in every case: RUNNING jobs,
        jobs that cannot be read, jobs without an end time and anything that ended less than
        MIN_CLEANUP_DAYS ago."""
        self.ensure_started()
        if not _is_number(older_than_days) or older_than_days < MIN_CLEANUP_DAYS:
            raise BridgeError(f"older_than_days must be a number, at least {MIN_CLEANUP_DAYS:g}")
        if not isinstance(dry_run, bool):
            raise BridgeError("dry_run must be true or false")
        if not dry_run:
            unsettled = self.settle_plans()
            if unsettled:
                # Deleting such a job would delete the only copy of the files to put back.
                raise BridgeError("cleanup refused: the rollback of plan job(s) "
                                  f"{', '.join(unsettled)} is still pending")
            failed_ledger = self.sync_ledger()
            if failed_ledger:
                raise BridgeError(
                    "cleanup refused: the telemetry ledger entry of job(s) "
                    f"{', '.join(failed_ledger)} could not be written"
                )
            self.sync_sessions()
        with _store_errors():
            return self.store.cleanup_jobs(older_than_days, dry_run=dry_run)

    # ---- plan --------------------------------------------------------------------------

    @staticmethod
    def _plan_unsettled(job_dir: str) -> bool:
        return (os.path.exists(os.path.join(job_dir, SNAPSHOT_MANIFEST))
                and not os.path.exists(os.path.join(job_dir, ROLLBACK_DONE)))

    @staticmethod
    def _claim(path: str) -> bool:
        """Exclusive right to roll a plan job back. A claim left by a dead process is taken over."""
        for _ in range(2):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    owner = read_json(path)
                    pid, created = owner.get("pid"), owner.get("creation_time")
                    stale = not (type(pid) is int and type(created) is int and winjob.is_pid_alive(pid, created))
                except (OSError, ValueError, AttributeError):
                    try:    # not written yet, or damaged
                        stale = time.time() - os.path.getmtime(path) > 10.0
                    except OSError:
                        stale = True
                if not stale:
                    return False
                try:
                    os.remove(path)
                except OSError:
                    return False
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write('{"pid": %d, "creation_time": %d}' % (os.getpid(),
                                                              winjob.process_creation_time(os.getpid()) or 0))
            return True
        return False

    @staticmethod
    def _rollback_bound(status: dict) -> Optional[float]:
        """Latest moment the Worker of a finished plan job can have written a file."""
        if status.get("finalized_by") == "recovery":
            recovery = status.get("recovery") if isinstance(status.get("recovery"), dict) else {}
            beat = recovery.get("last_heartbeat") if isinstance(recovery.get("last_heartbeat"), dict) else {}
            beat_at = parse_iso(beat.get("at"))
            if beat_at:
                return beat_at.timestamp() + CRASH_WRITE_WINDOW_S
        ended = parse_iso(status.get("ended_at"))
        return ended.timestamp() + ROLLBACK_SLACK_S if ended else None

    def _settle_plan(self, job_id: str, job_dir: str, immediate: bool = False) -> Optional[dict]:
        """Rolls back the workspace of a finished plan job, once. Returns the rollback record,
        or None while the rollback cannot be done (job not terminal, or another bridge on it).

        immediate: the caller watched the job end just now, so everything goes back. Otherwise
        files touched after the turn was over are spared (see _rollback_bound)."""
        done_path = os.path.join(job_dir, ROLLBACK_DONE)
        if not self._plan_unsettled(job_dir):
            try:
                return read_json(done_path)
            except (OSError, ValueError):
                return None
        try:
            if self.store.recover(job_id)["state"] not in TERMINAL_STATES:
                return None
            status = self.store.get_status(job_id)
        except JobStoreError:
            return None
        claim = os.path.join(job_dir, ROLLBACK_CLAIM)
        if not self._claim(claim):
            return None
        try:
            if os.path.exists(done_path):
                return read_json(done_path)
            snapshot = DirectorySnapshot.load(os.path.join(job_dir, SNAPSHOT_MANIFEST),
                                              os.path.join(job_dir, SNAPSHOT_DIR))
            exit_info = status.get("exit") if isinstance(status.get("exit"), dict) else {}
            if exit_info.get("reason") == "runner_not_started":
                # The Worker was never launched: there is nothing of the Worker's to revert.
                changes = {"created": [], "modified": [], "deleted": [], "skipped": [], "failed": []}
            else:
                changes = snapshot.rollback(None if immediate else self._rollback_bound(status),
                                            keep_dir=os.path.join(job_dir, REVERTED_DIR))
            record = {"schema": SCHEMA, "job_id": job_id, "at": now_iso(), "immediate": bool(immediate),
                      "root": snapshot.root, "unreadable": len(snapshot.unreadable), **changes}
            write_json_atomic(done_path, record)
            snapshot.discard()
            return record
        except (OSError, ValueError):
            return None
        finally:
            try:
                os.remove(claim)
            except OSError:
                pass

    def settle_plans(self, working_dir: Optional[str] = None) -> List[str]:
        """Performs every pending plan rollback it can. Returns the plan jobs that are still
        unsettled (limited to those overlapping working_dir, when given)."""
        key = working_dir_key(working_dir) if working_dir else None
        unsettled = []
        for job_id, job_dir in self._job_dirs():
            if not self._plan_unsettled(job_dir) or self._settle_plan(job_id, job_dir) is not None:
                continue
            if key is not None:
                try:
                    other = self.store.get_request(job_id).get("working_dir_key")
                except JobStoreError:
                    other = None
                if isinstance(other, str) and not _overlaps(key, other):
                    continue
            unsettled.append(job_id)
        return unsettled

    def _refuse_unsettled_plan(self, cwd: str, tree: Optional[dict] = None) -> None:
        """No new turn on a directory whose last plan has not been rolled back yet: the late
        rollback would revert the new turn's work."""
        unsettled = self.settle_plans(cwd)
        if unsettled:
            raise BridgeError(f"working directory '{cwd}' is busy: plan job {unsettled[0]} is still running "
                              f"or its snapshot rollback is pending. Poll that job first."
                              + self._worktree_kept(tree))

    def _jobs_created_since(self, cwd: str, since_iso: str, exclude: str) -> Optional[str]:
        key = working_dir_key(cwd)
        for job_id, _ in self._job_dirs():
            if job_id == exclude:
                continue
            try:
                request = self.store.get_request(job_id)
            except JobStoreError:
                continue
            other = request.get("working_dir_key")
            if (isinstance(other, str) and _overlaps(key, other)
                    and str(request.get("created_at") or "") >= since_iso):
                return job_id
        return None

    def plan(self, worker: str, task: str, working_dir: str = "", continue_session: bool = False,
             conversation_id: str = "", timeout_seconds=300,
             model: str = "", effort: str = "", worktree: str = "") -> dict:
        """Read-only planning turn: snapshot -> job -> wait -> rollback. Unlike execute this
        waits, because the rollback has to follow the turn; the job itself is persistent and is
        rolled back by the next bridge if this one dies in between."""
        self.ensure_started()
        adapter = workers.get_worker(worker)
        adapter.validate_options("plan", False)
        model, effort = workers.check_model_options(model, effort)
        task = self._check_task(task)
        timeout_seconds = self._check_timeout(timeout_seconds)
        self._refuse_recursive_delegation()
        place = self._locate_worktree(worktree, working_dir)
        cwd = place.cwd if place else self._resolve_cwd(working_dir, for_plan=True)
        resume_id = self._resolve_session(adapter.name, cwd, continue_session, conversation_id, "planning session")
        worker_exe = self._worker_executable(adapter)
        tree = self._open_worktree(place, continue_session)
        self._refuse_unsettled_plan(cwd, tree)
        with _store_errors(self._worktree_kept(tree)):
            owner = self.store.lock_owner(cwd)
        if owner:
            raise BridgeError(f"working directory '{cwd}' is busy: job {owner} is still active. "
                              f"Poll or cancel that job first." + self._worktree_kept(tree))

        # The snapshot is taken before the job exists: copying a large project takes longer
        # than the store's startup grace, and a job without a runner would be declared dead.
        staging = os.path.join(self.staging_root, uuid.uuid4().hex)
        snapshot_started = now_iso()
        try:
            snapshot = DirectorySnapshot(cwd, os.path.join(staging, SNAPSHOT_DIR))
        except OSError as error:
            shutil.rmtree(staging, ignore_errors=True)
            raise BridgeError(f"the workspace snapshot failed: {error}" + self._worktree_kept(tree)) from error
        except BridgeError as error:
            raise BridgeError(str(error) + self._worktree_kept(tree)) from error
        try:
            metadata = telemetry.normalize_metadata()
            created = self._create_job("plan", adapter.name, worker_exe, cwd,
                                       WORKER_PLAN_PROMPT + worktree_note(place) + task,
                                       resume_id, timeout_seconds, False, "auto", metadata=metadata,
                                       model=model, effort=effort, tree=tree)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        job_id, job_dir = created["job_id"], created["job_dir"]
        try:
            intruder = self._jobs_created_since(cwd, snapshot_started, exclude=job_id)
            if intruder:
                raise BridgeError(f"job {intruder} used '{cwd}' while it was being snapshotted; "
                                  f"the plan was not started. Try again." + self._worktree_kept(tree))
            os.rename(os.path.join(staging, SNAPSHOT_DIR), os.path.join(job_dir, SNAPSHOT_DIR))
            snapshot.backup_dir = os.path.join(job_dir, SNAPSHOT_DIR)
            snapshot.save(os.path.join(job_dir, SNAPSHOT_MANIFEST))    # from here on a rollback is owed
        except BaseException:
            self._abandon(job_id)
            shutil.rmtree(os.path.join(job_dir, SNAPSHOT_DIR), ignore_errors=True)
            raise
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        try:
            self._start_runner(job_id, job_dir, tree)
        except BridgeError:
            self._settle_plan(job_id, job_dir, immediate=True)
            raise
        deadline = time.monotonic() + timeout_seconds + PLAN_WAIT_MARGIN_S
        terminal = False
        while not terminal and time.monotonic() < deadline:
            time.sleep(0.5)
            with _store_errors():
                terminal = self.store.recover(job_id)["state"] in TERMINAL_STATES
        if terminal:
            self._settle_plan(job_id, job_dir, immediate=True)
        return self.poll(job_id)

    # ---- status ------------------------------------------------------------------------

    def stats(self) -> dict:
        """Per-Worker figures from the telemetry ledger (telemetry.summarize)."""
        self.ensure_started()
        self.sync_ledger()
        return telemetry.summarize(telemetry.read_ledger(os.path.join(self.store.root, "telemetry", "jobs.jsonl")))

    def health(self) -> dict:
        """Everything worker_status reports, as data. Probes all Workers concurrently."""
        report = dict(self.ensure_started())
        clean_env = workers.clean_worker_env()

        def probe(item):
            name, adapter = item
            entry = {"worker": name, "found": False, "path": None, "ok": False, "version": ""}
            try:
                path = self._worker_executable(adapter)
            except BridgeError as error:
                entry["version"] = str(error)
                return name, entry
            entry["found"] = True
            entry["path"] = path
            try:
                proc = subprocess.run(
                    [path, *self.worker_pre_args, "--version"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=10,
                    env=clean_env,
                )
                out = (proc.stdout or "").strip() or (proc.stderr or "").strip()
                first_line = out.splitlines()[0].strip() if out else f"exit code {proc.returncode}"
                entry["ok"] = proc.returncode == 0
                entry["version"] = first_line if proc.returncode == 0 else f"exit code {proc.returncode}: {first_line}"
            except (OSError, subprocess.SubprocessError) as error:
                entry["version"] = str(error)
            return name, entry

        with ThreadPoolExecutor(max_workers=max(1, len(workers.WORKERS))) as executor:
            workers_info = dict(executor.map(probe, workers.WORKERS.items()))

        online = any(w["ok"] for w in workers_info.values())
        info = {"online": online, "workers": workers_info, "store_root": self.store.root,
                "sessions": self.load_sessions(), "startup": report, "jobs": {}, "bridge_in_job": None,
                "stats": self.stats()}
        try:
            info["bridge_in_job"] = winjob.is_pid_in_job(os.getpid())
        except OSError:
            pass
        try:
            for job in self.store.list_jobs(limit=100000, recover=False):
                info["jobs"][job["state"]] = info["jobs"].get(job["state"], 0) + 1
            info["running"] = self.store.list_jobs(state=RUNNING, limit=MAX_JOBS_LIMIT, recover=False)
        except JobStoreError as error:
            info["jobs_error"] = str(error)
        return info


# ---- text for the Master ----------------------------------------------------------------

def bridge_status(view: dict) -> str:
    """Status line of the envelope: the Status the Worker declared for a turn that completed;
    FAILED for every job that did not complete; RUNNING until then. An execute turn that ended
    without a WORKER RESULT block is NOT_DECLARED: the Worker may have stopped half-way. A plan
    has no such block, so a completed plan is SUCCESS."""
    if view["state"] == RUNNING:
        return RUNNING
    if view["state"] == SUCCEEDED:
        return view.get("worker_status") or ("SUCCESS" if view.get("kind") == "plan" else "NOT_DECLARED")
    return "FAILED"


def _duration(value) -> str:
    return f"{value:.1f}s" if _is_number(value) else "n/a"


def _session_warning(view: dict) -> str:
    requested, actual = view.get("requested_conversation_id"), view.get("conversation_id")
    result = view.get("result") or {}
    if requested and actual and requested != actual and result.get("conversation_resumed") is False:
        return (f"- **Session Warning**: requested conversation `{requested}` was NOT resumed; "
                f"the Worker started `{actual}` without the previous context\n")
    return ""


def _common_lines(view: dict) -> str:
    lines = (f"- **Worker**: {view.get('worker') or 'unknown'}\n"
             f"- **Job ID**: `{view['job_id']}`\n"
             f"- **State**: {view['state']}\n"
             f"- **Status**: {bridge_status(view)}\n")
    if view["state"] != RUNNING:
        lines += f"- **Worker Status**: {view.get('worker_status') or 'not declared'}\n"
    conversation = view.get("conversation_id")
    lines += (f"- **Conversation ID**: " + (f"`{conversation}`" if conversation else "(not known yet)") + "\n"
              f"- **Directory**: `{view.get('working_dir')}`\n"
              f"- **Created**: {view.get('created_at')} | **Started**: {view.get('started_at')} | "
              f"**Ended**: {view.get('ended_at')}\n")
    return lines


def _exit_lines(view: dict) -> str:
    exit_info, result = view.get("exit") or {}, view.get("result") or {}
    transport = result.get("transport") if isinstance(result.get("transport"), dict) else {}
    lines = ""
    if exit_info:
        lines += (f"- **Exit**: {exit_info.get('reason')}"
                  + (f" - {exit_info['detail']}" if exit_info.get("detail") else "")
                  + (" (settled by recovery)" if view.get("finalized_by") == "recovery" else "") + "\n")
    if exit_info.get("tree_empty") is False:
        lines += "- **Process Warning**: the Worker process tree was not confirmed empty when the job ended\n"
    exit_code, cli_status, cli_error = transport.get("exit_code"), transport.get("status"), transport.get("error")
    if (exit_code not in (0, None)) or (cli_status not in ("SUCCESS", None)) or cli_error:
        lines += (f"- **Transport**: exit code {exit_code}, status {cli_status}"
                  + (f" - {cli_error}" if cli_error else "") + "\n")
    lines += _session_warning(view)
    if transport.get("denied_actions"):
        lines += f"- **Denied Actions**: {transport['denied_actions']}\n"
    return lines


def _metadata_line(data: dict) -> str:
    meta = data.get("metadata") if isinstance(data, dict) else None
    if not isinstance(meta, dict):
        return ""
    parts = []
    for k in ("purpose", "milestone", "round", "task_class", "parent_job_id"):
        v = meta.get(k)
        if v is not None:
            parts.append(f"{k}={v}")
    if parts:
        return f"- **Job Metadata**: {', '.join(parts)}\n"
    return ""


def _telemetry_lines(view: dict) -> str:
    t = view.get("telemetry")
    if not isinstance(t, dict):
        text = "- **Telemetry**: not recorded\n"
    else:
        u = t.get("usage") if isinstance(t.get("usage"), dict) else {}

        def fmt(val):
            return str(val) if val is not None else "n/a"

        turns = fmt(t.get("num_turns"))
        in_tok = fmt(u.get("input_tokens"))
        out_tok = fmt(u.get("output_tokens"))
        think_tok = fmt(u.get("thinking_tokens"))
        cache_tok = fmt(u.get("cache_read_tokens"))
        tot_tok = fmt(u.get("total_tokens"))
        prompt_ch = fmt(t.get("prompt_chars"))
        resp_ch = fmt(t.get("response_chars"))
        text = (f"- **Telemetry**: turns {turns} | tokens in {in_tok}, out {out_tok}, "
                f"thinking {think_tok}, cache-read {cache_tok}, total {tot_tok} | "
                f"prompt {prompt_ch} chars, response {resp_ch} chars\n")
    text += _metadata_line(view)
    return text


def _worktree_line(tree: Optional[dict]) -> str:
    if not tree:
        return ""
    line = (f"- **Worktree**: `{tree.get('name')}` ({'created' if tree.get('created') else 'reused'}) | "
            f"{tree.get('branch')} | base {str(tree.get('base'))[:12]}")
    if not tree.get("created") and type(tree.get("behind")) is int:
        source = _escape_inline(str(tree.get("source_branch") or "the detached HEAD of working_dir"))
        line += f" | {tree['behind']} commits behind {source}"
    if tree.get("lost"):
        line += f" | {tree['lost']} tracked files missing"
    return line + "\n"


def _worktree_missing_line(tree: Optional[dict], only_created: bool = False) -> str:
    """Untracked and ignored files of the project that the worktree does not have."""
    missing = tree.get("missing") if tree and (tree.get("created") or not only_created) else None
    if not isinstance(missing, dict) or not missing.get("count"):
        return ""
    names = [_escape_inline(str(name)) for name in missing.get("names") or []]
    more = missing["count"] - len(names)
    return (f"- **Not in the worktree** ({missing['count']} untracked or ignored): " + ", ".join(names)
            + (f" (+{more} more)" if more > 0 else "") + "\n")


def _worktree_result_lines(view: dict) -> str:
    """What the Master has to know and do after an execute job in a worktree."""
    tree = view.get("worktree")
    if not tree:
        return ""
    result = view.get("result") or {}
    path, base = tree.get("path"), str(tree.get("base"))[:12]
    changes = result.get("changes") if isinstance(result.get("changes"), dict) else {}
    git_info = changes.get("git") if isinstance(changes.get("git"), dict) else {}
    lines = ""
    if git_info.get("branch_before") != git_info.get("branch_after"):
        lines += ("- **Worktree Warning**: the branch of the worktree was switched during the job "
                  "(see Git above); the Worker was told not to\n")
    if git_info.get("head_before") != git_info.get("head_after"):
        lines += ("- **Worktree Warning**: HEAD of the worktree moved during the job, for example by a commit "
                  "(see Git above); the Worker was told not to\n")
    if _did_checks_run(result):
        lines += ("- **Checks Caution**: the checks ran in the worktree; a package installed in editable mode can "
                  "still import the code of the main checkout\n")
        checks_block = _checks_block(result)
        if checks_block["passed"] != checks_block["total"]:
            lines += _worktree_missing_line(tree)
    return (lines + f"- **Integration**: the bridge committed and merged nothing. Review with "
            f"`git -C \"{path}\" status` and `git -C \"{path}\" diff {base}`, commit there, "
            f"then merge {tree.get('branch')}\n"
            f"- **Outside the worktree**: writes there are not covered by this report; run "
            f"`git -C \"{tree.get('source_dir')}\" status` in the main checkout too\n")


MAX_POLL_PATHS = 40
MAX_CLAIM_CHARS = 300
_VISIBLE_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}
_FILES_CLAIM_RE = re.compile(r"\A[>*#-]* *\*{0,2}(Files changed\*{0,2}\s*:.*)\Z", re.IGNORECASE | re.DOTALL)


def _escape_inline(value: str) -> str:
    """Escapes every line break (ASCII and Unicode) and control character so Worker-controlled
    paths or claims stay on one line and make hidden characters visible."""
    out = []
    for ch in value:
        if ch in _VISIBLE_ESCAPES:
            out.append(_VISIBLE_ESCAPES[ch])
            continue
        code = ord(ch)
        cat = unicodedata.category(ch)
        if code < 32 or 0x7F <= code <= 0x9F or cat in ("Cc", "Cf", "Cs", "Zl", "Zp"):
            if code < 0x80:
                out.append(f"\\x{code:02x}")
            elif code <= 0xFFFF:
                out.append(f"\\u{code:04x}")
            else:
                out.append(f"\\U{code:08x}")
        else:
            out.append(ch)
    return "".join(out)


def _model_block(request: dict, result: Optional[dict]) -> Optional[dict]:
    """The model block of result.json, else what request.json asked for, else None."""
    block = result.get("model") if isinstance(result, dict) else None
    if isinstance(block, dict):
        return block
    if not (request.get("model") or request.get("effort")):
        return None
    return {"requested": request.get("model"), "effort": request.get("effort"), "reported": None, "warning": None}


def _model_line(data: dict) -> str:
    """Requested is never "used": the CLI decides. Only a result can say what was reported."""
    block = data.get("model")
    if not isinstance(block, dict):
        return ""
    requested = [label + _escape_inline(str(value))
                 for label, value in (("", block.get("requested")), ("effort ", block.get("effort"))) if value]
    parts = ["requested " + ", ".join(requested)] if requested else []
    reported = block.get("reported")
    if isinstance(reported, list) and reported:
        parts.append("reported by the CLI: " + ", ".join(_escape_inline(str(name)) for name in reported))
    elif isinstance((data.get("result") or {}).get("model"), dict):
        parts.append("not reported")
    if block.get("warning"):
        parts.append("warning: " + _escape_inline(str(block["warning"])))
    return f"- **Model**: {' | '.join(parts)}\n" if parts else ""


def _extract_files_claim(response: str) -> Optional[str]:
    """Last 'Files changed:' line from the Worker's response, visibly escaped and cut at 300 chars."""
    if not isinstance(response, str) or not response:
        return None
    found = None
    for raw_line in re.split(r"\r\n|\n", response):
        trimmed = raw_line.strip(" ")
        match = _FILES_CLAIM_RE.match(trimmed)
        if match:
            found = match.group(1).strip(" ")
    if found is None:
        return None
    escaped = _escape_inline(found)
    if len(escaped) > MAX_CLAIM_CHARS:
        escaped = escaped[:MAX_CLAIM_CHARS - 3] + "..."
    return escaped


def _format_change_list(label: str, paths: list, total_count: int, result_path: str) -> str:
    if total_count <= 0:
        return ""
    shown = [_escape_inline(str(p)) for p in paths[:MAX_POLL_PATHS]]
    line = f"  - **{label}** ({total_count}): " + ", ".join(shown)
    if total_count > len(shown):
        more = total_count - len(shown)
        line += f" (+{more} more; see `{_escape_inline(result_path)}`)"
    return line + "\n"


def _format_aux_list(label: str, items: list, result_path: str) -> str:
    shown = [_escape_inline(str(p)) for p in items[:MAX_POLL_PATHS]]
    line = f"- **{label}**: " + ", ".join(shown)
    if len(items) > len(shown):
        line += f" (+{len(items) - len(shown)} more; see `{_escape_inline(result_path)}`)"
    return line + "\n"


def _format_not_scanned_line(items: list, result_path: str) -> str:
    if items:
        shown = [_escape_inline(str(p)) for p in items[:MAX_POLL_PATHS]]
        body = ", ".join(shown)
        if len(items) > len(shown):
            body += f" (+{len(items) - len(shown)} more; see `{_escape_inline(result_path)}`)"
    else:
        body = "none"
    return f"- **Not scanned**: {body} (only this directory was checked)\n"


def _checks_block(result: dict) -> Optional[dict]:
    block = result.get("checks") if isinstance(result, dict) else None
    if not isinstance(block, dict) or not isinstance(block.get("items"), list):
        return None
    items = block["items"]
    if type(block.get("passed")) is not int or type(block.get("total")) is not int:
        passed = sum(isinstance(it, dict) and it.get("outcome") == "passed" for it in items)
        return dict(block, passed=passed, total=len(items))
    return block


def _did_checks_run(result: dict) -> bool:
    chk = _checks_block(result)
    if not isinstance(chk, dict) or chk.get("skipped") is not None:
        return False
    items = chk.get("items")
    return isinstance(items, list) and any(
        isinstance(it, dict) and (it.get("outcome") != "not_run" or it.get("log")) for it in items
    )


def _changes_lines(view: dict) -> str:
    result = view.get("result") or {}
    changes = result.get("changes") if isinstance(result.get("changes"), dict) else None
    result_path = os.path.join(view["job_dir"], "result.json") if view.get("job_dir") else "result.json"
    claim = _extract_files_claim(result.get("response") or "")
    claim_display = f'"{claim}"' if claim is not None else "(no Files changed line)"
    before_note = "; list of changed files was taken before the checks ran" if _did_checks_run(result) else ""

    if changes is None or changes.get("available") is not True:
        reason = _escape_inline(str(changes.get("reason") or "not recorded")) if changes else "not recorded"
        inc = ("; possibly incomplete (Worker process tree was not confirmed empty)"
               if (changes and changes.get("incomplete")) else "")
        lines = (f"- **Observed Changes** (by the Worker or anyone else{before_note}): "
                 f"unavailable ({reason}){inc} | Worker claim: {claim_display}\n")
        if changes is not None:
            if changes.get("unreadable"):
                lines += _format_aux_list("Unreadable (left out of comparison)",
                                          changes["unreadable"], result_path)
            if changes.get("not_scanned"):
                lines += _format_aux_list("Not scanned", changes["not_scanned"], result_path)
        return lines

    counts = changes.get("counts") if isinstance(changes.get("counts"), dict) else {}
    c_cnt = counts.get("created", 0)
    m_cnt = counts.get("modified", 0)
    d_cnt = counts.get("deleted", 0)
    ig_cnt = counts.get("ignored")
    inc = ("; possibly incomplete (Worker process tree was not confirmed empty)"
           if changes.get("incomplete") else "")

    if c_cnt == 0 and m_cnt == 0 and d_cnt == 0 and (ig_cnt or 0) == 0:
        lines = (f"- **Observed Changes** (by the Worker or anyone else{before_note}): "
                 f"no file changed in the scanned folders{inc} | Worker claim: {claim_display}\n")
    else:
        ig_label = "ignored: could not be separated" if ig_cnt is None else f"{ig_cnt} ignored"
        lines = (f"- **Observed Changes** (by the Worker or anyone else{before_note}): "
                 f"{c_cnt} created, {m_cnt} modified, {d_cnt} deleted, {ig_label}{inc} | "
                 f"Worker claim: {claim_display}\n")
        lines += _format_change_list("Created", changes.get("created") or [], c_cnt, result_path)
        lines += _format_change_list("Modified", changes.get("modified") or [], m_cnt, result_path)
        lines += _format_change_list("Deleted", changes.get("deleted") or [], d_cnt, result_path)
        if ig_cnt is None:
            lines += ("  - **Ignored**: ignored files could not be separated; "
                      "changed paths remain in the lists above\n")
        elif ig_cnt > 0:
            lines += _format_change_list("Ignored", changes.get("ignored") or [], ig_cnt, result_path)

    if changes.get("unreadable"):
        lines += _format_aux_list("Unreadable (left out of comparison)",
                                  changes["unreadable"], result_path)

    git_info = changes.get("git") if isinstance(changes.get("git"), dict) else None
    if git_info is not None:
        repo = git_info.get("repository", "same")
        hb, ha = git_info.get("head_before"), git_info.get("head_after")
        bb, ba = git_info.get("branch_before"), git_info.get("branch_after")
        if repo == "created":
            lines += "- **Git**: a Git repository was created during the job\n"
        elif repo == "removed":
            lines += "- **Git**: the Git repository was removed during the job\n"
        elif repo == "different":
            lines += "- **Git**: the Git repository changed to a different repository during the job\n"
        elif repo != "same":
            lines += f"- **Git**: repository {_escape_inline(str(repo))}\n"
        elif hb != ha or bb != ba:
            b_before = _escape_inline(str(bb)) if bb else ("(detached)" if hb else "(unborn)")
            b_after = _escape_inline(str(ba)) if ba else ("(detached)" if ha else "(unborn)")
            h_before = _escape_inline(str(hb)[:12]) if hb else "none"
            h_after = _escape_inline(str(ha)[:12]) if ha else "none"
            branch_part = f"branch {b_before} -> {b_after}" if bb != ba else f"branch {b_after}"
            head_part = f"HEAD {h_before} -> {h_after}" if hb != ha else f"HEAD {h_after}"
            ca = git_info.get("commits_ahead")
            commits_part = (f"HEAD is {ca} commit(s) ahead of where it was"
                            if ca is not None else "old HEAD is not an ancestor of new HEAD")
            lines += f"- **Git**: {branch_part} | {head_part} | {commits_part}\n"

    lines += _format_not_scanned_line(changes.get("not_scanned") or [], result_path)
    return lines


def _checks_summary_lines(result: dict) -> str:
    chk = _checks_block(result)
    if not isinstance(chk, dict):
        return ""
    items = chk.get("items") if isinstance(chk.get("items"), list) else []
    passed = chk.get("passed", 0)
    total = chk.get("total", len(items))
    skipped = chk.get("skipped")
    complete = bool(chk.get("complete"))
    dur = _duration(chk.get("duration_s"))

    if skipped is not None:
        return f"- **Checks run by the bridge**: skipped ({_escape_inline(str(skipped))})\n"
    if not _did_checks_run(result):
        return f"- **Checks run by the bridge**: not completed (interrupted before any check started; 0/{total} passed)\n"

    if not complete:
        lines = f"- **Checks run by the bridge**: {passed}/{total} passed (not completed; {dur})\n"
    elif passed == total:
        lines = f"- **Checks run by the bridge**: {passed}/{total} passed ({dur})\n"
    else:
        lines = f"- **Checks run by the bridge**: {passed}/{total} passed ({total - passed} did not pass; {dur})\n"

    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        outcome = _escape_inline(str(item.get("outcome") or "not_run"))
        ec = item.get("exit_code")
        ec_part = f"exit code {ec}" if ec is not None else "no exit code"
        d_part = _duration(item.get("duration_s"))
        det = f", {_escape_inline(str(item['detail']))}" if item.get("detail") else ""
        cmd = _escape_inline(str(item.get("command") or ""))
        lines += f"  - [{idx}/{total}] **{outcome}** ({ec_part}, {d_part}{det}) — {cmd}\n"
    return lines


def _checks_output_section(result: dict) -> str:
    if not _did_checks_run(result):
        return ""
    chk = result["checks"]
    items = chk.get("items") if isinstance(chk.get("items"), list) else []
    blocks = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict) or (item.get("outcome") == "not_run" and not item.get("log")):
            continue
        outcome = _escape_inline(str(item.get("outcome") or ""))
        cmd = _escape_inline(str(item.get("command") or ""))
        log_p = _escape_inline(str(item.get("log") or "none"))
        header = f"  [{idx}/{len(items)}] {outcome} (log: {log_p}) — {cmd}"
        tail = item.get("tail") if isinstance(item.get("tail"), list) else []
        if tail:
            indented = "\n".join("    " + _escape_inline(str(line)) for line in tail)
        elif item.get("detail"):
            indented = "    (" + _escape_inline(str(item["detail"])) + ")"
        else:
            indented = "    (no output)"
        blocks.append(header + "\n" + indented)
    if not blocks:
        return ""
    return "\n\n#### Check Output (last lines):\n" + "\n".join(blocks)


def format_job(view: dict) -> str:
    """A job for the Master: progress while it runs, the Worker's answer once it has ended."""
    if view["state"] == RUNNING:
        phase = view.get("phase")
        is_checking = isinstance(phase, str) and phase.startswith("checks ")
        beat = view.get("heartbeat")
        text = (f"### [WORKER JOB RUNNING]\n{_common_lines(view)}{_worktree_line(view.get('worktree'))}"
                + _model_line(view) +
                f"- **Phase**: {phase} ({view.get('liveness')}"
                + (f": {view['liveness_detail']}" if view.get("liveness_detail") else "") + ")\n")
        if is_checking:
            wf = view.get("worker_finished") or {}
            w_state = wf.get("state") or SUCCEEDED
            w_status = wf.get("status") or "NOT_DECLARED"
            cur_cmd = wf.get("current_command")
            cmd_part = f": {_escape_inline(str(cur_cmd))}" if cur_cmd else ""
            text += (f"- **Worker Turn**: finished (State: {w_state}, Status: {w_status}); "
                     f"running {phase}{cmd_part}\n")
        if beat:
            if is_checking:
                text += (f"- **Heartbeat**: #{beat.get('seq')} {beat.get('age_s')}s ago, elapsed "
                         f"{beat.get('elapsed_s')}s, stdout {beat.get('stdout_bytes')} B, "
                         f"stderr {beat.get('stderr_bytes')} B, worker alive: {beat.get('worker_alive')}\n")
            else:
                text += (f"- **Heartbeat**: #{beat.get('seq')} {beat.get('age_s')}s ago, elapsed "
                         f"{beat.get('elapsed_s')}s of {view.get('timeout_seconds')}s, stdout {beat.get('stdout_bytes')} B, "
                         f"stderr {beat.get('stderr_bytes')} B, worker alive: {beat.get('worker_alive')}\n")
        else:
            text += "- **Heartbeat**: none yet\n"
        if view.get("cancel_requested"):
            if is_checking:
                text += "- **Cancel**: requested; stopping remaining checks while keeping the Worker's result\n"
            elif phase == "finalizing" and view.get("checks_requested"):
                text += "- **Cancel**: the Worker's result is kept and the checks will not run\n"
            elif phase == "finalizing":
                text += "- **Cancel**: requested after the Worker ended; the job keeps its own final state\n"
            else:
                text += "- **Cancel**: requested, waiting for the runner\n"
        if view.get("liveness") == "worker_orphaned":
            text += ("- **Orphan Warning**: the runner is gone but the worker process is still running; nothing can "
                     "stop it from here. The job stays RUNNING until that process ends.\n")
        if view.get("runner_in_job"):
            text += ("- **Lifetime Warning**: the runner is inside a Job Object inherited from the bridge and "
                     "may not survive it\n")
        return text + f"- **Next**: worker_poll(job_id=\"{view['job_id']}\", wait_seconds=60)\n"

    result = view.get("result") or {}
    text = (f"### [WORKER RESULT ENVELOPE]\n{_common_lines(view)}{_worktree_line(view.get('worktree'))}"
            + _model_line(view) +
            f"- **Turn Duration**: {_duration(result.get('turn_duration_s'))} "
            f"(Session Lifetime: {_duration(result.get('session_lifetime_s'))})\n"
            + _telemetry_lines(view)
            + f"{_exit_lines(view)}")
    if view.get("kind") == "plan":
        text += f"- **Filesystem Integrity**: {_integrity(view)[0]}\n"
    elif view.get("kind") == "execute" or isinstance(result.get("changes"), dict):
        text += _changes_lines(view)
        text += _checks_summary_lines(result)
        text += _worktree_result_lines(view)
    text += _checks_output_section(result)
    text += f"\n#### Worker Response:\n{result.get('response') or '(none)'}"
    if result.get("stderr_tail"):
        text += "\n\n#### Stderr (last lines):\n" + "\n".join(result["stderr_tail"])
    return text


def _integrity(view: dict) -> tuple:
    """(one-line integrity status, notice block) of a plan job."""
    rollback = view.get("rollback")
    if rollback is None:
        return ("PENDING - the snapshot rollback has NOT been performed yet; it runs when the job is "
                "polled after it ends"), ""
    notice = ""
    if tampered(rollback):
        notice += (f"\n> [!CAUTION]\n"
                   f"> **SECURITY / INTEGRITY NOTICE**: files changed during planning, by the Worker or by someone "
                   f"else working in the directory:\n"
                   f"> - Created: {rollback['created']}\n"
                   f"> - Modified: {rollback['modified']}\n"
                   f"> - Deleted: {rollback['deleted']}\n"
                   f"> All of them were reverted. The created and modified versions are kept in "
                   f"`{os.path.join(view['job_dir'], REVERTED_DIR)}` until the job is cleaned up.\n")
    if rollback.get("skipped"):
        notice += (f"\n> **Not reverted** (changed after the planning turn had ended): {rollback['skipped']}\n")
    if rollback.get("failed"):
        notice += f"\n> **ROLLBACK INCOMPLETE** - these files could not be restored: {rollback['failed']}\n"
    if rollback.get("failed"):
        status = "INCOMPLETE (some files could not be restored)"
    elif tampered(rollback):
        status = "Protected (modifications reverted)"
    else:
        status = "Verified (0 modifications)"
    return status, notice


def format_plan(view: dict) -> str:
    if view["state"] == RUNNING:
        return ("### [WORKER PLAN STILL RUNNING]\n"
                "The planning turn did not end in time; its job is still active and the snapshot rollback "
                "is pending.\n" + format_job(view))
    result = view.get("result") or {}
    integrity, notice = _integrity(view)
    return (f"### [WORKER PROPOSED PLAN]\n"
            f"- **Worker**: {view.get('worker') or 'unknown'}\n"
            f"- **Status**: {'SUCCESS' if view['state'] == SUCCEEDED else 'FAILED'}\n"
            f"- **Job ID**: `{view['job_id']}` ({view['state']})\n"
            f"- **Conversation ID**: `{view.get('conversation_id') or ''}`\n"
            f"- **Directory**: `{view.get('working_dir')}`\n"
            f"{_worktree_line(view.get('worktree'))}{_worktree_missing_line(view.get('worktree'), only_created=True)}"
            + _model_line(view) +
            f"- **Turn Duration**: {_duration(result.get('turn_duration_s'))} "
            f"(Session Lifetime: {_duration(result.get('session_lifetime_s'))})\n"
            + _telemetry_lines(view)
            + f"- **Filesystem Integrity**: {integrity}\n"
            f"{_exit_lines(view)}"
            f"{notice}\n"
            f"#### Worker Proposed Plan:\n{result.get('response') or '(none)'}"
            + ("\n\n#### Stderr (last lines):\n" + "\n".join(result["stderr_tail"]) if result.get("stderr_tail") else ""))


def format_started(started: dict) -> str:
    conversation = started.get("conversation_id")
    meta_line = _metadata_line(started)
    return (f"### [WORKER JOB STARTED]\n"
            f"- **Worker**: {started.get('worker') or 'unknown'}\n"
            f"- **Job ID**: `{started['job_id']}`\n"
            f"- **State**: {RUNNING}\n"
            f"- **Directory**: `{started['working_dir']}`\n"
            f"{_worktree_line(started.get('worktree'))}{_worktree_missing_line(started.get('worktree'), only_created=True)}"
            f"- **Conversation ID**: "
            + (f"`{conversation}` (resuming)" if conversation else "(new session; reported when the job ends)") + "\n"
            + _model_line(started)
            + meta_line
            + f"- **Timeout**: {started['timeout_seconds']}s\n"
            f"- **Next**: worker_poll(job_id=\"{started['job_id']}\", wait_seconds=60) until the State is no "
            f"longer RUNNING. The Worker keeps running if this call or the bridge ends.\n")


def format_cancel(outcome: dict) -> str:
    view = outcome["job"]
    phase = view.get("phase")
    if not outcome["accepted"]:
        head = f"### [WORKER CANCEL NOT NEEDED]\nThe job had already ended ({view['state']}).\n"
    elif isinstance(phase, str) and phase.startswith("checks "):
        head = ("### [WORKER CHECKS CANCEL REQUESTED]\n"
                "Only the verification checks stop; the Worker has already finished and its result is kept.\n")
    elif phase == "finalizing" and view.get("checks_requested"):
        head = ("### [WORKER CHECKS CANCEL REQUESTED]\n"
                "The Worker's result is kept and the checks will not run.\n")
    elif phase == "finalizing" or view.get("state") != RUNNING:
        head = ("### [WORKER CANCEL LATE]\n"
                "The Worker has already ended and the runner is finalizing; "
                "the job keeps its own final state.\n")
    else:
        head = ("### [WORKER CANCEL REQUESTED]\n"
                "The request is persisted; the runner ends the Worker process tree and the job becomes CANCELLED.\n")
    return head + format_job(view)


def format_jobs(jobs: List[dict]) -> str:
    if not jobs:
        return "### [WORKER JOBS]\n(no job matches)"
    lines = [f"### [WORKER JOBS] ({len(jobs)})"]
    for job in jobs:
        lines.append(f"- `{job['job_id']}` **{job['state']}**"
                     + (f" [{job['worker']}]" if job.get("worker") else "")
                     + (f" ({job['phase']})" if job.get("phase") else "")
                     + (f" exit: {job['exit_reason']}" if job.get("exit_reason") else "")
                     + f" | dir: `{job.get('working_dir')}` | created: {job.get('created_at')}"
                     + f" | ended: {job.get('ended_at')} | conversation: `{job.get('conversation_id')}`"
                     + (f" | error: {job['error']}" if job.get("error") else ""))
    return "\n".join(lines)


def format_cleanup(report: dict) -> str:
    verb = "Would delete" if report["dry_run"] else "Deleted"
    kept = {}
    for reason in report["kept"].values():
        reason = reason.split(":")[0]
        kept[reason] = kept.get(reason, 0) + 1
    lines = [f"### [WORKER JOBS CLEANUP] ({'DRY RUN - nothing was deleted' if report['dry_run'] else 'EXECUTED'})",
             f"- **{verb}**: {len(report['deleted'])}"]
    lines += [f"  - `{job_id}`" for job_id in report["deleted"]]
    lines.append(f"- **Kept**: {len(report['kept'])} "
                 + (f"({', '.join(f'{reason}: {count}' for reason, count in sorted(kept.items()))})" if kept else ""))
    if report["dry_run"] and report["deleted"]:
        lines.append("- Run again with dry_run=false to delete them.")
    return "\n".join(lines)


def format_stats(stats: dict) -> str:
    """Compares Workers on what the ledger recorded. Worker outcomes are claims; checks come from the bridge."""
    if not stats:
        return "- Worker statistics: none yet\n"

    def share(part, whole):
        return f"{100 * part / whole:.0f}% ({part}/{whole})" if whole else "n/a"

    text = ("- Worker statistics (execute jobs; SUCCESS is the Worker's claim, "
            "checks all passed comes from the bridge, not from the Worker):\n")
    for name, row in sorted(stats.items()):
        tokens = f"{row['avg_tokens']:,.0f}" if row["avg_tokens"] is not None else "n/a"
        text += (f"  - **{name}**: {row['jobs']} jobs | claimed SUCCESS {share(row['success'], row['jobs'])} | "
                 f"rework rounds {share(row['rework'], row['with_round'])} | "
                 f"checks all passed {share(row.get('checks_all_passed', 0), row.get('with_checks', 0))} | "
                 f"average {_duration(row['avg_duration_s'])}, {tokens} tokens\n")
    return text


def format_health(info: dict) -> str:
    sessions, startup = info["sessions"], info["startup"]
    session_lines = []
    session_count = 0
    for worker_name in sorted(sessions):
        for directory, cid in sorted(sessions[worker_name].items()):
            session_lines.append(f"  - **{worker_name}**: `{directory}` -> `{cid}`")
            session_count += 1
    session_list = "\n".join(session_lines) or "  (None)"
    counts = ", ".join(f"{state}: {count}" for state, count in sorted(info["jobs"].items())) or "none"
    text = (f"Master-Worker Bridge is {'ONLINE' if info['online'] else 'DEGRADED'} "
            f"(Master-Worker Architecture, persistent jobs).\n"
            f"- Workers:\n")
    for name, w in info["workers"].items():
        if w["found"]:
            state_label = "OK" if w["ok"] else "ERROR"
            text += f"  - **{name}**: {state_label} | path: `{w['path']}` | version: {w['version']}\n"
        else:
            text += f"  - **{name}**: NOT FOUND | {w['version']}\n"
    text += (f"- Job store: `{info['store_root']}`\n"
             f"- Jobs: {counts}\n")
    for job in info.get("running") or []:
        w_label = f" ({job['worker']})" if job.get("worker") else ""
        text += f"  - RUNNING `{job['job_id']}`{w_label} on `{job.get('working_dir')}` (created {job.get('created_at')})\n"
    text += format_stats(info.get("stats") or {})
    if info.get("jobs_error"):
        text += f"- Job store error: {info['jobs_error']}\n"
    text += (f"- Startup recovery ({startup['at']}): {len(startup['running'])} still running, "
             f"{len(startup['recovered'])} settled, {len(startup['corrupt'])} unreadable, "
             f"{len(startup['unsettled_plans'])} plan rollback(s) pending\n")
    for item in startup["recovered"]:
        text += f"  - `{item['job_id']}` -> {item['state']} ({item['detail']})\n"
    if startup.get("error"):
        text += f"  - recovery error: {startup['error']}\n"
    if info.get("bridge_in_job"):
        text += ("- Lifetime Warning: this bridge runs inside a Job Object; runners inherit it and may be ended "
                 "together with the bridge.\n")
    return text + f"- Active Cached Sessions ({session_count}):\n{session_list}\n"
