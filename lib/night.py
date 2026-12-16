"""myflow night: run unattended work sessions through the night (the night-shift skill's mechanical half).

A night shift is a file, items/night/<date>.json: its settings (end time, how many units run at once, the usage
stop, the permission mode) and its units, each a piece of work an agent can finish without the user, with the point
where it stops (STOPS). `start` saves it and installs a cron line that runs `tick` every few minutes; a supervisor
hub session runs `tick` too, on its own loop, and judges what tick flags. tick takes a lock, so both are safe.

  candidates [--base B,...] [--json]   what could run tonight, each with a verdict (ok | plan-only | drop) and why
  start <draft.json>                   save the shift (draft: end, max_parallel, usage_stop, mode, units), install
                                       the cron line, record this pane as the supervisor, then tick
  tick [--dry-run] [--json]            one supervision pass: units done or parked, idle ones nudged, blocked ones
                                       parked (never answered), gone ones resumed once, the next units started;
                                       at the end time, the morning report
  status [--json]                      the shift: units, their state, decisions made on the user's behalf, events
  park <unit> "<reason>"               mark a unit parked (the supervisor's verdict), freeing its slot
  mode [auto|full]                     the permission mode units start with from now on: auto (Claude's auto
                                       mode) or full (bypassPermissions: full autonomy); the night guard holds in both
  stop                                 end the shift now: nothing new starts, the report follows
  report [<date>]                      write (again) the morning report, items/night/<date>.md
  guard                                the PreToolUse hook night units run with (stdin: the hook's JSON)

A unit's agent keeps `## Night` in its item note: `decision: ...` lines for choices it made on the user's behalf,
`blocker: ...` for what needs the user, and last a marker, `night: done|parked|continuing <reason>`.
"""
import contextlib
import datetime
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import flowlib
from flowlib import FLOW, Hub, read_note, set_note_field, write_note

DEFAULTS = {
    "max_parallel": 2,        # units running at once
    "end": "07:30",           # when the shift ends (local time): nothing new starts after it, the report is written
    "tick_minutes": 10,       # how often cron runs tick
    "idle_minutes": 10,       # an idle unit with no marker is nudged after this long without activity
    "stuck_minutes": 45,      # a working unit with no activity this long is flagged; twice this long, parked
    "nudges": 2,              # nudges before an idle unit is parked as stalled
    "usage_stop": 80,         # start nothing new above this share of the 5h usage window (percent)
    "permission_mode": "auto",   # auto | full
    "issue_id": "gh-{n}",     # the item ID of a unit made from GitHub issue n
    "block_patterns": [],     # more regexes that drop a candidate (needs the user), on top of BLOCKERS
}
STOPS = {
    "pr": "a draft PR",
    "ci-fix": "fixes pushed to the existing PR, CI green",
    "plan": "a plan in the note, awaiting approval",
    "notes": "findings in the note",
    "review-draft": "a draft review, never posted",
}
MODES = ("auto", "full")
# Text in an issue, plan or note that means the work needs the user: (regex, why). Matched case-insensitively.
BLOCKERS = [
    (r"\b(bw|op)\s+(get|read|unlock|item|signin|run|inject)\b", "needs a secret manager CLI (bw/op)"),
    (r"\b(1password|bitwarden|hashicorp vault|keychain)\b", "needs a secret manager"),
    (r"\b(secrets?|credentials?|passwords?|api[ _-]?keys?|access tokens?)\b", "needs secrets or credentials"),
    (r"\b(psql|mysql|mariadb|mongosh?|redis-cli|sqlcmd|pg_dump)\b", "needs a database client"),
    (r"\b(query|queries|querying|look up)\b.{0,40}\b(database|db|tables?)\b", "needs to query a database"),
    (r"\b(prod|production|staging)\b.{0,20}\b(db|database|data|server|cluster|env(ironment)?)\b",
     "needs a live environment"),
    (r"\b(log ?in|sign ?in|oauth|sso|2fa|mfa|browser auth\w*)\b", "needs a login or browser auth"),
    (r"\b(deploy|release|publish)\w*\b", "has effects beyond a draft PR (deploy, release, publish)"),
    (r"\b(send|post)\w*\b.{0,30}\b(e-?mail|slack|tweet|announcement)\b", "posts or sends something for the user"),
]
# Text that leaves a decision open: at most a plan tonight
OPEN = [
    (r"\bTBD\b", "has TBDs"),
    (r"\b(decide|undecided|open questions?|option [ab12])\b", "leaves a decision open"),
]
DROP_LABELS = {"needs-user", "question", "discussion", "blocked", "wontfix", "duplicate", "invalid"}
FORCE_LABEL = "night-ok"
FAILED = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}
CRON_TAG = "# myflow-night"
DISALLOWED = "AskUserQuestion,ExitPlanMode"   # tools that stop and wait for the user


def now():
    return datetime.datetime.now().astimezone()


def stamp(t=None):
    return (t or now()).isoformat(timespec="seconds")


def parse(s):
    return datetime.datetime.fromisoformat(s) if s else None


def settings(hub):
    """flow.json's "night" over DEFAULTS."""
    return {**DEFAULTS, **(hub.config.get("night") or {})}


# ---- outside world (patched in tests) -----------------------------------------------------------------------


def gh_json(*args):
    """gh's JSON answer, or None when gh fails."""
    rc, out, _ = flowlib.sh("gh", *args)
    if rc:
        return None
    try:
        return json.loads(out or "null")
    except ValueError:
        return None


def run_sync(hub, *args):
    """myflow sync with these arguments, from the hub root: (returncode, output)."""
    res = subprocess.run([sys.executable, str(FLOW / "lib" / "sync.py"), *args], capture_output=True, text=True,
                         cwd=str(hub.root), env={**os.environ, "FLOW_HUB": str(hub.root)})
    return res.returncode, (res.stdout + res.stderr).strip()


def usage_file():
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "myflow" / "usage.json"


def read_usage(max_age=900):
    """The 5h usage window's percentage, as myflow's status line last saw it; None when unknown or stale."""
    f = usage_file()
    try:
        if time.time() - f.stat().st_mtime > max_age:
            return None
        value = json.loads(f.read_text()).get("five_hour")
        return float(value) if value is not None else None
    except (OSError, ValueError, TypeError):
        return None


def panes(hub):
    """Every pane with its agent's name ({} panes when herdr does not answer)."""
    if not hub.herdr_running():
        return []
    res, err = hub.herdr_try("pane", "list")
    if err:
        return []
    found = res["panes"]
    agents, _ = hub.herdr_try("agent", "list")
    names = {a["pane_id"]: a.get("name") for a in (agents or {}).get("agents", [])}
    for p in found:
        p["name"] = names.get(p["pane_id"])
    return found


def agent_pane(found, name, sid=None):
    return next((p for p in found if p.get("agent") and (p.get("name") == name or (
        sid and (p.get("agent_session") or {}).get("value") == sid))), None)


# ---- notes ----------------------------------------------------------------------------------------------------


def section(text, title):
    """The body of a note's `## <title>` section ('' when missing)."""
    m = re.search(rf"^## {re.escape(title)}\b[^\n]*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return m.group(1).strip() if m else ""


def night_state(text, date=None):
    """(marker, reason, decisions, blockers) from a note's `## Night` section: the last `night: <marker> <reason>`.
    With date, only that shift's block (`### <date>`): an item picked on an earlier night keeps that night's lines."""
    body = section(text, "Night")
    if date:
        m = re.search(rf"^### {re.escape(date)}\b[^\n]*\n(.*?)(?=^### |\Z)", body, re.M | re.S)
        body = m.group(1) if m else ""
    marker, reason = None, ""
    for m in re.finditer(r"^\s*[-*]?\s*night:\s*(done|parked|continuing)\b[\s:,-]*(.*)$", body, re.M | re.I):
        marker, reason = m.group(1).lower(), m.group(2).strip()
    grab = lambda key: [m.group(1).strip() for m in re.finditer(rf"^\s*[-*]?\s*{key}:\s*(.+)$", body, re.M | re.I)]
    return marker, reason, grab("decision"), grab("blocker")


def plan_approved(text):
    """A note's `## Plan` that the user approved: present, and not marked as a proposal under review."""
    plan = section(text, "Plan")
    return bool(plan) and not re.search(r"under review|awaiting (your |the user's )?approval|not approved|"
                                        r"proposal v?\d*,? (under|for) review", plan, re.I)


def active_notes(hub):
    """(path, meta, text) of every active item note."""
    for note in sorted(hub.items.glob("*/*.md")):
        meta = read_note(note)
        if meta.get("item") and meta.get("status", "active") == "active":
            yield note, meta, note.read_text()


def open_night_block(note, date):
    """Give the note a `## Night` section (last in the note) with a fresh `### <date>` block for this shift."""
    text = note.read_text()
    if not re.search(r"^## Night\b", text, re.M):
        text = text.rstrip("\n") + "\n\n## Night\n"
    if not re.search(rf"^### {re.escape(date)}\b", section(text, "Night") + "\n", re.M):
        m = re.search(r"^## Night\b.*?(?=^## |\Z)", text, re.M | re.S)
        end = m.end()
        text = text[:end].rstrip("\n") + f"\n\n### {date}\n" + ("\n" + text[end:] if text[end:] else "")
    note.write_text(text)


# ---- phase 1: candidates --------------------------------------------------------------------------------------


def judge(text, labels=(), assignees=(), me=None, has_ci=True, needs_code=True, extra=()):
    """The verdict on a candidate: ("ok" | "plan-only" | "drop", reasons). Blockers drop it; open decisions, no
    acceptance criteria or no CI to prove the tests make it plan-only; the night-ok label vouches for a candidate
    the patterns would drop (the guard still holds at run time)."""
    labels = {label.lower() for label in labels}
    reasons, verdict = [], "ok"
    hit = sorted(DROP_LABELS & labels)
    if hit:
        return "drop", [f"labelled {', '.join(hit)}"]
    others = [a for a in assignees if a and a != me]
    if others:
        return "drop", [f"assigned to {', '.join(others)}"]
    for pattern, why in [*BLOCKERS, *[(p, f"matches {p}") for p in extra]]:
        m = re.search(pattern, text or "", re.I | re.S)
        if m and why not in reasons:
            reasons.append(f"{why} (\"{' '.join(m.group(0).split())[:40]}\")")
    if reasons:
        if FORCE_LABEL not in labels:
            return "drop", reasons
        reasons = [f"{FORCE_LABEL} overrides: {r}" for r in reasons]
    for pattern, why in OPEN:
        m = re.search(pattern, text or "", re.I)
        if m:
            verdict = "plan-only"
            reasons.append(why)
    criteria = re.findall(r"^\s*[-*] \[[ xX]\] (.+)$", text or "", re.M)
    if any(c.rstrip().endswith("?") for c in criteria):
        verdict = "plan-only"
        reasons.append("a question in its acceptance criteria")
    if not criteria and not re.search(r"acceptance criteria", text or "", re.I):
        verdict = "plan-only"
        reasons.append("no acceptance criteria")
    if needs_code and not has_ci:
        verdict = "plan-only"
        reasons.append("no CI to prove the tests")
    return verdict, reasons


def has_ci(path):
    p = Path(path)
    return any((p / ".github" / "workflows").glob("*.y*ml")) or any(
        (p / f).exists() for f in (".gitlab-ci.yml", ".circleci", "bitbucket-pipelines.yml", ".forgejo", ".gitea"))


def pr_state(repo, branch):
    """The open PR of a branch: {url, number, red, changes} or None."""
    found = gh_json("pr", "list", "-R", repo, "--head", branch, "--state", "open", "--json",
                    "url,number,isDraft,reviewDecision,statusCheckRollup") or []
    if not found:
        return None
    pr = found[0]
    checks = pr.get("statusCheckRollup") or []
    red = any((c.get("conclusion") or c.get("state") or "").upper() in FAILED for c in checks)
    return {"url": pr["url"], "number": pr["number"], "red": red, "draft": pr.get("isDraft"),
            "changes": pr.get("reviewDecision") == "CHANGES_REQUESTED", "checks": checks}


def slug(text, words=6):
    return "-".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split()[:words]) or "work"


def candidates(hub, only=None):
    """Every unit that could run tonight, with its verdict, from active items, their PRs, open issues of the bases on
    GitHub and the CLAUDE.md backlogs."""
    cfg = settings(hub)
    found = panes(hub)
    units, claimed = [], set()
    me = (gh_json("api", "user") or {}).get("login")
    bases = [b for b in hub.base_names() if not only or b in only]
    for note, meta, text in active_notes(hub):
        claimed |= {meta.get("ticket"), meta.get("pr")}
        base, kind = meta.get("repo"), meta.get("kind")
        if base not in bases or kind == "review":
            continue
        unit = {"id": meta["item"], "base": base, "source": "item", "ref": meta.get("ticket") or meta.get("pr") or "",
                "title": text.split("---", 2)[-1].strip().splitlines()[0][:100] if text.count("---") >= 2 else "",
                "note": str(note.relative_to(hub.root)), "label": meta.get("label")}
        pane = agent_pane(found, meta.get("agent"), meta.get("claude_session"))
        state = (pane or {}).get("agent_status")
        if state in ("working", "blocked"):
            units.append({**unit, "verdict": "drop", "stop": "", "reasons": [f"its agent is {state}: you are in it"]})
            continue
        if kind == "talk":
            v, why = judge(text, needs_code=False, extra=cfg["block_patterns"])
            units.append({**unit, "verdict": "drop" if v == "drop" else "ok", "stop": "notes", "reasons": why})
            continue
        repo = hub.github_repo(base)
        pr = pr_state(repo, meta["branch"]) if repo and meta.get("branch") else None
        v, why = judge(text, needs_code=True, has_ci=has_ci(hub.base_path(base)), extra=cfg["block_patterns"])
        if v == "drop":
            units.append({**unit, "verdict": "drop", "stop": "", "reasons": why})
        elif pr and (pr["red"] or pr["changes"]):
            units.append({**unit, "source": "pr", "ref": pr["url"], "verdict": "ok", "stop": "ci-fix",
                          "reasons": ["its PR's CI is red" if pr["red"] else "changes requested on its PR"]})
        elif pr:
            units.append({**unit, "verdict": "drop", "stop": "", "reasons": ["its PR waits on review, CI not red"]})
        elif plan_approved(text):
            units.append({**unit, "verdict": "ok", "stop": "pr", "reasons": ["its plan is approved"]})
        elif section(text, "Plan"):
            units.append({**unit, "verdict": "drop", "stop": "", "reasons": ["its plan awaits your approval"]})
        else:
            units.append({**unit, "verdict": "plan-only", "stop": "plan", "reasons": ["no plan yet"]})
    for base in bases:
        repo = hub.github_repo(base) if hub.is_git(base) else None
        if not repo:
            continue
        issues = gh_json("issue", "list", "-R", repo, "--state", "open", "--limit", "100", "--json",
                         "number,title,body,labels,assignees,url") or []
        ci = has_ci(hub.base_path(base))
        for i in issues:
            if i["url"] in claimed:
                continue
            labels = [label["name"] for label in i.get("labels") or []]
            v, why = judge(f"{i['title']}\n{i.get('body') or ''}", labels, [a["login"] for a in i.get("assignees") or []],
                           me, has_ci=ci, extra=cfg["block_patterns"])
            units.append({"id": cfg["issue_id"].format(n=i["number"]), "base": base, "source": "issue",
                          "ref": i["url"], "title": i["title"][:100], "verdict": v,
                          "stop": "" if v == "drop" else "plan", "approvable": v == "ok", "reasons": why})
    for base in bases:
        backlog = hub.items / base / "claude-md-backlog.md"
        lessons = [line for line in backlog.read_text().splitlines() if line.startswith("- ")] \
            if backlog.exists() and hub.is_git(base) else []
        if lessons:
            units.append({"id": "claude-md", "base": base, "source": "backlog", "ref": str(backlog.relative_to(hub.root)),
                          "title": f"fold {len(lessons)} lesson(s) into CLAUDE.md", "verdict": "ok", "stop": "pr",
                          "reasons": ["docs only"]})
    return units


def print_candidates(units):
    order = {"ok": 0, "plan-only": 1, "drop": 2}
    for u in sorted(units, key=lambda u: order[u["verdict"]]):
        extra = " (plan pre-approvable)" if u.get("approvable") else ""
        print(f"{u['verdict']:<9} {u['id']:<14} {u['base']:<12} {u['source']:<8} {u['stop'] or '-':<8} "
              f"{u['title'][:50]}{extra}")
        for r in u["reasons"]:
            print(f"{'':<10}- {r}")
        if u.get("ref"):
            print(f"{'':<10}  {u['ref']}")


# ---- the shift file -------------------------------------------------------------------------------------------


def night_dir(hub):
    return hub.items / "night"


def load(path):
    return json.loads(Path(path).read_text())


def save(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def shifts(hub):
    """Every shift file, oldest first (not the settings-<mode>.json night units start with)."""
    if not night_dir(hub).exists():
        return []
    return sorted((f for f in night_dir(hub).glob("*.json") if not f.name.startswith("settings")), key=lambda f: f.stem)


def current(hub):
    """(path, data) of the running shift, else (None, None)."""
    for f in reversed(shifts(hub)):
        try:
            data = load(f)
        except ValueError:
            continue
        if data.get("state") == "running":
            return f, data
    return None, None


def shift_by_date(hub, date):
    f = night_dir(hub) / f"{date}.json"
    return (f, load(f)) if f.exists() else (None, None)


def event(data, what, unit=None, detail=""):
    data.setdefault("events", []).append({"at": stamp(), "what": what, "unit": unit, "detail": detail})


def end_time(text, start):
    """The next HH:MM after start (an ISO time is taken as is)."""
    if re.match(r"^\d{1,2}:\d{2}$", text or ""):
        h, m = map(int, text.split(":"))
        end = start.replace(hour=h, minute=m, second=0, microsecond=0)
        return end if end > start else end + datetime.timedelta(days=1)
    return parse(text)


def start(hub, draft_path, my_pane=None):
    """Save a shift from the skill's draft, install the cron line, then the first tick."""
    path, _ = current(hub)
    if path:
        sys.exit(f"a night shift is already running: {path.relative_to(hub.root)} (myflow night stop)")
    draft = load(draft_path)
    cfg = settings(hub)
    t = now()
    data = {
        "date": t.date().isoformat(), "started": stamp(t), "state": "running",
        "end": stamp(end_time(draft.get("end") or cfg["end"], t)),
        "max_parallel": int(draft.get("max_parallel") or cfg["max_parallel"]),
        "usage_stop": float(draft.get("usage_stop") or cfg["usage_stop"]),
        "mode": draft.get("mode") or cfg["permission_mode"],
        "supervisor": my_pane, "units": [], "events": [],
    }
    if data["mode"] not in MODES:
        sys.exit(f"mode must be one of {', '.join(MODES)}")
    for u in draft.get("units", []):
        if u.get("base") not in hub.base_names():
            sys.exit(f"unit {u.get('id')}: no base {u.get('base')}")
        if u.get("stop") not in STOPS:
            sys.exit(f"unit {u.get('id')}: stop must be one of {', '.join(STOPS)}")
        data["units"].append({**{k: u.get(k) for k in ("id", "base", "source", "ref", "title", "stop", "note",
                                                         "label")},
                              "approved": bool(u.get("approved")), "state": "queued", "reason": "", "nudges": 0,
                              "resumed": 0})
    if not data["units"]:
        sys.exit("the draft has no units")
    f = night_dir(hub) / f"{data['date']}.json"
    n = 2
    while f.exists():
        f = night_dir(hub) / f"{data['date']}-{n}.json"
        n += 1
    data["date"] = f.stem
    event(data, "started", detail=f"{len(data['units'])} units, until {data['end']}, {data['max_parallel']} at once, "
                                  f"mode {data['mode']}")
    save(f, data)
    print(f"night shift {data['date']}: {len(data['units'])} units until {data['end'][11:16]}, "
          f"{data['max_parallel']} at once, mode {data['mode']} ({f.relative_to(hub.root)})")
    print(install_cron(hub, cfg["tick_minutes"]))
    return f


# ---- cron -----------------------------------------------------------------------------------------------------


def cron_line(hub, minutes):
    """The crontab line that runs tick for this hub, with what a session of the hub has: its folder, PATH, its
    Claude home and the herdr driver it uses (a cron job has no Herdr.app terminal to tell)."""
    launch = flowlib.CURRENT.parent / "launch"
    myflow = f"bash {shlex.quote(str(launch))}" if launch.exists() else shlex.quote(str(FLOW / "bin" / "myflow"))
    env = {"FLOW_HUB": str(hub.root), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "MYFLOW_DRIVER": hub.driver}
    if hub.config.get("claude_home"):
        env["CLAUDE_CONFIG_DIR"] = str(hub.claude_home)
    exports = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
    log = hub.logs / "night-tick.log"
    return (f"*/{minutes} * * * * cd {shlex.quote(str(hub.root))} && {exports} {myflow} night tick "
            f">> {shlex.quote(str(log))} 2>&1 {CRON_TAG} {hub.root}")


def crontab_lines():
    """The user's crontab lines ([] when there is none), or None when crontab could not be read: then nothing is
    written back, so an error never replaces the user's jobs."""
    rc, out, err = flowlib.sh("crontab", "-l")
    if rc == 0:
        return out.splitlines()
    return [] if "no crontab" in err.lower() else None


def set_crontab(lines):
    text = "\n".join(lines) + "\n" if lines else ""
    res = subprocess.run(["crontab", "-"], input=text, capture_output=True, text=True)
    return res.returncode == 0, res.stderr.strip()


def ours(line, hub):
    return line.rstrip().endswith(f"{CRON_TAG} {hub.root}")


def install_cron(hub, minutes):
    hub.logs.mkdir(parents=True, exist_ok=True)
    have = crontab_lines()
    if have is None:
        return "! crontab could not be read: cron line not installed, only the supervisor ticks"
    lines = [line for line in have if not ours(line, hub)] + [cron_line(hub, minutes)]
    ok, err = set_crontab(lines)
    return f"cron: tick every {minutes} min" if ok else f"! cron line not installed ({err}): only the supervisor ticks"


def remove_cron(hub):
    lines = crontab_lines()
    if lines is None:
        return False
    kept = [line for line in lines if not ours(line, hub)]
    if kept != lines:
        set_crontab(kept)
        return True
    return False


def cron_installed(hub):
    return any(ours(line, hub) for line in crontab_lines() or [])


# ---- phase 3: starting a unit ---------------------------------------------------------------------------------


def unique_label(hub, wanted, mine=None):
    taken = {m.get("label") for n, m, _ in active_notes(hub) if str(n) != str(mine)}
    label, n = wanted, 2
    while label in taken:
        label = f"{wanted[:17]}-{n}"
        n += 1
    return label


def claude_args(hub, meta):
    """The extra Claude flags of a night unit's session (sync's start_claude adds them), while its shift runs."""
    _, data = shift_by_date(hub, meta.get("night", ""))
    if not data or data.get("state") != "running":
        return []
    mode = data.get("mode") or settings(hub)["permission_mode"]
    rules = FLOW / "templates" / "night-rules.md"
    args = ["--settings", str(write_settings(hub, mode)), "--disallowedTools", DISALLOWED,
            "--permission-mode", "bypassPermissions" if mode == "full" else "auto"]
    if rules.exists():
        args += ["--append-system-prompt-file", str(rules)]
    return args


def guard_command():
    launch = flowlib.CURRENT.parent / "launch"
    if launch.exists():
        return f'bash "{launch}" hook night-guard'
    return f'"{sys.executable}" "{FLOW / "lib" / "night.py"}" guard'


def write_settings(hub, mode):
    """items/night/settings-<mode>.json: the night guard as a PreToolUse hook, and in full mode no dialog to accept
    bypassPermissions (it would stop the session before its first turn)."""
    s = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": guard_command()}]}]}}
    if mode == "full":
        s["skipDangerousModePermissionPrompt"] = True
    f = night_dir(hub) / f"settings-{mode}.json"
    if not f.exists() or load(f) != s:
        save(f, s)
    return f


def kickoff(hub, data, unit, meta, path):
    """The prompt a unit's agent starts with: the item, the stopping point and the night rules (a resumed
    conversation keeps the system prompt it began with, so the rules travel here too)."""
    note = hub.root / unit["note"]
    ref = unit.get("ref") or meta.get("ticket") or meta.get("pr") or "no ticket"
    stop = unit["stop"]
    text = stop_text(hub, unit, ref)
    end = parse(data["end"])
    return "\n".join([
        f"[myflow night shift {data['date']}] You are a night-shift unit: the user is away until about "
        f"{end.strftime('%H:%M')} and nobody will answer you tonight.",
        "",
        f"Item: {meta.get('item')} ({ref}). {unit.get('title') or ''}".rstrip(),
        f"Where: base {unit['base']}, {'worktree ' + str(path) if path else 'the base folder'}"
        + (f", branch {meta['branch']}" if meta.get("branch") else "") + f". Item note: {note}.",
        f"The hub's rules ({hub.root}/CLAUDE.md and the HUB.md it imports, its Kickoff extras too) apply; the night "
        "rules below win over them where they differ (no plan approval wait unless your stop says so).",
        "",
        f"Your stopping point ({stop}): {text}",
        "",
        "Night rules:",
        "1. Never ask the user and never wait for an answer. Start with `myflow gh-check`; a failure is a blocker.",
        "2. If anything needs the user (a secret or password: Bitwarden `bw`, 1Password `op`, any vault; a database or "
        "live service; a login or browser auth; a permission or startup dialog; an open product decision), do not "
        "work around it: write `blocker: <what and why>` under `## Night` in the note, then `night: parked <short "
        "reason>` as its last line, and stop.",
        "3. Where you must choose between reasonable options yourself, take the conservative one and record it under "
        "`## Night` as `decision: <what you chose and why>`: the user reviews these in the morning.",
        "4. Land only as a draft PR (or the note, for a plan): never merge, never mark a PR ready, never post comments "
        "or reviews, never release, publish or deploy.",
        "5. When you reach your stopping point, write `night: done <one line on what is ready>` as the last line under "
        "`## Night` and stop. If you end a turn while something you started still runs (a CI run you watch in the "
        "background), write `night: continuing <what you wait on>` first.",
    ])


def stop_text(hub, unit, ref):
    """What a unit does tonight and where it stops."""
    stop, source = unit["stop"], unit["source"]
    plan = ("Write your plan under `## Plan` in the note first (files that change, order, the tests that prove it, "
            "mapped to the acceptance criteria). ")
    land = ("Run the repo CLAUDE.md's checks (tests only where the hub runs them: in a CI-only hub never on this "
            "machine) and `/code-review` on the diff, fixing what is real; push and open a DRAFT PR whose "
            "`Verification` cites the green CI run. You are done when that draft PR has green CI.")
    if stop == "pr":
        if source == "item":
            how = ("Your plan under `## Plan` is approved: continue from where it stands (the plan, git log, git "
                   "status). ")
        elif source == "backlog":
            how = (f"Fold the lessons listed in {hub.root / ref} into the repo's CLAUDE.md, each where it fits and in "
                   "its voice. Do not edit the backlog file: the hub clears it once this lands. ")
        elif unit.get("approved"):
            how = plan + "The user pre-approved this unit tonight: do not wait for approval, implement it. "
        else:
            return stop_text(hub, {**unit, "stop": "plan"}, ref)
        return how + land
    if stop == "ci-fix":
        return (f"The PR {ref} has a red CI or changes requested. Fix them with commits and push until CI is green. "
                "Do not reply on review threads: list what you addressed under `## Night`.")
    if stop == "plan":
        return ("Explore the code and write a plan under `## Plan` in the note, headed `Proposal, awaiting approval`: "
                "files that change, order, the tests that prove it mapped to the acceptance criteria, and the open "
                "questions. No code changes, no commits, no push. You are done when the plan is written.")
    if stop == "notes":
        return "Investigate and write your findings under `## Notes` in the note. No code changes."
    return "Draft the review in the worktree; never post it."


def item_path(hub, base, item, meta):
    return None if meta.get("kind") == "talk" else hub.work / base / item


def start_unit(hub, data, unit, found):
    """Start one unit: (True, msg) started, (None, msg) not now (try again next tick), (False, msg) cannot."""
    cfg = settings(hub)
    if unit.get("note"):   # an existing item: night flags need a fresh start of its Claude
        note = hub.root / unit["note"]
        if not note.exists():
            return False, f"no note {unit['note']}"
        meta = read_note(note)
        item = meta["item"]
        pane = agent_pane(found, meta.get("agent"), meta.get("claude_session"))
        if pane and pane.get("agent_status") in ("working", "blocked"):
            return None, f"its agent is {pane['agent_status']}"
        set_note_field(note, "night", data["date"])
        open_night_block(note, data["date"])
        if pane:
            hub.herdr_try("agent", "prompt", pane["pane_id"], "/exit")
            for _ in range(30):
                time.sleep(1)
                p = next((p for p in panes(hub) if p["pane_id"] == pane["pane_id"]), None)
                if not p or not p.get("agent"):
                    break
            else:
                return None, "its agent did not exit"
    else:
        meta, item, note = create_item(hub, data, unit, cfg)
        if not meta:
            return False, item   # the error
    unit["note"] = str(note.relative_to(hub.root))
    unit["item"], unit["agent"] = f"{meta['repo']}/{item}", meta.get("agent")
    rc, output = run_sync(hub, "--start", unit["item"])
    if "started " not in output and "already running" not in output:
        line = next((ln.strip(" !") for ln in output.splitlines() if ln.lstrip().startswith("!")), output[-200:])
        return False, f"could not start its agent: {line}"
    meta = read_note(note)
    text = kickoff(hub, data, unit, meta, item_path(hub, meta["repo"], item, meta))
    _, err = hub.herdr_try("agent", "prompt", meta["agent"], text)
    if err:
        return False, f"kickoff not sent: {err}"
    return True, f"started {meta['agent']} ({unit['item']}, stop {unit['stop']})"


def create_item(hub, data, unit, cfg):
    """A new code item for an issue or backlog unit, as work-on makes one: (meta, item, note) or (None, error, None)."""
    base = unit["base"]
    item = unit["id"]
    note = hub.items / base / f"{item}.md"
    if note.exists() or (hub.work / base / item).exists():
        return None, f"item {base}/{item} exists already", None
    desc = slug(unit.get("title") or item)
    if unit["source"] == "issue":
        branch = hub.config["branch"]["ticket"].format(ticket=item, desc=desc)
    else:
        branch = hub.config["branch"]["adhoc"].format(desc=f"{item}-{data['date']}")
    label = unique_label(hub, flowlib.worktree_title(desc, item))
    ok, msg, ref = hub.pull(base)
    if not ok:
        return None, msg, None
    path = hub.work / base / item
    rc, _, err = flowlib.sh("git", "-C", str(hub.base_path(base)), "worktree", "add", "-b", branch, str(path), ref)
    if rc:
        return None, f"worktree not created: {err[:200]}", None
    flowlib.sh("git", "-C", str(path), "branch", "--unset-upstream")
    meta = {"item": item, "repo": base, "branch": branch, "label": label, "agent": flowlib.agent_name(label),
            "ticket": unit.get("ref") if unit["source"] == "issue" else "none",
            "created": now().date().isoformat(), "status": "active", "night": data["date"]}
    what = unit.get("title") or item
    write_note(note, meta, f"{what} (night shift {data['date']}, stop: {STOPS[unit['stop']]}).\n\n## Night\n\n"
                           f"### {data['date']}")
    return meta, item, note


# ---- phase 3: tick --------------------------------------------------------------------------------------------


def last_activity(hub, unit, meta):
    """The newest of: its Claude transcript written, its last commit, its note changed (epoch seconds)."""
    stamps = []
    sid = meta.get("claude_session")
    if sid:
        stamps += [f.stat().st_mtime for f in hub.transcripts.glob(f"*/{sid}.jsonl")]
    path = item_path(hub, meta.get("repo", ""), meta.get("item", ""), meta)
    if path and path.exists():
        last = flowlib.out("git", "-C", str(path), "log", "-1", "--format=%ct")
        if last.isdigit():
            stamps.append(int(last))
    note = hub.root / unit["note"]
    if note.exists():
        stamps.append(note.stat().st_mtime)
    return max(stamps) if stamps else None


def park(data, unit, reason, what="parked"):
    unit["state"], unit["reason"], unit["finished"] = "parked", reason, stamp()
    event(data, what, unit["id"], reason)


def screen(hub, agent):
    res, err = hub.herdr_try("agent", "read", agent, "--lines", "40")
    if err or not res:
        return ""
    text = res.get("text") if isinstance(res, dict) else None
    return (text if isinstance(text, str) else json.dumps(res))[-3000:]


@contextlib.contextmanager
def locked(hub, wait=True):
    """The shift lock: every change to a shift file is made under it, after reading the file again. Yields False
    when wait is off and someone else holds it."""
    night_dir(hub).mkdir(parents=True, exist_ok=True)
    with open(night_dir(hub) / ".lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except OSError:
            yield False
            return
        yield True


def tick(hub, dry=False):
    """One supervision pass over the running shift. Returns (actions, flags) for the supervisor."""
    path, data = current(hub)
    if not path:
        return ["no night shift running"], []
    with locked(hub, wait=False) as got:
        if not got:
            return ["another tick is running"], []
        data = load(path)   # read again under the lock
        actions, flags = supervise(hub, data, dry)
        if not dry:
            save(path, data)
        return actions, flags


def supervise(hub, data, dry=False):
    cfg = settings(hub)
    actions, flags = [], []
    found = panes(hub)
    t = time.time()
    say = lambda unit, text: actions.append(f"{unit['id']}: {text}")
    if not found:   # herdr down or unreachable from here (cron): judging now would park every unit as gone
        if not data.get("no_herdr"):
            data["no_herdr"] = stamp()
            event(data, "no herdr", detail="herdr did not answer: nothing judged, nothing started")
        actions = ["herdr did not answer: nothing judged, nothing started"]
        if now() >= parse(data["end"]) and not dry:
            actions += end_shift(hub, data)
        return actions, flags
    data.pop("no_herdr", None)
    if data.get("supervisor") and found and not any(p["pane_id"] == data["supervisor"] and p.get("agent")
                                                     for p in found):
        if not data.get("supervisor_lost"):
            data["supervisor_lost"] = stamp()
            event(data, "supervisor lost", detail=f"no Claude in pane {data['supervisor']}: cron ticks alone")
            actions.append("supervisor session gone: cron ticks alone")
    for unit in [u for u in data["units"] if u["state"] == "running"]:
        note = hub.root / unit["note"]
        if not note.exists():
            park(data, unit, "its note is gone")
            say(unit, "parked: note gone")
            continue
        text, meta = note.read_text(), read_note(note)
        marker, reason, decisions, blockers = night_state(text, data["date"])
        seen = set(unit.get("decisions", []))
        for d in decisions:
            if d not in seen:
                event(data, "decision", unit["id"], d)
                unit.setdefault("decisions", []).append(d)
                say(unit, f"decision: {d[:80]}")
        unit["blockers"] = blockers
        pane = agent_pane(found, meta.get("agent"), meta.get("claude_session"))
        state = (pane or {}).get("agent_status")
        last = last_activity(hub, unit, meta)
        quiet = (t - last) / 60 if last else 0
        if marker == "done":
            unit["state"], unit["reason"], unit["finished"] = "done", reason, stamp()
            event(data, "done", unit["id"], reason)
            say(unit, f"done: {reason}")
        elif marker == "parked":
            park(data, unit, reason or "; ".join(blockers) or "parked by its agent")
            say(unit, f"parked by its agent: {unit['reason']}")
        elif not pane:
            if unit.get("resumed", 0) < 1 and not dry:
                unit["resumed"] = unit.get("resumed", 0) + 1
                rc, output = run_sync(hub, "--start", unit["item"])
                event(data, "resumed", unit["id"], output.splitlines()[-1] if output else "")
                say(unit, "agent gone: resumed")
            else:
                park(data, unit, "its agent is gone (resumed once already)")
                say(unit, "parked: agent gone")
        elif state == "blocked":
            unit["screen"] = screen(hub, meta.get("agent"))
            park(data, unit, "blocked on a prompt or dialog (left unanswered)", what="blocked")
            flags.append({"unit": unit["id"], "kind": "blocked", "screen": unit["screen"]})
            say(unit, "blocked on a prompt: parked, left unanswered")
        elif state in ("idle", "done"):
            if last and unit.get("nudged_at") and last > unit["nudged_at"] + 60:
                unit["nudges"] = 0   # it worked after the last nudge
            wait = cfg["stuck_minutes"] if marker == "continuing" else cfg["idle_minutes"]
            if quiet < wait:
                continue
            if unit.get("nudges", 0) < cfg["nudges"]:
                if not dry:
                    hub.herdr_try("agent", "prompt", meta["agent"], nudge_text(unit))
                unit["nudges"] = unit.get("nudges", 0) + 1
                unit["nudged_at"] = t
                event(data, "nudged", unit["id"], f"idle {int(quiet)} min, no done/parked marker")
                say(unit, f"nudged ({unit['nudges']}/{cfg['nudges']})")
            else:
                park(data, unit, f"stalled: idle after {cfg['nudges']} nudges", what="stalled")
                flags.append({"unit": unit["id"], "kind": "stalled", "screen": screen(hub, meta.get("agent"))})
                say(unit, "parked: stalled")
        elif state == "working" and quiet >= cfg["stuck_minutes"]:
            if quiet >= 2 * cfg["stuck_minutes"]:
                park(data, unit, f"hung: working with no activity for {int(quiet)} min", what="hung")
                say(unit, "parked: hung")
            elif not unit.get("stuck"):
                unit["stuck"] = True
                event(data, "stuck?", unit["id"], f"working, no activity for {int(quiet)} min")
                flags.append({"unit": unit["id"], "kind": "stuck", "screen": screen(hub, meta.get("agent"))})
                say(unit, f"stuck? no activity for {int(quiet)} min")
    for unit in [u for u in data["units"] if u["state"] == "parked" and u.get("note")]:
        note = hub.root / unit["note"]   # a parked unit whose agent went on and finished after all
        if note.exists() and night_state(note.read_text(), data["date"])[0] == "done" and not unit.get("late"):
            unit["late"] = True
            unit["state"], unit["reason"] = "done", night_state(note.read_text(), data["date"])[1]
            event(data, "done (after it was parked)", unit["id"], unit["reason"])
            say(unit, "done after it was parked")
    if now() < parse(data["end"]):
        actions += start_next(hub, data, found, dry)
    elif data["state"] == "running" and not dry:
        actions += end_shift(hub, data)
    return actions, flags


def end_shift(hub, data):
    data["state"] = "reported"
    event(data, "ended")
    out = write_report(hub, data)
    remove_cron(hub)
    fyi(hub, data, out)
    return [f"shift ended: report {out.relative_to(hub.root)}"]


def busy_parked(hub, data, found):
    """Parked units whose agent still works (parked as hung or by the supervisor): they keep their slot."""
    n = 0
    for u in data["units"]:
        if u["state"] == "parked" and u.get("note") and (hub.root / u["note"]).exists():
            meta = read_note(hub.root / u["note"])
            if (agent_pane(found, meta.get("agent"), meta.get("claude_session")) or {}).get("agent_status") == "working":
                n += 1
    return n


def start_next(hub, data, found, dry):
    actions = []
    running = sum(u["state"] == "running" for u in data["units"]) + busy_parked(hub, data, found)
    queued = [u for u in data["units"] if u["state"] == "queued"]
    if not queued or running >= data["max_parallel"]:
        return actions
    usage = read_usage()
    if usage is not None and usage >= data["usage_stop"]:
        if not data.get("usage_hold"):
            data["usage_hold"] = stamp()
            event(data, "usage hold", detail=f"5h usage {usage:.0f}% >= {data['usage_stop']:.0f}%: nothing new starts")
        return [f"usage {usage:.0f}%: nothing new starts"]
    data.pop("usage_hold", None)
    for unit in queued:
        if running >= data["max_parallel"]:
            break
        if dry:
            actions.append(f"{unit['id']}: would start")
            running += 1
            continue
        ok, msg = start_unit(hub, data, unit, found)
        if ok:
            unit["state"], unit["started"] = "running", stamp()
            running += 1
            event(data, "started", unit["id"], msg)
        elif ok is False:
            park(data, unit, msg, what="not started")
        actions.append(f"{unit['id']}: {msg}")
    return actions


def nudge_text(unit):
    return ("[myflow night shift] You stopped without a night marker. Go on toward your stopping point "
            f"({unit['stop']}). If something needs the user, follow the night rules: `blocker: ...` and `night: "
            "parked <reason>` under `## Night` in your note, then stop. If you are done, write `night: done <what is "
            "ready>`. Do not ask questions.")


def fyi(hub, data, report):
    """The morning report's FYI to a free hub session of this hub (idle, not focused, not the supervisor)."""
    try:
        import sync
        s = sync.Sync(hub)
        hubs = s.hub_sessions(hub.base_names())
    except (SystemExit, Exception):
        return None
    counts = summary_counts(data)
    text = (f"[myflow FYI from the night shift] The night shift {data['date']} ended: {counts}. Report: {report}. "
            "No action needed now: acknowledge in one line and do not run any tools.")
    for p in hubs:
        if p.get("agent_status") in ("idle", "done") and not p.get("focused") and p["pane_id"] != data.get("supervisor"):
            if hub.herdr_try("agent", "prompt", p["pane_id"], text)[1] is None:
                return p["pane_id"]
    return None


# ---- status and report ----------------------------------------------------------------------------------------


def summary_counts(data):
    n = {s: sum(u["state"] == s for u in data["units"]) for s in ("running", "done", "parked", "queued")}
    decisions = sum(e["what"] == "decision" for e in data.get("events", []))
    return (f"{n['done']} done, {n['parked']} parked, {n['running']} running, {n['queued']} not started, "
            f"{decisions} decision(s) on your behalf")


def status_line(hub):
    """One line for `myflow status` (and so the hub welcome): the running shift, or the last report of the day."""
    path, data = current(hub)
    if data:
        return f"night    {data['date']} until {data['end'][11:16]}, mode {data['mode']}: {summary_counts(data)}"
    for f in reversed(shifts(hub)):
        try:
            data = load(f)
        except ValueError:
            continue
        if data.get("state") == "reported" and now() - parse(data["end"]) < datetime.timedelta(hours=20):
            return f"night    {data['date']} ended: {summary_counts(data)}; report items/night/{data['date']}.md"
        break
    return ""


def status_json(hub, data):
    """The shift with what a dashboard (a herdr mod) shows: counts, per unit its live state, decisions, events."""
    found = panes(hub)
    units = []
    for u in data["units"]:
        live = None
        if u.get("note") and (hub.root / u["note"]).exists():
            meta = read_note(hub.root / u["note"])
            pane = agent_pane(found, meta.get("agent"), meta.get("claude_session"))
            live = (pane or {}).get("agent_status")
            marker, reason, decisions, blockers = night_state((hub.root / u["note"]).read_text(), data["date"])
            u = {**u, "agent_status": live, "marker": marker, "marker_reason": reason, "blockers": blockers,
                 "decisions": decisions}
        units.append(u)
    counts = {s: sum(u["state"] == s for u in data["units"]) for s in ("queued", "running", "done", "parked")}
    return {**data, "units": units, "counts": counts, "usage_5h": read_usage(),
            "decisions": [e for e in data.get("events", []) if e["what"] == "decision"],
            "cron": cron_installed(hub)}


def print_status(hub, data):
    print(f"night shift {data['date']} ({data['state']}): until {data['end'][11:16]}, {data['max_parallel']} at "
          f"once, mode {data['mode']}, usage stop {data['usage_stop']:.0f}%")
    found = panes(hub)
    for u in data["units"]:
        live = ""
        if u["state"] == "running" and u.get("note") and (hub.root / u["note"]).exists():
            meta = read_note(hub.root / u["note"])
            live = (agent_pane(found, meta.get("agent"), meta.get("claude_session")) or {}).get("agent_status") or "gone"
            live = f" [{live}]"
        print(f"{u['state']:<8} {u['id']:<14} {u['base']:<12} {u['stop']:<8}{live} {u.get('reason') or ''}".rstrip())
    print(summary_counts(data))


def pr_line(hub, unit):
    if not unit.get("note") or not (hub.root / unit["note"]).exists():
        return ""
    meta = read_note(hub.root / unit["note"])
    repo = hub.github_repo(meta.get("repo", "")) if meta.get("repo") in hub.base_names() else None
    if not repo or not meta.get("branch"):
        return ""
    pr = pr_state(repo, meta["branch"])
    if not pr:
        return ""
    checks = pr["checks"]
    ci = "CI red" if pr["red"] else "CI green" if checks and all(
        (c.get("conclusion") or c.get("state") or "").upper() in ("SUCCESS", "NEUTRAL", "SKIPPED") for c in checks) \
        else "CI pending" if checks else "no CI"
    return f"{pr['url']} ({'draft, ' if pr['draft'] else ''}{ci})"


def write_report(hub, data):
    """items/night/<date>.md: what is ready, what waits on the user and why, what did not start, the decisions made
    on the user's behalf, the timeline."""
    lines = [f"# Night shift {data['date']}", "",
             f"{data['started'][:16].replace('T', ' ')} to {data['end'][:16].replace('T', ' ')}, mode {data['mode']}, "
             f"{data['max_parallel']} at once. {summary_counts(data)}.", ""]
    if data.get("supervisor_lost"):
        lines += [f"The supervisor session was gone from {data['supervisor_lost'][11:16]}: cron ticked alone.", ""]
    groups = [("Ready for you", "done"), ("Waiting on you", "parked"), ("Still running", "running"),
              ("Not started", "queued")]
    for title, state in groups:
        units = [u for u in data["units"] if u["state"] == state]
        if not units:
            continue
        lines += [f"## {title}", ""]
        for u in units:
            pr = pr_line(hub, u) if state in ("done", "running", "parked") else ""
            lines.append(f"- **{u['id']}** ({u['base']}, {STOPS[u['stop']]}): {u.get('title') or ''}".rstrip())
            if u.get("reason"):
                lines.append(f"  - {u['reason']}")
            if pr:
                lines.append(f"  - PR: {pr}")
            for b in u.get("blockers") or []:
                lines.append(f"  - blocker: {b}")
            if u.get("note"):
                lines.append(f"  - note: {u['note']}")
            if u.get("screen"):
                tail = "\n".join(u["screen"].strip().splitlines()[-15:])
                lines += ["  - its screen when parked:", "", "    ```", *[f"    {s}" for s in tail.splitlines()],
                          "    ```"]
        lines.append("")
    decisions = [e for e in data.get("events", []) if e["what"] == "decision"]
    if decisions:
        lines += ["## Decisions made on your behalf", ""]
        lines += [f"- {e['unit']}: {e['detail']}" for e in decisions]
        lines.append("")
    lines += ["## Timeline", ""]
    lines += [f"- {e['at'][11:16]} {e['what']}{' ' + e['unit'] if e.get('unit') else ''}"
              f"{': ' + e['detail'] if e.get('detail') else ''}" for e in data.get("events", [])]
    out = night_dir(hub) / f"{data['date']}.md"
    out.write_text("\n".join(lines) + "\n")
    return out


# ---- the guard ------------------------------------------------------------------------------------------------

# Commands that need the user: (first word, second word or None for any, why)
GUARDED = [
    ("bw", None, "Bitwarden CLI"), ("op", None, "1Password CLI"), ("vault", None, "a secrets vault"),
    ("security", "find-generic-password", "the keychain"), ("security", "find-internet-password", "the keychain"),
    ("psql", None, "a database"), ("mysql", None, "a database"), ("mariadb", None, "a database"),
    ("mongo", None, "a database"), ("mongosh", None, "a database"), ("redis-cli", None, "a database"),
    ("sqlcmd", None, "a database"), ("pg_dump", None, "a database"), ("kubectl", None, "a live cluster"),
    ("gh", "auth", "a GitHub login"), ("gcloud", "auth", "a cloud login"), ("aws", "sso", "a cloud login"),
    ("aws", "configure", "a cloud login"), ("az", "login", "a cloud login"), ("docker", "login", "a registry login"),
    ("npm", "login", "a registry login"), ("npm", "publish", "a release"), ("twine", "upload", "a release"),
    ("open", None, "a browser"), ("xdg-open", None, "a browser"), ("ssh", None, "a remote host"),
    ("scp", None, "a remote host"), ("gh", "release", "a release"),
]
GH_LOGIN = {"login", "refresh", "logout", "switch", None}
WRAPPERS = {"sudo", "env", "command", "exec", "nohup", "time", "timeout", "npx", "uvx"}


def without_heredocs(command):
    """The command with heredoc bodies taken out (their text is data, not commands)."""
    lines, out, delim = command.split("\n"), [], None
    for line in lines:
        if delim:
            if line.strip() == delim:
                delim = None
            continue
        out.append(line)
        m = re.search(r"<<-?\s*['\"]?(\w+)['\"]?", line)
        if m:
            delim = m.group(1)
    return "\n".join(out)


def substitutions(text):
    """The commands inside $(...) and backticks, also within double quotes, nested ones too."""
    found = re.findall(r"`([^`]*)`", text)
    for i, c in enumerate(text):
        if text.startswith("$(", i):
            depth, j = 0, i + 1
            while j < len(text):
                depth += {"(": 1, ")": -1}.get(text[j], 0)
                if depth == 0:
                    break
                j += 1
            found.append(text[i + 2:j])
    return found


def segments(command):
    """The simple commands of a shell line, as word lists (quotes kept together, comments dropped line by line,
    command substitutions checked as commands of their own)."""
    lines = [re.sub(r"(^|\s)#.*$", "", line) for line in without_heredocs(command or "").split("\n")]
    text = " ; ".join(lines)
    for inner in substitutions(text):
        yield from segments(inner)
    text = text.replace("`", " ; ")
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        tokens = list(lex)
    except ValueError:
        tokens = re.split(r"\s+", text)
    words = []
    for tok in tokens:
        if tok and all(c in "();<>|&" for c in tok):
            if words:
                yield words
            words = []
        else:
            words.append(tok)
    if words:
        yield words


def guard_verdict(command):
    """Why a Bash command needs the user (None: it does not). Heuristic: each simple command's first words."""
    for words in segments(command):
        while words and (re.match(r"^\w+=", words[0]) or words[0] in WRAPPERS or re.match(r"^-|^\d+[smh]?$", words[0])):
            words = words[1:]
        if len(words) >= 2 and words[0] == "uv" and words[1] == "run":
            words = words[2:]
        if not words:
            continue
        first = os.path.basename(words[0])
        second = words[1] if len(words) > 1 else None
        third = words[2] if len(words) > 2 else None
        if first == "gh" and second == "auth" and third not in GH_LOGIN:   # status, token, setup-git: no login
            continue
        for cmd, sub, why in GUARDED:
            if first == cmd and (sub is None or second == sub):
                return f"{first}{' ' + second if sub else ''}: {why}"
    return None


def guard():
    """PreToolUse hook of night units: deny what would need the user, with the way out (park)."""
    try:
        event_ = json.load(sys.stdin)
        reason = guard_verdict((event_.get("tool_input") or {}).get("command", "")) \
            if event_.get("tool_name") == "Bash" else None
    except Exception:
        return   # fail open: the guard is a heuristic, never a reason a session breaks
    if reason:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                f"Blocked by the night guard ({reason}): this needs the user, who is away. Do not work around it: "
                "write `blocker: <what and why>` under `## Night` in your item note, then `night: parked <reason>`, "
                "and stop."),
        }}))


# ---- CLI ------------------------------------------------------------------------------------------------------


def main():
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return
    cmd, rest = args[0], args[1:]
    as_json = "--json" in rest
    rest = [a for a in rest if a != "--json"]
    if cmd == "guard":
        guard()
        return
    hub = Hub()
    if cmd == "candidates":
        only = rest[rest.index("--base") + 1].split(",") if "--base" in rest[:-1] else None
        units = candidates(hub, only)
        print(json.dumps(units, indent=2)) if as_json else print_candidates(units)
    elif cmd == "start":
        if not rest:
            sys.exit("usage: myflow night start <draft.json>")
        start(hub, rest[0], my_pane=hub.my_pane())
        actions, _ = tick(hub)
        print("\n".join(actions))
    elif cmd == "tick":
        actions, flags = tick(hub, dry="--dry-run" in rest)
        if as_json:
            print(json.dumps({"at": stamp(), "actions": actions, "flags": flags,
                              "state": (current(hub)[1] or {}).get("state", "none")}, indent=2))
        else:
            print(f"{stamp()} " + ("; ".join(actions) or "nothing to do"))
            for f in flags:
                print(f"  flag {f['kind']} {f['unit']}")
    elif cmd in ("status", "report", "stop", "park", "mode"):
        path, data = current(hub)
        if cmd in ("status", "report") and (rest or not path):   # a date given, or the last shift
            found = [f for f in shifts(hub) if not rest or f.stem == rest[0]]
            path, data = (found[-1], load(found[-1])) if found else (None, None)
        if not data:
            if cmd == "mode" and not rest:
                print(settings(hub)["permission_mode"])
                return
            sys.exit("no night shift" + (" running" if cmd in ("stop", "park", "mode") else ""))
        if cmd == "status":
            print(json.dumps(status_json(hub, data), indent=2)) if as_json else print_status(hub, data)
        elif cmd == "report":
            print(write_report(hub, data))
        elif cmd == "stop":
            with locked(hub):
                data = load(path)
                data["end"] = stamp()
                event(data, "stopped")
                save(path, data)
            actions, _ = tick(hub)
            print("\n".join(actions))
        elif cmd == "park":
            if len(rest) < 2:
                sys.exit('usage: myflow night park <unit> "<reason>"')
            with locked(hub):
                data = load(path)
                unit = next((u for u in data["units"] if rest[0] in (u["id"], u.get("label"), u.get("agent"))), None)
                if not unit:
                    sys.exit(f"no unit {rest[0]} in the shift")
                park(data, unit, rest[1])
                save(path, data)
            print(f"{unit['id']}: parked ({rest[1]})")
        elif cmd == "mode":
            if not rest:
                print(data["mode"])
                return
            if rest[0] not in MODES:
                sys.exit(f"usage: myflow night mode [{'|'.join(MODES)}]")
            with locked(hub):
                data = load(path)
                data["mode"] = rest[0]
                event(data, "mode", detail=f"{rest[0]} for units started from now on")
                save(path, data)
            print(f"mode {rest[0]}: units started from now on (running ones keep theirs)")
    else:
        sys.exit(f"myflow night: unknown command {cmd} (myflow night --help)")


if __name__ == "__main__":
    main()
