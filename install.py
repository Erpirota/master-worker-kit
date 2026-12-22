"""
Installs the kit for the clients you use as Master: the five skills, the Master's instructions and
the registration of the MCP bridge. Standard library only.

    python install.py [--client claude|codex|antigravity]... [--default-worker NAME] [--dry-run] [--yes]

The whole plan is printed before anything changes. What is missing is installed; what would replace
something of the user's needs a yes and is backed up first. Links are never followed, and no value
from a client's configuration is ever printed.

Exit code: 0 done or nothing to do, 1 error, 2 something was skipped.
"""

import sys

if sys.platform != "win32" or sys.version_info < (3, 12):
    sys.exit("master-worker-kit needs Windows and Python 3.12 or later.")

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import tomllib
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "bridge"))
import workers  # noqa: E402

SERVER = os.path.join(ROOT, "bridge", "server.py")
REQUIREMENTS = os.path.join(ROOT, "bridge", "requirements.txt")
NAME = "master-worker"
START, END = b"<!-- master-worker-kit:start -->", b"<!-- master-worker-kit:end -->"
DEFAULT_WORKER = re.compile(rb"^Default Worker:.*$", re.M)
SAME, ADD, ASK, REPLACE, CONFLICT, WARNING = "same", "install", "ask", "REPLACE", "CONFLICT", "warning"
NO_CHANGE = "Nothing was changed here. Solve the problem, then run the installer again."
# Exit code 0: the bridge can start. 3: mcp is there but unusable (prints its version). 4: no mcp.
PROBE = """
import sys
try:
    from mcp.server.mcpserver import MCPServer
except Exception:
    from importlib import metadata
    try:
        print(metadata.version("mcp"))
    except metadata.PackageNotFoundError:
        sys.exit(4)
    sys.exit(3)
"""


class Conflict(Exception):
    """Something the installer reports and leaves alone."""


class Item:
    """One line of the plan. apply(item) keeps item.advice true: what to do if it fails at that point."""

    def __init__(self, state, text, apply=None):
        self.state, self.text, self.apply, self.advice = state, text, apply, NO_CHANGE


class Client:
    """Where a client keeps its things, and how its CLI adds and removes a server."""

    def __init__(self, name, home, env):
        chosen = (env.get({"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}.get(name, "")) or "").strip()
        chosen = os.path.abspath(os.path.expanduser(chosen)) if chosen else None
        base = chosen or os.path.join(home, {"claude": ".claude", "codex": ".codex", "antigravity": ".gemini"}[name])
        skills, instructions, config = {
            "claude": (os.path.join(base, "skills"), "CLAUDE.md", os.path.join(chosen or home, ".claude.json")),
            "codex": (os.path.join(home, ".agents", "skills"), "AGENTS.md", os.path.join(base, "config.toml")),
            "antigravity": (os.path.join(base, "config", "skills"), "GEMINI.md",
                            os.path.join(base, "config", "mcp_config.json"))}[name]
        self.name, self.skills, self.config = name, skills, config
        self.instructions = os.path.join(base, instructions)
        self.tops = (home, chosen)      # links are looked for below these folders
        scope = ["--scope", "user"] if name == "claude" else []
        self.add = ["mcp", "add", *scope, NAME, *([] if name == "antigravity" else ["--"]), sys.executable, SERVER]
        self.remove = ["mcp", "remove", *scope]

    def servers(self):
        """The servers in the client's configuration file. The errors never quote its content."""
        toml = self.config.endswith(".toml")
        try:
            with open(self.config, "rb") as f:
                text = f.read().decode("utf-8-sig")
            data = tomllib.loads(text) if toml else json.loads(text)
            servers = data.get("mcp_servers" if toml else "mcpServers") or {}
            if all(isinstance(entry, dict) for entry in servers.values()):
                return servers
        except FileNotFoundError:
            return {}
        except OSError as error:
            raise Conflict(f"{self.config} cannot be read ({error.strerror})") from None
        except (ValueError, AttributeError):
            pass
        raise Conflict(f"{self.config} is not in the expected format")


def run_command(argv, timeout=120):
    """Exit code and output of a program. The output may quote the user's settings: do not print it."""
    done = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=timeout, cwd=os.path.dirname(SERVER))
    return done.returncode, done.stdout.decode("utf-8", "replace").strip()


def command_line(argv):
    """The command as the user can paste it in PowerShell."""
    # PowerShell also ends a quoted text at the typographic quotes.
    words = [word if re.fullmatch(r"[\w:\\./-]+", word, re.ASCII)
             else "'" + re.sub("(['\u2018-\u201b])", r"\1\1", word) + "'" for word in argv]
    return ("& " if words[0].startswith("'") else "") + " ".join(words)


def refuse_links(path, tops=()):
    """Raises Conflict if path, or a folder above it up to one of `tops`, is a link or a junction."""
    while True:
        try:
            tag = os.lstat(path).st_reparse_tag
        except FileNotFoundError:
            tag = 0
        if tag in (stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT):
            raise Conflict(f"{path} is a link or a junction, which the installer never follows or replaces")
        parent = os.path.dirname(path)
        if not tops or parent in tops or parent == path:
            return
        path = parent


def read_tree(path):
    """{relative name: content} of a folder (None for a subfolder), with line endings normalised."""
    found = {}
    for folder, folders, files in os.walk(path, onerror=_raise):
        for name in folders + files:
            full = os.path.join(folder, name)
            refuse_links(full)
            found[os.path.relpath(full, path)] = None
            if name in files:
                with open(full, "rb") as f:
                    found[os.path.relpath(full, path)] = f.read().replace(b"\r\n", b"\n")
    return found


def _raise(error):
    raise error


def _delete_read_only(function, path, error):
    os.chmod(path, stat.S_IWRITE)
    function(path)


def plan_skill(client, name, backup):
    source, target = os.path.join(ROOT, "skills", name), os.path.join(client.skills, name)
    saved = os.path.join(backup, client.name, "skills", name)

    def current():
        refuse_links(target, client.tops)
        return read_tree(target) if os.path.isdir(target) else os.path.lexists(target)

    before = current()
    exists = before is not False
    if before == read_tree(source):
        return Item(SAME, f"skill {name}")

    def apply(item):
        if current() != before:
            raise Conflict(f"{target} was changed in the meantime")
        if exists:
            os.makedirs(os.path.dirname(saved), exist_ok=True)
            try:
                os.rename(target, saved)
            except OSError as error:
                if error.winerror != 17:    # 17: the backup is on another drive
                    raise
                (shutil.copytree if os.path.isdir(target) else shutil.copy2)(target, saved)
                item.advice = (f"Your old version is complete in {saved}, but {target} could not be removed "
                               f"entirely. Close the programs that use it, then run the installer again.")
                shutil.rmtree(target, onexc=_delete_read_only) if os.path.isdir(target) else os.remove(target)
            item.advice = (f"Your old version is complete in {saved}. Run the installer again, or delete {target} "
                           f"if it is there and move the old version back to that place.")
        else:
            item.advice = f"The copy may be incomplete. Delete {target} if it is there, then run the installer again."
        shutil.copytree(source, target)

    if exists:
        return Item(REPLACE, f"skill {name}: yours in {target} is different", apply)
    return Item(ADD, f"skill {name} in {client.skills}", apply)


def new_instructions(data, default_worker):
    """The file's bytes with an up-to-date block. Every byte outside the block stays as it is."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\0" in data:
        raise Conflict("it is not UTF-8")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise Conflict("it is not UTF-8") from None
    with open(os.path.join(ROOT, "templates", "MASTER.md"), "rb") as f:
        body = f.read().replace(b"\r\n", b"\n").strip()

    def line(position):
        return data.count(b"\n", 0, position) + 1

    markers = sorted((m.start(), m.group()) for m in re.finditer(re.escape(START) + b"|" + re.escape(END), data))
    if markers and [marker for _, marker in markers] != [START, END]:
        where = ", ".join(f"{'start' if marker == START else 'end'} at line {line(at)}" for at, marker in markers)
        raise Conflict(f"its master-worker-kit markers are missing, repeated or reversed ({where}). "
                       f"Leave one start and one end marker around the block, or delete them with the block")
    first, last = (markers[0][0], markers[1][0] + len(END)) if markers else (len(data), len(data))

    # The title, the Default Worker line or a long line of the template, outside the block.
    known = {text for text in body.split(b"\n") if len(text) > 60}
    offset = 0
    for text in data.split(b"\n"):
        bare = text.strip().removeprefix(b"\xef\xbb\xbf")
        if not first <= offset < last and (bare in known or bare.startswith((body.split(b"\n")[0], b"Default Worker:"))):
            raise Conflict(f"line {line(offset)} looks like Master instructions pasted by hand. "
                           f"Delete that section, then run the installer again")
        offset += len(text) + 1

    kept = DEFAULT_WORKER.search(data[first:last].replace(b"\r\n", b"\n"))
    if default_worker:
        body = re.sub(rb"^(Default Worker: )\S+", rb"\1" + default_worker.encode(), body, count=1, flags=re.M)
    elif kept:
        body = DEFAULT_WORKER.sub(lambda _: kept.group(), body, count=1)
    newline = b"\r\n" if data.count(b"\r\n") * 2 > data.count(b"\n") else b"\n"
    block = b"\n".join((START, body, END)).replace(b"\n", newline)
    if not markers:
        if data.removeprefix(b"\xef\xbb\xbf"):
            block = newline * (1 if data.endswith(b"\n") else 2) + block
        block += newline
    elif data[first:last].replace(b"\r\n", b"\n") == block.replace(b"\r\n", b"\n"):
        return data
    return data[:first] + block + data[last:]


def read_file(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def plan_instructions(client, default_worker, backup):
    path = client.instructions
    refuse_links(path, client.tops)
    old = read_file(path)
    try:
        new = new_instructions(old or b"", default_worker)
    except Conflict as error:
        raise Conflict(f"{path}: {error}") from None
    if new == old:
        return Item(SAME, f"instructions in {path}")

    def apply(item):
        if old is not None:
            saved = os.path.join(backup, client.name, os.path.basename(path))
            os.makedirs(os.path.dirname(saved), exist_ok=True)
            with open(saved, "wb") as f:
                f.write(old)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temporary = f"{path}.{os.getpid()}.tmp"
        try:
            with open(temporary, "xb") as f:
                f.write(new)
                f.flush()
                os.fsync(f.fileno())
            if read_file(path) != old:
                raise Conflict(f"{path} was changed by another program in the meantime")
            os.replace(temporary, path)
        except BaseException:
            if os.path.exists(temporary):
                os.remove(temporary)
            raise

    if old is not None and START in old:
        return Item(REPLACE, f"instructions: the block in {path} is different", apply)
    return Item(ADD, f"instructions in {path}", apply)


def is_ours(entry):
    """True if the entry starts this bridge with this Python."""
    args = entry.get("args")
    actual = [entry.get("command"), *(args if isinstance(args, list) else [])]
    return all(isinstance(part, str) for part in actual) and \
        [os.path.normcase(os.path.normpath(part)) for part in actual] == \
        [os.path.normcase(os.path.normpath(part)) for part in (sys.executable, SERVER)]


def plan_registration(client, exe, run, backup):
    old = client.servers().get(NAME)
    if old is not None and is_ours(old):
        return Item(SAME, f"registration in {client.config}")
    extra = [key for key, value in (old or {}).items() if key not in ("type", "command", "args")
             and value not in (None, "", [], {}) and (key, value) not in (("enabled", True), ("disabled", False))]
    if extra:
        raise Conflict(f"registration: {NAME} in {client.config} is different and has settings of yours "
                       f"({', '.join(sorted(extra))}). Remove it yourself to let the installer add it again")

    def apply(item):
        if client.servers().get(NAME) != old:
            raise Conflict(f"{client.config} was changed by another program in the meantime")
        by_hand = f"run: {command_line([exe, *client.add])}"
        saved = os.path.join(backup, client.name, "registration.json")
        if old is not None:
            os.makedirs(os.path.dirname(saved), exist_ok=True)
            with open(saved, "x", encoding="utf-8") as f:
                json.dump({NAME: old}, f, indent=2, default=str)
            by_hand = f"your old registration is saved in {saved}. To add the new one, {by_hand}"
        item.advice = f"If {NAME} is no longer in {client.config}, {by_hand}"
        try:
            for arguments in ([] if old is None else [[*client.remove, NAME]]) + [client.add]:
                code, _ = run([exe, *arguments])
                if code:
                    raise Conflict(f"\"{os.path.basename(exe)} {' '.join(arguments[:2])}\" ended with exit code {code}")
            if not is_ours(client.servers().get(NAME) or {}):
                raise Conflict(f"{client.config} does not contain the new registration")
        except BaseException:
            if old is not None and client.servers().get(NAME) == old:
                item.advice = "The old registration is still in place. " + NO_CHANGE
            elif NAME not in client.servers():
                item.advice = f"{NAME} is not registered now: {by_hand}"
            raise

    if old is not None:
        return Item(REPLACE, f"registration: {NAME} in {client.config} starts something else", apply)
    return Item(ADD, f"registration in {client.config}", apply)


def warn_old_bridge(client, exe):
    args = client.servers().get("antigravity", {}).get("args")
    for path in args if isinstance(args, list) else []:
        if isinstance(path, str) and os.path.basename(path).lower() == "server.py" \
                and os.path.isfile(os.path.join(os.path.dirname(path), "bridgecore.py")):
            command = command_line([exe, *client.remove, "antigravity"])
            return Item(WARNING, "an older bridge is registered as \"antigravity\". With both, the Master has two sets "
                                 "of rules, and the two bridges do not see each other's directory locks. "
                                 f"To remove it, run: {command}")
    return None


def plan_client(client, exe, default_worker, run, backup):
    """The items of one client. What cannot be handled becomes a CONFLICT line and stops nothing else."""
    plans = [(f"skill {name}", plan_skill, client, name, backup)
             for name in sorted(os.listdir(os.path.join(ROOT, "skills")))]
    plans += [("instructions", plan_instructions, client, default_worker, backup),
              ("registration", plan_registration, client, exe, run, backup),
              ("older bridge", warn_old_bridge, client, exe)]
    items = []
    for what, plan, *args in plans:
        try:
            items.append(plan(*args))
        except (Conflict, OSError) as error:
            items.append(Item(CONFLICT, f"{what}: {error}"))
    return [item for item in items if item]


def plan_python(run):
    probe = [sys.executable, "-B", "-X", "utf8", "-c", PROBE]
    code, version = run(probe)
    if code == 0:
        return Item(SAME, f"mcp in {sys.executable}")
    if code != 4:
        raise Conflict(f"mcp {version} is installed in {sys.executable}, but the bridge cannot use it. The installer "
                       f"does not replace it, because other programs may need it. Create a virtual environment "
                       f"(python -m venv FOLDER) and run install.py with its python.exe")
    pip = [sys.executable, "-m", "pip", "install", "-r", REQUIREMENTS]

    def apply(item):
        item.advice = f"The bridge does not start without mcp. Run: {command_line(pip)}"
        if run(pip, timeout=900)[0] or run(probe)[0]:
            raise Conflict("mcp could not be installed")

    return Item(ASK, f"mcp is missing: run pip to install bridge/requirements.txt in {sys.executable}", apply)


def ask_user(question):
    try:
        return input(question).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def main(argv=None, *, home=None, env=None, find=None, run=run_command, ask=None):
    """home, env, find (client name -> path of its CLI), run and ask are replaced by the tests."""
    parser = argparse.ArgumentParser(description="Installs master-worker-kit for the clients you use as Master.")
    parser.add_argument("--client", action="append", choices=list(workers.WORKERS),
                        help="repeatable; default: every client whose CLI is found")
    parser.add_argument("--default-worker", choices=list(workers.WORKERS),
                        help="Worker to write in the instructions; default: keep the present one")
    parser.add_argument("--dry-run", action="store_true", help="print the plan and change nothing")
    parser.add_argument("--yes", action="store_true", help="answer yes to every question")
    try:
        options = parser.parse_args(argv)
    except SystemExit as error:
        return 1 if error.code else 0       # argparse would use 2, which here means "skipped"
    home = os.path.abspath(home or os.path.expanduser("~"))
    env = os.environ if env is None else env
    find = find or (lambda name: workers.WORKERS[name].resolve())
    if options.yes:
        ask = lambda _: True  # noqa: E731
    elif ask is None and sys.stdin and sys.stdin.isatty():
        ask = ask_user
    store = env.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    backup = os.path.join(store, "master-worker-bridge", "backups", datetime.now().strftime("%Y%m%d-%H%M%S-%f"))

    plan = []
    try:
        plan.append(("python", plan_python(run)))
        for name in dict.fromkeys(options.client or workers.WORKERS):
            try:
                exe = find(name)
            except workers.BridgeError as error:
                if options.client:
                    raise Conflict(str(error)) from None
                print(f"{name}: left out, {error}")
                continue
            client = Client(name, home, env)
            plan += [(name, item) for item in plan_client(client, exe, options.default_worker, run, backup)]
    except (Conflict, OSError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}\nNothing was changed.")
        return 1
    if len(plan) == 1:
        print("ERROR: none of the clients was found.\nNothing was changed.")
        return 1

    print("Plan:")
    for name, item in plan:
        print(f"  {name:<12} {item.state:<9} {item.text}")
    skipped = [f"{name}: {item.text}" for name, item in plan if item.state == CONFLICT]
    todo = [(name, item) for name, item in plan if item.apply]
    if options.dry_run:
        print("Dry run: nothing was changed.")
        return 2 if skipped else 0

    accepted = []
    try:
        for name, item in todo:
            if item.state == ADD or (ask and ask(f"{name}: {item.text}\n  Go on? The old version is backed up. [y/N] "
                                                 if item.state == REPLACE else f"{item.text}\n  Go on? [y/N] ")):
                accepted.append((name, item))
            else:
                skipped.append(f"{name}: {item.text}" + ("" if ask else " (it needs a yes: use --yes)"))
    except KeyboardInterrupt:
        print("\nStopped. Nothing was changed.")
        return 1

    failed = False
    for position, (name, item) in enumerate(accepted):
        try:
            item.apply(item)
            print(f"done     {name}: {item.text}")
        except (Exception, KeyboardInterrupt) as error:
            failed = True
            reason = str(error) if isinstance(error, Conflict) else f"{type(error).__name__}: {error}"
            print(f"FAILED   {name}: {item.text}\n         {reason}\n         {item.advice}")
            if isinstance(error, KeyboardInterrupt):
                skipped += [f"{name}: {item.text}" for name, item in accepted[position + 1:]]
                break
    for text in skipped:
        print(f"skipped  {text}")
    if not todo and not skipped:
        print("Nothing to do.")
    if os.path.isdir(backup):
        print(f"Your old versions are in {backup}")
    print("Now restart the client and ask it to call worker_status.")
    print("Remember: worker_execute runs the Worker without permission prompts. Use it only on projects you trust.")
    return 1 if failed else 2 if skipped else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.exit(main())
