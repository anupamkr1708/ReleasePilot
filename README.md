# ReleasePilot

Evidence-driven release verification for web applications, with human-approved local recovery.

ReleasePilot drives a real customer journey through a browser, then asserts the outcome against independent evidence: what the customer sees, what the HTTP layer returned, and what the database actually persisted. When the release is broken it diagnoses the incident from service state, health, logs and source, proposes one exact remediation, and waits for an operator decision before touching anything. After an approved fix it replays the original journey to verify recovery.

The repository ships a small quote-desk application as its target, so everything can be run end to end on one machine.

## Why it exists

A green HTTP status does not mean a correct release. In the bundled demo the member quote is displayed as INR 100 while INR 90 is persisted, and every request returns 200. ReleasePilot treats that as a functional regression: it compares the visible amount, the browser's POST status, the quote read back by ID, and the quote read back by the journey's own idempotency key against a versioned contract.

## Highlights

- **Deterministic assertions over model opinion.** An optional Gemini or Groq planner may choose among candidate controls; it never sees the expected amount, a verdict or the request key, and it cannot change what counts as a pass.
- **Typed outcomes.** Remediation, readiness and verification are recorded separately, and recovery is derived from them (`succeeded`, `failed`, `verification_inconclusive`, `remediation_unconfirmed`, `recovered_unattributed`, `not_executed`, `rejected`). A verifier timeout is never reported as a failed fix.
- **Approval-gated recovery.** A LangGraph interrupt with an SQLite checkpoint pauses the run. Approval is bound to the run and the exact action or diff, and at most one engine write is dispatched per run.
- **Idempotent submissions.** Each journey mints a request key. After an uncertain click the runner reconciles read-only by key before doing anything else, so a retry cannot create a second quote.
- **Narrow tool authority.** The planner can only inspect, select, click, finish or abstain on one fixed loopback route; navigation, JavaScript, shell and filesystem tools are absent from its Playwright MCP schemas. The DevOps FastMCP server exposes four fixed tools. GitHub issue publication is explicit and opt-in.
- **Measured model value.** A paired agent-versus-baseline evaluation reports abstention, wrong-action and coverage rates, with a canary gate before any live model run.

## Architecture

```mermaid
flowchart TD
  A[Versioned goal and expected INR] --> B[QA explorer and tester]
  B <-->|stdio MCP, one isolated Chromium page| C[Quote desk via Nginx]
  C --> D[FastAPI and SQLite volume]
  M[Optional Gemini or Groq action planner] <-->|bounded accessibility and typed choices| B
  B --> E[Deterministic customer, HTTP, quote ID and INR assertions]
  E --> F[Local JSON report and typed incident]
  F -->|confirmed incident| G[Inspect FastMCP service state, health, logs and source]
  G --> H[Diagnosis and exact proposal]
  H --> I[LangGraph interrupt and SQLite checkpoint]
  U[Human approve or reject CLI] --> J[SQLite decision bound to run and action]
  J --> I
  I -->|approved| K[Claim once and validate preconditions]
  K -->|start existing backend| O[DevOps broker and native Docker]
  K -->|apply reviewed diff| P[Local fixed-purpose patcher]
  O --> V[Readiness and rerun original journey]
  P --> V
  V --> F2[Final report with original and verification results]
  F2 -. verify command, appends evidence only .-> V
  F -. intentional publication .-> GH[Official GitHub Issues MCP]
```

One supervisor graph owns the run. Explorer and tester actions share a single browser session, the reporter commits QA evidence before triage, and the run ID doubles as the LangGraph thread ID. Checkpoints and the action ledger live under `.rp/`; the application's data volume is separate.

## Quick start

Targets Ubuntu 22.04 on WSL2 with native Docker. For a fresh machine see [docs/SETUP.md](docs/SETUP.md).

```bash
sudo apt-get update && sudo apt-get install -y python3-venv curl ca-certificates unzip
bash scripts/setup.sh
bash scripts/engine up
bash scripts/qa run standard
```

`scripts/setup.sh` creates the Python 3.11 environment from `uv.lock`, installs Chromium and runs the offline test suite. A passing run against the bundled target reports `journey = pass` with INR 100 on screen and in SQLite, and prints the path of its JSON report.

The pricing and recovery demos also need the DevOps broker in a second terminal; follow [docs/DEMO.md](docs/DEMO.md). To try the workflow without Docker or a browser:

```bash
.venv/bin/releasepilot replay member bug
```

## Verify your own application

`releasepilot target` takes everything application-specific from a versioned target profile and
scenario contracts. It needs no model or API key. An application must expose uniquely named
controls and a way to look up each run's record; anything else returns `inconclusive`.
See [onboarding](docs/TARGET_ONBOARDING.md) and [architecture](docs/ARCHITECTURE.md).

Use the [operator guide](docs/TARGET_ONBOARDING.md) for version 3 profiles and one-shot
fixture grants. The following deterministic matrix uses local HTTP, SQLite and a browser double.

~~~bash
umask 077
evidence=$(mktemp -d)
.venv/bin/python -m scripts.evaluate_p1 run offline "$evidence/rows"
.venv/bin/python -m scripts.evaluate_p1 check offline "$evidence/rows"
~~~

Keep the entire evidence directory private. Only the minimized evaluation summaries are intended
for review. Read the private diff with `releasepilot target review RUN` before approving.
Reverification observes the original operation. A future trial runs on separate storage.

A process that can write the Docker socket is refused, as for the quote desk.
The [fault matrix](docs/evaluation/engine-fault-matrix.md) covers synthetic, author-written
cases only. It is a regression check, not a measure of accuracy on unseen applications.

## Evaluation

```bash
bash scripts/qa eval --suite offline --mode both
bash scripts/qa eval --suite experiment-offline --mode all
bash scripts/qa eval --suite experiment --mode both --plan
```

The first runs the synthetic matrix with no keys. The second uses a scripted planner and only exercises the plumbing. The third prints the run count and the maximum provider attempts before any quota is spent. Live suites run against a seeded target and refuse to use a hosted model without a passing canary for the current build. Results are written to `.rp/` and rendered with `bash scripts/qa eval-show PATH`. See [docs/EXPERIMENT.md](docs/EXPERIMENT.md) for the case design, the freeze and its limits.

## Evidence and status

- `docs/wsl-evidence/` holds unmodified artifacts from a live WSL2 run of release 1.0: a clean journey, the member-price regression with an approved correction and passing rerun, a rejected service start, and an approved service start. A hosted benchmark in the same folder matched 4/4 seeded classifications after a receipt-budget fix (3/4 before).
- Release 1.2 changes (hosted action boundary, verification modes, acceptance scripts, evaluation metrics) were covered by an offline suite of 281 tests and the offline evaluation matrix. Its live WSL results (eight developer-authored cases, three modes, three repetitions) are historical and listed in [docs/VERIFICATION.md](docs/VERIFICATION.md); they are not evidence about unseen applications.
- Release 1.3 adds consistent SQLite backups, verification eligibility checks, offline report comparison and improved measurement reporting. Live WSL2 acceptance on 14 December 2026 verified browser regression detection, human-approved remediation and Docker recovery. See [verification evidence](docs/VERIFICATION.md).
- Offline and replay results use scripted or mocked providers. They demonstrate expected outcomes, including deliberate failures; they are not hosted-model accuracy figures.

## Repository layout

| Path | Contents |
|---|---|
| `releasepilot/` | CLI, accessibility parser, browser policy and runner, action contract, workflow graph, approvals ledger, DevOps broker, patcher, publisher, evaluator |
| `target-app/` | FastAPI and SQLite backend, accessible frontend, Nginx proxy |
| `config/`, `fixtures/`, `eval/` | Scenario contracts, observations, evaluation matrices and freeze |
| `scripts/` | Setup, privilege-separated launchers, acceptance and backup tooling, diagnostics |
| `tests/` | Offline test suite, including real FastAPI, SQLite and Node frontend tests |
| `docs/` | Setup, demo, experiment design, trust boundary, hosted action boundary, dependency provenance |

## Documentation

[Setup](docs/SETUP.md) · [Demo and troubleshooting](docs/DEMO.md) · [Experiment design](docs/EXPERIMENT.md) · [Trust boundary](docs/TRUST_BOUNDARY.md) · [Hosted action boundary](docs/HOSTED_BOUNDARY.md) · [Dependency sources](docs/SOURCES.md) · [Changelog](CHANGELOG.md) · [Architecture](docs/ARCHITECTURE.md) · [Target onboarding](docs/TARGET_ONBOARDING.md) · [Engineering audit](docs/ENGINEERING_AUDIT.md) · [Implementation report](docs/IMPLEMENTATION_REPORT.md)

## Security model

ReleasePilot is a single-operator local workbench. The native Docker socket grants host-equivalent control, so the QA launcher drops engine group access and the broker is loopback-only. Read [docs/TRUST_BOUNDARY.md](docs/TRUST_BOUNDARY.md) before pointing it at anything other than the bundled target; a staging integration would need a reviewed target profile, origin policy, scenario contracts and an authority review.

## License

MIT. See [LICENSE](LICENSE).

### Live evaluation

Eight developer-authored browser scenarios were evaluated using
three execution strategies on WSL2 with a 4 GB memory limit.

| Metric | Baseline | Agent | Assisted |
|---|---:|---:|---:|
| Matched outcomes | 7/8 | 8/8 | 8/8 |
| Business correctness | 6/7 | 7/7 | 7/7 |
| Provider attempts | 0 | 16 | 2 |
| Reported tokens | 0 | 6,579 | 878 |
| Median elapsed time | 5.101 s | 6.630 s | 5.070 s |
| Total elapsed time | 37.395 s | 51.895 s | 41.275 s |

Assisted execution reduced provider attempts by 87.5% and
reported token usage by 86.7% relative to the fully agent-driven
mode while matching the same eight expected outcomes.

The agent resolved an ambiguous control in X6 and correctly
abstained in X8. All three modes recorded zero wrong-customer
actions, wrong business actions and false application incidents
in this live evaluation.

These results cover one repetition of eight known scenarios.
They do not establish general accuracy on unseen applications.

See [verification methodology](docs/VERIFICATION.md) and
[experiment design](docs/EXPERIMENT.md).

## Operational review

See [P2 operator notes](docs/p2-operations.md) for report consistency, retention, active budgets, private recovery and independent evaluation.
