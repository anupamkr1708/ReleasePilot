# ReleasePilot

Evidence-driven release verification for web applications, with human-approved actions and local recovery.

ReleasePilot drives a customer journey through a real browser and then checks the outcome against
independent evidence: what the page showed, what HTTP returned and what the database persisted. It is a
**single-operator research workbench** for disposable, locally managed applications. It is not a
production release gate, and it has not been evaluated on applications its author did not write.

## What works, what is experimental, what is pending

| Area | Status |
|---|---|
| Quote-desk journey, assertions, incident diagnosis, approval-gated recovery | Implemented. Live WSL2 evidence exists for developer-authored scenarios (see below) |
| `releasepilot target`: profile and contract driven verification | Implemented. Tested on synthetic inventory and billing fixtures |
| Reviewed business planning (`releasepilot.planning`) | Implemented. Deterministic exact and typed-priority selection; optional language adviser behind the same checks |
| Language-adviser experiments (P3.1, P3.1.1) | Harness only. Run with **controlled test doubles**; no hosted-provider runner exists |
| Local-model selection pilot | Evaluated Qwen2.5-0.5B-Instruct on CPU. It selected 4/10 supported scenarios correctly, matching the first-position baseline. The read-only pilot did not meet its [progression criteria](docs/LOCAL-SELECTION.md). |
| Production use, unseen applications, multi-user operation | Not supported and not evaluated |

## Why it exists

A green HTTP status does not mean a correct release. In the bundled demo the member quote is **displayed**
as INR 100 while INR 90 is **persisted**, and every request returns 200. ReleasePilot reports that as a
functional regression because the visible amount, the POST status, the quote read back by ID and the quote
read back by the journey's own request key are each compared with a versioned contract.

The second reason is uncertainty. If a write is sent and its reply is lost, nobody knows whether it
happened. ReleasePilot records the intent before sending, never sends that write again on its own, and
reconciles by reading. See [why](docs/ARCHITECTURE.md#why-an-unacknowledged-write-is-not-replayed).

## Architecture

```mermaid
flowchart LR
  G[Goal and reviewed public choices] --> P[Planner: eligibility, exact, typed priority]
  P -. unresolved choice only .-> M[Language adviser, untrusted]
  M -. ranked alias, validated .-> P
  P --> R{Operator reviews the exact proposal}
  R -- reject --> X[Closed]
  R -- approve --> E[Engine: single-use grant, one dispatch]
  E --> A[Disposable application]
  A --> V[Deterministic verdict from page, HTTP and storage]
```

A model, where one is used, can only rank choices a reviewer already published. It cannot create a choice,
set an amount, approve, navigate, run a command or decide a verdict. [Architecture](docs/ARCHITECTURE.md)
shows the planning, authority, execution and reconciliation paths and what data crosses each boundary.

## Quick start (offline)

Needs Python 3.11 and [uv](https://docs.astral.sh/uv/) on Linux or WSL2. These commands use recorded
fixtures and need no browser, Docker, model or API key.

```bash
uv sync --locked
bash scripts/qa replay member bug
.venv/bin/python -m releasepilot.planning demo
```

The replay reports `journey = functional_regression` (`assertion_regression`) and `approval: pending`. The
top-level `dispatches: 0` means no repair has been sent; `submission.dispatches: 1` is the recorded journey's
own quote submission. Use the run ID it prints to read and close the proposal:

```bash
bash scripts/qa show RUN --summary --text
bash scripts/qa reject RUN
```

The planning demo selects a reservation by typed priority, asks a question when no preference is given and
refuses an impossible quantity. A replay is scripted evidence, not a live test of your machine.

## Full setup (real browser and Docker)

Targets Ubuntu 22.04 on WSL2 with native Docker Engine; see [docs/SETUP.md](docs/SETUP.md).

```bash
sudo apt-get update && sudo apt-get install -y python3-venv curl ca-certificates unzip
bash scripts/setup.sh
bash scripts/engine up
bash scripts/qa run standard
```

A passing run reports `journey = pass` with INR 100 on screen and in SQLite, and prints the path of its JSON
report. The pricing and recovery demos also need the DevOps broker in a second terminal; follow
[docs/DEMO.md](docs/DEMO.md).

## Verify your own application

`releasepilot target` takes everything application-specific from a versioned profile and scenario contracts.
It uses no model. The application must expose uniquely named controls and a way to look up each run's record;
otherwise the result is `inconclusive`. Start with the [operator guide](docs/TARGET_ONBOARDING.md). Read the
private diff with `releasepilot target review RUN` before approving anything.

This matrix uses local HTTP, SQLite and a browser double:

~~~bash
umask 077
evidence=$(mktemp -d)
.venv/bin/python -m scripts.evaluate_p1 run offline "$evidence/rows"
.venv/bin/python -m scripts.evaluate_p1 check offline "$evidence/rows"
~~~

Keep that evidence directory private. The [fault matrix](docs/evaluation/engine-fault-matrix.md) covers
synthetic, author-written cases and is a regression check only.

## Semantic selection: three arms

| Arm | What chooses | Model |
|---|---|---|
| A | An exact ID, whole description or unique fact | None |
| B | A, plus typed numeric priorities; otherwise asks | None |
| C | B, plus an adviser only where several choices stay unresolved in prose | Controlled doubles so far; a local model is ready to be tried |

P3.1 has 36 developer-written objectives in 34 groups, of which 14 reach an adviser. Its labels and fixtures
are public in this repository, so it is a development set and not a blind test. P3.1.1 adds an isolated
worker process and an independent completion oracle on a separate roster with 6 eligible rows. Neither has
produced a model result. See [P3.1](docs/P31-SEMANTIC.md) and [P3.1.1](docs/P311-EXPERIMENT.md).

The [local selection pilot](docs/LOCAL-SELECTION.md) runs arm C on the P3.1 rows with a 0.5B model on your own
CPU, read only, after the [runtime checks](docs/LOCAL-RUNTIME.md).

These read local files and print the plan without contacting a provider:

```sh
.venv/bin/python -m scripts.p31_run --dry-run
.venv/bin/python -m scripts.p311_run --dry-run
.venv/bin/python -m scripts.local_selection plan
```

## Evaluation of the quote desk

```bash
bash scripts/qa eval --suite offline --mode both
bash scripts/qa eval --suite experiment-offline --mode all
bash scripts/qa eval --suite experiment --mode both --plan
```

The quote-desk workflow has its own optional Gemini or Groq control chooser and opt-in GitHub issue
publication. `releasepilot target` uses neither, and the chooser is unrelated to the business planner above.

The first runs the synthetic matrix without keys. The second uses a scripted planner and only tests the
plumbing. The third prints the run count and maximum provider attempts before any quota is spent. Live suites
need a seeded target and a passing canary. Render a saved result with `bash scripts/qa eval-show PATH`.

## Evidence

Each row says what kind of evidence it is. Offline, replay and controlled results are not model accuracy.

| Kind | Evidence |
|---|---|
| Continuous integration | Lint, types, dependency audits, offline tests, and a browser job with an 85% branch coverage floor. No credentials, model weights or provider calls |
| Synthetic and controlled | [Engine fault matrix](docs/evaluation/engine-fault-matrix.md); planning and semantic harness tests |
| Historical live, hosted model | Release 1.3, 14 December 2026, quote desk on WSL2 (table below) |
| Historical live, earlier releases | [docs/wsl-evidence/](docs/wsl-evidence/) and [docs/VERIFICATION.md](docs/VERIFICATION.md) |

Release 1.3, one repetition of eight developer-authored quote-desk scenarios:

| Metric | Baseline | Agent | Assisted |
|---|---:|---:|---:|
| Matched outcomes | 7/8 | 8/8 | 8/8 |
| Business correctness | 6/7 | 7/7 | 7/7 |
| Provider attempts | 0 | 16 | 2 |
| Reported tokens | 0 | 6,579 | 878 |
| Median elapsed time | 5.101 s | 6.630 s | 5.070 s |

One scenario (X6, an ambiguous control) accounts for the baseline miss and one (X8) required abstention.
Eight known scenarios run once do not establish accuracy on unseen applications. This table measures the
quote-desk control chooser, not the business planner.

## Repository layout

| Path | Contents |
|---|---|
| `releasepilot/` | CLI and quote-desk workflow |
| `releasepilot/engine/` | Profile-driven verification, permissions, dispatch journal, reconciliation |
| `releasepilot/planning/` | Reviewed catalogs, planner graph, operator review |
| `releasepilot/semantic/`, `releasepilot/experiment/` | Provider accounting and isolated experiment machinery |
| `releasepilot/local/` | Opt-in local llama.cpp runtime, pilot runner and scoring |
| `target-app/`, `targets/` | Disposable applications under test |
| `config/`, `fixtures/`, `eval/` | Contracts, recorded observations, frozen manifests |
| `scripts/`, `tests/`, `docs/` | Operator tools, test suite, documentation |

Many files are hashed by evaluation freezes. Changing one invalidates the matching historical comparison, so
new experiments go in new paths.

## Documentation

[Setup](docs/SETUP.md) · [Demo and troubleshooting](docs/DEMO.md) · [Architecture](docs/ARCHITECTURE.md) ·
[Trust boundary](docs/TRUST_BOUNDARY.md) · [Hosted action boundary](docs/HOSTED_BOUNDARY.md) ·
[Target onboarding](docs/TARGET_ONBOARDING.md) · [Operator notes](docs/p2-operations.md) ·
[Planning](docs/P3-PLANNING.md) · [Local runtime](docs/LOCAL-RUNTIME.md) · [Local pilot](docs/LOCAL-SELECTION.md) · [Experiment design](docs/EXPERIMENT.md) ·
[Engineering audit](docs/ENGINEERING_AUDIT.md) · [Implementation report](docs/IMPLEMENTATION_REPORT.md) ·
[Dependency sources](docs/SOURCES.md) · [Changelog](CHANGELOG.md)

## Security model

One trusted operator on one machine. The native Docker socket grants host-equivalent control, so the QA
launcher drops engine group access and the broker listens on loopback only; a process that can write that
socket is refused. Anyone who can write the state directory can forge an approval. Read
[docs/TRUST_BOUNDARY.md](docs/TRUST_BOUNDARY.md) before pointing this at anything but the bundled targets.

## License

MIT. See [LICENSE](LICENSE).
