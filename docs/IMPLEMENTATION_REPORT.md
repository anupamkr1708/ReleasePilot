# Implementation report: configuration-driven engine

This is an addition beside the quote-desk workflow, not a rewrite of it. It is not a claim of
production readiness.

## Deficiencies found

See [`ENGINEERING_AUDIT.md`](ENGINEERING_AUDIT.md): application knowledge throughout the core,
one hardcoded repair, a redirect gap in browser origin control, keyword inference in the
baseline, a vulnerable locking dependency and no static or dependency checks.

## Changes

**Added:** `releasepilot/engine/` (15 modules), `releasepilot/files.py`, `targets/` (inventory
and billing applications, three profiles, six scenarios, fixture harness),
`scripts/evaluate_targets.py`, five `tests/test_engine_*.py` files with `fake_browser.py` and
`engine_support.py`, `docs/target-schemas.json`, `docs/evaluation/engine-fault-matrix.*` and
four documents (audit, architecture, onboarding, this report).

**Modified:** `cli.py` (registers `target`), `core.py` (file helpers moved out),
`outcomes.py` (type annotations), `package_release.py` (excludes coverage files),
`tests/conftest.py`, `test_release_13_package.py`, `ci.yml`, `pyproject.toml`, `uv.lock`,
`CONTENTS.txt`, `README.md`, `CHANGELOG.md`.

No file hashed by the evaluation freeze was changed; `freeze.check()` reports `frozen`.

## Decisions

| Decision | Reason | Cost |
|---|---|---|
| New engine beside the old path | Keeps frozen evaluation evidence valid | Two paths to maintain |
| SQLite state machine, not LangGraph | One source of truth, simple crash handling | Departs from the single-supervisor design |
| No model in the engine | Explicit contracts decide; less authority | Ambiguity always abstains |
| JSON contracts | No new parser; duplicate keys rejected | Less comfortable than YAML |
| One remediation type | Preconditions and outcome can be verified exactly | No restart or rollback |

## Test results

Run on Linux x86_64, Python 3.11.15, Node 22.24.0, as root, with Chromium started through a
`--no-sandbox` wrapper (`RP_CHROMIUM`). Docker was not available.

| Run | Result |
|---|---|
| Baseline, before changes | 399 passed, 1 skipped |
| Original tests, after changes | 399 passed, 1 skipped |
| Engine tests, including real browser | 145 passed |
| Format, lint, `mypy --strict` on new package | clean |
| `pip-audit` | clean apart from four ignored `orjson` advisories |
| `npm audit` | 0 vulnerabilities |
| Live quote desk, `releasepilot run`, before and after | standard: pass; member: functional regression |

Safety tests were checked by breaking the protection and confirming a failure: egress pinning,
precondition recheck, contract recheck, claim compare-and-set, redirect refusal and
indeterminate handling.

## Coverage

Whole `releasepilot` package: **88.8% line, 80.5% branch** (87% combined).

| Module | Branches covered |
|---|---|
| `engine/service.py` (approval, execution, verification eligibility) | 36/36 |
| `engine/store.py` (state transitions) | 29/30 |
| `engine/remediation.py` | 18/20 |
| `ledger.py` | 23/28 |
| `eligibility.py` | 46/48 |
| `workflow.py` | 52/86 |
| `devops.py` | 15/34 |

The 90% branch target is met for the engine's authorization paths and **not met** for the legacy
`ledger.py`, `workflow.py` and `devops.py`.

## Before and after

The legacy offline evaluation gives the same results apart from timing: baseline 23/23,
scripted agent 26/26. The agent figures use a scripted provider and say nothing about a model.
Before this change the other two applications could not be verified at all, so there is no
earlier figure for them.

The engine's [fault matrix](evaluation/engine-fault-matrix.md): 26 cases, 3 repeats, 78/78
exact verdicts, 36/36 precision and recall, 0/54 false passes, 18/18 correct abstentions,
9/9 verified recoveries. Journey p50 5.6 s, p95 10.8 s.

**Read these with care.** The same author wrote the engine, the applications and the cases, with
all of them visible. Nothing is held out. Repeats of deterministic cases are not independent.
They show the behaviour is stable, not how often the engine would be right elsewhere.

## Security improvements

Pinned destinations with metadata, link-local and private-range refusal; no followed redirects;
digest-bound, expiring, single-claim approvals; revalidation before writing; symlink and
hard-link refusal; secrets referenced by environment name; asserted-value projection for REST
and SQLite evidence; upgraded locking dependency; dependency audits in CI.

## Acceptance criteria

| Criterion | Status |
|---|---|
| Quote desk still works | Met offline and in a live browser; Docker recovery **not re-verified** |
| Existing approval and recovery invariants | Met: existing tests pass |
| Onboarding by configuration; two more apps on one workflow | Met within the limits in the onboarding guide |
| Application logic outside central packages | Met for the engine; **legacy path unchanged** |
| Typed, independent assertions | Met |
| No unrestricted model actions; page content adds no authority | Met (the engine has no model) |
| Stale or changed approvals cannot execute | Met for profile, contract, file, artifact and expiry; the deployed revision is not observed |
| Duplicate writes prevented | Met per run and operation; verification performs the journey again |
| Honest uncertain outcomes; independent verification | Met |
| No keyword-based verdicts | Met for the engine; the frozen baseline still classifies controls by keyword |
| Offline evaluation without paid keys; success, failure, ambiguity and security cases | Met |
| CI passes | **Not verified**: the workflow has never run on GitHub |
| Documentation matches the implementation | Intended; the onboarding guide's Docker-group route is untested |

## Not implemented

- Model planner for ambiguous controls in the engine.
- Test-id and CSS locators; browser login flows; declared application routes.
- Service start, restart, rollback or patch operations in the engine.
- Migration of the quote desk's workflow, or of its `price.js` patcher, onto adapters.
- OpenTelemetry and structured logging. Reports carry a step timeline.
- Database migrations: the engine database is version 1 and newer versions are refused.
- Operator authentication; a secret provider beyond environment variables.
- History secret scanning. The existing pattern scan covers only shippable files.
- Fixes for the legacy findings 1, 2, 5 and 6 in the audit.
- Metrics that need a model or finer sampling: provider failures, stale candidates, cost,
  and total browser memory (only the largest child process was recorded).

## Recommended next steps

1. Run the CI workflow on a branch and fix what differs on GitHub's runner.
2. Verify the live Docker recovery flow as an ordinary user.
3. Add the resolver rules to the quote-desk runner and re-freeze the evaluation.
4. Have someone else write an application and contract, without changing the engine.

## Reproduce

```bash
uv sync --locked
npm ci --ignore-scripts
npx playwright install chromium
RP_REQUIRE_BROWSER=1 uv run pytest -q --cov=releasepilot --cov-branch --cov-report=term
uv run ruff check . && uv run mypy
uv run python scripts/evaluate_targets.py run --out /tmp/rows.jsonl --repeats 3
uv run python scripts/evaluate_targets.py summarize /tmp/rows.jsonl --json /tmp/m.json --markdown /tmp/m.md
```
