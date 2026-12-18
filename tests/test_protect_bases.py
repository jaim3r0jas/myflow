"""The base guard (lib/protect-bases.py, the PreToolUse hook): an owned base (an existing real folder in
<hub>/bases/) stays read-only, while adding a base (a new bases/<name>: `ln -s`, `mkdir`, `cp`, a clone) is allowed.
Temp hubs only; no herdr, no network.

Run from the repo root: python3 -m unittest discover -s tests
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "lib"
_spec = importlib.util.spec_from_file_location("protect_bases", LIB / "protect-bases.py")
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

CLEAN_ENV = {k: v for k, v in os.environ.items() if k not in ("FLOW_HUB", "HERDR_PANE_ID", "HC_TERMINAL_ID")}


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.hub = self.tmp / "hub"
        (self.hub / "bases").mkdir(parents=True)
        (self.hub / "flow.json").write_text(json.dumps({"name": "t", "bases": {"open": {"writable": True}}}))
        self.owned = self.hub / "bases" / "api"        # a clone the hub owns
        (self.owned / "src").mkdir(parents=True)
        (self.owned / "src" / "x.py").write_text("")
        (self.hub / "bases" / "open").mkdir()           # an owned base flow.json opens for writing
        self.folder = self.tmp / "notes"                 # a folder of the user's
        self.folder.mkdir()
        (self.hub / "bases" / "linked").symlink_to(self.folder)

    def bash(self, command, cwd=None):
        return guard.check_bash(command, str(cwd or self.hub))

    def hook(self, event):
        res = subprocess.run([sys.executable, str(LIB / "protect-bases.py")], input=json.dumps(event),
                             capture_output=True, text=True, env=CLEAN_ENV)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)["hookSpecificOutput"] if res.stdout else None

    # base_of

    def test_a_missing_base_is_no_base(self):
        for path in ("bases/new", "bases/new/", "bases/new/sub/file.txt"):
            with self.subTest(path=path):
                self.assertIsNone(guard.base_of(str(self.hub / path)))

    def test_an_existing_real_folder_is_an_owned_base(self):
        self.assertEqual(guard.base_of(str(self.owned)), str(self.owned))
        self.assertEqual(guard.base_of(str(self.owned / "src" / "x.py")), str(self.owned))
        self.assertEqual(guard.base_of(str(self.owned / "not-yet.txt")), str(self.owned))

    def test_linked_and_writable_bases_are_not_protected(self):
        self.assertIsNone(guard.base_of(str(self.hub / "bases" / "linked" / "a.md")))
        self.assertIsNone(guard.base_of(str(self.hub / "bases" / "open" / "a.md")))

    def test_a_file_in_bases_is_no_base(self):
        (self.hub / "bases" / "README").write_text("")
        self.assertIsNone(guard.base_of(str(self.hub / "bases" / "README")))

    # adding a base

    def test_readme_install_steps_pass(self):
        for command in ("git clone git@github.com:acme/api.git bases/web",
                        "ln -s ~/notes bases/notes",
                        f"ln -s {self.folder} bases/notes2",
                        f"cd {self.hub} && ln -s {self.folder} {self.hub}/bases/notes3"):
            with self.subTest(command=command):
                self.assertIsNone(self.bash(command))

    def test_creating_a_new_base_entry_passes(self):
        for command in ("mkdir bases/x", "mkdir -p bases/x/y", f"cp -r {self.folder} bases/y",
                        f"mv {self.folder} bases/z", "echo hi > bases/w", "cd bases && ln -s ../../notes v"):
            with self.subTest(command=command):
                self.assertIsNone(self.bash(command))

    # an owned base stays read-only

    def test_writes_into_an_owned_base_are_blocked(self):
        for command, reason in (("touch bases/api/new.txt", "touch bases/api/new.txt"),
                                ("echo x > bases/api/src/x.py", "writing into bases/api/src/x.py"),
                                ("rm -rf bases/api", "rm bases/api"),
                                (f"ln -s {self.folder} bases/api/notes", "ln bases/api/notes"),
                                ("mkdir bases/api/sub", "mkdir bases/api/sub")):
            with self.subTest(command=command):
                self.assertEqual(self.bash(command), reason)

    def test_globs_and_expansions_that_can_name_an_owned_base_are_blocked(self):
        for command, reason in (("rm -rf bases/*", "rm bases/*"),
                                ("chmod -R 777 bases/ap*", "chmod bases/ap*"),
                                ("sed -i s/a/b/ bases/*/README", "sed bases/*/README"),
                                ("echo x > bases/a?i/f", "writing into bases/a?i/f"),
                                ("rm -rf bases/[a]pi", "rm bases/[a]pi"),
                                ('rm -rf "bases/$(echo api)"', "rm bases/$(echo api)"),
                                ("rm -rf bases/$UNKNOWN", "rm bases/$UNKNOWN"),
                                ("rm -rf bases/{api,x}", "rm bases/{api,x}"),
                                ("cd bases/ap* && git commit -am x", "git commit in bases/api"),
                                ("git -C bases/ap* reset --hard HEAD~3", "git reset in bases/api")):
            with self.subTest(command=command):
                self.assertEqual(self.bash(command), reason)

    def test_globs_that_name_no_owned_base_pass(self):
        for command in ("rm -rf bases/lin*", "touch bases/op*/f", "ln -s ~/notes bases/zz*",
                        "NAME=notes && ln -s ~/notes bases/$NAME"):
            with self.subTest(command=command):
                self.assertIsNone(self.bash(command))

    def test_git_writes_in_an_owned_base_are_blocked(self):
        self.assertEqual(self.bash("git commit -m x", cwd=self.owned), "git commit in bases/api")
        self.assertIsNone(self.bash("git status", cwd=self.owned))
        self.assertIsNone(self.bash("git commit -m x", cwd=self.hub / "bases" / "linked"))

    # the hook

    def test_hook_allows_adding_a_linked_base(self):
        self.assertIsNone(self.hook({"tool_name": "Bash", "cwd": str(self.hub),
                                     "tool_input": {"command": f"ln -s {self.folder} bases/notes"}}))

    def test_hook_denies_writes_into_an_owned_base(self):
        out = self.hook({"tool_name": "Bash", "cwd": str(self.hub),
                         "tool_input": {"command": "touch bases/api/new.txt"}})
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("read-only", out["permissionDecisionReason"])
        out = self.hook({"tool_name": "Edit", "cwd": str(self.hub), "tool_input": {"file_path": "bases/api/src/x.py"}})
        self.assertEqual(out["permissionDecision"], "deny")


if __name__ == "__main__":
    unittest.main()
