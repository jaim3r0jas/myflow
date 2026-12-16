"""A hub survives an upgrade: everything it keeps points through one link (flowlib.CURRENT) to the install in use.
`myflow install` (re)points the link and moves a hub set up from another install over to it; a link whose folder
an upgrade removed is healed by the next myflow command; `myflow --version` says which myflow runs.

Run from the repo root: python3 -m unittest discover -s tests
"""
import contextlib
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

MYFLOW = flowlib.FLOW / "bin" / "myflow"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.link = self.tmp / "share" / "myflow" / "current"
        patcher = mock.patch.object(flowlib, "CURRENT", self.link)
        patcher.start()
        self.addCleanup(patcher.stop)


class Relink(Base):
    def test_points_the_link_at_this_install(self):
        self.assertEqual(flowlib.relink(), flowlib.FLOW)
        self.assertEqual(os.readlink(self.link), str(flowlib.FLOW))
        self.assertIsNone(flowlib.relink())                 # already there: nothing changes
        self.assertEqual(flowlib.current_target(), (str(flowlib.FLOW), True))

    def test_without_force_a_link_to_another_install_that_exists_stays(self):
        other = self.tmp / "other-install"
        other.mkdir()
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to(other)
        self.assertIsNone(flowlib.relink(force=False))
        self.assertEqual(os.readlink(self.link), str(other))
        self.assertEqual(flowlib.relink(), flowlib.FLOW)    # install (force) takes it

    def test_without_force_a_link_to_a_folder_that_is_gone_is_healed(self):
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to(self.tmp / "removed-by-the-upgrade")
        self.assertEqual(flowlib.current_target(), (str(self.tmp / "removed-by-the-upgrade"), False))
        self.assertEqual(flowlib.relink(force=False), flowlib.FLOW)
        self.assertTrue(self.link.exists())

    def test_homebrew_links_through_opt_not_the_versioned_cellar(self):
        prefix = self.tmp / "brew"
        flow = prefix / "Cellar" / "myflow" / "0.1.0" / "libexec" / "myflow"
        flow.mkdir(parents=True)
        (prefix / "opt").mkdir()
        (prefix / "opt" / "myflow").symlink_to(prefix / "Cellar" / "myflow" / "0.1.0")
        self.assertEqual(flowlib.stable_flow(flow), prefix / "opt" / "myflow" / "libexec" / "myflow")
        self.assertEqual(flowlib.stable_flow(self.tmp), self.tmp)     # anything else: as it is

    def test_bin_myflow_heals_a_dangling_link(self):
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to(self.tmp / "gone")
        env = {**os.environ, "XDG_DATA_HOME": str(self.tmp / "share")}
        run = subprocess.run(["bash", str(MYFLOW), "version"], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(os.readlink(self.link), str(flowlib.FLOW))

    def test_bin_myflow_leaves_a_good_link_alone(self):
        other = self.tmp / "other-install"
        other.mkdir()
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to(other)
        env = {**os.environ, "XDG_DATA_HOME": str(self.tmp / "share")}
        subprocess.run(["bash", str(MYFLOW), "version"], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(os.readlink(self.link), str(other))


class Version(unittest.TestCase):
    def test_version(self):
        self.assertRegex(flowlib.__version__, r"^\d+\.\d+\.\d+$")
        for arg in ("--version", "-V", "version"):
            run = subprocess.run(["bash", str(MYFLOW), arg], capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertTrue(run.stdout.startswith(f"myflow {flowlib.__version__}"), run.stdout)

    def test_the_package_reads_the_same_version(self):
        text = (flowlib.FLOW / "pyproject.toml").read_text()
        self.assertIn('[tool.hatch.version]\npath = "lib/flowlib.py"', text)


class InstallFromAnotherInstall(Base):
    """A hub set up from an install at /gone/theflow, which an upgrade removed."""

    def setUp(self):
        super().setUp()
        self.home = self.tmp / "claude-home"
        self.root = self.tmp / "hub"
        self.root.mkdir()
        self.settings = self.home / "settings.json"
        gone = "/gone/theflow"
        (self.home / "skills").mkdir(parents=True)
        for name in admin.SKILLS:
            (self.home / "skills" / name).symlink_to(f"{gone}/skills/{name}")
        self.settings.write_text(json.dumps({
            "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                {"type": "command", "command": f'"{gone}/bin/theflow" hook protect-bases'}]}],
                "SessionStart": [{"matcher": "startup|clear", "hooks": [
                    {"type": "command", "command": f'"{gone}/bin/theflow" hook session-start'}]}]},
            "statusLine": {"type": "command", "command": f'bash "{gone}/lib/statusline.sh"', "refreshInterval": 2}}))
        self.claude_md = self.root / "CLAUDE.md"
        self.claude_md.write_text(f"# my hub\n\n@{gone}/HUB.md\n\n@docs/notes.md\n")

    def install(self):
        out = io.StringIO()
        with mock.patch("admin.shutil.which", return_value="/usr/local/bin/myflow"), contextlib.redirect_stdout(out):
            admin.install([], SimpleNamespace(claude_home=self.home, root=self.root))
        return out.getvalue()

    def test_everything_moves_to_the_link(self):
        out = self.install()
        self.assertEqual(os.readlink(self.link), str(flowlib.FLOW))
        for name in admin.SKILLS:
            self.assertEqual(os.readlink(self.home / "skills" / name), str(admin.CURRENT / "skills" / name))
        settings = json.loads(self.settings.read_text())
        commands = lambda event: [h["command"] for m in settings["hooks"][event] for h in m["hooks"]]
        self.assertEqual(commands("PreToolUse"), [admin.PROTECT])
        self.assertEqual(commands("SessionStart"), [admin.SESSION_START])
        self.assertEqual(settings["statusLine"], {**admin.STATUSLINE, "refreshInterval": 2})
        self.assertEqual(self.claude_md.read_text(), f"# my hub\n\n{admin.hub_import()}\n\n@docs/notes.md\n")
        self.assertIn("imports", out)

    def test_a_second_install_changes_nothing(self):
        self.install()
        before = (self.settings.read_bytes(), self.claude_md.read_bytes())
        out = self.install()
        self.assertEqual((self.settings.read_bytes(), self.claude_md.read_bytes()), before)
        self.assertEqual(out, "")


class InstallKeepsTheMachinesMyflow(Base):
    """CURRENT is one link per machine: an install from another clone or worktree must not take every hub along."""

    def setUp(self):
        super().setUp()
        self.other = self.tmp / "the-users-myflow"
        self.other.mkdir()
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to(self.other)

    def install(self, *args):
        out = io.StringIO()
        with mock.patch("admin.shutil.which", return_value="/usr/local/bin/myflow"), contextlib.redirect_stdout(out):
            admin.install(list(args), SimpleNamespace(claude_home=self.tmp / "claude-home", root=self.tmp / "hub"))
        return out.getvalue()

    def test_install_leaves_the_link_on_another_install_and_says_so(self):
        out = self.install()
        self.assertEqual(os.readlink(self.link), str(self.other))
        self.assertIn("myflow install --relink", out)

    def test_relink_switches_it(self):
        self.install("--relink")
        self.assertEqual(os.readlink(self.link), str(flowlib.FLOW))


class InstallBinMyflow(Base):
    """install puts ~/.local/bin/myflow on PATH: it heals a dangling link there, and leaves the user's own alone."""

    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        self.exe = self.home / ".local" / "bin" / "myflow"
        self.exe.parent.mkdir(parents=True)
        self.target = str(admin.CURRENT / "bin" / "myflow")

    def install(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}), \
                mock.patch("admin.shutil.which", return_value=None), contextlib.redirect_stdout(out):
            admin.install([], SimpleNamespace(claude_home=self.tmp / "claude-home", root=self.tmp / "hub"))
        return out.getvalue()

    def test_nothing_there_links_it(self):
        self.exe.parent.rmdir()
        out = self.install()
        self.assertEqual(os.readlink(self.exe), self.target)
        self.assertIn(f"+ {self.exe}", out)

    def test_a_dangling_link_is_replaced_and_said(self):
        gone = self.tmp / "moved-clone" / "bin" / "myflow"
        self.exe.symlink_to(gone)
        out = self.install()
        self.assertEqual(os.readlink(self.exe), self.target)
        self.assertIn(f"~ {self.exe} pointed to {gone}, which is gone; now {self.target}", out)
        self.assertNotIn(str(gone), self.install())                    # a second install changes nothing

    def test_a_file_of_the_users_stays(self):
        self.exe.write_text("#!/bin/sh\necho mine\n")
        out = self.install()
        self.assertFalse(self.exe.is_symlink())
        self.assertEqual(self.exe.read_text(), "#!/bin/sh\necho mine\n")
        self.assertNotIn(str(self.exe), out)

    def test_a_working_link_of_the_users_stays(self):
        mine = self.tmp / "my-myflow"
        mine.write_text("#!/bin/sh\n")
        self.exe.symlink_to(mine)
        out = self.install()
        self.assertEqual(os.readlink(self.exe), str(mine))
        self.assertNotIn(str(self.exe), out)


class Launcher(Base):
    """Hooks start from the launcher next to CURRENT: it heals a dangling link, and the guard fails closed."""

    def setUp(self):
        super().setUp()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(admin.write_launcher(), "+")
            self.assertEqual(admin.write_launcher(), "")
        self.launch = self.link.parent / "launch"
        self.link.symlink_to(self.tmp / "removed-by-the-upgrade")
        self.path = [str(Path(sys.executable).parent), "/usr/bin", "/bin"]

    def run_launch(self, *args, path=()):
        env = {**os.environ, "XDG_DATA_HOME": str(self.tmp / "share"), "PATH": os.pathsep.join([*path, *self.path])}
        return subprocess.run(["bash", str(self.launch), *args], capture_output=True, text=True, timeout=30, env=env,
                              input="{}")

    def test_myflow_on_path_heals_the_link_and_the_hook_runs(self):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "myflow").symlink_to(MYFLOW)
        run = self.run_launch("version", path=[str(bin_dir)])
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(run.stdout.startswith("myflow "))
        self.assertEqual(os.readlink(self.link), str(flowlib.FLOW))

    def test_the_base_guard_blocks_when_myflow_cannot_start(self):
        run = self.run_launch("hook", "protect-bases")
        self.assertEqual(run.returncode, 2)
        self.assertIn("myflow install", run.stderr)

    def test_anything_else_fails_without_blocking(self):
        self.assertEqual(self.run_launch("hook", "session-start").returncode, 1)


class StalePaths(unittest.TestCase):
    """What doctor flags: hub files pointing anywhere but the link."""

    def test_stale_imports(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "ours").mkdir()
        (tmp / "ours" / "HUB.md").write_text("# myflow hub rules\n")
        (tmp / "theirs").mkdir()
        (tmp / "theirs" / "HUB.md").write_text("# a HUB.md of someone else\n")
        text = "\n".join([admin.hub_import(), f"@{tmp}/ours/HUB.md", f"@{tmp}/theirs/HUB.md",
                          "@/gone/theflow/HUB.md", "@/gone/elsewhere/HUB.md", "see @/gone/myflow/HUB.md inline"])
        self.assertEqual(admin.stale_imports(text), [f"@{tmp}/ours/HUB.md", "@/gone/theflow/HUB.md"])

    def test_stale_hooks(self):
        settings = {"hooks": {"PreToolUse": [{"hooks": [{"command": admin.PROTECT},
                                                        {"command": '"/x/bin/theflow" hook protect-bases'},
                                                        {"command": "echo mine"}]}]}}
        self.assertEqual(admin.stale_hooks(settings, "PreToolUse", admin.PROTECT, admin.is_our_protect),
                         ['"/x/bin/theflow" hook protect-bases'])

    def test_tilde(self):
        self.assertEqual(admin.tilde(Path.home() / "a" / "b"), "~/a/b")
        self.assertEqual(admin.tilde("/elsewhere/x"), "/elsewhere/x")


if __name__ == "__main__":
    unittest.main()
