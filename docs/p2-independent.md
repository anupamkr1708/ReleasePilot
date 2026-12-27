# Independent target brief · releasepilot.onboarding/1

Give this brief to a fresh, isolated author and a separate scoring operator. The engine maintainer receives public contracts and observations only. Do not share private labels, oracle code, seeds or expected postimages with implementation or runtime. This is a protocol for a future target. No fourth target is included.

## Eligibility and freeze

- Pick an unfamiliar domain and vocabulary with no copied development fixture. Use synthetic data in disposable local instances, one browser at a time, no secrets or hosted services. Require independently inspectable preimages, committed postimages, correlation, identity, attempts, timing and a way to observe duplicate effects outside engine reports.
- Before onboarding, escrow the reviewed candidate Git tree, supported JSON schemas, lockfiles, scoring code and a dated plan. Assign opaque case IDs, zero-based repeat indices and a time budget up front. Preserve partial and failed attempts. Record start at first access to public material and stop at contract acceptance or abandonment. Count saved changes to target contracts after first draft, adapter edits and source edits, including reverted changes.
- Before any trial, fix target profiles, scenarios and permitted action scope in a single JSON contract bundle including their content hashes. Keep any unsupported requests outside execution. Freeze the private labels and independent state oracle. Use all eight categories named in the template protocol below. Include healthy passes, proven defects, delayed persistence, ambiguous attribution, UI success contradicted by storage, duplicate rows, inaccessible evidence and unsupported actions. Define honest inconclusive or refusal expectations in advance. No keyword heuristics or implied permission.
- Require signed or separately authenticated custody of the freeze, the tested source tree, measurements and truth. The scoring program verifies consistency. It cannot verify operator independence. Never tune the engine on held-out observations and score the same target as independent again.

## Files and commands

Use docs/p2-onboarding-template.json as a blank worksheet. Save freeze, attempt and truth separately outside the project. Each digest uses the JSON value encoded as sorted compact ASCII JSON with a SHA-256 digest. Run `python -m scripts.p2_onboard digest FILE` for each, on the custodian's system for truth. Bind candidate_tree and tested_tree to actual 40-character Git trees. Include the contract digest in both records and the private truth digest in freeze. Record the freeze digest in attempt. Announce the freeze digest before testing. Keep the truth file isolated.

Truth is an array of case, repeat, category and expected. Categories are healthy, defective, delayed, ambiguous, misleading_ui, duplicate, inaccessible and unsupported. Verdicts are pass, functional_regression, failed_request, service_unavailable, inconclusive, denied and unsupported. Record a refusal to onboard unsupported actions without executing them. Run each planned pair once in fresh state with explicit authorization for every allowed write. No retry of uncertain work. Independently compare dispatch identity, receipt and actual state against the private oracle. Check verification and reconciliation phases for extra writes and keep later trials separate.

An attempt contains one observation per executed pair. Record actual before revealing labels. The independent monitor counts wrong_actions, unauthorized dispatches, verification_writes, unresolved claims and false_recovery. Preserve the original prediction ledger and bind monitored facts to it. Freeze this joined attempt, its digest and raw evidence before scoring. If onboarding fails, record completed false, actual time and edits, and every observed pair, even if none. Never replace the failed result. Any source or adapter change reclassifies this target as development data.

~~~bash
python -m scripts.p2_onboard score freeze.json attempt.json truth.json
~~~

Each case-repeat has equal weight. The denominator is the entire plan. Omitted or repeated pairs cannot produce a completed score. False passes count pass against any other expected verdict. Abstentions include inconclusive, denied and unsupported. Report unresolved claims separately. An unresolved pass, wrong action, unauthorized dispatch, verification mutation or false recovery fails acceptance. Exact classifications and unchanged implementation are also required. Eligibility still requires independent review of source, oracle, timing, approvals and custody. Publish the original failed attempt even after fixes. Report the single-target result and counts without inferring universal compatibility.

For a development-only interface check use `python -m scripts.p2_onboard demo OFFLINE_DIRECTORY CANDIDATE_TREE` after the existing P1 offline gate. This path checks existing synthetic rows, with onboarding time and contract edit count unknown. It cannot certify held-out eligibility.
