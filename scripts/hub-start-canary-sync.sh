#!/usr/bin/env bash
# Root-only: install the start-canary helper scripts from an exact commit that is
# already on origin/main, so the production deploy never runs against a stale,
# out-of-band-installed helper (helper_sha256_mismatch).
#   hub-start-canary-sync.sh --sha <40-hex>
# Invoked by hub-deploy-gate-forced.sh (`hub-sync-helper`) through a narrow sudoers rule.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
LIB="${HUB_CANARY_SYNC_LIB:-/usr/local/sbin/hub-start-canary}"
STATE="${HUB_CANARY_SYNC_STATE:-/var/lib/hub-start-canary}"
REMOTE="${HUB_CANARY_SYNC_REMOTE:-https://github.com/alexeygrigorev/agent-hub.git}"
FILES=(hub-start-canary.sh hub_start_canary.py hub-deploy-gate-forced.sh hub-start-canary-sync.sh)
[[ $# -eq 2 && "$1" == "--sha" && "$2" =~ ^[0-9a-f]{40}$ ]] || { echo "usage: hub-start-canary-sync.sh --sha <40-hex>" >&2; exit 2; }
SHA="$2"
[[ "${EUID:-$(id -u)}" -eq 0 || -n "${HUB_CANARY_SYNC_ALLOW_NONROOT:-}" ]] || { echo "must run as root" >&2; exit 2; }
mkdir -p "$STATE"
exec 9>"$STATE/.lock"
flock -w 120 9
REPO="$STATE/repo.git"
[[ -d "$REPO" ]] || git init -q --bare "$REPO"
git -C "$REPO" fetch -q --no-tags --force "$REMOTE" "+refs/heads/main:refs/heads/main"
git -C "$REPO" cat-file -e "$SHA^{commit}" 2>/dev/null || { echo "commit $SHA not found on main" >&2; exit 1; }
git -C "$REPO" merge-base --is-ancestor "$SHA" refs/heads/main || { echo "commit $SHA is not on main" >&2; exit 1; }
TMP="$(mktemp -d "$STATE/stage.XXXXXX")"
trap 'rm -rf -- "$TMP"' EXIT
for f in "${FILES[@]}"; do
  git -C "$REPO" show "$SHA:scripts/$f" > "$TMP/$f"
done
bash -n "$TMP/hub-start-canary.sh" "$TMP/hub-deploy-gate-forced.sh" "$TMP/hub-start-canary-sync.sh"
python3 -I -S -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' "$TMP/hub_start_canary.py"
changed=0
OWN=(); [[ "${EUID:-$(id -u)}" -eq 0 ]] && OWN=(-o root -g root)
for f in "${FILES[@]}"; do
  if ! cmp -s "$TMP/$f" "$LIB/$f"; then
    install ${OWN[@]+"${OWN[@]}"} -m 755 "$TMP/$f" "$LIB/.$f.new"
    mv -f "$LIB/.$f.new" "$LIB/$f"
    changed=1
  fi
done
echo "hub-start-canary helper synced to $SHA (changed=$changed)"
