"""
Persistent job store for the master-worker bridge: job directories, atomic JSON, one active
job per working directory, recovery after a bridge/runner death, cancel requests, cleanup.

    %LOCALAPPDATA%\\master-worker-bridge\\
        jobs\\<job-id>\\   request.json prompt.txt status.json [bootstrap.json bootstrap.log
                          heartbeat.json result.json stdout.log stderr.log runner.log runner.lock
                          cancel.request]
        locks\\<hash>.lock one per working directory that has a non-terminal job

The store never starts a Worker CLI, never owns a Job Object and never parses Worker output:
that is runner.py. It only reads the evidence the runner leaves behind.

Recovery is conservative. A RUNNING job becomes CRASHED only when its runner is provably gone
(PID + creation time) and the worker process is provably gone as well; if the worker process
is still alive the job stays RUNNING and is reported as orphaned. Terminal jobs are never
modified.
"""

import contextlib
import ctypes
import hashlib
import json
import msvcrt
import os
import re
import shutil
import time
import uuid
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from typing import Iterator, List, Optional

import winjob

SCHEMA = 1
RUNNING, SUCCEEDED, WORKER_FAILED = "RUNNING", "SUCCEEDED", "WORKER_FAILED"
TIMED_OUT, CANCELLED, CRASHED = "TIMED_OUT", "CANCELLED", "CRASHED"
TERMINAL_STATES = frozenset({SUCCEEDED, WORKER_FAILED, TIMED_OUT, CANCELLED, CRASHED})
RUNNER_FINAL_STATES = frozenset({SUCCEEDED, WORKER_FAILED, TIMED_OUT, CANCELLED})
CORRUPT = "CORRUPT"                 # reported by list_jobs for a job whose status.json is unusable

STARTUP_GRACE_S = 30.0              # a job without runner evidence may still be starting
WORKER_EXIT_GRACE_S = 3.0           # time allowed for kill-on-close to end the worker after the runner died
GUARD_TIMEOUT_S = 30.0
PROMPT_TRANSPORTS = ("auto", "argv", "file")

_JOB_ID_RE = re.compile(r"[0-9a-f]{32}")


class JobStoreError(Exception):
    """Base class for job store errors."""


class InvalidJobId(JobStoreError, ValueError):
    """The job id is not one this store could have generated (also blocks path traversal)."""


class JobNotFound(JobStoreError, LookupError):
    pass


class JobCorrupt(JobStoreError):
    """A job file is missing or is not the JSON object it should be."""


class DirectoryBusy(JobStoreError):
    """The working directory (or a parent / child of it) already has a non-terminal job."""

    def __init__(self, owner_job_id: str, owner_working_dir: str, working_dir: str):
        super().__init__(f"working directory '{working_dir}' is busy: job {owner_job_id} is active on "
                         f"'{owner_working_dir}'")
        self.owner_job_id = owner_job_id
        self.owner_working_dir = owner_working_dir


# ---- time -------------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso(value) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ---- atomic JSON ------------------------------------------------------------------------

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateFileW.restype = wintypes.HANDLE
_k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                             wintypes.DWORD, wintypes.HANDLE]
_k32.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_FILE_SHARE_ALL = 0x7                    # read | write | delete
_FILE_RENAME_INFO_EX = 22
_RENAME_REPLACE_POSIX = 0x1 | 0x2        # FILE_RENAME_FLAG_REPLACE_IF_EXISTS | FILE_RENAME_FLAG_POSIX_SEMANTICS


def open_shared(path: str):
    """Binary read handle opened with delete sharing, so it never blocks a concurrent replace."""
    handle = _k32.CreateFileW(path, 0x80000000, _FILE_SHARE_ALL, None, 3, 0, None)
    if not handle or handle == _INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    return os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDONLY), "rb")


def _posix_replace(source: str, target: str) -> None:
    """Rename over the target even while readers that used open_shared() still hold it open.
    (os.replace is refused on Windows whenever the target is open, whatever its sharing mode.)"""
    handle = _k32.CreateFileW(source, 0x00010000 | 0x00100000, _FILE_SHARE_ALL, None, 3, 0x80, None)
    if not handle or handle == _INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        name = os.path.abspath(target)

        class _RenameInfo(ctypes.Structure):
            _fields_ = [("Flags", wintypes.DWORD), ("RootDirectory", wintypes.HANDLE),
                        ("FileNameLength", wintypes.DWORD), ("FileName", ctypes.c_wchar * (len(name) + 1))]
        info = _RenameInfo()
        info.Flags, info.FileNameLength, info.FileName = _RENAME_REPLACE_POSIX, len(name) * 2, name
        if not _k32.SetFileInformationByHandle(handle, _FILE_RENAME_INFO_EX, ctypes.byref(info),
                                               ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _k32.CloseHandle(handle)


def write_json_atomic(path: str, data: dict, retry_seconds: float = 10.0) -> None:
    """Temp file in the same directory -> flush -> fsync -> atomic rename. Readers never see a
    partial file. A reader that opened the target without delete sharing (any plain open())
    delays the rename; it is retried until retry_seconds have passed, then the OSError is raised."""
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    deadline = time.monotonic() + retry_seconds
    while True:
        try:
            _posix_replace(tmp, path)
            return
        except OSError:
            try:
                os.replace(tmp, path)   # also covers filesystems without POSIX rename
                return
            except OSError:
                if time.monotonic() >= deadline:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                    raise
        time.sleep(0.005)


def read_json(path: str):
    """Loads a JSON file through open_shared(). Raises FileNotFoundError, OSError or ValueError."""
    for attempt in range(50):
        try:
            with open_shared(path) as f:
                data = f.read()
            break
        except PermissionError:
            if attempt == 49:
                raise
            time.sleep(0.01)
    return json.loads(data.decode("utf-8"))


# ---- helpers ----------------------------------------------------------------------------

def default_root() -> str:
    return os.path.join(os.environ["LOCALAPPDATA"], "master-worker-bridge")


def working_dir_key(path: str) -> str:
    """Canonical form of a directory used for locking: real path, case-folded, no trailing separator."""
    return os.path.normcase(os.path.realpath(path)).rstrip("\\/")


def _overlaps(key_a: str, key_b: str) -> bool:
    return key_a == key_b or key_a.startswith(key_b + os.sep) or key_b.startswith(key_a + os.sep)


def _process_ref(value) -> Optional[tuple]:
    """(pid, creation_time) from a status.json entry, or None when it cannot identify a process."""
    if not isinstance(value, dict):
        return None
    pid, created = value.get("pid"), value.get("creation_time")
    if type(pid) is not int or type(created) is not int or pid <= 0 or created <= 0:
        return None
    return pid, created


def _own_process_ref() -> dict:
    return {"pid": os.getpid(), "creation_time": winjob.process_creation_time(os.getpid())}


class JobStore:
    def __init__(self, root: Optional[str] = None):
        self.root = os.path.abspath(root or default_root())
        self.jobs_root = os.path.join(self.root, "jobs")
        self.locks_root = os.path.join(self.root, "locks")
        os.makedirs(self.jobs_root, exist_ok=True)
        os.makedirs(self.locks_root, exist_ok=True)
        self._jobs_real = os.path.realpath(self.jobs_root)
        self.startup_grace_s = STARTUP_GRACE_S
        self.worker_exit_grace_s = WORKER_EXIT_GRACE_S

    # ---- paths and raw access ----------------------------------------------------------

    def job_dir(self, job_id: str, must_exist: bool = True) -> str:
        """Directory of a job. The id must be one this store generates, and must resolve to a
        direct child of the jobs root: no traversal, separators, absolute paths or links."""
        if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
            raise InvalidJobId(f"invalid job id: {job_id!r}")
        path = os.path.join(self.jobs_root, job_id)
        if os.path.dirname(os.path.realpath(path)) != self._jobs_real:
            raise InvalidJobId(f"job id does not resolve inside the job store: {job_id!r}")
        if must_exist and not os.path.isdir(path):
            raise JobNotFound(f"job not found: {job_id}")
        return path

    @staticmethod
    def _new_job_id() -> str:
        """Random, independent of the working directory, safe as a directory name, never reused."""
        return uuid.uuid4().hex

    def _job_ids(self) -> List[str]:
        return [name for name in os.listdir(self.jobs_root)
                if _JOB_ID_RE.fullmatch(name) and os.path.isdir(os.path.join(self.jobs_root, name))]

    def _read(self, job_id: str, name: str, required: bool = True) -> Optional[dict]:
        path = os.path.join(self.job_dir(job_id), name)
        try:
            data = read_json(path)
        except FileNotFoundError:
            if required:
                raise JobCorrupt(f"job {job_id}: {name} is missing") from None
            return None
        except (OSError, ValueError) as error:
            raise JobCorrupt(f"job {job_id}: {name} is not readable JSON ({error})") from error
        if not isinstance(data, dict):
            raise JobCorrupt(f"job {job_id}: {name} does not contain a JSON object")
        return data

    @contextlib.contextmanager
    def _guard(self) -> Iterator[None]:
        """Store-wide mutex across threads, processes and bridges: a byte-range lock on
        locks\\.guard. Windows releases it by itself if the holder dies."""
        handle = open(os.path.join(self.locks_root, ".guard"), "a+b")
        try:
            deadline = time.monotonic() + GUARD_TIMEOUT_S
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise JobStoreError("the job store is locked by another process") from None
                    time.sleep(0.01)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            handle.close()

    # ---- queries -----------------------------------------------------------------------

    def get_status(self, job_id: str) -> dict:
        return self._read(job_id, "status.json")

    def get_request(self, job_id: str) -> dict:
        return self._read(job_id, "request.json")

    def get_result(self, job_id: str) -> Optional[dict]:
        """result.json, or None while the job has no result yet."""
        return self._read(job_id, "result.json", required=False)

    def get_heartbeat(self, job_id: str) -> Optional[dict]:
        return self._read(job_id, "heartbeat.json", required=False)

    def get_job(self, job_id: str) -> dict:
        return {"job_id": job_id, "job_dir": self.job_dir(job_id), "request": self.get_request(job_id),
                "status": self.get_status(job_id), "heartbeat": self.get_heartbeat(job_id),
                "result": self.get_result(job_id)}

    def list_jobs(self, working_dir: Optional[str] = None, state: Optional[str] = None, limit: int = 10,
                  recover: bool = True) -> List[dict]:
        """Newest first. With recover=True every RUNNING job is checked first (see recover())."""
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        wanted_key = working_dir_key(working_dir) if working_dir else None
        jobs = []
        for job_id in self._job_ids():
            summary = {"job_id": job_id, "worker": None, "state": CORRUPT, "phase": None, "working_dir": None,
                       "created_at": None, "ended_at": None, "conversation_id": None, "exit_reason": None}
            try:
                status = self.get_status(job_id)
                if recover and status.get("state") == RUNNING:
                    self.recover(job_id)
                    status = self.get_status(job_id)
                request = self._read(job_id, "request.json", required=False) or {}
                exit_info = status.get("exit") if isinstance(status.get("exit"), dict) else {}
                summary.update(worker=request.get("worker") or status.get("worker"),
                               state=status.get("state") if isinstance(status.get("state"), str) else CORRUPT,
                               phase=status.get("phase"), working_dir=request.get("working_dir"),
                               created_at=status.get("created_at") or request.get("created_at"),
                               ended_at=status.get("ended_at"), conversation_id=status.get("conversation_id"),
                               exit_reason=exit_info.get("reason"))
            except JobStoreError as error:
                summary["error"] = str(error)
            if state is not None and summary["state"] != state:
                continue
            if wanted_key is not None and (not isinstance(summary["working_dir"], str)
                                           or working_dir_key(summary["working_dir"]) != wanted_key):
                continue
            jobs.append(summary)
        jobs.sort(key=lambda job: (str(job["created_at"] or ""), job["job_id"]), reverse=True)
        return jobs[:limit]

    # ---- creation ----------------------------------------------------------------------

    def create_job(self, working_dir: str, prompt: str, worker_path: str, *, worker: str,
                   conversation_id: Optional[str] = None, continue_session: bool = False,
                   timeout_seconds: float = 900, use_sandbox: bool = False, prompt_transport: str = "auto",
                   extra: Optional[dict] = None) -> dict:
        """Creates jobs\\<job-id> with request.json, prompt.txt and status.json (RUNNING/starting)
        and takes the working-directory lock. Raises DirectoryBusy when the directory, a parent
        or a child of it has a non-terminal job. Returns {"job_id", "job_dir"}."""
        if not isinstance(working_dir, str) or not os.path.isdir(working_dir):
            raise JobStoreError(f"working directory does not exist: {working_dir!r}")
        if not isinstance(prompt, str) or not prompt.strip():
            raise JobStoreError("the prompt is empty")
        if not isinstance(worker, str) or not worker.strip():
            raise JobStoreError("the worker name is empty")
        if prompt_transport not in PROMPT_TRANSPORTS:
            raise JobStoreError(f"prompt_transport must be one of {PROMPT_TRANSPORTS}")
        working_dir = os.path.abspath(working_dir)
        key = working_dir_key(working_dir)

        while True:
            job_id = self._new_job_id()
            job_dir = self.job_dir(job_id, must_exist=False)
            try:
                os.mkdir(job_dir)       # fails if the id already exists: an id is never reused
                break
            except FileExistsError:
                continue
        try:
            with self._guard():
                self._acquire_lock(job_id, working_dir, key)
            try:
                created_at = now_iso()
                request = dict(extra or {})
                request.update({
                    "schema": SCHEMA, "job_id": job_id, "worker": worker, "working_dir": working_dir,
                    "working_dir_key": key, "conversation_id": conversation_id,
                    "continue_session": bool(continue_session), "timeout_seconds": timeout_seconds,
                    "worker_path": worker_path, "use_sandbox": bool(use_sandbox),
                    # Requested transport; the runner records the one it actually used in status/result.
                    "prompt_transport": prompt_transport, "prompt_chars": len(prompt),
                    "created_at": created_at, "created_by": _own_process_ref(),
                })
                with open(os.path.join(job_dir, "prompt.txt"), "w", encoding="utf-8", newline="") as f:
                    f.write(prompt)
                write_json_atomic(os.path.join(job_dir, "request.json"), request)
                write_json_atomic(os.path.join(job_dir, "status.json"), {
                    "schema": SCHEMA, "job_id": job_id, "worker": worker, "state": RUNNING, "phase": "starting",
                    "working_dir": working_dir, "conversation_id": conversation_id, "created_at": created_at})
            except BaseException:
                with self._guard():
                    self._drop_lock(job_id)
                raise
        except BaseException:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise
        return {"job_id": job_id, "job_dir": job_dir}

    # ---- working-directory locks -------------------------------------------------------

    def _lock_path(self, key: str) -> str:
        return os.path.join(self.locks_root, hashlib.sha256(key.encode("utf-8")).hexdigest()[:32] + ".lock")

    def _lock_files(self) -> List[str]:
        return [os.path.join(self.locks_root, name) for name in os.listdir(self.locks_root)
                if name.endswith(".lock")]

    def _read_lock(self, path: str) -> Optional[dict]:
        """The lock's content if it is well formed and consistent with its own file name."""
        try:
            data = read_json(path)
        except (OSError, ValueError):
            return None
        if (not isinstance(data, dict) or not isinstance(data.get("working_dir_key"), str)
                or not isinstance(data.get("job_id"), str) or not _JOB_ID_RE.fullmatch(data["job_id"])
                or self._lock_path(data["working_dir_key"]) != path):
            return None
        return data

    def _lock_owner(self, path: str) -> Optional[dict]:
        """Lock content, rebuilt from the jobs themselves when the lock file is damaged; None
        when no job can own it."""
        data = self._read_lock(path)
        if data is not None:
            return data if os.path.isdir(os.path.join(self.jobs_root, data["job_id"])) else None
        for job_id in self._job_ids():
            try:
                request = self._read(job_id, "request.json")
                key = request.get("working_dir_key")
                if (isinstance(key, str) and self._lock_path(key) == path
                        and self.get_status(job_id).get("state") not in TERMINAL_STATES):
                    return {"job_id": job_id, "working_dir": request.get("working_dir"), "working_dir_key": key}
            except JobStoreError:
                continue
        return None

    def _acquire_lock(self, job_id: str, working_dir: str, key: str) -> None:
        """Guard held. Frees locks whose job is terminal (after recovery) and refuses overlaps."""
        for path in self._lock_files():
            owner = self._lock_owner(path)
            if owner is None:
                os.remove(path)
                continue
            try:
                owner_state = self._recover(owner["job_id"])["state"]
            except JobStoreError:
                owner_state = CORRUPT   # cannot be assessed: keep the directory protected
            if owner_state in TERMINAL_STATES:
                if os.path.exists(path):
                    os.remove(path)
                continue
            if _overlaps(key, owner["working_dir_key"]):
                raise DirectoryBusy(owner["job_id"], str(owner.get("working_dir")), working_dir)
        target = self._lock_path(key)
        tmp = f"{target}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"schema": SCHEMA, "job_id": job_id, "working_dir": working_dir, "working_dir_key": key,
                       "acquired_at": now_iso(), "acquired_by": _own_process_ref()}, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.rename(tmp, target)      # on Windows this fails if the lock exists: exclusive and complete
        except FileExistsError:
            os.remove(tmp)
            raise DirectoryBusy("unknown", working_dir, working_dir) from None

    def _drop_lock(self, job_id: str) -> None:
        """Guard held. Removes the lock owned by job_id, if any."""
        for path in self._lock_files():
            data = self._read_lock(path)
            if data is not None and data["job_id"] == job_id:
                os.remove(path)

    def lock_owner(self, working_dir: str) -> Optional[str]:
        """Job id of the non-terminal job that blocks working_dir (itself, a parent or a child)."""
        key = working_dir_key(working_dir)
        with self._guard():
            for path in self._lock_files():
                owner = self._lock_owner(path)
                if owner is None or not _overlaps(key, owner["working_dir_key"]):
                    continue
                try:
                    if self._recover(owner["job_id"])["state"] in TERMINAL_STATES:
                        continue
                except JobStoreError:
                    pass
                return owner["job_id"]
        return None

    def release_lock(self, job_id: str) -> bool:
        """Releases the directory lock of a terminal job. A non-terminal job keeps its lock."""
        with self._guard():
            if self.get_status(job_id).get("state") not in TERMINAL_STATES:
                return False
            self._drop_lock(job_id)
            return True

    # ---- recovery ----------------------------------------------------------------------

    def recover(self, job_id: str) -> dict:
        """Checks a job against the evidence on disk and in the process table.

        Returns {"job_id", "state", "changed", "liveness", "detail"}; liveness is one of
        terminal, starting, runner_alive, worker_orphaned, recovered_result, crashed.
        Only a RUNNING job whose runner is gone can change, and only to a terminal state."""
        with self._guard():
            return self._recover(job_id)

    def recover_all(self) -> List[dict]:
        reports = []
        for job_id in self._job_ids():
            try:
                reports.append(self.recover(job_id))
            except JobStoreError as error:
                reports.append({"job_id": job_id, "state": CORRUPT, "changed": False, "liveness": "unknown",
                                "detail": str(error)})
        return reports

    def _recover(self, job_id: str) -> dict:
        def report(state, liveness, detail="", changed=False):
            return {"job_id": job_id, "state": state, "changed": changed, "liveness": liveness, "detail": detail}

        status = self.get_status(job_id)
        state = status.get("state")
        if state in TERMINAL_STATES:
            self._drop_lock(job_id)
            return report(state, "terminal")
        if state != RUNNING:
            raise JobCorrupt(f"job {job_id}: unknown state {state!r}")

        runner_ref = _process_ref(status.get("runner"))
        if runner_ref is not None and winjob.is_pid_alive(*runner_ref):
            # A stale heartbeat alone proves nothing while the runner is alive.
            return report(RUNNING, "runner_alive")
        bootstrap = None
        if status.get("runner") is None:
            # The runner has not recorded itself. bootstrap.json (written by the bootstrapper that
            # created it) says whether one exists at all; the bootstrapper itself is never the runner.
            try:
                bootstrap = self._read(job_id, "bootstrap.json", required=False)
            except JobCorrupt:
                bootstrap = None
            started_ref = _process_ref((bootstrap or {}).get("runner"))
            if started_ref is not None and winjob.is_pid_alive(*started_ref):
                return report(RUNNING, "starting",
                              f"runner (pid {started_ref[0]}) is alive, not recorded in status.json yet")
            created = parse_iso(status.get("created_at"))
            age = (datetime.now(timezone.utc) - created).total_seconds() if created else None
            if bootstrap is None and age is not None and age < self.startup_grace_s:
                return report(RUNNING, "starting", f"created {age:.0f}s ago, runner not recorded yet")

        # The runner is not alive. It may have finished normally since the first read.
        status = self.get_status(job_id)
        if status.get("state") in TERMINAL_STATES:
            self._drop_lock(job_id)
            return report(status["state"], "terminal")
        if runner_ref is None:
            runner_ref = _process_ref(status.get("runner"))     # it may have recorded itself meanwhile
            if runner_ref is not None and winjob.is_pid_alive(*runner_ref):
                return report(RUNNING, "runner_alive")

        evidence = {"runner": status.get("runner"), "runner_alive": False,
                    "worker_process": status.get("worker_process"), "phase": status.get("phase")}
        worker_ref = _process_ref(status.get("worker_process"))
        if worker_ref is not None:
            deadline = time.monotonic() + self.worker_exit_grace_s
            while winjob.is_pid_alive(*worker_ref) and time.monotonic() < deadline:
                time.sleep(0.1)
            if winjob.is_pid_alive(*worker_ref):
                # Never declare a job dead while the worker may still be changing the project.
                return report(RUNNING, "worker_orphaned",
                              f"runner is gone but worker (pid {worker_ref[0]}) is still alive")
        evidence["worker_alive"] = False if worker_ref is not None else None

        result_path = os.path.join(self.job_dir(job_id), "result.json")
        if os.path.exists(result_path):
            try:
                result = self.get_result(job_id)
            except JobCorrupt:
                result = None
            exit_info = result.get("exit") if result else None
            if (result and result.get("schema") == SCHEMA and result.get("job_id") == status.get("job_id")
                    and result.get("state") in RUNNER_FINAL_STATES and isinstance(exit_info, dict)
                    and isinstance(exit_info.get("reason"), str)):
                # The runner wrote its result and died before the final status: take the result.
                self._finalize(job_id, status, result["state"], dict(exit_info), evidence, result=result)
                return report(result["state"], "recovered_result", "status completed from result.json", True)
            self._finalize(job_id, status, CRASHED, {
                "reason": "recovery_ambiguous", "worker_exit_code": None,
                "detail": "result.json exists but is not a consistent runner result"}, evidence)
            return report(CRASHED, "crashed", "recovery_ambiguous", True)

        runner_unverifiable = status.get("runner") is not None and runner_ref is None
        worker_unverifiable = worker_ref is None and (status.get("worker_process") is not None
                                                      or status.get("phase") in ("running", "finalizing"))
        if runner_unverifiable or worker_unverifiable:
            what = "runner" if runner_unverifiable else "worker"
            self._finalize(job_id, status, CRASHED, {
                "reason": "recovery_ambiguous", "worker_exit_code": None,
                "detail": f"status.json does not identify the {what} process; no live process was found"},
                evidence)
            return report(CRASHED, "crashed", "recovery_ambiguous", True)

        reason = "runner_gone" if runner_ref is not None else "runner_not_started"
        if runner_ref is not None:
            detail = "the runner process no longer exists and the worker is not running"
        elif bootstrap is None:
            detail = "no runner ever recorded itself for this job; the worker was never launched"
        else:
            evidence["bootstrap"] = bootstrap
            started = bootstrap.get("runner") if isinstance(bootstrap.get("runner"), dict) else None
            if started:
                detail = (f"the runner (pid {started.get('pid')}) was created by the bootstrapper but ended "
                          f"before recording itself; the worker was never launched")
            else:
                detail = (f"the bootstrapper failed before a runner existed "
                          f"({bootstrap.get('error') or 'no error reported'}); the worker was never launched")
        self._finalize(job_id, status, CRASHED, {"reason": reason, "worker_exit_code": None, "detail": detail},
                       evidence)
        return report(CRASHED, "crashed", reason, True)

    def _finalize(self, job_id: str, status: dict, state: str, exit_info: dict, evidence: dict,
                  result: Optional[dict] = None) -> None:
        """Guard held. Writes the terminal status of a job whose runner is gone and frees its lock."""
        job_dir = self.job_dir(job_id)
        result_path = os.path.join(job_dir, "result.json")
        try:
            heartbeat = self.get_heartbeat(job_id)
        except JobCorrupt:
            heartbeat = None
        conversation_id = (result or {}).get("conversation_id") or status.get("conversation_id")
        had_result_file = os.path.exists(result_path)
        if result is None and not had_result_file:
            # No Worker result exists and none is invented: worker_status stays null.
            write_json_atomic(result_path, {
                "schema": SCHEMA, "job_id": status.get("job_id", job_id), "worker": status.get("worker"),
                "state": state, "worker_status": None, "conversation_id": conversation_id,
                "transport": {"exit_code": None}, "exit": exit_info,
                "turn_duration_s": None, "response": "", "response_chars": 0, "stderr_tail": [],
                "prompt_transport": status.get("prompt_transport"), "prompt_chars": status.get("prompt_chars"),
                "written_by": "recovery"})
        evidence = dict(evidence, at=now_iso(), by=_own_process_ref(), last_heartbeat=heartbeat,
                        result_json=("adopted" if result is not None else
                                     "inconsistent" if had_result_file else "written_by_recovery"))
        status = dict(status)
        status.update(state=state, phase=None, ended_at=now_iso(), exit=exit_info, conversation_id=conversation_id,
                      result_path=result_path, finalized_by="recovery", recovery=evidence)
        write_json_atomic(os.path.join(job_dir, "status.json"), status)
        self._drop_lock(job_id)

    # ---- cancel ------------------------------------------------------------------------

    def request_cancel(self, job_id: str) -> bool:
        """Persists a cancel request for the runner to pick up. False if the job is already terminal."""
        job_dir = self.job_dir(job_id)
        if self.get_status(job_id).get("state") in TERMINAL_STATES:
            return False
        write_json_atomic(os.path.join(job_dir, "cancel.request"),
                          {"schema": SCHEMA, "job_id": job_id, "requested_at": now_iso(),
                           "requested_by": _own_process_ref()})
        return True

    # ---- cleanup -----------------------------------------------------------------------

    def cleanup_jobs(self, older_than_days: float, dry_run: bool = True) -> dict:
        """Deletes terminal jobs that ended more than older_than_days ago. With dry_run (the
        default) nothing is deleted and "deleted" lists what would be. Jobs that are RUNNING,
        unreadable, recent or without an end time are always kept, with the reason."""
        if isinstance(older_than_days, bool) or not isinstance(older_than_days, (int, float)) or older_than_days < 0:
            raise ValueError("older_than_days must be a non-negative number")
        cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
        report = {"dry_run": bool(dry_run), "deleted": [], "kept": {}}
        with self._guard():
            for job_id in sorted(self._job_ids()):
                try:
                    status = self.get_status(job_id)
                except JobStoreError:
                    report["kept"][job_id] = "unreadable"
                    continue
                if status.get("state") not in TERMINAL_STATES:
                    report["kept"][job_id] = "not_terminal"
                    continue
                ended = parse_iso(status.get("ended_at"))
                if ended is None:
                    report["kept"][job_id] = "no_end_time"
                    continue
                if ended > cutoff:
                    report["kept"][job_id] = "recent"
                    continue
                if not dry_run:
                    job_dir = self.job_dir(job_id)
                    trash = os.path.join(self.jobs_root, f".deleting-{job_id}")
                    try:
                        os.rename(job_dir, trash)   # the job disappears in one step, then is removed
                        shutil.rmtree(trash)
                    except OSError as error:
                        report["kept"][job_id] = f"delete_failed: {error}"
                        continue
                    self._drop_lock(job_id)
                report["deleted"].append(job_id)
        return report
