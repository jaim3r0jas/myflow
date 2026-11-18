"""Unsigned commits show up before they land: `theflow doctor` warns about a base whose config would not sign, and
`theflow teardown --check` reports the commits of an unmerged `merge: local` branch that carry no signature, without
making them pending. Real git repos in a temp folder, signed with a throwaway SSH key that has no passphrase.

Run from the repo root: python3 -m unittest discover -s tests
"""
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import flowlib    # noqa: E402
import teardown   # noqa: E402


def git(where, *args):
    return subprocess.run(["git", "-C", str(where), *args], check=True, capture_output=True, text=True).stdout.strip()


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen for a throwaway signing key")
class SigningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.gitconfig = self.tmp / "gitconfig"
        self.gitconfig.write_text("[user]\n\tname = Test\n\temail = test@example.com\n[init]\n\tdefaultBranch = main\n")
        env = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(self.gitconfig), "GIT_CONFIG_NOSYSTEM": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.key = self.tmp / "key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.key)], check=True)
        self.origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(self.tmp, "clone", "-q", str(self.origin), "mine")
        self.mine = self.tmp / "mine"
        self.commit(self.mine, "base")
        git(self.mine, "push", "-q", "origin", "main")

    def commit(self, where, message, signed=False):
        sign = ["-c", "gpg.format=ssh", "-c", f"user.signingkey={self.key}"] if signed else []
        git(where, *sign, "commit", "-q", "--allow-empty", *(["-S"] if signed else []), "-m", message)

    # ---- doctor: config only --------------------------------------------------------------------------------------

    def test_gaps_when_nothing_is_set(self):
        self.assertEqual(flowlib.signing_gaps(self.mine), ["commit.gpgsign is not true"])

    def test_gpg_needs_no_signing_key(self):
        git(self.mine, "config", "commit.gpgsign", "yes")      # any git boolean spelling counts
        self.assertEqual(flowlib.signing_gaps(self.mine), [])  # GPG picks the key by the committer's email

    def test_ssh_without_a_key_is_a_gap(self):
        git(self.mine, "config", "commit.gpgsign", "true")
        git(self.mine, "config", "gpg.format", "ssh")
        self.assertEqual(flowlib.signing_gaps(self.mine), ["gpg.format is ssh but user.signingkey is unset"])
        git(self.mine, "config", "gpg.ssh.defaultKeyCommand", "ssh-add -L")
        self.assertEqual(flowlib.signing_gaps(self.mine), [])

    def test_no_gaps_when_ssh_signing_comes_from_the_global_config(self):
        with self.gitconfig.open("a") as f:
            f.write(f"[commit]\n\tgpgsign = true\n[gpg]\n\tformat = ssh\n[user]\n\tsigningkey = {self.key}.pub\n")
        self.assertEqual(flowlib.signing_gaps(self.mine), [])

    def test_gpgsign_false_is_a_gap(self):
        git(self.mine, "config", "commit.gpgsign", "false")
        git(self.mine, "config", "user.signingkey", f"{self.key}.pub")
        self.assertEqual(flowlib.signing_gaps(self.mine), ["commit.gpgsign is not true"])

    # ---- the commits on a branch --------------------------------------------------------------------------------

    def test_counts_unsigned_commits_whatever_the_key_type(self):
        git(self.mine, "checkout", "-q", "-b", "feat/x")
        self.commit(self.mine, "one, unsigned")
        self.commit(self.mine, "two, signed\n\ncommit lookalike\ngpgsig in the message", signed=True)
        self.commit(self.mine, "three, unsigned")
        self.assertEqual(flowlib.unsigned_commits(self.mine, "main", "feat/x"), (2, 3))

    def test_an_empty_range_has_nothing(self):
        self.assertEqual(flowlib.unsigned_commits(self.mine, "main", "main"), (0, 0))

    # ---- teardown --check -----------------------------------------------------------------------------------------

    def check(self):
        root = self.tmp / "hub"
        (root / "bases").mkdir(parents=True)
        (root / "flow.json").write_text('{"name": "test"}')
        (root / "bases" / "x").symlink_to(Path("..", "..", "mine"))
        hub = flowlib.Hub(root)
        wt = root / "work" / "x" / "item"
        git(self.mine, "worktree", "add", "-q", "-b", "feat/item", str(wt), "main")
        self.commit(wt, "unsigned work")
        self.commit(wt, "signed work", signed=True)
        item = teardown.Item(hub, "x/item")
        empty = {"herdr": [], "compose": [], "proc": []}
        with mock.patch("teardown.scan", return_value=empty), \
                mock.patch.object(teardown.Item, "agent_status", return_value=(None, None, None)):
            inv = item.inventory()
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                item.report_check(inv)
        return item, inv, printed.getvalue()

    def test_check_reports_unsigned_commits_but_never_as_pending(self):
        item, inv, printed = self.check()
        self.assertEqual(item.merge, "local")
        self.assertIn("signing  feat/item: 1 of 2 commit(s) not signed (re-sign before --merge, in the worktree: "
                      "git rebase -f --rebase-merges --gpg-sign main feat/item)", printed)
        self.assertTrue(any("not merged into main" in p for p in inv["pending"]))
        self.assertFalse(any("signed" in p for p in inv["pending"]))

    def test_check_counts_against_the_local_default_without_an_origin(self):
        git(self.mine, "remote", "remove", "origin")
        item, inv, printed = self.check()
        self.assertIn("signing  feat/item: 1 of 2 commit(s) not signed", printed)
        self.assertTrue(any("feat/item: 2 commit(s) not merged into main" in p for p in inv["pending"]))

    def test_colour_always_does_not_hide_commits(self):
        git(self.mine, "config", "color.ui", "always")
        git(self.mine, "checkout", "-q", "-b", "feat/x")
        self.commit(self.mine, "unsigned")
        self.assertEqual(flowlib.unsigned_commits(self.mine, "main", "feat/x"), (1, 1))


if __name__ == "__main__":
    unittest.main()
