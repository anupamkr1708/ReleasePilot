# Trust boundary and remaining uncertainty

ReleasePilot is a **single-trusted-operator local workbench** (one person, one WSL2 machine). It is not
multi-tenant and makes no production-readiness claim. This page states what that design protects, what it does
not, and which crash windows still leave a write uncertain.

## Who is trusted

| Party | Trusted to | Not trusted to |
|---|---|---|
| The operator | edit the repo, `.rp/` state, the approval SQLite database, `.env`, and run the broker | n/a. Anyone with write access to those can forge an approval; nothing here authenticates a second user. |
| The target page and API | nothing. Page text, names, notes and API payloads are untrusted data. | |
| The hosted model (optional) | choose one typed action from the projected controls | set amounts, invent evidence, approve, navigate, run commands, reach Docker, decide the verdict |
| The browser process | render the page | reach the Docker socket (the launcher drops groups; the browser refuses a writable engine socket) |

## Safeguards that stayed intact in 1.1 (each still has a test)

- One SQLite-backed LangGraph checkpoint thread per run; approval bound to run, action and target identity.
- Rejection performs no write. Repeated approval does not repeat a completed action.
- The broker independently checks container identity and Compose labels before any start.
- Unknown source changes prevent the predefined display repair; there is no model-authored hotfix.
- Local reports survive publication failure; publication is explicit and off by default.

## What 1.1 added, checked against those safeguards

| Addition | Could it bypass a safeguard? | Why not |
|---|---|---|
| `verify` command | It runs without a fresh approval. | It cannot reach the engine: it only reruns the browser journey. It refuses runs without an approved remediation, and tests assert broker dispatches stay at one. It does create a quote in the demo app, like any journey. |
| `intent` and `why` fields on actions | A model could smuggle text or URLs. | Both are closed enums. Extra fields (`url`, `command`) fail schema validation (tested). |
| Request key in the page URL | The model could set it. | The model never sees the URL or key; only runner code navigates. The key is minted outside the model. |
| `GET /api/requests/{key}` | It could disclose another customer's quote. | It returns the quote bound to a 128-bit unguessable key the caller already holds. A key reused with different data gets 409 with no stored data. |
| Free-form `--variant` | URL injection. | Validated against `^[a-z0-9][a-z0-9-]{0,31}$` (tested). |
| Accessible names no longer limited to a word list | Prompt injection through a button label. | Names are length-limited (80), scoped to `main`, counted (12), and the planner's action space is typed. Page text can mislead a choice; it cannot widen what an action can do. A misled click can at worst create or preview a demo quote, and wrong actions are detected by evidence, not by the model. |
| `scripts/measure.py` | It uses Docker. | It is an operator tool run outside the QA launcher, never invoked by the browser or model. |

## Duplicate-side-effect protection: what is observed

**Quote submission.** A key reused for the same data returns the same quote, enforced by SQLite (a transaction plus a
primary key), including under concurrent requests. The runner reconciles read-only (snapshot, then lookup by key) after
any click whose reply is untrustworthy, and clicks again only after proving the write did not persist or after
confirming it did (a replay is the same quote). If persistence cannot be determined it stops and reports
`submission_unknown`. Tests drive the real FastAPI and SQLite for these cases.

**Service start.** At most one dispatch per run (ledger `dispatches`), identity and labels rechecked before the start.

## Crash and ambiguity windows that remain

| Window | What happens | What is reported |
|---|---|---|
| Ledger claim committed, process dies before the Docker command | Service still stopped. A later look sees "claimed, still stopped" and does **not** write again. | `unconfirmed_previous_attempt` → `remediation_unconfirmed` |
| Docker command ran, process dies (or reply is lost) before the ledger records it | A later look sees "running". Whether our command caused that cannot be known. | `unconfirmed` (reply lost) or `already_satisfied` (a later process). Never `succeeded`. Present health may show as `recovered_unattributed` or `customer_health: healthy`. |
| SQLite commit and Docker are separate systems | There is no distributed transaction. The design makes the ambiguity visible rather than eliminating it. | as above |
| Browser click dispatched, reply lost, backend unreachable for the check | Persistence unknown. No second click. | `submission_unknown` |
| Journey killed between POST and any reconcile | An orphan quote row exists with no report. | Harmless demo data; the next journey uses a new key |
| Display patch: crash between claim and file replace | Source is checked again on reconcile; a changed file blocks the patch. | preserved changed source; `not_executed` or unconfirmed |
| Another process edits the checkout during a run | Release fingerprint no longer matches. | repair refused, `not_executed` |
| Two operators or two checkouts | Not supported. Compose project name, ports and working-directory label checks reject a second checkout. | n/a |

## Things worth knowing

- The request key appears in `report.json`, the page URL (so also Nginx access logs) and the app's key table. It is a
  low-value capability for reading one demo quote, not a secret to protect.
- Hosted providers receive projected control names and notes from the page. Do not point a hosted run at a page with data
  you would not send to those providers.
- Everything above assumes the operator's account and files are not hostile.


## 1.3 additions and residual risks

- **Single-user local threat model.** Unchanged: one operator, loopback bindings, a Docker socket that is host-equivalent, and local processes with write access to the checkout or `.rp/` can tamper with the deployment. Nothing in 1.3 defends against that user.
- **Verification eligibility** (`releasepilot/eligibility.py`) reads the checkpoint, the approvals ledger and the report. A refusal writes nothing and never reaches the browser or the broker. It narrows what `verify` accepts; it is not an authorization system.
- **Backup helper.** The copy container is network-less, mounts the volume read-only and holds only CHOWN and DAC_OVERRIDE. Those capabilities are needed to write into your private staging directory and hand the three named files back; they are scoped to that bind mount. The staged copy is private and removed. This is verified by offline tests with a simulated engine; **real-Docker behaviour is pending acceptance on WSL.**
- **Residual crash windows (unchanged).** SQLite and Docker commit independently: a process that dies after the ledger claim but before the engine call is reported `unconfirmed` (never retried); one that dies after the engine call but before the acknowledgement is reported `recovered_unattributed` or `unconfirmed` depending on what a read-only look can show. There is no exactly-once guarantee for external execution.
- **Backup window.** Writes made after the stack is stopped and before the copy cannot exist; writes made before the stop are in the volume. A power loss during the copy leaves the volume intact and no backup file.
