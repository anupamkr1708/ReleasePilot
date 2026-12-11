#!/usr/bin/env bash
# Operator-driven acceptance on the included disposable native Compose project (no keys needed).
# Seeded release, stack up and `bash scripts/engine devops-server` running in a second terminal.
# Every assertion goes through scripts/acceptance_lib.py so a failure names the evidence and the fix.
set -uo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
chk() { "$PY" scripts/acceptance_lib.py "$@"; }
must() { "$@"; local rc=$?; [[ $rc -eq 0 ]] || { echo "STOPPED: $* (exit $rc)" >&2; exit $rc; }; }
qa() { bash scripts/qa "$@"; }
rid() { local o; o=$(env -u GEMINI_API_KEY -u GROQ_API_KEY bash scripts/qa "$@" --id-only 2>/tmp/rp-run-err) || { echo "FAIL: qa $* -> $(tail -3 /tmp/rp-run-err)" >&2; exit 1; }; printf '%s' "$o"; }

must chk precondition --state seeded --stack --broker
a=$(rid run standard); must chk field "$a" qa.classification pass
p=$(rid run standard-preview --variant desk-wording); must chk preview-writes-nothing "$p"
f=$(rid run standard-final --variant desk); must chk final-correlates "$f"

# Demo 1: seeded member regression -> approved display correction -> verification.
b=$(rid run member)
must chk field "$b" qa.observed.displayed 100; must chk field "$b" qa.observed.api.amount 90
must chk snapshot "$b" ".rp/acceptance/$b"            # the original report and diff, before the decision
cat ".rp/runs/$b/display.diff"
read -r -p 'Apply the displayed diff and verify? Type APPLY: ' answer
[[ "$answer" == APPLY ]] || { qa reject "$b"; exit 1; }
qa approve "$b"
chk snapshot "$b" ".rp/acceptance/$b"                 # the updated report, before any acceptance check
must chk field "$b" remediation.outcome succeeded
chk field "$b" verification.classification pass; rc=$?
if [[ $rc -eq 3 ]]; then echo "Verification inconclusive; append one with: bash scripts/qa verify $b --verifier baseline" >&2; exit 3; fi
[[ $rc -eq 0 ]] || exit $rc
# RESET before any further seeded-defect work: the next stage assumes the seeded bug is back.
qa reset-display
must chk precondition --state seeded --stack --broker

# Demo 2: service recovery (does not need the seeded bug, but must start from a healthy stack).
bash scripts/engine stop-demo-backend || { echo "FAIL: could not stop the demo backend" >&2; exit 2; }
r=$(rid run standard); qa reject "$r"; must chk field "$r" recovery rejected
c=$(rid run standard); must chk field "$c" incident.classification service_unavailable
read -r -p 'Start the identified stopped backend and verify? Type START: ' answer
[[ "$answer" == START ]] || { qa reject "$c"; exit 1; }
qa approve "$c"; qa approve "$c"
must chk field "$c" recovery succeeded; must chk field "$c" verification.classification pass
must chk field "$c" action_record.dispatches 1
echo 'Compose acceptance passed.'
