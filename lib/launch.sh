#!/usr/bin/env bash
# myflow's hooks and status line start here. `myflow install` keeps a copy at ~/.local/share/myflow/launch, outside
# every install, so an upgrade that removes the folder the link next to it (current) names can't silence them: the
# link is healed through `myflow` on PATH, and when myflow can't start at all the base guard blocks (exit 2) rather
# than letting edits into owned bases through.
cur="$(dirname "$0")/current"
if [ ! -e "$cur/bin/myflow" ] && command -v myflow >/dev/null 2>&1; then
  myflow relink >/dev/null 2>&1 || true
fi
if [ -e "$cur/bin/myflow" ]; then
  [ "${1:-}" = statusline ] && exec bash "$cur/lib/statusline.sh"
  exec bash "$cur/bin/myflow" "$@"
fi
msg="myflow can't start: $cur names no install and no myflow on PATH heals it; run \`myflow install\` in your hub"
if [ "${1:-} ${2:-}" = "hook protect-bases" ]; then
  echo "$msg (the base guard blocks until then)" >&2
  exit 2
fi
echo "$msg" >&2
exit 1
