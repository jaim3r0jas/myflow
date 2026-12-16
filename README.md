# myflow

[![CI](https://github.com/jaim3r0jas/myflow/actions/workflows/ci.yml/badge.svg)](https://github.com/jaim3r0jas/myflow/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/myflow)](https://pypi.org/project/myflow/)

Run many pieces of work in parallel with [Claude Code](https://claude.com/claude-code), one session per piece of
work, without losing track of any of them.

myflow turns a folder into a **hub**. You talk to a Claude session in the hub, and it only dispatches: for each
piece of work it creates an **item** (a git worktree and branch, or for work with no code changes just a note), opens
it as a workspace in [herdr](https://herdr.dev), starts a Claude session there and hands it a self-contained kickoff
prompt. When the work is merged, one command tears everything down again (Docker stacks, processes, the workspace,
the worktree, the branches) and reports back to the hub.

```
work-hub                     ← you talk to Claude here: /work-on, /review, /wrap-up
base:api                     ← one workspace per repo (base); talk items run as tabs here
  retry-sync                 ← one workspace per code item: its own worktree, branch and Claude
  rv-retry-limit                ← a review item: a PR checked out detached, a draft review in your voice
base:web
  dark-mode
```

## What you get

- **Four skills** for Claude Code: `/work-on <what> on <base>` (ticket, PR, description or resume),
  `/review <PR>` (a draft review you audit, then post), `/wrap-up <item> [cancel]` (warns about unmerged or
  uncommitted work first, then removes everything the item created), `/night-shift` (picks work agents can finish without
  you, runs it overnight under a supervisor, leaves a morning report).
- **`myflow`**, a small CLI the skills use: mirrors the hub into herdr, keeps names consistent, starts and resumes
  each item's Claude (with Remote Control on, its session named after the item), inventories and tears items down,
  checks `gh`.
- **Guard rails**: bases the hub owns are read-only (a PreToolUse hook blocks edits and branch changes there), every
  item has a note with its plan and outcome, a WIP limit and idle flags keep the number of open streams honest,
  closings are logged to an inbox and sent to a free hub session of the hub.

## Concepts

| | |
|---|---|
| **hub** | a folder with `flow.json`, `bases/`, `work/`, `items/` and a `CLAUDE.md` that imports [HUB.md](HUB.md) |
| **base** | a repo or folder the work happens in: a git clone the hub owns (`bases/api`, read-only, reset to origin before each item), or a symlink to a folder of yours (`bases/notes -> ~/notes`, never reset, only its default branch fast-forwarded from origin before each item, writable; without git it takes talk items only) |
| **code item** | a git worktree `work/<base>/<ID>` on its own branch, its own herdr workspace and Claude session; lands as a GitHub PR, or (`merge: local`) fast-forwarded into the base's checkout on wrap-up |
| **talk item** | no worktree: investigating, planning, triage, work in other tools. Its Claude runs in a tab of its own in the base's workspace |
| **review item** | a GitHub PR checked out detached; its Claude drafts a review in your voice, you edit, it posts on "post" |
| **note** | `items/<base>/<ID>.md`: what the item is, its plan, its outcome. A registry, not a memory: facts belong in the project |

The full rules every hub session follows are in [HUB.md](HUB.md).

## Requirements

macOS or Linux with `git`, `python3` (3.9+), [herdr](https://herdr.dev) (or Herdr.app and its herdr-core, `hc`: see
**Herdr.app** in [HUB.md](HUB.md)), [Claude Code](https://claude.com/claude-code),
`jq` and `lsof`; [`gh`](https://cli.github.com) 2.40 or later for bases on GitHub (PRs and reviews); `docker` only if
your items start compose stacks. The Homebrew formula brings `git`, `jq`, `gh` and Python with it.

## Install

```bash
uv tool install myflow          # or: pipx install myflow, or: brew install jaim3r0jas/tap/myflow
myflow init ~/hub --name my-hub   # creates the hub, links the skills
cd ~/hub
git clone git@github.com:acme/api.git bases/api   # a base the hub owns
ln -s ~/notes bases/notes                         # a folder of yours
myflow doctor                                    # what is missing
myflow open                                      # start herdr with the hub mirrored in it
```

To work on myflow itself, run it from a clone instead: `git clone https://github.com/jaim3r0jas/myflow ~/myflow`,
then `~/myflow/bin/myflow init ~/hub` (or `~/myflow/bin/myflow install` in an existing hub), which also links
`~/.local/bin/myflow` when no `myflow` is on PATH. Tests run with `python3 -m unittest discover -s tests`; CI runs
them on Linux and macOS.

In herdr's hub workspace, run `claude`: the first reply shows what is active and how to start an item. The first tab
of a base's workspace (`base:api`) is a hub session too, for that base: `/work-on retry failed syncs` there means
`on api`.

`myflow init` links the skills into the hub's Claude home (`~/.claude/skills`) and registers the base guard, the
SessionStart hook that greets hub sessions and, unless the home already has one, myflow's status line in its
`settings.json`; `myflow install` does only that, for an
existing hub. Fill in the hub's `CLAUDE.md`: its bases, its ticket system (if any), and anything every kickoff or
wrap-up should add. The skills read it.

The status line ([lib/statusline.sh](lib/statusline.sh), refreshed every second, needs `jq` and a powerline font):

```
 ~/P/h/w/api/retry-sync   feat/retry-sync ±  PR#709  Opus 5.5 (1M)  ctx 42%   3 work, 2 talk of 6 │ 5h 37% 2h09m→15:42 │ 7d 81% 3d11h→Tue 00:52 │ 13:32
```

the folder, the branch (± with uncommitted changes), its open PR (`PR#709`, or `MR!42` on GitLab: a link a terminal
with hyperlinks opens on click; looked up with `gh`/`glab` in the background and cached for a few minutes), the
model, the context used; on the right the hub's active items against `wip_limit`, the 5-hour and weekly limits used
with the time to their reset, and the clock. A `statusLine` you set yourself is never replaced: remove it and run
`myflow install` to switch to myflow's.

### Upgrades

```bash
uv tool upgrade myflow          # or: pipx upgrade myflow, brew upgrade myflow, git pull in a clone
myflow doctor                   # in each hub: flags anything still pointing at an old install
```

Everything a hub keeps (the skill links, the hooks and status line in `settings.json`, the `@.../HUB.md` import in
its `CLAUDE.md`) points through one link, `~/.local/share/myflow/current` (under `$XDG_DATA_HOME` when set), to the
myflow in use, and the hooks and status line start from `~/.local/share/myflow/launch`, a small launcher next to it.
`myflow install` sets the link when there is none and moves a hub set up from another install (or from theflow,
myflow's former name) over to it; `myflow install --relink` switches every hub on the machine to the myflow it runs
from (a clone, after a package install). When an upgrade removes the folder the link names, the launcher points it
at the `myflow` on PATH; if no myflow can start, the base guard blocks until `myflow install` is run.

### Coming from theflow

theflow is now myflow. In each hub, with myflow installed: `myflow install` (the hooks, status line, skill links and
the `CLAUDE.md` import move over), then `myflow doctor`. A clone's `bin/theflow` still runs myflow for one release.

## Commands

```
myflow init <dir> [--name N] [--claude-home DIR] [--herdr-session S] [--no-install]
myflow install [--relink] | doctor | root | version
myflow open [herdr args]                  start or attach herdr; resume every item after a restart
myflow sync [--start B/ID] [--resume]     mirror bases and items into herdr; start or resume an item's Claude
myflow status                             items with agent state, idle and stuck ones, closings, WIP count
myflow teardown --check|--run|--detach B/ID [--merge] [--discard] [--cancelled] ...
myflow scan <path>                        herdr workspaces, compose projects and processes of a worktree
myflow gh-check [dir]                     gh installed (a repo's pinned version too) and logged in
myflow pull <base>                        its default branch up to date with origin, before a new worktree
myflow jobs [<base>|<path>]               where a base's tests run (local | ci), its CI and how to watch a run
myflow repo <base> | trust <dir>
myflow review-corpus <out.jsonl>          your past review comments, to learn your review style
myflow night candidates|start|tick|status|park|mode|stop|report   the night shift (night-shift skill)
```

## flow.json

```json
{
  "name": "work-hub",
  "herdr_session": "",
  "driver": "auto",
  "claude_home": "",
  "remote_control_prefix": "",
  "wip_limit": 6,
  "stale_days": 7,
  "branch": {"ticket": "feat/{ticket}/{desc}", "adhoc": "feat/ad-hoc/{desc}"},
  "prefixes": {"base": "base:", "work": "work:", "talk": "talk:", "hub": "hub:"},
  "noise": [".husky/_/"],
  "jobs": "local",
  "jobs_guard": [],
  "bases": {
    "api": {"build_panes": ["npm run dev"], "worktree_links": [".env"], "merge": "pr", "jobs": "ci"},
    "notes": {"merge": "local", "writable": true}
  }
}
```

Everything but `name` is optional. `driver` picks what myflow drives: `herdr` (the herdr server), `app` (Herdr.app,
over herdr-core) or `auto` (Herdr.app when myflow runs in one of its terminals, else herdr). Per base: `build_panes` run in panes next to each new worktree, `worktree_links`
are untracked files of the base (`.env`, local data) symlinked into every worktree, `merge` is `pr` (default for a
GitHub origin) or `local`, `writable` lets sessions change the base itself (default: linked folders only).

`jobs` says where a base's tests and builds run: `local` (the default) or `ci`, for the hub and per base (the base
wins). In a `ci` base agents never run them on the machine: they push, watch the CI run (GitHub Actions, GitLab CI,
Forgejo/Gitea, Bitbucket, CircleCI, ... detected from the checkout; `myflow jobs <base>` shows the watch commands)
and report it, and a guard in the PreToolUse hook blocks the common test runners there (`pytest`, `npm test`,
`go test`, `make check`, ...). `jobs_guard`, at hub level or per base, adds commands to block. See
[HUB.md](HUB.md#jobs-local-or-ci).

## Several hubs on one machine

Each hub can have its own herdr session and its own Claude home, so a work hub and a personal hub never see each
other's sessions, logins, memory or MCP servers:

```bash
myflow init ~/work-hub --name work-hub
myflow init ~/Personal/hub --name personal-hub --herdr-session personal --claude-home ~/Personal/.claude-home
```

`myflow open` in a hub starts its herdr session with `CLAUDE_CONFIG_DIR` set for every pane (and, with
`remote_control_prefix`, a Remote Control name prefix for unnamed sessions, such as the hub's own; an item's session
is named `work:<short name>` or `talk:<short name>`). Run `myflow install` in each hub: the
skills, the guard and the status line go into that hub's Claude home.

## Per-hub extras

myflow stays generic; a hub adds its own rules to its `CLAUDE.md` (see [templates/CLAUDE.md](templates/CLAUDE.md)):
how to read and create tickets, branch conventions, what a kickoff should add, where follow-ups go. A hub can keep
its own skills next to myflow's, its own MCP configs in `mcp/<name>.json` (an item asks for one with `mcp: <name>`
in its note), and its own review voice in `review/style.md`, learned from your past reviews with
`myflow review-corpus` (the review skill explains how).

## License

[MIT](LICENSE)
