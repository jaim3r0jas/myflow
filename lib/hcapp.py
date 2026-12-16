"""myflow's Herdr.app driver: the herdr commands myflow sends, answered in herdr's JSON shapes by herdr-core.

Herdr.app (herdr's window) runs no herdr server. Its terminals live in herdr-core, reached with `hc` (here its
JSON-RPC API over `hc connect`), and the window shows what the core document `herdr-app` lays out:

    {"spaces": [{"id": "sp…", "name": "", "folder": "/path", "tabs": [
        {"id": "tb…", "name": "", "root": {"type": "row", "id": "tb…", "children": [
            {"type": "block", "id": "p…", "content": {"terminal": "t4"}}, …]}}]}]}

herdr's model maps onto it: a workspace is a space, a tab a tab, a pane a terminal shown in a block (its id the
terminal's address, t4), an agent a terminal running Claude. What myflow needs that the core has no word for lives
in labels: myflow.agent (the item's agent name: hc can't rename a terminal), myflow.session (the session id of the
Claude running there, set by its SessionStart hook) and myflow.agent_for (the session the name was given to). herdr
drops a name when Claude exits; a label stays, so a name counts only while the terminal runs that session (the hook
carries it over a /clear, the same Claude under a new id).

What is supported and what is not (hc 0.1.23, herdr-app's own manual):
- A terminal labelled herdr.space=<id> joins that space in a new tab, with herdr.tab=<id> too it splits into that
  tab: the window's documented opt-in. Splits (build panes) use it.
- Closing: the core ends a terminal, the window drops its block, and a space with no terminal left. Every close here
  is a kill.
- Creating a space or tab, renaming one and moving a pane need the layout itself: a version-checked write of the
  `herdr-app` document, which the window follows live. The `herdr-app do space.new …` CLI does this the supported
  way, but only on the machine showing the window; myflow runs where the core is.
- No notifications and no focus over hc: `notification show` is skipped, `agent focus` says where to look.
"""
import json
import os
import secrets
import shlex
import shutil
import subprocess
import time
from pathlib import Path

DOC = "herdr-app"
STATES = {"idle": "idle", "working": "working", "done": "done", "blocked": "blocked", "error": "blocked"}
ORDER = {"blocked": 0, "done": 1, "working": 2, "unknown": 3, "idle": 4}   # flowlib.STATE_ORDER


def hc_path():
    """herdr-core's CLI: on PATH, else where its installer links it."""
    return shutil.which("hc") or str(Path.home() / ".local" / "bin" / "hc")


def hc_rpc(method, params, timeout=60):
    """(result, None) or (None, "kind: message") from one JSON-RPC call over `hc connect`."""
    hc = hc_path()
    req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}) + "\n"
    try:
        res = subprocess.run([hc, "connect", "--json"], input=req, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return None, "hc_missing: herdr-core's hc is not installed"
    except subprocess.TimeoutExpired:
        return None, f"timeout: hc {method} took over {timeout}s"
    for line in res.stdout.splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if data.get("id") != 1:
            continue
        if "error" in data:
            e = data["error"]
            return None, f"{(e.get('data') or {}).get('kind') or e.get('code', '')}: {e.get('message', '')}"
        return data.get("result") or {}, None
    return None, (res.stderr.strip() or res.stdout.strip() or f"hc {method}: no answer")[:300]


def new_id(prefix):
    return prefix + secrets.token_hex(16)


def blocks(node):
    """The terminal refs of a tab's layout tree, in order."""
    if not isinstance(node, dict):
        return []
    if node.get("type") == "block":
        ref = (node.get("content") or {}).get("terminal")
        return [ref] if ref else []
    return [r for child in node.get("children") or [] for r in blocks(child)]


def drop_block(node, refs):
    """The tree without the blocks showing refs (a container left empty goes too, the survivors' sizes reset so the
    window shares the room out again); None when nothing is left."""
    if node.get("type") == "block":
        return None if (node.get("content") or {}).get("terminal") in refs else node
    kept = [c for c in (drop_block(c, refs) for c in node.get("children") or []) if c]
    if not kept:
        return None
    if len(kept) != len(node.get("children") or []):
        kept = [{k: v for k, v in c.items() if k != "size"} for c in kept]
    return {**node, "children": kept}


def prune(layout, refs, keep=None):
    """Drop the blocks showing refs from every tab, then the tabs and spaces left empty (but the space keep)."""
    for s in layout["spaces"]:
        s["tabs"] = [{**t, "root": root} for t in s.get("tabs") or []
                     for root in [drop_block(t["root"], refs) if t.get("root") else None] if root]
    layout["spaces"] = [s for s in layout["spaces"] if s["tabs"] or s["id"] == keep]


def is_claude(t):
    """Whether Claude runs in the terminal: it reports as claude-code, or it is the foreground program."""
    return (t.get("status") or {}).get("app") == "claude-code" or \
        Path(((t.get("foreground") or {}).get("argv") or [""])[0] or "").name == "claude"


def session_arg(args):
    """The session id in Claude's arguments (--session-id or --resume), else None."""
    return next((args[i + 1] for i, a in enumerate(args[:-1]) if a in ("--session-id", "--resume")), None)


def tab_node(tab_id, name, address):
    return {"id": tab_id, "name": name,
            "root": {"type": "row", "id": tab_id,
                     "children": [{"type": "block", "id": new_id("p"), "content": {"terminal": address}}]}}


def inside(path, folder):
    return bool(path and folder) and (path == folder or path.startswith(folder.rstrip("/") + "/"))



def label(labels, key):
    """A myflow label of a terminal (myflow.<key>), or the one theflow, its former name, left there."""
    return labels.get(f"myflow.{key}") or labels.get(f"theflow.{key}")

class App:
    """herdr's CLI as myflow uses it, over herdr-core. call(*args) returns (result, None) or (None, error)."""

    def __init__(self, claude_home="", rpc=None, sleep=time.sleep):
        self.claude_home = claude_home
        self.rpc = rpc or hc_rpc
        self.sleep = sleep
        self._git = {}
        self._snap = None   # the last snapshot, until a change: sync lists panes, agents, workspaces and tabs at once

    # ---- reading -----------------------------------------------------------------------------------------------

    def running(self):
        return self.rpc("server.status", {})[1] is None

    def snapshot(self):
        """(panes, tabs, workspaces, terminals by address) in herdr's shapes, from the core's terminals and the
        window's layout. A terminal labelled into a tab the window has not drawn yet counts as in it already. Kept for
        the list commands that follow at once (Sync.refresh asks for four); any other command reads afresh."""
        if self._snap and time.monotonic() - self._snap[0] < 2:
            return self._snap[1]
        self._snap = (time.monotonic(), self.read_snapshot())
        return self._snap[1]

    def read_snapshot(self):
        res, err = self.rpc("terminal.list", {})
        if err:
            raise RuntimeError(err)
        terms = [t for t in res.get("terminals") or [] if t.get("state", "live") == "live"]
        by_ref = {t["address"]: t for t in terms} | {t["name"]: t for t in terms if t.get("name")}
        panes, tabs, workspaces, placed = [], [], [], set()
        for s in self.layout()[0].get("spaces") or []:
            ws_panes = []
            for n, tab in enumerate(s.get("tabs") or [], 1):
                tabs.append({"tab_id": tab["id"], "workspace_id": s["id"], "label": tab.get("name") or str(n),
                             "number": n})
                for ref in blocks(tab.get("root")):
                    t = by_ref.get(ref)
                    if t and t["address"] not in placed:
                        placed.add(t["address"])
                        ws_panes.append(self.pane(t, s["id"], tab["id"]))
            panes += ws_panes
            states = [p["agent_status"] for p in ws_panes if p.get("agent")]
            workspaces.append({"workspace_id": s["id"], "label": s.get("name") or "", "folder": s.get("folder") or "",
                               "worktree": self.worktree_of(s.get("folder")),
                               "agent_status": min(states, key=lambda x: ORDER.get(x, 9)) if states else None})
        tab_ws = {t["tab_id"]: t["workspace_id"] for t in tabs}
        for t in terms:
            tab = (t.get("labels") or {}).get("herdr.tab")
            if t["address"] not in placed and tab in tab_ws:
                panes.append(self.pane(t, tab_ws[tab], tab))
        return panes, tabs, workspaces, {t["address"]: t for t in terms}

    def pane(self, t, ws, tab):
        fg, status, labels = t.get("foreground") or {}, t.get("status") or {}, t.get("labels") or {}
        claude = is_claude(t)
        sid = label(labels, "session")
        given = label(labels, "agent_for")
        name = label(labels, "agent") if not (sid and given and given != sid) else None
        return {"pane_id": t["address"], "workspace_id": ws, "tab_id": tab, "cwd": fg.get("cwd") or t.get("cwd"),
                "agent": "claude" if claude else None,
                "agent_status": STATES.get(status.get("state"), "unknown") if claude else None,
                "name": (name or t.get("name")) if claude else None,
                "agent_session": {"value": sid} if claude and sid else None,
                "terminal_title_stripped": t.get("title") or "", "focused": False,
                "where": labels.get("where") or ""}

    def worktree_of(self, folder):
        """herdr's worktree facts for a space's folder: {checkout_path, is_linked_worktree}, or None (not git)."""
        if not folder or not Path(folder).is_dir():
            return None
        if folder not in self._git:
            res = subprocess.run(["git", "-C", folder, "rev-parse", "--path-format=absolute", "--show-toplevel",
                                  "--git-dir", "--git-common-dir"], capture_output=True, text=True)
            lines = res.stdout.split()
            self._git[folder] = {"checkout_path": str(Path(lines[0]).resolve()),
                                 "is_linked_worktree": Path(lines[1]).resolve() != Path(lines[2]).resolve()} \
                if res.returncode == 0 and len(lines) == 3 else None
        return self._git[folder]

    def layout(self):
        """(document value, version) of the window's layout."""
        res, err = self.rpc("doc.get", {"name": DOC})
        if err:
            raise RuntimeError(err)
        value = (res or {}).get("value") if isinstance((res or {}).get("value"), dict) else {}
        value.setdefault("spaces", [])
        return value, (res or {}).get("version", 0)

    def edit(self, change):
        """Apply change(layout) to the window's layout, again on a fresh copy while the window (or anyone) wrote it
        in between. change returns its result; raising LookupError aborts."""
        err = None
        for _ in range(5):
            value, version = self.layout()
            out = change(value)
            _, err = self.rpc("doc.set", {"name": DOC, "value": value, "version": version})
            if err is None:
                return out
            self.sleep(0.2)
        raise RuntimeError(f"the window's layout kept changing: {err}")

    # ---- terminals ---------------------------------------------------------------------------------------------

    def shell(self, cwd, labels=None):
        """A new login shell in cwd that stays when its program ends (keep) and belongs to nobody (no_parent)."""
        res, err = self.rpc("terminal.run", {"argv": [], "cwd": cwd, "keep": True, "no_parent": True,
                                             "labels": labels or {}})
        if err:
            raise RuntimeError(err)
        return res["address"]

    def kill(self, addresses):
        """End the terminals, then drop them from the layout (and a tab or space they leave empty): the window does
        that too, but only while it is open."""
        for a in addresses:
            self.rpc("terminal.kill", {"terminal": a})
            self.rpc("terminal.rm", {"terminal": a})
        gone = set(addresses)
        if gone and any(gone & set(blocks(t.get("root"))) for s in self.layout()[0]["spaces"] for t in s.get("tabs") or []):
            self.edit(lambda v: prune(v, gone))

    def find(self, panes, target):
        """The pane a herdr target names: a terminal address, else an agent name."""
        return next((p for p in panes if p["pane_id"] == target), None) or next(
            (p for p in panes if p.get("agent") and p.get("name") == target), None)

    # ---- herdr's commands --------------------------------------------------------------------------------------

    def call(self, *args):
        lists = tuple(args[:2]) in (("pane", "list"), ("agent", "list"), ("tab", "list"), ("workspace", "list"))
        if not lists:
            self._snap = None
        try:
            return self.dispatch(list(args))
        except LookupError as e:
            return None, f"not_found: {e}"
        except RuntimeError as e:
            return None, str(e)
        finally:
            if not lists:   # what it read before changing anything is stale now
                self._snap = None

    def dispatch(self, a):
        opt = lambda name, default=None: a[a.index(name) + 1] if name in a[:-1] else default
        cmd = tuple(a[:2])
        if cmd == ("status", "server"):
            return ({"status": "running"}, None) if self.running() else (None, "herdr-core is not running")
        if cmd in (("pane", "list"), ("agent", "list"), ("tab", "list"), ("workspace", "list")):
            panes, tabs, workspaces, _ = self.snapshot()
            return {"panes": {"panes": panes}, "tabs": {"tabs": tabs}, "workspaces": {"workspaces": workspaces},
                    "agents": {"agents": [{"pane_id": p["pane_id"], "name": p["name"], "agent_status": p["agent_status"]}
                                          for p in panes if p.get("agent")]}}[a[0] + "s"], None
        if cmd == ("worktree", "list"):
            return {"worktrees": self.worktrees(opt("--cwd", "."))}, None
        if cmd in (("workspace", "create"), ("worktree", "open")):
            folder = opt("--cwd") or opt("--path")
            return {"workspace": {"workspace_id": self.new_space(folder, opt("--label", ""))}}, None
        if cmd == ("tab", "create"):
            return {"tab": {"tab_id": self.new_tab(opt("--workspace"), opt("--cwd"), opt("--label", ""))}}, None
        if cmd in (("workspace", "rename"), ("tab", "rename")):
            self.rename(a[0], a[2], a[3])
            return {}, None
        if cmd == ("workspace", "close"):
            return self.close_space(a[2])
        if cmd == ("tab", "close"):
            panes, tabs = self.snapshot()[:2]
            if not any(t["tab_id"] == a[2] for t in tabs):
                raise LookupError(f"no tab {a[2]}")
            self.kill([p["pane_id"] for p in panes if p["tab_id"] == a[2]])
            return {}, None
        if cmd == ("pane", "close"):
            self.kill([a[2]])
            return {}, None
        if cmd == ("pane", "split"):
            p = self.find(self.snapshot()[0], a[2])
            if not p:
                raise LookupError(f"no pane {a[2]}")
            address = self.shell(opt("--cwd") or p["cwd"], {"herdr.space": p["workspace_id"], "herdr.tab": p["tab_id"]})
            return {"pane": {"pane_id": address}}, None
        if cmd == ("pane", "run"):
            return self.send(a[2], a[3])
        if cmd == ("pane", "move"):
            return {"move_result": {"created_tab": {"tab_id": self.move(a[2], opt("--workspace"),
                                                                        opt("--label", ""))}}}, None
        if a[0] == "agent" and len(a) > 2:
            return self.agent(a[1], a[2:], opt)
        if cmd == ("notification", "show"):
            return {"skipped": "Herdr.app shows no notifications from hc"}, None
        return None, f"unsupported: `herdr {' '.join(a[:2])}` has no Herdr.app counterpart in myflow"

    def agent(self, verb, rest, opt):
        panes = self.snapshot()[0]
        if verb == "start":
            return self.start(rest[0], opt("--pane"), rest[rest.index("--") + 1:] if "--" in rest else [],
                              int(opt("--timeout", "60000")))
        p = self.find(panes, rest[0])
        if not p:
            raise LookupError(f"no agent or pane {rest[0]}")
        if verb == "get":
            if not p.get("agent"):
                raise LookupError(f"no agent runs in {p['pane_id']}")
            return {"agent": p}, None
        if verb == "rename":
            sid = (p.get("agent_session") or {}).get("value")
            _, err = self.rpc("terminal.label", {"terminal": p["pane_id"], "labels": {
                "myflow.agent": rest[1], **({"myflow.agent_for": sid} if sid else {})}})
            return ({}, None) if err is None else (None, err)
        if verb == "prompt":
            return self.send(p["pane_id"], rest[1])
        if verb == "wait":
            ms = int(opt("--timeout", "180000"))
            return self.rpc("terminal.wait", {"terminal": p["pane_id"], "timeout": max(1, ms // 1000)},
                            timeout=ms // 1000 + 30)
        if verb == "read":
            return self.rpc("terminal.read", {"terminal": p["pane_id"], "lines": int(opt("--lines", "50"))})
        if verb == "focus":
            return {"focus": f"Herdr.app has no focus command over hc: open {p['where'] or p['pane_id']} there"}, None
        return None, f"unsupported: `herdr agent {verb}` has no Herdr.app counterpart in myflow"

    def send(self, address, text):
        """Type text and press Enter. hc holds it while a person has a draft in that terminal (up to a minute)."""
        res, err = self.rpc("terminal.send", {"terminal": address, "text": text}, timeout=120)
        return (res or {}, None) if err is None else (None, err)

    def start(self, name, address, claude_args, timeout_ms):
        """Claude in the shell of pane address, its agent named name (a label); then wait until Claude runs."""
        if not address:
            return None, "usage: agent start <name> --pane <pane>"
        sid = session_arg(claude_args)
        _, err = self.rpc("terminal.label", {"terminal": address, "labels": {
            "myflow.agent": name, **({"myflow.agent_for": sid} if sid else {})}})
        if err:
            return None, err
        env = f"CLAUDE_CONFIG_DIR={shlex.quote(str(self.claude_home))} " if self.claude_home else ""
        _, err = self.send(address, f"{env}claude {shlex.join(claude_args)}".rstrip())
        if err:
            return None, err
        for _ in range(max(1, timeout_ms // 500)):
            t, err = self.rpc("terminal.get", {"terminal": address})
            state = ((t or {}).get("status") or {}).get("state")
            if t and is_claude(t) and state not in (None, "blocked", "error"):
                return {"agent": {"pane_id": address, "name": name}}, None
            if t and is_claude(t) and state in ("blocked", "error"):
                return None, "agent_not_ready: Claude waits on a dialog"
            self.sleep(0.5)
        return None, "agent_not_ready: Claude did not report in time"

    # ---- layout changes ----------------------------------------------------------------------------------------

    def new_space(self, folder, name):
        address = self.shell(folder)
        space = {"id": new_id("sp"), "name": name, "folder": folder, "tabs": [tab_node(new_id("tb"), "", address)]}
        try:
            self.edit(lambda v: v["spaces"].append(space))
        except RuntimeError:
            self.kill([address])
            raise
        return space["id"]

    def new_tab(self, ws, cwd, name):
        tab = None

        def change(v):
            space = next((s for s in v["spaces"] if s["id"] == ws), None)
            if not space:
                raise LookupError(f"no workspace {ws}")
            space.setdefault("tabs", []).append(tab)
        if not any(s["id"] == ws for s in self.layout()[0]["spaces"]):
            raise LookupError(f"no workspace {ws}")
        address = self.shell(cwd)
        tab = tab_node(new_id("tb"), name, address)
        try:
            self.edit(change)
        except (RuntimeError, LookupError):
            self.kill([address])
            raise
        return tab["id"]

    def rename(self, kind, target, name):
        def change(v):
            for s in v["spaces"]:
                if kind == "workspace" and s["id"] == target:
                    s["name"] = name
                    return
                for t in s.get("tabs") or []:
                    if kind == "tab" and t["id"] == target:
                        t["name"] = name
                        return
            raise LookupError(f"no {kind} {target}")
        self.edit(change)

    def move(self, address, ws, name):
        """A pane out of its tab into a new tab of workspace ws, its program still running."""
        tab = tab_node(new_id("tb"), name, address)

        def change(v):
            space = next((s for s in v["spaces"] if s["id"] == ws), None)
            if not space:
                raise LookupError(f"no workspace {ws}")
            prune(v, {address}, keep=ws)
            space["tabs"].append(tab)
        self.edit(change)
        return tab["id"]

    def close_space(self, ws):
        """End the terminals of the space that work in its folder. One working elsewhere (a hub session that only
        sits in the space) is never ended: the space stays with it, and the error says so."""
        panes, _, workspaces, _ = self.snapshot()
        space = next((w for w in workspaces if w["workspace_id"] == ws), None)
        if not space:
            raise LookupError(f"no workspace {ws}")
        folder = space["folder"]
        mine = [p for p in panes if p["workspace_id"] == ws]
        ours = [p["pane_id"] for p in mine if not folder or inside(p["cwd"], folder)]
        self.kill(ours)
        kept = [f"{p['pane_id']} ({p['cwd']})" for p in mine if p["pane_id"] not in ours]
        if kept:
            return None, f"kept: {', '.join(kept)} works outside {folder}, the space stays"
        if any(s["id"] == ws for s in self.layout()[0]["spaces"]):   # its terminals ended while the window was shut
            self.edit(lambda v: v.update(spaces=[s for s in v["spaces"] if s["id"] != ws]))
        return {}, None

    def space_at(self, path, panes, workspaces):
        """The space open at path: of the spaces with that folder, the one with the most terminals working inside it
        (someone may have opened another there for something else, like a hub session), else the first."""
        resolved = str(Path(path).resolve())
        at = [w for w in workspaces if w["folder"] and str(Path(w["folder"]).resolve()) == resolved]
        working = lambda w: sum(1 for p in panes if p["workspace_id"] == w["workspace_id"]
                                and inside(str(Path(p["cwd"] or "").resolve()), resolved))
        return max(at, key=working)["workspace_id"] if at else None   # max keeps the first of equals

    def worktrees(self, cwd):
        """herdr's worktree list: git's worktrees of cwd's repo, each with the space open at it."""
        res = subprocess.run(["git", "-C", cwd, "worktree", "list", "--porcelain"], capture_output=True, text=True)
        if res.returncode:
            raise RuntimeError(f"not_a_git_repo: {res.stderr.strip()[:200]}")
        panes, _, workspaces, _ = self.snapshot()
        trees = []
        for chunk in res.stdout.strip().split("\n\n"):
            fields = dict((line.split(" ", 1) + [""])[:2] for line in chunk.splitlines())
            if "worktree" not in fields:
                continue
            path = fields["worktree"]
            space = self.space_at(path, panes, workspaces)
            trees.append({"path": path, "is_linked_worktree": bool(trees), "is_prunable": "prunable" in fields,
                          "branch": fields.get("branch", "").removeprefix("refs/heads/") or None,
                          "open_workspace_id": space})
        return trees

