"""An item's closing goes to a hub session of its own hub, whichever session opened it: hub:<base> of the item's base
first, then the hub root's sessions; only an idle one the user has not focused; none when a hub session (of any base)
runs the teardown. Against a fake herdr.

Run from the repo root: python3 -m unittest discover -s tests
"""
import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
os.environ.pop("HC_TERMINAL_ID", None)   # these drive herdr, even when the suite runs in a Herdr.app terminal
sys.path.insert(0, str(Path(__file__).resolve().parent))
import teardown   # noqa: E402
from test_hub_tabs import Fixture   # noqa: E402
from test_talk_tabs import FakeHerdr   # noqa: E402

OPENER = "11111111-0000-0000-0000-000000000000"
NONE_FREE = ("none", "no hub session free (idle, not focused)")
NONE_OPEN = ("none", "no hub session open")


class Fyi(Fixture):
    def setUp(self):
        super().setUp()
        self.herdr = FakeHerdr(self.path)
        self.hub.herdr_try = self.herdr
        self.hub.herdr_running = lambda: True
        self.note = self.hub.items / "x" / "probe.md"
        self.note.parent.mkdir(parents=True)
        self.note.write_text("---\nitem: probe\nrepo: x\nlabel: probe\nagent: probe\ncreated: 2026-12-01\n"
                             f"status: active\nopened_by: {OPENER}\nopened_by_pane: w1:p9\n---\nA test item.\n"
                             "\n## Outcome (2026-12-05)\nShipped it.\n")
        self.herdr.workspaces.append({"workspace_id": "w0", "label": "t"})
        env = mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "item-session", "HERDR_PANE_ID": "w2:p99"})
        env.start()
        self.addCleanup(env.stop)

    def claude(self, label, ws="w1", status="idle", focused=False, session=None, cwd=None):
        """A Claude pane in a new tab; a hub-root session when ws is w0, else at the base's folder."""
        pane = self.herdr.tab(label, "claude", ws=ws)[0]
        p = next(p for p in self.herdr.panes if p["pane_id"] == pane)
        p.update(agent_status=status, focused=focused, agent_session={"value": session or f"s-{pane}"},
                 cwd=cwd or (str(self.hub.root) if ws == "w0" else str(self.path)))
        return pane

    def nudge(self, focus_before=None):
        item = teardown.Item(self.hub, "x/probe")
        item.focus_before = focus_before
        return item.nudge("self", "done", "Shipped it.", "Teardown ...", [])

    def prompted(self):
        return [c[2] for c in self.herdr.calls if c[:2] == ("agent", "prompt")]

    def test_base_hub_tab_first_not_the_opener(self):
        self.claude("hub:fox", ws="w0")
        base = self.claude("hub:x")
        self.claude("hub:opener", ws="w0", session=OPENER)   # alive and idle, still not chosen
        self.assertEqual(self.nudge(), ("sent", f"hub:x ({base})"))
        self.assertEqual(self.prompted(), [base])
        text = next(c[3] for c in self.herdr.calls if c[:2] == ("agent", "prompt"))
        self.assertIn("an item of this hub", text)
        self.assertNotIn("which this session opened", text)

    def test_hub_root_when_no_base_hub_tab(self):
        self.herdr.tab("1", "shell")                         # the base's first tab holds no Claude
        self.claude("talk:other")                            # a talk tab is no hub session
        root = self.claude("hub:fox", ws="w0")
        self.assertEqual(self.nudge(), ("sent", f"hub:fox ({root})"))
        self.assertEqual(self.prompted(), [root])

    def test_focused_and_busy_are_skipped(self):
        self.claude("hub:x", focused=True)
        self.claude("hub:busy", ws="w0", status="working")
        self.claude("hub:asks", ws="w0", status="blocked")
        free = self.claude("hub:free", ws="w0", status="done")
        self.nudge()
        self.assertEqual(self.prompted(), [free])

    def test_none_free_sends_nothing(self):
        self.claude("hub:x", focused=True)
        self.claude("hub:busy", ws="w0", status="working")
        self.assertEqual(self.nudge(), NONE_FREE)
        self.assertEqual(self.prompted(), [])

    def test_focus_moved_by_the_teardown_does_not_count(self):
        """The item's pane was focused and the teardown closed it: herdr focusing hub:x by itself is no user there."""
        base = self.claude("hub:x", focused=True)
        self.assertEqual(self.nudge(focus_before="w2:p42"), ("sent", f"hub:x ({base})"))

    def test_focus_the_user_set_counts(self):
        """The pane focused before the teardown still exists, so the focus on hub:x now is the user's."""
        self.claude("hub:x", focused=True)
        kept = self.claude("hub:fox", ws="w0")
        self.assertEqual(self.nudge(focus_before=kept), NONE_FREE)
        self.assertEqual(self.prompted(), [])

    def test_teardown_run_by_a_hub_session_sends_nothing(self):
        self.claude("hub:x")
        self.claude("hub:fox", ws="w0", session="hub-session")
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "hub-session"}):
            self.assertEqual(self.nudge(), ("self", ""))
        self.assertEqual(self.prompted(), [])

    def test_teardown_run_by_another_bases_hub_sends_nothing(self):
        """hub:y, the hub tab of another base, wraps up an item of base x: it is a hub session of this hub too."""
        (self.tmp / "folder-y").mkdir()
        (self.root / "bases" / "y").symlink_to(self.tmp / "folder-y")
        self.herdr.workspaces.append({"workspace_id": "w5", "label": "base:y"})
        self.claude("hub:x")
        other = self.claude("hub:y", ws="w5", cwd=str(self.tmp / "folder-y"))
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": other, "CLAUDE_CODE_SESSION_ID": f"s-{other}"}):
            self.assertEqual(self.nudge(), ("self", ""))
        self.assertEqual(self.prompted(), [])

    def test_named_agent_in_base_first_tab_is_no_hub(self):
        """An item's agent (it has a name) in the base's first tab, before sync renamed the tab: no hub session."""
        pane = self.claude("1")
        self.herdr.names[pane] = "adopted"
        self.assertEqual(self.nudge(), NONE_OPEN)
        self.assertEqual(self.prompted(), [])

    def test_opener_item_session_gets_nothing(self):
        """An old note's opened_by naming an idle item session: that session is no hub, so no FYI at all."""
        self.herdr.tab("1", "shell")
        self.claude("work:other", ws="w3", session=OPENER, cwd=str(self.root / "work" / "x" / "probe"))
        self.assertEqual(self.nudge(), NONE_OPEN)
        self.assertEqual(self.prompted(), [])

    def test_herdr_error_is_reported_not_raised(self):
        fake = self.herdr

        def broken(*args):
            return ({"unexpected": []}, None) if args[:2] == ("tab", "list") else fake(*args)
        self.hub.herdr_try = broken
        what, detail = self.nudge()
        self.assertEqual(what, "error")
        self.assertIn("herdr", detail)

    def test_no_herdr(self):
        self.hub.herdr_running = lambda: False
        self.assertEqual(self.nudge(), ("error", "herdr not running"))

    def test_notification_says_when_nobody_was_told(self):
        item = teardown.Item(self.hub, "x/probe")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            item.finish("self", {"cancelled": False}, ["worktree removed"], [], removed=True)
        shown = next(c for c in self.herdr.calls if c[:2] == ("notification", "show"))
        self.assertIn("FYI not sent (no hub session open): see items/inbox.md", shown[shown.index("--body") + 1])
        self.assertIn("FYI not sent: no hub session open", out.getvalue())
        self.assertTrue((self.hub.items / "x" / "done" / "probe.md").exists())


if __name__ == "__main__":
    unittest.main()
