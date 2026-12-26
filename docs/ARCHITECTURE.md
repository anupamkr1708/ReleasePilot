# Architecture

The repository has two execution paths.

| Path | Entry | Used for |
|---|---|---|
| Quote-desk workflow | `releasepilot run` | The bundled demo, its LangGraph approval interrupt, model planners and frozen evaluation |
| Configuration-driven engine | `releasepilot target` | Managed disposable fixtures and declared SQLite observations |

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
One store removes the checkpoint/ledger consistency problem. The quote-desk path still uses
LangGraph.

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
