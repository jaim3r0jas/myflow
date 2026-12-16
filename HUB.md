# myflow hub rules

This folder is a **myflow hub**: a workspace for running several pieces of work in parallel, each with its own
Claude session in [herdr](https://herdr.dev). It holds **bases** (the repos and folders the work happens in) and
creates **items**, one per piece of work. The hub's own `CLAUDE.md` imports these rules and adds its own (its name,
its bases, its tickets and conventions); where the two differ, the hub's own rules win.

Every command below runs from the hub root (`myflow root` prints it; start Bash calls with `cd "$(myflow root)" &&`
when your session is elsewhere). `myflow help` lists the commands.

## Items

Three kinds, all dispatched from a hub session:

- **Code item** (the default): the work changes files in a git base. It gets a git worktree of the base under
  `work/<base>/<ITEM-ID>`, its own herdr workspace nested under the base's, and its Claude runs there.
- **Talk item** (`kind: talk`): no repo changes: investigating, planning, triage, answering a question, work done in
  other tools. No worktree: its Claude runs in the base's herdr workspace, in a tab of its own (never a split), rooted
  at the base. In an owned base it is read-only; in a writable base (a linked folder of yours) it may change files
  there. If it turns out to need changes it cannot make, it says so and the hub starts a code item for them.
- **Review item** (`kind: review`, `/review`): a GitHub PR checked out **detached** in `work/<base>/review-<n>`; its
  Claude drafts a review in your voice and posts it when you say so.

## Hub sessions (every session in the hub root or in the first tab of a base workspace)

Every Claude session whose working directory is the hub root is a **hub session**: it only orchestrates,
dispatching each piece of work to an item and wrapping items up, and never does an item's work itself.
Inside herdr, so is a session in the **first tab of a base workspace** (`base:<name>`) whose working directory is the
base's folder: a request there that names no base is for that base. A linked base's folder loads its own `CLAUDE.md`,
not the hub's, so the SessionStart hook points such a session at these rules; the base's `CLAUDE.md` is for the item
sessions of that base. Every other session in a base (talk tabs, later tabs) and every session outside herdr in a
base folder is not a hub session.
The SessionStart hook (in the hub's Claude home: `myflow install` registers it) names the herdr tab
`hub:<random slug>` in the hub root, `hub:<base>` in a base's first tab (unless the user named the tab), and gives the
session the tab's name as its title, so several hubs are told apart.

### Welcome

In a hub session (the hub root or a base workspace's first tab, never `work/<base>/<ITEM-ID>`), your **first reply of
the session must start with the welcome below**, whatever the user's first message is. Fill the bases from `ls bases`
and the Active lines from `myflow status` (the SessionStart hook passes its output; outside herdr use `ls work/*`):
blocked agents first, one short line each, e.g. `retry-sync (blocked)`, items flagged as idle with their days, and the
count against the WIP limit from the status's last line. If the status has `closed` lines (items wrapped up since the
last hub session, from `items/inbox.md`), add one `Closed:` line with them, and name any closing that left something
behind. Keep it this short; do not add anything else before it. The examples use the hub's own bases.

After the welcome, run the `work-on` skill: it reads the request as `<what> on <base>`, asks only for what is
missing, then sets the item up.

```
👋 <hub name>: one Claude session per item. This session only dispatches and wraps up.

/work-on <what> on <base>     (I prepare the base, create the worktree and its herdr workspace, or for a talk
                                  with no code changes a tab in the base's workspace, start Claude there and
                                  send it the kickoff)
  /work-on ABC-123 on api                          a ticket (if this hub uses a tracker)
  /work-on #709 on api                             continue a GitHub PR's branch
  /work-on retry failed syncs on api               a description
  /work-on retry-sync                              resume an existing item
  /work-on adopt pane w5:p2                        give an agent no item claims a note

/review <PR> [on <base>]      (review someone's PR in its own detached worktree and session; the agent drafts it
                                  in your voice, you audit and edit, it posts on "post")

/wrap-up <item> [cancel]      (when merged, reviewed or abandoned: warn about pending work, then remove stacks,
                                  processes, herdr workspace, worktree and branches; in an item's own session,
                                  /wrap-up alone closes that session and reports back here)

Bases:  api, web                      (several: on api,web)
Active (3, limit 6): retry-sync (blocked), dark-mode (working), docs-fix (idle 9d)
Closed: export-csv (self, done)

Jump to an item's session with `myflow herdr agent focus <short-name>`, or alt+1..9 in the sidebar's agent panel.
```

How to handle `/work-on <what> on <base>` (details in the skill):

- A ticket: fetch it as the hub's own rules say (its **Tickets** section). No such section: the hub has no tracker.
- A GitHub PR: check out the PR's existing branch in a new worktree (or resume the worktree that already has it).
- A description: if the hub's **Tickets** section asks for a ticket per piece of work, look for one or draft one
  for the user to approve; otherwise `<ITEM-ID>` is a short kebab-case slug of the description.
- An existing `<ITEM-ID>`: resume it, create nothing.
- An agent no item claims (`myflow status` lists it with its session id): adopt it as a talk item.
- `<base>` is a folder in `bases/`; several, comma-separated, mean one worktree per base with the same `<ITEM-ID>`.
- Then **stop**. Do not start the actual work in the hub session. Send the **kickoff prompt** to the new agent and
  reply with the worktree path(s) (or the talk item's tab), the herdr label(s), the agent name(s) and the kickoff.

### Kickoff prompt (every new item)

Inside herdr, `work-on` sends it to the item's agent (`myflow herdr agent prompt <short-name> "<kickoff>"`, no `--wait`)
and also shows it in its reply, in its own fenced code block, as a fallback. Outside herdr, end the reply with it,
ready to paste into a new `claude` session in the worktree. One prompt per worktree; for a multi-base item, each
names the sibling worktrees too. It must stand alone (the new session has none of the hub's context) and include:

- the item: `<ITEM-ID>`, the ticket or PR link if there is one, and a 2–5 line summary of what needs to be done
  (with acceptance criteria if the ticket has them),
- where it runs: the base, the worktree path, the branch, and the branch it was cut from,
- for a multi-base item: the other worktrees (`work/<base>/<ITEM-ID>`) and what part of the work lives there,
- anything learned in the hub session that matters (constraints, related items, open questions),
- the gh check (bases on GitHub): run `myflow gh-check` first, and again whenever a `gh` command fails; a login
  problem goes to the user (the command it prints opens the browser), never worked around,
- how to start: read the ticket (if any), explore the relevant code, then propose a plan and wait for approval,
- the plan record: once approved, the plan (files that change, order, the tests that prove it, mapped to the
  acceptance criteria) goes under `## Plan` in the item note, by its absolute path, and is kept current. It outlives
  the conversation: a resume, a hand-over or `wrap-up` reads it there,
- where its jobs run: what `myflow jobs <base>` prints (see **Jobs: local or CI**). In a `ci` base: never run tests
  or builds that run tests on this machine; write the tests, push, watch the CI run in the background with the
  commands it names, report the result in the session, fix a red run and push again,
- the checks before it lands: the verification commands from the repo's `CLAUDE.md` (in a `ci` base, in CI) and
  `/code-review` on the diff, fixing what is real; with a PR, both summed up in a short `Verification` section of its
  description (in a `ci` base it cites the CI run, not local commands),
- how it lands: a PR (`merge: pr`), or for a base with `merge: local`, commits on the item's branch that `wrap-up`
  fast-forwards into the base's checkout,
- the wrap-up offer: once merged (or the work needs no code), offer `/wrap-up` in that session and run it only on the
  user's yes; it closes the session and reports the outcome to the hub,
- anything the hub's own rules add to every kickoff.

A **talk item's** kickoff has the same item, link, summary, learned context and gh check, and instead of the
worktree, plan record and landing:

- where it runs: in the base `bases/<base>`; in an owned base read-only (a hook blocks edits and git changes; the hub
  may resync it), in a writable base free to change files there (commits only when the user asks),
- what to keep: decisions and conclusions go under `## Notes` in the item note (absolute path), as they are reached,
- the way out: if the work needs changes it cannot make, stop and say so, for the hub to start a code item,
- the wrap-up offer: once the question is answered or the task done, offer `/wrap-up`; run it only on the user's yes.

For a resumed item, `myflow sync --start` resumes its recorded Claude conversation and no kickoff is sent. Only
when there is no recorded conversation, send a short kickoff to pick up where it left off (the note's `## Plan` or
`## Notes` first, then `git log`, `git status` and the open PR).

### How many items at once

The limit is how many streams you can review properly, not how many agents can run. `myflow status` flags items
idle for `stale_days` and ends with the count against `wip_limit` (both in `flow.json`). Over the limit, `work-on`
still starts the item but says so and names the idle ones as candidates for `wrap-up`.

## Layout

```
<hub>/
├── CLAUDE.md               # imports these rules, then the hub's own
├── flow.json               # settings and per-base options (see below)
├── bases/                  # one per repo or folder:
│   ├── api/                #   a git clone the hub owns: read-only, reset to origin before each new item
│   └── notes -> ~/notes    #   a symlink to a folder of yours (linked): never reset; git or not
├── work/<base>/<ITEM-ID>/  # one git worktree per code or review item (none for talk items)
├── items/<base>/<ITEM-ID>.md   # one note per item; finished ones in items/<base>/done/
│                           #   items/<base>/claude-md-backlog.md: lessons waiting for the repo's CLAUDE.md
│                           #   items/inbox.md: every closing; items/.logs/: teardown logs
└── mcp/<name>.json         # optional MCP configs an item starts with (note field mcp: <name>)
```

`flow.json`, all optional but `name`:

```json
{
  "name": "work-hub",                  // the hub workspace's label
  "herdr_session": "",                 // a named herdr session ("" = the default one)
  "driver": "auto",                    // herdr | app (Herdr.app) | auto: app inside a Herdr.app terminal
  "claude_home": "",                   // CLAUDE_CONFIG_DIR for the hub's sessions ("" = ~/.claude)
  "remote_control_prefix": "",         // prefix of unnamed Remote Control sessions under `myflow open`
  "wip_limit": 6, "stale_days": 7,
  "branch": {"ticket": "feat/{ticket}/{desc}", "adhoc": "feat/ad-hoc/{desc}"},
  "prefixes": {"base": "base:", "work": "work:", "talk": "talk:", "hub": "hub:"},
  "noise": [".husky/_/"],              // untracked paths that are never pending work
  "jobs": "local",                     // where tests and builds run: local | ci (CI only), per base too
  "jobs_guard": [],                    // more commands the jobs guard blocks in ci bases, per base too
  "bases": {
    "api":   {"build_panes": ["npm run dev"], "worktree_links": [".env"], "merge": "pr", "jobs": "ci"},
    "notes": {"merge": "local", "writable": true}
  }
}
```

Per base: `build_panes` (commands run in panes split off a new worktree workspace), `worktree_links` (untracked
files of the base's checkout, like `.env` or local data, symlinked into every worktree), `merge` (`pr`, the default
for a GitHub origin; `local`, the default otherwise: `wrap-up` fast-forwards the branch into the base's checkout),
`writable` (sessions may change the base itself: default for linked bases only), `default_branch` (the branch items
start from and land in, when it isn't origin's HEAD: `develop` for a gitflow repo whose HEAD is `master`), `jobs` and
`jobs_guard` (where its tests run, over the hub's own: see **Jobs: local or CI**).

Each item has a note, `items/<base>/<ITEM-ID>.md`, written by `work-on` (or backfilled by `myflow sync`):

```markdown
---
item: ABC-123
repo: api                                     # the base
branch: feat/ABC-123/retry-sync               # none for a talk item
kind: talk                                    # only for a talk item (review: a review item); absent for code
label: retry-sync                             # the short name: workspace label and agent name
agent: retry-sync
ticket: https://...                           # or pr: <url>; "none" if there is none
created: 2026-10-16
status: active                                # wrapping during wrap-up; done | cancelled, once in done/
claude_session: <uuid>                        # recorded by myflow sync
mcp: <name>                                   # optional: MCP servers this item's Claude starts with (mcp/<name>.json)
---
2 to 5 lines on what the item is.

## Plan        (code items: written by the item's agent once the user approves its plan, kept current)
## Notes       (talk items: decisions and conclusions, as they are reached)

wrap-up appends "## Outcome (<date>)", the teardown a "Teardown ..." line, and the note moves to items/<base>/done/.
```

The **note is a registry, not a memory**: facts and decisions that matter later belong in the project (its code,
docs, tickets, database), and the note only says where they went.

If you are running inside `work/<base>/<ITEM-ID>`, that worktree is your working directory. Do not touch `bases/` or
any other worktree, except to create or remove a worktree as described here. If you are a talk item's session
(working directory a base, and a note `items/<base>/<ITEM-ID>.md` with `kind: talk` whose `claude_session` is
yours), keep what is decided under `## Notes` in that note.

## Rules for owned bases (read-only)

- Never edit, commit, stage or check out a branch in an owned base. It stays on its default branch.
- The only operations allowed are syncing it with the remote default branch, and adding, listing, repairing or
  removing worktrees. A PreToolUse hook (`myflow hook protect-bases`, registered by `myflow install`) enforces
  this in every Claude session; if it blocks something legitimate, change its allowlist rather than working around
  it.
- The hub pulls a base's default branch from its remote before creating a new worktree: `myflow pull <base>`. An
  owned base is reset to `origin/<default>` (fetch, checkout, `reset --hard`, clean).
- A **linked** base is your own checkout: `myflow pull` only fast-forwards its default branch from origin (`merge
  --ff-only` when it is checked out, which keeps your uncommitted changes), never a reset, rebase, stash, checkout or
  clean. When it cannot (the branch and origin diverged, or your changes are in the way), it stops and says so, and
  the hub asks you. Worktrees start from the local default branch, so they hold origin's commits and those a `merge:
  local` wrap-up landed but nobody pushed yet (a base whose items land as PRs starts from `origin/<default>` when it
  has commits origin lacks, so they stay out of the PR). An owned base opened with `writable: true` is treated the
  same way: fast-forwarded, never reset.
- New base: clone it into `bases/<name>` (owned) or `ln -s <folder> bases/<name>` (linked). `myflow sync` opens
  its `base:<name>` workspace; add an entry to `flow.json` only for the options above.

## Jobs: local or CI

`jobs` in `flow.json` says where a base's jobs (tests, builds that run tests, lint suites) run: `local`, the
default, on this machine; `ci`, in CI only. It is set for the hub and per base, and the base's own wins. A hub on a
small machine (a Raspberry Pi) sets `"jobs": "ci"` once.

In a `ci` base an agent never runs those jobs here. It writes the tests, commits and pushes, watches the CI run in
the background (Bash with `run_in_background`, or a Monitor) and reports in its session which jobs passed or failed,
with the failing logs summed up. A red run is fixed and pushed again, never worked around, and a PR's `Verification`
cites the CI run. `myflow jobs <base>` (or a path in a worktree) prints the rule with the CI found in the checkout
(GitHub Actions, GitLab CI, Forgejo/Gitea Actions, Bitbucket Pipelines, CircleCI, Azure, Jenkins, ...) and the
commands to watch a run with it; a base whose CI is not GitHub Actions or GitLab falls back to the commit's or PR's
statuses on its forge. With no CI config, or one that does not run the tests the work needs, the agent says so in its
plan and proposes adding it.

- The kickoff carries `myflow jobs work/<base>/<ITEM-ID>`; the SessionStart hook gives every session in a `ci` base's worktrees or
  folder the same text (the hub's own sessions mark the base `(ci)` in the welcome).
- `myflow doctor` prints each base's mode and fails a `ci` base with no CI config, or a `jobs` value that is neither.
- The **jobs guard** (in the PreToolUse hook, `lib/jobs.py`) denies a Bash command, in a `ci` base's worktrees or
  folder, that starts a known test runner or a build that runs tests: `pytest`, `python -m unittest`, `npm|pnpm|yarn|
  bun test` (and `run test*`), `go test`, `cargo test`, `make|just test|check`, `tox`, `nox`, `act`, `jest`,
  `vitest`, `mvn verify|package|install`, `gradle test|check|build`, ..., also behind `uv run`, `npx`, `env`,
  `timeout` or `sh -c`. It is a heuristic, not a sandbox: everything else goes through. `jobs_guard` (hub level and
  per base) adds commands, each a word prefix (`"just e2e"`, `"./scripts/test.sh"`; the first word may be a glob). A
  denied command that runs no tests goes to the user, who decides; never work around the guard.

## Starting and finishing items

`work-on` creates code items with plain `git worktree add` (a new branch from the base's default, or an existing
PR's branch), writes the note, and runs `myflow sync --start <base>/<ITEM-ID>`, which opens the workspace (with the
base's `build_panes` and `worktree_links`), trusts the folder for Claude, and starts Claude there as the item's
agent with Remote Control on, its session named `work:<short name>` (`talk:` for a talk item). If a worktree for
the item already exists, it resumes it instead.

An item lives until its work is **merged** (or the question answered), then it **must** be wrapped up with the
`wrap-up` skill (`/wrap-up <item>`, or `/wrap-up <item> cancel` for abandoned work), from the hub or, as `/wrap-up`
alone, from the item's own session. It warns about pending work, stores a short outcome, and `myflow teardown`
removes what the item created: Docker compose stacks started from the worktree, processes running in it, its herdr
workspace, the worktree, its branches and stashes, the merged remote branch; then it resyncs an owned base. A talk
item holds nothing but its tab, so its wrap-up records the outcome and closes it. Every closing is
appended to `items/inbox.md`, sent as an FYI to a hub session of this hub (see **herdr automation**), and shown as a
herdr notification. Never delete a worktree whose work is not merged unless the user
explicitly says so.

## herdr conventions

The herdr sidebar mirrors the hub:

```
work-hub                    ← hub workspace (cwd: the hub root): hub sessions only, tabs hub:<slug>
base:api                    ← base workspace (cwd bases/api); its first tab hub:api is a hub session too;
                              each talk item adds a tab here, named talk:<short name> (agent <short name>)
  retry-sync                ← worktree workspace nested under its base, main tab work:retry-sync, agent retry-sync
base:notes
```

- a **base workspace** is `base:<name>`;
- a **worktree workspace** is the item's **short name** alone: 1 to 3 lowercase words joined by dashes, at most
  about 20 characters, naming the work (`retry-sync`; a review: `rv-retry-limit`). Never a ticket ID: the ID belongs in
  the branch. Its main tab, where the item's Claude runs, is `work:<short name>`;
- a **talk item's tab** is `talk:<short name>`: a tab of its own, never a split. A talk agent found sharing a tab
  with other panes (a session started next to a shell, then adopted) is moved into a new tab by `myflow sync`
  once it is idle, still running;
- a **hub tab** is `hub:<random slug>` in the hub workspace, and `hub:<base>` for a base workspace's first tab with a
  Claude in it, until the user names it otherwise.

The short name is the note's `label` and also the agent's name (herdr names match `[a-z][a-z0-9_-]{0,31}`), so it
must be unique among active items: for a multi-base item, add the base to all but one (`export-csv`,
`export-csv-web`). Labels are display only: workspaces are found by path, never by label. `myflow sync` puts every
name above back on each run, except `hub:<base>`, which the SessionStart hook gives a base's first tab when its hub
session starts; a tab the user named keeps its name.

An item's Claude **session** carries the name of its tab, `work:<short name>` or `talk:<short name>`, in Claude's prompt
box, `/resume` and the Remote Control list: `myflow sync` passes `--name` when it starts or resumes it, and sends
`/rename` to a running one with another name (no model turn, only while its agent is idle). A name the user gave the
session (one without a `work:`, `talk:` or `hub:` prefix) is kept. Hub sessions keep `hub:<slug>` (or `hub:<base>`).

- `myflow open` starts or attaches herdr (the hub's `herdr_session`), then runs `myflow sync` (with `--resume`
  when it had to start the server, so every item's Claude comes back after a reboot).
- `myflow sync` creates what is missing (the hub workspace, one per base, one per worktree), keeps the names, writes
  a note for any worktree without one, names each item's agent and records its session id in the note. Nothing is
  ever closed, so it is safe to re-run. `--start <base>/<ITEM-ID>` starts an item's Claude (`--session-id` for a new
  one, `--resume` once it has a transcript); `--resume` does that for every item without an agent.
- `myflow status` changes nothing: every item with its agent state (blocked first), agents no item claims (with
  their session id), items stuck in `status: wrapping`, extra workspaces rooted at a base (left over: close them),
  then the closings not yet shown to a hub session.
- A base workspace is for looking around, for talk items, and in its first tab for a hub session for that base. The
  hub workspace is for hub sessions only.

## herdr automation

- The hub targets agents only by name (`myflow herdr agent get|focus|prompt|read|wait <name>`), never by focus or pane
  order. Names drop when Claude exits; `myflow sync` puts them back.
- The hub prompts an item's agent for two things, the kickoff (`work-on`) and the outcome summary (`wrap-up` from
  the hub), and `myflow sync` sends it one command, `/rename <session name>`, when it is idle and its session lacks
  its item's name. It never sends work instructions, never answers an agent's approval, question or startup dialog for
  the user, and never closes a tab, pane or workspace it didn't create, except through `wrap-up`. The one exception is
  a running night shift (see **Night shift**): its units get the night kickoff, `myflow night tick`'s fixed nudge and,
  for an idle item picked for the night, `/exit` before it is resumed with the night flags; still never an answer.
- An item's closing reaches its hub as one FYI prompt, whichever session opened the item: the first hub session
  of this hub that is idle and not focused by the user (a prompt into the focused pane would submit what they are
  typing), trying the item's base hub tab (`hub:<base>`) first, then the hub root's sessions by tab. None when a hub
  session ran the teardown (its wrap-up reply is the report). When no hub session is free, nobody is prompted: the
  closing waits in `items/inbox.md` and the next hub session's welcome shows it (`Closed:`). The hub acknowledges an
  FYI in one line and does nothing else; the durable record is `items/inbox.md`.
- `myflow sync` trusts a folder for Claude before starting a session there, so no trust dialog stops it. If an agent
  still waits on a startup dialog (`agent_not_ready`), that is the user's to answer: say so and name the workspace,
  then `myflow herdr agent wait <name> --until idle --until done --timeout 300000` and send the kickoff.
- `wrap-up` from the hub refuses while the item's agent is `working` or `blocked`; an item wrapping itself up hands
  the teardown to a detached `myflow teardown --detach`, which waits for its turn to end.

## Herdr.app

myflow also drives Herdr.app, herdr's window, when it runs in one of its terminals (`$HC_TERMINAL_ID` set, no
`$HERDR_PANE_ID`), or always with `"driver": "app"` in `flow.json` (`"herdr"` forces the herdr server). Herdr.app
runs no herdr server: its terminals live in herdr-core (`hc`), and the window shows the layout the core keeps for it.
`lib/hcapp.py` answers the herdr commands myflow sends there, so the conventions above hold with these differences:

- A workspace is a **space**, a tab a tab, a pane a terminal (its id is the terminal's address, `t4`). Spaces are
  flat: an item's space sits beside its base's, not under it.
- An agent's name is the terminal's `myflow.agent` label, and its Claude session id the `myflow.session` label,
  which the SessionStart hook sets in every Herdr.app session; sync adopts by them. A name counts only while the
  terminal runs the session it was given to (`myflow.agent_for`; the hook carries it over a /clear), so a later
  Claude in the same terminal is never taken for the item's agent.
- `myflow open` only runs `myflow sync --resume`: there is no server to start, herdr-core keeps the terminals when
  the window closes, and every item whose Claude isn't running (after a reboot) is resumed.
- No notifications and no focus over hc: a closing is in `items/inbox.md` and the FYI, and `myflow herdr agent
  focus <name>` says which space and tab to open. `hc send` holds a prompt while someone types in that terminal.
- Closing a space ends only its terminals that work inside its folder: a session that sits in an item's space but
  works elsewhere (a hub session) stays, and teardown reports the space as left.
- The window may run on another machine than myflow (it reaches the core over ssh). Creating and naming spaces and
  tabs writes the core's `herdr-app` layout document, version-checked; build panes join their tab by the window's
  documented `herdr.space`/`herdr.tab` labels.

## Night shift

The `night-shift` skill (`/night-shift [until <HH:MM>] [on <base>,...]`) fills the hours the user is away with work
agents can finish on their own, in three phases: **pick** (`myflow night candidates`: active items with an approved
plan, red or change-requested PRs, open issues of the bases on GitHub, the CLAUDE.md backlogs, each with a verdict;
anything that needs the user is dropped: secrets via `bw`/`op` or any vault, databases and live services, logins and
browser auth, dialogs, open decisions, effects beyond a draft PR), **present and discuss** (the night's plan, each
unit's stopping point, which plans the user pre-approves), **run and manage** (`myflow night start`, then a supervisor
hub session on `/loop` and a cron'd `myflow night tick`, under a lock).

- A unit stops at a draft PR with green CI (`pr`), fixes pushed to its PR (`ci-fix`), a plan awaiting approval
  (`plan`), findings (`notes`) or a draft review (`review-draft`); agents never merge, never mark a PR ready, never
  post. Each unit is an item with a note (`night: <date>`) whose `## Night` section holds its `decision:` and
  `blocker:` lines and its marker, `night: done|parked|continuing <reason>`.
- Its Claude runs with `--permission-mode auto` (`full`, bypassPermissions, only when the user asks:
  `myflow night mode`), `AskUserQuestion` and `ExitPlanMode` disallowed, the night rules (`templates/night-rules.md`)
  appended to its system prompt and in its kickoff, and the **night guard** (`myflow hook night-guard`, a PreToolUse
  hook given to night units only) denying `bw`, `op`, database clients, logins, `open`, `ssh`.
- `tick` parks a blocked unit with its screen saved, never answering it; nudges an idle one without a marker (then
  parks it as stalled); resumes a gone one once; starts the next units within `night.max_parallel` (2) and below
  `night.usage_stop` (80% of the 5h window, as myflow's status line last saw it); at `night.end` writes the morning
  report `items/night/<date>.md`, removes its cron line and sends an FYI to a free hub session.
- Night units count apart from `wip_limit`; `myflow status` shows them and the shift's `night` line.

`flow.json` `night`, all optional: `max_parallel`, `end`, `tick_minutes`, `idle_minutes`, `stuck_minutes`, `nudges`,
`usage_stop`, `permission_mode` (`auto` | `full`), `issue_id` (`gh-{n}`), `block_patterns` (more regexes that drop a
candidate).

## Housekeeping

- `git -C bases/<base> worktree list` shows every worktree of a base; `prunable` entries point to folders that are
  gone: `git -C bases/<base> worktree prune`.
- A worktree folder moved by hand: `git -C bases/<base> worktree repair <new-path>`.
- `work/<base>/` holds only active items. Anything merged is stale and must be wrapped up.

## Shell gotchas

- zsh reads `:a`, `:h`, `:s`, `:t`, ... after a variable as modifiers: `git show $REF:src/x` breaks. Write
  `"${REF}:src/x"`.
- zsh treats a word starting with `=` as a command lookup (`echo ===` fails) and an unmatched glob as an error:
  quote them.
