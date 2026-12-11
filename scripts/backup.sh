#!/usr/bin/env bash
# Verified backup of the quotes volume (the SQLite database) BEFORE upgrading. Never deletes the volume.
# Run it FROM the checkout whose stack is running (or set RP_OLD_CHECKOUT); it may live in the new checkout.
#
#   bash scripts/backup.sh                      # inspect/acquire helper -> stop stack -> copy -> verify -> migrate a copy
#   bash scripts/backup.sh --dest ~/rp-backups  # where the backup lands (default: $HOME)
#   bash scripts/backup.sh --helper IMAGE       # use this image as the copy helper (must already be local)
#   bash scripts/backup.sh --check-only         # only inspect/acquire the helper and stop there (stack untouched)
#
# Order matters. The 1.1 run failed because the helper image was chosen by an image ID that stopped
# existing once the old stack came down. So this script:
#   1. resolves the helper image and PROVES it runs (`docker run --rm IMAGE true`) while the stack is up;
#   2. pins it under a local tag so a later compose rebuild or untag cannot remove it;
#   3. only then stops the old stack (volume kept; `down` without -v);
#   4. copies quotes.sqlite from the volume read-only, then verifies the FILE on the host:
#      non-empty, SQLite header, PRAGMA integrity_check, quotes table, row count, SHA-256 sidecar;
#   5. runs scripts/migration_check.py on a disposable copy of that backup.
# It stops with a message at the first failed step. It never runs `down -v`, `volume rm` or `prune`.
set -euo pipefail
CALLER="$PWD"                      # run it from the checkout whose stack is RUNNING (or set RP_OLD_CHECKOUT)
cd "$(dirname "$0")/.."            # this checkout supplies the verifier, the migration check and its venv
OLD="${RP_OLD_CHECKOUT:-$CALLER}"
DEST="$HOME"; HELPER=""; CHECK_ONLY=0; VOLUME="${RP_VOLUME:-releasepilot_quotes}"
while [[ $# -gt 0 ]]; do case "$1" in
  --dest) DEST="$2"; shift 2 ;; --helper) HELPER="$2"; shift 2 ;; --check-only) CHECK_ONLY=1; shift ;;
  *) sed -n '2,6p' "$0"; exit 2 ;; esac; done
DOCKER=(docker --host unix:///var/run/docker.sock)
if [[ ! -w /var/run/docker.sock ]]; then DOCKER=(sudo "${DOCKER[@]}"); fi
fail() { echo "FAIL: $1" >&2; [[ -n "${2:-}" ]] && echo "  next: $2" >&2; exit "${3:-1}"; }
PIN=releasepilot-backup-helper:local

echo "== 1. Helper image (stack still running; nothing stopped yet)"
"${DOCKER[@]}" volume inspect "$VOLUME" >/dev/null 2>&1 \
  || fail "volume $VOLUME not found" "sudo docker volume ls   # then RP_VOLUME=<name> bash scripts/backup.sh" 2
if [[ -z "$HELPER" ]]; then
  for candidate in "$PIN" alpine:3.20 alpine:latest busybox:latest; do
    if "${DOCKER[@]}" image inspect "$candidate" >/dev/null 2>&1; then HELPER="$candidate"; break; fi
  done
fi
if [[ -z "$HELPER" ]]; then
  echo "No local helper image. Acquiring alpine:3.20 NOW, while the old stack is still running."
  "${DOCKER[@]}" pull alpine:3.20 || fail "could not pull alpine:3.20 (offline?)" "load a helper first: docker pull alpine:3.20, or pass --helper IMAGE" 2
  HELPER=alpine:3.20
fi
"${DOCKER[@]}" image inspect "$HELPER" >/dev/null 2>&1 || fail "helper image $HELPER is not available locally" "docker pull $HELPER" 2
"${DOCKER[@]}" run --rm --entrypoint sh "$HELPER" -c 'command -v cp >/dev/null' \
  || fail "helper image $HELPER cannot run 'cp'" "choose another image with --helper" 2
HELPER_ID=$("${DOCKER[@]}" image inspect -f '{{.Id}}' "$HELPER")
"${DOCKER[@]}" tag "$HELPER_ID" "$PIN"            # a tag we own: survives rebuilds of the project's images
echo "ok helper $HELPER -> $HELPER_ID (pinned as $PIN)"
[[ $CHECK_ONLY -eq 0 ]] || { echo "check-only: stopping here, stack untouched."; exit 0; }

mkdir -p "$DEST"; STAMP=$(date -u +%Y%m%dT%H%M%SZ); OUT="$DEST/quotes-backup-$STAMP.sqlite"
echo "== 2. Stop the old stack (volume is kept)"
[[ -f "$OLD/scripts/engine" ]] || fail "no scripts/engine in $OLD" "cd to the checkout whose stack is running, or set RP_OLD_CHECKOUT=/path" 2
(cd "$OLD" && bash scripts/engine down)   # its own engine script: the project guard needs its own working directory
echo "== 3. Copy from the volume (read-only mount) with the pinned helper"
"${DOCKER[@]}" image inspect "$PIN" >/dev/null 2>&1 || fail "pinned helper vanished after the stack stopped" "re-run with --helper IMAGE; the volume is intact" 2
"${DOCKER[@]}" run --rm --entrypoint sh -v "$VOLUME":/data:ro -v "$(cd "$DEST" && pwd)":/out "$PIN" \
  -c "cp /data/quotes.sqlite /out/$(basename "$OUT") && chmod 600 /out/$(basename "$OUT")" \
  || fail "copy failed; the volume was not modified" "sudo docker run --rm -v $VOLUME:/data:ro $PIN ls -l /data"
echo "== 4. Verify the backup file"
.venv/bin/python scripts/backup_verify.py "$OUT" || fail "backup verification failed; $OUT is not trustworthy" "the volume is untouched; fix the cause and re-run"
echo "== 5. Migration on a disposable copy of the backup"
.venv/bin/python scripts/migration_check.py "$OUT" || fail "migration check failed on the copy; do NOT start the new stack" "keep $OUT; report the failure"
echo
echo "Backup verified: $OUT (sha256 in $OUT.sha256)"
echo "Next: cd to the 1.2 checkout, bash scripts/engine up, then in a second terminal: bash scripts/engine devops-server"
echo "Rollback: bash scripts/engine down here, bash scripts/engine up in the previous checkout. The volume is never deleted."
