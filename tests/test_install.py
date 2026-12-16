"""myflow install sets the status line in the hub's Claude home, never over one of its own, and moves the
SessionStart hook there from the hub; the script renders.

Run from the repo root: python3 -m unittest discover -s tests
"""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import admin      # noqa: E402
import flowlib    # noqa: E402

SCRIPT = flowlib.FLOW / "lib" / "statusline.sh"


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "claude-home"
        self.settings = self.home / "settings.json"
        self.root = self.tmp / "hub"
        self.hub_settings = self.root / ".claude" / "settings.json"

    def install(self):
        """Run install against the temp Claude home (myflow already on PATH), returning what it printed."""
        out = io.StringIO()
        with mock.patch("admin.shutil.which", return_value="/usr/local/bin/myflow"), contextlib.redirect_stdout(out), \
                mock.patch.object(flowlib, "CURRENT", self.tmp / "share" / "myflow" / "current"):
            admin.install([], SimpleNamespace(claude_home=self.home, root=self.root))
        return out.getvalue()

    def test_sets_the_status_line_and_the_guard(self):
        out = self.install()
        settings = json.loads(self.settings.read_text())
        self.assertEqual(settings["statusLine"], admin.STATUSLINE)
        self.assertEqual(settings["statusLine"]["refreshInterval"], 1)
        self.assertIn(str(flowlib.CURRENT / "lib" / "statusline.sh"), settings["statusLine"]["command"])
        self.assertTrue(admin.has_hook(settings, "PreToolUse", admin.PROTECT))
        self.assertTrue(admin.has_hook(settings, "SessionStart", admin.SESSION_START))
        self.assertFalse(self.hub_settings.exists())
        self.assertIn("+ status line", out)

    def test_moves_the_session_start_hook_out_of_the_hub(self):
        moved = '"/old/myflow/bin/myflow" hook session-start'
        own = {"type": "command", "command": "echo hi"}
        self.hub_settings.parent.mkdir(parents=True)
        ours = {"matcher": "startup|clear", "hooks": [{"type": "command", "command": admin.SESSION_START}]}
        self.hub_settings.write_text(json.dumps({"hooks": {
            "SessionStart": [ours, {"matcher": "startup", "hooks": [{"type": "command", "command": moved}, own]}],
            "Stop": [{"hooks": [own]}]}, "theme": "dark"}))
        out = self.install()
        settings = json.loads(self.settings.read_text())
        self.assertEqual(settings["hooks"]["SessionStart"], [ours])
        self.assertEqual(json.loads(self.hub_settings.read_text()), {"hooks": {
            "SessionStart": [{"matcher": "startup", "hooks": [own]}], "Stop": [{"hooks": [own]}]}, "theme": "dark"})
        self.assertIn("+ SessionStart hook", out)
        self.assertIn("- SessionStart hook", out)

    def test_a_hub_with_only_the_hook_is_left_empty(self):
        self.hub_settings.parent.mkdir(parents=True)
        self.hub_settings.write_text(json.dumps({"hooks": {"SessionStart": [
            {"matcher": "startup|clear", "hooks": [{"type": "command", "command": admin.SESSION_START}]}]}}))
        self.install()
        self.assertEqual(json.loads(self.hub_settings.read_text()), {})

    def test_a_hub_group_without_hooks_is_left_alone(self):
        settings = {"hooks": {"SessionStart": [{"matcher": "startup"}]}}
        self.assertFalse(admin.remove_hooks(settings, "SessionStart", admin.is_our_session_start))
        self.assertEqual(settings, {"hooks": {"SessionStart": [{"matcher": "startup"}]}})

    def test_rerun_changes_nothing(self):
        self.install()
        before, mtime = self.settings.read_bytes(), self.settings.stat().st_mtime_ns
        out = self.install()
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(self.settings.stat().st_mtime_ns, mtime)
        self.assertNotIn("status line", out)
        self.assertNotIn("SessionStart", out)

    def test_keeps_a_status_line_of_its_own(self):
        own = {"type": "command", "command": "bash ~/my-line.sh"}
        self.home.mkdir(parents=True)
        self.settings.write_text(json.dumps({"statusLine": own, "theme": "dark"}))
        out = self.install()
        settings = json.loads(self.settings.read_text())
        self.assertEqual(settings["statusLine"], own)
        self.assertEqual(settings["theme"], "dark")
        self.assertIn("statusLine of its own: left alone", out)

    def write(self, status_line):
        self.home.mkdir(parents=True)
        self.settings.write_text(json.dumps({"statusLine": status_line}))

    def test_repoints_myflows_line_from_a_moved_checkout_keeping_what_was_tuned(self):
        self.write({"type": "command", "command": 'bash "/old/myflow/lib/statusline.sh"', "refreshInterval": 5})
        out = self.install()
        line = json.loads(self.settings.read_text())["statusLine"]
        self.assertEqual(line, {**admin.STATUSLINE, "refreshInterval": 5})
        self.assertIn("~ status line", out)

    def test_survives_a_status_line_that_is_not_an_object(self):
        self.write("bash ~/my-line.sh")
        out = self.install()
        self.assertEqual(json.loads(self.settings.read_text())["statusLine"], "bash ~/my-line.sh")
        self.assertIn("left alone", out)


class ScriptBase(unittest.TestCase):
    """A hub with notes and an item worktree on feat/retry-sync; render runs the script on Claude's JSON."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.hub = self.tmp / "hub"
        (self.hub / "items" / "api" / "done").mkdir(parents=True)
        (self.hub / "flow.json").write_text(json.dumps({"name": "test-hub", "wip_limit": 4}))
        notes = {"retry-sync": "status: active", "rv-12": "kind: review\nstatus: active",
                 "triage": "kind: talk\nstatus: active", "old": "status: wrapping"}
        for name, extra in notes.items():
            (self.hub / "items" / "api" / f"{name}.md").write_text(f"---\nitem: {name}\n{extra}\n---\nwhat it is\n")
        (self.hub / "items" / "api" / "done" / "gone.md").write_text("---\nitem: gone\nstatus: done\n---\n")
        (self.hub / "items" / "api" / "claude-md-backlog.md").write_text("# lessons\nitem: not a note\n")
        self.tree = self.hub / "work" / "api" / "retry-sync"
        self.tree.mkdir(parents=True)
        # no auto maintenance: git would run it detached after the commit, racing the cleanup's rmtree
        git = lambda *a: subprocess.run(["git", "-C", str(self.tree), "-c", "maintenance.auto=false", "-c", "gc.auto=0",
                                         *a], check=True, capture_output=True)
        git("init", "-q", "-b", "feat/retry-sync")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "start")

    def render(self, data, raw=False, **env):
        env = {**os.environ, "COLUMNS": "200", "FLOW_HUB": "", "XDG_CACHE_HOME": str(self.tmp / "cache"), **env}
        run = subprocess.run(["bash", str(SCRIPT)], input=json.dumps(data), capture_output=True, text=True, timeout=10,
                             env=env)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stderr, "")
        out = run.stdout if raw else re.sub(r"\x1b\]8;;[^\x07]*\x07", "", run.stdout)
        return re.sub(r"\x1b\[[0-9;]*m", "", out).rstrip("\n")


@unittest.skipUnless(shutil.which("jq") and shutil.which("git"), "needs jq and git")
class ScriptTest(ScriptBase):

    def test_renders_every_part(self):
        now = int(time.time())
        line = self.render({
            "workspace": {"current_dir": str(self.tree)},
            "model": {"display_name": "Opus 5.5 (1M context)"},
            "context_window": {"used_percentage": 42.4},
            "rate_limits": {"five_hour": {"used_percentage": 37, "resets_at": now + 7800},
                            "seven_day": {"used_percentage": 81.2, "resets_at": now + 300000}}})
        self.assertIn("/w/api/retry-sync", line)
        self.assertIn("feat/retry-sync", line)
        self.assertNotIn("±", line)
        self.assertIn("Opus 5.5 (1M)", line)
        self.assertIn("ctx 42%", line)
        self.assertIn("3 work, 1 talk of 4", line)
        self.assertRegex(line, r"5h 37% 2h\d\dm→\d\d:\d\d")
        self.assertRegex(line, r"7d 81% 3d\d+h→\w+ \d\d:\d\d")
        self.assertRegex(line, r"│ \d\d:\d\d$")
        self.assertEqual(len(line), 200 - 4)

    def test_dirty_tree_and_hub_from_the_environment(self):
        (self.tree / "new.txt").write_text("x")
        outside = self.tmp / "elsewhere"
        outside.mkdir()
        self.assertIn("±", self.render({"workspace": {"current_dir": str(self.tree)}}))
        self.assertIn("3 work, 1 talk of 4", self.render({"workspace": {"current_dir": str(outside)}},
                                                         FLOW_HUB=str(self.hub)))

    def test_outside_a_hub_and_with_no_data(self):
        line = self.render({})
        self.assertNotIn("work,", line)
        self.assertRegex(line, r"\d\d:\d\d$")

    def test_relative_dir_does_not_hang(self):
        self.assertRegex(self.render({"cwd": "some/dir"}), r"\d\d:\d\d$")

    def test_home_shows_as_tilde(self):
        self.assertIn(" ~/w/api/retry-sync ", self.render({"workspace": {"current_dir": str(self.tree)}},
                                                          HOME=str(self.hub)))

    def test_ships_nothing_personal(self):
        text = SCRIPT.read_text()
        self.assertNotIn("/Users/", text)
        self.assertNotIn("/home/", text)


@unittest.skipUnless(shutil.which("jq") and shutil.which("git"), "needs jq and git")
class PrSegmentTest(ScriptBase):
    """The branch's open PR/MR: a clickable PR#n / MR!n after the branch, from a cache a background refresh fills."""

    def setUp(self):
        super().setUp()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.calls = self.tmp / "calls"
        self.data = {"workspace": {"current_dir": str(self.tree)}}

    def origin(self, url):
        subprocess.run(["git", "-C", str(self.tree), "remote", "add", "origin", url], check=True)

    def fake(self, name, output, rc=0, auth=1):
        """A gh/glab on PATH that logs its arguments and prints OUTPUT; `auth status` exits AUTH, unlogged."""
        (self.bin / name).write_text(f"#!/bin/sh\n[ \"$1 $2\" = 'auth status' ] && exit {auth}\n"
                                     f"echo \"$*\" >> '{self.calls}'\ncat <<'EOF'\n{output}\nEOF\nexit {rc}\n")
        (self.bin / name).chmod(0o755)

    def path(self):
        """Only the fakes, git and jq, and the system dirs: a real gh or glab never runs."""
        for tool in ("git", "jq"):
            if not (self.bin / tool).exists():
                (self.bin / tool).symlink_to(shutil.which(tool))
        return {"PATH": f"{self.bin}:/usr/bin:/bin"}

    def settle(self, data=None):
        """Render once (a cache miss starts the refresh), wait for it to finish, render again."""
        self.render(data or self.data, **self.path())
        cache = self.tmp / "cache" / "myflow" / "pr"
        for _ in range(100):
            if any(cache.glob("*")) and not any(cache.glob("*.lock")):
                break
            time.sleep(0.05)
        else:
            self.fail("the refresh never finished")
        return self.render(data or self.data, raw=True, **self.path())

    def test_github_pr_is_a_link_that_takes_no_width(self):
        self.origin("git@github.com:acme/api.git")
        self.fake("gh", '[{"number": 99, "url": "https://github.com/acme/api/pull/99", '
                        '"headRepositoryOwner": {"login": "stranger"}}, '
                        '{"number": 123, "url": "https://github.com/acme/api/pull/123", '
                        '"headRepositoryOwner": {"login": "Acme"}}]')
        raw = self.settle()
        self.assertIn("\x1b]8;;https://github.com/acme/api/pull/123\x07PR#123\x1b]8;;\x07", raw)
        line = self.render(self.data, **self.path())
        self.assertRegex(line, r"feat/retry-sync \ue0b0 PR#123 \ue0b0")
        self.assertEqual(len(line), 200 - 4)
        self.assertNotIn("PR#99", line)   # a fork's branch of the same name
        self.assertIn("pr list --repo github.com/acme/api --head feat/retry-sync --state open", self.calls.read_text())

    def test_gitlab_mr(self):
        self.origin("git@gitlab.com:acme/api.git")
        self.fake("glab", '[{"iid": 5, "web_url": "https://gitlab.com/acme/api/-/merge_requests/5", '
                          '"source_project_id": 1, "target_project_id": 1}]')
        self.assertIn("\x1b]8;;https://gitlab.com/acme/api/-/merge_requests/5\x07MR!5\x1b]8;;\x07", self.settle())
        self.assertIn("mr list --repo https://gitlab.com/acme/api --source-branch feat/retry-sync",
                      self.calls.read_text())

    def test_self_hosted_goes_to_the_cli_logged_in_there(self):
        self.origin("https://code.example.com/acme/api.git")
        self.fake("gh", '[{"number": 1, "url": "https://code.example.com/1"}]')
        self.fake("glab", '[{"iid": 6, "web_url": "https://code.example.com/acme/api/-/merge_requests/6", '
                          '"source_project_id": 1, "target_project_id": 1}]', auth=0)
        self.assertIn("MR!6", self.settle())

    def test_control_characters_never_reach_the_terminal(self):
        self.origin("https://github.com/acme/api.git")
        self.fake("gh", '[{"number": 3, "url": "https://evil/\\u0007\\u001b]2;owned\\u0007", '
                        '"headRepositoryOwner": {"login": "acme"}}]')
        self.assertNotIn("PR#3", self.settle())
        cache = next((self.tmp / "cache" / "myflow" / "pr").glob("*"))
        cache.write_text("PR#4\x1b[2J\thttps://x/4")
        self.assertNotIn("\x1b[2J", self.render(self.data, raw=True, **self.path()))

    def test_cached_and_not_asked_again(self):
        self.origin("https://github.com/acme/api.git")
        self.fake("gh", '[{"number": 7, "url": "https://github.com/acme/api/pull/7", '
                        '"headRepositoryOwner": {"login": "acme"}}]')
        self.settle()
        self.render(self.data, **self.path())
        self.assertEqual(len(self.calls.read_text().splitlines()), 1)

    def elsewhere(self, name):
        """The same repo and branch in another folder: its own cache entry."""
        shutil.copytree(self.tree, self.tmp / name)
        return {"workspace": {"current_dir": str(self.tmp / name)}}

    def test_no_pr_no_cli_and_failures_show_nothing(self):
        self.origin("https://github.com/acme/api.git")
        self.fake("gh", "[]")
        self.assertNotIn("PR#", self.settle())
        self.fake("gh", "error: not logged in", rc=1)
        self.assertNotIn("PR#", self.settle(self.elsewhere("failing")))
        if not any(Path(d, "gh").exists() for d in ("/usr/bin", "/bin")):
            (self.bin / "gh").unlink()
            self.assertNotIn("PR#", self.settle(self.elsewhere("no-cli")))

    def test_a_failed_refresh_keeps_the_pr(self):
        self.origin("https://github.com/acme/api.git")
        self.fake("gh", '[{"number": 9, "url": "https://github.com/acme/api/pull/9", '
                        '"headRepositoryOwner": {"login": "acme"}}]')
        self.settle()
        cache = next((self.tmp / "cache" / "myflow" / "pr").glob("*"))
        os.utime(cache, (time.time() - 3600, time.time() - 3600))
        self.fake("gh", "offline", rc=1)
        self.assertIn("PR#9", self.settle())
        self.assertGreater(cache.stat().st_mtime, time.time() - 60)

    def test_other_hosts_and_detached_head_are_not_asked(self):
        self.origin("https://bitbucket.org/acme/api.git")
        self.fake("gh", '[{"number": 1, "url": "https://x/1"}]')
        self.assertNotIn("PR#", self.settle())
        subprocess.run(["git", "-C", str(self.tree), "checkout", "-q", "--detach"], check=True)
        self.render(self.data, **self.path())
        self.assertFalse(self.calls.exists())


if __name__ == "__main__":
    unittest.main()
