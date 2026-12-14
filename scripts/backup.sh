#!/usr/bin/env bash
# Verified, private backup of the quotes volume (the SQLite database) BEFORE upgrading. Never deletes the volume.
# Run it FROM the checkout whose stack is running (or set RP_OLD_CHECKOUT); it may live in the new checkout.
#
#   bash scripts/backup.sh                      # validate -> stop stack -> copy -> snapshot -> verify -> migrate a copy
#   bash scripts/backup.sh --dest ~/rp-backups  # where the backup lands (default: ~/rp-backups, created 0700)
#   bash scripts/backup.sh --helper IMAGE       # use this image as the copy helper (must already be local)
#   bash scripts/backup.sh --check-only         # validate everything that can be validated; stop nothing
#
# 1.3 order (P0.1). Everything that can fail safely fails BEFORE the old stack is stopped:
#   1. project identity: the volume carries the releasepilot/quotes compose labels, and any running
#      project containers belong to the checkout we are about to stop;
#   2. helper image: resolved, proven to run, pinned under a local tag;
#   3. destination: a real directory you own, mode 0700 (created 0700 if absent), no links, safe characters,
#      enough free space; a private exclusive staging directory is created inside it;
#   4. only then the old stack is stopped (volume kept; `down` without -v).
# Copy: a throwaway helper container with the volume mounted READ-ONLY, no network, no capabilities except
# CHOWN and DAC_OVERRIDE, copies quotes.sqlite plus any -wal / -journal sidecar into the staging directory and
# hands those few named files to you (chown of each file, never recursive). The inner shell code is a constant:
# no user path is ever interpolated into it. scripts/backup_snapshot.py then lets SQLite recover on the staged
# COPY and writes one consistent 0600 file (online backup API), which backup_verify.py and migration_check.py
# check. If anything fails after the stop, the script reports the ACTUAL stack state and does NOT restart it.
# It never runs `down -v`, `volume rm` or `prune`.
set -euo pipefail
CALLER="$PWD"                      # run it from the checkout whose stack is RUNNING (or set RP_OLD_CHECKOUT)
cd "$(dirname "$0")/.."            # this checkout supplies the verifier, the migration check and its venv
OLD="${RP_OLD_CHECKOUT:-$CALLER}"
PY="${RP_PY:-.venv/bin/python}"
DEST="$HOME/rp-backups"; HELPER=""; CHECK_ONLY=0; VOLUME="${RP_VOLUME:-releasepilot_quotes}"
while [[ $# -gt 0 ]]; do case "$1" in
  --dest) [[ $# -ge 2 ]] || { echo "--dest needs a directory" >&2; exit 2; }; DEST="$2"; shift 2 ;;
  --helper) [[ $# -ge 2 ]] || { echo "--helper needs an image" >&2; exit 2; }; HELPER="$2"; shift 2 ;;
  --check-only) CHECK_ONLY=1; shift ;;
  *) sed -n '2,7p' "$0"; exit 2 ;; esac; done
if [[ -n "${RP_DOCKER_BIN:-}" ]]; then DOCKER=("$RP_DOCKER_BIN")      # tests substitute a simulated engine
else
  DOCKER=(docker --host unix:///var/run/docker.sock)
  if [[ ! -w /var/run/docker.sock ]]; then DOCKER=(sudo "${DOCKER[@]}"); fi
fi
PIN=releasepilot-backup-helper:local
STACK_STOPPED=0; STAGE=""; STAMP=$(date -u +%Y%m%dT%H%M%SZ)-$$

stack_state() { "${DOCKER[@]}" ps -a --filter label=com.docker.compose.project=releasepilot --format '  {{.Names}}: {{.Status}}' 2>/dev/null || echo "  (could not read the engine)"; }
cleanup() {
  local rc=$?
  if [[ -n "$STAGE" && -d "$STAGE" && ! -L "$STAGE" ]]; then
    for n in quotes.sqlite quotes.sqlite-wal quotes.sqlite-journal; do rm -f -- "$STAGE/$n"; done
    rmdir -- "$STAGE" 2>/dev/null || true
  fi
  if [[ $rc -ne 0 && $STACK_STOPPED -eq 1 ]]; then
    {
      echo
      echo "The old stack was stopped by this script and has NOT been restarted. Actual state now:"
      stack_state
      echo "The volume $VOLUME was never written or deleted. Decide with the output above:"
      echo "  restart the previous stack: (cd \"$OLD\" && bash scripts/engine up)    # only after you understand the failure"
    } >&2
  fi
}
trap cleanup EXIT
fail() { echo "FAIL: $1" >&2; [[ -n "${2:-}" ]] && echo "  next: $2" >&2; exit "${3:-1}"; }

# RP_ALLOW_ROOT exists only so the offline tests can run as root in a container; never set it for real use.
[[ $(id -u) -ne 0 || -n "${RP_ALLOW_ROOT:-}" ]] || fail "run as your ordinary Ubuntu user, not root" "bash scripts/backup.sh (sudo is used only for docker)" 2
[[ -x "$PY" ]] || fail "$PY not found" "bash scripts/setup.sh" 2
[[ -f "$OLD/scripts/engine" ]] || fail "no scripts/engine in $OLD" "cd to the checkout whose stack is running, or set RP_OLD_CHECKOUT=/path" 2

echo "== 1. Validate before anything is stopped: project identity, helper image, destination"
"${DOCKER[@]}" volume inspect "$VOLUME" >/dev/null 2>&1 \
  || fail "volume $VOLUME not found" "sudo docker volume ls   # then RP_VOLUME=<name> bash scripts/backup.sh" 2
labels=$("${DOCKER[@]}" volume inspect -f '{{index .Labels "com.docker.compose.project"}}|{{index .Labels "com.docker.compose.volume"}}' "$VOLUME")
[[ "$labels" == "releasepilot|quotes" ]] \
  || fail "volume $VOLUME is not the ReleasePilot quotes volume (compose labels: '$labels')" "sudo docker volume inspect $VOLUME; set RP_VOLUME only for the volume compose created" 2
for cid in $("${DOCKER[@]}" ps -q --filter label=com.docker.compose.project=releasepilot); do
  dir=$("${DOCKER[@]}" inspect -f '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' "$cid")
  [[ "$dir" == "$OLD" ]] || fail "the running releasepilot project belongs to $dir, not $OLD" "cd to that checkout or set RP_OLD_CHECKOUT=$dir" 2
done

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
"${DOCKER[@]}" run --rm --network none --cap-drop ALL --security-opt no-new-privileges --entrypoint sh "$HELPER" -c 'command -v cp >/dev/null && command -v chown >/dev/null && command -v chmod >/dev/null' \
  || fail "helper image $HELPER lacks cp/chown/chmod" "choose another image with --helper" 2
HELPER_ID=$("${DOCKER[@]}" image inspect -f '{{.Id}}' "$HELPER")
"${DOCKER[@]}" tag "$HELPER_ID" "$PIN"            # a tag we own: survives rebuilds of the project's images
echo "ok helper $HELPER -> $HELPER_ID (pinned as $PIN)"

# Destination: resolved once, safe characters only (it becomes a bind-mount argument), a real private directory.
[[ ! -L "$DEST" ]] || fail "$DEST is a symbolic link" "choose a real directory with --dest" 2   # checked BEFORE resolving it
DEST=$(realpath -m -- "$DEST")
[[ "$DEST" =~ ^/[A-Za-z0-9_./+@=\ -]+$ ]] || fail "destination '$DEST' contains characters that are unsafe in a bind mount (: , quotes or control characters)" "choose a plain path with --dest" 2
[[ ! -L "$DEST" ]] || fail "$DEST is a symbolic link" "choose a real directory with --dest" 2
if [[ ! -e "$DEST" ]]; then mkdir -m 700 -- "$DEST" || fail "cannot create $DEST" "choose another --dest" 2; fi
[[ -d "$DEST" ]] || fail "$DEST is not a directory" "choose another --dest" 2
[[ $(stat -c %u -- "$DEST") == "$(id -u)" ]] || fail "$DEST is not owned by you" "choose a directory you own" 2
(( (8#$(stat -c %a -- "$DEST") & 8#077) == 0 )) || fail "$DEST is accessible to other users (mode $(stat -c %a -- "$DEST"))" "chmod 700 $DEST, or choose a private --dest" 2
[[ -w "$DEST" ]] || fail "$DEST is not writable" "choose another --dest" 2
used=$("${DOCKER[@]}" run --rm --network none --cap-drop ALL --security-opt no-new-privileges --entrypoint sh -v "$VOLUME":/data:ro "$PIN" \
  -c 'n=0; for f in /data/quotes.sqlite /data/quotes.sqlite-wal /data/quotes.sqlite-journal; do if [ -f "$f" ]; then n=$((n + $(wc -c < "$f"))); fi; done; echo $n') \
  || fail "cannot read the volume with the helper" "sudo docker run --rm -v $VOLUME:/data:ro $PIN ls -l /data" 2
[[ "$used" =~ ^[0-9]+$ && "$used" -gt 0 ]] || fail "the volume holds no quotes.sqlite" "this is not a populated ReleasePilot volume; nothing to back up" 2
free=$(df --output=avail -B1 -- "$DEST" | tail -1 | tr -d ' ')
(( free > used * 3 + 1048576 )) || fail "not enough free space in $DEST ($free bytes free, $used bytes of database)" "free space or choose another --dest" 2
echo "ok destination $DEST (private, $free bytes free; database + sidecars $used bytes)"
[[ $CHECK_ONLY -eq 0 ]] || { echo "check-only: everything validated, stack untouched."; exit 0; }
STAGE=$(mktemp -d "$DEST/.stage.XXXXXX")          # exclusive, mode 0700, owned by you
OUT="$DEST/quotes-backup-$STAMP.sqlite"
[[ ! -e "$OUT" && ! -L "$OUT" ]] || fail "$OUT already exists" "backups are never overwritten; re-run" 2

echo "== 2. Stop the old stack (volume is kept)"
STACK_STOPPED=1
(cd "$OLD" && bash scripts/engine down)   # its own engine script: the project guard needs its own working directory
[[ -z "$("${DOCKER[@]}" ps -q --filter label=com.docker.compose.project=releasepilot)" ]] \
  || fail "project containers are still running after the stop" "the copy needs a stopped database; inspect with: docker ps" 1

echo "== 3. Copy from the volume (read-only mount) into the private staging directory"
"${DOCKER[@]}" image inspect "$PIN" >/dev/null 2>&1 || fail "pinned helper vanished after the stack stopped" "re-run with --helper IMAGE; the volume is intact" 1
# Constant inner script. Arguments are numeric ids only; no path from the user reaches it.
read -r -d '' INNER <<'INNEREOF' || true
set -eu
uid=$1; gid=$2
case "$uid$gid" in ''|*[!0-9]*) echo "bad ids" >&2; exit 64 ;; esac
cd /data
for f in quotes.sqlite quotes.sqlite-wal quotes.sqlite-journal; do
  if [ -L "$f" ]; then echo "refusing a symbolic link: $f" >&2; exit 65; fi
  [ -e "$f" ] || continue
  if [ ! -f "$f" ]; then echo "refusing a non-regular entry: $f" >&2; exit 65; fi
  cp -- "$f" "/out/$f"
  chmod 600 "/out/$f"
  chown "$uid:$gid" "/out/$f"
done
[ -f /out/quotes.sqlite ] || { echo "quotes.sqlite missing" >&2; exit 66; }
INNEREOF
"${DOCKER[@]}" run --rm --network none --read-only --pids-limit 32 --memory 64m \
  --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE --security-opt no-new-privileges \
  --entrypoint sh -v "$VOLUME":/data:ro -v "$STAGE":/out "$PIN" -c "$INNER" sh "$(id -u)" "$(id -g)" \
  || fail "copy failed; the volume was not modified" "sudo docker run --rm -v $VOLUME:/data:ro $PIN ls -l /data" 1

echo "== 4. Consistent snapshot (SQLite recovers on the staged copy), then verify"
"$PY" scripts/backup_snapshot.py "$STAGE" "$OUT" || fail "snapshot failed; nothing was written to $OUT" "the volume is untouched; fix the cause and re-run" 1
"$PY" scripts/backup_verify.py "$OUT" || fail "backup verification failed; $OUT is not trustworthy" "the volume is untouched; fix the cause and re-run" 1
echo "== 5. Migration on a disposable copy of the backup"
"$PY" scripts/migration_check.py "$OUT" || fail "migration check failed on the copy; do NOT start the new stack" "keep $OUT; report the failure" 1
echo
echo "Backup verified: $OUT (sha256 in $OUT.sha256)"
echo "The previous stack is STOPPED (volume kept). Next: cd to the 1.3 checkout, bash scripts/engine up, then in a second terminal: bash scripts/engine devops-server"
echo "Rollback: bash scripts/engine down here, bash scripts/engine up in the previous checkout. The volume is never deleted."
