# myflow

The myflow CLI, its skills and the rules every hub imports ([HUB.md](HUB.md)). The README says what it does; this
file is for sessions that change it.

## Checks

CI (`.github/workflows/ci.yml`) runs them all: the tests (`python3 -m unittest discover -s tests -v`, Linux and
macOS, Python 3.9 and 3.x), the lint job (`py_compile`, `ruff check --select E9,F lib tests`, `shellcheck bin/*
lib/*.sh`, no personal paths in tracked files) and the package job (the wheel installs and a hub points through the
stable link).

- CI runs only on `pull_request` and pushes to `main`: open a draft PR to get a CI run for a branch.

## Conventions

- What a hub keeps (settings.json hooks and status line, skill links, the CLAUDE.md import) points through
  `~/.local/share/myflow/current` or `launch`, never into an install folder.
- lib/ scripts are started with `bash` or `"$PY"` explicitly, never by their exec bit (a wheel may drop it).

## Tests

- Tests that commit in temp repos pass `-c maintenance.auto=false -c gc.auto=0`: git's detached auto maintenance
  races the rmtree cleanup.
