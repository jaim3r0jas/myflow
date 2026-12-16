"""myflow sync: mirror the hub's layout into the running herdr session.

Names (kept on every run, so a workspace closed and opened again gets them back; prefixes from flow.json):
- The hub itself gets a workspace labelled with the hub's name; its tabs that still have herdr's default number
  get hub:<random slug> (a name the user gave a tab is kept).
- Every base gets a workspace labelled base:<name>, rooted at the base (a linked base at its real folder). A Claude
  in its first tab, at the base's folder, is a hub session too (no item claims it); the SessionStart hook names that
  tab hub:<base> while it still has herdr's default number.
- Every worktree of a git base that lives under work/ is a code item. It is opened as a child workspace of the
  base, labelled with the item's short name from its note (no prefix; backfill: the first words of the branch
  description, never a ticket ID), and its main tab is work:<short name>. A newly opened one also gets the base's
  build_panes, each running its command, and every run links the base's worktree_links into it.
- Every item has a note, items/<base>/<ITEM-ID>.md. A worktree without one gets a minimal note here.
- A talk item (note with `kind: talk`) has no worktree. Its Claude runs in the base workspace, rooted at the base,
  in a tab of its own named talk:<short name>, never in a split: a running one found sharing a tab with other panes
  (an adopted session) is moved into a new tab once idle, still running.
- The Claude agent of every item is named after its short name (kept in the note as agent), and its session id is
  recorded in the note as claude_session. A note with `mcp: <name>[,<name>...]` starts that Claude with
  `--mcp-config mcp/<name>.json` for each name. Every item's Claude starts with Remote Control on, in a folder
  trusted ahead of time. Its session is named like its herdr tab, work:<short name> or talk:<short name>
  (Claude's prompt box, /resume and Remote Control): `--name` when myflow starts or resumes it, and a running one
  with another name gets `/rename` while its agent is idle. A name the user gave the session (one without a
  work:, talk: or hub: prefix) is kept.
Workspaces are matched by path, never by label. Nothing is ever closed, so this is safe to re-run.

  --resume            also start Claude (`--resume <id>`) for every item that has no agent but whose note records
                      a claude_session.
  --start BASE/ITEM   start Claude for that item under its agent name: a new item gets a fresh claude_session
                      (`--session-id`), one with a transcript is resumed.
  --status            change nothing; print every item with its agent state (blocked first), and Claude agents in
                      base or worktree workspaces that no item claims (with their session id, for adopting), and
                      extra workspaces rooted at a base besides its base workspace (left over, safe to close).
                      Items idle for stale_days or more are flagged, so are items stuck in status: wrapping (a
                      teardown that failed). Then the closings in items/inbox.md since the last --mark-seen, and
                      the last line counts the active items against wip_limit.
  --mark-seen         with --status: mark those closings as seen (the SessionStart hook does this, so each new
                      hub session shows them once).
  --hub-tab           only name the tab of the current pane ($HERDR_PANE_ID, in Herdr.app $HC_TERMINAL_ID) in the hub: hub:<random slug> if it
                      still has its default number, then print its label (the SessionStart hook's session title).
  --hub-tab --base B  the same for the first tab of base B's workspace (hub:B); prints nothing when the pane is not
                      in that tab at the base's folder (a later tab, a talk tab, another workspace).
"""
import contextlib
import datetime
import io
import os
import random
import sys
import time
import uuid
from pathlib import Path

import flowlib
from flowlib import agent_name, read_note, set_note_field, worktree_title, write_note

SLUG_WORDS = (["amber", "brisk", "calm", "deft", "eager", "fond", "keen", "lucid", "mellow", "nimble", "quiet",
               "rapid", "steady", "sunny", "tidy", "witty"],
              ["badger", "comet", "falcon", "fjord", "heron", "lynx", "maple", "otter", "pebble", "quartz", "raven",
               "spruce", "tern", "walrus", "willow", "yak"])


def is_default_tab(label):
    """herdr numbers new tabs (1, 2, ...); anything else is a name someone chose."""
    return not label or label.isdigit()


class Sync:
    def __init__(self, hub, status=False, resume=False, start=None, mark_seen=False):
        self.hub, self.root = hub, hub.root
        self.status, self.resume, self.start, self.mark_seen = status, resume, start, mark_seen
        self.p = hub.prefix
        self.rows, self.claimed, self.seen = [], set(), set()
        self.active, self.stale, self.night = 0, [], 0
        self.refresh()

    def refresh(self):
        """Every pane, with its agent's name (only `agent list` reports names), workspace labels and tabs."""
        h = self.hub.herdr
        self.panes = h("pane", "list")["panes"]
        names = {a["pane_id"]: a.get("name") for a in h("agent", "list")["agents"]}
        for p in self.panes:
            p["name"] = names.get(p["pane_id"])
        self.workspaces = h("workspace", "list")["workspaces"]
        self.labels = {w["workspace_id"]: w.get("label") for w in self.workspaces}
        self.tabs = h("tab", "list")["tabs"]

    def rel(self, path):
        return Path(path).relative_to(self.root) if Path(path).is_relative_to(self.root) else path

    # ---- names -------------------------------------------------------------------------------------------------

    def name_workspace(self, ws, label):
        if ws and self.labels.get(ws) != label and not self.status:
            _, err = self.hub.herdr_try("workspace", "rename", ws, label)
            print(f"!   could not rename workspace {ws} to {label}: {err}" if err
                  else f"~   {ws} renamed {self.labels.get(ws)} -> {label}")
            self.labels[ws] = label

    def name_tab(self, tab_id, label):
        tab = next((t for t in self.tabs if t["tab_id"] == tab_id), None)
        if tab and tab.get("label") != label and not self.status:
            _, err = self.hub.herdr_try("tab", "rename", tab_id, label)
            print(f"!   could not rename tab {tab_id} to {label}: {err}" if err
                  else f"~   tab {tab_id} renamed {tab.get('label')} -> {label}")
            tab["label"] = label

    def name_hub_tabs(self, ws, only_tab=None, label=None):
        """Hub tabs still carrying herdr's default number get hub:<adjective>-<noun> (or the label given); chosen
        names stay."""
        taken = {t.get("label") for t in self.tabs}
        for t in self.tabs:
            if t["workspace_id"] == ws and is_default_tab(t.get("label")) and only_tab in (None, t["tab_id"]):
                name = label or self.hub_slug(taken)
                taken.add(name)
                self.name_tab(t["tab_id"], name)

    def hub_slug(self, taken):
        while True:
            label = f"{self.p['hub']}{random.choice(SLUG_WORDS[0])}-{random.choice(SLUG_WORDS[1])}"
            if label not in taken:
                return label

    def first_tab(self, ws):
        """The workspace's first tab by position (herdr's tab number), or None."""
        return min((t for t in self.tabs if t["workspace_id"] == ws), key=lambda t: t.get("number") or 0, default=None)

    # ---- status rows -------------------------------------------------------------------------------------------

    def say(self, text):
        if not self.status:
            print(text)

    def row(self, state, label, detail):
        self.rows.append((flowlib.STATE_ORDER.get(state, 5), f"{state:<8} {label:<26} {detail}"))

    def item_row(self, state, label, detail, idle, meta=None):
        """An active item's row, flagged when nobody has touched it for stale_days or its teardown is stuck. A night
        shift's unit counts apart from wip_limit."""
        if (meta or {}).get("night") and self.night_running(meta["night"]):
            self.night += 1
            detail = f"{detail}  [night {meta['night']}]"
        else:
            self.active += 1
        if (meta or {}).get("status") == "wrapping":
            detail = f"{detail}  [wrapping: teardown running or failed, see items/.logs/ and its note]"
        elif idle is not None and idle >= self.hub.config["stale_days"] and state not in ("working", "blocked"):
            self.stale.append(label)
            detail = f"{detail}  [idle {idle}d: wrap up or cancel?]"
        self.row(state, label, detail)

    def night_running(self, date):
        """Whether the night shift of that date still runs (its units count apart from wip_limit until it ends)."""
        import night
        _, data = night.shift_by_date(self.hub, date)
        return bool(data) and data.get("state") == "running"

    def idle_days(self, path, meta):
        """Days since the item was last touched: its Claude transcript, its last commit or the note's created date.
        A talk item has no worktree (path None), so no commits of its own."""
        sid = meta.get("claude_session")
        stamps = [f.stat().st_mtime for f in self.hub.transcripts.glob(f"*/{sid}.jsonl")] if sid else []
        last = flowlib.out("git", "-C", str(path), "log", "-1", "--format=%ct") if path else ""
        if last.isdigit():
            stamps.append(int(last))
        try:
            stamps.append(datetime.datetime.fromisoformat(meta.get("created", "")).timestamp())
        except ValueError:
            pass
        return int((time.time() - max(stamps)) // 86400) if stamps else None

    # ---- hub and bases -----------------------------------------------------------------------------------------

    def hub_workspace(self):
        name = self.hub.config["name"]
        ws = next((p["workspace_id"] for p in self.panes if p.get("cwd") == str(self.root)), None)
        if ws:
            self.say(f"= {name:<24} {ws}")
        elif not self.status:
            ws = self.hub.herdr("workspace", "create", "--cwd", str(self.root), "--label", name,
                                "--no-focus")["workspace"]["workspace_id"]
            print(f"+ {name:<24} {ws}")
            self.refresh()
        if ws:
            self.name_hub_tabs(ws)

    def find_base_workspace(self, name, path):
        """(workspace id or None, worktrees) of a base: a git base's main checkout, else the workspace rooted at it."""
        trees = self.hub.herdr("worktree", "list", "--cwd", str(path))["worktrees"] if self.hub.is_git(name) else []
        main = next((t for t in trees if not t["is_linked_worktree"]), None)
        ws = main.get("open_workspace_id") if main else next(
            (p["workspace_id"] for p in self.panes if p.get("cwd") == str(path)), None)
        return ws, trees

    def is_base_hub_tab(self, pane, ws, name):
        """Whether the pane is in the first tab of base name's workspace ws, at the base's folder, in no item's
        work:/talk: tab: a Claude there is a hub session, not an item."""
        tab = self.first_tab(ws)
        where = {str(self.hub.bases / name), str(self.hub.base_path(name))}
        return bool(tab) and pane["tab_id"] == tab["tab_id"] and pane.get("cwd") in where \
            and not (tab.get("label") or "").startswith((self.p["work"], self.p["talk"]))

    def hub_sessions(self, bases=()):
        """This hub's Claude sessions (panes from pane list), in the order an item's closing is offered to them: the
        one in the first tab of each base's workspace (hub:<base>), in the order of bases, then those at the hub root
        by position (workspace, tab, pane). An agent with a name is an item's, never a hub session."""
        claude = [p for p in self.panes if p.get("agent") == "claude" and not p.get("name")]
        found = []
        for base in bases:
            ws = self.find_base_workspace(base, self.hub.base_path(base))[0] if base in self.hub.base_names() else None
            if ws:
                found += [p for p in claude if self.is_base_hub_tab(p, ws, base)]
        ws_pos = {w["workspace_id"]: i for i, w in enumerate(self.workspaces)}
        number = {t["tab_id"]: t.get("number") or 0 for t in self.tabs}
        pane_pos = {p["pane_id"]: i for i, p in enumerate(self.panes)}
        found += sorted((p for p in claude if p.get("cwd") == str(self.root)),
                        key=lambda p: (ws_pos.get(p["workspace_id"], len(ws_pos)), number.get(p["tab_id"], 0),
                                       pane_pos[p["pane_id"]]))
        return found

    def base_workspace(self, name, path, label):
        """(workspace id, worktrees) of a base, its workspace opened if missing (not under --status)."""
        ws, trees = self.find_base_workspace(name, path)
        if ws:
            self.say(f"= {label:<24} {ws}")
            self.name_workspace(ws, label)
        elif self.status:
            self.row("-", label, "base workspace not open (run myflow sync)")
        else:
            ws = self.hub.herdr("workspace", "create", "--cwd", str(path), "--label", label,
                                "--no-focus")["workspace"]["workspace_id"]
            print(f"+ {label:<24} {ws}")
            self.refresh()
        return ws, trees

    def duplicates(self, name, path, label, ws):
        """Other workspaces rooted at the base (a git base's main checkout, else every pane at the base): one left
        over from an old name, or opened by hand. herdr groups each worktree workspace under one of them and closes
        a group parent only together with its worktree workspaces (--group)."""
        where = {str(path), str(path.resolve())}
        for w in self.workspaces:
            wid = w["workspace_id"]
            tree = w.get("worktree") or {}
            panes = [p for p in self.panes if p["workspace_id"] == wid]
            rooted = tree.get("checkout_path") in where and not tree.get("is_linked_worktree") if tree \
                else not self.hub.is_git(name) and panes and all(p.get("cwd") in where for p in panes)
            if wid != ws and rooted:
                agents = [p["pane_id"] for p in panes if p.get("agent")]
                self.rows.append((6, f"{'-':<8} {w.get('label') or wid:<26} another workspace at {label} ({wid}, "
                                     + (f"agents in {', '.join(agents)}: adopt or exit them first); " if agents
                                        else "nothing running); ")
                                     + f"close it: herdr workspace close {wid}; if herdr says "
                                       f"workspace_group_close_required, it holds some of the base's worktree "
                                       f"workspaces: once their agents are idle, add --group, then myflow sync "
                                       f"--resume brings them back"))

    # ---- code items --------------------------------------------------------------------------------------------

    def note_for(self, base, path, branch):
        """The item's note and its front matter; a worktree without one gets a minimal note."""
        note = self.hub.items / base / f"{path.name}.md"
        if note.exists():
            meta = read_note(note)
        else:
            label = worktree_title(branch, path.name)
            meta = {"item": path.name, "repo": base, "branch": branch or "", "label": label,
                    "agent": agent_name(label), "created": datetime.date.today().isoformat(), "status": "active"}
            sid = self.hub.last_transcript(path)   # an agent running there overrides it when adopted
            if sid:
                meta["claude_session"] = sid
            if self.status:
                return None, meta
            write_note(note, meta, "Backfilled by myflow sync: no summary yet.")
            print(f"    wrote {self.rel(note)}")
        for key, value in (("label", lambda: worktree_title(branch, path.name)), ("agent", lambda: agent_name(meta["label"]))):
            if not meta.get(key):
                meta[key] = value()
                if not self.status:
                    set_note_field(note, key, meta[key])
        return note, meta

    def worktrees(self, base, ws, trees):
        build_panes = self.hub.base_config(base).get("build_panes", [])
        for t in trees:
            if not t["is_linked_worktree"]:
                continue
            path = Path(t["path"])
            if t["is_prunable"]:
                self.say(f"! {base}: prunable worktree {path} (run `git -C bases/{base} worktree prune`)")
                continue
            if self.hub.work.resolve() not in path.parents:
                self.say(f"! {base}: worktree outside work/, skipped: {path}")
                continue
            self.seen.add((base, path.name))
            tree_ws = t.get("open_workspace_id")
            note, meta = self.note_for(base, path, t.get("branch"))
            label, name = meta["label"], meta["agent"]
            idle = self.idle_days(path, meta) if self.status else None
            if not self.status:
                self.link_files(base, path)
            if tree_ws:
                self.say(f"=   {label:<22} {tree_ws}")
                self.name_workspace(tree_ws, label)
            elif self.status:
                self.item_row("-", label, "no workspace (run myflow sync)", idle, meta)
                continue
            else:
                res = self.hub.herdr("worktree", "open", "--workspace", ws, "--path", str(path), "--label", label,
                                     "--no-focus")
                self.refresh()
                tree_ws = (res.get("workspace") or {}).get("workspace_id") or next(
                    (p["workspace_id"] for p in self.panes if p.get("cwd") == str(path)), None)
                print(f"+   {label:<22} {tree_ws or 'opened'}")
                if tree_ws and build_panes:
                    self.add_build_panes(tree_ws, path, build_panes)
            in_tree = [p for p in self.panes if p["workspace_id"] == tree_ws]
            claude = [p for p in in_tree if p.get("agent") == "claude"]
            # The item's agent: the Claude pane with its name or session id, else the one rooted at the worktree, else
            # the first Claude pane in its workspace.
            sid = meta.get("claude_session")
            agent = next((p for p in claude if p.get("name") == name
                          or (sid and (p.get("agent_session") or {}).get("value") == sid)), None) \
                or next((p for p in claude if p.get("cwd") == str(path)), claude[0] if claude else None)
            if agent:
                self.claimed.add(agent["pane_id"])
            # Its main tab (the agent's, else the workspace's first): work:<short name>, unless the user named it.
            main_tab = (agent or {}).get("tab_id") or next(
                (t["tab_id"] for t in self.tabs if t["workspace_id"] == tree_ws), None)
            tab_label = next((t.get("label") for t in self.tabs if t["tab_id"] == main_tab), None)
            title = f"{self.p['work']}{label}"   # the main tab's name, and the session's
            if main_tab and (is_default_tab(tab_label) or tab_label.startswith(self.p["work"])):
                self.name_tab(main_tab, title)
            if self.status:
                if agent:
                    self.item_row(agent["agent_status"], label, agent.get("name") or f"{name} (unnamed)", idle, meta)
                else:
                    hint = f"resume: myflow sync --start {base}/{path.name}" if meta.get("claude_session") else ""
                    self.item_row("-", label, f"no agent  {hint}".rstrip(), idle, meta)
                continue
            wanted = self.start == f"{base}/{path.name}"
            # A pane to start Claude in: the first one at the worktree root that runs no agent
            # (the workspace's own pane comes before any build panes split off it).
            free = next((p for p in in_tree if not p.get("agent") and p.get("cwd") == str(path)), None)
            if agent:
                self.adopt(agent, name, note, meta, title)
                if wanted:
                    print(f"=   {name} is already running")
            elif free and (wanted or (self.resume and meta.get("claude_session"))):
                self.start_claude(free["pane_id"], name, note, meta, title)
            elif wanted:
                print(f"!   no free pane at {path} to start {name} in")
            elif meta.get("claude_session"):
                print(f"    resume with: myflow sync --start {base}/{path.name}")

    def link_files(self, base, path):
        """Symlink the base's worktree_links (untracked files the work needs: .env, local data) into the worktree,
        each also excluded from git there (a symlink doesn't match a `dir/` ignore rule)."""
        links = self.hub.base_config(base).get("worktree_links", [])
        if not links:
            return
        src_root = self.hub.base_path(base)
        exclude = Path(flowlib.out("git", "-C", str(path), "rev-parse", "--path-format=absolute",
                                   "--git-common-dir")) / "info" / "exclude"
        for rel in links:
            src, dst = src_root / rel, path / rel
            if not src.exists() or dst.exists() or dst.is_symlink():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.symlink_to(os.path.relpath(src, dst.parent))
            excluded = exclude.read_text().splitlines() if exclude.exists() else []
            if f"/{rel}" not in excluded:
                exclude.parent.mkdir(parents=True, exist_ok=True)
                with exclude.open("a") as f:
                    f.write(f"/{rel}\n")
            print(f"    linked {rel} into {self.rel(path)}")

    def add_build_panes(self, ws, path, commands):
        """Split the worktree's first pane: the first command to the right, the rest below it."""
        target, direction = next(p["pane_id"] for p in self.panes if p["workspace_id"] == ws), "right"
        for cmd in commands:
            res, err = self.hub.herdr_try("pane", "split", target, "--direction", direction, "--cwd", str(path),
                                          "--no-focus")
            if err:
                print(f"!   could not split a pane for `{cmd}`: {err}")
                return
            target, direction = res["pane"]["pane_id"], "down"
            self.hub.herdr_try("pane", "run", target, cmd)
            print(f"    pane {target}: {cmd}")
        self.refresh()

    # ---- talk items --------------------------------------------------------------------------------------------

    def talks(self, base, path, ws):
        """Talk items (kind: talk): no worktree; each one's Claude runs in the base workspace."""
        for note in sorted((self.hub.items / base).glob("*.md")):
            meta = read_note(note)
            if meta.get("kind") != "talk":
                continue
            item = note.stem
            self.seen.add((base, item))
            label = meta.get("label") or item
            name, sid = meta.get("agent") or agent_name(label), meta.get("claude_session")
            title = f"{self.p['talk']}{label}"
            if not meta.get("agent") and not self.status:
                set_note_field(note, "agent", name)
            # Its agent: the Claude pane in the base workspace with its name, or anywhere with its session id (an
            # adopted session stays in the workspace where it was started, in a tab of its own).
            agent = next((p for p in self.panes if p["workspace_id"] == ws and p.get("agent") == "claude"
                          and p.get("name") == name), None) or next(
                (p for p in self.panes if sid and p.get("agent") == "claude" and p["pane_id"] not in self.claimed
                 and (p.get("agent_session") or {}).get("value") == sid), None)
            if agent:
                self.claimed.add(agent["pane_id"])
            if self.status:
                idle = self.idle_days(None, meta)
                if agent:
                    self.item_row(agent["agent_status"], label, f"{agent.get('name') or name + ' (unnamed)'}  (talk)",
                                  idle, meta)
                else:
                    hint = f"resume: myflow sync --start {base}/{item}" if sid else ""
                    self.item_row("-", label, f"no agent  (talk)  {hint}".rstrip(), idle, meta)
                continue
            self.say(f"=   {label:<22} talk, tab {agent['tab_id'] if agent else '-'}")
            wanted = self.start == f"{base}/{item}"
            if agent:
                self.adopt(agent, name, note, meta, title)
                self.talk_tab(agent, label, title)
                if wanted:
                    print(f"=   {name} is already running")
            elif wanted or (self.resume and sid):
                pane = self.talk_tab_pane(ws, path, title)
                if pane:
                    self.start_claude(pane, name, note, meta, title)
            elif sid:
                print(f"    resume with: myflow sync --start {base}/{item}")

    def talk_tab(self, agent, label, title):
        """A running talk agent gets a tab of its own in the workspace it runs in. One that shares a tab with other
        panes (a split, such as a session started next to a shell and adopted) moves into a new tab talk:<short name>,
        Claude still running, but only while it is idle, so it never moves under someone's hands. A split the user
        made inside its own talk:<short name> tab stays. A tab it has to itself is named talk:<short name>, unless it
        is its workspace's first tab or the user named it."""
        tab_label = next((t.get("label") for t in self.tabs if t["tab_id"] == agent["tab_id"]), None)
        shared = any(p["tab_id"] == agent["tab_id"] and p["pane_id"] != agent["pane_id"] for p in self.panes)
        if shared and tab_label != title:
            if agent.get("agent_status") not in ("idle", "done"):
                print(f"    {title} shares its tab: it moves into a tab of its own once idle, the next sync does it")
                return
            res, err = self.hub.herdr_try("pane", "move", agent["pane_id"], "--new-tab", "--workspace",
                                          agent["workspace_id"], "--label", title, "--no-focus")
            if err:
                print(f"!   could not move {agent['pane_id']} out of its shared tab into a tab of its own: {err}")
                return
            tab = ((res.get("move_result") or {}).get("created_tab") or {}).get("tab_id", "?")
            print(f"~   pane {agent['pane_id']} moved out of its shared tab into tab {tab} ({title})")
            self.refresh()
            return
        first = (self.first_tab(agent["workspace_id"]) or {}).get("tab_id")
        if not shared and agent["tab_id"] != first and (
                is_default_tab(tab_label) or tab_label.startswith(self.p["talk"]) or tab_label == label):
            self.name_tab(agent["tab_id"], title)

    def talk_tab_pane(self, ws, path, title):
        """The pane to start a talk item's Claude in: a new tab of its own in the base workspace, rooted at the base,
        or an empty one of that name (one pane at the base, nothing running). Never a split."""
        tab = next((t["tab_id"] for t in self.tabs if t["workspace_id"] == ws and t.get("label") == title), None)
        free = [p for p in self.panes if p["tab_id"] == tab] if tab else []
        if len(free) == 1 and not free[0].get("agent") and free[0].get("cwd") == str(path):
            return free[0]["pane_id"]
        res, err = self.hub.herdr_try("tab", "create", "--workspace", ws, "--cwd", str(path), "--label", title,
                                      "--no-focus")
        if err:
            print(f"!   could not create a tab in the base workspace {ws}: {err}")
            return None
        self.refresh()
        tab = res["tab"]["tab_id"]
        print(f"+   tab {tab} ({title}) in the base workspace")
        return next(p["pane_id"] for p in self.panes if p["tab_id"] == tab)

    # ---- agents ------------------------------------------------------------------------------------------------

    def session_name(self, current, title):
        """The name the item's Claude session should carry: its herdr title (work:/talk:<short name>), unless the
        user gave the session a name of their own (current, one without myflow's prefixes), which stays."""
        ours = (self.p["work"], self.p["talk"], self.p["hub"])
        return current if current and not current.startswith(ours) else title

    def adopt(self, pane, name, note, meta, title):
        """Name the item's Claude agent, record its session id in the note, and give the session the item's name:
        `/rename` (no model turn), only while the agent is idle so it never lands in the middle of its work."""
        named = pane.get("name") == name
        if not named:
            _, err = self.hub.herdr_try("agent", "rename", pane["pane_id"], name)
            print(f"!   could not name agent {name}: {err}" if err else f"    named agent {name}")
            named = not err
        sid = (pane.get("agent_session") or {}).get("value")
        if sid and sid != meta.get("claude_session"):
            set_note_field(note, "claude_session", sid)
            meta["claude_session"] = sid
            print(f"    recorded claude_session {sid}")
        current = self.hub.session_title(sid) if sid else None
        if not sid or not named or current == self.session_name(current, title):   # /rename goes to the agent's name
            return
        if pane.get("agent_status") not in ("idle", "done"):
            print(f"    session not named {title} yet: {name} is {pane.get('agent_status')}, the next sync does it")
            return
        _, err = self.hub.herdr_try("agent", "prompt", name, f"/rename {title}")
        print(f"!   could not name {name}'s session {title}: {err}" if err else f"    named {name}'s session {title}")

    def start_claude(self, pane_id, name, note, meta, title):
        sid = meta.get("claude_session")
        if not sid:
            sid = str(uuid.uuid4())
            set_note_field(note, "claude_session", sid)
            meta["claude_session"] = sid
        flag = "--resume" if self.hub.has_transcript(sid) else "--session-id"
        home = self.hub.config["claude_home"]
        if home and self.hub.driver == "herdr" and Path(os.path.expanduser(home)).resolve() != Path(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser().resolve():
            print(f"!   this herdr server was not started with the hub's Claude home ({home}): {name} would run "
                  "with another one. Stop the server and reopen it with `myflow open`")
            return
        cwd = next((p.get("cwd") for p in self.panes if p["pane_id"] == pane_id), None)
        trusted = self.hub.trust(cwd) if cwd else None
        if trusted:
            print(f"    trusted {trusted} for Claude")
        title = self.session_name(self.hub.session_title(sid), title)   # --name renames a resumed session too
        extra = ["--name", title, "--remote-control", title]
        if meta.get("night"):   # a unit of a running night shift: no prompts, the night guard and rules
            import night
            extra += night.claude_args(self.hub, meta)
        for server in filter(None, (s.strip() for s in meta.get("mcp", "").split(","))):
            config = self.hub.mcp / f"{server}.json"
            if config.exists():
                extra += ["--mcp-config", str(config)]
            else:
                print(f"!   {name}: no MCP config {self.rel(config)}, starting without it")
        _, err = self.hub.herdr_try("agent", "start", name, "--kind", "claude", "--pane", pane_id,
                                    "--timeout", "60000", "--", flag, sid, *extra)
        if err and err.startswith("agent_not_ready"):
            print(f"!   {name} is waiting on a startup dialog: answer it in its pane {pane_id}")
        elif err:
            print(f"!   could not start {name}: {err}")
        else:
            print(f"    started {name} (claude {flag} {sid}, session {title}, remote control on)")

    def orphans(self, base, base_label, ws, base_ws):
        """Claude agents in a base's workspaces that no item claims, with what adopting them needs. A Claude in the
        base workspace's first tab is a hub session, not an orphan."""
        for p in self.panes:
            if p.get("agent") == "claude" and p["workspace_id"] in base_ws and p["pane_id"] not in self.claimed \
                    and not self.is_base_hub_tab(p, ws, base):
                where = self.labels.get(p["workspace_id"]) or base_label
                title = p.get("terminal_title_stripped") or "untitled"
                sid = (p.get("agent_session") or {}).get("value") or "?"
                self.rows.append((6, f"{p['agent_status']:<8} {where:<26} no item: pane {p['pane_id']} \"{title}\""
                                     f" session {sid}"))

    def stray_notes(self):
        """Active notes whose worktree (or base workspace) is gone."""
        for note in sorted(self.hub.items.glob("*/*.md")):
            base, item = note.parent.name, note.stem
            meta = read_note(note)
            if (base, item) not in self.seen and meta.get("item"):   # claude-md-backlog.md is not an item
                label = meta.get("label") or f"{base}/{item}"
                where = f"talk, base {base} has no workspace (run myflow sync)" if meta.get("kind") == "talk" \
                    else f"no worktree work/{base}/{item}"
                self.row("-", label, f"{where} (note {self.rel(note)})")

    def closings(self):
        """Inbox entries newer than the seen marker: `closed  <label>  <verdict> (<by>) <when>, <teardown result>`."""
        if not self.hub.inbox.exists():
            return
        blocks = self.hub.inbox.read_text().split("\n## ")[1:]
        seen = self.hub.inbox_seen.read_text().strip() if self.hub.inbox_seen.exists() else "0"
        for block in blocks[int(seen) if seen.isdigit() else 0:]:
            head, _, body = block.partition("\n")
            stamp, label, verdict = (head.split(" · ") + ["", ""])[:3]
            result = "teardown clean" if "Nothing left." in body else "something LEFT, see items/inbox.md"
            print(f"closed   {label:<26} {verdict} {stamp[5:]}, {result}")
        if self.mark_seen:
            self.hub.inbox_seen.write_text(f"{len(blocks)}\n")

    def run(self):
        self.hub_workspace()
        for base in self.hub.base_names():
            path = self.hub.base_path(base)
            label = f"{self.p['base']}{base}"
            ws, trees = self.base_workspace(base, path, label)
            self.seen |= {(base, Path(t["path"]).name) for t in trees if t["is_linked_worktree"]}
            if not ws:
                continue
            self.worktrees(base, ws, trees)
            self.talks(base, path, ws)
            if self.status:
                self.orphans(base, label, ws,
                             {ws} | {t["open_workspace_id"] for t in trees if t.get("open_workspace_id")})
                self.duplicates(base, path, label, ws)
        if self.status:
            self.stray_notes()
            for _, row in sorted(self.rows, key=lambda r: r[0]):
                print(row)
            self.closings()
            import night
            line = night.status_line(self.hub)
            if line:
                print(line)
            limit = self.hub.config["wip_limit"]
            apart = f", {self.night} night unit(s) apart" if self.night else ""
            if not self.rows:
                print("no active work items")
            elif not self.active:
                print(f"0 active items (limit {limit}){apart}")
            elif self.active > limit:
                print(f"{self.active} active items, over the limit of {limit}: wrap up or cancel some before "
                      f"starting more" + (f" (idle {self.hub.config['stale_days']}d+: {', '.join(self.stale)})"
                                          if self.stale else "") + apart)
            else:
                print(f"{self.active} active items (limit {limit}){apart}")


def main():
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        print(__doc__.strip())
        return
    start = args[args.index("--start") + 1] if "--start" in args and args.index("--start") + 1 < len(args) else None
    if "--start" in args and not start:
        sys.exit("usage: myflow sync --start <base>/<ITEM-ID>")
    hub = flowlib.Hub()
    if not hub.herdr_running():
        sys.exit("herdr-core (Herdr.app) is not reachable: check `hc server status`" if hub.driver == "app"
                 else "herdr is not running; open it with `myflow open`")
    if "--hub-tab" in args:
        base = args[args.index("--base") + 1] if "--base" in args[:-1] else None
        sync = Sync(hub)
        pane = next((p for p in sync.panes if p["pane_id"] == hub.my_pane()), None)
        if not pane:
            return
        if base:
            ws = sync.find_base_workspace(base, hub.base_path(base))[0] if base in hub.base_names() else None
            if not ws or not sync.is_base_hub_tab(pane, ws, base):
                return
        with contextlib.redirect_stdout(io.StringIO()):   # only the label goes out: it becomes the session title
            sync.name_hub_tabs(pane["workspace_id"], only_tab=pane["tab_id"],
                               label=f"{hub.prefix['hub']}{base}" if base else None)
        print(next((t.get("label") for t in sync.tabs if t["tab_id"] == pane["tab_id"]), ""))
        return
    Sync(hub, status="--status" in args, resume="--resume" in args, start=start,
         mark_seen="--mark-seen" in args).run()


if __name__ == "__main__":
    main()
