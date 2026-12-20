#!/bin/sh
# Sync gitignored local files (config, workflow definitions) between machines through a
# separate PRIVATE repo. Its git dir is .private.git, so files stay in place and the
# public repo never sees them.
#
#   scripts/private_sync.sh init <private-repo-url>   once per machine
#   scripts/private_sync.sh                           commit local changes, pull, push
#
# Never synced: credentials (copy config/credentials.yaml by hand), runs, reports, scheduler state.
set -eu
cd "$(dirname "$0")/.."
g() { git --git-dir=.private.git --work-tree=. "$@"; }

if [ "${1:-}" = init ]; then
    url=${2:?usage: $0 init <private-repo-url>}
else
    url=$(g remote get-url origin 2>/dev/null) || { echo "run first: $0 init <private-repo-url>" >&2; exit 1; }
fi

# Checked on every sync: a repo can be created, or later switched, public by mistake.
web=$(echo "$url" | sed -E 's#^(ssh://)?git@([^:/]+)[:/]#https://\2/#; s#\.git$##')
case $web in https://*)
    if [ "$(curl -s -o /dev/null -w '%{http_code}' "$web")" = 200 ]; then
        echo "refusing to sync: $web is publicly readable" >&2; exit 1
    fi ;;
esac

if [ "${1:-}" = init ]; then
    g init -q -b main
    g remote add origin "$url" 2>/dev/null || g remote set-url origin "$url"
fi

list=$(mktemp)
trap 'rm -f "$list"' EXIT
{
    find config.yaml config workflows \
        \( -name runs -o -name reports -o -name _schedules -o -name .locks -o -name local-inspection-tests \) -prune -o \
        -type f ! -name 'credentials*' ! -name '*.lock' ! -name .DS_Store -print0 2>/dev/null || true
    g ls-files -z
} >"$list"
# Empty on a new machine, where `add -A` without paths would stage the whole checkout.
[ ! -s "$list" ] || g add -f -A --pathspec-from-file="$list" --pathspec-file-nul
g diff --cached --quiet || g commit -q -m "sync from $(hostname -s)"

if g ls-remote --exit-code origin main >/dev/null; then
    g pull -q --rebase origin main || {
        g rebase --abort 2>/dev/null || true
        echo "both machines changed the same file; nothing was overwritten. Compare with:" >&2
        echo "  git --git-dir=.private.git --work-tree=. diff HEAD FETCH_HEAD" >&2
        exit 1
    }
fi
g push -q -u origin main
echo "synced: $(g log -1 --format='%h %s')"
