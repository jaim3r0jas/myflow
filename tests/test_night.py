"""The night shift (lib/night.py): which candidates qualify, what the night guard denies, the flags a night unit's
Claude starts with, what one tick does with each unit (against a fake herdr), the cron line, the shift file and the
morning report, and that `myflow status` counts night units apart from wip_limit.

Run from the repo root: python3 -m unittest discover -s tests
"""
import contextlib
import datetime
import io
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
os.environ.pop("HC_TERMINAL_ID", None)   # these drive herdr, even when the suite runs in a Herdr.app terminal
os.environ.pop("MYFLOW_DRIVER", None)
sys.path.insert(0, str(Path(__file__).resolve().parent))
import night   # noqa: E402
import sync    # noqa: E402
from test_hub_tabs import Fixture   # noqa: E402
from test_talk_tabs import FakeHerdr   # noqa: E402

CRITERIA = "\n## Acceptance criteria\n- [ ] it works\n"


class Judge(unittest.TestCase):
    def test_a_clear_issue_with_criteria_is_ok(self):
        self.assertEqual(night.judge("Add a --json flag to status" + CRITERIA), ("ok", []))

    def test_secret_managers_and_databases_drop_it(self):
        for text in ("Read the token with `op read op://vault/x`", "Unlock it with bw unlock first",
                     "Query the database for stale rows", "Check psql on the replica", "Fix the staging db config",
                     "Needs a login to the admin panel", "Then deploy to the cluster"):
            verdict, why = night.judge(text + CRITERIA)
            self.assertEqual(verdict, "drop", text)
            self.assertTrue(why, text)

    def test_labels_and_other_assignees_drop_it(self):
        self.assertEqual(night.judge("x" + CRITERIA, labels=["needs-user"])[0], "drop")
        self.assertEqual(night.judge("x" + CRITERIA, assignees=["someone"], me="me")[0], "drop")
        self.assertEqual(night.judge("x" + CRITERIA, assignees=["me"], me="me")[0], "ok")

    def test_night_ok_vouches_for_a_pattern_hit(self):
        verdict, why = night.judge("Document the login page" + CRITERIA, labels=["night-ok"])
        self.assertEqual(verdict, "ok")
        self.assertIn("night-ok overrides", why[0])

    def test_open_decisions_no_criteria_or_no_ci_make_it_plan_only(self):
        self.assertEqual(night.judge("Pick option A or B" + CRITERIA)[0], "plan-only")
        self.assertEqual(night.judge("Do something nice")[0], "plan-only")
        self.assertEqual(night.judge("x\n- [ ] should it be async?\n")[0], "plan-only")
        self.assertEqual(night.judge("x" + CRITERIA, has_ci=False)[0], "plan-only")
        self.assertEqual(night.judge("x" + CRITERIA, has_ci=False, needs_code=False)[0], "ok")

    def test_extra_patterns_from_flow_json(self):
        self.assertEqual(night.judge("touch the billing service" + CRITERIA, extra=[r"\bbilling\b"])[0], "drop")


class Notes(unittest.TestCase):
    def test_the_last_marker_wins_and_decisions_and_blockers_are_read(self):
        text = ("---\nitem: a\n---\nx\n\n## Plan\nsteps\n\n## Night\n- decision: kept the old flag name\n"
                "night: continuing CI run 42\nblocker: needs the staging DB\nnight: parked needs the staging DB\n")
        marker, reason, decisions, blockers = night.night_state(text)
        self.assertEqual((marker, reason), ("parked", "needs the staging DB"))
        self.assertEqual(decisions, ["kept the old flag name"])
        self.assertEqual(blockers, ["needs the staging DB"])

    def test_only_the_shifts_own_block_counts(self):
        text = "x\n## Night\n\n### n0\ndecision: old\nnight: done old PR\n\n### n1\nnight: continuing CI\n"
        self.assertEqual(night.night_state(text, "n1"), ("continuing", "CI", [], []))
        self.assertEqual(night.night_state(text, "n2"), (None, "", [], []))

    def test_a_new_shift_opens_its_own_block(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            note = Path(d) / "a.md"
            note.write_text("---\nitem: a\n---\nx\n\n## Night\n\n### n0\nnight: done old\n\n## Outcome\nkept\n")
            night.open_night_block(note, "n1")
            night.open_night_block(note, "n1")   # once
            text = note.read_text()
            self.assertEqual(text.count("### n1"), 1)
            self.assertLess(text.index("### n1"), text.index("## Outcome"))
            self.assertEqual(night.night_state(text, "n1")[0], None)
            note.write_text("---\nitem: b\n---\nx\n")
            night.open_night_block(note, "n1")
            self.assertIn("## Night\n\n### n1", note.read_text())

    def test_no_night_section(self):
        self.assertEqual(night.night_state("---\nitem: a\n---\nx\n"), (None, "", [], []))

    def test_a_plan_under_review_is_not_approved(self):
        self.assertTrue(night.plan_approved("x\n## Plan\n1. do it\n"))
        self.assertFalse(night.plan_approved("x\n## Plan\n**Proposal v2, under review**\n"))
        self.assertFalse(night.plan_approved("x\n## Plan\nProposal, awaiting approval\n"))
        self.assertFalse(night.plan_approved("x\n## Notes\n"))


class Guard(unittest.TestCase):
    def test_denied(self):
        for cmd in ("bw get password x", "export T=$(op read op://v/i/f)", "cd /x && psql -c 'select 1'",
                    "env FOO=1 bw unlock", "timeout 5 ssh host uptime", "gh auth login -w", "xdg-open http://x",
                    "uv run mysql", "echo ok\nkubectl get pods", "FOO=1 op run -- make",
                    "# fetch creds\nbw get password prod-db", 'export PGPASSWORD="$(op read op://x/db)"',
                    'psql "$(bw get item db)"', 'echo "`op read x`"', "x=$(echo $(bw get y))"):
            self.assertIsNotNone(night.guard_verdict(cmd), cmd)

    def test_allowed(self):
        for cmd in ("git status", "gh auth status", "gh pr create --draft", "git commit -m 'fix; open the door'",
                    "cat <<EOF > notes.md\nopen questions\nbw is not run here\nEOF", "echo op", "grep -r psql src",
                    "myflow gh-check", "ls # ssh later", 'echo "$(git rev-parse HEAD)"'):
            self.assertIsNone(night.guard_verdict(cmd), cmd)

    def test_hook_output_denies_with_the_way_out(self):
        out = io.StringIO()
        event = json.dumps({"tool_name": "Bash", "tool_input": {"command": "op read op://x"}})
        with mock.patch.object(sys, "stdin", io.StringIO(event)), contextlib.redirect_stdout(out):
            night.guard()
        res = json.loads(out.getvalue())["hookSpecificOutput"]
        self.assertEqual(res["permissionDecision"], "deny")
        self.assertIn("night: parked", res["permissionDecisionReason"])

    def test_hook_is_silent_for_other_tools_and_bad_input(self):
        for stdin in (json.dumps({"tool_name": "Edit", "tool_input": {"file_path": "x"}}), "not json"):
            out = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO(stdin)), contextlib.redirect_stdout(out):
                night.guard()
            self.assertEqual(out.getvalue(), "")


class Herdr(FakeHerdr):
    """FakeHerdr that also answers `agent read` and records prompts."""

    def __call__(self, *args):
        if args[:2] == ("agent", "read"):
            self.calls.append(args)
            return {"text": "Do you want to run `psql`?\n> 1. Yes\n  2. No"}, None
        return super().__call__(*args)

    def prompts(self, target=None):
        return [c[3] for c in self.calls if c[:2] == ("agent", "prompt") and (target is None or c[2] == target)]


class Shift(Fixture):
    """A hub with base x, a running shift file and night units whose notes live in items/x/."""

    def setUp(self):
        super().setUp()
        self.herdr = Herdr(self.path)
        self.hub.herdr_try = self.herdr
        self.hub.herdr_running = lambda: True
        self.hub.herdr_try.workspaces.append({"workspace_id": "w0", "label": "t"})
        self.started = []
        patches = [mock.patch("night.start_unit", side_effect=self.fake_start),
                   mock.patch("night.run_sync", return_value=(0, "started")),
                   mock.patch("night.remove_cron", return_value=True),
                   mock.patch("night.fyi", return_value=None),
                   mock.patch("night.read_usage", return_value=10.0),
                   mock.patch("night.pr_state", return_value=None)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.end = night.now() + datetime.timedelta(hours=6)

    def fake_start(self, hub, data, unit, found):
        self.started.append(unit["id"])
        return True, f"started {unit['id']}"

    def unit(self, item, state="running", marker=None, status="idle", pane=True, age=60, **extra):
        """A night unit with a note (its `## Night` ending in marker) and, with pane, its agent in a tab."""
        note = self.hub.items / "x" / f"{item}.md"
        note.parent.mkdir(parents=True, exist_ok=True)
        body = f"---\nitem: {item}\nrepo: x\nlabel: {item}\nagent: {item}\nstatus: active\nnight: n1\n---\nA unit.\n"
        body += "\n## Night\n\n### n0\nnight: done an older night\n\n### n1\n" + (f"night: {marker}\n" if marker else "")
        note.write_text(body)
        old = time.time() - age * 60
        os.utime(note, (old, old))
        if pane:
            (p,) = self.herdr.tab(f"work:{item}", f"claude:{item}", ws="w2")
            next(x for x in self.herdr.panes if x["pane_id"] == p)["agent_status"] = status
        return {"id": item, "base": "x", "source": "issue", "stop": "pr", "title": item, "state": state,
                "note": f"items/x/{item}.md", "item": f"x/{item}", "agent": item, "nudges": 0, "resumed": 0,
                "reason": "", **extra}

    def shift(self, *units, end=None, max_parallel=2):
        data = {"date": "n1", "started": night.stamp(), "state": "running", "end": night.stamp(end or self.end),
                "max_parallel": max_parallel, "usage_stop": 80.0, "mode": "auto", "supervisor": None,
                "units": list(units), "events": []}
        night.save(night.night_dir(self.hub) / "n1.json", data)
        return data

    def tick(self):
        actions, flags = night.tick(self.hub)
        return actions, flags, night.load(night.night_dir(self.hub) / "n1.json")

    def by_id(self, data, uid):
        return next(u for u in data["units"] if u["id"] == uid)

    def test_done_frees_the_slot_for_the_next_unit(self):
        self.shift(self.unit("a", marker="done draft PR #3, CI green"), self.unit("b"),
                   {"id": "c", "base": "x", "source": "issue", "stop": "plan", "state": "queued", "nudges": 0})
        _, _, data = self.tick()
        self.assertEqual(self.by_id(data, "a")["state"], "done")
        self.assertEqual(self.by_id(data, "a")["reason"], "draft PR #3, CI green")
        self.assertEqual(self.started, ["c"])
        self.assertEqual(self.by_id(data, "c")["state"], "running")

    def test_never_more_than_max_parallel(self):
        queued = [{"id": f"q{i}", "base": "x", "source": "issue", "stop": "plan", "state": "queued", "nudges": 0}
                  for i in range(3)]
        self.shift(self.unit("a", status="working", age=1), *queued)
        self.tick()
        self.assertEqual(self.started, ["q0"])

    def test_parked_by_its_agent(self):
        self.shift(self.unit("a", marker="parked needs op"))
        _, _, data = self.tick()
        self.assertEqual((self.by_id(data, "a")["state"], self.by_id(data, "a")["reason"]), ("parked", "needs op"))

    def test_blocked_is_parked_with_its_screen_and_never_answered(self):
        self.shift(self.unit("a", status="blocked"))
        _, flags, data = self.tick()
        unit = self.by_id(data, "a")
        self.assertEqual(unit["state"], "parked")
        self.assertIn("psql", unit["screen"])
        self.assertEqual(flags[0]["kind"], "blocked")
        self.assertEqual(self.herdr.prompts(), [])

    def test_idle_without_a_marker_is_nudged_then_parked_as_stalled(self):
        self.shift(self.unit("a", age=30))
        _, _, data = self.tick()
        self.assertEqual(self.by_id(data, "a")["nudges"], 1)
        self.assertEqual(len(self.herdr.prompts("a")), 1)
        self.assertIn("night: parked", self.herdr.prompts("a")[0])
        data["units"][0]["nudges"] = 2
        data["units"][0]["nudged_at"] = time.time()
        night.save(night.night_dir(self.hub) / "n1.json", data)
        _, flags, data = self.tick()
        self.assertEqual(self.by_id(data, "a")["state"], "parked")
        self.assertIn("stalled", self.by_id(data, "a")["reason"])
        self.assertEqual(len(self.herdr.prompts("a")), 1)

    def test_recently_active_or_waiting_on_ci_is_left_alone(self):
        self.shift(self.unit("a", age=2), self.unit("b", marker="continuing CI run 7", age=30))
        _, _, data = self.tick()
        self.assertEqual(self.herdr.prompts(), [])
        self.assertEqual([u["state"] for u in data["units"]], ["running", "running"])

    def test_a_gone_agent_is_resumed_once_then_parked(self):
        self.shift(self.unit("a", pane=False), self.unit("b", status="working", age=1))
        _, _, data = self.tick()
        self.assertEqual((self.by_id(data, "a")["state"], self.by_id(data, "a")["resumed"]), ("running", 1))
        night.run_sync.assert_called_with(self.hub, "--start", "x/a")
        _, _, data = self.tick()
        self.assertEqual(self.by_id(data, "a")["state"], "parked")

    def test_working_without_activity_is_flagged_then_parked_as_hung(self):
        self.shift(self.unit("a", status="working", age=50))
        _, flags, data = self.tick()
        self.assertEqual(flags[0]["kind"], "stuck")
        self.assertEqual(self.by_id(data, "a")["state"], "running")
        self.unit("a", status="working", age=100, pane=False)   # rewrite the note older
        _, _, data = self.tick()
        self.assertEqual(self.by_id(data, "a")["state"], "parked")

    def test_decisions_are_logged_once(self):
        u = self.unit("a", status="working", age=1)
        note = self.hub.items / "x" / "a.md"
        note.write_text(note.read_text() + "decision: kept the old name\n")
        self.shift(u)
        self.tick()
        _, _, data = self.tick()
        self.assertEqual([e["detail"] for e in data["events"] if e["what"] == "decision"], ["kept the old name"])

    def test_over_the_usage_stop_nothing_new_starts(self):
        night.read_usage.return_value = 91.0
        self.shift(self.unit("a", status="working", age=1),
                   {"id": "q", "base": "x", "source": "issue", "stop": "plan", "state": "queued", "nudges": 0})
        actions, _, data = self.tick()
        self.assertEqual(self.started, [])
        self.assertTrue(any("usage" in a for a in actions))

    def test_herdr_not_answering_judges_nothing(self):
        self.shift(self.unit("a", pane=False))
        self.herdr.panes = []
        actions, _, data = self.tick()
        self.assertEqual(self.by_id(data, "a")["state"], "running")
        night.run_sync.assert_not_called()

    def test_at_the_end_the_report_is_written_and_cron_removed(self):
        u = self.unit("a", marker="parked needs the staging DB", status="idle")
        note = self.hub.items / "x" / "a.md"
        note.write_text(note.read_text().replace("night: parked", "decision: used sqlite\nblocker: needs the staging "
                                                                   "DB\nnight: parked"))
        self.shift(u, {"id": "q", "base": "x", "source": "issue", "stop": "plan", "state": "queued", "title": "later",
                       "nudges": 0}, end=night.now() - datetime.timedelta(minutes=1))
        actions, _, data = self.tick()
        self.assertEqual(data["state"], "reported")
        self.assertEqual(self.started, [])
        night.remove_cron.assert_called_once()
        report = (night.night_dir(self.hub) / "n1.md").read_text()
        for part in ("## Waiting on you", "blocker: needs the staging DB", "## Not started", "later",
                     "## Decisions made on your behalf", "used sqlite", "## Timeline"):
            self.assertIn(part, report)
        self.assertIn("ended", night.status_line(self.hub))

    def test_herdr_down_at_the_end_still_ends_the_shift(self):
        self.shift(self.unit("a", pane=False), end=night.now() - datetime.timedelta(minutes=1))
        self.herdr.panes = []
        _, _, data = self.tick()
        self.assertEqual(data["state"], "reported")
        night.remove_cron.assert_called_once()
        self.assertTrue((night.night_dir(self.hub) / "n1.md").exists())

    def test_a_parked_agent_that_still_works_keeps_its_slot(self):
        self.shift(self.unit("a", state="parked", status="working", age=1), self.unit("b", status="working", age=1),
                   {"id": "q", "base": "x", "source": "issue", "stop": "plan", "state": "queued", "nudges": 0})
        self.tick()
        self.assertEqual(self.started, [])

    def test_a_parked_unit_that_finishes_after_all_is_done(self):
        self.shift(self.unit("a", state="parked", marker="done draft PR", status="idle", age=1))
        _, _, data = self.tick()
        self.assertEqual((self.by_id(data, "a")["state"], self.by_id(data, "a")["reason"]), ("done", "draft PR"))

    def test_stop_ends_the_shift(self):
        self.shift(self.unit("a", status="working", age=1))
        with mock.patch.object(sys, "argv", ["night.py", "stop"]), \
                mock.patch("night.Hub", return_value=self.hub), contextlib.redirect_stdout(io.StringIO()):
            night.main()
        data = night.load(night.night_dir(self.hub) / "n1.json")
        self.assertEqual(data["state"], "reported")
        self.assertTrue(any(e["what"] == "stopped" for e in data["events"]))

    def test_a_second_tick_waits_for_the_lock(self):
        import fcntl
        self.shift(self.unit("a"))
        night.night_dir(self.hub).mkdir(parents=True, exist_ok=True)
        with open(night.night_dir(self.hub) / ".lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            actions, _ = night.tick(self.hub)
        self.assertEqual(actions, ["another tick is running"])

    def test_park_and_mode_from_the_cli(self):
        self.shift(self.unit("a", status="working", age=1))
        with mock.patch.object(sys, "argv", ["night.py", "park", "a", "waits on a staging login"]), \
                mock.patch("night.Hub", return_value=self.hub), contextlib.redirect_stdout(io.StringIO()):
            night.main()
        with mock.patch.object(sys, "argv", ["night.py", "mode", "full"]), \
                mock.patch("night.Hub", return_value=self.hub), contextlib.redirect_stdout(io.StringIO()):
            night.main()
        data = night.load(night.night_dir(self.hub) / "n1.json")
        self.assertEqual(self.by_id(data, "a")["reason"], "waits on a staging login")
        self.assertEqual(data["mode"], "full")

    def test_status_json_has_what_a_dashboard_shows(self):
        u = self.unit("a", status="working", age=1)
        note = self.hub.items / "x" / "a.md"
        note.write_text(note.read_text() + "decision: kept it small\n")
        data = self.shift(u)
        with mock.patch("night.cron_installed", return_value=True):
            res = night.status_json(self.hub, data)
        self.assertEqual(res["counts"]["running"], 1)
        self.assertEqual(res["units"][0]["agent_status"], "working")
        self.assertEqual(res["units"][0]["decisions"], ["kept it small"])
        self.assertTrue(res["cron"])


class ClaudeArgs(Fixture):
    def shift(self, mode, state="running"):
        night.save(night.night_dir(self.hub) / "n1.json", {"date": "n1", "state": state, "mode": mode, "units": []})

    def test_only_while_its_shift_runs(self):
        self.assertEqual(night.claude_args(self.hub, {"night": "n1"}), [])
        self.shift("auto", state="reported")
        self.assertEqual(night.claude_args(self.hub, {"night": "n1"}), [])

    def test_auto_mode_with_the_guard_and_no_questions(self):
        self.shift("auto")
        args = night.claude_args(self.hub, {"night": "n1"})
        self.assertEqual(args[args.index("--permission-mode") + 1], "auto")
        self.assertIn("AskUserQuestion", args[args.index("--disallowedTools") + 1])
        settings = json.loads(Path(args[args.index("--settings") + 1]).read_text())
        self.assertIn("night-guard" if "launch" in json.dumps(settings) else "guard",
                      settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
        self.assertNotIn("skipDangerousModePermissionPrompt", settings)
        self.assertIn("--append-system-prompt-file", args)

    def test_full_mode_bypasses_permissions_without_its_dialog(self):
        self.shift("full")
        args = night.claude_args(self.hub, {"night": "n1"})
        self.assertEqual(args[args.index("--permission-mode") + 1], "bypassPermissions")
        settings = json.loads(Path(args[args.index("--settings") + 1]).read_text())
        self.assertTrue(settings["skipDangerousModePermissionPrompt"])

    def test_shift_settings_files_are_not_shifts(self):
        self.shift("full")
        night.claude_args(self.hub, {"night": "n1"})
        self.assertEqual([f.name for f in night.shifts(self.hub)], ["n1.json"])


class StartAndCron(Fixture):
    def test_start_saves_the_shift_and_installs_cron(self):
        draft = self.tmp / "draft.json"
        draft.write_text(json.dumps({"end": "07:30", "units": [
            {"id": "gh-1", "base": "x", "source": "issue", "ref": "u", "title": "t", "stop": "pr", "approved": True}]}))
        with mock.patch("night.install_cron", return_value="cron: tick every 10 min") as cron, \
                contextlib.redirect_stdout(io.StringIO()):
            path = night.start(self.hub, draft, my_pane="w0:p1")
        data = night.load(path)
        self.assertEqual((data["state"], data["supervisor"], data["max_parallel"]), ("running", "w0:p1", 2))
        self.assertEqual(data["units"][0]["state"], "queued")
        self.assertTrue(data["units"][0]["approved"])
        self.assertEqual(night.parse(data["end"]).strftime("%H:%M"), "07:30")
        self.assertGreater(night.parse(data["end"]), night.now())
        cron.assert_called_once()
        with self.assertRaises(SystemExit):   # one shift at a time
            night.start(self.hub, draft)

    def test_a_bad_stop_or_base_is_refused(self):
        for unit in ({"id": "a", "base": "nope", "stop": "pr"}, {"id": "a", "base": "x", "stop": "merge"}):
            draft = self.tmp / "draft.json"
            draft.write_text(json.dumps({"units": [unit]}))
            with self.assertRaises(SystemExit):
                night.start(self.hub, draft)

    def test_cron_line_carries_the_hub_and_its_driver(self):
        line = night.cron_line(self.hub, 10)
        self.assertTrue(line.startswith("*/10 * * * * "))
        self.assertIn(f"FLOW_HUB={self.hub.root}", line)
        self.assertIn("MYFLOW_DRIVER=herdr", line)
        self.assertIn("night tick", line)
        self.assertTrue(night.ours(line, self.hub))

    def test_install_and_remove_keep_other_lines(self):
        tab = ["0 3 * * * backup"]
        with mock.patch("night.crontab_lines", side_effect=lambda: list(tab)), \
                mock.patch("night.set_crontab", side_effect=lambda lines: (tab.__setitem__(slice(None), lines),
                                                                           (True, ""))[1]):
            night.install_cron(self.hub, 10)
            night.install_cron(self.hub, 10)   # never twice
            self.assertEqual(len(tab), 2)
            self.assertTrue(night.cron_installed(self.hub))
            self.assertTrue(night.remove_cron(self.hub))
            self.assertEqual(tab, ["0 3 * * * backup"])

    def test_an_unreadable_crontab_is_never_replaced(self):
        with mock.patch("night.crontab_lines", return_value=None), mock.patch("night.set_crontab") as write:
            self.assertIn("not installed", night.install_cron(self.hub, 10))
            self.assertFalse(night.remove_cron(self.hub))
            write.assert_not_called()

    def test_no_crontab_yet_is_an_empty_one(self):
        with mock.patch("night.flowlib.sh", return_value=(1, "", "no crontab for someone")):
            self.assertEqual(night.crontab_lines(), [])
        with mock.patch("night.flowlib.sh", return_value=(1, "", "crontab: permission denied")):
            self.assertIsNone(night.crontab_lines())

    def test_the_driver_can_be_forced_for_cron(self):
        with mock.patch.dict(os.environ, {"MYFLOW_DRIVER": "app"}):
            self.assertEqual(self.hub.driver, "app")


class Kickoff(Fixture):
    def kickoff(self, **unit):
        u = {"id": "gh-1", "base": "x", "source": "issue", "stop": "pr", "note": "items/x/gh-1.md", "title": "T", **unit}
        data = {"date": "n1", "end": night.stamp(night.now())}
        return night.kickoff(self.hub, data, u, {"item": "gh-1", "branch": "feat/gh-1/t"}, self.hub.work / "x" / "gh-1")

    def test_pre_approved_goes_to_a_draft_pr(self):
        text = self.kickoff(approved=True)
        self.assertIn("pre-approved", text)
        self.assertIn("DRAFT PR", text)
        self.assertIn("night: parked", text)
        self.assertIn("decision:", text)

    def test_not_approved_stops_at_a_plan(self):
        text = self.kickoff(approved=False)
        self.assertIn("Proposal, awaiting approval", text)
        self.assertNotIn("DRAFT PR", text)

    def test_an_item_with_an_approved_plan_continues(self):
        self.assertIn("Your plan under `## Plan` is approved", self.kickoff(source="item"))


class Candidates(Fixture):
    def setUp(self):
        super().setUp()
        git = lambda *a: subprocess.run(["git", "-C", str(self.path), "-c", "maintenance.auto=false", *a],
                                        capture_output=True, check=True)
        git("init", "-q")
        git("remote", "add", "origin", "https://github.com/o/r.git")
        (self.path / ".github" / "workflows").mkdir(parents=True)
        (self.path / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
        self.hub.herdr_running = lambda: False
        notes = self.hub.items / "x"
        notes.mkdir(parents=True)
        (notes / "gh-1.md").write_text("---\nitem: gh-1\nrepo: x\nbranch: feat/gh-1/a\nlabel: a\nagent: a\n"
                                       "ticket: https://github.com/o/r/issues/1\nstatus: active\n---\nA.\n\n## Plan\n"
                                       "1. do it\n" + CRITERIA)
        (notes / "claude-md-backlog.md").write_text("# backlog\n\n- 2026-12-01 (gh-1): a lesson\n")
        issues = [
            {"number": 1, "title": "claimed", "body": "", "labels": [], "assignees": [],
             "url": "https://github.com/o/r/issues/1"},
            {"number": 2, "title": "Add --json", "body": CRITERIA, "labels": [], "assignees": [],
             "url": "https://github.com/o/r/issues/2"},
            {"number": 3, "title": "Query the database", "body": CRITERIA, "labels": [], "assignees": [],
             "url": "https://github.com/o/r/issues/3"},
        ]
        answers = lambda *a: {"login": "me"} if a[:2] == ("api", "user") else issues if a[0] == "issue" else []
        p = mock.patch("night.gh_json", side_effect=answers)
        p.start()
        self.addCleanup(p.stop)

    def test_sources_and_verdicts(self):
        units = {u["id"]: u for u in night.candidates(self.hub)}
        self.assertEqual((units["gh-1"]["source"], units["gh-1"]["stop"], units["gh-1"]["verdict"]),
                         ("item", "pr", "ok"))
        self.assertEqual((units["gh-2"]["verdict"], units["gh-2"]["stop"], units["gh-2"]["approvable"]),
                         ("ok", "plan", True))
        self.assertEqual(units["gh-3"]["verdict"], "drop")
        self.assertEqual(units["claude-md"]["stop"], "pr")
        self.assertEqual(sum(u["id"] == "gh-1" for u in units.values()), 1)   # the claimed issue is the item


class Status(Fixture):
    def test_night_units_count_apart_from_the_wip_limit(self):
        herdr = FakeHerdr(self.path)
        self.hub.herdr_try = herdr
        night.save(night.night_dir(self.hub) / "n1.json", {"date": "n1", "state": "running", "units": []})
        night.save(night.night_dir(self.hub) / "n0.json", {"date": "n0", "state": "reported", "units": []})
        s = sync.Sync(self.hub, status=True)
        s.item_row("idle", "a", "a", 0, {"night": "n1"})
        s.item_row("idle", "b", "b", 0, {})
        s.item_row("idle", "c", "c", 0, {"night": "n0"})   # its shift ended: back under the limit
        self.assertEqual((s.active, s.night), (2, 1))
        self.assertIn("[night n1]", s.rows[0][1])


if __name__ == "__main__":
    unittest.main()
