#!/usr/bin/env bash
# Deploy committed changes under app/ to the Pi (no internet on the Pi, so this uses ssh).
#
# What it does
#   1. Works out which app/ files changed between the `pi-deployed` git tag
#      (= the last commit known to match the Pi) and HEAD.
#   2. DRIFT CHECK: for every one of those files that already exists on the Pi, the Pi's copy
#      must still equal the `pi-deployed` version (ignoring CR). If it doesn't, someone changed
#      the Pi directly and this script REFUSES to overwrite it. Snapshot the Pi into git first
#      (see CLAUDE.md "Deployment workflow").
#   3. Copies each file from the committed git blob (so line endings are always LF), atomically.
#   4. Restarts only the service(s) the changed files belong to (skip with --no-restart).
#   5. Verifies the Pi's copy now matches HEAD and the web UI answers, then moves `pi-deployed`.
#
# Usage:  scripts/deploy-to-pi.sh [--no-restart] [--dry-run]
set -euo pipefail

PI="${PI_HOST:-pi@192.168.7.5}"
PIROOT="/home/pi/sf2"
BASE="pi-deployed"
RESTART=1; DRY=0
for a in "$@"; do
  case "$a" in
    --no-restart) RESTART=0 ;;
    --dry-run)    DRY=1 ;;
    *) echo "unknown option: $a"; exit 2 ;;
  esac
done

cd "$(git rev-parse --show-toplevel)"
SSH=(ssh -n -o BatchMode=yes -o ConnectTimeout=8 "$PI")

git rev-parse -q --verify "refs/tags/$BASE" >/dev/null ||
  { echo "ERROR: tag '$BASE' missing. Create it at a commit known to match the Pi."; exit 1; }
[ -z "$(git status --porcelain --untracked-files=no -- app)" ] ||
  { echo "ERROR: uncommitted changes under app/. Commit first, then deploy."; exit 1; }

mapfile -t FILES   < <(git diff --name-only --diff-filter=AMR "$BASE" HEAD -- app/)
mapfile -t DELETED < <(git diff --name-only --diff-filter=D   "$BASE" HEAD -- app/)

if [ "${#FILES[@]}" -eq 0 ] && [ "${#DELETED[@]}" -eq 0 ]; then
  echo "Nothing to deploy: HEAD == $BASE for app/."; exit 0
fi

md5_pi()  { "${SSH[@]}" "tr -d '\r' < '$PIROOT/$1' 2>/dev/null | md5sum | cut -c1-32"; }
md5_git() { git show "$1:$2" | tr -d '\r' | md5sum | cut -c1-32; }

echo "Files to deploy (${#FILES[@]}):"; printf '  %s\n' "${FILES[@]}"
[ "${#DELETED[@]}" -gt 0 ] && { echo "Deleted in git (NOT removed from the Pi, do that by hand if wanted):"; printf '  %s\n' "${DELETED[@]}"; }

# --- 2. drift check -----------------------------------------------------------------------
DRIFT=0
for f in "${FILES[@]}"; do
  if git cat-file -e "$BASE:$f" 2>/dev/null; then
    if [ "$(md5_pi "$f")" != "$(md5_git "$BASE" "$f")" ]; then
      echo "DRIFT: $f on the Pi differs from $BASE (changed on the Pi but not in git)"; DRIFT=1
    fi
  fi
done
if [ "$DRIFT" -eq 1 ]; then
  echo "Refusing to overwrite. Pull the Pi's copy into git first (CLAUDE.md > Deployment workflow), rebase, retry."
  exit 1
fi
[ "$DRY" -eq 1 ] && { echo "Dry run OK: no drift, nothing copied."; exit 0; }

# --- 3. copy ------------------------------------------------------------------------------
for f in "${FILES[@]}"; do
  dest="$PIROOT/$f"
  git show "HEAD:$f" | ssh -o BatchMode=yes "$PI" "mkdir -p '$(dirname "$dest")' && cat > '$dest.deploy-tmp' && mv '$dest.deploy-tmp' '$dest'"
  echo "  copied $f"
done

# --- 4. restart only what changed --------------------------------------------------------
UNITS=()
for f in "${FILES[@]}"; do
  case "$f" in
    app/backend/*.py|app/backend/config.json) UNITS+=(smart-factory.service) ;;
    app/robotarmv3-pi-service/*.js|app/robotarmv3-pi-service/*.urdf|app/robotarmv3-pi-service/*.json) UNITS+=(robotarmv3-pi.service) ;;
  esac
done
if [ "${#UNITS[@]}" -gt 0 ]; then
  mapfile -t UNITS < <(printf '%s\n' "${UNITS[@]}" | sort -u)
  if [ "$RESTART" -eq 1 ]; then
    echo "Restarting: ${UNITS[*]}"
    "${SSH[@]}" "sudo systemctl restart ${UNITS[*]}"
    sleep 6
  else
    echo "NOTE: ${UNITS[*]} need a restart (skipped by --no-restart)."
  fi
else
  echo "Frontend-only change: no restart needed (the server sends no-cache headers; hard-refresh the browser)."
fi

# --- 5. verify ---------------------------------------------------------------------------
BAD=0
for f in "${FILES[@]}"; do
  [ "$(md5_pi "$f")" = "$(md5_git HEAD "$f")" ] || { echo "VERIFY FAILED: $f"; BAD=1; }
done
CODE="$("${SSH[@]}" "curl -sk -o /dev/null -w '%{http_code}' https://localhost:8080/robot-arm.html")"
[ "$CODE" = "200" ] || { echo "VERIFY FAILED: web UI answered HTTP $CODE"; BAD=1; }
[ "$BAD" -eq 0 ] || exit 1

git tag -f "$BASE" HEAD >/dev/null
echo "Deployed and verified. '$BASE' now at $(git rev-parse --short HEAD)."
