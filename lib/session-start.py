"""SessionStart hook (registered in the hub's Claude home settings by `myflow install`, so it runs for every
session): in a hub session, name the session, greet the user and tell Claude to run the work-on skill (review for a
PR review) on its first reply, passing the live items and their agent states for the welcome. In any other session of
a base whose jobs run in CI only (flow.json "jobs": "ci": a worktree, a talk tab, a base's later tabs), state that
rule and how to watch its CI (lib/jobs.py). Silent anywhere else.

Two kinds of session are hub sessions: they dispatch work, never do it.
- One in the hub root. Its herdr tab, if it still has herdr's default number, becomes hub:<random slug>.
- Inside herdr only, one in the first tab of a base's workspace, at the base's folder (a linked base can be a
  folder above the hub, like ~/Personal, so outside herdr a base folder is never a hub). Its tab becomes hub:<base>.
  A request that names no base is for that base.
The session takes the tab's name as its title (hub:<name> when the user named the tab otherwise), so several hubs
are told apart. Outside herdr it is just "hub". Herdr.app counts as herdr here (its tabs, $HC_TERMINAL_ID).

In a Herdr.app terminal, every session (hub or not, any folder: a talk item can run in a linked base far from the
hub) also labels its terminal myflow.session=<its session id>: herdr-core can't tell which Claude session runs in a
terminal, and myflow sync adopts and resumes items by it. After /clear (the same Claude, a new session id) an agent
name given to the session before keeps applying (myflow.agent_for follows).
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import flowlib
import hcapp
import jobs

SYNC = Path(__file__).resolve().parent / "sync.py"


def label_terminal(session_id, source=None, rpc=None):
    """In a Herdr.app terminal: myflow.session=<session id> on it, for myflow sync to find the session. On /clear,
    the agent name the cleared session had moves to the new id (a name given to another session stays stale)."""
    terminal = os.environ.get("HC_TERMINAL_ID")
    if not terminal or not session_id or os.environ.get("HERDR_PANE_ID"):
        return
    rpc = rpc or hcapp.hc_rpc
    labels = {"myflow.session": session_id}
    if source == "clear":
        old = ((rpc("terminal.get", {"terminal": terminal}, timeout=3)[0] or {}).get("labels") or {})
        given = hcapp.label(old, "agent_for")
        if given and given == hcapp.label(old, "session"):
            labels["myflow.agent_for"] = session_id
    rpc("terminal.label", {"terminal": terminal, "labels": labels}, timeout=3)


def jobs_context(hub, cwd):
    """For a session in a base's worktree or folder whose jobs run in CI only: the rule and its watch commands."""
    where = jobs.locate(str(cwd))
    if not where or Path(where[0]) != hub.root or hub.jobs_mode(where[1]) != "ci":
        return None
    top = flowlib.out("git", "-C", str(cwd), "rev-parse", "--show-toplevel")
    return jobs.describe(where[1], "ci", top or str(cwd))


def item_session(hub, cwd):
    """Not a hub session: only a ci base's rule, if any, goes into its context."""
    text = jobs_context(hub, cwd)
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}))


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        event = {}
    label_terminal(event.get("session_id"), event.get("source"))
    cwd = Path(event.get("cwd") or os.getcwd()).resolve()
    root = flowlib.find_root(cwd)
    if not root:
        return
    hub = flowlib.Hub(root)
    base = None
    if root != cwd:   # only a base's folder, inside herdr, can still be a hub session
        base = next((name for name in hub.base_names() if hub.base_path(name) == cwd), None)
        if not base or not hub.my_pane():
            return item_session(hub, cwd)
    herdr = hub.herdr_running()
    in_herdr = herdr and bool(hub.my_pane())
    if base and not in_herdr:
        return item_session(hub, cwd)
    run = lambda *a: subprocess.run([sys.executable, str(SYNC), *a], capture_output=True, text=True, cwd=root)
    tab = run("--hub-tab", *(["--base", base] if base else [])).stdout.strip() if in_herdr else ""
    if base and not tab:
        return item_session(hub, cwd)   # not the base workspace's first tab
    status = run("--status", "--mark-seen").stdout.strip() if herdr else \
        "herdr not running: list work/*/* and items/*/*.md instead"
    hub_prefix = hub.prefix["hub"]
    title = tab if tab.startswith(hub_prefix.rstrip(":")) else f"{hub_prefix}{tab}" if tab else "hub"
    bases = ", ".join(f"{n} (ci)" if hub.jobs_mode(n) == "ci" else n for n in hub.base_names()) or "none yet (add one: clone into bases/<name>, or symlink a folder there)"
    name = hub.config["name"]
    if not base:
        where = f"This session was opened in the root of the myflow hub {name} ({root}): a hub session."
    else:
        where = (f"This session was opened in the first tab of base {base}'s workspace ({cwd}), in the myflow hub "
                 f"{name} ({root}): a hub session. ")
        if root not in cwd.parents:   # an owned base under bases/ loads the hub's CLAUDE.md already
            where += (f"This folder is outside the hub, so the hub's rules did not load: before your first reply, "
                      f"read {root}/CLAUDE.md and the HUB.md it imports. ")
        where += (f"Run every myflow command from the hub root (cd {root} && ...). This folder's own CLAUDE.md is "
                  f"for the item sessions of base {base}: this session only dispatches and wraps up, never does an "
                  f"item's work. A request that names no base is for base {base}.")
    print(json.dumps({
        "systemMessage": f"👋 {hub.config['name']}: /work-on <ticket | PR | item | description> on <base>, "
                         f"/review <PR> [on <base>]. Bases: {bases}",
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "sessionTitle": title,
            "additionalContext": (
                f"{where} On your first reply, whatever the user writes, invoke the `work-on` skill and follow it: "
                "read the message as `<what> on <base>` (ticket, GitHub PR, existing item or description), ask only "
                "for what is missing, then set the item up and stop. If the message asks to review a PR (or for the "
                "review queue), invoke the `review` skill instead. Live work items for the welcome's Active lines "
                f"(myflow status):\n{status}"),
        },
    }))


if __name__ == "__main__":
    main()
