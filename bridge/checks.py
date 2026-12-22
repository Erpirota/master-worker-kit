"""
Bridge-executed verification checks for execute jobs.

Stdlib plus winjob and workers. Independent from bridgecore and jobstore.
Parses each check string with Win32 CommandLineToArgvW (never a shell), resolves bare program
names strictly on PATH outside the working directory, wraps .cmd/.bat safely through
GetSystemDirectoryW\\cmd.exe with strict metacharacter validation, and runs each check inside
its own kill-on-close Windows Job Object with output size, total time budget, and cancellation
enforcement.
"""

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from evidence import _encodable as encodable
import winjob
import workers

MAX_CHECKS = 10
MAX_CHECK_CHARS = 1000
CHECKS_BUDGET_S = 600.0
MAX_LOG_BYTES = 50 * 1024 * 1024
MAX_COMMAND_LINE_CHARS = 32000
PASSED_TAIL_LINES = 3
FAILED_TAIL_LINES = 20
FAILED_TAIL_MAX_CHARS = 4000
TAIL_READ_BYTES = 65536
POLL_S = 0.1
TREE_EXIT_WAIT_S = 5.0

ALLOWED_EXTS = (".exe", ".com", ".cmd", ".bat")
DIRECT_EXTS = (".exe", ".com")
SCRIPT_EXTS = (".cmd", ".bat")
REFUSED_INTERPRETER_EXTS = (".ps1", ".py")

_LINE_BREAK_CHARS = frozenset("\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029")
_CMD_ALWAYS_FORBIDDEN_PATH_CHARS = "%^"
_CMD_UNQUOTED_FORBIDDEN_PATH_CHARS = "&|<>(),;="
_ALLOWED_CMD_ARG_PUNCT = frozenset("_-./\\:=@,+~*")

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)

_CommandLineToArgvW = _shell32.CommandLineToArgvW
_CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
_CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]

_LocalFree = _k32.LocalFree
_LocalFree.restype = wintypes.HLOCAL
_LocalFree.argtypes = [wintypes.HLOCAL]

_GetSystemDirectoryW = _k32.GetSystemDirectoryW
_GetSystemDirectoryW.restype = wintypes.UINT
_GetSystemDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]


class CheckConfigError(ValueError):
    """A check command or the checks list is invalid or unsafe to run."""


def make_encodable(obj: Any) -> Any:
    """Recursively makes every string in a parsed JSON structure UTF-8 encodable."""
    if isinstance(obj, str):
        return encodable(obj)
    if isinstance(obj, list):
        return [make_encodable(item) for item in obj]
    if isinstance(obj, dict):
        return {(encodable(k) if isinstance(k, str) else k): make_encodable(v)
                for k, v in obj.items()}
    return obj


def system_cmd_exe() -> str:
    """Path to cmd.exe in the Windows system directory (never from PATH or COMSPEC)."""
    buf = ctypes.create_unicode_buffer(32768)
    length = _GetSystemDirectoryW(buf, len(buf))
    if not length or length >= len(buf):
        raise OSError("GetSystemDirectoryW failed")
    cmd_path = os.path.join(buf.value, "cmd.exe")
    if not os.path.isfile(cmd_path):
        raise OSError(f"system cmd.exe not found: {cmd_path}")
    return cmd_path


def _real_dir(path: str) -> str:
    return os.path.normpath(os.path.realpath(os.path.abspath(path)))


def _is_inside_or_equal(candidate_real: str, root_real: str) -> bool:
    c_key = os.path.normcase(candidate_real)
    r_key = os.path.normcase(root_real)
    if c_key == r_key:
        return True
    prefix = r_key if r_key.endswith(os.sep) else r_key + os.sep
    return c_key.startswith(prefix)


def _reject_shell(program: str) -> None:
    if os.path.basename(program).lower() in ("cmd", "cmd.exe"):
        raise CheckConfigError("cmd.exe is not allowed; pass the program or the .cmd file itself")


def _check_operators(command: str) -> None:
    """Check word starts before CommandLineToArgvW removes the quotes."""
    quoted = False
    start = True
    slashes = 0
    for i, ch in enumerate(command):
        if start and (ch in "|&;><" or (ch.isdigit() and command[i+1:i+2] == ">")):
            raise CheckConfigError("shell operator in check; pass each command as its own check")
        if ch == '"' and slashes % 2 == 0:
            quoted = not quoted
        slashes = slashes + 1 if ch == "\\" else 0
        start = not quoted and ch in " \t"


def split_command(command: str) -> List[str]:
    """Splits one check command via CommandLineToArgvW and rejects shell syntax and scripts."""
    if not isinstance(command, str):
        raise CheckConfigError("each check must be a string")
    if "\0" in command:
        raise CheckConfigError("check command must not contain NUL characters")
    if any(ch in _LINE_BREAK_CHARS for ch in command):
        raise CheckConfigError("check command must not contain line breaks; pass each command as its own check")
    if len(command) > MAX_CHECK_CHARS:
        raise CheckConfigError(f"check command exceeds {MAX_CHECK_CHARS} characters ({len(command)})")
    trimmed = command.strip()
    if not trimmed:
        raise CheckConfigError("check command must not be empty")

    _check_operators(trimmed)
    argc = ctypes.c_int(0)
    argv_ptr = _CommandLineToArgvW(trimmed, ctypes.byref(argc))
    if not argv_ptr:
        raise CheckConfigError(f"cannot parse check command: {command!r}")
    try:
        tokens = [argv_ptr[i] for i in range(argc.value)]
    finally:
        _LocalFree(ctypes.cast(argv_ptr, wintypes.HLOCAL))

    if not tokens or not tokens[0]:
        raise CheckConfigError("check command has no program name")
    _reject_shell(tokens[0])
    prog_lower = tokens[0].lower()
    if prog_lower.endswith(REFUSED_INTERPRETER_EXTS):
        raise CheckConfigError(
            f"cannot run {tokens[0]!r} directly; call the interpreter (for example python.exe or powershell.exe)"
        )
    return tokens


def _validate_cmd_script(script_path: str, args: Sequence[str]) -> None:
    """Enforces cmd.exe quoting/metacharacter safety on the script path and every argument."""
    for ch in script_path:
        if ch in _CMD_ALWAYS_FORBIDDEN_PATH_CHARS:
            raise CheckConfigError(
                f"character {ch!r} is not allowed in .cmd/.bat path {script_path!r}; "
                f"call the .exe directly"
            )
    if " " not in script_path and "\t" not in script_path:
        for ch in script_path:
            if ch.isspace() or ch in _CMD_UNQUOTED_FORBIDDEN_PATH_CHARS:
                raise CheckConfigError(
                    f"character {ch!r} in unquoted .cmd/.bat path {script_path!r} is unsafe for cmd.exe; "
                    f"call the .exe directly"
                )
    for arg in args:
        for ch in arg:
            if not (ch.isalpha() or ch.isdigit() or ch == " " or ch in _ALLOWED_CMD_ARG_PUNCT):
                raise CheckConfigError(
                    f"character {ch!r} is not allowed in arguments to .cmd/.bat scripts; "
                    f"call the .exe directly"
                )


def _has_path_separator(program: str) -> bool:
    return "\\" in program or "/" in program or bool(os.path.splitdrive(program)[0])


def _candidate_files(base_path: str) -> List[str]:
    _, ext = os.path.splitext(base_path)
    if ext.lower() in ALLOWED_EXTS:
        return [base_path, *(base_path + s for s in ALLOWED_EXTS)]
    return [base_path + s for s in ALLOWED_EXTS]


def _project_path(entry: str, working_dir: str) -> bool:
    if _is_inside_or_equal(os.path.abspath(entry), os.path.abspath(working_dir)):
        return True
    for parent in Path(entry).parents:
        try:
            if os.path.samefile(parent, working_dir):
                return True
        except OSError:
            continue
    return False


def resolve_bare_program(program: str, working_dir: str, excluded: Sequence[str] = ()) -> str:
    """Resolves a bare program name on PATH only, skipping empty, relative, and project entries.
    excluded: more directories that count as the project (the user's checkouts of a worktree job)."""
    roots = [working_dir, *excluded]
    real_roots = [_real_dir(root) for root in roots]
    path_env = os.environ.get("PATH") or ""
    for raw_entry in path_env.split(os.pathsep):
        entry = raw_entry.strip().strip('"')
        if not entry:
            continue
        if not os.path.isabs(entry) or any(_project_path(entry, root) for root in roots):
            continue
        try:
            entry_real = _real_dir(entry)
        except OSError:
            continue
        if any(_is_inside_or_equal(entry_real, root) for root in real_roots):
            continue
        for candidate in _candidate_files(os.path.join(entry_real, program)):
            if os.path.isfile(candidate):
                return os.path.abspath(candidate)
    raise CheckConfigError(
        f"unknown check program {program!r}: not found on PATH (.exe, .com, .cmd, .bat)"
    )


def _build_argv(resolved_program: str, args: Sequence[str], working_dir: str) -> List[str]:
    _reject_shell(resolved_program)
    if resolved_program.lower().endswith(SCRIPT_EXTS):
        if working_dir.startswith(("\\\\", "//")):
            raise CheckConfigError(".cmd/.bat checks require a drive-letter path for working_dir")
        _validate_cmd_script(resolved_program, args)
        argv = [system_cmd_exe(), "/d", "/c", "call", resolved_program, *args]
    else:
        argv = [resolved_program, *args]
    if len(subprocess.list2cmdline(argv)) > MAX_COMMAND_LINE_CHARS:
        raise CheckConfigError(f"check command line exceeds {MAX_COMMAND_LINE_CHARS} characters")
    return argv


def validate_checks(checks: Any, *, working_dir: str, use_sandbox: bool = False,
                    kind: str = "execute", excluded: Sequence[str] = ()) -> List[str]:
    """Validates checks before job creation (and on request.json load in runner.py).
    Returns [] when checks is None or empty."""
    if checks is None:
        return []
    if not isinstance(checks, list):
        raise CheckConfigError("checks must be a list of command strings")
    if not checks:
        return []
    if kind != "execute":
        raise CheckConfigError("checks are only supported for execute jobs")
    if use_sandbox:
        raise CheckConfigError(
            "checks cannot be combined with use_sandbox=True (checks run outside the Worker sandbox)"
        )
    if len(checks) > MAX_CHECKS:
        raise CheckConfigError(f"at most {MAX_CHECKS} checks are allowed (got {len(checks)})")

    wd_abs = os.path.abspath(working_dir)
    validated: List[str] = []
    for raw in checks:
        tokens = split_command(raw)
        prog, args = tokens[0], tokens[1:]
        if not _has_path_separator(prog):
            resolved = resolve_bare_program(prog, wd_abs, excluded)
            _build_argv(resolved, args, working_dir)
        else:
            drive, _ = os.path.splitdrive(prog)
            if drive and not os.path.isabs(prog):
                raise CheckConfigError(f"drive-relative check program path is not allowed: {prog!r}")
            candidate_abs = os.path.abspath(os.path.join(wd_abs, prog))
            if prog.lower().endswith(SCRIPT_EXTS):
                _build_argv(candidate_abs, args, working_dir)
            elif len(subprocess.list2cmdline([candidate_abs, *args])) > MAX_COMMAND_LINE_CHARS:
                raise CheckConfigError(f"check command line exceeds {MAX_COMMAND_LINE_CHARS} characters")
        validated.append(raw)
    return validated


def resolve_for_execution(command: str, working_dir: str, excluded: Sequence[str] = ()) -> List[str]:
    """Resolves a validated check command to its concrete CreateProcessW argv right before running."""
    tokens = split_command(command)
    prog, args = tokens[0], tokens[1:]
    wd_abs = os.path.abspath(working_dir)
    if not _has_path_separator(prog):
        resolved = resolve_bare_program(prog, wd_abs, excluded)
        return _build_argv(resolved, args, working_dir)

    drive, _ = os.path.splitdrive(prog)
    if drive and not os.path.isabs(prog):
        raise CheckConfigError(f"drive-relative check program path is not allowed: {prog!r}")
    base = os.path.abspath(os.path.join(wd_abs, prog))
    for candidate in _candidate_files(base):
        if os.path.isfile(candidate):
            return _build_argv(os.path.abspath(candidate), args, working_dir)
    _, ext = os.path.splitext(prog)
    if ext and ext.lower() not in ALLOWED_EXTS and os.path.isfile(base):
        raise CheckConfigError(
            f"cannot run {prog!r}: only .exe, .com, .cmd and .bat programs can run"
        )
    raise CheckConfigError(f"check program not found: {base!r}")


def initial_checks_block(commands: Optional[Sequence[str]], *,
                         skipped: Optional[str] = None) -> Optional[dict]:
    """Builds the initial/provisional checks dict for result.json, or None when none requested."""
    if not commands:
        return None
    return {
        "complete": False,
        "skipped": encodable(skipped) if skipped else None,
        "passed": 0,
        "total": len(commands),
        "duration_s": 0.0,
        "items": [
            {
                "command": encodable(cmd),
                "outcome": "not_run",
                "exit_code": None,
                "duration_s": 0.0,
                "log": None,
                "tail": [],
                "detail": None,
            }
            for cmd in commands
        ],
    }


def read_tail(log_path: str, *, passed: bool) -> List[str]:
    """Reads the UTF-8 replacement-decoded tail of a check log (last 3 lines if passed, else
    last 20 lines and at most 4000 characters)."""
    try:
        size = os.path.getsize(log_path)
        if size <= 0:
            return []
        with open(log_path, "rb") as f:
            f.seek(max(0, size - TAIL_READ_BYTES))
            raw = f.read()
    except OSError:
        return []
    text = raw.decode("utf-8", errors="replace")
    max_lines = PASSED_TAIL_LINES if passed else FAILED_TAIL_LINES
    lines = text.splitlines()[-max_lines:]
    if not lines:
        return []
    joined = "\n".join(lines)
    if len(joined) > FAILED_TAIL_MAX_CHARS:
        joined = "..." + joined[-(FAILED_TAIL_MAX_CHARS - 3):]
        lines = joined.splitlines()[-max_lines:]
    return [encodable(line) for line in lines]


def _file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def run_checks(
    commands: Sequence[str],
    *,
    working_dir: str,
    job_dir: str,
    job_id: str,
    cancel_path: str,
    heartbeat_interval_s: float,
    on_phase: Callable[[str], None],
    on_heartbeat: Callable[[], None],
    on_progress: Callable[[dict], None],
    excluded: Sequence[str] = (),
) -> dict:
    """Executes checks one by one in dedicated Job Objects within CHECKS_BUDGET_S.
    Updates phase, emits heartbeats, and saves progress before launch and after each check."""
    block = initial_checks_block(commands)
    assert block is not None
    items: List[Dict[str, Any]] = block["items"]
    total = len(items)

    check_env = workers.clean_worker_env()
    check_env[workers.ACTIVE_JOB_ENV] = job_id

    started_all = time.monotonic()
    budget_deadline = started_all + CHECKS_BUDGET_S
    next_heartbeat = started_all + heartbeat_interval_s

    def refresh_totals() -> None:
        block["passed"] = sum(1 for it in items if it["outcome"] == "passed")
        block["duration_s"] = round(time.monotonic() - started_all, 1)
        block["complete"] = all(it["outcome"] not in ("not_run", "cancelled") for it in items)

    for idx, raw_cmd in enumerate(commands, start=1):
        item = items[idx - 1]
        try:
            on_phase(f"checks {idx}/{total}")
        except Exception:
            pass

        now = time.monotonic()
        if now >= next_heartbeat:
            try:
                on_heartbeat()
            except Exception:
                pass
            next_heartbeat = now + heartbeat_interval_s

        if os.path.exists(cancel_path):
            item["detail"] = "cancelled by Master"
            refresh_totals()
            on_progress(block)
            break

        if time.monotonic() >= budget_deadline:
            item["detail"] = f"checks budget ({CHECKS_BUDGET_S:g}s) exceeded"
            refresh_totals()
            on_progress(block)
            break

        try:
            argv = resolve_for_execution(raw_cmd, working_dir, excluded)
        except Exception as error:
            item["outcome"] = "not_started"
            item["detail"] = encodable(str(error))
            refresh_totals()
            on_progress(block)
            continue

        log_path = os.path.join(job_dir, f"check-{idx}.log")
        env = check_env
        if os.path.basename(argv[0]).lower() == "cmd.exe" and not _has_path_separator(split_command(raw_cmd)[0]):
            key = "NoDefaultCurrentDirectoryInExePath"
            env = {k: v for k, v in check_env.items() if k.lower() != key.lower()}
            env[key] = "1"

        item.update(log=encodable(log_path), detail="started; interrupted before it finished")
        on_progress(block)
        log_file = None
        chk_job = None
        chk_proc = None
        chk_started = time.monotonic()
        outcome = "failed"
        exit_code: Optional[int] = None
        detail: Optional[str] = None
        try:
            log_file = open(log_path, "wb")
            chk_job = winjob.create_job()
            chk_proc = winjob.launch_in_job(
                chk_job, argv, cwd=working_dir, env=env,
                stdin=None, stdout=log_file, stderr=log_file,
            )
        except Exception as error:
            if chk_proc is not None:
                chk_proc.close()
                chk_proc = None
            if chk_job is not None and not chk_job.closed:
                try:
                    chk_job.close()
                except OSError:
                    pass
                chk_job = None
            if log_file is not None:
                try:
                    log_file.close()
                except OSError:
                    pass
                log_file = None
            item["outcome"] = "not_started"
            item["detail"] = encodable(str(error))
            refresh_totals()
            on_progress(block)
            continue

        try:
            while True:
                now = time.monotonic()
                if now >= next_heartbeat:
                    try:
                        on_heartbeat()
                    except Exception:
                        pass
                    next_heartbeat = now + heartbeat_interval_s

                rc = chk_proc.wait(POLL_S)
                if _file_size(log_path) > MAX_LOG_BYTES:
                    outcome = "output_limit"
                    exit_code = None
                    detail = f"output exceeded {MAX_LOG_BYTES} bytes"
                    break
                if rc is not None:
                    exit_code = rc
                    outcome = "passed" if rc == 0 else "failed"
                    break
                if os.path.exists(cancel_path):
                    outcome = "cancelled"
                    exit_code = None
                    detail = "cancelled by Master"
                    break
                if time.monotonic() >= budget_deadline:
                    outcome = "timed_out"
                    exit_code = None
                    detail = f"checks budget ({CHECKS_BUDGET_S:g}s) exceeded"
                    break
        finally:
            try:
                if chk_job is not None and not chk_job.closed:
                    chk_job.terminate()
                    chk_job.wait_empty(TREE_EXIT_WAIT_S)
                if chk_proc is not None:
                    chk_proc.wait(TREE_EXIT_WAIT_S)
            except OSError:
                pass
            if chk_proc is not None:
                chk_proc.close()
            if chk_job is not None and not chk_job.closed:
                try:
                    chk_job.close()
                except OSError:
                    pass
            if log_file is not None:
                try:
                    log_file.close()
                except OSError:
                    pass

        item["outcome"] = outcome
        item["exit_code"] = exit_code
        item["duration_s"] = round(time.monotonic() - chk_started, 1)
        item["log"] = encodable(log_path)
        item["tail"] = read_tail(log_path, passed=(outcome == "passed"))
        item["detail"] = detail
        refresh_totals()
        on_progress(block)

        if outcome in ("cancelled", "timed_out"):
            break

    return block
