"""
Observed filesystem and Git change evidence for execute jobs.

Stdlib plus winjob and workers. Independent from bridgecore and jobstore.
Walks the working directory through extended-length paths (\\\\?\\ and \\\\?\\UNC\\) with os.scandir
and os.lstat (never DirEntry.stat, which can hold stale directory-entry metadata for hard links
on NTFS), without hashing or copying files and without following symbolic links or junctions.
"""

import os
import stat
import subprocess
import tempfile
import time
from typing import Dict, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple

import winjob
import workers

SCAN_TIMEOUT_S = 30.0
GIT_TIMEOUT_S = 10.0
MAX_LIST_PATHS = 5000

# Caches and dependency trees skipped by both execute evidence scans and plan snapshots.
IGNORED_DIRS = frozenset({
    ".git", "__pycache__", ".venv", "node_modules", ".gradle", ".next", ".nuxt", ".svelte-kit", ".turbo",
    ".parcel-cache", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox"})


class ScanCancelled(Exception):
    """cancel.request appeared during the baseline scan."""


class ScanTimeout(TimeoutError):
    """A filesystem scan exceeded its deadline."""


class ScanError(OSError):
    """The root working directory itself could not be scanned."""


class ScanResult(NamedTuple):
    files: Dict[str, Tuple[int, int]]
    not_scanned: Set[str]
    unreadable: Set[str]
    dir_links: Set[str] = set()


def _encodable(value: str) -> str:
    """Makes lone NTFS UTF-16 surrogates UTF-8/JSON-encodable via backslash escapes."""
    return value.encode("utf-8", "backslashreplace").decode("utf-8")


def _is_valid_utf8(value: str) -> bool:
    try:
        value.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _to_extended_path(path: str) -> str:
    """Win32 extended-length path so trailing dots/spaces and >260-char paths work in lstat/scandir."""
    if path.startswith("\\\\?\\"):
        return path
    full = os.path.abspath(path)
    if full.startswith("\\\\?\\"):
        return full
    if full.startswith("\\\\"):
        return "\\\\?\\UNC\\" + full[2:]
    return "\\\\?\\" + full


def _strip_extended(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def _real_dir(path: str) -> str:
    """Canonical directory path preserving drive roots ('C:\\\\') instead of stripping to 'C:'."""
    return os.path.normpath(os.path.realpath(os.path.abspath(_strip_extended(path))))


def _is_strictly_inside(child_real: str, parent_real: str) -> bool:
    c_key = os.path.normcase(child_real)
    p_key = os.path.normcase(parent_real)
    if c_key == p_key:
        return False
    prefix = p_key if p_key.endswith(os.sep) else p_key + os.sep
    return c_key.startswith(prefix)


def _is_link_stat(info: os.stat_result) -> bool:
    return (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_reparse_tag", 0) == stat.IO_REPARSE_TAG_MOUNT_POINT)


def _is_dir_stat(info: os.stat_result) -> bool:
    return (stat.S_ISDIR(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_DIRECTORY))


def is_dir_link(path: str) -> bool:
    """Symbolic link or junction. os.walk does not follow the former but does follow the latter."""
    try:
        info = os.lstat(_to_extended_path(path))
    except OSError:
        return False
    return _is_link_stat(info)


def store_skip_paths(working_dir: str, job_dir: str) -> Tuple[str, ...]:
    """Paths inside working_dir that belong to the job store and must not be scanned:
    dirname(dirname(job_dir)) when strictly inside working_dir, otherwise job_dir when inside."""
    wd_real = _real_dir(working_dir)
    jd_real = _real_dir(job_dir)
    store_real = os.path.normpath(os.path.dirname(os.path.dirname(jd_real)))
    if _is_strictly_inside(store_real, wd_real):
        return (store_real,)
    if _is_strictly_inside(jd_real, wd_real):
        return (jd_real,)
    return ()


def scan(root: str, skip: Iterable[str] = (), deadline: Optional[float] = None, *,
         cancel_path: Optional[str] = None) -> ScanResult:
    """Iterative os.scandir walk of root recording {posix_rel_path: (size, mtime_ns)} via os.lstat.
    Never follows symbolic links or junctions, skips IGNORED_DIRS and `skip`, and records existing
    skipped folders, directory links and unreadable paths."""
    root_real = _real_dir(root)
    root_ext = _to_extended_path(os.path.abspath(_strip_extended(root)))
    if deadline is None:
        deadline = time.monotonic() + SCAN_TIMEOUT_S

    skip_rels: Set[str] = set()
    for item in (skip or ()):
        if not item:
            continue
        raw_target = _strip_extended(item)
        target = raw_target if os.path.isabs(raw_target) else os.path.join(root_real, raw_target)
        target_real = _real_dir(target)
        if _is_strictly_inside(target_real, root_real):
            skip_rels.add(os.path.relpath(target_real, root_real).replace("\\", "/"))

    def check_limits() -> None:
        if cancel_path and os.path.exists(cancel_path):
            raise ScanCancelled("cancel.request arrived during baseline scan")
        if time.monotonic() > deadline:
            raise ScanTimeout(f"scan exceeded time limit ({SCAN_TIMEOUT_S:g}s)")

    files: Dict[str, Tuple[int, int]] = {}
    not_scanned: Set[str] = set()
    unreadable: Set[str] = set()
    dir_links: Set[str] = set()
    stack: List[Tuple[str, str]] = [(root_ext, "")]

    while stack:
        check_limits()
        current_dir, rel_dir = stack.pop()
        try:
            it = os.scandir(current_dir)
        except OSError as error:
            if not rel_dir:
                raise ScanError(f"working_dir could not be scanned: {error}") from error
            unreadable.add(rel_dir)
            continue

        try:
            with it:
                for idx, entry in enumerate(it):
                    if (idx & 0xFF) == 0:
                        check_limits()
                    name = entry.name
                    rel_posix = f"{rel_dir}/{name}" if rel_dir else name
                    if rel_posix in skip_rels:
                        not_scanned.add(rel_posix)
                        continue
                    child_ext = (f"{current_dir}{name}" if current_dir.endswith("\\")
                                 else f"{current_dir}\\{name}")
                    try:
                        info = os.lstat(child_ext)
                    except FileNotFoundError:
                        continue    # disappeared between scandir and lstat: counts as absent
                    except OSError:
                        unreadable.add(rel_posix)
                        continue
                    if _is_dir_stat(info):
                        if name in IGNORED_DIRS:
                            not_scanned.add(name)
                        elif _is_link_stat(info):
                            not_scanned.add(rel_posix)
                            dir_links.add(rel_posix)
                        else:
                            stack.append((child_ext, rel_posix))
                    else:
                        files[rel_posix] = (info.st_size, info.st_mtime_ns)
        except (ScanCancelled, ScanTimeout):
            raise
        except OSError as error:
            if not rel_dir:
                raise ScanError(f"working_dir scan interrupted by I/O error: {error}") from error
            unreadable.add(rel_dir)

    check_limits()
    return ScanResult(files=files, not_scanned=not_scanned, unreadable=unreadable, dir_links=dir_links)


def _sanitize_git_dict(git: Optional[dict]) -> Optional[dict]:
    if not isinstance(git, dict):
        return None
    out = {}
    for k, v in git.items():
        out[_encodable(str(k))] = _encodable(v) if isinstance(v, str) else v
    return out


def unavailable_changes(reason: str, *, tree_empty: Optional[bool] = None,
                        not_scanned: Iterable[str] = (), unreadable: Iterable[str] = (),
                        git: Optional[dict] = None) -> dict:
    """Changes block when a complete before/after comparison could not be produced."""
    return {
        "available": False,
        "reason": _encodable(str(reason)) if reason is not None else None,
        "incomplete": tree_empty is not True,
        "created": [],
        "modified": [],
        "deleted": [],
        "ignored": [],
        "counts": None,
        "git": _sanitize_git_dict(git),
        "not_scanned": sorted({_encodable(str(p)) for p in not_scanned})[:MAX_LIST_PATHS],
        "unreadable": sorted({_encodable(str(p)) for p in unreadable})[:MAX_LIST_PATHS],
    }


def _is_under_unreadable(path: str, unreadable_set: Set[str]) -> bool:
    if not unreadable_set:
        return False
    if path in unreadable_set:
        return True
    idx = path.find("/")
    while idx != -1:
        if path[:idx] in unreadable_set:
            return True
        idx = path.find("/", idx + 1)
    return False


def _is_strictly_under(path: str, prefixes: Set[str]) -> bool:
    if not prefixes:
        return False
    idx = path.find("/")
    while idx != -1:
        if path[:idx] in prefixes:
            return True
        idx = path.find("/", idx + 1)
    return False


# ---- Git facts --------------------------------------------------------------------------

def _git_env() -> Dict[str, str]:
    env = {str(k): str(v) for k, v in os.environ.items()
           if k and not k.startswith("=") and not k.upper().startswith("GIT_")}
    env["LC_ALL"] = "C"
    return env


def _has_dot_git_here_or_parent(cwd: str) -> bool:
    cur = os.path.abspath(_strip_extended(cwd))
    while True:
        try:
            if os.path.exists(_to_extended_path(os.path.join(cur, ".git"))):
                return True
        except OSError:
            pass
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


def _run_git(cwd: str, args: Sequence[str], *, deadline: Optional[float] = None,
             stdin_bytes: Optional[bytes] = None) -> Optional[subprocess.CompletedProcess]:
    """Runs git.exe inside a dedicated kill-on-close Windows Job Object with delete-on-close
    temporary files (never pipes, which block if a child outlives git.exe)."""
    if deadline is None:
        deadline = time.monotonic() + GIT_TIMEOUT_S
    if time.monotonic() >= deadline:
        return None
    git_exe = workers._which_exe("git.exe")
    if git_exe is None:
        return None

    command = [git_exe, "--no-optional-locks", "-c", "core.fsmonitor=false",
               "-c", f"core.hooksPath={os.devnull}", *args]
    cwd_clean = os.path.abspath(_strip_extended(cwd))
    job = None
    proc = None
    in_f = out_f = err_f = None
    try:
        out_f = tempfile.TemporaryFile()
        err_f = tempfile.TemporaryFile()
        if stdin_bytes is not None:
            in_f = tempfile.TemporaryFile()
            in_f.write(stdin_bytes)
            in_f.flush()
            in_f.seek(0)
        job = winjob.create_job()
        proc = winjob.launch_in_job(
            job, command, cwd=cwd_clean, env=_git_env(),
            stdin=in_f, stdout=out_f, stderr=err_f,
        )
        if in_f is not None:
            in_f.close()
            in_f = None
        wait_s = max(0.0, deadline - time.monotonic())
        rc = proc.wait(wait_s)
        try:
            job.terminate()
            job.wait_empty(1.0 if rc is None else 0.5)
        except OSError:
            pass
        if rc is None:
            return None
        out_f.seek(0)
        stdout_data = out_f.read()
        err_f.seek(0)
        stderr_data = err_f.read()
        return subprocess.CompletedProcess(command, rc, stdout_data, stderr_data)
    except (OSError, ValueError):
        return None
    finally:
        for f in (in_f, out_f, err_f):
            if f is not None:
                try:
                    f.close()
                except OSError:
                    pass
        if proc is not None:
            proc.close()
        if job is not None and not job.closed:
            try:
                job.close()
            except OSError:
                pass


def git_state(cwd: str, *, deadline: Optional[float] = None) -> Optional[dict]:
    """Current Git repository identity, HEAD and branch for cwd under one shared deadline.
    Returns {"inside": False, ...} only when Git explicitly confirms no worktree (or git.exe is
    absent and no .git exists in cwd or any parent), {"inside": True, "git_dir", "head", "branch"}
    inside a readable worktree, or None on any Git failure."""
    if deadline is None:
        deadline = time.monotonic() + GIT_TIMEOUT_S
    if workers._which_exe("git.exe") is None:
        if not _has_dot_git_here_or_parent(cwd):
            return {"inside": False, "git_dir": None, "head": None, "branch": None}
        return None

    probe = _run_git(cwd, ["rev-parse", "--is-inside-work-tree", "--absolute-git-dir"],
                     deadline=deadline)
    if probe is None:
        return None
    out_lines = probe.stdout.decode("utf-8", errors="replace").splitlines()
    err_text = probe.stderr.decode("utf-8", errors="replace")
    if probe.returncode != 0:
        if "not a git repository" in err_text.lower():
            return {"inside": False, "git_dir": None, "head": None, "branch": None}
        return None
    if out_lines and out_lines[0].strip() == "false":
        return {"inside": False, "git_dir": None, "head": None, "branch": None}
    if len(out_lines) < 2 or out_lines[0].strip() != "true":
        return None
    raw_git_dir = out_lines[1].strip()
    if not raw_git_dir:
        return None
    git_dir = os.path.normcase(os.path.normpath(os.path.realpath(raw_git_dir)))

    head_proc = _run_git(cwd, ["rev-parse", "--verify", "-q", "HEAD"], deadline=deadline)
    if head_proc is None:
        return None
    if head_proc.returncode == 0:
        head = head_proc.stdout.decode("utf-8", errors="replace").strip() or None
    elif head_proc.returncode == 1 and not head_proc.stderr.strip():
        head = None     # unborn branch
    else:
        return None

    branch_proc = _run_git(cwd, ["symbolic-ref", "-q", "--short", "HEAD"], deadline=deadline)
    if branch_proc is None:
        return None
    if branch_proc.returncode == 0:
        branch = branch_proc.stdout.decode("utf-8", errors="replace").strip() or None
    elif branch_proc.returncode == 1 and not branch_proc.stderr.strip():
        branch = None   # detached HEAD
    else:
        return None

    return {"inside": True, "git_dir": git_dir, "head": head, "branch": branch}


def git_facts(cwd: str, before: Optional[dict], after: Optional[dict], *,
              deadline: Optional[float] = None) -> Optional[dict]:
    """Builds the Git repository and HEAD/branch summary from before/after git_state snapshots."""
    if before is None or after is None:
        return None
    if deadline is None:
        deadline = time.monotonic() + GIT_TIMEOUT_S

    in_before = bool(before.get("inside"))
    in_after = bool(after.get("inside"))
    if not in_before and not in_after:
        return None

    head_before = before.get("head") if in_before else None
    branch_before = before.get("branch") if in_before else None
    head_after = after.get("head") if in_after else None
    branch_after = after.get("branch") if in_after else None

    if not in_before and in_after:
        repository = "created"
        commits_ahead: Optional[int] = None
    elif in_before and not in_after:
        repository = "removed"
        commits_ahead = None
    elif before.get("git_dir") != after.get("git_dir"):
        repository = "different"
        commits_ahead = None
    else:
        repository = "same"
        if head_before == head_after:
            commits_ahead = 0
        elif head_before is None and head_after is not None:
            cnt = _run_git(cwd, ["rev-list", "--count", "HEAD"], deadline=deadline)
            if cnt is None or cnt.returncode != 0:
                return None
            try:
                commits_ahead = int(cnt.stdout.decode("utf-8", errors="replace").strip())
            except ValueError:
                return None
        elif head_before is not None and head_after is None:
            commits_ahead = None
        else:
            anc = _run_git(cwd, ["merge-base", "--is-ancestor", head_before, head_after],
                           deadline=deadline)
            if anc is None:
                return None
            if anc.returncode == 0:
                cnt = _run_git(cwd, ["rev-list", "--count", f"{head_before}..{head_after}"],
                               deadline=deadline)
                if cnt is None or cnt.returncode != 0:
                    return None
                try:
                    commits_ahead = int(cnt.stdout.decode("utf-8", errors="replace").strip())
                except ValueError:
                    return None
            elif anc.returncode == 1 and not anc.stderr.strip():
                commits_ahead = None
            else:
                return None

    return _sanitize_git_dict({
        "repository": repository,
        "head_before": head_before,
        "head_after": head_after,
        "branch_before": branch_before,
        "branch_after": branch_after,
        "commits_ahead": commits_ahead,
    })


def git_ignored(cwd: str, paths: Sequence[str], *,
                deadline: Optional[float] = None) -> Optional[Set[str]]:
    """Subset of UTF-8-valid POSIX relative `paths` ignored by Git, or None if check-ignore failed."""
    if not paths:
        return set()
    valid_paths = [p for p in paths if _is_valid_utf8(p)]
    if not valid_paths:
        return set()
    payload = ("\0".join(valid_paths) + "\0").encode("utf-8")
    done = _run_git(cwd, ["check-ignore", "-z", "--stdin"], deadline=deadline, stdin_bytes=payload)
    if done is None:
        return None
    if done.returncode == 0:
        return {p for p in done.stdout.decode("utf-8", errors="replace").split("\0") if p}
    if done.returncode == 1 and not done.stderr.strip():
        return set()
    return None


def compare(root: str, before: ScanResult, after: ScanResult, *,
            pre_git: Optional[dict] = None, tree_empty: Optional[bool] = None,
            git_deadline: Optional[float] = None) -> dict:
    """Compares two ScanResults of root and enriches the diff with read-only Git facts."""
    all_unreadable = before.unreadable | after.unreadable
    asymmetric_links = before.dir_links ^ after.dir_links

    if all_unreadable or asymmetric_links:
        before_files = {
            p: m for p, m in before.files.items()
            if not _is_under_unreadable(p, all_unreadable) and not _is_strictly_under(p, asymmetric_links)
        }
        after_files = {
            p: m for p, m in after.files.items()
            if not _is_under_unreadable(p, all_unreadable) and not _is_strictly_under(p, asymmetric_links)
        }
    else:
        before_files = before.files
        after_files = after.files

    raw_created = sorted(p for p in after_files if p not in before_files)
    raw_modified = sorted(p for p, meta in after_files.items()
                          if p in before_files and before_files[p] != meta)
    raw_deleted = sorted(p for p in before_files if p not in after_files)
    all_changed = raw_created + raw_modified + raw_deleted

    if git_deadline is None:
        git_deadline = time.monotonic() + GIT_TIMEOUT_S

    try:
        post_git = git_state(root, deadline=git_deadline)
    except Exception:
        post_git = None
    try:
        git_info = git_facts(root, pre_git, post_git, deadline=git_deadline)
    except Exception:
        git_info = None

    ignored_all: List[str] = []
    if post_git is None:
        # F1: ignored count is None whenever the Git state after the job is None.
        ignored_count: Optional[int] = None
    elif not post_git.get("inside"):
        ignored_count = 0
    elif not all_changed:
        ignored_count = 0
    else:
        try:
            ig = git_ignored(root, all_changed, deadline=git_deadline)
        except Exception:
            ig = None
        if ig is None:
            ignored_count = None
        else:
            if ig:
                raw_created = [p for p in raw_created if p not in ig]
                raw_modified = [p for p in raw_modified if p not in ig]
                raw_deleted = [p for p in raw_deleted if p not in ig]
                ignored_all = [p for p in all_changed if p in ig]
            ignored_count = len(ignored_all)

    enc_created = sorted(_encodable(p) for p in raw_created)
    enc_modified = sorted(_encodable(p) for p in raw_modified)
    enc_deleted = sorted(_encodable(p) for p in raw_deleted)
    enc_ignored = sorted(_encodable(p) for p in ignored_all)
    enc_not_scanned = sorted({_encodable(p) for p in (before.not_scanned | after.not_scanned)})
    enc_unreadable = sorted({_encodable(p) for p in all_unreadable})

    counts = {
        "created": len(enc_created),
        "modified": len(enc_modified),
        "deleted": len(enc_deleted),
        "ignored": ignored_count,
    }
    return {
        "available": True,
        "reason": None,
        "incomplete": tree_empty is not True,
        "created": enc_created[:MAX_LIST_PATHS],
        "modified": enc_modified[:MAX_LIST_PATHS],
        "deleted": enc_deleted[:MAX_LIST_PATHS],
        "ignored": enc_ignored[:MAX_LIST_PATHS],
        "counts": counts,
        "git": git_info,
        "not_scanned": enc_not_scanned[:MAX_LIST_PATHS],
        "unreadable": enc_unreadable[:MAX_LIST_PATHS],
    }
