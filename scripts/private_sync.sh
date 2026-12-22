#!/bin/sh
# Sync gitignored local files (broker profiles, workflow definitions) between machines through a
# separate PRIVATE repo. Its git dir is .private.git, so files stay in place and the
# public repo never sees them. The repo can be shared: each project has a branch of its own.
#
#   scripts/private_sync.sh init <private-repo-url>   once per machine, sends nothing
#   scripts/private_sync.sh                           commit local changes, pull, push
#   scripts/private_sync.sh pull                      the same without the push, for a read-only machine
#
# Never synced: credentials (copy config/credentials.yaml by hand), runs, reports, scheduler state.
# Each machine keeps its own config.yaml (model address and key), config/schedules.yaml (phone, on/off)
# and recovery lessons, which it writes while running and which quote account screens.
set -eu
cd "$(dirname "$0")/.."
branch=mobilerun
g() { git --git-dir=.private.git --work-tree=. -c user.name="$(hostname -s)" -c user.email=sync@localhost -c advice.mergeConflict=false "$@"; }

mode=${1:-push}
case $mode in
    init) url=${2:?usage: $0 init <private-repo-url>} ;;
    push | pull) url=$(g remote get-url origin 2>/dev/null) || { echo "run first: $0 init <private-repo-url>" >&2; exit 1; } ;;
    *) echo "usage: $0 [init <private-repo-url> | pull]" >&2; exit 1 ;;
esac

# Checked on every sync: a repo can be created, or later switched, public by mistake.
web=$(echo "$url" | sed -E 's#^(ssh://)?git@([^:/]+)[:/]#https://\2/#; s#\.git$##')
case $web in https://*)
    if [ "$(curl -s -o /dev/null -w '%{http_code}' "$web")" = 200 ]; then
        echo "refusing to sync: $web is publicly readable" >&2; exit 1
    fi ;;
esac

if [ "$mode" = init ]; then
    g init -q -b "$branch"
    g remote add origin "$url" 2>/dev/null || g remote set-url origin "$url"
    echo "ready. Next: $0, or on a machine that must not send anything: $0 pull"
    exit
fi

list=$(mktemp)
trap 'rm -f "$list"' EXIT
{
    find config workflows \
        \( -name runs -o -name reports -o -name _schedules -o -name .locks -o -name local-inspection-tests -o -name recovery \) -prune -o \
        -type f ! -name 'credentials*' ! -name schedules.yaml ! -name '*.lock' ! -name .DS_Store -print0 2>/dev/null || true
    g ls-files -z
} >"$list"
# Empty on a new machine, where `add -A` without paths would stage the whole checkout.
[ ! -s "$list" ] || g add -f -A --pathspec-from-file="$list" --pathspec-file-nul
# One local commit on top of the last sync: a change that conflicted once must not be replayed after it was put right.
if last=$(g merge-base HEAD "refs/remotes/origin/$branch" 2>/dev/null); then
    g reset -q --soft "$last"
else
    g update-ref -d HEAD 2>/dev/null || true
fi
g diff --cached --quiet || g commit -q -m "sync from $(hostname -s)"

# On its own line, so an unreachable repo stops here instead of looking like a missing branch.
remote=$(g ls-remote origin "refs/heads/$branch")
if [ -n "$remote" ]; then
    g pull -q --rebase origin "$branch" >/dev/null 2>&1 || {
        files=$(g diff --name-only --diff-filter=U)
        g rebase --abort 2>/dev/null || { echo "could not pull from $url" >&2; exit 1; }
        echo "changed on both machines, nothing was overwritten:" >&2
        echo "$files" | sed 's/^/  /' >&2
        echo "To take the other machine's copy, then run this script again:" >&2
        echo "  git --git-dir=.private.git --work-tree=. checkout FETCH_HEAD -- <file>" >&2
        exit 1
    }
elif [ "$mode" = pull ]; then
    echo "nothing to pull: $url has no branch $branch yet" >&2; exit 1
fi
if [ "$mode" = push ]; then
    g push -q origin "HEAD:refs/heads/$branch"
elif [ "$(g rev-list --count FETCH_HEAD..HEAD)" != 0 ]; then
    echo "changed only on this machine, not sent:"
    g diff --name-status FETCH_HEAD HEAD
fi
echo "synced: $(g log -1 --format='%h %s')"
