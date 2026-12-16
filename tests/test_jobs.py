"""flow.json "jobs" (local | ci): where a base's tests and builds run. The setting (hub default, per-base override),
the CI provider detection and its watch commands, the rule as the kickoff and SessionStart state it, doctor's checks,
and the guard that blocks test runners in a ci base's worktrees and folder (lib/jobs.py, run by the PreToolUse hook
lib/protect-bases.py). Temp hubs only; no herdr, no network.

Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "lib"
sys.path.insert(0, str(LIB))
import flowlib    # noqa: E402
import jobs       # noqa: E402

CLEAN_ENV = {k: v for k, v in os.environ.items() if k not in ("FLOW_HUB", "HERDR_PANE_ID", "HC_TERMINAL_ID")}


def write(path, text=""):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class SettingTest(unittest.TestCase):
    def test_default_is_local(self):
        self.assertEqual(jobs.mode({}, "api"), "local")
        self.assertEqual(jobs.mode({"bases": {"api": {}}}, "api"), "local")

    def test_hub_default_applies_to_every_base(self):
        config = {"jobs": "ci", "bases": {"notes": {}}}
        self.assertEqual(jobs.mode(config, "notes"), "ci")
        self.assertEqual(jobs.mode(config, "unlisted"), "ci")

    def test_base_wins_over_hub(self):
        config = {"jobs": "ci", "bases": {"api": {"jobs": "local"}, "web": {"jobs": "ci"}}}
        self.assertEqual(jobs.mode(config, "api"), "local")
        self.assertEqual(jobs.mode(config, "web"), "ci")
        config = {"bases": {"api": {"jobs": "ci"}}}
        self.assertEqual(jobs.mode(config, "api"), "ci")
        self.assertEqual(jobs.mode(config, "web"), "local")

    def test_invalid_value_reads_as_local_and_is_reported(self):
        config = {"jobs": "CI", "bases": {"api": {"jobs": "remote", "jobs_guard": "just test"}}}
        self.assertEqual(jobs.mode(config, "api"), "local")
        self.assertEqual(jobs.mode(config, "web"), "local")
        self.assertEqual(len(jobs.problems(config)), 1)
        self.assertEqual(len(jobs.problems(config, "api")), 2)
        self.assertEqual(jobs.problems({"jobs": "ci", "jobs_guard": ["x"]}), [])

    def test_guard_extensions_merge_hub_and_base(self):
        config = {"jobs_guard": ["just smoke"], "bases": {"api": {"jobs_guard": ["scripts/ci-local"]}}}
        self.assertEqual(jobs.guard_extra(config, "api"), ["just smoke", "scripts/ci-local"])
        self.assertEqual(jobs.guard_extra(config, "web"), ["just smoke"])

    def test_hub_reads_it(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        write(tmp / "flow.json", json.dumps({"name": "t", "bases": {"api": {"jobs": "ci"}}}))
        hub = flowlib.Hub(tmp)
        self.assertEqual(hub.config["jobs"], "local")
        self.assertEqual(hub.config["jobs_guard"], [])
        self.assertEqual(hub.jobs_mode("api"), "ci")
        self.assertEqual(hub.jobs_mode("web"), "local")


class DetectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def repo(self, *files):
        path = Path(tempfile.mkdtemp(dir=self.tmp))
        for f in files:
            write(path / f, "x: 1\n")
        return path

    def test_each_provider(self):
        cases = {
            ".github/workflows/ci.yml": "GitHub Actions",
            ".github/workflows/release.yaml": "GitHub Actions",
            ".gitlab-ci.yml": "GitLab CI",
            ".forgejo/workflows/test.yml": "Forgejo Actions",
            ".gitea/workflows/test.yaml": "Gitea Actions",
            "bitbucket-pipelines.yml": "Bitbucket Pipelines",
            ".circleci/config.yml": "CircleCI",
            "azure-pipelines.yml": "Azure Pipelines",
            "Jenkinsfile": "Jenkins",
            ".travis.yml": "Travis CI",
            ".woodpecker/test.yml": "Woodpecker CI",
            ".drone.yml": "Drone",
            ".buildkite/pipeline.yml": "Buildkite",
        }
        for file, provider in cases.items():
            with self.subTest(file=file):
                self.assertEqual(jobs.detect_ci(str(self.repo(file))), [(provider, [file])])

    def test_none_and_several(self):
        self.assertEqual(jobs.detect_ci(str(self.repo("README.md", ".github/CODEOWNERS"))), [])
        found = jobs.detect_ci(str(self.repo(".gitlab-ci.yml", ".github/workflows/a.yml", ".github/workflows/b.yml")))
        self.assertEqual(found, [("GitHub Actions", [".github/workflows/a.yml", ".github/workflows/b.yml"]),
                                 ("GitLab CI", [".gitlab-ci.yml"])])

    def test_forge_of_origin(self):
        self.assertEqual(jobs.forge("git@github.com:o/r.git"), ("github", "github.com", "o/r"))
        self.assertEqual(jobs.forge("https://github.com/o/r"), ("github", "github.com", "o/r"))
        self.assertEqual(jobs.forge("https://gitlab.example.com/g/sub/r.git"), ("gitlab", "gitlab.example.com", "g/sub/r"))
        self.assertEqual(jobs.forge("ssh://git@codeberg.org:2222/o/r.git"), ("forge", "codeberg.org", "o/r"))
        self.assertEqual(jobs.forge("git@bitbucket.org:ws/r.git")[0], "bitbucket")
        self.assertEqual(jobs.forge("/tmp/origin.git"), (None, None, None))
        self.assertEqual(jobs.forge(""), (None, None, None))

    def test_watch_commands_match_the_provider(self):
        self.assertIn("gh run watch", " ".join(jobs.watch_commands("GitHub Actions", "git@github.com:o/r.git")))
        self.assertIn("glab ci status", " ".join(jobs.watch_commands("GitLab CI", "https://gitlab.com/o/r")))
        # a CI without a CLI of its own: the forge's statuses
        self.assertIn("gh pr checks", " ".join(jobs.watch_commands("CircleCI", "git@github.com:o/r.git")))
        self.assertIn("glab ci status", " ".join(jobs.watch_commands("CircleCI", "https://gitlab.com/o/r")))
        forgejo = " ".join(jobs.watch_commands("Forgejo Actions", "https://codeberg.org/o/r.git"))
        self.assertIn("https://codeberg.org/api/v1/repos/o/r/commits/<sha>/status", forgejo)
        bitbucket = " ".join(jobs.watch_commands("Bitbucket Pipelines", "git@bitbucket.org:ws/r.git"))
        self.assertIn("api.bitbucket.org/2.0/repositories/ws/r/commit/<sha>/statuses", bitbucket)
        self.assertIn("az pipelines runs", " ".join(jobs.watch_commands("Azure Pipelines", "")))

    def test_describe(self):
        gha = self.repo(".github/workflows/ci.yml")
        text = jobs.describe("api", "ci", str(gha), origin="git@github.com:o/r.git", branch="feat/x")
        self.assertIn("run in CI only", text)
        self.assertIn("GitHub Actions (.github/workflows/ci.yml)", text)
        self.assertIn("gh run list --branch feat/x", text)
        self.assertIn("gh run view <run-id> --log-failed", text)
        none = jobs.describe("api", "ci", str(self.repo()), origin="git@github.com:o/r.git", branch="feat/x")
        self.assertIn("no CI config found", none)
        self.assertIn("propose adding one", none)
        self.assertIn("run locally", jobs.describe("api", "local", str(gha)))
        # the base's own checkout (`myflow jobs <base>`): no item branch, the placeholder stays
        self.assertIn("gh run list --branch <branch>", jobs.describe("api", "ci", str(gha), origin="", branch=""))

    def test_doctor_checks(self):
        gha, bare = self.repo(".github/workflows/ci.yml"), self.repo()
        config = {"jobs": "ci", "bases": {"web": {"jobs": "local"}, "bad": {"jobs": "maybe"}}}
        self.assertEqual([c[0] for c in jobs.checks(config, "api", str(gha))], [True])
        self.assertIn("GitHub Actions", jobs.checks(config, "api", str(gha))[0][1])
        self.assertEqual([c[0] for c in jobs.checks(config, "api", str(bare))], [False])
        self.assertIn("no CI config", jobs.checks(config, "api", str(bare))[0][1])
        self.assertEqual(jobs.checks(config, "api", str(bare), is_git=False), [])
        self.assertEqual(jobs.checks(config, "web", str(bare)), [])
        self.assertEqual([c[0] for c in jobs.checks(config, "bad", str(bare))], [False])


BLOCKED = {
    "pytest": "pytest",
    "pytest -q tests/test_x.py": "pytest",
    ".venv/bin/pytest": "pytest",
    "python3 -m pytest -x": "pytest",
    "python -m unittest discover -s tests -v": "unittest",
    "uv run pytest": "pytest",
    "uv run --with pytest pytest -q": "pytest",
    "poetry run python -m pytest": "pytest",
    "npm test": "npm test",
    "npm run test:unit": "npm run test:unit",
    "pnpm -r test": "pnpm test",
    "pnpm --filter web test": "pnpm test",
    "yarn test --watch=false": "yarn test",
    "bun test": "bun test",
    "npx jest --ci": "jest",
    "npx vitest run": "vitest",
    "go test ./...": "go test",
    "cargo test --all": "cargo test",
    "cargo +nightly test": "cargo test",
    "make test": "make test",
    "make -C sub check": "make check",
    "make -j4 test-unit": "make test-unit",
    "just test": "just test",
    "tox -e py39": "tox",
    "nox -s tests": "nox",
    "act -j test": "act",
    "mvn -q verify": "mvn verify",
    "./mvnw clean install": "mvnw install",
    "./gradlew build": "gradlew build",
    "python manage.py test": "python manage.py test",
    "bundle exec rspec": "rspec",
    "dotnet test": "dotnet test",
    "deno test -A": "deno test",
    "hatch run test": "hatch run test",
    "time cargo test": "cargo test",
    "FOO=1 pytest": "pytest",
    "env CI=1 timeout 600 go test ./...": "go test",
    "cd sub && pytest": "pytest",
    "git status && pytest 2>&1 | tail -5": "pytest",
    "bash -c 'go test ./...'": "go test",
    "# run the suite\npytest -q": "pytest",
    "ls # list\nmake test": "make test",
    "git log --grep=fix#5 && pytest": "pytest",
    "echo '#'; pytest": "pytest",
    "cat > notes.txt <<'EOF'\npytest\nEOF\ngo test ./...": "go test",
    "git commit -m 'one\ntwo' && cargo test": "cargo test",
}
ALLOWED = [
    "git status", "git commit -m 'run pytest and npm test'", "git push -u origin HEAD",
    "npm install", "npm ci", "npm run build", "npm run lint", "go build ./...", "go vet ./...",
    "cargo build --release", "make", "make lint", "ls tests", "grep -rn pytest .", "echo 'npm test'", "cat Makefile",
    "gh run watch 123 --exit-status", "gh pr checks 5 --watch", "python3 -m pip install pytest",
    "python3 -m py_compile lib/jobs.py", "uv pip install pytest", "pip install tox", "mvn -DskipTests package",
    "./gradlew build -x test", "test -f setup.py && echo yes", "python manage.py migrate", "echo 'unterminated",
    "cat > scripts/ci.sh <<'EOF'\n#!/bin/sh\npytest -q\nmake test\nEOF",
    "cat <<-EOF > Makefile\n\ttest:\n\t\tgo test ./...\n\tEOF\ngit add Makefile",
    "git commit -F - <<\\MSG\nRun npm test in CI\nMSG", "cat <<<'pytest'", "# pytest\ngit status",
]


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.hub = self.tmp / "hub"
        write(self.hub / "flow.json", json.dumps({
            "name": "t", "jobs": "ci", "jobs_guard": ["just smoke", "*/run-tests.sh"],
            "bases": {"loc": {"jobs": "local"}, "ci": {"jobs_guard": ["scripts/ci-local"]}},
        }))
        for d in ("bases/ci", "bases/loc", "work/ci/gh-1", "work/loc/gh-2"):
            (self.hub / d).mkdir(parents=True)
        self.elsewhere = self.tmp / "elsewhere"
        self.elsewhere.mkdir()
        (self.hub / "bases" / "lnk").symlink_to(self.elsewhere)
        self.ci_tree = str(self.hub / "work" / "ci" / "gh-1")

    def check(self, command, cwd=None, env=None):
        return jobs.check_command(command, cwd or self.ci_tree, env={} if env is None else env)

    def test_blocks_test_runners_in_a_ci_worktree(self):
        for command, job in BLOCKED.items():
            with self.subTest(command=command):
                self.assertEqual(self.check(command), (job, "ci"))

    def test_lets_everything_else_through(self):
        for command in ALLOWED:
            with self.subTest(command=command):
                self.assertIsNone(self.check(command))

    def test_only_in_ci_bases(self):
        self.assertIsNone(self.check("pytest", cwd=str(self.hub / "work" / "loc" / "gh-2")))
        self.assertIsNone(self.check("pytest", cwd=str(self.hub)))
        self.assertIsNone(self.check("pytest", cwd=str(self.tmp)))
        self.assertEqual(self.check("npm test", cwd=str(self.hub / "bases" / "ci")), ("npm test", "ci"))

    def test_follows_cd_and_path_arguments(self):
        self.assertEqual(self.check("cd work/ci/gh-1 && make check", cwd=str(self.hub)), ("make check", "ci"))
        self.assertEqual(self.check("pytest work/ci/gh-1/tests", cwd=str(self.hub)), ("pytest", "ci"))
        self.assertIsNone(self.check(f"cd {self.hub}/work/loc/gh-2 && pytest"))

    def test_linked_base_folder_through_flow_hub(self):
        self.assertEqual(self.check("pytest", cwd=str(self.elsewhere), env={"FLOW_HUB": str(self.hub)}),
                         ("pytest", "lnk"))
        self.assertIsNone(self.check("pytest", cwd=str(self.elsewhere)))

    def test_hub_extends_the_list(self):
        self.assertEqual(self.check("just smoke --fast"), ("just smoke", "ci"))
        self.assertEqual(self.check("./scripts/run-tests.sh unit"), ("*/run-tests.sh", "ci"))
        self.assertEqual(self.check("scripts/ci-local --all"), ("scripts/ci-local", "ci"))
        self.assertIsNone(self.check("just smoke", cwd=str(self.hub / "work" / "loc" / "gh-2")))
        self.assertIsNone(self.check("just build"))

    def hook(self, event, env=None):
        return subprocess.run([sys.executable, str(LIB / "protect-bases.py")], input=event, capture_output=True,
                              text=True, env=env or CLEAN_ENV)

    def test_hook_denies_with_a_pointer_to_ci(self):
        res = self.hook(json.dumps({"tool_name": "Bash", "tool_input": {"command": "uv run pytest -q"},
                                    "cwd": self.ci_tree}))
        self.assertEqual(res.returncode, 0)
        out = json.loads(res.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("pytest", out["permissionDecisionReason"])
        self.assertIn("in CI only", out["permissionDecisionReason"])
        self.assertIn("myflow jobs ci", out["permissionDecisionReason"])

    def test_hook_allows_the_rest_and_fails_open(self):
        for event in (json.dumps({"tool_name": "Bash", "tool_input": {"command": "git status"}, "cwd": self.ci_tree}),
                      json.dumps({"tool_name": "Bash", "tool_input": {"command": "pytest"},
                                  "cwd": str(self.hub / "work" / "loc" / "gh-2")}),
                      json.dumps({"tool_name": "Edit", "tool_input": {"file_path": "x.py"}, "cwd": self.ci_tree}),
                      "not json"):
            with self.subTest(event=event):
                res = self.hook(event)
                self.assertEqual((res.returncode, res.stdout), (0, ""))


class SessionTest(unittest.TestCase):
    """The rule reaches item sessions: SessionStart's context, and `myflow jobs` for the kickoff."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.hub = self.tmp / "hub"
        write(self.hub / "flow.json", json.dumps({"name": "t", "bases": {"api": {"jobs": "ci"}}}))
        for base, item in (("api", "gh-1"), ("web", "gh-2")):
            (self.hub / "bases" / base).mkdir(parents=True)
            write(self.hub / "work" / base / item / ".github" / "workflows" / "ci.yml", "on: push\n")

    def session_start(self, cwd):
        return subprocess.run([sys.executable, str(LIB / "session-start.py")], capture_output=True, text=True,
                              input=json.dumps({"cwd": str(cwd), "session_id": "s1"}), env=CLEAN_ENV)

    def test_session_in_a_ci_worktree_gets_the_rule(self):
        res = self.session_start(self.hub / "work" / "api" / "gh-1")
        self.assertEqual(res.returncode, 0, res.stderr)
        context = json.loads(res.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Jobs of base api run in CI only", context)
        self.assertIn("gh run watch", context)

    def test_session_in_a_local_worktree_stays_silent(self):
        res = self.session_start(self.hub / "work" / "web" / "gh-2")
        self.assertEqual((res.returncode, res.stdout), (0, ""), res.stderr)

    def myflow_jobs(self, *args, cwd=None):
        cwd = str(cwd or self.hub)
        return subprocess.run([sys.executable, str(LIB / "admin.py"), "jobs", *args], capture_output=True, text=True,
                              cwd=cwd, env={**CLEAN_ENV, "PWD": cwd})

    def test_myflow_jobs(self):
        res = self.myflow_jobs("api")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Jobs of base api run in CI only", res.stdout)
        self.assertIn("no CI config found", res.stdout)            # the base's own checkout has none
        res = self.myflow_jobs(cwd=self.hub / "work" / "api" / "gh-1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("GitHub Actions", res.stdout)                 # the worktree's has
        self.assertIn("run locally", self.myflow_jobs("web").stdout)
        self.assertNotEqual(self.myflow_jobs("nope").returncode, 0)


if __name__ == "__main__":
    unittest.main()
