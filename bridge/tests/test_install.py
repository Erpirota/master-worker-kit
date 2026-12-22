"""Tests for install.py. Every home, configuration and backup folder is temporary, and the clients'
CLIs are a function that edits the temporary configuration file: nothing real is read or changed."""
import _winapi
import base64
import contextlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
import install  # noqa: E402

CLIENTS = ("antigravity", "claude", "codex")
SKILLS = sorted(os.listdir(os.path.join(ROOT, "skills")))
START, END = install.START, install.END
OURS = {"command": sys.executable, "args": [install.SERVER]}
OTHER = {"command": "python", "args": ["C:\\elsewhere\\server.py"]}
SECRET = "s3cret-value"


def read(path):
    with open(path, "rb") as f:
        return f.read()


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def snapshot(folder):
    """{path: bytes and modification time} of everything below folder."""
    found = {}
    for base, folders, files in os.walk(folder):
        found.update({os.path.join(base, name): None for name in folders})
        for name in files:
            path = os.path.join(base, name)
            found[path] = (read(path), os.stat(path).st_mtime_ns)
    return found


class InstallTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="install_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, onexc=install._delete_read_only)
        self.home = os.path.join(self.tmp, "home")
        self.local = os.path.join(self.tmp, "local")
        os.makedirs(self.home)
        self.env = {"LOCALAPPDATA": self.local}
        self.found = set(CLIENTS)
        self.calls, self.questions = [], []
        self.cli_fails = lambda arguments: False
        self.probe, self.pip_code = (0, ""), 0

    # ---- the fake world -----------------------------------------------------------------

    def find(self, name):
        if name not in self.found:
            raise install.workers.BridgeError(f"executable for worker '{name}' was not found")
        return os.path.join(self.tmp, "bin", name + ".exe")

    def run_command(self, argv, timeout=None):
        if argv[-1] == install.PROBE:
            return self.probe
        self.calls.append(argv)
        if "pip" in argv:
            if not self.pip_code:
                self.probe = (0, "")
            return self.pip_code, ""
        client, arguments = os.path.basename(argv[0])[:-4], argv[1:]
        if self.cli_fails(arguments):
            return 7, SECRET
        self.assertEqual(arguments[0], "mcp")
        rest = arguments[2:]
        if client == "claude":
            self.assertEqual(rest[:2], ["--scope", "user"])
            rest = rest[2:]
        servers = self.servers(client)
        if arguments[1] == "remove":
            self.assertEqual(rest, ["master-worker"])
            del servers["master-worker"]
        else:
            self.assertEqual(arguments[1], "add")
            if client != "antigravity":
                self.assertEqual(rest.pop(1), "--")
            name, command, *args = rest
            servers[name] = {"command": command, "args": args}
            if client == "claude":
                servers[name].update(type="stdio", env={})
        self.set_servers(client, servers)
        return 0, ""

    def config(self, client):
        return install.Client(client, self.home, self.env).config

    def servers(self, client):
        return install.Client(client, self.home, self.env).servers()

    def set_servers(self, client, servers):
        if client == "codex":
            text = 'model = "mine"\n'
            for name, entry in servers.items():
                tables = {k: v for k, v in entry.items() if isinstance(v, dict)}
                text += f"\n[mcp_servers.{name}]\n" + "".join(
                    f"{k} = {json.dumps(v)}\n" for k, v in entry.items() if k not in tables)
                for table, values in tables.items():
                    text += f"\n[mcp_servers.{name}.{table}]\n" + "".join(
                        f"{k} = {json.dumps(v)}\n" for k, v in values.items())
            tomllib.loads(text)
        else:
            text = json.dumps({"theme": SECRET, "mcpServers": servers}, indent=2)
        write(self.config(client), text.encode())

    # ---- helpers ------------------------------------------------------------------------

    def install(self, *argv, answer=None):
        """Runs the installer. answer: None = nobody to ask, else a bool or question -> bool."""
        def ask(question):
            self.questions.append(question)
            return answer(question) if callable(answer) else answer

        self.calls.clear()
        self.questions.clear()
        output = io.StringIO()
        with contextlib.redirect_stdout(output), mock.patch.object(install.sys, "stdin", None):
            code = install.main(list(argv), home=self.home, env=self.env, find=self.find, run=self.run_command,
                                ask=None if answer is None else ask)
        self.output = output.getvalue()
        self.assertNotIn(SECRET, self.output)
        return code

    def path(self, *parts):
        return os.path.join(self.home, *parts)

    def backups(self, *parts):
        """The matching paths in every backup, oldest first."""
        root = os.path.join(self.local, "master-worker-bridge", "backups")
        stamps = sorted(os.listdir(root)) if os.path.isdir(root) else []
        return [p for p in (os.path.join(root, stamp, *parts) for stamp in stamps) if os.path.exists(p)]

    def assertInstalled(self, *clients):
        for client in clients:
            where = install.Client(client, self.home, self.env)
            for skill in SKILLS:
                self.assertEqual(install.read_tree(os.path.join(where.skills, skill)),
                                 install.read_tree(os.path.join(ROOT, "skills", skill)))
            self.assertIn(START, read(where.instructions))
            entry = self.servers(client)["master-worker"]
            self.assertEqual({k: entry[k] for k in OURS}, OURS)


class WholeInstallTests(InstallTestCase):
    def test_new_homes_are_installed_without_questions_and_a_second_run_changes_nothing(self):
        self.assertEqual(self.install(), 0)
        self.assertInstalled(*CLIENTS)
        self.assertEqual(len(SKILLS), 5)
        for folder in (".claude", ".agents", os.path.join(".gemini", "config")):
            self.assertEqual(sorted(os.listdir(self.path(folder, "skills"))), SKILLS)
        for file in ((".claude", "CLAUDE.md"), (".codex", "AGENTS.md"), (".gemini", "GEMINI.md")):
            self.assertTrue(read(self.path(*file)).startswith(START))
        python = sys.executable
        self.assertEqual({tuple(call[1:]) for call in self.calls}, {
            ("mcp", "add", "--scope", "user", "master-worker", "--", python, install.SERVER),
            ("mcp", "add", "master-worker", "--", python, install.SERVER),
            ("mcp", "add", "master-worker", python, install.SERVER)})
        self.assertTrue(os.path.isabs(python) and os.path.isfile(install.SERVER))
        last = self.output.strip().splitlines()[-2:]
        self.assertRegex(" ".join(last), "restart the client.*worker_status.*worker_execute.*without permission prompts")

        before = snapshot(self.tmp)
        self.assertEqual(self.install(answer=True), 0)
        self.assertIn("Nothing to do.", self.output)
        self.assertEqual((self.calls, self.questions), ([], []))
        self.assertEqual(snapshot(self.tmp), before)

    def test_dry_run_changes_nothing_and_runs_no_pip_and_no_cli(self):
        self.probe = (4, "")
        write(self.path(".claude", "CLAUDE.md"), b"mine\n" + START + b"\nold\n" + END + b"\n")
        write(self.path(".claude", "skills", SKILLS[0], "SKILL.md"), b"mine")
        self.set_servers("codex", {"master-worker": OTHER})
        before = snapshot(self.tmp)
        self.assertEqual(self.install("--dry-run", "--yes", answer=True), 0)
        self.assertEqual((self.calls, self.questions), ([], []))
        self.assertEqual(snapshot(self.tmp), before)
        self.assertEqual(self.output.count("REPLACE"), 3)
        self.assertRegex(self.output, "mcp is missing")

    def test_clients_missing_new_and_already_configured(self):
        self.assertEqual(self.install("--client", "claude"), 0)
        self.assertFalse(os.path.exists(self.path(".codex")) or os.path.exists(self.path(".gemini")))
        before = snapshot(self.path(".claude"))
        self.found = {"claude", "codex"}
        self.assertEqual(self.install(), 0)
        self.assertRegex(self.output, "antigravity: left out")
        self.assertEqual([os.path.basename(call[0]) for call in self.calls], ["codex.exe"])
        self.assertInstalled("claude", "codex")
        self.assertEqual(snapshot(self.path(".claude")), before)
        self.assertFalse(os.path.exists(self.path(".gemini")))

    def test_a_named_client_that_is_missing_is_an_error_and_nothing_is_changed(self):
        self.found = {"claude"}
        before = snapshot(self.tmp)
        self.assertEqual(self.install("--client", "claude", "--client", "codex", "--yes"), 1)
        self.assertIn("codex", self.output)
        self.found = set()
        self.assertEqual(self.install("--yes"), 1)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.install("--client", "gemini"), 1)     # not argparse's 2
        self.assertEqual((snapshot(self.tmp), self.calls), (before, []))

    def test_configuration_folders_of_the_clients_are_respected(self):
        self.env.update(CLAUDE_CONFIG_DIR=os.path.join(self.tmp, "cc"), CODEX_HOME=os.path.join(self.tmp, "cx"))
        self.assertEqual(self.install("--client", "claude", "--client", "codex"), 0)
        self.assertInstalled("claude", "codex")
        for parts in (("cc", "CLAUDE.md"), ("cc", "skills", SKILLS[0]), ("cc", ".claude.json"), ("cx", "AGENTS.md"),
                      ("cx", "config.toml")):
            self.assertTrue(os.path.exists(os.path.join(self.tmp, *parts)), parts)
        self.assertEqual(os.listdir(self.home), [".agents"])

    def test_the_script_itself_with_a_program_that_fails(self):
        """The real entry point and the real run_command, with every path of the environment temporary."""
        env = dict(os.environ, USERPROFILE=self.home, HOME=self.home, LOCALAPPDATA=self.local,
                   PATH=os.path.join(os.environ["SYSTEMROOT"], "System32"),
                   MASTER_WORKER_CLAUDE_PATH=sys.executable)        # "python.exe mcp add ..." fails
        for name in ("HOMEDRIVE", "HOMEPATH", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
            env.pop(name, None)
        command = [sys.executable, "-B", os.path.join(ROOT, "install.py"), "--client", "claude"]
        done = subprocess.run([*command, "--dry-run"], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              cwd=self.tmp, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, ""), done.stdout)
        self.assertEqual((os.listdir(self.home), os.path.exists(self.local)), ([], False))
        done = subprocess.run(command, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, cwd=self.tmp,
                              timeout=60)
        self.assertEqual((done.returncode, done.stderr), (1, ""), done.stdout)
        self.assertRegex(done.stdout, r"FAILED +claude: registration(.|\n)*exit code 2(.|\n)*run: .*mcp add")
        self.assertEqual(sorted(os.listdir(self.path(".claude", "skills"))), SKILLS)


class PythonTests(InstallTestCase):
    def test_missing_mcp_is_installed_only_after_a_yes(self):
        self.probe = (4, "")
        self.assertEqual(self.install("--client", "claude"), 2)
        self.assertEqual([call for call in self.calls if "pip" in call], [])
        self.assertInstalled("claude")                                      # the rest is not blocked
        self.assertEqual(self.install("--client", "claude", answer=False), 2)
        self.assertEqual((len(self.questions), self.calls), (1, []))
        self.assertEqual(self.install("--client", "claude", answer=True), 0)
        self.assertEqual(self.calls, [[sys.executable, "-m", "pip", "install", "-r", install.REQUIREMENTS]])

    def test_failed_pip_is_an_error_with_the_command_to_run(self):
        self.probe, self.pip_code = (4, ""), 1
        self.assertEqual(self.install("--client", "claude", "--yes"), 1)
        self.assertRegex(self.output, r"Run: .*-m pip install -r .*requirements\.txt")

    def test_unusable_mcp_stops_before_any_change(self):
        self.probe = (3, "1.9.0")
        self.assertEqual(self.install("--yes"), 1)
        self.assertRegex(self.output, r"mcp 1\.9\.0 .*virtual environment")
        self.assertEqual((os.listdir(self.home), self.calls), ([], []))

    def test_probe_tells_a_usable_another_and_a_missing_mcp(self):
        def probe(*files):
            folder = tempfile.mkdtemp(dir=self.tmp)
            for name, text in files:
                write(os.path.join(folder, name), text)
            code = f"import sys\nsys.path[:] = [{folder!r}] + [p for p in sys.path if 'site-packages' not in p]\n"
            return install.run_command([sys.executable, "-B", "-c", code + install.PROBE])

        self.assertEqual(probe(), (4, ""))
        old = ("mcp-1.9.0.dist-info/METADATA", b"Metadata-Version: 2.1\nName: mcp\nVersion: 1.9.0\n")
        self.assertEqual(probe(("mcp/__init__.py", b""), old), (3, "1.9.0"))
        self.assertEqual(probe(("mcp/__init__.py", b""), ("mcp/server/__init__.py", b""),
                               ("mcp/server/mcpserver.py", b"MCPServer = 1\n")), (0, ""))


class SkillTests(InstallTestCase):
    def setUp(self):
        super().setUp()
        self.found = {"claude"}
        self.skill = self.path(".claude", "skills", SKILLS[0])

    def test_line_endings_do_not_make_a_skill_different(self):
        self.install()
        for base, _, files in os.walk(self.skill):
            for name in files:
                data = read(os.path.join(base, name))       # LF or CRLF, depending on Git's settings
                write(os.path.join(base, name), data.replace(b"\r\n", b"\n") if b"\r\n" in data
                      else data.replace(b"\n", b"\r\n"))
        before = snapshot(self.tmp)
        self.assertEqual(self.install(answer=True), 0)
        self.assertEqual((self.questions, snapshot(self.tmp)), ([], before))

    def test_a_different_skill_is_replaced_only_after_a_yes(self):
        write(os.path.join(self.skill, "SKILL.md"), b"my own\r\n")
        write(os.path.join(self.skill, "extra", "notes.txt"), b"\x00\xff notes")
        mine = install.read_tree(self.skill)
        original = snapshot(self.skill)
        for answer in (False, None):
            self.assertEqual(self.install(answer=answer), 2)
            self.assertEqual(snapshot(self.skill), original)
            self.assertRegex(self.output, "skipped .*" + SKILLS[0])
            for skill in SKILLS[1:]:                                        # the others are done
                self.assertTrue(os.path.isfile(self.path(".claude", "skills", skill, "SKILL.md")))
            self.assertIn("master-worker", self.servers("claude"))
            self.assertEqual(self.backups(), [])
        self.assertEqual(self.install(answer=True), 0)
        self.assertEqual(len(self.questions), 1)
        self.assertInstalled("claude")
        saved, = self.backups("claude", "skills", SKILLS[0])
        self.assertEqual(install.read_tree(saved), mine)
        self.assertEqual(read(os.path.join(saved, "SKILL.md")), b"my own\r\n")
        self.assertIn(os.path.dirname(os.path.dirname(os.path.dirname(saved))), self.output)

    def test_an_extra_or_a_missing_file_makes_a_skill_different(self):
        self.install()
        write(os.path.join(self.skill, "extra.txt"), b"")
        os.remove(self.path(".claude", "skills", SKILLS[1], "SKILL.md"))
        self.assertEqual(self.install("--yes"), 0)
        self.assertInstalled("claude")
        self.assertEqual(len(self.backups("claude", "skills", SKILLS[0])), 1)
        self.assertEqual(len(self.backups("claude", "skills", SKILLS[1])), 1)

    def junction(self, link, target):
        os.makedirs(target, exist_ok=True)
        os.makedirs(os.path.dirname(link), exist_ok=True)
        subprocess.run([os.path.join(os.environ["SYSTEMROOT"], "System32", "cmd.exe"), "/c", "mklink", "/J", link,
                        target], check=True, capture_output=True)
        self.addCleanup(lambda: os.path.lexists(link) and os.rmdir(link))

    def test_junctions_are_reported_and_left_alone(self):
        elsewhere = os.path.join(self.tmp, "elsewhere")
        write(os.path.join(elsewhere, "keep.txt"), b"keep")
        inside = self.path(".claude", "skills", SKILLS[1], "linked")
        self.junction(self.skill, elsewhere)
        self.junction(inside, elsewhere)
        self.assertEqual(self.install("--yes"), 2)
        self.assertEqual(len(re.findall("CONFLICT .*link or a junction", self.output)), 2)
        self.assertTrue(os.path.isjunction(self.skill) and os.path.isjunction(inside))
        self.assertEqual(os.listdir(elsewhere), ["keep.txt"])
        self.assertTrue(os.path.isfile(self.path(".claude", "skills", SKILLS[2], "SKILL.md")))
        self.assertEqual(self.backups(), [])

    def test_a_linked_folder_above_is_not_followed(self):
        elsewhere = os.path.join(self.tmp, "elsewhere")
        self.junction(self.path(".claude"), elsewhere)
        self.assertEqual(self.install("--yes"), 2)
        self.assertEqual(os.listdir(elsewhere), [])
        self.assertEqual(self.output.count("CONFLICT"), len(SKILLS) + 1)

    def test_disk_error_during_the_copy_leaves_the_backup(self):
        write(os.path.join(self.skill, "SKILL.md"), b"my own")
        real = shutil.copytree

        def full(source, target, *args, **kwargs):
            if target == self.skill:
                write(os.path.join(target, "SKILL.md"), b"half")
                raise OSError(28, "No space left on device")
            return real(source, target, *args, **kwargs)

        with mock.patch.object(install.shutil, "copytree", full):
            self.assertEqual(self.install("--yes"), 1)
        saved, = self.backups("claude", "skills", SKILLS[0])
        self.assertEqual(read(os.path.join(saved, "SKILL.md")), b"my own")
        failure = self.output[self.output.index("FAILED"):]
        self.assertIn("No space left", failure)
        self.assertRegex(failure, f"complete in {re.escape(saved)}.*delete {re.escape(self.skill)}")
        self.assertIn("master-worker", self.servers("claude"))              # the other items are done
        self.assertEqual(self.install("--yes"), 0)
        self.assertInstalled("claude")

    def test_backup_on_another_drive_is_a_copy_and_a_failed_backup_changes_nothing(self):
        write(os.path.join(self.skill, "SKILL.md"), b"my own")
        os.chmod(os.path.join(self.skill, "SKILL.md"), stat.S_IREAD)
        with mock.patch.object(install.os, "rename", side_effect=OSError(0, "different drive", None, 17)):
            with mock.patch.object(install.shutil, "copytree", side_effect=OSError(28, "No space left on device")):
                self.assertEqual(self.install("--yes"), 1)
            self.assertEqual(read(os.path.join(self.skill, "SKILL.md")), b"my own")
            self.assertIn(install.NO_CHANGE, self.output)
            self.assertEqual(self.install("--yes"), 0)
        self.assertInstalled("claude")
        self.assertEqual(read(os.path.join(self.backups("claude", "skills", SKILLS[0])[-1], "SKILL.md")), b"my own")

    def test_a_skill_with_an_open_file_stays_whole(self):
        write(os.path.join(self.skill, "SKILL.md"), b"my own")
        write(os.path.join(self.skill, "zz.txt"), b"open")
        original = snapshot(self.skill)
        with open(os.path.join(self.skill, "zz.txt"), "rb"):
            self.assertEqual(self.install("--yes"), 1)
        self.assertEqual(snapshot(self.skill), original)
        self.assertIn(install.NO_CHANGE, self.output)
        self.assertEqual(self.install("--yes"), 0)
        self.assertInstalled("claude")

    def test_a_skill_changed_while_the_user_answers_is_left_alone(self):
        write(os.path.join(self.path(".claude", "skills", SKILLS[1]), "SKILL.md"), b"asks a question")
        elsewhere = self.path("elsewhere")
        write(os.path.join(elsewhere, "SKILL.md"), b"linked")

        def create(_):
            write(os.path.join(self.skill, "SKILL.md"), b"created now")
            return True

        def edit(question):
            if self.skill in question:
                write(os.path.join(self.skill, "SKILL.md"), b"edited now")
            return True

        def link(question):
            if self.skill in question:
                shutil.rmtree(self.skill)
                _winapi.CreateJunction(elsewhere, self.skill)
            return True

        for answer, content in ((create, b"created now"), (edit, b"edited now"), (link, b"linked")):
            with self.subTest(content):
                self.assertEqual(self.install(answer=answer), 1)
                self.assertEqual(read(os.path.join(self.skill, "SKILL.md")), content)
                failure = self.output[self.output.index("FAILED"):]
                self.assertIn(install.NO_CHANGE, failure)
                self.assertNotIn("Delete", failure)
                self.assertEqual(self.backups("claude", "skills", SKILLS[0]), [])
        self.assertTrue(os.path.isjunction(self.skill))
        os.rmdir(self.skill)

    def test_printed_commands_work_in_powershell(self):
        words = ["plain", "--", "O'Brien", "R&D", "a(1)", "x $b `n", "Mario Rossi", "typographic \u2019 quote", "a;b", "@x", "{y}"]
        show = "import sys, json; print(json.dumps(sys.argv[1:]))"
        script = os.path.join(self.tmp, "folder $x (1) & 'q'", "show.py")
        write(script, show.encode())
        for folder in ("O'Brien", "R&D", "a(1)", "x $b"):
            self.assertTrue(install.command_line([f"C:\\{folder}\\claude.exe"]).startswith("& '"))
        done = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", base64.b64encode(
            install.command_line([sys.executable, script, *words]).encode("utf-16-le")).decode()],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(done.stdout), words, done.stderr)


class InstructionTests(InstallTestCase):
    def setUp(self):
        super().setUp()
        self.found = {"claude"}
        self.file = self.path(".claude", "CLAUDE.md")

    def test_bytes_outside_the_block_never_change(self):
        cases = {"lf": b"# Mine\n\ntext \xe2\x86\x92\n", "crlf": b"# Mine\r\n\r\ntext\r\n",
                 "bom": b"\xef\xbb\xbf# Mine\r\ntext\r\n", "bom only": b"\xef\xbb\xbf", "no final newline": b"# Mine\ntext",
                 "crlf without final newline": b"# Mine\r\ntext", "mixed": b"a\r\nb\r\nc\nd\r\n", "empty": b""}
        for name, mine in cases.items():
            with self.subTest(name):
                write(self.file, mine)
                self.assertEqual(self.install(answer=False), 0)
                data = read(self.file)
                self.assertTrue(data.startswith(mine))
                self.assertEqual(self.questions, [])
                self.assertEqual(read(self.backups("claude", "CLAUDE.md")[-1]), mine)
                added = data[len(mine):]
                self.assertEqual(added.strip()[:len(START)], START)
                self.assertEqual(added.count(b"\n") == added.count(b"\r\n"), b"\r\n" in mine)
                self.assertRegex(data, rb"(\A|\A\xef\xbb\xbf|\n)" + re.escape(START) + rb"\r?\n")

                # Now replace an old block that has the user's bytes on both sides.
                tail = b"\r\nafter, no newline \xc3\xa8" if b"\r\n" in mine else b"\nafter, no newline \xc3\xa8"
                write(self.file, data.replace(b"# Master", b"# Old", 1).rstrip() + tail)
                self.assertEqual(self.install("--yes"), 0)
                self.assertEqual(read(self.file), data.rstrip() + tail)
                before = snapshot(self.home)
                self.assertEqual(self.install("--yes"), 0)
                self.assertEqual(snapshot(self.home), before)

    def test_a_different_block_is_replaced_only_after_a_yes(self):
        old = b"before\n" + START + b"\nDefault Worker: codex\nold text\n" + END + b"\nafter\n"
        write(self.file, old)
        self.assertEqual(self.install(answer=False), 2)
        self.assertEqual((read(self.file), len(self.questions), self.backups()), (old, 1, []))
        self.assertIn("master-worker", self.servers("claude"))
        self.assertEqual(self.install(answer=True), 0)
        data = read(self.file)
        self.assertTrue(data.startswith(b"before\n" + START) and data.endswith(END + b"\nafter\n"))
        self.assertNotIn(b"old text", data)
        saved, = self.backups("claude", "CLAUDE.md")
        self.assertEqual(read(saved), old)

    def test_default_worker_line_is_kept_unless_the_option_is_given(self):
        self.assertEqual(self.install(), 0)
        self.assertIn(b"\nDefault Worker: antigravity ", read(self.file))
        mine = b"Default Worker: codex   <!-- my note -->"
        write(self.file, re.sub(rb"Default Worker:.*", mine, read(self.file)))
        self.assertEqual(self.install(answer=True), 0)
        self.assertEqual(self.questions, [])
        write(self.file, read(self.file).replace(b"## Loop", b"## Old"))
        self.assertEqual(self.install("--yes"), 0)
        self.assertIn(b"\n" + mine + b"\n", read(self.file))
        self.assertIn(b"## Loop", read(self.file))
        self.assertEqual(self.install("--default-worker", "claude", answer=False), 2)
        self.assertEqual(self.install("--default-worker", "claude", answer=True), 0)
        self.assertEqual(read(self.file).count(b"Default Worker:"), 1)
        self.assertIn(b"\nDefault Worker: claude ", read(self.file))

    def test_files_that_are_not_utf8_are_refused(self):
        for mine in ("# Mine\n".encode("utf-16"), "# Mine\n".encode("utf-16-le"), b"perch\xe9\n"):
            with self.subTest(mine):
                write(self.file, mine)
                self.assertEqual(self.install("--yes"), 2)
                self.assertRegex(self.output, "CONFLICT .*not UTF-8")
                self.assertEqual((read(self.file), self.backups()), (mine, []))

    def test_broken_markers_and_a_pasted_template_are_reported_with_their_line(self):
        template = read(os.path.join(ROOT, "templates", "MASTER.md")).replace(b"\r\n", b"\n")
        cases = [(b"a\n" + START + b"\nx\n", "start at line 2"), (b"a\nb\n" + END + b"\n", "end at line 3"),
                 (END + b"\n" + START + b"\n", "end at line 1, start at line 2"),
                 (b"\n".join((START, END, START, END)), "start at line 3, end at line 4"),
                 (b"\n".join((START, START, END)), "start at line 2"), (b"mine\n\n" + template, "line 3 "),
                 (template.replace(b"\n", b"\r\n"), "line 1 "),
                 (template.replace(b"# Master \xe2\x86\x92 Worker\n", b"# Mine\n").replace(b"Default Worker:", b"W:"), "line 5 "),
                 (b"\n".join((START, END, b"", b"Default Worker: codex")), "line 4 ")]
        for mine, where in cases:
            with self.subTest(where):
                write(self.file, mine)
                self.assertEqual(self.install("--yes"), 2)
                self.assertRegex(self.output, "CONFLICT .*" + where)
                self.assertEqual((read(self.file), self.backups()), (mine, []))
        self.assertIn("master-worker", self.servers("claude"))

    def test_a_failed_write_leaves_the_file_and_the_backup(self):
        write(self.file, b"mine\n")
        with mock.patch.object(install.os, "replace", side_effect=PermissionError(13, "in use")):
            self.assertEqual(self.install(), 1)
        self.assertRegex(self.output, r"FAILED .*instructions(.|\n)*in use(.|\n)*" + re.escape(install.NO_CHANGE))
        self.assertEqual(read(self.file), b"mine\n")
        self.assertEqual(read(self.backups("claude", "CLAUDE.md")[0]), b"mine\n")
        self.assertEqual(sorted(os.listdir(self.path(".claude"))), ["CLAUDE.md", "skills"])

    def test_a_file_changed_while_the_user_answers_is_not_overwritten(self):
        write(self.file, START + b"\nold\n" + END + b"\n")

        def edit(_):
            write(self.file, b"new notes\n")
            return True

        self.assertEqual(self.install(answer=edit), 1)
        self.assertEqual(read(self.file), b"new notes\n")


class RegistrationTests(InstallTestCase):
    def test_a_different_registration_is_replaced_only_after_a_yes(self):
        for client in CLIENTS:
            with self.subTest(client):
                other = {"command": "npx", "args": ["other"]}
                self.set_servers(client, {"master-worker": OTHER, "other": other})
                before = read(self.config(client))
                self.assertEqual(self.install("--client", client, answer=False), 2)
                self.assertEqual((read(self.config(client)), self.calls), (before, []))
                self.assertTrue(os.path.isdir(install.Client(client, self.home, self.env).skills))
                self.assertEqual(self.install("--client", client, answer=True), 0)
                self.assertEqual([call[2] for call in self.calls], ["remove", "add"])
                self.assertEqual(len(self.questions), 1)
                self.assertInstalled(client)
                self.assertEqual(self.servers(client)["other"], other)
                saved, = self.backups(client, "registration.json")
                self.assertEqual(json.loads(read(saved)), {"master-worker": OTHER})     # that entry only

    def test_an_entry_with_settings_is_reported_by_name_only(self):
        extra = {"claude": {"env": {"TOKEN": SECRET}}, "antigravity": {"env": {"TOKEN": SECRET}, "disabled": True},
                 "codex": {"tools": {"worker_execute": SECRET}, "enabled": False}}
        for client in CLIENTS:
            with self.subTest(client):
                self.set_servers(client, {"master-worker": {**OTHER, **extra[client]}})
                before = read(self.config(client))
                self.assertEqual(self.install("--client", client, "--yes"), 2)
                self.assertRegex(self.output, r"CONFLICT .*\(" + ", ".join(sorted(extra[client])) + r"\)")
                self.assertEqual((read(self.config(client)), self.calls, self.backups()), (before, [], []))
                self.assertNotIn(OTHER["args"][0], self.output)
                # The same command and path with settings of the user's: nothing to do.
                self.set_servers(client, {"master-worker": {**OURS, **extra[client]}})
                self.assertEqual(self.install("--client", client, "--yes"), 0)
                self.assertEqual(self.calls, [])

    def test_an_unreadable_configuration_is_reported_and_left_alone(self):
        for client in CLIENTS:
            for data in (b"{ broken " + SECRET.encode(), b"\xff\xfe\x00", b'{"mcpServers": {"master-worker": 5}}'):
                with self.subTest(client=client, data=data):
                    write(self.config(client), data)
                    self.assertEqual(self.install("--client", client, "--yes"), 2)
                    self.assertRegex(self.output, "CONFLICT .*not in the expected format")
                    self.assertEqual((read(self.config(client)), self.calls), (data, []))

    def test_failure_after_the_removal_says_how_to_finish(self):
        for client in CLIENTS:
            with self.subTest(client):
                self.set_servers(client, {"master-worker": OTHER})
                self.cli_fails = lambda arguments: arguments[1] == "add"
                self.assertEqual(self.install("--client", client, "--yes"), 1)
                self.assertNotIn("master-worker", self.servers(client))
                saved, = self.backups(client, "registration.json")
                self.assertEqual(json.loads(read(saved)), {"master-worker": OTHER})
                command = install.command_line(self.calls[-1])
                failure = self.output[self.output.index("FAILED"):]
                self.assertIn("exit code 7", failure)
                self.assertIn(f"not registered now: your old registration is saved in {saved}. "
                              f"To add the new one, run: {command}\n", failure)
                self.cli_fails = lambda arguments: False
                self.assertEqual(self.install("--client", client), 0)       # the next run completes it
                self.assertInstalled(client)

    def test_failed_removal_leaves_the_old_registration(self):
        self.set_servers("codex", {"master-worker": OTHER})
        self.cli_fails = lambda arguments: arguments[1] == "remove"
        self.assertEqual(self.install("--client", "codex", "--yes"), 1)
        self.assertEqual(self.servers("codex")["master-worker"], OTHER)
        self.assertIn("The old registration is still in place.", self.output)

    def test_a_cli_that_reports_success_without_registering_is_a_failure(self):
        real = self.run_command
        self.run_command = lambda argv, timeout=None: real(argv) if argv[-1] == install.PROBE else (0, "")
        self.assertEqual(self.install("--client", "claude"), 1)
        self.assertRegex(self.output, "does not contain the new registration")

    def test_an_older_bridge_is_only_a_warning(self):
        old = os.path.join(self.tmp, "old", "server.py")
        write(old, b"")
        write(os.path.join(self.tmp, "old", "bridgecore.py"), b"")
        entry = {"command": "python", "args": [old], "env": {"TOKEN": SECRET}}
        for client in CLIENTS:
            with self.subTest(client):
                self.set_servers(client, {"antigravity": entry})
                self.assertEqual(self.install("--client", client, "--yes"), 0)
                scope = "--scope user " if client == "claude" else ""
                self.assertRegex(self.output, f"warning .*two sets of rules.*directory locks.*mcp remove {scope}antigravity")
                self.assertEqual(self.servers(client)["antigravity"], entry)
                self.assertEqual([call[2] for call in self.calls], ["add"])
                self.assertEqual(self.install("--client", client, "--yes"), 0)
                self.assertIn("Nothing to do.", self.output)
        os.remove(os.path.join(self.tmp, "old", "bridgecore.py"))            # some other server of that name
        self.install()
        self.assertNotIn("warning", self.output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
