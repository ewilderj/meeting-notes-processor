#!/bin/bash
# Scan files that would be published for private or setup-specific details.
#
# Generic checks catch UUIDs (tenant/client IDs), real home-directory paths and
# non-example email addresses. Personal terms (hostnames, account names, private
# package feeds, coworker names) go in the gitignored .public-denylist, one
# case-insensitive extended regex per line, so this tracked file never names them.
set -uo pipefail

cd "$(git rev-parse --show-toplevel)"
DENYLIST="${PUBLIC_DENYLIST:-.public-denylist}"
EXCLUDES=(':!*.lock' ':!package-lock.json' ':!LICENSE' ':!scripts/check-public.sh')
status=0

report() {
    echo "✗ $1:"
    sed 's/^/    /'
    status=1
}

scan() {
    git grep --untracked -n -I "$@" -- "${EXCLUDES[@]}"
}

hits=$(scan -i -E '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
[ -n "$hits" ] && report "UUIDs (tenant, client or session IDs?)" <<<"$hits"

hits=$(scan -E '/(Users|home)/[A-Za-z]' | grep -v -E '/(Users|home)/(CHANGEME|USER|user|you)(/|<|"|$)')
[ -n "$hits" ] && report "Real home-directory paths (use /Users/CHANGEME)" <<<"$hits"

hits=$(scan -i -E '[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}' |
    grep -v -i -E '(@|\.)(example\.(com|org|net)|test\.com)|users\.noreply\.github\.com|git@github\.com|YOUR_[A-Z_]+@')
[ -n "$hits" ] && report "Email addresses (use example.com)" <<<"$hits"

if [ -f "$DENYLIST" ]; then
    patterns=$(grep -v -E '^[[:space:]]*(#|$)' "$DENYLIST")
    if [ -n "$patterns" ]; then
        hits=$(scan -i -E -f <(printf '%s\n' "$patterns"))
        [ -n "$hits" ] && report "Terms from $DENYLIST" <<<"$hits"
        author="$(git config user.email || true)"
        if [ -n "$author" ] && grep -q -i -E -f <(printf '%s\n' "$patterns") <<<"$author"; then
            echo "✗ git user.email matches $DENYLIST; set a public address for this repo"
            status=1
        fi
    fi
else
    echo "note: no $DENYLIST found; only generic checks ran"
fi

[ "$status" -eq 0 ] && echo "✓ No private details found"
exit "$status"
