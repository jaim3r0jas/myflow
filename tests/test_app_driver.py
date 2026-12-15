"""Herdr.app: theflow sync, start, status, talk tabs, build panes and teardown against a fake herdr-core.

Run from the repo root: python3 -m unittest discover -s tests
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import flowlib    # noqa: E402
import hcapp      # noqa: E402
import sync       # noqa: E402
import teardown   # noqa: E402


class FakeCore:
    """Just enough of herdr-core's API (terminals, labels, the herdr-app document) and of the window: when a
    terminal ends, the window drops its block, its tab when empty and its space when empty."""

    def __init__(self):
        self.terms, self.calls, self.n = {}, [], 0
        self.doc, self.version = {"spaces": []}, 1
        self.conflicts = 0   # doc.set calls to refuse, as if the window wrote the document in between
        self.window = True   # the window is open: it drops ended terminals from the layout

    def terminal(self, cwd, labels=None, claude=False, state="idle", name=None):
        self.n += 1
        a = f"t{self.n}"
        self.terms[a] = {"address": a, "name": name, "labels": dict(labels or {}), "cwd": str(cwd), "state": "live",
                         "status": {"app": "claude-code", "state": state} if claude else None,
                         "foreground": {"argv": ["claude"] if claude else ["/bin/zsh"], "cwd": str(cwd)}, "title": ""}
        return a

    def space(self, folder, name, *tabs):
        """A space with tabs, each a (name, [addresses]) pair."""
        sid = f"sp{len(self.doc['spaces']) + 1}"
        self.doc["spaces"].append({"id": sid, "name": name, "folder": str(folder), "tabs": [
            {"id": f"{sid}tb{i}", "name": tname, "root": {"type": "row", "id": f"{sid}tb{i}", "children": [
                {"type": "block", "id": f"p-{a}", "content": {"terminal": a}} for a in addrs]}}
            for i, (tname, addrs) in enumerate(tabs, 1)]})
        return sid

    def where(self, address):
        """(space name, tab name, terminals in that tab) of a placed terminal."""
        for s in self.doc["spaces"]:
            for t in s["tabs"]:
                refs = hcapp.blocks(t["root"])
                if address in refs:
                    return s["name"], t["name"], refs
        return None

    def sent(self, address):
        return [p["text"] for m, p in self.calls if m == "terminal.send" and p["terminal"] == address]

    def __call__(self, method, params, timeout=60):
        self.calls.append((method, params))
        t = self.terms.get(params.get("terminal"))
        if method == "server.status":
            return {"core": {"name": "test"}}, None
        if method == "terminal.list":
            return {"terminals": [dict(t) for t in self.terms.values()]}, None
        if method == "doc.get":
            return {"value": json.loads(json.dumps(self.doc)), "version": self.version}, None
        if method == "doc.set":
            if self.conflicts or params["version"] != self.version:
                self.conflicts = max(0, self.conflicts - 1)
                self.version += 1
                return None, "version_mismatch: the document changed"
            self.doc, self.version = params["value"], self.version + 1
            return {"version": self.version}, None
        if method == "terminal.run":
            a = self.terminal(params["cwd"], params.get("labels"))
            return {"address": a}, None
        if t is None:
            return None, f"not_found: no terminal \"{params.get('terminal')}\""
        if method == "terminal.get":
            return dict(t), None
        if method == "terminal.label":
            for k, v in params["labels"].items():
                t["labels"].pop(k, None) if v == "" else t["labels"].__setitem__(k, v)
            return {}, None
        if method == "terminal.send":
            if " claude " in f" {params['text']} " or params["text"].startswith("claude"):
                t["foreground"]["argv"], t["status"] = ["claude"], {"app": "claude-code", "state": "idle"}
            return {"started": True}, None
        if method == "terminal.kill":
            t["state"] = "finished"
            for s in (self.doc["spaces"] if self.window else []):
                for tab in s["tabs"]:
                    tab["root"] = hcapp.drop_block(tab["root"], {t["address"]}) or {"children": []}
                s["tabs"] = [tab for tab in s["tabs"] if hcapp.blocks(tab["root"])]
            self.doc["spaces"] = [s for s in self.doc["spaces"] if s["tabs"]]
            return {}, None
        if method == "terminal.rm":
            del self.terms[t["address"]]
            return {"removed": t["address"]}, None
        if method in ("terminal.wait", "terminal.read"):
            return {"status": (t["status"] or {}).get("state"), "text": "screen"}, None
        raise AssertionError(f"unexpected call {method} {params}")


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class AppHub(unittest.TestCase):
    """A hub with a linked git base x and one code item, x/feat-1, driven in Herdr.app."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = self.tmp = Path(tmp.name).resolve()
        gitconfig = root / "gitconfig"
        gitconfig.write_text("[user]\n\tname = t\n\temail = t@example.com\n[commit]\n\tgpgsign = false\n"
                             "[init]\n\tdefaultBranch = main\n")
        env = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(gitconfig), "GIT_CONFIG_NOSYSTEM": "1",
                                           "CLAUDE_CONFIG_DIR": str(root / "home"), "HC_TERMINAL_ID": "t999"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("HERDR_PANE_ID", None)
        (root / "home").mkdir()
        repo = root / "repo"
        repo.mkdir()
        git("init", "-q", cwd=repo)
        git("commit", "-q", "--allow-empty", "-m", "start", cwd=repo)
        hub = root / "hub"
        (hub / "bases").mkdir(parents=True)
        (hub / "bases" / "x").symlink_to(repo)
        self.config = {"name": "t", "claude_home": str(root / "home")}
        (hub / "flow.json").write_text(json.dumps(self.config))
        self.tree = hub / "work" / "x" / "feat-1"
        git("worktree", "add", "-q", "-b", "feat/feat-1", str(self.tree), cwd=repo)
        self.tree = self.tree.resolve()
        self.note = hub / "items" / "x" / "feat-1.md"
        self.note.parent.mkdir(parents=True)
        self.note.write_text("---\nitem: feat-1\nrepo: x\nbranch: feat/feat-1\nlabel: feat-one\nagent: feat-one\n"
                             "created: 2026-12-01\nstatus: active\n---\nA test item.\n")
        self.core = FakeCore()
        self.hub = self.make_hub()

    def make_hub(self):
        hub = flowlib.Hub(self.tmp / "hub")
        hub._app = hcapp.App(claude_home=hub.config["claude_home"], rpc=self.core, sleep=lambda s: None)
        return hub

    def sync(self, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sync.Sync(self.hub, **kw).run()
        return out.getvalue()

    def space_named(self, name):
        return next((s for s in self.core.doc["spaces"] if s["name"] == name), None)


class Driver(AppHub):
    def test_a_herdr_app_terminal_drives_the_app(self):
        self.assertEqual(self.hub.driver, "app")
        self.assertEqual(self.hub.my_pane(), "t999")

    def test_a_herdr_pane_or_a_plain_terminal_drives_herdr(self):
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p1"}):
            self.assertEqual(self.hub.driver, "herdr")
            self.assertEqual(self.hub.my_pane(), "w1:p1")
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": ""}):
            self.assertEqual(self.hub.driver, "herdr")

    def test_flow_json_decides_over_the_environment(self):
        (self.tmp / "hub" / "flow.json").write_text(json.dumps({**self.config, "driver": "herdr"}))
        self.assertEqual(flowlib.Hub(self.tmp / "hub").driver, "herdr")

    def test_unsupported_commands_say_so(self):
        res, err = self.hub.herdr_try("server", "stop")
        self.assertIsNone(res)
        self.assertIn("no Herdr.app counterpart", err)


class Sync(AppHub):
    def test_sync_opens_a_space_for_the_hub_each_base_and_each_item(self):
        out = self.sync()
        names = [s["name"] for s in self.core.doc["spaces"]]
        self.assertEqual(names, ["t", "base:x", "feat-one"], out)
        item = self.space_named("feat-one")
        self.assertEqual(item["folder"], str(self.tree))
        self.assertEqual(item["tabs"][0]["name"], "work:feat-one")
        self.assertTrue(self.space_named("t")["tabs"][0]["name"].startswith("hub:"))
        for s in self.core.doc["spaces"]:   # each space shows a live shell
            self.assertEqual(self.core.terms[hcapp.blocks(s["tabs"][0]["root"])[0]]["state"], "live")

    def test_a_second_sync_opens_nothing_new(self):
        self.sync()
        before = (json.dumps(self.core.doc), len(self.core.terms))
        self.sync()
        self.assertEqual((json.dumps(self.core.doc), len(self.core.terms)), before)

    def test_a_space_the_user_renamed_gets_its_name_back(self):
        self.sync()
        self.space_named("feat-one")["name"] = "mine"
        self.sync()
        self.assertIsNotNone(self.space_named("feat-one"))

    def test_start_runs_claude_in_the_items_shell_under_its_agent_name(self):
        self.sync()
        out = self.sync(start="x/feat-1")
        shell = hcapp.blocks(self.space_named("feat-one")["tabs"][0]["root"])[0]
        sid = flowlib.read_note(self.note)["claude_session"]
        self.assertEqual(self.core.terms[shell]["labels"]["theflow.agent"], "feat-one")
        [cmd] = self.core.sent(shell)
        self.assertTrue(cmd.startswith(f"CLAUDE_CONFIG_DIR={self.tmp / 'home'} claude --session-id {sid} "), cmd)
        self.assertIn("--name work:feat-one --remote-control work:feat-one", cmd)
        self.assertIn("started feat-one", out)
        status = self.sync(status=True)
        self.assertRegex(status, r"idle\s+feat-one\s+feat-one")

    def test_a_running_claude_is_adopted_by_its_session_label(self):
        self.sync()
        tab = self.space_named("feat-one")["tabs"][0]
        claude = self.core.terminal(self.tree, {"theflow.session": "sid-7"}, claude=True)
        tab["root"]["children"] = [{"type": "block", "id": "p-x", "content": {"terminal": claude}}]
        flowlib.set_note_field(self.note, "claude_session", "sid-7")
        self.sync()
        self.assertEqual(self.core.terms[claude]["labels"]["theflow.agent"], "feat-one")
        self.assertEqual(self.core.sent(claude), ["/rename work:feat-one"])   # no transcript: no session name yet

    def test_a_name_given_to_another_session_is_stale(self):
        self.sync()
        tab = self.space_named("feat-one")["tabs"][0]
        claude = self.core.terminal(self.tree, {"theflow.agent": "feat-one", "theflow.agent_for": "old",
                                                "theflow.session": "new"}, claude=True)
        tab["root"]["children"].append({"type": "block", "id": "p-x", "content": {"terminal": claude}})
        flowlib.set_note_field(self.note, "claude_session", "old")
        self.assertIsNone(next(p for p in self.hub.herdr_try("pane", "list")[0]["panes"] if p["pane_id"] == claude)["name"])
        self.assertIsNotNone(self.hub.herdr_try("agent", "get", "feat-one")[1])
        self.core.terms[claude]["labels"]["theflow.session"] = "old"
        self.assertEqual(self.hub.herdr_try("agent", "get", "feat-one")[0]["agent"]["pane_id"], claude)

    def test_claude_known_only_by_its_status_starts(self):
        self.sync()
        shell = hcapp.blocks(self.space_named("feat-one")["tabs"][0]["root"])[0]
        real_send = self.core.__call__

        def npm_claude(method, params, timeout=60):   # node runs it: the foreground program is not `claude`
            res = real_send(method, params, timeout)
            if method == "terminal.send":
                self.core.terms[shell]["foreground"]["argv"] = ["node", "/usr/local/bin/claude"]
            return res
        self.hub.app.rpc = npm_claude
        self.assertIn("started feat-one", self.sync(start="x/feat-1"))

    def test_a_space_where_nobody_works_in_the_worktree_is_not_the_items(self):
        hub_session = self.core.terminal(self.tree, claude=True)
        self.core.terms[hub_session]["foreground"]["cwd"] = str(self.hub.root)   # opened there, works at the hub
        self.core.space(self.tree, "", ("", [hub_session]))
        item = self.core.terminal(self.tree, claude=True)
        self.core.space(self.tree, "", ("", [item]))
        self.sync()
        self.assertEqual(self.core.where(item)[0], "feat-one")
        self.assertEqual(self.core.where(hub_session)[0], "")
        self.assertNotIn("theflow.agent", self.core.terms[hub_session]["labels"])
        self.assertEqual(self.core.terms[item]["labels"]["theflow.agent"], "feat-one")

    def test_build_panes_join_the_items_tab_by_label(self):
        self.config["bases"] = {"x": {"build_panes": ["npm run dev"]}}
        (self.tmp / "hub" / "flow.json").write_text(json.dumps(self.config))
        self.hub = self.make_hub()
        self.sync()
        item = self.space_named("feat-one")
        build = next(a for a, t in self.core.terms.items() if t["labels"].get("herdr.space") == item["id"])
        self.assertEqual(self.core.terms[build]["labels"]["herdr.tab"], item["tabs"][0]["id"])
        self.assertEqual(self.core.sent(build), ["npm run dev"])

    def test_a_document_the_window_rewrote_meanwhile_is_edited_again(self):
        self.core.conflicts = 2
        self.sync()
        self.assertEqual([s["name"] for s in self.core.doc["spaces"]], ["t", "base:x", "feat-one"])

    def test_hub_tab_names_this_terminals_tab(self):
        hub_shell = self.core.terminal(self.hub.root)
        self.core.space(self.hub.root, "t", ("", [hub_shell]))
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": hub_shell}), contextlib.redirect_stdout(out), \
                mock.patch.object(sys, "argv", ["sync.py", "--hub-tab"]), \
                mock.patch.object(flowlib, "Hub", lambda: self.hub):
            sync.main()
        label = out.getvalue().strip()
        self.assertTrue(label.startswith("hub:"), label)
        self.assertEqual(self.core.where(hub_shell)[1], label)


class Talk(AppHub):
    def setUp(self):
        super().setUp()
        self.talk = self.note.with_name("probe.md")
        self.talk.write_text("---\nitem: probe\nrepo: x\nkind: talk\nlabel: probe\nagent: probe\ncreated: 2026-12-01\n"
                             "status: active\n---\nA talk item.\n")

    def test_a_split_talk_agent_moves_into_a_tab_of_its_own(self):
        base = self.hub.base_path("x")
        shell, claude = self.core.terminal(base), self.core.terminal(base, {"theflow.agent": "probe"}, claude=True)
        self.core.space(base, "base:x", ("", [shell, claude]))
        self.sync()
        self.assertEqual(self.core.where(claude)[1:], ("talk:probe", [claude]))
        self.assertEqual(self.core.where(shell)[2], [shell])
        self.assertEqual(self.core.terms[claude]["state"], "live")

    def test_start_opens_its_tab_in_the_base_space(self):
        self.sync(start="x/probe")
        tab = next(t for t in self.space_named("base:x")["tabs"] if t["name"] == "talk:probe")
        [shell] = hcapp.blocks(tab["root"])
        self.assertIn("--name talk:probe", self.core.sent(shell)[0])


class Teardown(AppHub):
    def test_closing_the_items_space_ends_its_terminals_only(self):
        self.sync()
        item = self.space_named("feat-one")
        [shell] = hcapp.blocks(item["tabs"][0]["root"])
        hub_session = self.core.terminal(self.tree, claude=True)
        self.core.terms[hub_session]["foreground"]["cwd"] = str(self.hub.root)   # sits there, works at the hub
        item["tabs"].append({"id": "tb-x", "name": "", "root": {"type": "row", "id": "tb-x", "children": [
            {"type": "block", "id": "p-h", "content": {"terminal": hub_session}}]}})
        [[ws, label, _]] = teardown.scan(self.hub, self.tree, "herdr")["herdr"]
        self.assertEqual((ws, label), (item["id"], "feat-one"))
        _, err = self.hub.herdr_try("workspace", "close", ws)
        self.assertNotIn(shell, self.core.terms)
        self.assertEqual(self.core.terms[hub_session]["state"], "live")
        self.assertIn(f"kept: {hub_session}", err)

    def test_with_the_window_closed_theflow_drops_the_space_itself(self):
        self.sync()
        self.core.window = False
        ws = self.space_named("feat-one")["id"]
        self.assertEqual(self.hub.herdr_try("workspace", "close", ws), ({}, None))
        self.assertIsNone(self.space_named("feat-one"))
        self.assertIsNotNone(self.space_named("base:x"))

    def test_a_space_whose_terminals_ended_while_the_window_was_shut_is_dropped(self):
        self.sync()
        self.core.window = False
        ws = self.space_named("feat-one")["id"]
        self.core.terms[hcapp.blocks(self.space_named("feat-one")["tabs"][0]["root"])[0]]["state"] = "finished"
        self.assertEqual(self.hub.herdr_try("workspace", "close", ws), ({}, None))
        self.assertIsNone(self.space_named("feat-one"))

    def test_an_fyi_prompt_goes_to_the_hub_session(self):
        hub_session = self.core.terminal(self.hub.root, claude=True)
        self.core.space(self.hub.root, "t", ("hub:calm-otter", [hub_session]))
        s = sync.Sync(self.hub)
        self.assertEqual([p["pane_id"] for p in s.hub_sessions(["x"])], [hub_session])
        self.assertEqual(self.hub.herdr_try("agent", "prompt", hub_session, "FYI")[1], None)
        self.assertEqual(self.core.sent(hub_session), ["FYI"])

    def test_the_agent_of_an_item_is_found_by_name(self):
        self.sync()
        self.sync(start="x/feat-1")
        res, err = self.hub.herdr_try("agent", "get", "feat-one")
        self.assertIsNone(err)
        self.assertEqual(res["agent"]["agent_status"], "idle")


class SessionLabel(unittest.TestCase):
    def label(self, sid, source, labels):
        import importlib
        hook = importlib.import_module("session-start")
        calls = []

        def rpc(method, params, timeout=60):
            calls.append((method, params))
            return ({"labels": labels}, None) if method == "terminal.get" else ({}, None)
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t5"}):
            os.environ.pop("HERDR_PANE_ID", None)
            hook.label_terminal(sid, source, rpc=rpc)
        return [p["labels"] for m, p in calls if m == "terminal.label"]

    def test_a_herdr_app_session_labels_its_terminal(self):
        self.assertEqual(self.label("sid-1", "startup", {}), [{"theflow.session": "sid-1"}])
        self.assertEqual(self.label(None, "startup", {}), [])

    def test_clear_keeps_the_agent_name_of_the_cleared_session(self):
        mine = {"theflow.agent": "a", "theflow.agent_for": "s1", "theflow.session": "s1"}
        self.assertEqual(self.label("s2", "clear", mine), [{"theflow.session": "s2", "theflow.agent_for": "s2"}])
        stale = {"theflow.agent": "a", "theflow.agent_for": "s0", "theflow.session": "s1"}
        self.assertEqual(self.label("s2", "clear", stale), [{"theflow.session": "s2"}])


if __name__ == "__main__":
    unittest.main()
