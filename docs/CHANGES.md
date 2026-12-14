# Changes in 1.2

Grouped by the brief's priorities. Each item names the failure, the smallest boundary changed, and the test. Read [HOSTED_BOUNDARY.md](HOSTED_BOUNDARY.md) for the diagnosis; causes are labelled finding or hypothesis there.

## P0 · The hosted action boundary

*Failure:* the 7 December hosted runs ended `invalid_action/unexpected_intent` (X6, first action, 0 dispatches) and `wrong_business_action/declared_intent_mismatch` (pricing verification, 0 dispatches). *Reproduced offline* on the 1.1 code with Gemini-shaped answers (`scripts/repro_hosted_boundary.py`). Not established: what the hosted model actually sent.
*Change:* new `contract.py` (`rp.action.v2`: three required string fields, candidate ids scoped to one snapshot, trusted candidate generation, resolution into the executor's `Action`); `model.py` classifies every provider failure into one code, records safe diagnostics, allows one bounded correction inside the same budget; `prompt.py` rewritten and still frozen; `browser.py` builds candidates per snapshot, records `planner_trace`, declared versus observed `effect`, and abstention reasons; `reasons.py` gains `provider_missing_output`, `provider_schema_invalid`, `unknown_candidate`, `stale_candidate`, `incompatible_fields`, `declared_intent_mismatch`. `replay.py`'s scripted planner now answers through the same wire model.
*Behavior change:* a refused declaration is `declared_intent_mismatch` (category `control`), no longer `wrong_business_action`; fields that do not apply to an action are ignored and recorded instead of ending the run; the model can no longer choose a customer.
*Tests:* `tests/test_action_contract.py` (real Gemini and Groq adapters, sanitized shapes).

## P0 · Verification and host acceptance

* `report.pre-approval.json` is written once, when the proposal is made, next to `display.diff`; `report.json` keeps moving.
* Each verification attempt records `mode`, `original_mode`, `verifier`, `contract_version` and per-attempt `diagnostics`; the earlier inconclusive attempt and the original remediation outcome are kept.
* `verify RUN --verifier baseline` is a narrow opt-in override that appends one deterministic attempt to the same run. Default is unchanged (the run's own mode). It never reaches the engine; the ledger `dispatches` stays 1 (tested).
* `scripts/acceptance_lib.py` replaces the inline shell `field()`: each failure names the evidence and the next command; distinct exit codes (1 assertion, 2 environment, 3 inconclusive verification). `wsl_acceptance.sh` snapshots the report *before* asserting, one stage per invocation, with `preflight`, `help-projection`, `verify-append`, `canary`, `backup`, `migration`. New checks: preview wrote nothing (no POST, key lookup 404), a final submission correlates to a real quote, the real help paragraph reaches the parser, unsupported key-lookup route, unreachable stack, unavailable broker, wrong seeded/corrected state.
* `scripts/backup.sh` + `backup_verify.py`: inspect/acquire and pin the helper image *before* stopping the stack, copy read-only, verify the file (header, integrity_check, columns, rows, SHA-256), run `migration_check.py` on a disposable copy. Never deletes the volume.
* `compose_acceptance.sh` and `DEMO.md`: reset between seeded-defect demos; no chained pipeline of stages.
*Tests:* `tests/test_release_12.py`.

## P1 · A release gate that proves where interpretation helps

* Deterministic baseline stays the default. `--mode assisted` (opt-in) engages the planner only for an ambiguity detected before any write, on the same journey and request key.
* Evaluation: `rp.input.v1` common input contract, `--help-notes with|without` ablation for both evaluators, groups (known compatibility variant / developer-authored / operator-held-out), X9 (missing evidence, offline only), abstention credit only for a genuine reason with zero dispatches, wrong-action / refused-before-dispatch / appropriate-abstention / completions-by-path / coverage / median latency, per-case release identity, fingerprint extended to frontend, browser loop, adapter, evaluator, contract, provider versions and manifest.
* `eval --suite canary`: one ordinary hosted case. A live experiment that uses a model refuses to run without a passing canary for the current fingerprint (`--skip-canary` is recorded).
* No accuracy claim is made from test counts or scripted outcomes.

## Test changes you should know about

Existing tests that encoded 1.1 behavior were updated deliberately: the mock provider returns a `Pick`; a declared-intent mismatch is `declared_intent_mismatch`; the experiment has nine cases offline (X9 is offline-only); `provider_missing_output` replaces `invalid_action` for an empty provider answer. Everything else passes unmodified.

## Upgrade

See [UPGRADE.md](UPGRADE.md#1-1--1-2). Report files stay readable; new fields are additive; the database is untouched; rollback is the 1.1 checkout.

# Changes in 1.1

Grouped by the brief's priorities. Each item names the failure mode, the smallest boundary changed, and the test.

## P0-A · Preserve uncertainty after remediation

*Failure:* `workflow.verify()` collapsed "verifier timed out" into `recovery = failed`.
*Change:* `outcomes.py` holds the typed vocabulary and one `derive()`. `workflow.execute` records `remediation.outcome` and `readiness`; `verify` never raises and appends to `verifications`; a new `verify` CLI command (`workflow.reverify`) reruns verification only. Ledger gained a `dispatches` counter. Reports gained `report_schema`, `summary` and `timings`. Historical reports are read, not rewritten (`outcomes.summary` flags legacy semantics).
*Tests:* `tests/test_outcomes.py` (fresh subprocesses, and live-origin wiring through the real `devops.start` and ledger).

## P0-B · Ambiguous browser submission

*Failure:* a click could report an error after the page had submitted; a refresh could let a second click create a second quote.
*Change:* `target-app/backend/app.py` (idempotency key, additive `quote_requests` table, `GET /api/requests/{key}`, read-only `GET /api/estimate`); `target-app/frontend/app.js` and `variants.js`; `browser.py` distinguishes pre-dispatch failures from post-dispatch uncertainty, reconciles read-only, and caps button activations; `core.assess` adds replay-aware evidence, preview/final semantics and freshness.
*Tests:* `tests/test_idempotency.py` (real FastAPI + SQLite, 12 threads, migration of a 1.0-shaped database twice, rollback safety), `tests/test_submission.py` (all eight required scenarios, both modes), `tests/test_frontend.py` (real `app.js` against a real uvicorn server).

## P1-A · Agent navigation and a fair comparison

*Change:* `accessibility.py` no longer holds an answer vocabulary (scope is the `main` landmark, bounded names, notes); `baseline.py` is a documented fair rule set; `prompt.py` is a separate frozen prompt; typed `intent` and `why` on actions; handoff on a conclusive receipt; `eval/experiment.json`, `freeze.py`, `--plan`, `--repeats`, `--manifest`, paired reporting.
*Tests:* `tests/test_experiment.py`.

## P1-B · Model accounting, termination, metrics

*Failure:* the failure counter matched a short list of strings; the archived `model_call_limit` miss counted as zero failures.
*Change:* `reasons.py` typed codes with categories, emitted where events occur; `model.py` records decisions, per-provider attempts, fallbacks, input/output/total tokens with unknown preserved, and leaves request counts unknown; every run has one `terminal` reason.
*Finding:* the review suggested the Gemini adapter could retry inside one recorded attempt. In the pinned versions `max_retries=1` is exactly one request (`stop_after_attempt(1)`) and Groq is `0`, so no hidden retry existed. The change is to document it, name the constants and assert them in a test. The fixed-sampling warning is avoided by not passing a `temperature` the adapter would discard.
*Tests:* `tests/test_accounting.py`.

## P1-C · Operator and evidence handoff

`docs/TRUST_BOUNDARY.md`, `docs/UPGRADE.md`, `scripts/wsl_acceptance.sh`, `scripts/measure.py`, `scripts/migration_check.py`, an extended `native_probe.py`. Historical evidence in `docs/wsl-evidence/` is byte-identical to the received archive (test-enforced).

## Behavior changes you will notice

- An agent run no longer buys a final "finished" call after a conclusive receipt. Four existing tests encoded the old behavior and were updated deliberately; the archived budget-exhaustion scenario is kept as its own test. No latency percentage is claimed.
- The page URL now carries `?rid=KEY`. The 1.0 backend image has no key lookup, so run `bash scripts/engine up` to rebuild.
- Test runtime grew (about 40 s here versus 7 s) because of real fresh-process and real-server tests.
- Contract version is `quotes.v2`; the `standard` and `member` journeys keep their goals and amounts.
