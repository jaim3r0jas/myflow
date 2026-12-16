"""myflow gh-check (lib/gh-check.sh): the login check works on any gh version (gh < 2.40 has no
`gh auth status --active`), and a failure is reported as a login problem only when it is one. A fake gh on PATH
plays each case; no network, no real gh.

Run from the repo root: python3 -m unittest discover -s tests
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "lib" / "gh-check.sh"

# FAKE_USER: ok | expired | nologin | offline; FAKE_REPO: ok | missing | offline
FAKE_GH = r"""#!/usr/bin/env bash
case "$1 $2" in
  "--version "*) echo "gh version 2.23.0 (2023-02-14)"; exit 0 ;;
  "auth status")
    for a in "$@"; do [ "$a" = --active ] && { echo "unknown flag: --active" >&2; exit 1; }; done
    echo "Logged in to github.com as octo"; exit 0 ;;
  "auth setup-git") exit 0 ;;
  "api user")
    case "$FAKE_USER" in
      ok) echo octo; exit 0 ;;
      expired) echo "gh: Bad credentials (HTTP 401)" >&2; exit 1 ;;
      nologin) printf 'To get started with GitHub CLI, please run:  gh auth login\n' >&2; exit 4 ;;
      offline) printf 'error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com\n' >&2
               exit 1 ;;
    esac ;;
  "api repos/"*)
    case "$FAKE_REPO" in
      ok) echo acme/api; exit 0 ;;
      missing) echo "gh: Not Found (HTTP 404)" >&2; exit 1 ;;
      offline) echo "error connecting to api.github.com" >&2; exit 1 ;;
    esac ;;
esac
echo "fake gh: unexpected call: $*" >&2
exit 1
"""


class GhCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        fakebin = self.tmp / "bin"
        fakebin.mkdir()
        gh = fakebin / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.plain = self.tmp / "plain"            # a folder with no GitHub origin
        self.plain.mkdir()
        self.repo = self.tmp / "repo"              # a checkout whose origin is on GitHub
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", "https://github.com/acme/api.git"],
                       check=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("GH_", "GITHUB_TOKEN"))}
        self.env.update(PATH=f"{fakebin}{os.pathsep}{os.environ['PATH']}", HOME=str(self.home),
                        GIT_CONFIG_NOSYSTEM="1")

    def check(self, folder, user="ok", repo="ok"):
        env = dict(self.env, FAKE_USER=user, FAKE_REPO=repo)
        return subprocess.run(["bash", str(SCRIPT), str(folder)], env=env, capture_output=True, text=True)

    def test_old_gh_without_active_flag_and_valid_login_is_ok(self):
        r = self.check(self.plain)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("gh ok: 2.23.0 as octo", r.stdout)
        self.assertNotIn("gh auth login", r.stdout)

    def test_repo_readable_is_ok(self):
        r = self.check(self.repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("(acme/api readable)", r.stdout)

    def test_expired_token_asks_for_a_login(self):
        r = self.check(self.plain, user="expired")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("not logged in", r.stdout)
        self.assertIn("! gh auth login -h github.com", r.stdout)

    def test_no_token_asks_for_a_login(self):
        r = self.check(self.plain, user="nologin")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("! gh auth login -h github.com", r.stdout)

    def test_network_failure_is_not_a_login_problem(self):
        r = self.check(self.plain, user="offline")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertNotIn("gh auth login", r.stdout)
        self.assertIn("error connecting to api.github.com", r.stdout)

    def test_repo_the_account_cannot_read_asks_for_another_account(self):
        r = self.check(self.repo, repo="missing")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("logged in as octo, which can't read acme/api", r.stdout)
        self.assertIn("! gh auth login -h github.com", r.stdout)
        self.assertNotIn("gh auth switch", r.stdout)     # gh 2.23 has no `gh auth switch`

    def test_repo_probe_network_failure_is_not_a_login_problem(self):
        r = self.check(self.repo, repo="offline")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertNotIn("gh auth login", r.stdout)


if __name__ == "__main__":
    unittest.main()
