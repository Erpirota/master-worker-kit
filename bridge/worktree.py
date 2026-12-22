"""
Git worktrees for jobs that asked for one (worker_execute / worker_plan with worktree="name").

Stdlib plus evidence (Git runner), jobstore (directory keys) and workers. Independent from bridgecore.

    location   <main worktree>.worktrees\\<name>, next to the project and never inside it
    branch     worker/<name>, started at the HEAD of the checkout that contains working_dir

A worktree is created when it is missing and reused when it exists. Nothing here commits, merges,
resets, removes a worktree or changes a branch of the user. The only thing ever deleted is the
branch this very call created, while it still points at its base, when `git worktree add` failed.
Git runs through evidence._run_git: no hooks, no fsmonitor, no GIT_* variables, inside a Job
Object. The clean / smudge filters configured for the repository can still run.
"""

import contextlib
import os
import re
import time
from typing import Callable, Dict, List, NamedTuple, Optional

import evidence
import workers
from jobstore import _overlaps, working_dir_key
from workers import BridgeError

ADD_TIMEOUT_S = 300.0       # git worktree add writes every tracked file
LOCK_TIMEOUT_S = 310.0      # one creation: its checks (evidence.GIT_TIMEOUT_S) and its git worktree add
MAX_NAMES = 10

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_DEVICE_RE = re.compile(r"con|prn|aux|nul|com[0-9]|lpt[0-9]")


class Place(NamedTuple):
    """Where the worktree of a job is, or would be."""
    name: str
    path: str           # top level of the worktree
    branch: str
    cwd: str            # working directory of the job: path, or the same subdirectory as source_dir
    source_dir: str     # working_dir as the Master passed it
    top: str            # top level of the checkout that contains source_dir
    prefix: str         # source_dir relative to top, with "/", empty at the top level
    common_dir: str     # the .git directory all worktrees of the repository share
    main: str           # top level of the main worktree


# ---- Git calls --------------------------------------------------------------------------

def _git(cwd: str, *args: str, deadline: float):
    done = evidence._run_git(cwd, args, deadline=deadline)
    if done is None:
        raise BridgeError(f"git {args[0]} did not finish in time, or could not be started, in '{cwd}'. Try again.")
    return done


def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _reason(done) -> str:
    lines = [line.strip() for line in _text(done.stderr).splitlines()]
    return " | ".join(line for line in lines if line and not line.startswith("Preparing worktree"))[:600] \
        or f"exit code {done.returncode}"


def _worktrees(cwd: str, deadline: float) -> List[Dict[str, str]]:
    """Registered worktrees, the main one first: {"worktree": path, "HEAD": id, "branch": ref, "locked": why}."""
    done = _git(cwd, "worktree", "list", "--porcelain", "-z", deadline=deadline)
    if done.returncode != 0:
        raise BridgeError(f"git worktree list failed in '{cwd}': {_reason(done)}")
    entries = []
    for record in _text(done.stdout).split("\0\0"):
        entry = dict(line.partition(" ")[::2] for line in record.split("\0") if line)
        if "worktree" in entry:
            entries.append(entry)
    if not entries:
        raise BridgeError(f"git worktree list reported no worktree for '{cwd}'")
    return entries


def _registered(place: Place, deadline: float) -> Optional[Dict[str, str]]:
    key = working_dir_key(place.path)
    return next((e for e in _worktrees(place.top, deadline) if working_dir_key(e["worktree"]) == key), None)


def _status(place: Place, deadline: float) -> tuple:
    """(changed or staged tracked files, untracked and ignored entries) of the whole source checkout."""
    done = _git(place.top, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=normal",
                "--ignored", deadline=deadline)
    if done.returncode != 0:
        raise BridgeError(f"git status failed in '{place.top}': {_reason(done)}")
    changed, extra = [], []
    for item in _text(done.stdout).split("\0"):
        if item:
            (extra if item[:2] in ("??", "!!") else changed).append(item[3:])
    return changed, extra


def _some(names: List[str]) -> str:
    more = f" (+{len(names) - MAX_NAMES} more)" if len(names) > MAX_NAMES else ""
    return ", ".join(names[:MAX_NAMES]) + more


# ---- location ---------------------------------------------------------------------------

def check_name(name) -> str:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or _DEVICE_RE.fullmatch(name):
        raise BridgeError(f"invalid worktree name: {name!r}. Use 1 to 40 lowercase letters, digits and hyphens, "
                          f"starting with a letter or a digit; Windows device names such as 'con' are refused.")
    return name


def locate(source_dir: str, name: str, store_root: str) -> Place:
    """Where the worktree `name` for the existing directory source_dir belongs. Creates nothing."""
    check_name(name)
    if workers._which_exe("git.exe") is None:
        raise BridgeError("worktree needs git.exe, which is not on PATH. Install Git for Windows, "
                          "or call again without worktree.")
    deadline = time.monotonic() + evidence.GIT_TIMEOUT_S
    done = _git(source_dir, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir",
                "--show-prefix", "--show-superproject-working-tree", deadline=deadline)
    if done.returncode != 0:
        if "not a git repository" in _text(done.stderr).lower():
            raise BridgeError(f"'{source_dir}' is not in a Git repository. Run git init and commit the project, "
                              f"or call again without worktree.")
        raise BridgeError(f"Git cannot use '{source_dir}' as a checkout: {_reason(done)}. "
                          f"Fix that, or call again without worktree.")
    top, common_dir, prefix, *superproject = _text(done.stdout).splitlines()
    top = os.path.normpath(top)
    if superproject:
        raise BridgeError(f"'{source_dir}' is inside a Git submodule, where worktrees are not supported. "
                          f"Call again without worktree.")
    main = os.path.normpath(_worktrees(top, deadline)[0]["worktree"])
    path = os.path.join(main + ".worktrees", name)
    if _overlaps(working_dir_key(path), working_dir_key(top)) or _overlaps(working_dir_key(path),
                                                                          working_dir_key(main)):
        raise BridgeError(f"the worktree '{name}' would be at '{path}', which overlaps the checkout '{top}'. "
                          f"Pass the project path as working_dir, or call again without worktree.")
    if _overlaps(working_dir_key(path), working_dir_key(store_root)):
        raise BridgeError(f"the worktree '{name}' would be at '{path}', which overlaps the bridge job store "
                          f"'{store_root}'. Move the project elsewhere, or call again without worktree.")
    prefix = prefix.rstrip("/")
    return Place(name, path, f"worker/{name}", os.path.normpath(os.path.join(path, prefix)), source_dir, top,
                 prefix, os.path.normpath(common_dir), main)


def checkouts(place: Place) -> List[str]:
    """The user's checkouts: a bare check name must not resolve to a program inside them."""
    return list(dict.fromkeys((place.main, place.top)))


# ---- check, creation, reuse -------------------------------------------------------------

def _clear_commands(place: Place) -> str:
    return (f"If no Git command is still working on it, clear it with:\n"
            f"  git -C \"{place.top}\" worktree unlock \"{place.path}\"\n"
            f"  git -C \"{place.top}\" worktree remove --force \"{place.path}\"\n"
            f"  git -C \"{place.top}\" branch -d {place.branch}\n"
            f"Then call again.")


def kept_text(tree: dict, incomplete: bool = False) -> str:
    """Addition to the error of a call that failed after it had created the worktree `tree`."""
    state, force = "the same name reuses it. To clear it instead:", ""
    if incomplete:
        state, force = ("it may be incomplete. When no job uses that directory any more, clear it (if its .git file is "
                        "missing, delete the folder first) with:"), "--force "
    return (f"\nThe worktree '{tree['path']}' (branch {tree['branch']}) was already created and is kept: {state}\n"
            f"  git -C \"{tree['source_dir']}\" worktree remove {force}\"{tree['path']}\"\n"
            f"  git -C \"{tree['source_dir']}\" branch -d {tree['branch']}")


def _source_head(place: Place, deadline: float) -> str:
    """HEAD of the source checkout, after the checks that hold for new and existing worktrees."""
    done = _git(place.top, "rev-parse", "--verify", "-q", "HEAD^{commit}", deadline=deadline)
    head = _text(done.stdout).strip()
    if done.returncode != 0 or not head:
        raise BridgeError(f"the repository '{place.top}' has no commits yet, so there is nothing to start a "
                          f"worktree from. Commit the project first, or call again without worktree.")
    wanted = [".gitmodules"] + ([place.prefix] if place.prefix else [])
    done = _git(place.top, "ls-tree", "-z", head, "--", *wanted, deadline=deadline)
    if done.returncode != 0:
        raise BridgeError(f"git ls-tree failed in '{place.top}': {_reason(done)}")
    kinds = {}
    for item in _text(done.stdout).split("\0"):
        if item:
            info, _, path = item.partition("\t")
            kinds[path] = info.split(" ")[1]
    if ".gitmodules" in kinds:
        raise BridgeError(f"the repository '{place.top}' uses submodules, which a worktree would leave empty. "
                          f"Call again without worktree.")
    if place.prefix and kinds.get(place.prefix) != "tree":
        raise BridgeError(f"working_dir '{place.source_dir}' is not in the last commit, so a worktree would not "
                          f"contain it. Commit it, pass a tracked directory, or call again without worktree.")
    return head


def _check_reusable(place: Place, entry: Dict[str, str]) -> None:
    if "locked" in entry:
        if entry["locked"] == "initializing":
            raise BridgeError(f"the worktree '{place.path}' is incomplete: an earlier creation was interrupted. "
                              + _clear_commands(place))
        raise BridgeError(f"the worktree '{place.path}' is locked ({entry['locked'] or 'no reason given'}). Run "
                          f"git -C \"{place.top}\" worktree unlock \"{place.path}\", or use another name.")
    if not os.path.isdir(place.path):
        raise BridgeError(f"the folder of the worktree '{place.path}' is gone, but Git still lists it. Run "
                          f"git -C \"{place.top}\" worktree prune, or use another name.")
    if entry.get("branch") != f"refs/heads/{place.branch}":
        current = entry.get("branch", "a detached HEAD").removeprefix("refs/heads/")
        raise BridgeError(f"the worktree '{place.path}' is on {current}, not on {place.branch}. Run "
                          f"git -C \"{place.path}\" switch {place.branch}, or use another name.")


def _check_new(place: Place, deadline: float) -> None:
    if os.path.lexists(place.path):
        raise BridgeError(f"'{place.path}' exists but is not a worktree of this repository. Look at what it holds "
                          f"and move it away, or use another name.")
    done = _git(place.top, "show-ref", "--verify", "-q", f"refs/heads/{place.branch}", deadline=deadline)
    if done.returncode == 0:
        raise BridgeError(f"the branch {place.branch} exists but has no worktree at '{place.path}'. To go on with "
                          f"it run git -C \"{place.top}\" worktree add \"{place.path}\" {place.branch}; if it is "
                          f"merged, git -C \"{place.top}\" branch -d {place.branch}; or use another name.")


def _check_sparse(place: Place, head: str, deadline: float) -> None:
    """A new worktree takes over the sparse checkout patterns of its source. Asks for the patterns
    and not for the files: a file put back by hand is there, but would not be in the worktree."""
    if not place.prefix:
        return
    done = _git(place.top, "config", "--bool", "core.sparseCheckout", deadline=deadline)
    if _text(done.stdout).strip() != "true":
        return
    files = _git(place.top, "ls-tree", "-r", "-z", "--name-only", head, "--", place.prefix, deadline=deadline)
    done = evidence._run_git(place.top, ["sparse-checkout", "check-rules", "-z"], deadline=deadline,
                             stdin_bytes=files.stdout)
    # Git before 2.41 has no check-rules: there _check_identity finds out, after the creation.
    if files.returncode == 0 and done is not None and done.returncode == 0 and not done.stdout:
        raise BridgeError(f"working_dir '{place.source_dir}' is outside the sparse checkout of '{place.top}', so a "
                          f"worktree would not contain it. Include it with git -C \"{place.top}\" sparse-checkout add "
                          f"\"{place.prefix}\", or call again without worktree.")


def _missing_tracked(place: Place, deadline: float) -> List[str]:
    """Tracked files that are not in the worktree. Modified files say nothing: filters and line
    endings can make a fresh checkout look modified."""
    done = _git(place.path, "ls-files", "--deleted", "-z", deadline=deadline)
    if done.returncode != 0:
        raise BridgeError(f"git ls-files failed in '{place.path}': {_reason(done)}")
    return sorted({name for name in _text(done.stdout).split("\0") if name})


def _check_identity(place: Place, deadline: float) -> None:
    """The folder is the worktree Git has registered at this path, on its own branch. The list of
    worktrees cannot tell: it describes the entry, whatever has taken the place of the folder."""
    if not os.path.isdir(place.cwd):
        raise BridgeError(f"the worktree '{place.path}' has no directory '{place.prefix}'. Bring its branch up to "
                          f"date, or use another name.")
    done = _git(place.cwd, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir",
                "--absolute-git-dir", deadline=deadline)
    found = _text(done.stdout).splitlines()
    ours = done.returncode == 0 and len(found) == 3
    if ours:
        top, common_dir, git_dir = found
        try:
            with open(os.path.join(git_dir, "gitdir"), "r", encoding="utf-8") as f:
                linked = os.path.dirname(os.path.join(git_dir, f.read().strip()))   # can be relative to git_dir
        except (OSError, ValueError):       # not the directory of a linked worktree
            linked = ""
        ours = (working_dir_key(top) == working_dir_key(linked) == working_dir_key(place.path)
                and working_dir_key(common_dir) == working_dir_key(place.common_dir))
    if not ours:
        raise BridgeError(f"'{place.cwd}' does not belong to the worktree '{place.path}' of this repository (Git "
                          f"reports '{' | '.join(found) or _reason(done)}'). Look at what it holds and move it away, "
                          f"or use another name.")
    done = _git(place.cwd, "symbolic-ref", "-q", "HEAD", deadline=deadline)
    if _text(done.stdout).strip() != f"refs/heads/{place.branch}":
        raise BridgeError(f"the worktree '{place.path}' is not on {place.branch}. Run "
                          f"git -C \"{place.path}\" switch {place.branch}, or use another name.")


def _create(place: Place, head: str, deadline: float) -> None:
    """Branch first, in its own step: when that succeeds the branch is certainly ours."""
    done = _git(place.top, "branch", "--no-track", place.branch, head, deadline=deadline)
    if done.returncode != 0:
        raise BridgeError(f"git could not create the branch {place.branch}: {_reason(done)}. "
                          f"Fix that, or use another name.")
    parent = os.path.dirname(place.path)
    new_parent = not os.path.lexists(parent)
    done = evidence._run_git(place.top, ["worktree", "add", "--", place.path, place.branch],
                             deadline=time.monotonic() + ADD_TIMEOUT_S)
    if done is not None and done.returncode == 0:
        return
    reason = _reason(done) if done is not None else f"it did not finish within {ADD_TIMEOUT_S:g} s or did not start"
    deadline = time.monotonic() + evidence.GIT_TIMEOUT_S
    try:
        left = os.path.lexists(place.path) or _registered(place, deadline) is not None
    except BridgeError:
        left = True
    if left:
        raise BridgeError(f"git worktree add failed ({reason}) and left an incomplete worktree at '{place.path}'. "
                          + _clear_commands(place))
    # With the old value given, Git deletes the branch only if it still points at its base.
    done = _git(place.top, "update-ref", "-d", f"refs/heads/{place.branch}", head, deadline=deadline)
    rest = "" if done.returncode == 0 else f" The branch {place.branch} is still there."
    if new_parent:
        with contextlib.suppress(OSError):
            os.rmdir(parent)        # Git leaves it behind; only an empty folder can be removed like this
    raise BridgeError(f"git worktree add failed: {reason}. No worktree was created.{rest} "
                      f"Fix that and call again, or call without worktree.")


def open_worktree(place: Place, must_exist: bool, before_create: Callable[[], None],
                  after_create: Callable[[], None]) -> dict:
    """Reuses the worktree of `place`, or creates it, and returns its description for request.json.
    The caller holds the lock of the repository. Refusals come before anything is created, and
    before_create() is the caller's last chance for one. after_create() is for what can have
    happened meanwhile: from there on every error says that the worktree is kept. must_exist: a
    session is to be continued, which a new worktree cannot have."""
    deadline = time.monotonic() + evidence.GIT_TIMEOUT_S
    head = _source_head(place, deadline)
    entry = _registered(place, deadline)
    behind, branch, lost = None, None, 0
    if entry is None:
        _check_new(place, deadline)
        if must_exist:
            raise BridgeError(f"there is no worktree '{place.name}' yet, so there is no session to continue in it. "
                              f"Call again with continue_session=False, or check the name.")
        changed, extra = _status(place, deadline)
        if changed:
            raise BridgeError(f"tracked files of '{place.top}' have uncommitted changes, which a new worktree would "
                              f"not contain: {_some(changed)}. Commit or stash them, or call again without worktree.")
        _check_sparse(place, head, deadline)
        before_create()
        _create(place, head, deadline=time.monotonic() + evidence.GIT_TIMEOUT_S)
        try:
            after_create()          # before the checks below: they see what a plan that has ended removed
            if not os.path.isdir(place.cwd):
                raise BridgeError(f"the new worktree has no directory '{place.cwd}': something removed it, or a sparse "
                                  f"checkout leaves it out.")
            deadline = time.monotonic() + evidence.GIT_TIMEOUT_S
            _check_identity(place, deadline)
            gone = _missing_tracked(place, deadline)
            if gone:
                raise BridgeError(f"tracked files are missing from the new worktree: {_some(gone)}. Something removed "
                                  f"them while it was being created, for example the rollback of a plan.")
        except BridgeError as error:
            raise BridgeError(str(error) + kept_text(place._asdict(), incomplete=True)) from error
        base = head
    else:
        _check_reusable(place, entry)
        _check_identity(place, deadline)
        # From here on only information for the Master: a slow repository must not block a rework.
        base = own_head = entry.get("HEAD") or head
        extra = None
        try:
            done = _git(place.top, "merge-base", own_head, head, deadline=deadline)
            base = _text(done.stdout).strip() or own_head
            done = _git(place.top, "rev-list", "--count", f"{own_head}..{head}", deadline=deadline)
            behind = int(_text(done.stdout)) if done.returncode == 0 else None
            done = _git(place.top, "symbolic-ref", "-q", "--short", "HEAD", deadline=deadline)
            branch = _text(done.stdout).strip() or None
            lost = len(_missing_tracked(place, deadline))
            extra = [name for name in _status(place, deadline)[1]
                     if not os.path.lexists(os.path.join(place.path, name))]
        except (BridgeError, ValueError):
            pass
    missing = None
    if extra is not None:
        extra.sort(key=lambda name: (name.rstrip("/").count("/"), name))    # .env before a/b/__pycache__/
        missing = {"count": len(extra), "names": extra[:MAX_NAMES]}
    return {"name": place.name, "path": place.path, "branch": place.branch, "base": base,
            "created": entry is None, "source_dir": place.source_dir,
            "missing": missing, "behind": behind, "source_branch": branch, "lost": lost,
            "checkouts": checkouts(place)}
