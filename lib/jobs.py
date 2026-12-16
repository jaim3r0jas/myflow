"""Where a base's jobs (tests, builds that run tests, lint suites) run: on this machine or in CI only.

flow.json sets it, for the whole hub and per base (the base wins, default local):

    "jobs": "ci",                         // hub default: ci | local
    "jobs_guard": ["just test"],          // more commands the guard blocks in ci bases (hub level and per base)
    "bases": {"api": {"jobs": "local"}}

In a `ci` base agents never run the jobs here: they write the tests, push, watch the CI run in the background and
report it; a red run is fixed and pushed again. This module holds the rule's text (kickoff, SessionStart, `myflow
jobs`), the CI provider detection and its watch commands (doctor too), and the guard's heuristic, which the PreToolUse
hook (lib/protect-bases.py) runs on every Bash command. Standard library only: the hook must start fast.

The guard is a heuristic, not a sandbox: it stops the common mistake (pytest, npm test, go test, make check, ...) in a
ci base's worktrees and folder, and lets everything else through. Anything it cannot parse is allowed.
"""
import fnmatch
import glob
import json
import os
import re
import shlex
import subprocess

MODES = ("local", "ci")
DEFAULT = "local"

# ---- the setting ---------------------------------------------------------------------------------------------


def mode(config, base=None):
    """A base's jobs mode: its own `jobs`, else the hub's, else local. A value that is neither counts as local
    (problems() reports it)."""
    own = ((config.get("bases") or {}).get(base) or {}) if base else {}
    value = own.get("jobs", config.get("jobs", DEFAULT)) if isinstance(own, dict) else config.get("jobs", DEFAULT)
    return value if value in MODES else DEFAULT


def guard_extra(config, base=None):
    """The commands a hub adds to the guard: the hub's `jobs_guard`, then the base's."""
    own = ((config.get("bases") or {}).get(base) or {}) if base else {}
    out = []
    for value in (config.get("jobs_guard"), own.get("jobs_guard") if isinstance(own, dict) else None):
        if isinstance(value, list):
            out += [v for v in value if isinstance(v, str) and v.strip()]
    return out


def problems(config, base=None):
    """What is wrong with the jobs settings (the hub's with base=None, else that base's own)."""
    own = (config.get("bases") or {}).get(base) or {} if base else config
    where = f"bases.{base}." if base else ""
    found = []
    if isinstance(own, dict) and "jobs" in own and own["jobs"] not in MODES:
        found.append(f'{where}jobs is {json.dumps(own["jobs"])}, not "ci" or "local" (read as local)')
    guard = own.get("jobs_guard") if isinstance(own, dict) else None
    if guard is not None and not (isinstance(guard, list) and all(isinstance(g, str) for g in guard)):
        found.append(f"{where}jobs_guard is not a list of commands")
    return found


def load_config(hub):
    try:
        with open(os.path.join(hub, "flow.json")) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def locate(path, env=None):
    """(hub, base) for a path inside a base's worktrees (<hub>/work/<base>/...) or its folder (<hub>/bases/<base>,
    a linked one found by its real folder when $FLOW_HUB names the hub), else None."""
    env = os.environ if env is None else env
    for p in dict.fromkeys((os.path.abspath(path), os.path.realpath(path))):
        parts = p.split(os.sep)
        for i in range(len(parts) - 2, 0, -1):
            if parts[i] in ("work", "bases") and parts[i + 1]:
                hub = os.sep.join(parts[:i]) or os.sep
                if os.path.isfile(os.path.join(hub, "flow.json")):
                    return os.path.realpath(hub), parts[i + 1]
    hub = env.get("FLOW_HUB")
    if hub and os.path.isfile(os.path.join(hub, "flow.json")):
        real, bases = os.path.realpath(path), os.path.join(hub, "bases")
        try:
            names = sorted(os.listdir(bases))
        except OSError:
            return None
        for name in names:
            folder = os.path.realpath(os.path.join(bases, name))
            if real == folder or real.startswith(folder + os.sep):
                return os.path.realpath(hub), name
    return None


# ---- CI providers --------------------------------------------------------------------------------------------

GH_RUNS = [
    "gh run list --branch <branch> --limit 3          # the run your push started: its id",
    "gh run watch <run-id> --exit-status              # in the background; exits non-zero on a red run",
    "gh run view <run-id> --log-failed                # the failing jobs' logs",
]
GLAB = [
    "glab ci status --branch <branch> --live          # in the background, until the pipeline ends",
    "glab ci get --branch <branch>                    # the pipeline's jobs and their status",
    "glab ci trace <job-id>                           # a job's log",
]
# (name, files that mean it, its own watch commands: [] = the forge's commit status, see forge_watch)
PROVIDERS = [
    ("GitHub Actions", [".github/workflows/*.yml", ".github/workflows/*.yaml"], GH_RUNS),
    ("GitLab CI", [".gitlab-ci.yml"], GLAB),
    ("Forgejo Actions", [".forgejo/workflows/*.yml", ".forgejo/workflows/*.yaml"], []),
    ("Gitea Actions", [".gitea/workflows/*.yml", ".gitea/workflows/*.yaml"], []),
    ("Bitbucket Pipelines", ["bitbucket-pipelines.yml"], []),
    ("CircleCI", [".circleci/config.yml", ".circleci/config.yaml"], []),
    ("Azure Pipelines", ["azure-pipelines.yml", "azure-pipelines.yaml", ".azure-pipelines/*.yml"], [
        "az pipelines runs list --branch <branch> --top 3   # the run your push started: its id",
        "az pipelines runs show --id <run-id>               # its status (poll it in the background)",
    ]),
    ("Jenkins", ["Jenkinsfile"], []),
    ("Travis CI", [".travis.yml"], []),
    ("Woodpecker CI", [".woodpecker.yml", ".woodpecker.yaml", ".woodpecker/*.yml", ".woodpecker/*.yaml"], []),
    ("Drone", [".drone.yml"], []),
    ("Buildkite", [".buildkite/pipeline.yml", ".buildkite/pipeline.yaml"], []),
]


def forge(origin):
    """(kind, host, owner/repo) of an origin URL; kind is github, gitlab, bitbucket or forge (any other host:
    Forgejo, Gitea, ...), or None without an origin."""
    m = re.search(r"^(?:[a-z+]+://)?(?:[^@/]+@)?([^/:]+)(?::\d+)?[:/](.+?)(?:\.git)?/?$", (origin or "").strip())
    if not m:
        return None, None, None
    host, repo = m.group(1).lower(), m.group(2)
    if "." not in host:   # a local path (../origin.git), not a forge
        return None, None, None
    kind = "github" if host == "github.com" else "gitlab" if "gitlab" in host else \
        "bitbucket" if host == "bitbucket.org" else "forge"
    return kind, host, repo


def forge_watch(origin):
    """How to follow any CI's result from where the repo is hosted: the commit's or the PR's statuses."""
    kind, host, repo = forge(origin)
    if kind == "github":
        return ["gh pr checks <pr> --watch --fail-fast           # in the background: every check on the PR",
                "gh pr checks <pr>                                # the checks and their links (the logs are there)"]
    if kind == "gitlab":
        return GLAB
    if kind == "bitbucket":
        return [f"curl -s https://api.bitbucket.org/2.0/repositories/{repo}/commit/<sha>/statuses   "
                "# poll in the background until no status is INPROGRESS"]
    if kind == "forge":
        return [f"curl -s https://{host}/api/v1/repos/{repo}/commits/<sha>/status   # poll in the background "
                "until state is not pending (Forgejo/Gitea API; add -H \"Authorization: token $TOKEN\" if private)"]
    return ["the commit's CI status on the forge (no origin: ask the user where CI reports)"]


def detect_ci(path):
    """[(provider, [config files found])] for a checkout, in PROVIDERS order."""
    found = []
    for name, patterns, _ in PROVIDERS:
        files = sorted({os.path.relpath(f, path) for p in patterns for f in glob.glob(os.path.join(path, p))
                        if os.path.isfile(f)})
        if files:
            found.append((name, files))
    return found


def watch_commands(provider, origin):
    own = next((cmds for name, _, cmds in PROVIDERS if name == provider), [])
    if provider == "GitHub Actions" or own:
        return own
    return forge_watch(origin)


def origin_of(path):
    try:
        res = subprocess.run(["git", "-C", str(path), "remote", "get-url", "origin"], capture_output=True, text=True,
                             timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return res.stdout.strip()


def branch_of(path):
    try:
        res = subprocess.run(["git", "-C", str(path), "branch", "--show-current"], capture_output=True, text=True,
                             timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return res.stdout.strip()


def describe(base, jobs_mode, path, origin=None, branch=None):
    """The rule for a base, as the kickoff, the SessionStart context and `myflow jobs` state it."""
    if jobs_mode != "ci":
        return (f"Jobs of base {base} run locally (flow.json \"jobs\": \"local\"): its tests and builds run on this "
                "machine, as its CLAUDE.md says.")
    origin = origin_of(path) if origin is None else origin
    branch = (branch_of(path) if branch is None else branch) or "<branch>"
    lines = [
        f"Jobs of base {base} run in CI only (flow.json \"jobs\": \"ci\"): never run its tests, test runners or "
        "builds that run tests on this machine (a PreToolUse hook blocks the common ones). Write the tests here, "
        "commit and push, then watch the CI run in the background (Bash with run_in_background, or a Monitor) and "
        "report its result in this session: which jobs passed or failed, with the failing logs summed up. A red run "
        "is fixed and pushed again, never worked around. A PR's Verification section cites the CI run, not local "
        "commands.",
    ]
    found = detect_ci(path)
    if not found:
        lines.append("CI: no CI config found in this checkout. Say so in the plan and propose adding one that runs "
                     "the tests" + (f" (origin on {forge(origin)[1]})" if forge(origin)[1] else "") + ".")
        return "\n".join(lines)
    lines.append("CI: " + "; ".join(f"{name} ({', '.join(files)})" for name, files in found)
                 + ". If it does not run the tests this work needs, say so in the plan and propose adding them.")
    seen = set()
    for name, _ in found:
        cmds = [c.replace("<branch>", branch) for c in watch_commands(name, origin)]
        if tuple(cmds) in seen:
            continue
        seen.add(tuple(cmds))
        lines.append(f"Watch ({name}):")
        lines += [f"  {c}" for c in cmds]
    return "\n".join(lines)


def checks(config, base, path, is_git=True):
    """doctor's view of a base's jobs: [(good, text, fix)]."""
    out = [(False, f"base {base}: {p}", "fix flow.json") for p in problems(config, base)]
    jobs_mode = mode(config, base)
    if jobs_mode == "ci" and is_git:
        found = detect_ci(path)
        out.append((bool(found), f"base {base}: jobs run in CI ("
                    + (", ".join(name for name, _ in found) if found else "no CI config found") + ")",
                    "add a CI config that runs its tests, or set its jobs to local"))
    return out


# ---- the guard -----------------------------------------------------------------------------------------------

SEPARATORS = {";", "&&", "||", "|", "&", "(", ")", "|&", ";;", "{", "}"}
PYTHON = re.compile(r"^(python[0-9.]*|py|pypy[0-9.]*)$")
SCRIPT_RUNNERS = {"npm", "pnpm", "yarn", "bun"}
TEST_SCRIPT = re.compile(r"^(test|tests|t|tst|cit|it|install-test|install-ci-test|test[:_-].*)$")
TARGETS = re.compile(r"^(test|tests|check|test[-_:].*|check[-_:].*|unittest|integration-test|e2e)$")
# command (basename) -> the subcommands that run jobs (None: the command itself is a test runner)
RUNNERS = {
    **{c: None for c in ("pytest", "py.test", "tox", "nox", "act", "jest", "vitest", "mocha", "ava", "karma",
                         "rspec", "phpunit", "pest", "ctest", "bats", "nosetests", "trial", "unittest",
                         "cucumber", "behave", "testem", "jasmine", "tap", "nyc", "c8")},
    "go": {"test"}, "cargo": {"test", "nextest", "tarpaulin", "llvm-cov"}, "deno": {"test", "bench"},
    "dotnet": {"test"}, "swift": {"test"}, "mix": {"test"}, "stack": {"test"}, "cabal": {"test"},
    "sbt": {"test", "testonly"}, "lein": {"test"}, "flutter": {"test"}, "dart": {"test"}, "rake": {"test", "spec"},
    "mvn": {"test", "verify", "package", "install", "integration-test", "deploy"},
    "mvnw": {"test", "verify", "package", "install", "integration-test", "deploy"},
    "gradle": {"test", "check", "build", "connectedcheck", "integrationtest"},
    "gradlew": {"test", "check", "build", "connectedcheck", "integrationtest"},
    "playwright": {"test"}, "cypress": {"run"}, "xcodebuild": {"test"}, "zig": {"test"},
}
SCRIPT_LIKE = SCRIPT_RUNNERS | {"pdm", "rye", "hatch", "composer"}   # `<cmd> test` or `<cmd> run test`
SKIP_TESTS = {"-DskipTests", "-DskipTests=true", "-Dmaven.test.skip=true", "-Dmaven.test.skip"}
TARGET_RUNNERS = {"make", "gmake", "just", "task", "ninja"}
# wrappers that run the command after them: name -> how many words after the name to drop before the command
PASS_THROUGH = {"time", "nohup", "command", "exec", "builtin", "xvfb-run", "caffeinate", "chronic"}
FLAG_THEN_CMD = {"env", "nice", "sudo", "doas", "stdbuf", "ionice", "timeout", "unbuffer"}
RUN_SUBCOMMAND = {"uv": "run", "poetry": "run", "pipenv": "run", "pdm": "run", "rye": "run", "conda": "run",
                  "mamba": "run", "micromamba": "run", "bundle": "exec", "pnpm": "exec", "yarn": "exec",
                  "npm": "exec", "pixi": "run", "hatch": "run", "devbox": "run", "nix": "develop"}
VALUE_FLAGS = {"--with", "--python", "-p", "--extra", "--group", "--package", "--directory", "--project",
               "--env-file", "-n", "--name", "--prefix", "-e", "--env", "-C", "--cwd", "-c", "--command",
               "--frozen-lockfile", "-u", "--user", "-k", "--kill-after", "-s", "--signal", "--with-requirements",
               "--workspace", "-w", "--filter", "-F"}


HEREDOC = re.compile(r"<<-?[ \t]*\\?(['\"]?)([A-Za-z_][\w.-]*)\1")


def code_only(command):
    """The command line without what the shell never runs as a command: # comments (to the end of their line) and
    heredoc bodies (up to their delimiter line). Quotes are followed across lines, so a # or << inside them stays."""
    out, i, n, quote, pending = [], 0, len(command), None, []
    while i < n:
        c = command[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < n:
                out.append(command[i:i + 2])
                i += 2
                continue
            quote = None if c == quote else quote
            out.append(c)
            i += 1
        elif c == "\\" and i + 1 < n:
            out.append(command[i:i + 2])
            i += 2
        elif c in "'\"":
            quote = c
            out.append(c)
            i += 1
        elif c == "#" and (i == 0 or command[i - 1] in " \t\n;&|()"):
            end = command.find("\n", i)
            i = n if end < 0 else end
        elif command.startswith("<<<", i):   # a here-string: one word, on this line
            out.append("<<<")
            i += 3
        elif HEREDOC.match(command, i):
            m = HEREDOC.match(command, i)
            pending.append(m.group(2))
            out.append(f"<< {m.group(2)}")
            i = m.end()
        elif c == "\n" and pending:
            out.append(c)
            i += 1
            for delimiter in pending:   # each body in turn, up to its delimiter line
                while i < n:
                    end = command.find("\n", i)
                    line, i = command[i:n if end < 0 else end], n if end < 0 else end + 1
                    if line.strip() == delimiter:
                        break
            pending = []
        else:
            out.append(c)
            i += 1
    return "".join(out)


def tokens_of(command):
    lexer = shlex.shlex(code_only(command).replace("\n", " ; "), posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    lexer.commenters = ""   # code_only dropped the comments; a # inside a word (fix#5) is the word's
    return list(lexer)


def segments(command):
    """The simple commands of a command line, as word lists (redirections dropped)."""
    words, out = [], []
    toks = tokens_of(command)
    i = 0
    while i < len(toks):
        tok = toks[i]
        if tok in SEPARATORS:
            if words:
                out.append(words)
            words = []
        elif set(tok) <= set("<>&|") and ("<" in tok or ">" in tok):
            i += 1   # a redirection and its target
        elif re.match(r"^\d+$", tok) and i + 1 < len(toks) and toks[i + 1][:1] in "<>":
            pass     # the fd of a redirection: 2>&1
        else:
            words.append(tok)
        i += 1
    if words:
        out.append(words)
    return out


def skip_flags(words, start):
    i = start
    while i < len(words) and words[i].startswith("-"):
        i += 2 if words[i] in VALUE_FLAGS and "=" not in words[i] else 1
    return i


def unwrap(words):
    """The command a wrapper runs: `uv run pytest` -> [pytest], `env A=1 timeout 60 go test` -> [go, test],
    `python -m pytest` -> [pytest]. Returns (words, nested command string or None) for `sh -c "..."`."""
    for _ in range(10):
        while words and re.match(r"^[A-Za-z_]\w*=", words[0]):
            words = words[1:]
        if not words:
            return words, None
        cmd = os.path.basename(words[0])
        if cmd in ("sh", "bash", "zsh", "dash", "ksh") and "-c" in words[1:]:
            i = words.index("-c", 1)
            return [], words[i + 1] if i + 1 < len(words) else None
        if cmd in PASS_THROUGH:
            words = words[1:]
        elif cmd in FLAG_THEN_CMD:
            i = skip_flags(words, 1)
            while i < len(words) and re.match(r"^[A-Za-z_]\w*=", words[i]):
                i += 1
            if cmd == "timeout" and i < len(words) and re.match(r"^[\d.]+[smhd]?$", words[i]):
                i += 1
            if cmd == "nice" and i < len(words) and re.match(r"^-?\d+$", words[i]):
                i += 1
            words = words[i:]
        elif cmd in ("npx", "pnpx", "bunx"):
            words = words[skip_flags(words, 1):]
        elif cmd in ("yarn", "pnpm", "npm") and len(words) > 1 and words[1] == "dlx":
            words = words[skip_flags(words, 2):]
        elif cmd in RUN_SUBCOMMAND and len(words) > 1 and words[1] == RUN_SUBCOMMAND[cmd] \
                and not (cmd in ("hatch", "pdm", "rye") and len(words) > 2 and TARGETS.match(words[2].lower())):
            i = skip_flags(words, 2)
            if i < len(words) and words[i] == "--":
                i += 1
            words = words[i:]
        elif PYTHON.match(cmd):
            i = 1
            while i < len(words) and words[i].startswith("-") and words[i] != "-m":
                i += 1
            if i + 1 < len(words) and words[i] == "-m":
                words = words[i + 1:]
            else:
                return words, None
        else:
            return words, None
    return words, None


def runs_jobs(words, extra=()):
    """The job a command line's words start (e.g. "pytest", "npm test"), else None."""
    words, _ = unwrap(list(words))
    if not words:
        return None
    for entry in extra:
        try:
            want = shlex.split(entry)
        except ValueError:
            continue
        if want and len(words) >= len(want) and (words[0] == want[0] or os.path.basename(words[0]) == want[0]
                                                 or fnmatch.fnmatch(words[0], want[0])) \
                and words[1:len(want)] == want[1:]:
            return entry
    cmd = os.path.basename(words[0])
    cmd = re.sub(r"\.(exe|cmd|bat|sh)$", "", cmd)
    rest = words[1:]
    names = [w for w in rest if not w.startswith("-")]
    if cmd in RUNNERS:
        subs = RUNNERS[cmd]
        if subs is None:
            return cmd
        names = [n for n in names if not n.startswith("+")]          # cargo +nightly test
        if cmd in ("mvn", "mvnw") and SKIP_TESTS & set(rest):
            return None
        if cmd in ("gradle", "gradlew") and any(a in ("-x", "--exclude-task") and b in ("test", "check")
                                                for a, b in zip(rest, rest[1:])):
            return None
        if cmd in ("gradle", "gradlew"):
            names = [n for i, n in enumerate(rest) if not n.startswith("-")
                     and not (i and rest[i - 1] in ("-x", "--exclude-task"))]
        hit = next((n for n in names if n.lower() in subs), None) if cmd in ("mvn", "mvnw", "gradle", "gradlew") \
            else (names[0] if names and names[0].lower() in subs else None)
        return f"{cmd} {hit}" if hit else None
    if cmd in TARGET_RUNNERS:
        hit = next((n for n in names if TARGETS.match(n.lower())), None)
        return f"{cmd} {hit}" if hit else None
    if cmd in SCRIPT_LIKE:
        i = skip_flags(words, 1)
        sub = words[i] if i < len(words) else ""
        if sub in ("run", "run-script") and i + 1 < len(words):
            j = skip_flags(words, i + 1)
            script = words[j] if j < len(words) else ""
            return f"{cmd} {sub} {script}" if TEST_SCRIPT.match(script) else None
        if TEST_SCRIPT.match(sub) if cmd in SCRIPT_RUNNERS else sub == "test":
            return f"{cmd} {sub}"
        return None
    if PYTHON.match(cmd):
        script = next((w for w in rest if not w.startswith("-")), "")
        if os.path.basename(script) in ("manage.py", "setup.py", "runtests.py") and \
                (os.path.basename(script) == "runtests.py" or "test" in rest):
            return f"{cmd} {os.path.basename(script)} test"
    return None


def check_command(command, cwd, env=None, _depth=0):
    """None, or why a Bash command runs jobs in a ci base: '<job> in work/<base>' style text and the base."""
    env = os.environ if env is None else env
    try:
        segs = segments(command)
    except ValueError:
        return None
    configs = {}
    for words in segs:
        if words and words[0] in ("cd", "pushd") and len(words) > 1:
            target = os.path.expanduser(words[1].replace("$HOME", env.get("HOME", "~")))
            if "$" not in target:
                cwd = os.path.normpath(os.path.join(cwd, target))
            continue
        inner_words, nested = unwrap(list(words))
        if nested is not None and _depth < 3:
            hit = check_command(nested, cwd, env, _depth + 1)
            if hit:
                return hit
            continue
        if not inner_words:
            continue
        places = [cwd] + [os.path.normpath(os.path.join(cwd, os.path.expanduser(w)))
                          for w in inner_words[1:] if os.sep in w and "$" not in w]
        for place in places:
            where = locate(place, env)
            if not where:
                continue
            hub, base = where
            config = configs.setdefault(hub, load_config(hub))
            if mode(config, base) != "ci":
                continue
            job = runs_jobs(words, guard_extra(config, base))
            if job:
                return job, base
            break   # the first ci place decides; a path argument elsewhere doesn't change the job
    return None
