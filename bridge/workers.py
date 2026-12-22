"""
Worker CLI adapters for the master-worker bridge.

Stdlib only. One small adapter per supported Worker CLI ("antigravity", "claude", "codex")
and the registry dict WORKERS. Neither runner.py nor bridgecore.py contains per-worker
branching: differences in executable discovery, command-line syntax, output parsing,
sandbox support and failure rules live on the adapter.
"""

import glob
import json
import os
import re
import shutil
import tomllib
from typing import Dict, Iterator, List, Mapping, Optional

USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "cache_read_tokens",
    "total_tokens",
)

# Set by the runner for its Worker: the id of the job the Worker belongs to.
ACTIVE_JOB_ENV = "MASTER_WORKER_ACTIVE_JOB"

_STRIP_ENV_EXACT = frozenset({
    ACTIVE_JOB_ENV,
    "CLAUDECODE",
    "CLAUDE_PID",
    "CLAUDE_EFFORT",
    "CODEX_THREAD_ID",
})

_STRIP_ENV_PREFIXES = (
    "CLAUDE_CODE_CHILD_",
    "CLAUDE_CODE_MESSAGING_",
    "CLAUDE_CODE_SESSION_",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_STARTER_",
    "CLAUDE_CODE_SSE_PORT",
    "CODEX_SANDBOX",
)

_BARE_TOML_KEY_RE = re.compile(r"\A[A-Za-z0-9_-]+\Z")

# Shape only: the CLIs change their model names and effort levels too often for a list.
MAX_MODEL_CHARS = 128
_MODEL_RE = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9._:/@\[\]() -]*[A-Za-z0-9._:/@\[\]()-])?\Z")
_EFFORT_RE = re.compile(r"\A[a-z]{1,16}\Z")

_TOML_ESCAPES = {
    "\\": "\\\\",
    '"': '\\"',
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}


class BridgeError(Exception):
    """A request the bridge refuses. The message is meant for the Master as it is."""


def clean_worker_env(environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Copy of environ (default os.environ) without the Master session's own variables."""
    source = os.environ if environ is None else environ
    cleaned: Dict[str, str] = {}
    for key, value in source.items():
        if not key or key.startswith("="):
            continue
        upper = key.upper()
        if upper in _STRIP_ENV_EXACT:
            continue
        if upper.startswith(_STRIP_ENV_PREFIXES):
            continue
        cleaned[str(key)] = str(value)
    return cleaned


def check_model_options(model, effort) -> tuple:
    """(model, effort) as they go to the Worker CLI, None for each one not requested ("" or None).
    Raises BridgeError on any other value that does not have the right shape."""
    if model is None or model == "":
        model = None
    elif not isinstance(model, str) or len(model) > MAX_MODEL_CHARS or not _MODEL_RE.fullmatch(model):
        raise BridgeError(f"model must be 1 to {MAX_MODEL_CHARS} characters: first a letter or digit, then letters, "
                          f"digits, . _ : / @ [ ] ( ) - and spaces inside")
    if effort is None or effort == "":
        effort = None
    elif not isinstance(effort, str) or not _EFFORT_RE.fullmatch(effort):
        raise BridgeError("effort must be one lowercase word of 1 to 16 letters (a-z)")
    return model, effort


def _model_flags(request: dict) -> List[str]:
    """['--model', M, '--effort', E], each pair only when requested."""
    flags: List[str] = []
    if request.get("model"):
        flags += ["--model", request["model"]]
    if request.get("effort"):
        flags += ["--effort", request["effort"]]
    return flags


def _is_exe(path: Optional[str]) -> bool:
    return bool(path and path.lower().endswith(".exe") and os.path.isfile(path))


def _check_env_override(worker_name: str, env_var: str) -> Optional[str]:
    """If env_var is set, validates it points to an existing .exe (no fallback on bad values)."""
    raw = os.environ.get(env_var)
    if raw is None or not raw.strip():
        return None
    candidate = os.path.abspath(os.path.expanduser(raw.strip()))
    if not candidate.lower().endswith(".exe"):
        raise BridgeError(
            f"{env_var} for worker '{worker_name}' must point to a .exe executable, got: '{candidate}'"
        )
    if not os.path.isfile(candidate):
        raise BridgeError(
            f"{env_var} for worker '{worker_name}' does not exist: '{candidate}'"
        )
    return candidate


_REAL_SHUTIL_WHICH = shutil.which


def _on_path(*names: str) -> Iterator[str]:
    """Candidate files for names in every absolute PATH folder, in PATH order. Never the current
    directory, which can be an untrusted project: shutil.which looks there first on Windows."""
    for entry in (os.environ.get("PATH") or "").split(os.pathsep):
        directory = os.path.expanduser(entry.strip().strip('"'))
        if os.path.isabs(directory):
            for name in names:
                yield os.path.abspath(os.path.join(directory, name))


def _which_exe(exe_name: str) -> Optional[str]:
    """Finds exe_name on PATH, ignoring current working directory and non-.exe shims."""
    if shutil.which is not _REAL_SHUTIL_WHICH:
        found = shutil.which(exe_name)
        return os.path.abspath(found) if _is_exe(found) else None
    return next((path for path in _on_path(exe_name) if _is_exe(path)), None)


def _which_shim(command_name: str) -> Optional[str]:
    """Finds a command or shim on PATH without implicitly searching cwd."""
    if shutil.which is not _REAL_SHUTIL_WHICH:
        return shutil.which(command_name)
    return next(filter(os.path.isfile, _on_path(command_name + ".exe", command_name + ".cmd")), None)


def _int_or_none(value) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _empty_usage() -> Dict[str, Optional[int]]:
    return dict.fromkeys(USAGE_FIELDS, None)


def _format_toml_key(key: str) -> str:
    if _BARE_TOML_KEY_RE.fullmatch(key):
        return key
    escaped = []
    for ch in key:
        if ch in _TOML_ESCAPES:
            escaped.append(_TOML_ESCAPES[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            escaped.append(f"\\u{ord(ch):04x}")
        else:
            escaped.append(ch)
    return '"' + "".join(escaped) + '"'


def _codex_mcp_disable_args() -> List[str]:
    """Returns ['-c', 'mcp_servers.<name>.enabled=false', ...] from $CODEX_HOME/config.toml."""
    raw_home = os.environ.get("CODEX_HOME")
    if raw_home is not None and raw_home.strip():
        home_dir = os.path.expanduser(raw_home.strip())
    else:
        home_dir = os.path.join(os.path.expanduser("~"), ".codex")
    config_path = os.path.join(home_dir, "config.toml")
    try:
        with open(config_path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    servers = data.get("mcp_servers")
    if not isinstance(servers, dict):
        return []
    args: List[str] = []
    for name in servers:
        if isinstance(name, str):
            args += ["-c", f"mcp_servers.{_format_toml_key(name)}.enabled=false"]
    return args


def _has_hidden_segment(base_dir: str, candidate_path: str) -> bool:
    rel = os.path.relpath(candidate_path, base_dir)
    return any(part.startswith(".") and part not in (".", "..") for part in rel.split(os.sep))


class WorkerAdapter:
    name: str = ""
    env_var: str = ""
    supports_sandbox: bool = True
    fail_on_denied_actions: bool = False
    fail_on_error_status: bool = True

    def validate_options(self, kind: str, use_sandbox: bool) -> None:
        if use_sandbox and not self.supports_sandbox:
            raise BridgeError(
                f"use_sandbox=True is not supported for worker '{self.name}' on Windows "
                f"(its CLI offers no sandbox that confines writes to the project); use worker 'codex' for that"
            )

    def resolve(self) -> str:
        raise NotImplementedError

    def build_command(self, request: dict, prompt_value: str, transport: str, job_dir: str) -> List[str]:
        raise NotImplementedError

    def parse_output(self, text: str) -> Optional[dict]:
        raise NotImplementedError

    def adjust_env(self, env: Dict[str, str], request: dict) -> Dict[str, str]:
        """The environment of the Worker, given the one of clean_worker_env."""
        return env

    def effort_warning(self, stderr_path: str) -> Optional[str]:
        """The line of stderr.log saying that the CLI ignored the requested effort, or None."""
        return None


class AntigravityWorker(WorkerAdapter):
    name = "antigravity"
    env_var = "MASTER_WORKER_ANTIGRAVITY_PATH"
    # agy 1.6.1 has --sandbox, but together with --dangerously-skip-permissions, which headless
    # turns use, it did not stop writes outside the project when tested on Windows.
    supports_sandbox = False
    fail_on_denied_actions = True
    fail_on_error_status = False

    def resolve(self) -> str:
        override = _check_env_override(self.name, self.env_var)
        if override:
            return override
        local_app_data = os.environ.get("LOCALAPPDATA") or ""
        if local_app_data.strip():
            known = os.path.abspath(os.path.join(local_app_data, "agy", "bin", "agy.exe"))
            if _is_exe(known):
                return known
        on_path = _which_exe("agy.exe")
        if on_path:
            return on_path
        raise BridgeError(
            f"executable for worker '{self.name}' (agy.exe) was not found; "
            f"set {self.env_var} to the full path of agy.exe"
        )

    def build_command(self, request: dict, prompt_value: str, transport: str, job_dir: str) -> List[str]:
        pre_args = list(request.get("worker_pre_args") or [])
        command = [
            request["worker_path"],
            *pre_args,
            "-p",
            prompt_value,
            "--output-format",
            "json",
            "--dangerously-skip-permissions",
        ]
        if request.get("kind") == "plan":
            command.append("--disable-slash-commands")
        if request.get("continue_session") and request.get("conversation_id"):
            command += ["--conversation", request["conversation_id"]]
        command += _model_flags(request)
        return command

    def parse_output(self, text: str) -> Optional[dict]:
        stripped = (text or "").strip()
        if not stripped:
            return None
        raw = None
        marker = '{"conversation_id":'
        candidates = (stripped, stripped[stripped.find(marker):] if marker in stripped else "")
        for candidate in candidates:
            if not candidate:
                continue
            try:
                loaded = json.loads(candidate)
            except ValueError:
                continue
            if isinstance(loaded, dict):
                raw = loaded
                break
        if raw is None:
            return None

        raw_usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else None
        if raw_usage is not None:
            usage = {field: _int_or_none(raw_usage.get(field)) for field in USAGE_FIELDS}
        else:
            usage = _empty_usage()

        dur = raw.get("duration_seconds")
        duration_seconds = (
            float(dur)
            if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur >= 0
            else None
        )
        raw_status = raw.get("status")
        status = raw_status if isinstance(raw_status, str) and raw_status else "SUCCESS"
        conv_id = raw.get("conversation_id")
        resp = raw.get("response")
        err = raw.get("error")
        denials = raw.get("denied_actions")
        return {
            "conversation_id": conv_id if isinstance(conv_id, str) and conv_id else None,
            "status": status,
            "response": resp if isinstance(resp, str) else None,
            "error": err if isinstance(err, str) and err else None,
            "denied_actions": denials if isinstance(denials, list) else None,
            "duration_seconds": duration_seconds,
            "num_turns": _int_or_none(raw.get("num_turns")),
            "usage": usage,
            "models": None,
        }


class ClaudeWorker(WorkerAdapter):
    name = "claude"
    env_var = "MASTER_WORKER_CLAUDE_PATH"
    supports_sandbox = False
    fail_on_denied_actions = False
    fail_on_error_status = True

    def resolve(self) -> str:
        override = _check_env_override(self.name, self.env_var)
        if override:
            return override
        on_path = _which_exe("claude.exe")
        if on_path:
            return on_path
        local_bin = os.path.abspath(os.path.join(os.path.expanduser("~"), ".local", "bin", "claude.exe"))
        if _is_exe(local_bin):
            return local_bin
        shim = _which_shim("claude")
        if shim:
            if _is_exe(shim):
                return os.path.abspath(shim)
            shim_dir = os.path.dirname(os.path.abspath(shim))
            npm_exe = os.path.join(
                shim_dir, "node_modules", "@anthropic-ai", "claude-code", "bin", "claude.exe"
            )
            if _is_exe(npm_exe):
                return os.path.abspath(npm_exe)
        raise BridgeError(
            f"executable for worker '{self.name}' (claude.exe) was not found "
            f"(.cmd/.ps1 shims are never launched); set {self.env_var} to the full path of claude.exe"
        )

    def build_command(self, request: dict, prompt_value: str, transport: str, job_dir: str) -> List[str]:
        pre_args = list(request.get("worker_pre_args") or [])
        command = [
            request["worker_path"],
            *pre_args,
            "-p",
            prompt_value,
            "--output-format",
            "json",
            "--strict-mcp-config",
        ]
        if request.get("continue_session") and request.get("conversation_id"):
            command += ["--resume", request["conversation_id"]]
        if request.get("kind") == "plan":
            command += ["--tools", "Read,Glob,Grep", "--disable-slash-commands"]
        else:
            command.append("--dangerously-skip-permissions")
        if transport == "file":
            command += ["--add-dir", job_dir]
        command += _model_flags(request)
        return command

    def adjust_env(self, env: Dict[str, str], request: dict) -> Dict[str, str]:
        """CLAUDE_CODE_EFFORT_LEVEL can win over --effort, so it goes when an effort is requested."""
        if not request.get("effort"):
            return env
        return {key: value for key, value in env.items() if key.upper() != "CLAUDE_CODE_EFFORT_LEVEL"}

    def effort_warning(self, stderr_path: str) -> Optional[str]:
        """Claude only warns about an effort it does not know, then uses its default."""
        try:
            with open(stderr_path, "rb") as f:
                for line in iter(lambda: f.readline(65536), b""):    # bounded: a line may be huge
                    if b"Unknown --effort value" in line:
                        return line.decode("utf-8", errors="replace").strip()[:300]
        except OSError:
            pass
        return None

    def parse_output(self, text: str) -> Optional[dict]:
        stripped = (text or "").strip()
        if not stripped:
            return None
        raw = None
        try:
            loaded = json.loads(stripped)
            if isinstance(loaded, dict) and loaded.get("type") == "result":
                raw = loaded
        except ValueError:
            for line in reversed(stripped.splitlines()):
                line = line.strip()
                if not line:
                    continue
                try:
                    loaded = json.loads(line)
                except ValueError:
                    continue
                if isinstance(loaded, dict) and loaded.get("type") == "result":
                    raw = loaded
                    break
        if raw is None:
            return None

        session_id = raw.get("session_id")
        result_text = raw.get("result")
        is_error = bool(raw.get("is_error"))
        raw_subtype = raw.get("subtype")
        subtype = raw_subtype if isinstance(raw_subtype, str) and raw_subtype else None

        if not is_error and subtype == "success":
            status = "SUCCESS"
            error = None
        else:
            status = subtype if subtype else "ERROR"
            err_candidates = []
            if isinstance(raw.get("error"), str) and raw["error"].strip():
                err_candidates.append(raw["error"].strip())
            if isinstance(raw.get("errors"), list):
                joined = "; ".join(str(item) for item in raw["errors"] if item)
                if joined:
                    err_candidates.append(joined)
            if isinstance(result_text, str) and result_text.strip():
                err_candidates.append(result_text.strip())
            if raw.get("api_error_status") is not None:
                err_candidates.append(f"api_error_status={raw['api_error_status']}")
            error = err_candidates[0] if err_candidates else (subtype or "claude error")

        dur_ms = raw.get("duration_ms")
        duration_seconds = (
            float(dur_ms) / 1000.0
            if isinstance(dur_ms, (int, float)) and not isinstance(dur_ms, bool) and dur_ms >= 0
            else None
        )
        denials = raw.get("permission_denials")
        model_usage = raw.get("modelUsage")

        raw_usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else None
        if raw_usage is not None:
            base_in = _int_or_none(raw_usage.get("input_tokens"))
            cache_create = _int_or_none(raw_usage.get("cache_creation_input_tokens"))
            cache_read = _int_or_none(raw_usage.get("cache_read_input_tokens"))
            if base_in is not None:
                in_tokens = base_in + (cache_create or 0) + (cache_read or 0)
            else:
                in_tokens = None
            out_tokens = _int_or_none(raw_usage.get("output_tokens"))
            details = (
                raw_usage.get("output_tokens_details")
                if isinstance(raw_usage.get("output_tokens_details"), dict)
                else {}
            )
            thinking_tokens = _int_or_none(details.get("thinking_tokens"))
            total_tokens = (
                in_tokens + out_tokens
                if (in_tokens is not None and out_tokens is not None)
                else None
            )
            usage = {
                "input_tokens": in_tokens,
                "output_tokens": out_tokens,
                "thinking_tokens": thinking_tokens,
                "cache_read_tokens": cache_read,
                "total_tokens": total_tokens,
            }
        else:
            usage = _empty_usage()

        return {
            "conversation_id": session_id if isinstance(session_id, str) and session_id else None,
            "status": status,
            "response": result_text if isinstance(result_text, str) else None,
            "error": error,
            "denied_actions": denials if isinstance(denials, list) else None,
            "duration_seconds": duration_seconds,
            "num_turns": _int_or_none(raw.get("num_turns")),
            "usage": usage,
            "models": sorted(model_usage) if isinstance(model_usage, dict) else None,
        }


class CodexWorker(WorkerAdapter):
    name = "codex"
    env_var = "MASTER_WORKER_CODEX_PATH"
    supports_sandbox = True
    fail_on_denied_actions = False
    fail_on_error_status = True

    def resolve(self) -> str:
        override = _check_env_override(self.name, self.env_var)
        if override:
            return override
        on_path = _which_exe("codex.exe")
        if on_path:
            return on_path
        shim = _which_shim("codex")
        if shim:
            if _is_exe(shim):
                return os.path.abspath(shim)
            shim_dir = os.path.dirname(os.path.abspath(shim))
            for leaf_dir in ("bin", "codex"):
                pattern = os.path.join(
                    shim_dir,
                    "node_modules",
                    "@openai",
                    "codex",
                    "node_modules",
                    "@openai",
                    "codex-win32-*",
                    "vendor",
                    "*",
                    leaf_dir,
                    "codex.exe",
                )
                for candidate in sorted(glob.glob(pattern)):
                    if not _has_hidden_segment(shim_dir, candidate) and _is_exe(candidate):
                        return os.path.abspath(candidate)
        raise BridgeError(
            f"executable for worker '{self.name}' (codex.exe) was not found "
            f"(.cmd/.ps1 shims are never launched); set {self.env_var} to the full path of codex.exe"
        )

    def build_command(self, request: dict, prompt_value: str, transport: str, job_dir: str) -> List[str]:
        pre_args = list(request.get("worker_pre_args") or [])
        command = [
            request["worker_path"],
            *pre_args,
            "exec",
            "--json",
            "--skip-git-repo-check",
        ]
        if request.get("kind") == "plan":
            command += ["-s", "read-only", "-c", 'approval_policy="never"']
        elif request.get("use_sandbox"):
            command += ["-s", "workspace-write", "-c", 'approval_policy="never"']
        else:
            command.append("--dangerously-bypass-approvals-and-sandbox")
        command += _codex_mcp_disable_args()
        if request.get("model"):
            command += ["--model", request["model"]]
        if request.get("effort"):
            command += ["-c", f'model_reasoning_effort="{request["effort"]}"']
        if request.get("continue_session") and request.get("conversation_id"):
            command += ["resume", request["conversation_id"]]
        command.append(prompt_value)
        return command

    def parse_output(self, text: str) -> Optional[dict]:
        if not text or not text.strip():
            return None
        events = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                loaded = json.loads(line)
            except ValueError:
                continue
            if isinstance(loaded, dict) and isinstance(loaded.get("type"), str):
                events.append(loaded)
        if not events:
            return None

        conversation_id: Optional[str] = None
        last_final_answer: Optional[str] = None
        last_any_message: Optional[str] = None
        turn_completed = False
        failed = False
        errors: List[str] = []
        item_errors: List[str] = []
        usage = _empty_usage()

        for event in events:
            etype = event.get("type")
            if etype == "thread.started":
                tid = event.get("thread_id")
                if isinstance(tid, str) and tid:
                    conversation_id = tid
            elif etype == "item.completed":
                item = event.get("item") if isinstance(event.get("item"), dict) else {}
                itype = item.get("type")
                if itype == "agent_message":
                    msg = item.get("text")
                    if isinstance(msg, str):
                        last_any_message = msg
                        if item.get("phase") == "final_answer":
                            last_final_answer = msg
                elif itype == "error":
                    if item.get("severity") != "warning":
                        msg = item.get("message")
                        if isinstance(msg, str) and msg:
                            item_errors.append(msg)
            elif etype == "turn.completed":
                # The turn's own outcome decides: an earlier "error" event was transient (a retried
                # request). Its text is kept, so the Master sees it in the Transport line.
                turn_completed, failed = True, False
                raw_usage = event.get("usage") if isinstance(event.get("usage"), dict) else None
                if raw_usage is not None:
                    in_tokens = _int_or_none(raw_usage.get("input_tokens"))
                    out_tokens = _int_or_none(raw_usage.get("output_tokens"))
                    cache_read = _int_or_none(raw_usage.get("cached_input_tokens"))
                    thinking_tokens = _int_or_none(raw_usage.get("reasoning_output_tokens"))
                    total_tokens = (
                        in_tokens + out_tokens
                        if (in_tokens is not None and out_tokens is not None)
                        else None
                    )
                    usage = {
                        "input_tokens": in_tokens,
                        "output_tokens": out_tokens,
                        "thinking_tokens": thinking_tokens,
                        "cache_read_tokens": cache_read,
                        "total_tokens": total_tokens,
                    }
            elif etype == "turn.failed":
                failed = True
                err_obj = event.get("error")
                if isinstance(err_obj, dict) and isinstance(err_obj.get("message"), str) and err_obj["message"]:
                    errors.append(err_obj["message"])
                elif isinstance(err_obj, str) and err_obj:
                    errors.append(err_obj)
                elif isinstance(event.get("message"), str) and event["message"]:
                    errors.append(event["message"])
            elif etype == "error":
                failed = True
                msg = event.get("message")
                if isinstance(msg, str) and msg:
                    errors.append(msg)
                elif isinstance(event.get("error"), dict):
                    nested = event["error"].get("message")
                    if isinstance(nested, str) and nested:
                        errors.append(nested)

        response = last_final_answer if last_final_answer is not None else last_any_message
        if turn_completed and not failed:
            status = "SUCCESS"
            error = "; ".join(errors) or None
        else:
            status = "FAILED"
            chosen = errors or item_errors
            if chosen:
                error = "; ".join(chosen)
            elif not turn_completed:
                error = "codex turn did not complete"
            else:
                error = "codex turn failed"

        return {
            "conversation_id": conversation_id,
            "status": status,
            "response": response,
            "error": error,
            "denied_actions": None,
            "duration_seconds": None,
            "num_turns": None,
            "usage": usage,
            "models": None,
        }


WORKERS: Dict[str, WorkerAdapter] = {
    "antigravity": AntigravityWorker(),
    "claude": ClaudeWorker(),
    "codex": CodexWorker(),
}

VALID_WORKERS = tuple(WORKERS.keys())


def get_worker(name: str) -> WorkerAdapter:
    """Returns the adapter for `name` or raises BridgeError listing the valid Worker names."""
    if not isinstance(name, str) or not name.strip():
        raise BridgeError(f"worker is required and must be one of: {', '.join(VALID_WORKERS)}")
    adapter = WORKERS.get(name.strip().lower())
    if adapter is None:
        raise BridgeError(f"unknown worker {name!r}; valid workers are: {', '.join(VALID_WORKERS)}")
    return adapter
