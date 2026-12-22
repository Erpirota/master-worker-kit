"""
Worker job runner for the master-worker bridge.

One runner process owns one job. It is started for the bridge by bootstrap.py, which exits at
once, so the runner is not in the bridge's process tree and does not depend on it: it
launches the selected Worker CLI inside its own Windows Job Object (winjob.py), streams
stdout/stderr to files, writes a heartbeat, enforces the timeout, honours cancel.request and
persists the result. If the runner dies, the Job Object closes and Windows ends the Worker
process and all its descendants.

    python runner.py --job-dir <job directory>

The job directory must already contain request.json, prompt.txt and status.json.
The runner writes: status.json, heartbeat.json, result.json, stdout.log, stderr.log, runner.log.

Prompt transport: request["prompt_transport"] selects how prompt.txt reaches the Worker CLI:
    "auto" (default)  "argv" when the whole command line stays within SAFE_COMMAND_LINE_CHARS
                      (well below the CreateProcess limit), otherwise "file".
    "argv"            the text of prompt.txt is passed directly on the command line. A command
                      line exceeding the CreateProcess limit is refused before launch
                      (reason prompt_too_long).
    "file"            the command line carries a short fixed instruction pointing at prompt.txt,
                      which the Worker reads itself. No length limit; costs one file read.
prompt.txt is never modified or truncated. The transport actually used and the prompt length
are recorded in status.json and result.json (prompt_transport, prompt_chars).

Manual survival test: see tests/make_manual_job.py.
"""

import argparse
import copy
import logging
import os
import re
import subprocess
import sys
import time
from typing import Optional

import bootstrap
import checks
import evidence
import telemetry
import winjob
import workers
from jobstore import (CANCELLED, CRASHED, RUNNING, SUCCEEDED, TERMINAL_STATES, TIMED_OUT, WORKER_FAILED,
                      _process_ref, now_iso, read_json, write_json_atomic)

SCHEMA = 1
BOOTSTRAP_TIMEOUT_S = 20.0              # the bootstrapper starts one process and exits
RUNNER_CONFIRM_TIMEOUT_S = 20.0         # time the runner gets to record itself in status.json
CONFIRM_POLL_S = 0.02
DEFAULT_TIMEOUT_S = 900
DEFAULT_HEARTBEAT_S = 5.0
POLL_S = 0.25
TREE_EXIT_WAIT_S = 10.0
MAX_COMMAND_LINE_CHARS = 32000          # CreateProcessW allows 32,767 including the terminator
SAFE_COMMAND_LINE_CHARS = 24000         # "auto" switches to the file transport above this
MAX_STDOUT_PARSE_BYTES = 16 * 1024 * 1024
STDERR_TAIL_BYTES = 8192
STDERR_TAIL_LINES = 20

EXIT_OK, EXIT_RUNNER_ERROR, EXIT_REFUSED = 0, 1, 3

FILE_PROMPT_TEMPLATE = (
    "[BRIDGE] The Master's complete instructions for this turn are in the UTF-8 text file:\n"
    "{path}\n"
    "Read that file in full before taking any other action and execute the instructions it contains "
    "exactly as if they were written here. Do not modify or delete that file."
)

log = logging.getLogger("runner")


class RequestError(ValueError):
    """request.json or prompt.txt cannot be used to launch the Worker."""


def load_request(job_dir: str) -> dict:
    """Reads and validates request.json. Raises RequestError with a precise message."""
    path = os.path.join(job_dir, "request.json")
    try:
        raw = read_json(path)
    except (OSError, ValueError) as error:
        raise RequestError(f"request.json is not readable: {error}") from error
    if not isinstance(raw, dict):
        raise RequestError("request.json must contain a JSON object")

    def field(name, kind, default=None, required=False):
        value = raw.get(name, default)
        if value is None:
            if required:
                raise RequestError(f"request.json: missing field '{name}'")
            return None
        if kind is float and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        if not isinstance(value, kind) or (kind is not bool and isinstance(value, bool)):
            raise RequestError(f"request.json: field '{name}' has the wrong type")
        return value

    if raw.get("schema") != SCHEMA:
        raise RequestError(f"request.json: unsupported schema {raw.get('schema')!r}")
    request = {
        "job_id": field("job_id", str, required=True),
        "worker": field("worker", str, required=True),
        "kind": field("kind", str, default="execute"),
        "working_dir": field("working_dir", str, required=True),
        "worker_path": field("worker_path", str, required=True),
        "conversation_id": (field("conversation_id", str) or "").strip() or None,
        "continue_session": field("continue_session", bool, default=False),
        "use_sandbox": field("use_sandbox", bool, default=False),
        "timeout_seconds": field("timeout_seconds", float, default=float(DEFAULT_TIMEOUT_S)),
        "heartbeat_interval_s": field("heartbeat_interval_s", float, default=DEFAULT_HEARTBEAT_S),
        "prompt_transport": field("prompt_transport", str, default="auto"),
        # Arguments placed immediately after the executable. Production leaves this empty;
        # tests use it to run tests/fake_worker.py through python.exe.
        "worker_pre_args": field("worker_pre_args", list, default=[]),
    }
    if not request["job_id"].strip():
        raise RequestError("request.json: 'job_id' is empty")
    try:
        workers.get_worker(request["worker"])
    except workers.BridgeError as error:
        raise RequestError(f"request.json: {error}") from error
    if request["kind"] not in ("execute", "plan"):
        raise RequestError("request.json: 'kind' must be 'execute' or 'plan'")
    if not os.path.isdir(request["working_dir"]):
        raise RequestError(f"request.json: working_dir does not exist: {request['working_dir']}")
    if not os.path.isfile(request["worker_path"]):
        raise RequestError(f"request.json: worker_path does not exist: {request['worker_path']}")
    if request["timeout_seconds"] <= 0:
        raise RequestError("request.json: 'timeout_seconds' must be positive")
    if request["heartbeat_interval_s"] < 0.1:
        raise RequestError("request.json: 'heartbeat_interval_s' must be at least 0.1")
    if request["prompt_transport"] not in ("auto", "argv", "file"):
        raise RequestError("request.json: 'prompt_transport' must be 'auto', 'argv' or 'file'")
    if not all(isinstance(a, str) for a in request["worker_pre_args"]):
        raise RequestError("request.json: 'worker_pre_args' must be a list of strings")
    # The session is resolved by the bridge; the runner never invents or looks up an id.
    if request["continue_session"] and not request["conversation_id"]:
        raise RequestError("request.json: continue_session is true but conversation_id is missing")
    # A worktree job names the user's checkouts: bare check names must not resolve inside them.
    tree, roots = raw.get("worktree"), []
    if tree is not None:
        roots = tree.get("checkouts") if isinstance(tree, dict) else None
        if not isinstance(roots, list) or not roots or not all(
                isinstance(root, str) and os.path.isabs(root) and "\0" not in root for root in roots):
            raise RequestError("request.json: 'worktree' must be an object with 'checkouts', a list of absolute paths")
    request["checkouts"] = roots
    try:
        request["checks"] = checks.validate_checks(
            raw.get("checks"),
            working_dir=request["working_dir"],
            use_sandbox=request["use_sandbox"],
            kind=request["kind"],
            excluded=roots,
        )
    except checks.CheckConfigError as error:
        raise RequestError(f"request.json: {error}") from error
    try:
        request["model"], request["effort"] = workers.check_model_options(raw.get("model"), raw.get("effort"))
    except workers.BridgeError as error:
        raise RequestError(f"request.json: {error}") from error
    return request


def load_prompt(job_dir: str) -> str:
    path = os.path.join(job_dir, "prompt.txt")
    try:
        with open(path, "r", encoding="utf-8") as f:
            prompt = f.read()
    except (OSError, UnicodeDecodeError) as error:
        raise RequestError(f"prompt.txt is not readable: {error}") from error
    if not prompt.strip():
        raise RequestError("prompt.txt is empty")
    if "\0" in prompt:
        raise RequestError("prompt.txt contains NUL characters")
    return prompt


def command_line_chars(command: list) -> int:
    return len(subprocess.list2cmdline(command))


def choose_prompt_transport(request: dict, prompt: str, prompt_path: str, job_dir: str = "") -> str:
    """Resolves "auto" by measuring the whole command line the Worker would receive."""
    if request["prompt_transport"] != "auto":
        return request["prompt_transport"]
    argv_command = build_command(request, prompt, prompt_path, "argv", job_dir=job_dir)
    return "argv" if command_line_chars(argv_command) <= SAFE_COMMAND_LINE_CHARS else "file"


def build_command(request: dict, prompt: str, prompt_path: str, transport: str, job_dir: str = "") -> list:
    adapter = workers.get_worker(request["worker"])
    prompt_value = FILE_PROMPT_TEMPLATE.format(path=prompt_path) if transport == "file" else prompt
    resolved_job_dir = job_dir or os.path.dirname(os.path.abspath(prompt_path))
    return adapter.build_command(request, prompt_value, transport, resolved_job_dir)


_WORKER_STATUS_RE = re.compile(
    r"WORKER RESULT\W{0,12}Status\W{0,6}(SUCCESS|FAILED|BLOCKED|NEEDS_MASTER_DECISION)\b"
)


def resolve_state(adapter: workers.WorkerAdapter, exit_code: Optional[int], parsed: Optional[dict]) -> tuple:
    """(state, worker_status) for a turn the Worker CLI ended by itself."""
    if not parsed:
        return WORKER_FAILED, None
    response = parsed.get("response") or ""
    matches = _WORKER_STATUS_RE.findall(response)
    worker_status = matches[-1] if matches else None
    if exit_code != 0 or not response.strip():
        return WORKER_FAILED, worker_status
    if adapter.fail_on_denied_actions and parsed.get("denied_actions"):
        return WORKER_FAILED, worker_status
    if parsed.get("status", "SUCCESS") != "SUCCESS":
        if adapter.fail_on_error_status or worker_status is None:
            return WORKER_FAILED, worker_status
    return SUCCEEDED, worker_status


def read_tail_lines(path: str) -> list:
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - STDERR_TAIL_BYTES))
            data = f.read()
    except OSError:
        return []
    return data.decode("utf-8", errors="replace").splitlines()[-STDERR_TAIL_LINES:]


def file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


_UNSET = object()


def _safe_unavailable(reason: str, tree_empty=None, *, not_scanned=(), unreadable=()) -> dict:
    try:
        return evidence.unavailable_changes(
            reason, tree_empty=tree_empty, not_scanned=not_scanned, unreadable=unreadable
        )
    except Exception:
        safe_reason = str(reason).encode("utf-8", "backslashreplace").decode("utf-8")
        return {
            "available": False, "reason": safe_reason, "incomplete": tree_empty is not True,
            "created": [], "modified": [], "deleted": [], "ignored": [],
            "counts": None, "git": None, "not_scanned": [], "unreadable": [],
        }


class Runner:
    def __init__(self, job_dir: str):
        self.job_dir = os.path.abspath(job_dir)
        self.paths = {name: os.path.join(self.job_dir, filename) for name, filename in (
            ("status", "status.json"), ("heartbeat", "heartbeat.json"), ("result", "result.json"),
            ("prompt", "prompt.txt"), ("stdout", "stdout.log"), ("stderr", "stderr.log"),
            ("runner_log", "runner.log"), ("cancel", "cancel.request"), ("lock", "runner.lock"))}
        self.job_id = os.path.basename(self.job_dir)
        self.status = {}
        self.request = None
        self.job = None
        self.process = None
        self.log_files = []
        self.started = None       # time.monotonic() at Worker launch
        self.prompt_info = {"prompt_transport": None, "prompt_chars": None}
        self.heartbeat_seq = 0
        self.final_heartbeat_written = False
        self.effort_warning = None

    # ---- persistence -------------------------------------------------------------------

    def update_status(self, **fields) -> None:
        self.status.update(fields)
        write_json_atomic(self.paths["status"], self.status)

    def write_heartbeat(self, worker_alive: bool) -> None:
        self.heartbeat_seq += 1
        try:
            write_json_atomic(self.paths["heartbeat"], {
                "schema": SCHEMA, "job_id": self.job_id, "seq": self.heartbeat_seq, "at": now_iso(),
                "elapsed_s": round(time.monotonic() - self.started, 1) if self.started else 0.0,
                "stdout_bytes": file_size(self.paths["stdout"]), "stderr_bytes": file_size(self.paths["stderr"]),
                "worker_alive": worker_alive,
            }, retry_seconds=1.0)
        except OSError as error:
            # A missed beat must not end the job; the next one is due in a few seconds.
            log.warning("heartbeat %s not written: %s", self.heartbeat_seq, error)

    def _model_block(self, parsed: dict) -> Optional[dict]:
        """What was requested next to what the CLI reported: never a claim that the request was honoured."""
        request = self.request or {}
        model, effort, reported = request.get("model"), request.get("effort"), parsed.get("models") or None
        if not (model or effort or reported):
            return None
        return {"requested": model, "effort": effort, "reported": reported, "warning": self.effort_warning}

    def _build_result_payload(self, state: str, reason: str, *, exit_code=None, parsed=None,
                              worker_status=None, duration=0.0, tree_empty=None, leftover=0,
                              detail=None, changes=None, checks_result=None) -> tuple:
        parsed = checks.make_encodable(parsed or {})
        requested = self.request["conversation_id"] if self.request else None
        if isinstance(requested, str):
            requested = checks.encodable(requested)
        resumed = bool(self.request and self.request["continue_session"])
        worker_name = self.request["worker"] if self.request else self.status.get("worker")
        if isinstance(worker_name, str):
            worker_name = checks.encodable(worker_name)
        conversation_id = parsed.get("conversation_id") or requested
        response = parsed.get("response") or ""
        exit_info = {"reason": checks.encodable(str(reason)), "worker_exit_code": exit_code,
                     "tree_empty": tree_empty, "leftover_processes": leftover}
        if detail:
            exit_info["detail"] = checks.encodable(str(detail))
        try:
            telem = telemetry.build_telemetry(
                parsed,
                prompt_chars=self.prompt_info["prompt_chars"],
                response_chars=len(response),
                stdout_bytes=file_size(self.paths["stdout"]),
                stderr_bytes=file_size(self.paths["stderr"]),
            )
        except Exception as error:
            log.warning("failed to build telemetry: %s", error)
            telem = None
        payload = {
            "schema": SCHEMA, "job_id": self.job_id, "worker": worker_name, "state": state,
            "worker_status": worker_status,
            "conversation_id": conversation_id,
            "conversation_resumed": (conversation_id == requested) if resumed and parsed else None,
            "transport": {"exit_code": exit_code, "status": parsed.get("status"), "error": parsed.get("error") or "",
                          "denied_actions": parsed.get("denied_actions") or []},
            "exit": exit_info,
            "turn_duration_s": round(duration, 1),
            "session_lifetime_s": parsed.get("duration_seconds"),
            "response": response, "response_chars": len(response),
            "prompt_transport": self.prompt_info["prompt_transport"],
            "prompt_chars": self.prompt_info["prompt_chars"],
            "stdout_bytes": file_size(self.paths["stdout"]), "stderr_bytes": file_size(self.paths["stderr"]),
            "stderr_tail": read_tail_lines(self.paths["stderr"]) if state != SUCCEEDED else [],
            "telemetry": telem,
            "changes": changes,
            "checks": checks_result,
            "model": self._model_block(parsed),
        }
        return conversation_id, exit_info, payload

    def _write_result(self, state: str, reason: str, **kwargs) -> tuple:
        conversation_id, exit_info, payload = self._build_result_payload(state, reason, **kwargs)
        write_json_atomic(self.paths["result"], payload)
        return conversation_id, exit_info

    def finish(self, state: str, reason: str, *, exit_code=None, parsed=None, worker_status=None,
               duration=0.0, tree_empty=None, leftover=0, detail=None, changes=_UNSET,
               checks_result=_UNSET, provisional_written: bool = False) -> int:
        """result.json first, then the terminal status.json: a terminal status implies a result."""
        if changes is _UNSET:
            is_execute = self.request is None or self.request.get("kind", "execute") == "execute"
            changes = _safe_unavailable(reason or "not_scanned", tree_empty) if is_execute else None
        if checks_result is _UNSET:
            req_checks = (self.request or {}).get("checks") or []
            checks_result = (
                checks.initial_checks_block(req_checks, skipped=f"Worker job ended as {state}")
                if req_checks else None
            )
        conversation_id, exit_info, payload = self._build_result_payload(
            state, reason, exit_code=exit_code, parsed=parsed, worker_status=worker_status,
            duration=duration, tree_empty=tree_empty, leftover=leftover, detail=detail,
            changes=changes, checks_result=checks_result,
        )
        try:
            write_json_atomic(self.paths["result"], payload)
        except Exception as error:
            if not provisional_written:
                raise
            log.warning("final result.json write failed, keeping provisional result.json: %s", error)
        if self.started and not self.final_heartbeat_written:
            self.write_heartbeat(False)
            self.final_heartbeat_written = True
        self.update_status(state=state, phase=None, ended_at=now_iso(), exit=exit_info,
                           duration_s=round(duration, 1), conversation_id=conversation_id,
                           result_path=self.paths["result"])
        # The directory lock is released by jobstore.py once it sees this terminal status.
        log.info("finished: state=%s reason=%s worker_exit_code=%s", state, reason, exit_code)
        return EXIT_OK

    # ---- lifecycle ---------------------------------------------------------------------

    def run(self) -> int:
        if not os.path.isdir(self.job_dir):
            print(f"runner: job directory not found: {self.job_dir}", file=sys.stderr)
            return EXIT_REFUSED
        try:
            # One runner per job directory, ever.
            fd = os.open(self.paths["lock"], os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            print(f"runner: job already taken by another runner: {self.job_dir}", file=sys.stderr)
            return EXIT_REFUSED
        with os.fdopen(fd, "w") as f:
            f.write(str(os.getpid()))
        logging.basicConfig(filename=self.paths["runner_log"], level=logging.INFO, encoding="utf-8",
                            format="%(asctime)s %(levelname)s %(message)s")
        try:
            return self._run()
        except Exception as error:  # the runner itself failed: say so instead of vanishing
            log.exception("runner error")
            self._release_processes()
            try:
                self.update_status(state=CRASHED, phase=None, ended_at=now_iso(),
                                   exit={"reason": "runner_error", "detail": repr(error)[:500]})
            except Exception:
                log.exception("could not record the runner error")
            return EXIT_RUNNER_ERROR
        finally:
            self._release_processes()

    def _release_processes(self) -> None:
        """Closes every handle. Closing the job ends anything still running in it."""
        if self.process is not None:
            self.process.close()
            self.process = None
        if self.job is not None and not self.job.closed:
            self.job.close()
        for f in self.log_files:
            f.close()
        self.log_files = []

    def _run(self) -> int:
        try:
            self.status = read_json(self.paths["status"])
            if not isinstance(self.status, dict):
                raise ValueError("status.json must contain a JSON object")
        except (OSError, ValueError) as error:
            print(f"runner: status.json is not usable: {error}", file=sys.stderr)
            log.error("status.json is not usable: %s", error)
            return EXIT_REFUSED
        if self.status.get("state") in TERMINAL_STATES:
            log.error("job is already terminal (%s); refusing to run", self.status["state"])
            return EXIT_REFUSED

        runner_info = {"pid": os.getpid(), "creation_time": winjob.process_creation_time(os.getpid()),
                       "in_job": winjob.is_pid_in_job(os.getpid())}
        if runner_info["in_job"]:
            log.warning("the runner is inside a Job Object: it may not outlive the process that started it")
        self.update_status(schema=SCHEMA, state=RUNNING, phase="starting", runner=runner_info,
                           logs={"stdout": self.paths["stdout"], "stderr": self.paths["stderr"],
                                 "runner": self.paths["runner_log"]})

        try:
            self.request = load_request(self.job_dir)
            self.job_id = self.request["job_id"]
            prompt = load_prompt(self.job_dir)
        except RequestError as error:
            log.error("invalid request: %s", error)
            return self.finish(WORKER_FAILED, "invalid_request", detail=str(error))

        request = self.request
        adapter = workers.get_worker(request["worker"])
        transport = choose_prompt_transport(request, prompt, self.paths["prompt"], job_dir=self.job_dir)
        self.prompt_info = {"prompt_transport": transport, "prompt_chars": len(prompt)}
        command = build_command(request, prompt, self.paths["prompt"], transport, job_dir=self.job_dir)
        self.update_status(worker=request["worker"], prompt_transport_requested=request["prompt_transport"],
                           **self.prompt_info)
        if command_line_chars(command) > MAX_COMMAND_LINE_CHARS:
            detail = (f"the worker command line would be {command_line_chars(command)} characters "
                      f"(limit {MAX_COMMAND_LINE_CHARS}); use prompt_transport 'file' for this prompt")
            log.error(detail)
            return self.finish(WORKER_FAILED, "prompt_too_long", detail=detail)

        is_execute = request["kind"] == "execute"
        if os.path.exists(self.paths["cancel"]):
            return self.finish(
                CANCELLED, "cancel",
                changes=_safe_unavailable("cancelled_before_launch") if is_execute else None,
            )

        baseline_scan = None
        baseline_reason = None
        pre_git = None
        skip_paths = ()
        if is_execute:
            self.update_status(phase="scanning")
            try:
                skip_paths = evidence.store_skip_paths(request["working_dir"], self.job_dir)
                baseline_scan = evidence.scan(
                    request["working_dir"],
                    skip_paths,
                    time.monotonic() + evidence.SCAN_TIMEOUT_S,
                    cancel_path=self.paths["cancel"],
                )
            except evidence.ScanCancelled:
                return self.finish(CANCELLED, "cancel",
                                   changes=_safe_unavailable("cancelled_before_launch"))
            except evidence.ScanTimeout:
                log.warning("baseline scan timed out")
                baseline_reason = "baseline_scan_timeout"
            except Exception as error:
                log.warning("baseline scan failed: %s", error)
                baseline_reason = f"baseline_scan_failed: {type(error).__name__}"
            if baseline_scan is not None:
                try:
                    pre_git = evidence.git_state(
                        request["working_dir"],
                        deadline=time.monotonic() + evidence.GIT_TIMEOUT_S,
                    )
                except Exception as error:
                    log.warning("baseline git check failed: %s", error)
                    pre_git = None
            if os.path.exists(self.paths["cancel"]):
                return self.finish(CANCELLED, "cancel",
                                   changes=_safe_unavailable("cancelled_before_launch"))

        # stdout/stderr go straight to files: nothing is buffered in this process.
        self.log_files = [open(self.paths["stdout"], "wb"), open(self.paths["stderr"], "wb")]
        self.job = winjob.create_job()
        worker_env = adapter.adjust_env(workers.clean_worker_env(), request)
        worker_env[workers.ACTIVE_JOB_ENV] = self.job_id
        try:
            self.process = winjob.launch_in_job(self.job, command, cwd=request["working_dir"],
                                                env=worker_env,
                                                stdout=self.log_files[0], stderr=self.log_files[1])
        except (OSError, ValueError) as error:
            log.error("worker could not be launched: %s", error)
            self._release_processes()
            return self.finish(WORKER_FAILED, "launch_failed", detail=str(error))

        self.started = time.monotonic()
        timeout = request["timeout_seconds"]
        self.update_status(phase="running", job_id=self.job_id, worker=request["worker"],
                           working_dir=request["working_dir"], conversation_id=request["conversation_id"],
                           started_at=now_iso(), timeout_seconds=timeout,
                           worker_process={"pid": self.process.pid, "creation_time": self.process.creation_time})
        log.info("worker started: worker=%s pid=%s timeout=%ss transport=%s prompt_chars=%s",
                 request["worker"], self.process.pid, timeout, transport, len(prompt))

        next_heartbeat = self.started
        while True:
            now = time.monotonic()
            if now >= next_heartbeat:
                self.write_heartbeat(True)
                next_heartbeat = now + request["heartbeat_interval_s"]
            exit_code = self.process.wait(POLL_S)
            if exit_code is not None:
                reason = "exited"
                break
            if os.path.exists(self.paths["cancel"]):
                reason = "cancel"
                break
            if time.monotonic() - self.started >= timeout:
                reason = "timeout"
                break

        duration = time.monotonic() - self.started
        self.update_status(phase="finalizing")
        # Whatever is still in the job goes now: the whole tree on timeout/cancel, stragglers
        # (console hosts included in the count) left behind by a turn that ended by itself.
        leftover = 0
        if reason == "exited":
            self.job.wait_empty(0.5)    # let the worker's own console host go before counting stragglers
            leftover = len(self.job.active_pids())
        self.job.terminate()
        tree_empty = self.job.wait_empty(TREE_EXIT_WAIT_S)
        self.process.wait(TREE_EXIT_WAIT_S)
        log.info("worker ended: reason=%s exit_code=%s leftover=%s tree_empty=%s", reason, exit_code, leftover,
                 tree_empty)
        self._release_processes()
        if self.started:
            self.write_heartbeat(False)
            self.final_heartbeat_written = True

        if request["effort"]:
            warning = adapter.effort_warning(self.paths["stderr"])
            self.effort_warning = checks.encodable(warning) if warning else None

        parsed = None
        stdout_bytes = file_size(self.paths["stdout"])
        if 0 < stdout_bytes <= MAX_STDOUT_PARSE_BYTES:
            with open(self.paths["stdout"], "r", encoding="utf-8", errors="replace") as f:
                parsed = checks.make_encodable(adapter.parse_output(f.read()))
        elif stdout_bytes:
            log.error("stdout.log is %s bytes: too large to parse as a result", stdout_bytes)

        if reason == "exited":
            state, worker_status = resolve_state(adapter, exit_code, parsed)
        else:
            state = TIMED_OUT if reason == "timeout" else CANCELLED
            worker_status = None
            exit_code = None  # worker did not exit by itself

        if not is_execute:
            return self.finish(state, reason, exit_code=exit_code, parsed=parsed,
                               worker_status=worker_status, duration=duration,
                               tree_empty=tree_empty, leftover=leftover, changes=None,
                               checks_result=None)

        req_checks = request.get("checks") or []
        skip_reason = None
        if state != SUCCEEDED:
            skip_reason = f"Worker job ended as {state}"
        elif tree_empty is not True:
            skip_reason = "Worker process tree was not confirmed empty"
        checks_block = checks.initial_checks_block(req_checks, skipped=skip_reason)

        # Crash safety: persist a complete result before the second scan so jobstore recovery
        # adopts the Worker's outcome if the runner dies while scanning or running checks.
        provisional = _safe_unavailable(
            "interrupted", tree_empty,
            not_scanned=baseline_scan.not_scanned if baseline_scan is not None else (),
            unreadable=baseline_scan.unreadable if baseline_scan is not None else (),
        )
        provisional_written = False
        try:
            self._write_result(state, reason, exit_code=exit_code, parsed=parsed,
                               worker_status=worker_status, duration=duration,
                               tree_empty=tree_empty, leftover=leftover, changes=provisional,
                               checks_result=checks_block)
            provisional_written = True
        except Exception as error:
            log.warning("provisional result.json write failed: %s", error)

        if baseline_scan is None:
            final_changes = _safe_unavailable(baseline_reason or "baseline_scan_failed", tree_empty)
        else:
            try:
                after_scan = evidence.scan(
                    request["working_dir"],
                    skip_paths,
                    time.monotonic() + evidence.SCAN_TIMEOUT_S,
                )
                final_changes = evidence.compare(
                    request["working_dir"],
                    baseline_scan,
                    after_scan,
                    pre_git=pre_git,
                    tree_empty=tree_empty,
                    git_deadline=time.monotonic() + evidence.GIT_TIMEOUT_S,
                )
            except evidence.ScanTimeout:
                log.warning("second scan timed out")
                final_changes = _safe_unavailable(
                    "second_scan_timeout", tree_empty,
                    not_scanned=baseline_scan.not_scanned,
                    unreadable=baseline_scan.unreadable,
                )
            except Exception as error:
                log.warning("second scan failed: %s", error)
                final_changes = _safe_unavailable(
                    f"second_scan_failed: {type(error).__name__}", tree_empty,
                    not_scanned=baseline_scan.not_scanned,
                    unreadable=baseline_scan.unreadable,
                )

        if req_checks and skip_reason is None:
            def persist_checks(updated_block: dict) -> None:
                nonlocal provisional_written, checks_block
                # run_checks mutates the same items while preparing the next update.
                checks_block = copy.deepcopy(updated_block)
                try:
                    self._write_result(
                        state, reason, exit_code=exit_code, parsed=parsed,
                        worker_status=worker_status, duration=duration,
                        tree_empty=tree_empty, leftover=leftover,
                        changes=final_changes, checks_result=updated_block,
                    )
                    provisional_written = True
                except Exception as write_error:
                    log.warning("checks progress result.json write failed: %s", write_error)

            # Persist final_changes before check 1 starts so a mid-check crash never loses it.
            persist_checks(checks_block)
            try:
                checks_block = checks.run_checks(
                    req_checks,
                    working_dir=request["working_dir"],
                    job_dir=self.job_dir,
                    job_id=self.job_id,
                    cancel_path=self.paths["cancel"],
                    heartbeat_interval_s=request["heartbeat_interval_s"],
                    on_phase=lambda ph: self.update_status(phase=ph),
                    on_heartbeat=lambda: self.write_heartbeat(False),
                    on_progress=persist_checks,
                    excluded=request["checkouts"],
                )
            except Exception as error:
                log.warning("checks execution error: %s", error)

        return self.finish(state, reason, exit_code=exit_code, parsed=parsed,
                           worker_status=worker_status, duration=duration,
                           tree_empty=tree_empty, leftover=leftover, changes=final_changes,
                           checks_result=checks_block,
                           provisional_written=provisional_written)


class RunnerStartError(RuntimeError):
    """No runner is running the job: the bootstrapper failed, or the runner it created ended
    before recording itself. The Worker was not launched."""


def read_bootstrap(job_dir: str) -> Optional[dict]:
    """bootstrap.json as a dict, or None when it is missing or unusable."""
    try:
        record = read_json(os.path.join(job_dir, bootstrap.RECORD_NAME))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _bootstrap_failed(job_dir: str, bootstrapper: Optional[dict], message: str) -> RunnerStartError:
    """Leaves the reason in bootstrap.json (unless the bootstrapper wrote its own) for recovery to quote."""
    if read_bootstrap(job_dir) is None:
        try:
            write_json_atomic(os.path.join(job_dir, bootstrap.RECORD_NAME), {
                "schema": SCHEMA, "at": now_iso(), "bootstrapper": bootstrapper, "runner": None,
                "pid_pinned": False, "error": message, "written_by": "bridge"})
        except OSError:
            pass
    return RunnerStartError(message)


def confirm_runner(job_dir: str, pid: int, creation_time: int, timeout: float = RUNNER_CONFIRM_TIMEOUT_S) -> str:
    """Waits until the runner (pid + creation time, never the pid alone) has recorded itself in
    status.json. Returns "recorded", or "alive" when the process exists but has not written its
    record within the timeout. Raises RunnerStartError when it ended without recording itself."""
    status_path = os.path.join(job_dir, "status.json")
    deadline = time.monotonic() + timeout
    while True:
        alive = winjob.is_pid_alive(pid, creation_time)    # before the read: a record written last is not missed
        try:
            status = read_json(status_path)
        except (OSError, ValueError):
            status = None
        if isinstance(status, dict) and _process_ref(status.get("runner")) == (pid, creation_time):
            return "recorded"
        if not alive:
            raise RunnerStartError(f"the runner (pid {pid}) ended before recording itself in status.json")
        if time.monotonic() >= deadline:
            return "alive"
        time.sleep(CONFIRM_POLL_S)


# In a venv sys.executable is a redirector: the PID it is launched with is not the PID that runs the
# script. The bootstrapper and the runner use only the standard library, so the base Python will do.
BASE_PYTHON = getattr(sys, "_base_executable", None) or sys.executable


def start_runner(job_dir: str, python: str = BASE_PYTHON, bootstrap_timeout: float = BOOTSTRAP_TIMEOUT_S,
                 confirm_timeout: float = RUNNER_CONFIRM_TIMEOUT_S) -> dict:
    """Starts an independent runner for job_dir through the bootstrapper and returns
    {"pid", "creation_time", "confirmed", "bootstrapper"} of the real runner once it is verified.

    This is what the bridge calls. bootstrap.py creates the runner and exits, so the runner's
    parent no longer exists and a tree kill of the bridge cannot reach it (see bootstrap.py).
    The bootstrapper is always gone when this returns; the Worker is not waited for.
    Raises RunnerStartError when no runner is running the job afterwards.
    """
    job_dir = os.path.abspath(job_dir)
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bootstrap.py")
    log_path = os.path.join(job_dir, "bootstrap.log")
    try:
        with open(log_path, "wb") as log_file:
            process = winjob.launch_suspended([python, script, job_dir], cwd=job_dir, stdout=log_file,
                                              stderr=log_file)
    except (OSError, ValueError) as error:
        raise _bootstrap_failed(job_dir, None, f"the bootstrapper could not be created: {error}") from error
    bootstrapper = {"pid": process.pid, "creation_time": process.creation_time, "exit_code": None}
    try:
        process.resume()
        bootstrapper["exit_code"] = process.wait(bootstrap_timeout)
        if bootstrapper["exit_code"] is None:
            process.kill()      # it must not outlive this call as our child
            process.wait(5.0)
    except BaseException:
        process.kill()
        raise
    finally:
        process.close()

    record = read_bootstrap(job_dir) or {}
    ref = _process_ref(record.get("runner"))
    if ref is None:
        code = bootstrapper["exit_code"]
        reason = record.get("error") or " | ".join(read_tail_lines(log_path)[-3:]) or "no runner was reported"
        how = f"did not end within {bootstrap_timeout:g}s" if code is None else f"exited with code {code}"
        raise _bootstrap_failed(job_dir, bootstrapper, f"the bootstrapper {how}: {reason}")
    confirmed = confirm_runner(job_dir, ref[0], ref[1], confirm_timeout)
    return {"pid": ref[0], "creation_time": ref[1], "confirmed": confirmed, "bootstrapper": bootstrapper}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Worker job runner (master-worker bridge)")
    parser.add_argument("--job-dir", required=True, help="prepared job directory (request.json, prompt.txt, status.json)")
    args = parser.parse_args(argv)
    return Runner(args.job_dir).run()


if __name__ == "__main__":
    sys.exit(main())
