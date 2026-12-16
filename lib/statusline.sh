#!/bin/bash
# myflow's Claude Code status line (`myflow install` sets it, refreshed every second). Reads Claude's JSON on stdin.
# Left, Agnoster-like: dir > git branch (± dirty) > its open PR/MR (a link) > model > context used. Right: the hub's
# active items (work and talk) against wip_limit, the 5h and 7d rate limits used (time to reset → reset time), the clock.
# Needs jq and a powerline (Nerd) font; truecolor Gruvbox. The PR/MR segment also needs gh or glab.
# so ${#var} counts characters, not bytes (macOS has no C.UTF-8, most Linux images only that)
case $OSTYPE in darwin*) export LC_ALL=en_US.UTF-8 ;; *) export LC_ALL=C.UTF-8 ;; esac
command -v jq >/dev/null || { echo "myflow status line: needs jq"; exit 0; }
input=$(cat)

# One jq call; missing values become "-" (read would collapse empty tab fields)
IFS=$'\t' read -r dir model used p5 r5 p7 r7 < <(echo "$input" | jq -r '[
  (.workspace.current_dir // .cwd // "-"),
  (.model.display_name // "-"),
  (.context_window.used_percentage // "-"),
  (.rate_limits.five_hour.used_percentage // "-"),
  (.rate_limits.five_hour.resets_at // "-"),
  (.rate_limits.seven_day.used_percentage // "-"),
  (.rate_limits.seven_day.resets_at // "-")
] | map(tostring) | join("\t")')

# The 5h usage for the night shift's supervisor (`myflow night tick` reads it): written when it changes, or every
# 5 minutes so its age says it is current
if [ "$p5" != - ]; then
  ucache=${XDG_CACHE_HOME:-$HOME/.cache}/myflow/usage.json
  unew="{\"five_hour\": $p5, \"five_hour_resets\": \"$r5\", \"seven_day\": $([ "$p7" = - ] && echo null || echo "$p7")}"
  if [ ! -f "$ucache" ] || [ "$(cat "$ucache" 2>/dev/null)" != "$unew" ] || [ -n "$(find "$ucache" -mmin +5 2>/dev/null)" ]; then
    mkdir -p "${ucache%/*}" && printf '%s' "$unew" > "$ucache.$$" && mv -f "$ucache.$$" "$ucache"
  fi
fi

SEP=$'\xee\x82\xb0'   # powerline arrow U+E0B0
BRANCH=$'\xee\x82\xa0' # powerline branch U+E0A0
RST=$'\033[0m'

# Gruvbox dark (truecolor)
BG_DIR='80;73;69'      # bg2
BG_CLEAN='152;151;26'  # green
BG_DIRTY='215;153;33'  # yellow
BG_MODEL='177;98;134'  # purple
BG_PR='69;133;136'     # blue
BG_OK='104;157;106'    # aqua
BG_WARN='215;153;33'   # yellow
BG_BAD='204;36;29'     # red
FG_LIGHT='235;219;178' # fg
FG_DARK='40;40;40'     # bg0
C_GREEN='184;187;38'; C_YELLOW='250;189;47'; C_RED='251;73;52'
C_DIM='168;153;132'    # gray

# ---- left side: segments ----
prev=""   # background rgb of the previous segment
left=""
left_w=0  # visible width of the left side

# seg BG FG TEXT [URL] : draw a segment, with an arrow coloured by the previous background; with a URL the text is an
# OSC 8 hyperlink (clickable where the terminal supports it, the same text elsewhere), its escapes not counted as width
seg() {
  local bg=$1 fg=$2 text=$3 url=${4:-} shown=$3 s
  if [ -n "$prev" ]; then
    printf -v s '\033[48;2;%sm\033[38;2;%sm%s' "$bg" "$prev" "$SEP"
    left+=$s
    left_w=$((left_w + 1))
  fi
  # BEL-terminated, as Claude Code's status line docs write it
  [ -n "$url" ] && printf -v shown '\033]8;;%s\a%s\033]8;;\a' "$url" "$text"
  printf -v s '\033[48;2;%sm\033[38;2;%sm %s ' "$bg" "$fg" "$shown"
  left+=$s
  left_w=$((left_w + ${#text} + 2))
  prev=$bg
}

# shorten PATH : ~ for home, every part but the last two cut to its first letter (~/P/h/work/myflow/item)
shorten() {
  local p=$1 out="" i n
  case $p in "$HOME" | "$HOME"/*) p="~${p#"$HOME"}" ;; esac
  local IFS=/
  local -a parts
  read -ra parts <<< "$p"
  n=${#parts[@]}
  for ((i = 0; i < n; i++)); do
    if [ $i -lt $((n - 2)) ] && [ -n "${parts[i]}" ]; then
      [ "${parts[i]:0:1}" = "." ] && out+="${parts[i]:0:2}" || out+="${parts[i]:0:1}"
    else
      out+="${parts[i]}"
    fi
    [ $i -lt $((n - 1)) ] && out+=/
  done
  printf '%s' "$out"
}

# The branch's open PR (GitHub) or MR (GitLab), never fetched while rendering: a cache file per repo and branch holds
# "<label>\t<url>" (PR#123 or MR!123; empty: none) and, when it is missing or older than its TTL, a detached refresh
# rewrites it while this render shows what it has. No gh/glab, no network, a host that is neither: no segment.
PR_TTL=5; NO_PR_TTL=2   # minutes; a refresh takes at most 3 calls of 20s, its lock counts as dead after 2 minutes

# t20 CMD… : run CMD, killed after 20s (stock macOS has no timeout)
t20() {
  "$@" &
  local p=$! w rc
  (sleep 20; kill "$p") >/dev/null 2>&1 &
  w=$!
  wait "$p"; rc=$?
  kill "$w" 2>/dev/null
  return $rc
}

# pr_fetch HOST OWNER/NAME BRANCH : print "<label>\t<url>" of the branch's open PR/MR from this repo (not a fork's
# branch of the same name), nothing when there is none; fail when it can't ask. github*/gitlab* hosts go to gh/glab,
# any other to the one logged in there (GitHub Enterprise, a self-hosted GitLab).
pr_fetch() {
  local host=$1 repo=$2 kind json
  case $host in
    *github*) kind=github ;;
    *gitlab*) kind=gitlab ;;
    *) if command -v gh >/dev/null && t20 gh auth status --hostname "$host" >/dev/null 2>&1; then kind=github
       elif command -v glab >/dev/null && t20 glab auth status --hostname "$host" >/dev/null 2>&1; then kind=gitlab
       else return 0; fi ;;
  esac
  if [ $kind = github ]; then
    command -v gh >/dev/null || return 1
    json=$(t20 gh pr list --repo "$host/$repo" --head "$3" --state open --limit 10 \
      --json number,url,headRepositoryOwner) || return 1
    jq -r --arg owner "${repo%%/*}" 'first(.[] | select((.headRepositoryOwner.login // "" | ascii_downcase)
        == ($owner | ascii_downcase)) | select((.number | type) == "number" and (.url | test("^https://[!-~]+$")))
        | "PR#\(.number)\t\(.url)") // empty' <<< "$json"
  else
    command -v glab >/dev/null || return 1
    json=$(t20 glab mr list --repo "https://$host/$repo" --source-branch "$3" --per-page 10 -F json) || return 1
    jq -r 'first(.[] | select(.source_project_id == .target_project_id)
        | select((.iid | type) == "number" and (.web_url | test("^https://[!-~]+$")))
        | "MR!\(.iid)\t\(.web_url)") // empty' <<< "$json"
  fi
}

# pr_refresh CACHE BRANCH : rewrite the cache (run in the repo); when it can't ask, keep what it holds another TTL
pr_refresh() {
  local cache=$1 url rest host repo ssh="" real out
  url=$(git --no-optional-locks remote get-url origin 2>/dev/null) || url=""
  case $url in
    https://* | http://*) rest=${url#*://}; rest=${rest#*@}; host=${rest%%[:/]*}; repo=${rest#*/} ;;
    ssh://*) rest=${url#ssh://}; rest=${rest#*@}; host=${rest%%[:/]*}; repo=${rest#*/}; ssh=1 ;;
    *:*) rest=${url#*@}; host=${rest%%:*}; repo=${rest#*:}; ssh=1 ;;   # git@host:owner/name, an ssh alias
    *) host="" ;;   # no origin, a local path
  esac
  repo=${repo%/}; repo=${repo%.git}
  if [ -n "$ssh" ]; then   # an ssh alias (Host work → HostName github.com) to its real host
    real=$(ssh -G "$host" 2>/dev/null | awk '$1 == "hostname" { print $2; exit }')
    [ -n "$real" ] && host=$real
  fi
  if [ -z "$host" ] || [ "$repo" = "${repo#*/}" ]; then out=""
  elif ! out=$(pr_fetch "$host" "$repo" "$2"); then
    if [ -f "$cache" ]; then touch "$cache"; else : > "$cache"; fi
    return
  fi
  printf '%s' "$out" > "$cache.tmp.$$" && mv -f "$cache.tmp.$$" "$cache"
}

pr_seg() {
  local top key cache lock label="" url="" ttl
  top=$(git -C "$dir" --no-optional-locks rev-parse --show-toplevel 2>/dev/null) || return 0
  read -r key _ < <(printf '%s\t%s' "$top" "$branch" | cksum)
  cache="${XDG_CACHE_HOME:-$HOME/.cache}/myflow/pr/$key"
  [ -s "$cache" ] && IFS=$'\t' read -r label url < "$cache"
  [ -n "$label" ] && ttl=$PR_TTL || ttl=$NO_PR_TTL
  if [ ! -f "$cache" ] || [ -n "$(find "$cache" -mmin +"$ttl" 2>/dev/null)" ]; then
    lock="$cache.lock"
    mkdir -p "${cache%/*}" 2>/dev/null
    [ -n "$(find "$lock" -maxdepth 0 -mmin +2 2>/dev/null)" ] && rmdir "$lock" 2>/dev/null   # a refresh that died
    if mkdir "$lock" 2>/dev/null; then
      (cd "$top" && pr_refresh "$cache" "$branch"; rmdir "$lock") </dev/null >/dev/null 2>&1 &
    fi
  fi
  case $url in https://*[[:cntrl:][:space:]]* | https://) return 0 ;; https://*) ;; *) return 0 ;; esac
  case ${label:3} in '' | *[!0-9]*) return 0 ;; esac
  case $label in PR#* | MR!*) seg "$BG_PR" "$FG_LIGHT" "$label" "$url" ;; esac
}

if [ "$dir" != "-" ]; then
  seg "$BG_DIR" "$FG_LIGHT" "$(shorten "$dir")"
  attached=1
  branch=$(git -C "$dir" --no-optional-locks symbolic-ref --short HEAD 2>/dev/null) \
    || { attached=""; branch=$(git -C "$dir" --no-optional-locks rev-parse --short HEAD 2>/dev/null); }
  if [ -n "$branch" ]; then
    if [ -n "$(git -C "$dir" --no-optional-locks status --porcelain 2>/dev/null | head -n 1)" ]; then
      seg "$BG_DIRTY" "$FG_DARK" "$BRANCH $branch ±"
    else
      seg "$BG_CLEAN" "$FG_DARK" "$BRANCH $branch"
    fi
    [ -n "$attached" ] && pr_seg   # a detached HEAD has no PR
  fi
fi

[ "$model" != "-" ] && seg "$BG_MODEL" "$FG_LIGHT" "${model/ context)/)}"   # "Opus 5.5 (1M context)" -> "(1M)"

if [ "$used" != "-" ]; then
  pct=$(printf '%.0f' "$used")
  if [ "$pct" -ge 80 ]; then bg=$BG_BAD; fg=$FG_LIGHT
  elif [ "$pct" -ge 50 ]; then bg=$BG_WARN; fg=$FG_DARK
  else bg=$BG_OK; fg=$FG_DARK; fi
  seg "$bg" "$fg" "ctx ${pct}%"
fi

if [ -n "$prev" ]; then   # closing arrow
  printf -v s '%s\033[38;2;%sm%s%s' "$RST" "$prev" "$SEP" "$RST"
  left+=$s
  left_w=$((left_w + 1))
fi

# ---- right side: items, limits, clock ----
rp=""; rc=""   # plain (for the width) and coloured text

# part PLAIN COLOURED : append a group, after a dim bar when it is not the first
part() {
  if [ -n "$rp" ]; then rp+=" │ "; rc+="\033[38;2;${C_DIM}m │ \033[0m"; fi
  rp+=$1; rc+=$2
}

# The hub: the nearest flow.json above the session's dir, else $FLOW_HUB (set in every pane by `myflow open`)
hub=""
d=$dir
while [ "${d:0:1}" = "/" ]; do
  [ -f "$d/flow.json" ] && { hub=$d; break; }
  [ "$d" = "/" ] && break
  d=$(dirname "$d")
done
[ -z "$hub" ] && [ -n "${FLOW_HUB:-}" ] && [ -f "$FLOW_HUB/flow.json" ] && hub=$FLOW_HUB

if [ -n "$hub" ]; then
  # Active items: notes in items/<base>/ (finished ones are in done/) with an item: key, by kind
  read -r work talk < <(awk '
    FNR == 1 { if (item && status != "done" && status != "cancelled") { if (kind == "talk") t++; else w++ }
               item = 0; kind = ""; status = ""; fm = ($0 == "---") ; next }
    fm && /^---$/ { fm = 0 }
    fm && /^item:/ { item = ($2 != "") }
    fm && /^kind:/ { kind = $2 }
    fm && /^status:/ { status = $2 }
    END { if (item && status != "done" && status != "cancelled") { if (kind == "talk") t++; else w++ }
          print w + 0, t + 0 }' "$hub"/items/*/*.md 2>/dev/null)
  limit=$(jq -r '.wip_limit // 6' "$hub/flow.json" 2>/dev/null)
  total=$(( ${work:-0} + ${talk:-0} ))
  if [ "$total" -gt "${limit:-6}" ]; then col=$C_RED; elif [ "$total" -eq "${limit:-6}" ]; then col=$C_YELLOW
  else col=$C_GREEN; fi
  text="${work:-0} work, ${talk:-0} talk of ${limit:-6}"
  part "$text" "\033[38;2;${col}m${text}\033[0m"
fi

now=$(date +%s)

# fmt_left SECS : "2h10m", "3d4h", "12m"
fmt_left() {
  local s=$1
  [ "$s" -lt 0 ] && s=0
  if [ "$s" -ge 86400 ]; then printf '%dd%dh' $((s / 86400)) $((s % 86400 / 3600))
  elif [ "$s" -ge 3600 ]; then printf '%dh%02dm' $((s / 3600)) $((s % 3600 / 60))
  else printf '%dm' $((s / 60)); fi
}

# fmt_at EPOCH FORMAT : local time via BSD or GNU date
fmt_at() { date -r "$1" "+$2" 2>/dev/null || date -d "@$1" "+$2" 2>/dev/null; }

# limit LABEL USED RESET TIMEFMT : "5h 37% 2h10m→15:40", the percentage coloured by how much is used
limit() {
  local label=$1 u=$2 r=$3 tf=$4 pct col body cbody
  [ "$u" = "-" ] && [ "$r" = "-" ] && return
  body=$label; cbody="\033[38;2;${C_DIM}m$label\033[0m"
  if [ "$u" != "-" ]; then
    pct=$(printf '%.0f' "$u")
    if [ "$pct" -ge 80 ]; then col=$C_RED; elif [ "$pct" -ge 50 ]; then col=$C_YELLOW; else col=$C_GREEN; fi
    body+=" ${pct}%"; cbody+=" \033[38;2;${col}m${pct}%\033[0m"
  fi
  if [ "$r" != "-" ]; then
    r=${r%.*}
    local t
    t="$(fmt_left $((r - now)))→$(fmt_at "$r" "$tf")"
    body+=" $t"; cbody+=" \033[38;2;${C_DIM}m$t\033[0m"
  fi
  part "$body" "$cbody"
}

limit "5h" "$p5" "$r5" "%H:%M"
limit "7d" "$p7" "$r7" "%a %H:%M"

clock=$(date +%H:%M)
part "$clock" "\033[38;2;${FG_LIGHT}m${clock}\033[0m"

# terminal width: $COLUMNS (Claude Code sets it), then the controlling tty
cols=${COLUMNS:-}
[ -z "$cols" ] && cols=$({ stty size </dev/tty | cut -d' ' -f2; } 2>/dev/null)
[ -z "$cols" ] && cols=$({ tput cols </dev/tty; } 2>/dev/null)

printf '%s' "$left"
margin=4   # Claude Code reserves a little room at the right edge
pad=$(( ${cols:-0} - left_w - ${#rp} - margin ))
if [ "${cols:-0}" -gt 0 ] && [ "$pad" -ge 2 ]; then
  printf '%*s' "$pad" ''
else
  printf '  '
fi
printf '%b' "$rc"
echo
