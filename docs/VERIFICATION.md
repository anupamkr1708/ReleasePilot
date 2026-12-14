## Release 1.3 live acceptance — 14 December 2026

### Environment

- Ubuntu on WSL2, four logical processors.
- 4 GB WSL memory limit and 4 GB swap.
- Python 3.11, native Docker Engine and headless Chromium.
- Playwright MCP, LangGraph and the local DevOps MCP broker.

### Verification record

| Check | Observed result |
|---|---|
| Initial ordinary-user pytest execution | 392 passed, 3 skipped |
| Private historical evidence test | Passed separately |
| Remaining skipped tests | Two ownership simulations requiring root |
| Source package validation | Passed |
| Offline baseline matrix | 23/23 |
| Offline scripted agent matrix | 26/26 |
| Historical experiment comparison | 2/2 accepted, zero integrity errors |
| Docker backup | 100 existing quote records preserved |
| SQLite migration | Repeated successfully with legacy insert compatibility |
| Ineligible verification | Typed refusal with exit status 4 |
| Previously approved run | Recognized as eligible |
| Browser pricing regression | Displayed INR 100 against persisted INR 90 |
| Human-approved repair | Successful independent verification |
| Backend recovery | Rejected and approved paths verified |
| Duplicate restart protection | One recorded dispatch |
| Hosted canary | Passed |
| Hosted detection-to-recovery trace | Passed |

The build environment separately reported 395 passing tests.
The WSL execution results above distinguish ordinary-user
tests from privileged ownership simulations.

### Live experiment

One repetition of eight developer-authored scenarios produced
24 evaluated runs.

| Mode | Matched | Business | Provider attempts | Tokens | Elapsed |
|---|---:|---:|---:|---:|---:|
| Baseline | 7/8 | 6/7 | 0 | 0 | 37.395 s |
| Agent | 8/8 | 7/7 | 16 | 6,579 | 51.895 s |
| Assisted | 8/8 | 7/7 | 2 | 878 | 41.275 s |

X6 accounted for the baseline miss. X8 required abstention.
Both model-enabled modes matched all expected outcomes.

Provider attempts are distinct from underlying network request
counts. Token totals refer to reported usage.

### Resource measurements

A separate hosted journey completed successfully in 14.151
seconds with six memory samples.

| Series | Maximum sampled value |
|---|---:|
| WSL VM memory used | 1,229.8 MiB |
| Swap used | 5.5 MiB |
| Combined Docker containers | 43.8 MiB |
| Windows Vmmem | 1,073.5 MiB |
| Process-tree partial PSS lower bound | 590.3 MiB |

No complete process-tree sample was available. The measurement
series overlap and cannot be summed. Spikes between samples
may have been missed.

### Historical Release 1.2 benchmark

Two compatible reports contained 72 evaluated runs across eight
developer-authored scenarios, three modes and three repetitions.

| Mode | Matched | Business | Attempts | Tokens |
|---|---:|---:|---:|---:|
| Baseline | 21/24 | 18/21 | 0 | 0 |
| Agent | 24/24 | 21/21 | 48 | 19,737 |
| Assisted | 24/24 | 21/21 | 6 | 2,625 |

The 1.3 report comparison accepted both historical reports
without integrity errors.

Raw runtime records and private operational evidence are kept
outside the source distribution. The published figures are
operator-recorded results from the controlled WSL environment.

These measurements do not establish generalization to unseen
applications or production workloads.

---

## Historical verification records

The following material describes earlier release environments.

# Verification report

Four evidence sets from four dates and three versions. They are **kept separate on purpose**: each describes the
code and environment of its own date, and none of them is evidence about the others.

| Evidence set | Date | Version | Environment | Source |
|---|---|---|---|---|
| [Release 1.2 build environment](#release-12-what-was-executed-in-the-build-environment) | 10 Dec 2026 | 1.2.0 (this archive) | Ubuntu 24.04 container, CPython 3.11.15 (uv), locked install. No Docker, no Chromium, no provider keys, no WSL | commands below |
| [Release 1.1 WSL run, as reported](#release-11--wsl2-run-of-7-december-2026-as-reported-by-the-operator) | 7 Dec 2026 | 1.1.0 | Your laptop, WSL2, native Compose, Chromium, hosted keys | **your report in the 1.2 brief; the run artifacts are not in this archive** |
| [Release 1.1 build environment](#release-11-what-was-executed-in-the-build-environment) | 6 Dec 2026 | 1.1.0 (this archive) | Ubuntu 24.04 container, CPython 3.11.15, Node 22.23.5. No Docker, no Chromium, no provider keys | commands below |
| [WSL2 live evidence](#release-10--wsl2-live-evidence-5-december-2026-run-by-the-operator) | 5 Dec 2026 | 1.0.0 | Your HP laptop, Ubuntu 22.04 on WSL2, native Docker, real Chromium | `docs/wsl-evidence/` (unmodified) |
| [Windows sandbox](#release-10--windows-sandbox-4-december-2026) | 4 Dec 2026 | 1.0.0, earlier stage | Windows sandbox, no engine, no hosted keys | the text at the end of this file |

## Release 1.2: what was executed in the build environment

Environment: Ubuntu 24.04 container, CPython 3.11.15 installed with uv, `uv sync --locked` from `uv.lock` (only the root version line changed from 1.1; `revision` kept at 5). No WSL, Docker, Chromium or provider credentials. Everything under "Executed" below was run; nothing under "Not executed" was.

### Executed

| Command | Result |
|---|---|
| `uv sync --locked` (fresh `.venv`) | ok, locked set unchanged |
| 1.1 baseline, pristine archive: `.venv/bin/python -m pytest -q` | **219 passed** (reproduces your 219) |
| 1.2: `.venv/bin/python -m pytest -q` | **281 passed**, about 76 s. 62 new tests; a few existing tests updated deliberately (listed in CHANGES); no test deleted |
| `env -u GEMINI_API_KEY -u GROQ_API_KEY bash scripts/qa eval --suite offline --mode both` | baseline matched 23/23, agent (scripted planner) 26/26, each case's expected outcome including deliberate failures |
| `bash scripts/qa eval --suite experiment-offline --mode all` | 9 cases x 3 modes, **scripted planner**. Baseline 8/9 (X6 abstains by design), agent 9/9, assisted 9/9. Plumbing and scoring rules only |
| `scripts/repro_hosted_boundary.py --root <pristine 1.1>` | reproduced `invalid_action/unexpected_intent` and `wrong_business_action/declared_intent_mismatch`, both 0 dispatches |
| Real pinned adapters (langchain-google-genai 4.5.4, langchain-groq 1.2.1) with the provider network call stubbed: valid, omitted-field, empty, non-JSON, truncated, bad-enum, extra-field, 429-shaped and timeout answers | each lands on one typed code; the schema the adapter sends is the three-field subset |
| `scripts/inspect_run.py`, `provider_smoke.py --plan` and its refusal path, `backup_verify.py` on synthetic databases, `bash -n` on every shell script | ok |
| Offline replay of detection, approval, remediation, an inconclusive verification and `verify --verifier baseline` in fresh subprocesses | remediation dispatches stay 1; attempts append; the pre-approval report is byte-stable |

The scripted planner answers through the same wire model as a real adapter, but it is a script. **No statement about Gemini or Groq accuracy follows from any row above.**

### Not executed (needs your WSL host, Docker, Chromium or keys)

* Any real-browser journey, including help-note projection through Playwright MCP (`wsl_acceptance.sh help-projection`).
* Docker: `engine up`, key-lookup route check, `backup.sh`, the recovery stages, `measure`.
* The hosted canary, the hosted pricing trace, the paired experiment, the help-notes ablation, `provider_smoke.py` with keys.
* Whether the new contract fixes the hosted failures. It removes the specific failure classes reproduced above; it is **not** yet shown to raise the hosted match rate. Treat the canary as the first measurement.

## Release 1.1 · WSL2 run of 7 December 2026, as reported by the operator

Taken from the 1.2 brief. The artifacts of this run were not part of the upload (only the three saved reports' fields printed on 7 December), so they are not archived here; `docs/wsl-evidence/` remains the unmodified 1.0 evidence.

* Setup and offline runs each passed 219 tests. Native Chromium and MCP matched all nine expected classifications and persisted six of six expected quotes; a live `desk-plain` check showed the real help paragraph reaching the parser.
* Compose baseline caught the member regression (INR 100 shown, INR 90 persisted, HTTP 200). Approved deterministic remediation succeeded; a verification-only retry appended an attempt. A rejected start stayed rejected; an approved start reported readiness, a passing verification and one dispatch even after repeat approval.
* Hosted pricing run `4a5aa3dc`: regression detected, remediation reported successful, post-fix hosted verification inconclusive (`wrong_business_action`, message `declared_intent_mismatch`, 0 dispatches, verification attempt 2 of 2 provider calls "selected").
* Live eight-case comparison: baseline 7/8 and 6/7 business; hosted agent 1/8 and 0/7, all eight inconclusive (six control, one provider, one planner stop). X6: `invalid_action/unexpected_intent`, 0 dispatches. X8: both abstained, 0 dispatches.
* Sampled memory on one passing hosted run (series overlap, never add): 1293.7 MiB WSL used, 0 MiB swap, 49.7 MiB target containers, 583.7 MiB QA-tree PSS, 1034.7 MiB `vmmem`; mean sample spacing 3.74 s.
* The backup command failed (helper image ID gone after the old stack stopped); no verified backup or real-data migration check exists yet. `scripts/backup.sh` addresses the cause; it has not been run.

## Release 1.1: what was executed in the build environment

Run on 6 December 2026. The sandbox had no Docker, no downloadable Chromium (the browser CDN is outside its network
allow-list), no Gemini or Groq key and no GitHub token. Everything below that needs those is listed under
"Implemented, requires WSL or credentials". Dependencies came from `uv sync --locked` (the lockfile changed in exactly one
line: the project's own version).

### Executed and passed

| Check | Command | Result |
|---|---|---|
| Full test suite | `python -m pytest -q` | **219 passed** in 44 s (1.0 had 34; four of those were rewritten for the intended handoff change) |
| Backend, real FastAPI + SQLite | `tests/test_idempotency.py` | 10 passed: 12 threads with one key create one quote; key reuse with different data gives 409 and discloses nothing; distinct requests make distinct quotes; a 1.0-shaped database migrates twice with rows and ids preserved and the `quotes` table unaltered; 1.0-style inserts still work afterwards; primary key backstop |
| Uncertain-submission safety, both modes | `tests/test_submission.py` | 22 passed. The fake browser posts to the **real** app and SQLite: committed-with-lost-reply, tool error after commit, no commit with lost reply, unreconcilable persistence (no second click), quote present but receipt missing or for another customer (no pass, no incident), stale receipt rejected, distinct requests distinct quotes, older backend diagnosable |
| Remediation and verification semantics | `tests/test_outcomes.py` | 23 passed, including fresh subprocesses and the real `devops.start` + ledger over a fake engine: start succeeds, verifier times out, a separate verification-only run passes, **broker dispatches stay at one** |
| Frontend, real `app.js` under Node against a real uvicorn server | `tests/test_frontend.py` | 11 passed: key travels page to SQLite, repeated clicks make one quote, preview is a GET with no key and writes nothing, key lifetime policy, unknown variant not treated as the default page |
| Navigation, baseline fairness, experiment | `tests/test_experiment.py` | 63 passed |
| Typed codes, accounting, historical files | `tests/test_accounting.py` | 44 passed, including byte-for-byte equality of `docs/wsl-evidence/` with the received archive |
| Tooling | `tests/test_tooling.py` | 5 passed: size parsing, sampler on this host, a measured subprocess, migration check on a copy |
| Offline acceptance, no keys | `releasepilot eval --suite offline --mode both` | baseline 23/23, agent (mocked providers) 26/26. This is the 1.0 matrix (15 and 18) plus 8 new uncertainty cases |
| Offline experiment | `releasepilot eval --suite experiment-offline --mode both` | baseline 7/8, mocked agent 8/8; paired: 7 both succeeded, 1 only agent (X6, by design of the stand-in), 0 only baseline, 0 both failed |
| Quota plan | `releasepilot eval --suite experiment --mode both --repeats 2 --plan` | 16 agent runs, at most 64 provider attempts; freeze status `frozen` |
| Historical results render | `releasepilot eval-show docs/wsl-evidence/hosted-before-receipt-fix.json` (and three more) | rendered as recorded; the archived `model_call_limit` miss appears as one typed `budget` failure in a derived view; the file is untouched |
| Cross-version resume | a pending run created by the actual 1.0 code, resumed by 1.1 | `show --summary`, `approve` and `verify` worked; flagged legacy semantics; `verify` upgraded it visibly (`derived_from_legacy`); ledger `dispatches` = 1. (Ad hoc, not a test.) |
| Lock integrity | `uv sync --locked`; `uv lock --check`; diff against the received `uv.lock`, `package-lock.json`, backend requirements | pass; only the project version line differs (the lock header `revision = 5` was preserved) |
| Pinned adapter behavior | read from the installed sources | Gemini `max_retries=1` is one request (`stop_after_attempt(1)`); Groq `0`; the fixed-sampling warning applies only to an explicit `temperature` (avoided; client built with warnings as errors) |

Mutation checks: the original bugs were reintroduced and the tests failed each time (verifier timeout collapsed to `failed`; key
ignored by the server; unknown persistence no longer stopping clicks; click cap removed). One mutation (clearing an internal
`uncertain` flag) survived, which showed the guarantee comes from the loop structure and the persistence check rather than from
that flag; the guard that matters is now covered.

Defects found and fixed while verifying (each has a regression test): a preview payload flag rejected by the strict estimate
model; malformed evidence mislabeled as a browser fault; an aggregate that printed unknown token usage as `0`; the measurement
tool reporting an unmeasured value as `0.0`; and a migration that altered `quotes` and would have broken rollback to 1.0
(replaced by an additive table).

### Executed and failed

- `node_modules` installed (`npm ci --ignore-scripts`) but `playwright install chromium` failed: the browser download is blocked in
  this sandbox. No real-browser run was possible here.
- Four 1.0 tests encoded the old behavior of buying a redundant "finished" call after a conclusive receipt. They failed after the
  intended change and were rewritten; the archived budget-exhaustion scenario was kept as its own test.

### Implemented, requires WSL or credentials (not executed here)

| Item | Needs | How to run |
|---|---|---|
| Real Chromium journeys including the two-action desk, the `Idempotency-Key` header in a real browser, `paragraph` notes in the Playwright MCP snapshot | Chromium | `python scripts/native_probe.py` (checks classifications and that each final journey stored exactly one quote and previews none) |
| Rebuilt backend image under Compose and Nginx | Docker | `bash scripts/engine up` |
| Approved and rejected service recovery against a real container; `dispatches` = 1 | Docker, broker | `bash scripts/wsl_acceptance.sh recovery` |
| Complete hosted-agent pricing trace | Gemini or Groq key | `bash scripts/wsl_acceptance.sh agent-trace` |
| Live paired experiment | keys, seeded target | `bash scripts/wsl_acceptance.sh experiment` |
| One-run memory measurement on 8 GB WSL2 | WSL host | `bash scripts/wsl_acceptance.sh measure` |
| Migration on a copy of your volume | Docker | [docs/UPGRADE.md](UPGRADE.md) section B |

The paragraph-note format is the item most worth confirming: the parser expects `- paragraph [ref=..]: text` inside `main`.
If the real snapshot differs, notes will be empty and the `desk-plain` page will be inconclusive for the agent. That fails safe.

No file under `docs/measured/` was produced; it contains only a README. No successful-looking trace was created.

## Release 1.0 · WSL2 live evidence (5 December 2026, run by the operator)

These are your results on your machine with the 1.0 code, stored byte-for-byte in `docs/wsl-evidence/`. Nothing in them was
produced by 1.1. Your transcript recorded **34 tests passed in 7.10 s**.

| Artifact | Mode | Outcome |
|---|---|---|
| `01-clean.json` | live, baseline | Standard quote passed; INR 100 shown and persisted; no recovery requested |
| `02-pricing-recovery.json` | live, baseline | Member quote HTTP 200; screen INR 100, API INR 90 for that quote ID. A known, predefined display correction was approved and applied; the rerun passed |
| `03-rejected-recovery.json` | live, baseline | Browser saw a failed request after an operator stop; independent inspection found the stopped backend; approval rejected; no remediation or verification |
| `04-approved-recovery.json` | live, baseline | Same incident; approved; the broker started the service; the standard journey passed |

The display correction is a **predefined, reviewed repair** that triage applies only when it recognizes a tightly identified source
condition. It is not a model-generated patch, and none of these four recovery runs used a model.

Hosted seeded benchmark (live; Gemini with Groq fallback; four seeded journeys):

| | Baseline | Agent before the receipt fix | Agent after the receipt fix |
|---|---:|---:|---:|
| Expected classifications matched | 4/4 | 3/4 | 4/4 |
| Inconclusive | 0 | 1 (`model_call_limit`) | 0 |
| Browser steps | 16 | 16 | 17 |
| Recorded provider attempts | 0 | 13 | 13 |
| Total timed QA seconds | 20.427 / 20.434 | 101.350 | 50.397 |
| Reported tokens | 0 | incomplete (one row unreported) | 4,639 |

How to read it: before the fix, a provider error and a fallback exhausted the attempt budget after a receipt was already visible, so
the journey ended inconclusive. The fix lets deterministic verification continue when a terminal receipt exists at the limit. The
two agent runs had different provider behavior (the earlier one had a provider error and fallback), so **the time difference cannot
be attributed to the fix**, and no latency percentage is claimed. On this workload the baseline matched the agent's classifications and
was faster. Offline fixture results of 15/15 (baseline) and 18/18 (mocked agent) cover deliberate failures and are **not** independent
hosted-model or browser successes.

What this set does not contain: one hosted-agent trace spanning detection, approval, correction and a passing rerun, and any measured
peak RAM. Release 1.1 packages the commands to capture both; they have not been run.

## Release 1.0 · Windows sandbox (4 December 2026)

The text below is the 1.0 report, unchanged except that its headings are one level deeper. It refers to **30 tests** because that was
the count at that earlier stage. The WSL transcript above shows 34, and this release has 219.

Run date: 4 December 2026. The execution host was a Windows sandbox with CPython 3.11.9, local Node, limited Linux engine access and no hosted model or GitHub credentials. All observed benchmark rows are in benchmark.json. Sample data is from this disposable quote app.

### Executed and passed

| Check | Actual outcome |
|---|---|
| uv sync --python 3.11; npm install --ignore-scripts --no-fund --no-audit | Resolved and installed 79 Python project packages including the editable project and three npm packages. Both package managers generated the shipped lockfiles. uv also compiled the backend requirements with hashes. |
| python -m pytest -q | 30 offline tests passed during development. Coverage includes actual FastAPI requests, MCP transport, wrong-customer evidence, HTTP 200 regression, tool timeout, approval identity and expiry, replay, failed verification, local publishing, secret canaries and documented CLI argument parsing. |
| releasepilot eval --suite offline --mode both | 15/15 baseline and 18/18 synthetic-agent expectations matched. Includes fresh-process approval, repeated approval, rejection and mocked publication uncertainty. |
| python scripts/native_probe.py | 4/4 expected outcomes against a real local FastAPI/SQLite target and headless Chromium over the installed Playwright MCP. Static files were served by FastAPI in this integration probe. |
| python scripts/native_pricing.py --reviewed-disposable-checkout | Member regression, source-backed diff, durable pause, fresh-process approval, actual file correction, real rerun at INR 90, repeated approval and reset passed. DevOps source reading used its actual loopback MCP server. The automated harness supplied an operator decision for the disposable test. |
| releasepilot schema; official GitHub binary issue tool discovery | Installed schemas inspected. Selected schemas are shipped as JSON. GitHub v0.27.0 binary checksum was checked. No external issue was created. |
| docker compose config --quiet; node --check for both frontend JS modules | Compose configuration validated and both JavaScript modules parsed. Four shell launchers also passed tree-sitter Bash syntax checks. |
| Structured-output adapter construction | Both locked hosted adapters successfully constructed Pydantic structured-output runnables using placeholders. No inference request was made. |

Windows browser verification used the pinned chromium-headless-shell revision 1212, RP_CHROMIUM pointing to its executable, and RP_WINDOWS_TEST_SANDBOX=1 inside the isolated Windows host. The latter enables Playwright's no-sandbox option only on Windows for this nested test environment. Ubuntu defaults to the Chromium sandbox.

### Live baseline observations · native deployment

| Journey | Expected / displayed / correlated API INR | HTTP | Outcome | Browser calls | Elapsed seconds |
|---|---|---:|---|---:|---:|
| Standard | 100 / 100 / 100 | 200 | pass | 4 | 5.953 |
| Member, seeded | 90 / 100 / 90 | 200 | functional regression | 4 | 5.797 |
| Standard, wording variant | 100 / 100 / 100 | 200 | pass | 4 | 6.000 |
| Standard, layout variant | 100 / 100 / 100 | 200 | pass | 4 | 6.125 |

Each live baseline row used zero model calls and zero tokens. The baseline handled both variants. Hosted-agent performance remains unmeasured. Each row represents one timed run, including MCP and Chromium startup/teardown. The separate repair probe verified the corrected member path.

### Fixture replay · synthetic MCP and mocked planners

| Mode | All expected outcomes | Business classifications on comparable cases | Planner finished | Browser/provider failures | Browser calls | Model attempts | Total QA seconds | Token usage |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| Baseline | 15/15 | 14/14 | n/a | 1/15 | 57 | 0 | 0.031 | 0 |
| Agent with mocked provider | 18/18 | 15/15 | 16/18 | 2/18 | 66 | 51 | 0.187 | unknown |

Business denominators exclude cases deliberately expecting inconclusive. The agent-only cases test fallback, exhausted providers and choosing the wrong customer. A planner can finish on the wrong customer. Deterministic assertions still return inconclusive. The aggregate includes repeated recovery test conditions. Raw rows identify each case and its mode. These timings measure in-memory fixture execution. Live comparison on WSL requires running the seeded suite with credentials.

### Executed and failed

- WSL inventory returned access denied. Docker reported that its Linux engine named pipe was unavailable. Compose configuration validation still ran.
- System Chrome could not launch its crash handler inside the sandbox. The matched headless shell also failed with its nested Windows sandbox enabled. Those attempts returned inconclusive, and the scoped Windows probe subsequently passed.
- An early FastMCP test assumed every dict result populated structuredContent. The locked server can return JSON text. The assertion now accepts both documented forms and passed.
- During one pricing acceptance attempt the checkout changed between diagnosis and approval. The executor preserved the changed source and the verification still observed INR 100. Repeating on a stable checkout passed.
- Git Bash could not initialize its Windows shared namespace in this sandbox. The shipped Bash scripts received static syntax checks here.
- An offline npm install in the extracted checkout found an empty npm cache. A normal npm ci from package-lock.json downloaded and verified the three npm packages successfully.

### Archive checks

The archive was extracted into a new directory. uv sync --locked --offline built a new Python 3.11 venv from the download cache. The extracted project passed all 30 offline tests. Every package module imported, the installed console entry point resolved, local documentation links existed, and the packaged pricing example contained matching source digests and the approved verification. CONTENTS.txt lists every shipped file under releasepilot/. The archive CRC and manifest checks passed. A name and credential-pattern scan excluded runtime state, environments, browser downloads, private logs and keys. The live sample is a curated report from the disposable target.

### Implemented but not executed in this environment

The native Ubuntu bootstrap, Nginx proxy deployment, operator stop / reject / approved Docker start sequence against an actual container, hosted agent inference and publication to a real GitHub repository. Mocked Docker tests checked labels, target replacement, already-running reconciliation, expiry and at-most-one write. Mocked publisher tests checked reconciliation after a timeout. The fixture tests and native browser results have separate evidence origins.

### Requires my WSL host, browser dependencies, or credentials

Follow SETUP.md, then use two Ubuntu terminals as shown in DEMO.md. Run bash scripts/compose_acceptance.sh with the seeded app and broker running. Inspect both independent observations during the service-outage demo. Use the measurement commands on your laptop to record RAM, CPU, swap and disk. Add keys only for a hosted comparison or explicit issue publication. There is no measured WSL resource claim.