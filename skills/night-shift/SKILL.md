---
name: night-shift
description: Plan and run a myflow night shift from a hub - unattended work sessions while the user is away. Read as "/night-shift [until <HH:MM>] [on <base>,...]". Phase 1 picks units of work an agent can finish without the user (no secrets, databases, logins, dialogs or open decisions), phase 2 presents the night's plan and adjusts it with the user, phase 3 starts the units and supervises them through the night (this session becomes the supervisor, with a cron'd tick as heartbeat), ending with a morning report. Also "/night-shift supervise" (one supervision round, what /loop runs), "/night-shift status", "/night-shift stop" and "/night-shift report". Use when the user says "night shift", "work while I sleep", "overnight", "run these tonight" or asks for the night's report.
---

# Night shift

Usage reads as a sentence:

```
/night-shift [until <HH:MM>] [on <base>[,<base>...]]    plan tonight's shift, then run it
/night-shift supervise                                  one supervision round (what the loop runs)
/night-shift status | stop | report                     the running shift, end it now, the morning report
```

Runs in a **hub session** (the hub root or a base workspace's first tab): it orchestrates and never does a unit's
work itself. Every command runs from the hub root: start each Bash call with `cd "$(myflow root)" &&`. The hub's
`CLAUDE.md` adds to and wins over what follows, except the night rules below: tonight nobody answers.

`myflow night` is the mechanical half (`myflow night --help`); this skill is the judgment around it.

## The night rules (what every unit is held to)

- **Nothing that needs the user.** A unit that would block on a secret (Bitwarden `bw`, 1Password `op`, any vault),
  a database or live service, a login or browser auth, a permission or startup dialog, or an open product decision is
  dropped at pick time, or parked with a note when found mid-run. Never worked around.
- **Agents never merge.** A unit stops at one of: `pr` (a draft PR with green CI), `ci-fix` (fixes pushed to an
  existing PR), `plan` (a plan in the note, awaiting approval), `notes` (findings), `review-draft` (never posted).
- **The hub's rules still hold**: tests where the hub runs them (a CI-only hub: never on this machine), the
  verification and `/code-review` before a PR, one item note per unit.
- **This session never answers an agent's prompt, question or dialog**, and sends units only the kickoff and the
  fixed nudge `myflow night tick` sends. A blocked unit is parked, not unblocked.

## 1. Pick

```bash
myflow gh-check                    # every unit relies on gh: a login problem goes to the user now, not at 3am
myflow status                      # what runs; a unit can't take an item whose agent is working or blocked
myflow night candidates [--base B,...] --json
```

`candidates` gathers active items (an approved `## Plan` → `pr`; a red or change-requested PR → `ci-fix`; no plan →
`plan`), open issues of every base on GitHub (not claimed by an item; `plan`, or `pr` if the user pre-approves it),
talk items (`notes`) and each base's `items/<base>/claude-md-backlog.md` (`pr`). Each comes with a verdict and why:

- `drop`: a blocker pattern in its text (secret managers, credentials, database clients and queries, prod or
  staging, logins, deploy/release/publish, posting for the user), a label like `needs-user`/`question`/`blocked`,
  assigned to someone else, its agent busy, or its plan still awaiting approval. The label `night-ok` vouches for a
  candidate the patterns would drop.
- `plan-only`: an open decision (`TBD`, "decide", options), no acceptance criteria, or no CI to prove the tests.
- `ok`: an issue marked `approvable` can go to a draft PR if the user pre-approves it in phase 2.

The command is a heuristic: **read every `ok` and borderline candidate yourself** (the issue with its comments, the
plan, the code it touches) and drop or downgrade what would still need the user: a test that needs a running
service, a migration against real data, a change two candidates would make to the same files (keep one), work that
another active item is doing. Keep a short reason for each choice.

## 2. Present and discuss

Show one table and the drops, then settle it with the user:

```
Night shift 2026-12-16, until 07:30, 2 at once, mode auto (5h usage 12%)
 #  unit        base    source          stop                      why it qualifies
 1  gh-13       myflow  item, plan      draft PR, CI green        plan approved, criteria testable in CI
 2  gh-17       myflow  issue           plan only (approvable)    clear criteria; needs your OK for a PR
 3  claude-md   myflow  backlog (3)     draft PR, CI green        docs only
 dropped: gh-21 (needs `op` to read the staging DB), gh-19 (open decision: "option A or B?")
```

Ask with `AskUserQuestion`: which units go (`multiSelect`, the likely ones first), which `approvable` issues are
**pre-approved** to go straight to a draft PR (default: a plan only), the end time (default `night.end` in
`flow.json`, 07:30), the order. The defaults: 2 units at once, nothing new starts above 80% of the 5h usage window,
permission mode `auto` (Claude's auto mode); `full` (bypassPermissions: full autonomy) only when the user asks for
it. Night units count apart from `wip_limit`.

Then write the draft to the scratchpad and start:

```json
{"end": "07:30", "max_parallel": 2, "usage_stop": 80, "mode": "auto",
 "units": [{"id": "gh-13", "base": "myflow", "source": "item", "ref": "<issue url>", "title": "...",
            "note": "items/myflow/gh-13.md", "stop": "pr"},
           {"id": "gh-17", "base": "myflow", "source": "issue", "ref": "<issue url>", "title": "...",
            "stop": "pr", "approved": true}]}
```

Take each unit's fields from `candidates --json` (`note` for an existing item; `source`, `ref`, `title`), with the
stop and `approved` the user chose. An issue left un-approved has `"stop": "plan"`.

## 3. Run and manage

```bash
myflow night start <scratchpad>/night-draft.json
```

It saves `items/night/<date>.json`, installs a cron line that runs `myflow night tick` every 10 minutes (the
heartbeat that keeps the night going if this session dies), records this pane as the supervisor and runs the first
tick, which starts the first units the way `work-on` does: a worktree and note per new item (an issue's item ID per
`night.issue_id`, `gh-<n>`), its Claude with `--permission-mode auto` (or `bypassPermissions` in `full` mode),
`AskUserQuestion` and `ExitPlanMode` disallowed, the night rules appended to its system prompt and the **night
guard** (a PreToolUse hook denying `bw`, `op`, database clients, logins, `open`, `ssh` ...), then a kickoff with its
stopping point and the rules. An existing item's idle agent is restarted with those flags (`/exit`, then resumed).

Then make this session the supervisor: invoke the `loop` skill with `/night-shift supervise` and no interval (it
paces itself). Tell the user the shift runs, the units started, the end time, and that this tab must stay open
(cron goes on without it). This session should run in auto mode, or allow `myflow night *`, so its own ticks never
wait on a prompt.

### /night-shift supervise (one round)

1. `myflow night tick --json`. Its `actions` say what it did: units done or parked by their agent (from the
   `night: done|parked|continuing` marker they keep under `## Night`), idle ones nudged (at most `night.nudges`,
   then parked as stalled), blocked ones parked with their screen saved (never answered), gone ones resumed once,
   decisions logged, the next queued units started within `max_parallel` and the usage stop. Its `flags` are yours:
   - `blocked` / `stalled`: read the screen excerpt and record a one-line "waiting on you" with
     `myflow night park <unit> "<what it waits on>"` (it replaces the reason). Never answer the prompt.
   - `stuck` (working, no activity for `stuck_minutes`): read the end of its transcript or
     `myflow herdr agent read <agent> --lines 60`. Leave it if it is making progress (a long build in CI, a big
     refactor); park it with a reason if it loops.
2. If `state` is no longer `running` (the end time passed, or `stop`): the report is written; stop the loop
   (ScheduleWakeup with `stop: true`) and tell the user where the report is.
3. Otherwise schedule the next round: about 15 minutes (900 s), sooner (300 s) right after units started.

Keep each round short: no exploring, no fixing a unit's work. If a unit needs more than a park reason, it waits for
the morning.

## Mode, stop, status, report

- `myflow night mode auto|full`: the permission mode units start with from now on (running ones keep theirs).
- `myflow night stop`: the end is now; nothing new starts, the report is written, the cron line removed. Running
  agents are left alone.
- `myflow night status [--json]`: per unit its state, live agent state, marker, blockers and decisions; the JSON is
  what a dashboard (a herdr mod) reads.
- `myflow night report [<date>]`: `items/night/<date>.md`. At the end time tick writes it, removes the cron line and
  sends an FYI to a free hub session; `myflow status` (and so the next hub welcome) shows a `night` line for it.

## The morning

The report groups units: **Ready for you** (draft PRs with their CI, plans to approve), **Waiting on you** (parked:
the blocker and what was on screen), **Still running**, **Not started**, then the **decisions made on your behalf**
and the timeline. Night units stay active items (counted apart from `wip_limit`): the user reviews each, approves a
plan or a PR, and resumes it with `/work-on <item>` or closes it with `/wrap-up <item> [cancel]`.
