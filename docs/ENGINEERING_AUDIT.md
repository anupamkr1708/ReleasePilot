# Engineering audit

Scope: the repository at version 1.3.0, before the configuration-driven engine was added.
Line numbers refer to that commit. Source was treated as the truth over documentation.

## Baseline

`uv sync --locked`, `npm ci --ignore-scripts`, `uv run pytest -q`: **399 passed, 1 skipped**.
A real-browser run of the `standard` and `member` journeys (Playwright MCP, Chromium, FastAPI,
SQLite; a small static server in place of Nginx) returned pass and functional regression.
Docker was not available, so container-backed recovery was not exercised in this audit.

## Data flow

```
config/scenarios.json ─┐
config/local.toml ─────┼─> workflow.py (LangGraph) ─> browser.py ─> Playwright MCP ─> quote desk
                       │        │                        └─> accessibility.py, baseline.py, model.py
                       │        ├─> core.assess ─> report
                       │        ├─> ledger.py (SQLite approval and claim)
                       │        └─> opsclient ─> devops.py (FastMCP) ─> Docker | repair.py (price.js)
                       └─> evaluation.py / replay.py
```

## Strengths worth preserving

- Verdicts come from deterministic assertions; the model only chooses among generated candidates.
- A write is claimed before it is dispatched, and a claimed action is reconciled, not repeated.
- Approval, action and verification are separate typed outcomes (`outcomes.py`).
- The Docker socket is refused to the QA process, and engine operations are a fixed set.
- The evaluation is frozen by hashes, so results can be tied to the code that produced them.

## Coupling to the bundled application

| Where | Assumption |
|---|---|
| `core.py:20-24` | Refuses any origin, Compose project or service except the local quote desk |
| `core.py:94-112` | Action values, customers and currency are `Literal` types (`member`, `standard`, `INR`) |
| `core.py:155-268` | Assertions are written around quote, estimate and customer fields |
| `core.py` (`PRICE`, `BUG`, `FIX`) | The only repair is one function in one frontend file |
| `accessibility.py:32-39, 129` | Receipt, failure and option regexes for the quote page |
| `browser.py:140-163, 430-435` | `/api/quotes`, `/api/requests`, `/api/estimate` |
| `devops.py:20-22, 101` | Compose labels and the `price.js` path |
| `workflow.py:111, 164-217, 325-337` | Scenario name selects the outcome path; `start_backend` and `price.js` are fixed |

Adding a second application meant editing each of these.

## Other findings

1. **Cross-origin redirects were not blocked (security, open in the quote-desk path).**
   `browser.py:46` relies on `--allowed-origins`. Measured with the pinned MCP server: a 302 from
   the allowed origin to another loopback address reached that server. Image and fetch requests
   were blocked. Chromium `--host-resolver-rules` blocked all of them. The new engine uses both.
   The legacy runner was not changed because `browser.py` is part of the evaluation freeze.
2. **Keyword inference in the deterministic baseline.** `baseline.py:23-32` classifies controls
   with `PREVIEW_WORDS` and `FINAL_WORDS`. It is frozen; the new engine does not use it.
3. **Vulnerable dependency.** `filelock` 3.32.7 had published advisories, including ones against
   `FileLock` on Unix. Upgraded to 4.5.0. State directories are `0700`, which limited exposure.
4. **`orjson` 3.13.0** has four advisories with no fixed release (transitive).
5. **`ledger.decide` records a decision after expiry** (`ledger.py:60-71`). `claim` still refuses,
   so nothing executes, but the record can read as approved.
6. **`ledger.finish` ignores a zero row count** (`ledger.py:89-96`) and returns the result anyway.
7. **No lint, type or dependency checks in CI.** A strict Ruff run reports about 100 findings in
   the existing files, mostly compact-statement style in tests. They were left alone.
8. **Coverage of the legacy approval path** is below a 90% branch target: `workflow.py` 60%,
   `devops.py` 44% (Docker paths), `ledger.py` 82%, `eligibility.py` 96% (branch only).

## Decision

Add a separate engine that takes all application knowledge from validated files, and leave the
quote desk's frozen path working as before. Migrating that path would invalidate its recorded
evaluation evidence, which is a choice for the project owner.
