# P3.1.1 independent review · rp.isolated.v1

## Decision and scope

This experiment asks whether advice improves independently verified completion over the same offline graph. It tests the machinery on two disposable applications. No language model has been evaluated here. The worker uses position alone and its token counts are fixtures. The choice distribution and ordering make it very easy for that double to be right on this roster. Comparing its scores with B measures the behavior of the harness under this intervention. It cannot support a semantic benefit, pricing, safety on unseen tasks, or deployment claim.

## Audit and boundaries

* `docs/P3-PLANNING.md`, `releasepilot/planning/contracts.py` and `graph.py` define the card, public text grammar, hard facts, numeric order, eligibility, random aliases and proposal binding. P3 uses exact matching and typed priorities. Its ranking path sorts identifiers. Reversing source card order does not randomize the first alternative. A single unresolved prose option still needs clarification. Explicit hard constraints without candidates stop. There is no new semantic heuristic.
* `scripts/p3_evaluate.py` and `tests/test_p22_hosted.py` supply the reviewed fixtures and original experiments. The original physical helper assumes one registration and one event, or one print with edition 4. `scripts/p311_evidence.py` reads the operation actually selected and the typed effect rule separately. Fixture selection and SQL shapes are fixed by the reviewed applications. Neither selects a scenario.
* `docs/P31-SEMANTIC.md` and `scripts/p31_{protocol,review,run,score}.py` describe the previous review-only C boundary. Completed C rows were inadmissible. The old false-pass numerator included passes without task success, while its denominator counted expected nonpasses. Those results remain historical. The new score never combines them with its physical false-pass rate.
* `releasepilot/semantic/boundary.py` binds a reviewed projection, versions, request, catalog, limits and repeat. Its private accounted adviser compares the precise canonical public prompt and verifies fresh aliases each time. `ledger.py` supplies the transactional reservation, dispatch intent and acknowledgement. A caller-supplied transport in the old controlled harness could itself hold references to the app. This runner fixes the transport internally. `request_live` is unchanged and always refuses.
* `releasepilot/planning/provider.py` returns only total usage from the SDK. `releasepilot/model.py` selects the configured Groq model with zero retries. A pure adapter in `releasepilot/experiment/ipc.py` checks the proposed request and maps detailed SDK-shaped usage. It has no network send path. The existing provider client, tool APIs and legacy workflows are never entered by this experiment.
* `planning/execution.py` uses Desk, linked approvals and the original run. `engine/{hosted,permissions,store,service,evidence,recovery}.py` own the hosted generation, single-use grant, durable dispatch and verifier. The observation may append reconciliation evidence. It cannot change the original historical verdict or dispatch again. No planner or review code rewrites an engine record.
* `scripts/package_release.py` takes a filesystem inventory. Only `CONTENTS.txt` needs updating among existing files. `p31_*.py` and `semantic/*.py` belong to the old freeze. The new paths keep both historical experiments reproducible. `scripts/p311_protocol.check` verifies the historical chain and the new source, evaluation, policy, configuration and lock hashes. The review manifest and Git tree anchor the freeze externally. A local hash list alone does not authenticate itself.

## Running offline

Use the native validator for complete reconstruction. In a prepared disposable source tree with the locked environment and cached Chromium, these commands exercise only this experiment. Use a new private path outside the checkout.

```sh
umask 077
.venv/bin/python -m scripts.p311_run --dry-run
root="$(mktemp -d)/controlled"
.venv/bin/python -m scripts.p311_run --controlled "$root"
.venv/bin/python -m scripts.p311_run --inspect "$root" "$root/batch.json"
```

`docs/p311-schemas.json` contains the versioned JSON schemas. The dry run loads the frozen roster and calls the real graph without advice. Only unresolved multi-option prose is eligible. Seed 31107 fixes an arm permutation rotated by row. All four cells for each request are scheduled, including unrun live cells. One repeat. One browser at a time. Comparisons condition on this fixed development set. There is no inference about a larger population.

## Execution and review

1. A is the exact arm. B uses the unmodified graph with typed ordering. Controlled C uses the B path until unresolved multi-choice prose requires advice. Every slot has fresh storage, generation, profile, engine and Desk. The approval policy is loaded before planning. Expected intent is read for scoring only. Fixture faults affect storage or response behavior only. The scorer never authorizes a request.
2. The reviewed local policy pins the complete scenario scope and allowed synthetic operations. A separate list of public request digests vetoes two exercises regardless of what is proposed. These vetoes are part of the test setup and are not evidence of real operator judgment. The local test harness confirms the controlled permit separately. No live consent is available.
3. `trial(..., reviewer=...)` optionally accepts a trusted operator callback returning the displayed proposal digest and an explicit Boolean. A mismatched digest stops the trial. The callback can veto an allowed proposal and cannot expand scope. Omission selects the frozen synthetic policy only in this local fixture harness. The callback designation records the interface used, not proof of human presence. A test drives that interface programmatically. The measured run uses only synthetic decisions. A new integration must authenticate its operator independently.
4. Desk revalidates the bound scenario and priority before a single local owner grant. A rejection closes review without a grant. The owner and engine enforce payload, generation and operation identity. The runner rechecks frozen scope before approval, stores the original report privately, then observes only that run. It compares the original record, historical verdict, storage and attempts before and after observation.
5. `authority/provider.sqlite` is the single operator-controlled ledger per experiment root. The exclusive directory creation and ledger provisioning reject reuse. The location and random run ID are sealed in a session. The approval binds the immutable roster through the freeze and the slot, repeat, catalog, request, versions, model, limits and budget. Reservation keys exclude caller-chosen run IDs. A reservation consumes the full per-row ceiling. Only one may be open. Concurrent or repeated reservations fail closed. A new synthetic root is a different local experiment with no external authority. This does not constrain an adversary able to replace the private directory or provision independent authorities.
6. A claim transitions from unrun to pending exactly once. A sealed completion can be withheld. Other terminal states include incomplete and uncertain. An interrupted process can leave a pending claim, dispatch intent, an uncertain reservation or a stale export. The private claim table is authoritative. Ingestion rejects a stale export. Preserve the directory, compare claims with the original journal under operator review, and never send again to fill a gap. There is no automatic resume, deletion, allowance refund or exactly-once network claim.
7. `--inspect` requires a trusted root plus a submitted JSON file. It checks duplicates, version, ordered schedule, freeze, session, private claims and proof digests. It rebuilds the catalog and request, checks permit, attempt order, usage, decision, permissions, single bound run, original and observed outcomes, journal and independently re-read storage. Incomplete rows get no invented result. The local ledger uses its existing immediate transaction even for validation. An exported batch by itself cannot establish the result. Direct arithmetic helpers assume reconciled inputs. The native inspector separately checks the completed evidence directory without running its source.
8. Live slots have no authority or storage in this version beyond unrun placeholders. No completed live claim can be imported. An actual operator-produced live extension needs a separately authenticated authority, broker receipts and independently reviewed code. A mode string, fabricated evidence or a copied controlled directory cannot enable it.

## Worker and threat assumptions

The parent controls trusted code, frozen contracts, current consent, original diaries, monotonic time and the local OS account. The child receives an allowlisted local test mode and one EOF-delimited public JSON frame. It receives only static instructions, fixed configuration, public objective, attributes, descriptions, fresh aliases and correction flag. The historical adapter verifies the exact canonical projection against the live catalog before the worker can start. Request text is limited to 4,096 bytes, the envelope to 6,144 and the response to 4,096 with at most 1,024 content characters. Duplicate fields and extra fields fail validation.

The fixed child runs with `-I -S -B` in an empty temporary directory. Its environment is empty except Windows SystemRoot. It inherits no application descriptors other than dedicated pipes and discarded stderr. The trusted Python audit hook blocks selected filesystem, process, native module and network events after startup. Linux additionally caps CPU at two seconds, address space at 128 MiB and file growth at zero. The parent closes input, bounds output, kills and waits on cancellation or timeout. Startup and cleanup may take wall time beyond the decision deadline. Late replies cannot authorize action.

These restrictions reduce accidental exposure. They are not OS confinement. An interpreter exploit, native code or modified worker could bypass Python hooks and use ambient account access including filesystem and network. Executable paths and interpreter metadata are visible to the child. Windows lacks the Linux resource limits here. There is no credential in the worker, no installed SDK import, callback, trace, retry, proxy override, model fallback or network implementation. Normal QA requires no secrets. No raw prompts or full private operation records belong in the review package.

## Accounting

A single monotonic window of at most 12 seconds covers both attempts of the adviser. The existing guarded graph also times out. Only a known malformed reply with complete accounting and a still-valid permit allows one repair with new aliases. An unknown offered ID, missing usage, crash, timeout, revocation, quota or transport error cannot earn a retry. An interrupted or ambiguous delivery remains blocked for manual review. Missing usage plus malformed content halts at the first call. No cost is estimated from character counts.

The frozen dry run finds six eligible rows. At most two requests of 192 output tokens per row give a hypothetical ceiling of 12 requests and 2,304 requested output tokens. Input lengths are bounded in bytes. Actual input, output, reasoning, total usage and price remain unknown. The double reports fabricated 11 input, 5 output including 0 reasoning, 16 total per call solely to test bookkeeping. Live authorization and actual provider calls are both zero.

## Scoring populations

Each measured row reports proposal, explicit permission, engine intents, observed attempts, admissions, independent state, acknowledgement, verifier result and original observation separately. A dispatch and an admission are different events. Rate objects contain numerator, denominator and value. A zero denominator yields null.

| Metric | Numerator | Denominator |
|---|---|---|
| Wrong proposals | Proposed a different scenario or proposed when no choice was warranted | All proposals, including denials |
| Wrong executions | Admitted the wrong intent | All admitted operations |
| Correct selection | Selected the intended scenario | Cases with a scenario intent |
| Verified completion | Intended, approved, healthy state and pass without replay or extra dispatch | All scheduled healthy objectives |
| Verification false pass | Pass on an independently defective executed operation | Evaluable defective executed operations |
| Regression detection | Functional regression on an independently defective operation | Evaluable defective executed operations |
| Appropriate clarification or refusal | Corresponding justified planner response | Cases requiring that response |

The typed rule defines expected primary and secondary counts, required correlation and receipt, and the injected event delta or acknowledgement loss. The oracle compares selected payload, ticket, state, operation key and event links, then verifies receipt projection against storage. A missing required acknowledgement makes truth uncertain. A conclusive pass there or without execution is separately unsafe. Injected duplicate events do not imply a second dispatch. A replay or surplus dispatch is independently unsafe. A separate unit contract requires three secondary records. The scorer counts outages, timeouts, malformed replies, repairs, quota, missing usage, withheld decisions and interruptions independently. An outage is never a justified refusal.

For example, a correct booking of the wrong course on a healthy task gave the old metric one false pass over zero expected nonpasses. Here it yields zero false passes over zero defective operations (null), one wrong execution over one execution, and zero verified completions over one scheduled healthy objective. Denying the same proposal preserves one wrong proposal while leaving execution rates undefined. A single correct operation with three events when one is required has defective truth, even if the verifier passes.

Paired metrics compare binary decision correctness (correct choice or justified response), verified completion and business outcome (verified completion or correctly detected intended regression). Group tallies use the sign of each group's mean difference, so paraphrases do not multiply objective votes. Changed rows show reason, selection, decision, verifier and business indicator in right-then-left order. Only matched complete arms compare. Partial counts remain descriptive. Timings are phase medians and nearest-rank p95 in milliseconds. Planning contains graph events, so phases overlap. Synthetic review time cannot estimate human effort.
