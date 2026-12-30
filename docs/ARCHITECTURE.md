# Architecture

ReleasePilot separates three things that are easy to blur: **proposing** an action, **authorizing** it and
**establishing what happened**. Only deterministic code and a person cross from one to the next.

## Planning and authority

```mermaid
flowchart TD
  subgraph trusted[Trusted local inputs]
    S[Profile, contracts and public cards] --> C[Catalog with independent pin]
  end
  C --> I[Intake and exact eligibility]
  G[Goal: target, operation, facts, priorities, objective] --> I
  I -->|identified or typed optimum| P[Proposal with pin]
  I -->|no eligible choice| Z[Abstain with a reason code]
  I -->|missing or tied| Q[Ask one question]
  I -->|unresolved prose, several choices| M[Adviser: public projection, fresh aliases]
  M -->|strict parse, known alias| P
  M -->|clarify| Q
  M -->|abstain, invalid after one repair, unknown alias, timeout| Z
  P --> H{Operator checks contract, arguments, effect and pin}
  H -->|reject| X[Closed, no grant]
  H -->|approve| K[Desk.approve binds a single-use grant]
```

The adviser is optional and untrusted. It receives the objective, each eligible choice's public description
and facts, and an alias that means nothing outside that one request. It never receives scenario IDs, expected
results, credentials, grants, page content or database records. Its answer can only select among the aliases
offered, ask for clarification or abstain. A proposal carries no permission.

## Execution and reconciliation

```mermaid
flowchart TD
  A[Desk marks the decision started] --> B[Bind grant to a run: prepared]
  B --> C[Preconditions and baseline]
  C -->|refused| N[confirmed_not_executed]
  C --> D[Commit dispatch_intent and spend the grant]
  D --> E[Browser performs the one write]
  E --> F[Independent evidence and verdict]
  F -->|write observed| OK[confirmed_committed]
  F -->|reply lost or evidence missing| U[unknown]
  D -.->|process dies here| U
  U --> O[observe: read the original operation by its key]
  OK --> O
  O --> R[Append reconciliation; original verdict unchanged; no dispatch]
```

### Why an unacknowledged write is not replayed

A lost reply has two explanations that look identical from the client: the write never arrived, or it
committed and only the acknowledgement was lost. Sending again is safe in the first case and creates a
duplicate booking, order or restart in the second. An application-level idempotency key only helps if the
application honours it, which ReleasePilot cannot assume.

So the intent to dispatch is committed **before** the write and the grant is spent in the same transaction.
From then on the only permitted operation is a read. Reading may prove the record exists or find nothing, but
"not found" does not prove it will never appear, so an inconclusive result stays inconclusive. An operator
decides what happens next, under a new review and a new grant. This favours a visible unresolved state over a
silent duplicate. It is not an exactly-once network guarantee.

## What crosses each boundary

| Boundary | Crosses | Does not cross |
|---|---|---|
| Application to ReleasePilot | Page text, HTTP responses, rows; all treated as data | Instructions or authority |
| Planner to adviser | Objective, public descriptions and facts, request-local aliases | IDs, labels, expected values, secrets, grants |
| Adviser to planner | Decision and ranked aliases | Arguments, commands, URLs, verdicts |
| Proposal to engine | Scenario and pinned catalog, after operator confirmation | Permission: the grant is issued separately |
| Engine to browser | Exact locators and reviewed inputs | Choice of destination outside the profile |
| Run to report | Typed results and projected evidence values | Credentials and raw private records |

## Code paths

The repository has two execution paths.

| Path | Entry | Used for |
|---|---|---|
| Quote-desk workflow | `releasepilot run` | The bundled demo, its LangGraph approval interrupt, model planners and frozen evaluation |
| Configuration-driven engine | `releasepilot target` | Managed disposable fixtures and declared SQLite observations |
| Reviewed planning (source checkout) | `releasepilot.planning` | Choosing one reviewed scenario for the engine; see [P3](P3-PLANNING.md) |

The engine imports only `files.py` and `outcomes.py` from the older code (enforced by a test).

## Engine flow

```mermaid
flowchart TD
  A[Profile and contracts: validate, hash] --> B[Resolve and pin destinations]
  B --> C[Health check and preconditions]
  C --> D[Browser journey: exact locators, one write]
  D --> E[Evidence: REST, SQLite, page, network]
  E --> F[Typed assertions: passed, failed, indeterminate]
  F --> G[Verdict and incident]
  G --> H[Proposal bound to private review digest]
  H --> I[Human approval of that digest]
  I --> J[Revalidate, claim once, execute]
  J --> K[Observe the original operation without redispatch]
  K --> L[Report: JSON and Markdown]
```

| Module | Responsibility |
|---|---|
| `spec.py` | Versioned Pydantic models and cross-reference rules |
| `netpolicy.py` | Origin allowlist, address checks, DNS pinning, browser resolver rules |
| `browser.py`, `snapshot.py` | `Browser` protocol, Playwright MCP adapter, snapshot parser |
| `evidence.py` | `EvidenceAdapter` protocol; read-only REST and SQLite |
| `assertions.py` | Operations over JSON Pointers and the verdict rule |
| `incidents.py` | Category from typed results; no log or message matching |
| `journey.py` | One scenario execution |
| `remediation.py` | `RemediationAdapter` protocol; reviewed-file replacement |
| `store.py` | SQLite state machine |
| `service.py`, `report.py`, `cli.py` | Orchestration, exports, commands |

## Verdicts

- An observed HTTP status of 400 or above on an asserted response is `failed_request`.
- Otherwise any indeterminate assertion makes the run `inconclusive`.
- Otherwise any failed assertion is `functional_regression`.
- `pass` needs every assertion to pass and the journey to finish.
- A failed health check or unreachable target is `service_unavailable`.

A contract is rejected at load if it has no evidence besides the browser. A writing scenario
must also deliver a correlation id, assert on evidence looked up by it, and assert on a declared
response, so that a lost reply cannot be mistaken for a missing record.

## Operation states

```
proposed -> approved -> claimed -> succeeded | not_executed | unconfirmed
proposed | approved -> rejected | expired | invalidated
```

Every change is a compare-and-set in one SQLite database. There is no second checkpoint store to
reconcile; report files are exports that can be rebuilt. A process that dies while `claimed`
leaves a state that only `reconcile` closes, as `unconfirmed`, without dispatching again.

The approval digest covers the approval id, run, target, environment, operation, arguments,
base-file hash, artifact hash, policy version, a hash of the profile and contracts, and expiry.
The grant and plan bind a disposable instance, physical storage and managed file identity.
An external deployment revision is outside this protocol. The postimage may have a new inode.
See the [v3 operator guide](TARGET_ONBOARDING.md) for observation and retention rules.

**Why not LangGraph here:** the engine has no model step and no long-lived conversation state.
One store removes the checkpoint/ledger consistency problem. The quote-desk path uses LangGraph, and
planning uses two small graphs with a deliberate durable stop between proposal and execution.

## Trust boundary

| Control | What it does | What it does not do |
|---|---|---|
| Address checks and pinning | Refuses metadata, link-local, undeclared private ranges; HTTP evidence connects to the checked address | Does not filter by port |
| Resolver rules | Chromium can reach only allowed hosts | Another port on an allowed host is stopped by origin checks, not at the socket |
| Exact locators | No similar-looking control is chosen | Cannot use test ids or CSS selectors |
| No model | Page text cannot steer an action | Ambiguity always abstains |
| Reviewed file only | No command, shell or generated content is executed | No restart or rollback |
| Projection | Reports keep asserted REST and SQLite values | Expected and actual values are still stored |

Profiles and contracts are trusted input: whoever can edit them chooses destinations, database
files under the workspace and the artifact. Approval records an operator name but does not
authenticate it. Anyone who can write the state directory can alter stored records.
