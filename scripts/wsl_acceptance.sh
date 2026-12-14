#!/usr/bin/env bash
# WSL acceptance for ReleasePilot 1.3 (stages unchanged from 1.2 except verify-append). Operator-driven: one stage per invocation, never chained.
# Nothing here publishes to GitHub. Stages that change the target ask you to type a word.
#
#   bash scripts/wsl_acceptance.sh offline          # no Docker, no keys: tests, offline matrix, scripted replay
#   bash scripts/wsl_acceptance.sh preflight [seeded|corrected]   # check target state, stack, backend routes, broker
#   bash scripts/wsl_acceptance.sh baseline         # seeded: clean + member regression (no keys)
#   bash scripts/wsl_acceptance.sh idempotency      # corrected-or-seeded: previews write nothing, finals correlate to a quote
#   bash scripts/wsl_acceptance.sh help-projection  # real browser: the desk-plain help paragraph reaches the parser
#   bash scripts/wsl_acceptance.sh approval         # seeded: fresh-process approval + verification-only retry
#   bash scripts/wsl_acceptance.sh agent-trace      # seeded, needs keys, canary first: detect -> approve -> fix -> verify
#   bash scripts/wsl_acceptance.sh verify-append RUN # append ONE deterministic verification attempt to an APPROVED, remediated RUN (refuses any other run)
#   bash scripts/wsl_acceptance.sh recovery         # service stop: rejected, then approved (Docker)
#   bash scripts/wsl_acceptance.sh canary           # one ordinary hosted case; the gate before the full matrix
#   bash scripts/wsl_acceptance.sh experiment       # paired live run (needs a passing canary for this build)
#   bash scripts/wsl_acceptance.sh measure          # one-run memory measurement
#   bash scripts/wsl_acceptance.sh backup | migration   # verified backup, then migration on a disposable copy
#   bash scripts/wsl_acceptance.sh reset            # restore the seeded pricing bug (YOUR choice, never automatic)
#
# Exit codes: 0 ok; 1 an assertion failed; 2 a precondition/environment problem; 3 an INCONCLUSIVE
# verification (the customer journey is not shown broken; the message says how to append an attempt).
# Stages that change the target need a known starting state, so run them one at a time and reset
# between the seeded-defect stages (baseline, approval and agent-trace all start from the seeded bug).
set -uo pipefail
cd "$(dirname "$0")/.."
unset GITHUB_PERSONAL_ACCESS_TOKEN RP_GITHUB_REPO || true
PY="${RP_PY:-.venv/bin/python}"
chk() { "$PY" scripts/acceptance_lib.py "$@"; }
# must: run a check; on failure stop with ITS exit code (the check already printed what and what next).
must() { "$@"; local rc=$?; [[ $rc -eq 0 ]] || { echo "STOPPED: $* (exit $rc)" >&2; exit $rc; }; }
qa() { bash scripts/qa "$@"; }
say() { printf '\n== %s\n' "$*"; }
nokeys() { env -u GEMINI_API_KEY -u GROQ_API_KEY "$@"; }
need_keys() { [[ -n "${GEMINI_API_KEY:-}${GROQ_API_KEY:-}" ]] || { echo 'Load your keys first: set -a; source .env; set +a' >&2; exit 2; }; }
# run_id: run a qa command and capture only the run id, showing qa's own error text if it fails.
run_id() { local out err; err=$(mktemp); out=$("$@" --id-only 2>"$err") || { echo "FAIL: $* -> $(tail -3 "$err")" >&2; rm -f "$err"; exit 1; }; rm -f "$err"; printf '%s' "$out"; }
confirm() { read -r -p "$1 Type $2: " answer; [[ "$answer" == "$2" ]]; }

case "${1:-}" in
offline)
  say "Offline suite, offline matrix and scripted replay (no Docker, no keys)"
  nokeys "$PY" -m pytest -q || exit 1
  nokeys bash scripts/qa eval --suite offline --mode both || exit 1
  nokeys bash scripts/qa eval --suite experiment-offline --mode all || exit 1 ;;
preflight)
  say "Preflight (${2:-seeded})"
  must chk precondition --state "${2:-seeded}" --stack --broker ;;
baseline)
  say "Existing no-key baselines: clean standard journey, then the seeded member regression"
  must chk precondition --state seeded --stack
  a=$(run_id nokeys bash scripts/qa run standard); must chk field "$a" qa.classification pass
  b=$(run_id nokeys bash scripts/qa run member)
  must chk field "$b" qa.observed.displayed 100; must chk field "$b" qa.observed.api.amount 90
  must chk field "$b" incident.classification functional_regression
  echo "member regression run: $b (left pending; reject it or use the approval stage)" ;;
idempotency)
  say "Live idempotent submission. Previews write nothing; a final submission correlates to a real quote"
  must chk precondition --state "${2:-seeded}" --stack
  p=$(run_id nokeys bash scripts/qa run standard-preview --variant desk-wording)
  must chk field "$p" qa.classification pass; must chk preview-writes-nothing "$p"
  f=$(run_id nokeys bash scripts/qa run standard-final --variant desk)
  must chk field "$f" qa.classification pass; must chk final-correlates "$f"
  echo "A final journey shows one persisted quote bound to its key; the preview shows none." ;;
help-projection)
  say "Real-browser help-note projection (desk-plain): two final-looking names, the help paragraph explains them"
  must chk precondition --state "${2:-seeded}" --stack
  # Baseline reads names and roles only, so it must abstain here with zero clicks; the report still carries the notes.
  h=$(run_id nokeys bash scripts/qa run standard-final --variant desk-plain)
  must chk field "$h" qa.terminal.code ambiguous_control; must chk field "$h" qa.submission.dispatches 0
  must chk help-projection "$h" ;;
approval)
  say "Fresh-process approval, then a verification-only retry (no approval, no engine write)"
  must chk precondition --state seeded --stack
  id=$(run_id nokeys bash scripts/qa run member)
  must chk field "$id" incident.classification functional_regression
  must chk snapshot "$id" ".rp/acceptance/$id/pre-approval"
  cat ".rp/runs/$id/display.diff"
  confirm 'Apply the displayed diff and verify?' APPLY || { qa reject "$id"; exit 1; }
  qa approve "$id"            # separate process from the run above
  chk snapshot "$id" ".rp/acceptance/$id/post-approval"
  must chk field "$id" recovery succeeded
  qa verify "$id"             # verification only
  must chk field "$id" summary.verification_attempts 2
  qa show "$id" --summary
  echo "Reset the seeded bug when YOU choose: bash scripts/wsl_acceptance.sh reset" ;;
agent-trace)
  say "Hosted detection-to-recovery trace on the seeded target (needs a key and a passing canary)"
  need_keys
  must chk precondition --state seeded --stack
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  "$PY" - <<'PYEOF' || exit 2
import sys
from releasepilot import evaluation
s = evaluation.canary_status()
if s["status"] != "passed":
    print(f"FAIL: hosted canary is {s['status']}", file=sys.stderr)
    print("  next: bash scripts/wsl_acceptance.sh canary   (one ordinary case; read its result first)", file=sys.stderr)
    sys.exit(2)
print("ok canary passed for this build")
PYEOF
  id=$(run_id bash scripts/qa run member --mode agent)
  dest="docs/measured/${stamp}-agent-pricing-trace"
  must chk snapshot "$id" "$dest"                        # the original report and diff, BEFORE any decision
  must chk field "$id" qa.observed.displayed 100; must chk field "$id" qa.observed.api.amount 90
  must chk field "$id" incident.classification functional_regression
  cat ".rp/runs/$id/display.diff"
  confirm 'Reviewed. Apply the known correction and verify?' APPLY || { qa reject "$id"; exit 1; }
  qa approve "$id"
  # Save the UPDATED report before any acceptance check, so an inconclusive verification cannot lose it.
  chk snapshot "$id" "$dest"
  qa show "$id" --summary | tee "$dest/summary.json"
  "$PY" scripts/inspect_run.py "hosted=$id" > "$dest/inspect.json"
  echo "Preserved under one incident (run $id): $dest"
  # The action outcome and the verification are separate facts and are checked separately.
  must chk field "$id" remediation.outcome succeeded
  must chk field "$id" action_record.dispatches 1
  chk field "$id" verification.classification pass; rc=$?
  if [[ $rc -eq 3 ]]; then
    echo "The remediation succeeded and is recorded; the hosted verification was inconclusive. Saved reason:" >&2
    "$PY" -c 'import json,sys; v=json.load(open(sys.argv[1]))["verification"]; print("  ",v["classification"],v.get("reason_code"),v.get("reason"))' ".rp/runs/$id/report.json" >&2
    echo "Append ONE deterministic attempt to this same run:  bash scripts/wsl_acceptance.sh verify-append $id" >&2
    exit 3
  fi
  [[ $rc -eq 0 ]] || exit $rc
  must chk field "$id" recovery succeeded
  echo "Restore the seeded target separately when you choose: bash scripts/wsl_acceptance.sh reset" ;;
verify-append)
  id="${2:?usage: verify-append RUN_ID}"
  say "Appending one deterministic verification attempt to $id (no approval, no engine call)"
  # 1. Eligibility FIRST, through the product's own check (the same code `qa verify` enforces).
  #    A missing, malformed, unrelated, pending, rejected or unapproved run stops here with exit 2:
  #    nothing is verified, snapshotted or sent to the broker. (1.2 indexed the report directly,
  #    raised KeyError, carried on and snapshotted a failed attempt.)
  before_file=".rp/acceptance/$id/before-verify.json"
  must chk verify-eligible "$id" --save "$before_file"
  must chk precondition --state corrected --stack
  # 2. Verify. A refusal or failure here also stops: no snapshot of a failed attempt, no later checks.
  qa verify "$id" --verifier baseline; rc=$?
  [[ $rc -eq 0 ]] || { echo "STOPPED: verification did not complete (exit $rc); nothing was snapshotted" >&2; exit "$rc"; }
  # 3. Evidence is kept even when the new attempt is inconclusive (exit 3 below).
  must chk snapshot "$id" ".rp/acceptance/$id/after-verify"
  must chk verify-compare "$id" "$before_file"          # +1 attempt; approval, decision time and dispatches unchanged
  chk field "$id" verification.classification pass; rc=$?
  if [[ $rc -eq 3 ]]; then
    echo "The new attempt is inconclusive; it and the original action record are preserved. Append another once the target is healthy." >&2
    exit 3
  fi
  [[ $rc -eq 0 ]] || exit $rc
  must chk field "$id" recovery succeeded ;;
recovery)
  say "Service recovery: rejected, then approved (disposable backend container)"
  must chk precondition --state "${2:-seeded}" --stack --broker
  bash scripts/engine stop-demo-backend || { echo "FAIL: could not stop the demo backend" >&2; exit 2; }
  r=$(run_id nokeys bash scripts/qa run standard); must chk field "$r" incident.classification service_unavailable
  qa reject "$r"; must chk field "$r" recovery rejected
  c=$(run_id nokeys bash scripts/qa run standard); must chk field "$c" incident.classification service_unavailable
  confirm 'Start the identified stopped backend and verify?' START || { qa reject "$c"; exit 1; }
  qa approve "$c"; qa approve "$c"      # the second approval must not repeat the start
  must chk field "$c" recovery succeeded; must chk field "$c" remediation.readiness ready
  must chk field "$c" action_record.dispatches 1 ;;
canary)
  say "Hosted canary: ONE ordinary case, before any full matrix spends quota"
  need_keys
  must chk precondition --state "${2:-seeded}" --stack
  qa eval --suite canary || { echo "Canary failed: do NOT run the matrix. Inspect with scripts/inspect_run.py <run>." >&2; exit 1; } ;;
experiment)
  say "Paired baseline-versus-agent evaluation, external publication disabled"
  must chk precondition --state "${STATE:-seeded}" --stack
  qa eval --suite experiment --mode "${MODE:-both}" --repeats "${REPEATS:-2}" --plan
  confirm 'Run it? This uses hosted quota up to the maximum shown.' RUN || exit 1
  need_keys
  qa eval --suite experiment --mode "${MODE:-both}" --repeats "${REPEATS:-2}" --state "${STATE:-seeded}" ;;
measure)
  say "One-run memory measurement (sampled, not a true peak). Series are kept separate; never add them."
  need_keys
  mkdir -p .rp/measurements
  "$PY" scripts/measure.py --interval 2 --windows --out ".rp/measurements/run-$(date -u +%Y%m%dT%H%M%SZ).json" -- bash scripts/qa run standard --mode agent ;;
backup)
  shift; exec bash scripts/backup.sh "$@" ;;
migration)
  shift; exec "$PY" scripts/migration_check.py "$@" ;;
reset)
  say "Restoring the seeded pricing bug (display source only)"
  qa reset-display ;;
*) sed -n '2,24p' "$0"; exit 2 ;;
esac
