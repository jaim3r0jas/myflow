"""theflow is now myflow: a hub set up by theflow keeps working and `myflow install` moves it over. The old hooks
in settings.json are replaced (never doubled), Herdr.app terminals labelled theflow.* are still read, and
bin/theflow runs myflow.

Run from the repo root: python3 -m unittest discover -s tests
"""
import contextlib
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import admin      # noqa: E402
import flowlib    # noqa: E402
import hcapp      # noqa: E402

OLD_PROTECT = '"/opt/theflow/bin/theflow" hook protect-bases'
OLD_SESSION_START = '"/opt/theflow/bin/theflow" hook session-start'


def group(matcher, *commands):
    return {"matcher": matcher, "hooks": [{"type": "command", "command": c} for c in commands]}


class InstallOverTheflow(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "claude-home"
        self.settings = self.home / "settings.json"
        self.root = self.tmp / "hub"

    def install(self):
        out = io.StringIO()
        with mock.patch("admin.shutil.which", return_value="/usr/local/bin/myflow"), contextlib.redirect_stdout(out), \
                mock.patch.object(flowlib, "CURRENT", self.tmp / "share" / "myflow" / "current"):
            admin.install([], SimpleNamespace(claude_home=self.home, root=self.root))
        return out.getvalue()

    def test_old_hooks_are_replaced_and_the_users_own_kept(self):
        own = "echo mine"
        self.home.mkdir(parents=True)
        self.settings.write_text(json.dumps({"hooks": {
            "PreToolUse": [group("Bash|Edit|Write|MultiEdit|NotebookEdit", OLD_PROTECT), group("Bash", own)],
            "SessionStart": [group("startup|clear", OLD_SESSION_START, own)]}}))
        out = self.install()
        hooks = json.loads(self.settings.read_text())["hooks"]
        commands = lambda event: [h["command"] for m in hooks[event] for h in m["hooks"]]
        self.assertEqual(sorted(commands("PreToolUse")), sorted([own, admin.PROTECT]))
        self.assertEqual(sorted(commands("SessionStart")), sorted([own, admin.SESSION_START]))
        self.assertIn("~ PreToolUse base guard", out)
        self.assertIn("~ SessionStart hook", out)

    def test_a_second_install_changes_nothing(self):
        self.home.mkdir(parents=True)
        self.settings.write_text(json.dumps({"hooks": {"PreToolUse": [group("Bash", OLD_PROTECT)]}}))
        self.install()
        before = self.settings.read_bytes()
        out = self.install()
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertNotIn("base guard", out)

    def test_ours_is_recognized_under_either_name_and_nothing_else(self):
        for command in (OLD_PROTECT, admin.PROTECT, '"/x/bin/myflow" hook protect-bases',
                        'bash "/x/myflow/launch" hook protect-bases'):
            self.assertTrue(admin.is_our_protect(command), command)
        for command in ("theflow hook protect-bases", '"/x/bin/myflow" hook session-start', "echo protect-bases",
                        '"/x/bin/notflow" hook protect-bases', ""):
            self.assertFalse(admin.is_our_protect(command), command)
        self.assertTrue(admin.is_our_session_start(OLD_SESSION_START))


class OldLabels(unittest.TestCase):
    def test_myflow_labels_win_and_theflow_labels_are_still_read(self):
        self.assertEqual(hcapp.label({"theflow.agent": "a"}, "agent"), "a")
        self.assertEqual(hcapp.label({"theflow.agent": "a", "myflow.agent": "b"}, "agent"), "b")
        self.assertIsNone(hcapp.label({}, "agent"))

    def test_clear_carries_a_theflow_agent_name_over(self):
        hook = importlib.import_module("session-start")
        calls = []

        def rpc(method, params, timeout=60):
            calls.append((method, params))
            old = {"theflow.agent": "a", "theflow.agent_for": "s1", "theflow.session": "s1"}
            return ({"labels": old}, None) if method == "terminal.get" else ({}, None)
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t5"}):
            os.environ.pop("HERDR_PANE_ID", None)
            hook.label_terminal("s2", "clear", rpc=rpc)
        self.assertEqual([p["labels"] for m, p in calls if m == "terminal.label"],
                         [{"myflow.session": "s2", "myflow.agent_for": "s2"}])


class Shim(unittest.TestCase):
    """A clone's bin/theflow, as theflow's install left it: ~/.local/bin/theflow links to it."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        self.bin = self.home / ".local" / "bin"
        self.bin.mkdir(parents=True)
        (self.bin / "theflow").symlink_to(flowlib.FLOW / "bin" / "theflow")
        # no myflow on PATH: only the system's tools and this Python
        path = os.pathsep.join([str(self.bin), str(Path(sys.executable).parent), "/usr/bin", "/bin"])
        self.env = {**os.environ, "HOME": str(self.home), "PATH": path, "XDG_DATA_HOME": str(self.home / "share")}

    def run_theflow(self, *args):
        run = subprocess.run([str(self.bin / "theflow"), *args], capture_output=True, text=True, timeout=30,
                             env=self.env)
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def test_bin_theflow_runs_myflow(self):
        self.assertIn("myflow <command>", self.run_theflow("help"))

    def test_it_puts_myflow_on_path_for_the_skills(self):
        self.run_theflow("version")
        self.assertEqual(os.readlink(self.bin / "myflow"), str(flowlib.FLOW.resolve() / "bin" / "myflow"))
        run = subprocess.run(["myflow", "--version"], capture_output=True, text=True, timeout=30, env=self.env)
        self.assertTrue(run.stdout.startswith("myflow "), run.stderr)

    def test_a_myflow_of_its_own_is_left_alone(self):
        (self.bin / "myflow").write_text("#!/bin/sh\necho mine\n")
        (self.bin / "myflow").chmod(0o755)
        self.run_theflow("version")
        self.assertFalse((self.bin / "myflow").is_symlink())


if __name__ == "__main__":
    unittest.main()
