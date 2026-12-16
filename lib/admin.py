"""myflow admin commands: init, install, doctor, root, env, repo, trust, jobs."""
import json
import os
import re
import shutil
import sys
from pathlib import Path

import flowlib
import hcapp
import jobs
from flowlib import CURRENT, FLOW, Hub

SKILLS = ["work-on", "wrap-up", "review", "night-shift"]
# Everything a hub keeps points through CURRENT (a link to the install in use), never into an install itself
# Hooks and the status line start from LAUNCH, a copy of lib/launch.sh kept next to CURRENT: it outlives any install
# and heals CURRENT, so an upgrade can't silence the base guard
LAUNCH = CURRENT.parent / "launch"
PROTECT = f'bash "{LAUNCH}" hook protect-bases'
SESSION_START = f'bash "{LAUNCH}" hook session-start'
STATUSLINE = {"type": "command", "command": f'bash "{LAUNCH}" statusline', "refreshInterval": 1}
IMPORT_LINE = re.compile(r"^@(\S+)/HUB\.md[ \t]*$", re.M)


def tilde(path):
    """path as ~/... when it is under the home folder (how a hub's CLAUDE.md imports HUB.md)."""
    try:
        return "~/" + str(Path(path).relative_to(Path.home()))
    except ValueError:
        return str(path)


def hub_import():
    """The line a hub's CLAUDE.md imports the rules with."""
    return f"@{tilde(CURRENT)}/HUB.md"


def is_our_hub_md(folder):
    """An imported <folder>/HUB.md that is myflow's (or theflow's) rules: its first line says so, or it is gone and
    the folder is named like an install."""
    path = Path(os.path.expanduser(folder)) / "HUB.md"
    try:
        with path.open() as f:
            return f.readline().startswith(("# myflow hub rules", "# theflow hub rules"))
    except OSError:
        return re.search(r"(my|the)flow", folder) is not None


def stale_imports(text):
    """Lines of a hub's CLAUDE.md importing myflow's (or theflow's) HUB.md from anywhere but CURRENT."""
    ok = {hub_import(), f"@{CURRENT}/HUB.md"}
    return [m.group(0).strip() for m in IMPORT_LINE.finditer(text)
            if m.group(0).strip() not in ok and is_our_hub_md(m.group(1))]


def load_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".myflow")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def has_hook(settings, event, command):
    return any(h.get("command") == command for m in settings.get("hooks", {}).get(event, []) for h in m.get("hooks", []))


def add_hook(settings, event, matcher, command):
    if has_hook(settings, event, command):
        return False
    settings.setdefault("hooks", {}).setdefault(event, []).append(
        {"matcher": matcher, "hooks": [{"type": "command", "command": command}]})
    return True


def remove_hooks(settings, event, is_ours):
    """Drop the event's hooks whose command is_ours, and any group or event they leave empty. True if one went."""
    groups, kept, removed = settings.get("hooks", {}).get(event, []), [], False
    for m in groups:
        hooks = [h for h in m.get("hooks", []) if not is_ours(h.get("command", ""))]
        if len(hooks) == len(m.get("hooks", [])):
            kept.append(m)   # none of ours: kept as it is, even a group without hooks
            continue
        removed = True
        if hooks:
            kept.append({**m, "hooks": hooks})
    if not removed:
        return False
    if kept:
        settings["hooks"][event] = kept
    else:
        del settings["hooks"][event]
        if not settings["hooks"]:
            del settings["hooks"]
    return True


def is_our_hook(command, kind):
    """Our `hook <kind>`: through a launcher (bash ".../myflow/launch"), or straight into an install: this one, one
    that moved, or theflow's (myflow's former name, bin/theflow)."""
    return bool(re.fullmatch(r'(bash "[^"]*/myflow/launch"|"[^"]*/bin/(myflow|theflow)") hook ' + re.escape(kind),
                             command or ""))


def is_our_session_start(command):
    return is_our_hook(command, "session-start")


def is_our_protect(command):
    return is_our_hook(command, "protect-bases")


def stale_hooks(settings, event, command, is_ours):
    """Commands of ours for event other than command: a moved install's, or theflow's."""
    return [h.get("command") for m in settings.get("hooks", {}).get(event, []) for h in m.get("hooks", [])
            if is_ours(h.get("command", "")) and h.get("command") != command]


def set_hook(settings, event, matcher, command, is_ours):
    """Our hook for event, once: any of ours with another command (a moved install, theflow's) is replaced.
    '+' when added, '~' when it replaced one, '' when it was there already."""
    if has_hook(settings, event, command) and not stale_hooks(settings, event, command, is_ours):
        return ""
    replaced = bool(stale_hooks(settings, event, command, is_ours))
    remove_hooks(settings, event, is_ours)
    add_hook(settings, event, matcher, command)
    return "~" if replaced else "+"


def is_our_status_line(status_line):
    """A statusLine of ours: through a launcher, or some install's lib/statusline.sh (this one, one that moved)."""
    command = status_line.get("command", "") if isinstance(status_line, dict) else ""
    return bool(re.fullmatch(r'bash "[^"]*(/myflow/launch" statusline|/lib/statusline\.sh")', command))


def write_launcher():
    """The launcher hooks and the status line start from, next to CURRENT (from this install's lib/launch.sh).
    '+' written, '~' updated, '' as it was."""
    path = flowlib.CURRENT.parent / "launch"
    text = (FLOW / "lib" / "launch.sh").read_text()
    old = path.read_text() if path.exists() else None
    if old == text:
        return ""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return "~" if old is not None else "+"


def init(args):
    """myflow init <dir> [--name <name>] [--claude-home <dir>] [--herdr-session <name>] [--no-install]: create a hub
    (or complete one), then run `myflow install` in it."""
    if not args or args[0].startswith("-"):
        sys.exit("usage: myflow init <dir> [--name <hub name>] [--claude-home <dir>] [--herdr-session <name>] "
                 "[--no-install]")
    root = Path(args[0]).expanduser().absolute()
    opt = lambda flag, default="": args[args.index(flag) + 1] if flag in args[:-1] else default
    name = opt("--name", root.name)
    for d in ("bases", "work", "items"):
        (root / d).mkdir(parents=True, exist_ok=True)
    config = root / "flow.json"
    if not config.exists():
        own = {"name": name, "claude_home": opt("--claude-home"), "herdr_session": opt("--herdr-session")}
        save_json(config, {**{k: v for k, v in own.items() if v}, "bases": {}})
        print(f"+ {config}")
    name = json.loads(config.read_text()).get("name", name)
    claude_md = root / "CLAUDE.md"
    if not claude_md.exists():
        text = (FLOW / "templates" / "CLAUDE.md").read_text().replace("{{name}}", name).replace("{{flow}}", tilde(CURRENT))
        claude_md.write_text(text)
        print(f"+ {claude_md} (fill in its own sections)")
    else:
        print(f"= {claude_md} kept: make sure it imports {hub_import()}")
    hub = Hub(root)
    trusted = hub.trust(root)
    if trusted:
        print(f"+ trusted {trusted} for Claude")
    if "--no-install" in args:
        print(f"Skipped the install: run `myflow install` in {root} to link the skills, the base guard, the hub "
              f"welcome hook and the status line into {hub.claude_home}.")
    else:
        install([], hub)
    print(f"\nNext: add bases (git clone <url> {root}/bases/<name>, or ln -s <your folder> {root}/bases/<name>),"
          f"\nthen `myflow open` from {root} and start Claude in its hub workspace.")


def install(args, hub=None):
    """myflow install: link the skills, the base guard, the SessionStart hook and (unless it has one) the status line
    into this hub's Claude home, myflow onto PATH. The hook runs for every session there and greets only hub
    sessions (lib/session-start.py); a copy left in the hub's own .claude/settings.json (older myflow) is removed,
    so the hub root never greets twice."""
    hub = hub or Hub()
    target = flowlib.relink(force="--relink" in args)
    if target:
        print(f"~ {flowlib.CURRENT} -> {target} (the myflow every hub on this machine uses)")
    else:
        now, _ = flowlib.current_target()
        if now and Path(now).resolve() != FLOW.resolve():
            print(f"= {flowlib.CURRENT} stays on {now}, the myflow every hub on this machine uses (this one is "
                  f"{FLOW}: `myflow install --relink` to switch all of them to it)")
    mark = write_launcher()
    if mark:
        print(f"{mark} {flowlib.CURRENT.parent / 'launch'} (hooks and the status line start there)")
    home = hub.claude_home
    skills = home / "skills"
    skills.mkdir(parents=True, exist_ok=True)
    for name in SKILLS:
        link, target = skills / name, CURRENT / "skills" / name
        if link.is_symlink():
            if os.readlink(link) == str(target):
                continue
            print(f"~ {link} pointed to {os.readlink(link)}; now {target}")
            link.unlink()
        elif link.exists():
            print(f"! {link} is a folder of its own: left alone (move it away to use myflow's {name})")
            continue
        else:
            print(f"+ skill {name} -> {link}")
        link.symlink_to(target)
    settings_path = home / "settings.json"
    settings = load_json(settings_path)
    changed = False
    for event, matcher, command, is_ours, what in (
            ("PreToolUse", "Bash|Edit|Write|MultiEdit|NotebookEdit", PROTECT, is_our_protect, "PreToolUse base guard"),
            ("SessionStart", "startup|clear", SESSION_START, is_our_session_start, "SessionStart hook")):
        mark = set_hook(settings, event, matcher, command, is_ours)
        if mark:
            changed = True
            print(f"{mark} {what} in {settings_path}" + (f": now {command}" if mark == "~" else ""))
    hub_settings_path = hub.root / ".claude" / "settings.json"
    hub_settings = load_json(hub_settings_path)
    if hub_settings_path != settings_path and remove_hooks(hub_settings, "SessionStart", is_our_session_start):
        save_json(hub_settings_path, hub_settings)
        print(f"- SessionStart hook in {hub_settings_path} (now in {settings_path})")
    own = settings.get("statusLine")
    if not own:
        settings["statusLine"] = STATUSLINE
        changed = True
        print(f"+ status line in {settings_path}")
    elif is_our_status_line(own):
        # myflow's line from this or another checkout: point it here, keep what was tuned (refreshInterval, padding)
        updated = {**STATUSLINE, **own, "command": STATUSLINE["command"]}
        if updated != own:
            settings["statusLine"] = updated
            changed = True
            print(f"~ status line in {settings_path}: now {STATUSLINE['command']}")
    else:
        print(f"= {settings_path} has a statusLine of its own: left alone (myflow's: {STATUSLINE['command']})")
    if changed:
        save_json(settings_path, settings)
    claude_md = Path(hub.root) / "CLAUDE.md"
    old = stale_imports(claude_md.read_text()) if claude_md.exists() else []
    if old:
        text = claude_md.read_text()
        for line in old:
            text = re.sub(rf"^{re.escape(line)}[ \t]*$", lambda _: hub_import(), text, flags=re.M)
        claude_md.write_text(text)
        print(f"~ {claude_md}: imports {hub_import()} (was {', '.join(old)})")
    bin_dir = Path.home() / ".local" / "bin"
    exe = bin_dir / "myflow"
    target = CURRENT / "bin" / "myflow"
    if exe.is_symlink() and not exe.exists() and os.readlink(exe) != str(target):
        # a link whose target is gone (a clone moved after it was linked): `which` skips it, `exists()` follows it
        old = os.readlink(exe)
        exe.unlink()
        exe.symlink_to(target)
        print(f"~ {exe} pointed to {old}, which is gone; now {target}")
    elif not shutil.which("myflow") and not exe.is_symlink() and not exe.exists():
        bin_dir.mkdir(parents=True, exist_ok=True)
        exe.symlink_to(target)
        print(f"+ {exe}" + ("" if str(bin_dir) in os.environ.get("PATH", "").split(":") else
                            f" (add {bin_dir} to PATH)"))


def doctor(args):
    """myflow doctor: what this hub needs, and what is missing."""
    ok = True

    def check(good, text, fix=""):
        nonlocal ok
        ok &= bool(good)
        print(f"{'ok ' if good else 'NO '} {text}" + ("" if good or not fix else f"  -> {fix}"))

    root = flowlib.find_root()
    hub = Hub(root) if root else None
    app = bool(hub) and hub.driver == "app"
    for tool, why in (("git", ""), ("herdr", "https://herdr.dev"), ("claude", "Claude Code"), ("gh", "GitHub CLI"),
                      ("jq", ""), ("lsof", "")):
        if not (app and tool == "herdr"):
            check(shutil.which(tool), f"{tool} on PATH", why)
    if app:
        check(Path(hcapp.hc_path()).exists(), f"hc at {hcapp.hc_path()}", "herdr-core, Herdr.app's terminals")
    if not shutil.which("docker"):
        print("--  docker not on PATH (optional: only for items that start compose stacks)")
    check(sys.version_info >= (3, 9), f"python {sys.version.split()[0]} (3.9+)")
    check(shutil.which("myflow"), "myflow on PATH", "myflow install")
    check(root, f"inside a hub ({root})" if root else "inside a hub", "cd into one, or myflow init <dir>")
    if not root:
        sys.exit(1)
    launcher = flowlib.CURRENT.parent / "launch"
    check(launcher.exists() and launcher.read_text() == (FLOW / "lib" / "launch.sh").read_text(),
          f"{launcher} (hooks and the status line start there)", "myflow install")
    target, there = flowlib.current_target()
    check(there, f"{CURRENT} -> {target}" if target else f"{CURRENT} (the link hubs point through)",
          "myflow install")
    if there and Path(target).resolve() != FLOW.resolve():
        print(f"--  {CURRENT} points to {target}, not to this myflow ({FLOW}): `myflow install --relink` with the one "
              "you want")
    home = hub.claude_home
    for name in SKILLS:
        link = home / "skills" / name
        check(link.is_symlink() and os.readlink(link) == str(CURRENT / "skills" / name) and link.exists(),
              f"skill {name} linked in {home / 'skills'}"
              + (f" (now to {os.readlink(link)})" if link.is_symlink() and os.readlink(link) != str(
                  CURRENT / "skills" / name) else ""), "myflow install")
    settings = load_json(home / "settings.json")
    stale = stale_hooks(settings, "PreToolUse", PROTECT, is_our_protect)
    check(has_hook(settings, "PreToolUse", PROTECT) and not stale,
          "base guard hook" + "".join(f" (also an old one: {c})" for c in stale), "myflow install")
    status_line = settings.get("statusLine")
    if is_our_status_line(status_line):
        check(status_line["command"] == STATUSLINE["command"], "myflow's status line", "myflow install")
    elif status_line:
        print(f"--  a status line of your own (for myflow's: remove statusLine from {home / 'settings.json'}, "
              "then myflow install)")
    else:
        print("--  no status line (myflow install sets myflow's)")
    stale = stale_hooks(settings, "SessionStart", SESSION_START, is_our_session_start)
    check(has_hook(settings, "SessionStart", SESSION_START) and not stale,
          "SessionStart hook (the hub welcome)" + "".join(f" (also an old one: {c})" for c in stale), "myflow install")
    hub_settings = root / ".claude" / "settings.json"
    check(hub_settings == home / "settings.json"
          or not remove_hooks(load_json(hub_settings), "SessionStart", is_our_session_start),
          f"no SessionStart hook left in {hub_settings} (the hub root would greet twice)", "myflow install")
    claude_md = root / "CLAUDE.md"
    text = claude_md.read_text() if claude_md.exists() else ""
    old = stale_imports(text)
    lines = {m.group(0).strip() for m in IMPORT_LINE.finditer(text)}
    check(lines & {hub_import(), f"@{CURRENT}/HUB.md"} and not old,
          "CLAUDE.md imports myflow's HUB.md" + (f" (from elsewhere: {', '.join(old)})" if old else ""),
          "myflow install" if old else f"add the line {hub_import()}")
    if hub.driver == "app":
        check(hub.herdr_running(), "herdr-core running (driving Herdr.app: this runs in one of its terminals, or "
              "flow.json sets driver app)", "hc server status")
    else:
        check(hub.herdr_running(), f"herdr server running{' (session ' + hub.config['herdr_session'] + ')' if hub.config['herdr_session'] else ''}",
              "myflow open")
    import night
    if night.cron_installed(hub) and not night.current(hub)[0]:
        check(False, "no night shift runs, but its cron line is still installed", "myflow night stop, or crontab -e")
    for name in hub.base_names():
        kind = ("linked" if hub.is_linked(name) else "owned") + (" git" if hub.is_git(name) else " folder")
        print(f"    base {name}: {kind}, merge {hub.merge_mode(name) if hub.is_git(name) else '-'}, "
              f"{'writable' if hub.writable(name) else 'read-only'}, jobs {hub.jobs_mode(name)}")
        for good, text, fix in jobs.checks(hub.config, name, hub.base_path(name), hub.is_git(name)):
            check(good, text, fix)
        gaps = flowlib.signing_gaps(hub.base_path(name)) if hub.is_git(name) else []
        if gaps:   # a warning, not a check: signing is a preference, myflow works without it
            print(f"--  base {name}: commits would not be signed ({', '.join(gaps)})")
    for problem in jobs.problems(hub.config):
        check(False, f"flow.json: {problem}", "fix flow.json")
    if "talk" in hub.config:
        print('--  flow.json "talk" is no longer read (talk items always get a tab of their own): remove it')
    sys.exit(0 if ok else 1)


def jobs_cmd(args):
    """myflow jobs [<base> | <path>]: where a base's tests and builds run (flow.json "jobs"), its CI and how to watch
    a run. A path (default: here) is a worktree or folder of a base; its checkout's CI files are the ones read."""
    hub = Hub()
    arg = args[0] if args else "."
    branch = None
    if arg in hub.base_names():   # the base's own checkout: its branch is not an item's, keep <branch> to fill in
        base, path, branch = arg, hub.base_path(arg), ""
    else:
        where = jobs.locate(str(Path(arg).absolute()))
        if not where or Path(where[0]) != hub.root:
            sys.exit(f"usage: myflow jobs [<base> | <path in a base or worktree>] (bases: {', '.join(hub.base_names())})")
        base, path = where[1], Path(arg).absolute()
        top = flowlib.out("git", "-C", str(path), "rev-parse", "--show-toplevel")
        path = Path(top) if top else path
    print(jobs.describe(base, hub.jobs_mode(base), str(path), branch=branch))


def env(args):
    """Shell exports for `myflow open`: what every pane of the hub's herdr server inherits."""
    hub = Hub()
    exports = {"FLOW_HUB": str(hub.root)}
    if hub.config["claude_home"]:
        exports["CLAUDE_CONFIG_DIR"] = str(hub.claude_home)
    if hub.config["remote_control_prefix"]:
        exports["CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX"] = hub.config["remote_control_prefix"]
    for k, v in exports.items():
        print(f"export {k}={json.dumps(v)}")
    print(f"HERDR=({' '.join(json.dumps(a) for a in hub.herdr_cmd)})")
    print(f"DRIVER={hub.driver}")


def herdr(args):
    """myflow herdr <herdr args>: a herdr command through the hub's driver, for the skills (`agent prompt|wait|
    read|get|focus`). With herdr it is herdr itself; in Herdr.app, lib/hcapp.py's answer as JSON (a read: its text)."""
    hub = Hub()
    if hub.driver == "herdr":
        os.execvp(hub.herdr_cmd[0], [*hub.herdr_cmd, *args])
    res, err = hub.herdr_try(*args)
    if err:
        sys.exit(f"myflow herdr {' '.join(args[:2])}: {err}")
    print(res["text"] if isinstance(res, dict) and isinstance(res.get("text"), str) else json.dumps(res, indent=2))


def main():
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "init":
        init(args)
    elif cmd == "install":
        install(args)
    elif cmd == "doctor":
        doctor(args)
    elif cmd == "version":
        print(flowlib.version())
    elif cmd == "relink":   # bin/myflow, when CURRENT points to a folder that is gone (an upgrade removed it)
        target = flowlib.relink(force="--force" in args)
        if target:
            print(f"{CURRENT} -> {target}")
    elif cmd == "root":
        print(Hub().root)
    elif cmd == "env":
        env(args)
    elif cmd == "jobs":
        jobs_cmd(args)
    elif cmd == "herdr":
        herdr(args)
    elif cmd == "repo":   # myflow repo <base>: owner/repo of its GitHub origin
        hub = Hub()
        repo = hub.github_repo(args[0]) if args else None
        print(repo) if repo else sys.exit(f"{args[0] if args else '?'}: no GitHub origin")
    elif cmd == "pull":   # myflow pull <base>: its default branch up to date with origin, before a new worktree
        hub = Hub()
        if not args or not (hub.bases / args[0]).exists():
            sys.exit(f"usage: myflow pull <base> (one of: {', '.join(hub.base_names())})")
        ok, msg, start = hub.pull(args[0])
        if not ok:
            sys.exit(msg)
        print(msg + (f"\nstart {start}" if start else ""))
    elif cmd == "trust":  # myflow trust <dir>: accept Claude's folder trust for it ahead of time
        trusted = Hub().trust(Path(args[0] if args else ".").absolute())
        print(f"trusted {trusted}" if trusted else "already trusted (or no Claude config yet)")


if __name__ == "__main__":
    main()
