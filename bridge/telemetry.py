"""
Telemetry & Measurement for the master-worker bridge.

Stdlib only. Independent from runner and bridgecore.
Provides:
- Usage & token metrics extraction from normalized Worker output.
- Job metadata normalization and validation.
- Ledger entry formatting (strictly metadata & metrics, no free text/prompts).
- Safe locked append to ledger (at-least-once, crash tolerant).
- Fault-tolerant reading and deduplication of ledger entries.
"""

from datetime import datetime, timezone
import hashlib
import json
import msvcrt
import os
import re
import time
from typing import Any, Dict, List, Optional

SCHEMA = 1

USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "cache_read_tokens",
    "total_tokens",
)

METADATA_FIELDS = (
    "purpose",
    "milestone",
    "round",
    "task_class",
    "parent_job_id",
)

LEDGER_KEYS = (
    "schema",
    "recorded_at",
    "job_id",
    "kind",
    "worker",
    "created_at",
    "started_at",
    "ended_at",
    "state",
    "worker_status",
    "exit_reason",
    "finalized_by",
    "conversation_id",
    "continue_session",
    "working_dir_name",
    "working_dir_hash",
    "purpose",
    "milestone",
    "round",
    "task_class",
    "parent_job_id",
    "timeout_seconds",
    "turn_duration_s",
    "num_turns",
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "cache_read_tokens",
    "total_tokens",
    "prompt_chars",
    "response_chars",
    "stdout_bytes",
    "stderr_bytes",
    "prompt_transport",
    "files_changed",
    "checks_passed",
    "checks_total",
    "model",
    "effort",
    "models_reported",
    "worktree",
)

_PARENT_JOB_ID_RE = re.compile(r"\A[0-9a-f]{32}\Z")


def now_iso() -> str:
    """Same format as jobstore.now_iso (UTC, milliseconds, Z suffix)."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def build_telemetry(
    parsed: Optional[dict],
    prompt_chars: Optional[int] = None,
    response_chars: Optional[int] = None,
    stdout_bytes: Optional[int] = None,
    stderr_bytes: Optional[int] = None,
) -> dict:
    """Builds the telemetry dict for result.json.

    - "usage" is always a dict with all 5 USAGE_FIELDS.
    - A value is kept only if int (not bool) >= 0; otherwise null.
    - "num_turns" is int (not bool) >= 0; otherwise null.
    - Never 0 for unknown values.
    """
    raw_usage = parsed.get("usage") if isinstance(parsed, dict) else None
    usage_dict: Dict[str, Optional[int]] = {}
    if isinstance(raw_usage, dict):
        for field in USAGE_FIELDS:
            val = raw_usage.get(field)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                usage_dict[field] = val
            else:
                usage_dict[field] = None
    else:
        for field in USAGE_FIELDS:
            usage_dict[field] = None

    raw_turns = parsed.get("num_turns") if isinstance(parsed, dict) else None
    if isinstance(raw_turns, int) and not isinstance(raw_turns, bool) and raw_turns >= 0:
        num_turns = raw_turns
    else:
        num_turns = None

    return {
        "schema": SCHEMA,
        "usage": usage_dict,
        "num_turns": num_turns,
        "prompt_chars": prompt_chars,
        "response_chars": response_chars,
        "stdout_bytes": stdout_bytes,
        "stderr_bytes": stderr_bytes,
    }


def normalize_metadata(
    purpose: Optional[str] = None,
    milestone: Optional[str] = None,
    round_number: Optional[int] = None,
    task_class: Optional[str] = None,
    parent_job_id: Optional[str] = None,
) -> dict:
    """Validates and normalizes job metadata.

    Raises ValueError on invalid values (never silently sanitizes).
    Returns dict with all 5 METADATA_FIELDS (null for omitted/empty).
    """
    def check_str(name: str, val: Any) -> Optional[str]:
        if val is None:
            return None
        if not isinstance(val, str):
            raise ValueError(f"{name} must be a string")
        stripped = val.strip()
        if not stripped:
            return None
        if len(stripped) > 64:
            raise ValueError(f"{name} must be at most 64 characters (got {len(stripped)})")
        if any(ord(c) < 32 or ord(c) == 127 for c in stripped):
            raise ValueError(f"{name} must not contain control characters or line breaks")
        return stripped

    norm_purpose = check_str("purpose", purpose)
    norm_milestone = check_str("milestone", milestone)
    norm_task_class = check_str("task_class", task_class)

    norm_round: Optional[int]
    if round_number is None or round_number == "":
        norm_round = None
    else:
        if isinstance(round_number, bool) or not isinstance(round_number, int) or round_number < 0:
            raise ValueError("round must be a non-negative integer")
        norm_round = round_number

    norm_parent: Optional[str]
    if parent_job_id is None or parent_job_id == "":
        norm_parent = None
    else:
        if not isinstance(parent_job_id, str):
            raise ValueError("parent_job_id must be a 32-character lowercase hex string")
        p_str = parent_job_id.strip()
        if not p_str:
            norm_parent = None
        else:
            if not _PARENT_JOB_ID_RE.fullmatch(p_str):
                raise ValueError("parent_job_id must be a 32-character lowercase hex string")
            norm_parent = p_str

    return {
        "purpose": norm_purpose,
        "milestone": norm_milestone,
        "round": norm_round,
        "task_class": norm_task_class,
        "parent_job_id": norm_parent,
    }


def _model_fields(req: dict, res: dict) -> dict:
    """What was requested (from the request when the job has no model block) and what the CLI
    reported. null when unknown."""
    block = res.get("model") if isinstance(res.get("model"), dict) else None
    model, effort = (block.get("requested"), block.get("effort")) if block else (req.get("model"), req.get("effort"))
    reported = block.get("reported") if block else None
    names = [name for name in reported if isinstance(name, str)] if isinstance(reported, list) else []
    return {
        "model": model if isinstance(model, str) and model else None,
        "effort": effort if isinstance(effort, str) and effort else None,
        "models_reported": names or None,
    }


def ledger_entry(request: Any, status: Any, result: Any) -> dict:
    """Builds a metadata-only ledger entry with exactly the keys in LEDGER_KEYS.

    Tolerates missing/None/non-dict inputs and legacy/V2 jobs.
    Never includes prompts, responses, or free text logs.
    """
    req = request if isinstance(request, dict) else {}
    st = status if isinstance(status, dict) else {}
    res = result if isinstance(result, dict) else {}

    st_exit = st.get("exit") if isinstance(st.get("exit"), dict) else {}
    res_exit = res.get("exit") if isinstance(res.get("exit"), dict) else {}
    exit_reason = st_exit.get("reason") or res_exit.get("reason")

    wd = req.get("working_dir") or st.get("working_dir")
    wd = wd if isinstance(wd, str) else None
    working_dir_name = os.path.basename(os.path.normpath(wd)) if wd else None

    wd_key = req.get("working_dir_key") if isinstance(req.get("working_dir_key"), str) else None
    if not wd_key and wd:
        wd_key = os.path.normcase(os.path.abspath(wd))
    working_dir_hash = (
        hashlib.sha256(wd_key.encode("utf-8")).hexdigest()[:16] if wd_key else None
    )

    # A worktree job belongs to its project: same name and hash as a job in the project directory.
    tree = req.get("worktree") if isinstance(req.get("worktree"), dict) else None
    if tree and isinstance(tree.get("source_dir"), str) and tree["source_dir"]:
        working_dir_name = os.path.basename(os.path.normpath(tree["source_dir"]))
        source_key = os.path.normcase(os.path.realpath(tree["source_dir"])).rstrip("\\/")
        working_dir_hash = hashlib.sha256(source_key.encode("utf-8")).hexdigest()[:16]

    meta = req.get("metadata") if isinstance(req.get("metadata"), dict) else {}

    telem = res.get("telemetry") if isinstance(res.get("telemetry"), dict) else None
    if telem:
        usage = telem.get("usage") if isinstance(telem.get("usage"), dict) else {}
        num_turns = telem.get("num_turns")
        input_tokens = usage.get("input_tokens")
        output_tokens = usage.get("output_tokens")
        thinking_tokens = usage.get("thinking_tokens")
        cache_read_tokens = usage.get("cache_read_tokens")
        total_tokens = usage.get("total_tokens")
        prompt_chars = (
            telem.get("prompt_chars")
            if telem.get("prompt_chars") is not None
            else res.get("prompt_chars", req.get("prompt_chars"))
        )
        response_chars = (
            telem.get("response_chars")
            if telem.get("response_chars") is not None
            else res.get("response_chars")
        )
        stdout_bytes = (
            telem.get("stdout_bytes")
            if telem.get("stdout_bytes") is not None
            else res.get("stdout_bytes")
        )
        stderr_bytes = (
            telem.get("stderr_bytes")
            if telem.get("stderr_bytes") is not None
            else res.get("stderr_bytes")
        )
    else:
        num_turns = None
        input_tokens = None
        output_tokens = None
        thinking_tokens = None
        cache_read_tokens = None
        total_tokens = None
        prompt_chars = res.get("prompt_chars", req.get("prompt_chars"))
        response_chars = res.get("response_chars")
        stdout_bytes = res.get("stdout_bytes")
        stderr_bytes = res.get("stderr_bytes")

    prompt_transport = res.get("prompt_transport") or req.get("prompt_transport")

    changes = res.get("changes") if isinstance(res.get("changes"), dict) else None
    files_changed: Optional[int] = None
    if (changes and changes.get("available") is True
            and changes.get("incomplete") is False
            and changes.get("unreadable") == []):
        counts = changes.get("counts") if isinstance(changes.get("counts"), dict) else None
        if counts is not None:
            c, m, d, ig = (counts.get("created"), counts.get("modified"),
                           counts.get("deleted"), counts.get("ignored"))
            if (all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (c, m, d))
                    and isinstance(ig, int) and not isinstance(ig, bool) and ig >= 0):
                files_changed = c + m + d

    checks_obj = res.get("checks") if isinstance(res.get("checks"), dict) else None
    checks_passed: Optional[int] = None
    checks_total: Optional[int] = None
    if checks_obj is not None and checks_obj.get("skipped") is None:
        items = checks_obj.get("items")
        valid = [it for it in items if isinstance(it, dict)] if isinstance(items, list) else []
        # A cancellation between two checks leaves the next one not_run, with this detail.
        cancelled = any(it.get("outcome") == "cancelled" or it.get("detail") == "cancelled by Master" for it in valid)
        any_ran = any(it.get("outcome") in ("passed", "failed", "timed_out", "output_limit")
                      or (it.get("outcome") == "not_run" and it.get("log")) for it in valid)
        cp, ct = checks_obj.get("passed"), checks_obj.get("total")
        if (any_ran and not cancelled
                and isinstance(cp, int) and not isinstance(cp, bool) and cp >= 0
                and isinstance(ct, int) and not isinstance(ct, bool) and ct > 0):
            checks_passed = cp
            checks_total = ct

    entry = {
        "schema": SCHEMA,
        "recorded_at": now_iso(),
        "job_id": st.get("job_id") or req.get("job_id") or res.get("job_id"),
        "kind": req.get("kind"),
        "worker": req.get("worker") or st.get("worker"),
        "created_at": st.get("created_at") or req.get("created_at"),
        "started_at": st.get("started_at"),
        "ended_at": st.get("ended_at"),
        "state": st.get("state"),
        "worker_status": res.get("worker_status"),
        "exit_reason": exit_reason,
        "finalized_by": st.get("finalized_by"),
        "conversation_id": st.get("conversation_id") or res.get("conversation_id") or req.get("conversation_id"),
        "continue_session": req.get("continue_session"),
        "working_dir_name": working_dir_name,
        "working_dir_hash": working_dir_hash,
        "purpose": meta.get("purpose"),
        "milestone": meta.get("milestone"),
        "round": meta.get("round"),
        "task_class": meta.get("task_class"),
        "parent_job_id": meta.get("parent_job_id"),
        "timeout_seconds": req.get("timeout_seconds"),
        "turn_duration_s": res.get("turn_duration_s"),
        "num_turns": num_turns,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "thinking_tokens": thinking_tokens,
        "cache_read_tokens": cache_read_tokens,
        "total_tokens": total_tokens,
        "prompt_chars": prompt_chars,
        "response_chars": response_chars,
        "stdout_bytes": stdout_bytes,
        "stderr_bytes": stderr_bytes,
        "prompt_transport": prompt_transport,
        "files_changed": files_changed,
        "checks_passed": checks_passed,
        "checks_total": checks_total,
        **_model_fields(req, res),
        "worktree": tree is not None,
    }
    return entry


def append_ledger(
    ledger_path: str,
    lock_path: str,
    entry: dict,
    lock_timeout_s: float = 2.0,
) -> None:
    """Appends one entry as a single JSON line to the ledger under a byte-range lock.

    - Creates directories if missing.
    - Tears/crashes tolerance: appends newline prefix if previous line was unclosed.
    - Single write + flush + fsync.
    - Raises OSError on failure.
    """
    os.makedirs(os.path.dirname(os.path.abspath(ledger_path)), exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)

    handle = open(lock_path, "a+b")
    try:
        deadline = time.monotonic() + lock_timeout_s
        while True:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise OSError(f"Timeout waiting for ledger lock: {lock_path}") from None
                time.sleep(0.01)

        try:
            with open(ledger_path, "a+b") as lf:
                lf.seek(0, os.SEEK_END)
                size = lf.tell()
                prefix = b""
                if size > 0:
                    lf.seek(size - 1)
                    last_byte = lf.read(1)
                    if last_byte != b"\n":
                        prefix = b"\n"
                line = json.dumps(entry, ensure_ascii=False)
                line = line.replace("\r", " ").replace("\n", " ")
                # A lone surrogate becomes its own JSON escape instead of blocking every later line.
                data = prefix + line.encode("utf-8", "backslashreplace") + b"\n"
                lf.write(data)
                lf.flush()
                os.fsync(lf.fileno())
        finally:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
    finally:
        handle.close()


def read_ledger(ledger_path: str) -> List[dict]:
    """Reads ledger entries tolerating corrupt lines.

    Missing file -> [].
    Invalid JSON lines are skipped.
    Duplicate job_ids keep the first occurrence.
    """
    if not os.path.isfile(ledger_path):
        return []
    entries = []
    seen_job_ids = set()
    with open(ledger_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            job_id = obj.get("job_id")
            if job_id:
                if job_id in seen_job_ids:
                    continue
                seen_job_ids.add(job_id)
            entries.append(obj)
    return entries


def summarize(entries: List[dict]) -> Dict[str, dict]:
    """Per-Worker totals of the execute jobs in the ledger. Averages skip unknown values; the
    rework share counts only the jobs whose round the Master recorded."""
    def average(rows: List[dict], key: str) -> Optional[float]:
        values = [r[key] for r in rows if isinstance(r.get(key), (int, float)) and not isinstance(r[key], bool)]
        return sum(values) / len(values) if values else None

    by_worker: Dict[str, List[dict]] = {}
    for entry in entries:
        if entry.get("kind") == "execute" and isinstance(entry.get("worker"), str):
            by_worker.setdefault(entry["worker"], []).append(entry)
    summary = {}
    for worker, rows in by_worker.items():
        rounds = [r["round"] for r in rows if type(r.get("round")) is int]
        checked = [
            (r["checks_passed"], r["checks_total"])
            for r in rows
            if type(r.get("checks_passed")) is int
            and type(r.get("checks_total")) is int
            and r["checks_total"] > 0
        ]
        summary[worker] = {
            "jobs": len(rows),
            "success": sum(r.get("state") == "SUCCEEDED" and r.get("worker_status") == "SUCCESS" for r in rows),
            "with_round": len(rounds), "rework": sum(value > 0 for value in rounds),
            "with_checks": len(checked), "checks_all_passed": sum(cp == ct for cp, ct in checked),
            "avg_duration_s": average(rows, "turn_duration_s"), "avg_tokens": average(rows, "total_tokens"),
        }
    return summary
