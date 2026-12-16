"""Shared by every myflow command: the hub (its folder and flow.json), item notes, herdr and Claude's config.

A hub is a folder with a flow.json:

    <hub>/
    ├── flow.json           settings (see DEFAULTS) and per-base options
    ├── CLAUDE.md           imports myflow's HUB.md, then the hub's own rules
    ├── bases/<name>        a git clone owned by the hub (read-only, reset to origin on sync), or a symlink to a
    │                       folder of yours anywhere (linked: never reset; a folder without git hosts talk items only)
    ├── work/<base>/<ID>    one git worktree per code item
    ├── items/<base>/<ID>.md   one note per item; finished ones in items/<base>/done/
    └── mcp/<name>.json     optional MCP configs an item can ask for (note field mcp: <name>)
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import hcapp
import jobs

__version__ = "0.1.0"

FLOW = Path(__file__).resolve().parent.parent       # this myflow install: a clone, or the installed package folder
# The one path hubs point at (skill links, hooks, status line, the CLAUDE.md import): a link to the install in use,
# so an upgrade, a reinstall or a moved clone never leaves a hub pointing at a folder that is gone.
CURRENT = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "myflow" / "current"


def stable_flow(flow=None):
    """The path to link CURRENT to: FLOW, or the same folder through a path that outlives an upgrade when there is
    one (Homebrew's opt/<name> instead of Cellar/<name>/<version>)."""
    flow = Path(flow or FLOW)
    parts = flow.parts
    if "Cellar" in parts and len(parts) > parts.index("Cellar") + 2:
        i = parts.index("Cellar")
        opt = Path(*parts[:i], "opt", parts[i + 1], *parts[i + 3:])
        if opt.exists() and opt.resolve() == flow.resolve():
            return opt
    return flow


def relink(force=True, link=None):
    """Point CURRENT at this install. Without force, only a link that is missing or whose target is gone changes.
    Returns the new target, or None when nothing changed."""
    link = Path(link or CURRENT)
    target = stable_flow()
    if not force and link.exists():
        return None
    if link.is_symlink() and os.readlink(link) == str(target):
        return None
    link.parent.mkdir(parents=True, exist_ok=True)
    tmp = link.with_name(link.name + ".new")
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    tmp.symlink_to(target)
    tmp.replace(link)
    return target


def current_target(link=None):
    """Where CURRENT points (None without a link), and whether that folder is there."""
    link = Path(link or CURRENT)
    if not link.is_symlink():
        return None, False
    return os.readlink(link), link.exists()


def version():
    """myflow's version, and in a clone what `git describe` says."""
    text = f"myflow {__version__}"
    if (FLOW / ".git").exists():
        try:
            desc = subprocess.run(["git", "-C", str(FLOW), "describe", "--tags", "--always", "--dirty"],
                                  capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            desc = ""
        if desc:
            text += f" ({desc})"
    return text
CONFIG_NAME = "flow.json"

DEFAULTS = {
    "name": "hub",                 # label of the hub's own herdr workspace
    "herdr_session": "",           # herdr session to use ("" = herdr's default one)
    "driver": "auto",              # herdr (the herdr server), app (Herdr.app over herdr-core), auto (see Hub.driver)
    "claude_home": "",             # Claude config dir for this hub's sessions ("" = $CLAUDE_CONFIG_DIR or ~/.claude)
    "remote_control_prefix": "",   # name prefix of unnamed Remote Control sessions started under `myflow open`
    "wip_limit": 6,                # active items one person can review properly; work-on warns above it
    "stale_days": 7,               # an item untouched this long is a candidate for wrap-up (or cancel)
    "branch": {"ticket": "feat/{ticket}/{desc}", "adhoc": "feat/ad-hoc/{desc}"},
    "prefixes": {"base": "base:", "work": "work:", "talk": "talk:", "hub": "hub:"},
    "noise": [".husky/_/"],        # untracked paths that never count as pending work
    "jobs": "local",               # where tests and builds run: local (this machine) | ci (CI only); per base too
    "jobs_guard": [],              # more commands the guard blocks in ci bases (lib/jobs.py); per base too
    "bases": {},                   # per base: build_panes, worktree_links, merge ("pr" | "local"), writable, jobs
}
STATE_ORDER = {"blocked": 0, "done": 1, "working": 2, "unknown": 3, "idle": 4}


def find_root(start=None):
    """The hub folder: the nearest flow.json above the working directory (the logical $PWD first, so a symlinked
    base still finds its hub), else $FLOW_HUB. None outside any hub."""
    starts = [Path(start)] if start else [Path(os.environ.get("PWD", ".")), Path.cwd()]
    for s in starts:
        for d in [s, *s.parents]:
            if (d / CONFIG_NAME).is_file():
                return d.resolve()
    env = os.environ.get("FLOW_HUB")
    if env and (Path(env) / CONFIG_NAME).is_file():
        return Path(env).resolve()
    return None


def merged(defaults, own):
    out = dict(defaults)
    for k, v in own.items():
        out[k] = merged(defaults[k], v) if isinstance(v, dict) and isinstance(defaults.get(k), dict) else v
    return out


class Hub:
    def __init__(self, root=None):
        root = root or find_root()
        if not root:
            sys.exit("myflow: not inside a hub (no flow.json above this folder, and $FLOW_HUB is not set). "
                     "Create one with `myflow init <dir>`.")
        self.root = Path(root).resolve()
        self.config = merged(DEFAULTS, json.loads((self.root / CONFIG_NAME).read_text()))
        self.bases, self.work, self.items = self.root / "bases", self.root / "work", self.root / "items"
        self.mcp = self.root / "mcp"
        self.inbox = self.items / "inbox.md"             # every closing, appended by `myflow teardown`
        self.inbox_seen = self.items / ".inbox-seen"     # how many inbox entries a new hub session has been shown
        self.logs = self.items / ".logs"
        self.prefix = self.config["prefixes"]
        self.herdr_cmd = ["herdr"] + (["--session", self.config["herdr_session"]] if self.config["herdr_session"] else [])

    # ---- config ------------------------------------------------------------------------------------------------

    @property
    def claude_home(self):
        home = self.config["claude_home"] or os.environ.get("CLAUDE_CONFIG_DIR") or ""
        return Path(os.path.expanduser(home)) if home else Path.home() / ".claude"

    @property
    def claude_json(self):
        """Claude's global config (trust, projects): inside a custom config dir, else ~/.claude.json."""
        custom = self.config["claude_home"] or os.environ.get("CLAUDE_CONFIG_DIR")
        return Path(os.path.expanduser(custom)) / ".claude.json" if custom else Path.home() / ".claude.json"

    @property
    def transcripts(self):
        return self.claude_home / "projects"

    def base_config(self, name):
        return self.config["bases"].get(name, {})

    def base_path(self, name):
        """The folder a base stands for (a linked base's real folder)."""
        return (self.bases / name).resolve()

    def is_linked(self, name):
        return (self.bases / name).is_symlink()

    def is_git(self, name):
        return (self.base_path(name) / ".git").exists()

    def writable(self, name):
        """Whether sessions may change files in the base itself: by default only a linked folder of yours (an owned
        one is guarded by lib/protect-bases.py, which reads the same setting)."""
        return self.base_config(name).get("writable", self.is_linked(name))

    def jobs_mode(self, name):
        """Where a base's tests and builds run: "ci" (CI only, never on this machine) or "local" (lib/jobs.py)."""
        return jobs.mode(self.config, name)

    def merge_mode(self, name):
        """How an item's branch lands: "pr" (merged on the forge) or "local" (fast-forwarded into the base)."""
        return self.base_config(name).get("merge") or ("pr" if self.github_repo(name) else "local")

    def github_repo(self, name):
        """owner/repo of the base's origin on GitHub, else None."""
        url = out("git", "-C", str(self.base_path(name)), "remote", "get-url", "origin")
        hit = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url)
        return hit.group(1) if hit else None

    def default_branch(self, name):
        """flow.json's `default_branch` for the base (a gitflow repo whose PRs go into develop while origin's HEAD
        is master), else origin's HEAD (`pull` sets it when missing), else a local main or master, else "main"."""
        b = str(self.base_path(name))
        d = self.base_config(name).get("default_branch") \
            or out("git", "-C", b, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").removeprefix("origin/")
        if d:
            return d
        return next((d for d in ("main", "master")
                     if sh("git", "-C", b, "show-ref", "-q", "--verify", f"refs/heads/{d}")[0] == 0), "main")

    def pull(self, name):
        """Bring a base's default branch up to date with origin, before a worktree is cut from it: (ok, message,
        start), start being the ref a new worktree starts from (None when not ok). An owned base is reset to
        origin/<default>. A linked or writable one is yours: its default branch is only fast-forwarded (when checked
        out, by merge --ff-only, which keeps uncommitted changes that don't overlap), never rebased, reset or
        stashed; diverged or blocked, it stays as it is and ok is False. Local commits not on origin go into new
        worktrees only where items land locally (merge: local); a PR starts from origin."""
        if not self.is_git(name):
            return True, f"{name}: not git, nothing to pull", None
        b = str(self.base_path(name))
        git = lambda *args: sh("git", "-C", b, *args)
        if "origin" not in out("git", "-C", b, "remote").split():
            d = self.default_branch(name)
            return True, f"{name}: no origin, start from the local {d}", d
        rc, _, err = git("fetch", "--prune", "-q", "origin")
        if rc:
            return False, f"{name}: fetch from origin failed: {err[:200]}", None
        if git("symbolic-ref", "-q", "refs/remotes/origin/HEAD")[0]:
            git("remote", "set-head", "origin", "--auto")
        d = self.default_branch(name)
        if not self.is_linked(name) and not self.writable(name):
            for step in (("checkout", "-q", d), ("reset", "-q", "--hard", f"origin/{d}"), ("clean", "-fdq")):
                rc, _, err = git(*step)
                if rc:
                    return False, f"{name}: not reset to origin/{d} ({step[0]}): {err[:200]}", None
            return True, f"{name}: {d} reset to origin/{d}", d
        if git("rev-parse", "-q", "--verify", f"refs/remotes/origin/{d}")[0]:
            return True, f"{name}: origin has no {d}, start from the local {d}", d
        counts = out("git", "-C", b, "rev-list", "--left-right", "--count", f"refs/heads/{d}...origin/{d}").split()
        if len(counts) != 2:
            return True, f"{name}: no local {d}, start from origin/{d}", f"origin/{d}"
        ahead, behind = map(int, counts)
        if ahead and behind:
            return False, (f"{name}: {d} and origin/{d} have diverged ({ahead} local, {behind} on origin): "
                           f"rebase or merge {d} yourself, then try again"), None
        if behind:
            if out("git", "-C", b, "branch", "--show-current") == d:
                rc, _, err = git("merge", "--ff-only", "-q", f"origin/{d}")
            else:   # a local fetch only fast-forwards, and refuses a branch checked out in another worktree
                rc, _, err = git("fetch", "-q", ".", f"refs/remotes/origin/{d}:refs/heads/{d}")
            if rc:
                return False, f"{name}: {d} not fast-forwarded to origin/{d} ({behind} behind): {err[:200]}", None
            return True, f"{name}: {d} fast-forwarded {behind} commit(s) from origin/{d}", d
        if not ahead:
            return True, f"{name}: {d} is up to date with origin/{d}", d
        local = f"{name}: {d} is up to date with origin/{d} ({ahead} local commit(s) not on origin, pushed only " \
                "when you say)"
        if self.merge_mode(name) == "local":
            return True, local, d
        return True, f"{local}; items here land as PRs, so start from origin/{d}", f"origin/{d}"

    def base_names(self):
        return sorted(p.name for p in self.bases.iterdir() if p.is_dir() and not p.name.startswith(".")) \
            if self.bases.exists() else []

    # ---- herdr -------------------------------------------------------------------------------------------------

    @property
    def driver(self):
        """What myflow drives: "herdr" (the herdr server and its TUI) or "app" (Herdr.app's window, over herdr-core;
        lib/hcapp.py answers herdr's commands there). flow.json's driver, or with "auto" the one this process runs
        in: a Herdr.app terminal has $HC_TERMINAL_ID and no $HERDR_PANE_ID; anything else (a herdr pane, a plain
        terminal, ssh) gets herdr."""
        d = os.environ.get("MYFLOW_DRIVER") or self.config.get("driver") or "auto"   # set by the night shift's cron
        if d == "auto":
            return "app" if os.environ.get("HC_TERMINAL_ID") and not os.environ.get("HERDR_PANE_ID") else "herdr"
        return d

    @property
    def app(self):
        if not hasattr(self, "_app"):
            self._app = hcapp.App(claude_home=str(self.claude_home) if self.config["claude_home"] else "")
        return self._app

    def my_pane(self):
        """The pane this process runs in, as the driver names it (herdr's pane id, or Herdr.app's terminal address)."""
        return os.environ.get("HC_TERMINAL_ID" if self.driver == "app" else "HERDR_PANE_ID") or None

    def herdr_running(self):
        """`herdr status server` exits 0 even when the server is down: read its status line instead."""
        if self.driver == "app":
            return self.app.running()
        try:
            res = subprocess.run([*self.herdr_cmd, "status", "server"], capture_output=True, text=True)
        except OSError:   # herdr not installed: no server
            return False
        return res.stdout.startswith("status: running")

    def herdr(self, *args):
        res, err = self.herdr_try(*args)
        if err:
            sys.exit(f"herdr {' '.join(args)} failed: {err}")
        return res

    def herdr_try(self, *args):
        """(result, None), or (None, error message)."""
        if self.driver == "app":
            return self.app.call(*args)
        res = subprocess.run([*self.herdr_cmd, *args], capture_output=True, text=True)
        try:
            data = json.loads(res.stdout or res.stderr)
        except json.JSONDecodeError:
            return None, res.stderr.strip() or res.stdout.strip()
        if "error" in data:
            return None, f"{data['error'].get('code', '')}: {data['error']['message']}"
        return data["result"], None

    # ---- Claude ------------------------------------------------------------------------------------------------

    def has_transcript(self, sid):
        return any(self.transcripts.glob(f"*/{sid}.jsonl"))

    def session_title(self, sid):
        """The name a Claude session carries (`--name`, `/rename` or a hook's sessionTitle): the last one in its newest
        transcript."""
        for f in sorted(self.transcripts.glob(f"*/{sid}.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True):
            data = f.read_bytes()
            at = data.rfind(b'"type":"custom-title"')
            if at >= 0:
                start, end = data.rfind(b"\n", 0, at) + 1, data.find(b"\n", at)
                try:
                    return json.loads(data[start:end if end >= 0 else None]).get("customTitle")
                except ValueError:
                    return None
        return None

    def last_transcript(self, path):
        """The id of the newest Claude conversation started in path, if any."""
        found = sorted((self.transcripts / re.sub(r"[^A-Za-z0-9]", "-", str(path))).glob("*.jsonl"),
                       key=lambda f: f.stat().st_mtime)
        return found[-1].stem if found else None

    def trust(self, path):
        """Accept Claude's folder-trust dialog ahead of time, so a session started there by myflow runs (and
        Remote Control connects) without anyone at the keyboard. Claude keys a git worktree's trust on its main
        checkout, so that is the folder trusted. Returns the folder newly trusted, or None."""
        path = Path(path).resolve()
        common = out("git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir")
        if common:
            path = Path(common).parent
        config = self.claude_json
        try:
            data = json.loads(config.read_text())
        except (OSError, json.JSONDecodeError):
            return None   # no Claude config yet (never run with this home): Claude asks once itself
        if any(data.get("projects", {}).get(str(p), {}).get("hasTrustDialogAccepted") for p in [path, *path.parents]):
            return None
        data.setdefault("projects", {}).setdefault(str(path), {})["hasTrustDialogAccepted"] = True
        tmp = config.with_name(config.name + ".myflow")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(config)
        return path


# ---- notes ---------------------------------------------------------------------------------------------------


def read_note(path):
    """The key: value lines of a note's front matter."""
    meta, lines = {}, Path(path).read_text().splitlines()
    if lines[:1] != ["---"]:
        return meta
    for line in lines[1:]:
        if line == "---":
            break
        key, _, value = line.partition(":")
        meta[key.strip()] = value.split(" #")[0].strip()
    return meta


def set_note_field(path, key, value):
    """Set one front-matter field of a note, adding it before the closing --- if missing."""
    lines = Path(path).read_text().splitlines(keepends=True)
    end = next(i for i, line in enumerate(lines[1:], 1) if line.rstrip("\n") == "---")
    for i in range(1, end):
        if lines[i].partition(":")[0].strip() == key:
            lines[i] = f"{key}: {value}\n"
            break
    else:
        lines.insert(end, f"{key}: {value}\n")
    Path(path).write_text("".join(lines))


def write_note(path, meta, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    front = "".join(f"{k}: {v}\n" for k, v in meta.items())
    path.write_text(f"---\n{front}---\n{body}\n")


def worktree_title(branch, fallback):
    """feat/ABC-1/retry-failed-sync -> retry-failed-sync (at most 3 words, ~20 chars, never a ticket ID)."""
    desc = (branch or "").rsplit("/", 1)[-1] or fallback
    desc = re.sub(r"^[A-Za-z]+-\d+[-_]?", "", desc) or "work"
    words = desc.lower().replace("_", "-").split("-")[:3]
    while len(words) > 1 and len("-".join(words)) > 20:
        words.pop()
    return "-".join(words)


def agent_name(label):
    """A label made safe for herdr agent names ([a-z][a-z0-9_-]{0,31})."""
    name = re.sub(r"[^a-z0-9_-]+", "-", label.lower()).strip("-")
    if not name[:1].isalpha():
        name = f"x-{name}"
    return name[:32].rstrip("-")


# ---- commit signing ------------------------------------------------------------------------------------------


def signing_gaps(path):
    """Why commits made in a repo (or its worktrees) would not be signed, from its config alone ([] = they would).
    Read with `git -C`, so includeIf applies. Never a test signature: it could open a passphrase window nobody sees."""
    get = lambda *key: out("git", "-C", str(path), "config", *key)
    gaps = []
    if get("--type=bool", "--get", "commit.gpgsign") != "true":
        gaps.append("commit.gpgsign is not true")
    # GPG finds a key by the committer's email; SSH needs user.signingkey or gpg.ssh.defaultKeyCommand
    if get("--get", "gpg.format") == "ssh" and not get("--get", "user.signingkey") \
            and not get("--get", "gpg.ssh.defaultKeyCommand"):
        gaps.append("gpg.format is ssh but user.signingkey is unset")
    return gaps


def unsigned_commits(repo, base_ref, branch):
    """(unsigned, total) commits in base_ref..branch. Signed means the commit carries a signature header (gpgsig,
    gpgsig-sha256), whatever its key type; not %G?, which says N for an SSH signature when
    gpg.ssh.allowedSignersFile is unset, and would run gpg or ssh to verify."""
    raw = out("git", "-C", str(repo), "-c", "log.showSignature=false", "log", "--no-color", "--pretty=raw", f"{base_ref}..{branch}")
    commits = re.split(r"^commit ", raw, flags=re.M)[1:]       # message lines are indented: never a split
    headers = [c.split("\n\n", 1)[0] for c in commits]
    return sum(not re.search(r"^gpgsig(-sha256)? ", h, re.M) for h in headers), len(commits)


# ---- processes -----------------------------------------------------------------------------------------------


def sh(*cmd, cwd=None):
    """(returncode, stdout, stderr) of a command, never raising."""
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd)
    except FileNotFoundError as e:
        return 127, "", str(e)
    return res.returncode, res.stdout.strip(), res.stderr.strip()


def out(*cmd, cwd=None):
    return sh(*cmd, cwd=cwd)[1]
