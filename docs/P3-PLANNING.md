# P3 • Reviewed business planning

This opt-in library runs from a source checkout with its locked Python environment. From the root, use the following commands. The first three only read local material.

```sh
.venv/bin/python -m releasepilot.planning demo
.venv/bin/python -m releasepilot.planning schemas
.venv/bin/python -m scripts.p3_evaluate --dry-run
```

The demo uses the real inventory profile with `docs/p3-inventory.json`. It prefers the reservation with fewer units, asks which reservation is intended when preference is missing and refuses 99 units. No grant or browser is involved. The exported schema is checked against `docs/planning-schemas.json`.

## Authority and data flow

```text
Trusted reviewer ──> local profile + contracts + public cards ──> independent catalog pin
                                        │
Scoped Goal ──> preview StateGraph ──> intake and exact eligibility
                                        ├─ exact or typed optimum ──────────────┐
                                        ├─ unresolved ─> one clarification     │
                                        ├─ refusal ─> end                       │
                                        └─ optional public projection           │
                                             │                                  │
                                    untrusted language model                    │
                                             │                                  │
                                 strict parse and alias checks ─────────────────┤
                                             └─ at most one schema repair       │
                                                                                v
                                                                Proposal for review
============================== explicit operator boundary ==========================
Reviewer checks original contract, arguments, expected effect and exact proposal pin
   ├─ reject ─> closed
   └─ existing operator issues single-use grant ─> Desk.approve
                  │
      execute StateGraph ─> check journal and reserve once ─> Service.verify
                                                               │
                            Store.prepare / dispatch / finish + fixed v1 or v2 journey
                                                               │
                        report <── deterministic evidence references and verdict
After reservation ──> Desk.observe ──> journal lookup ──> reconcile_business only
```

## Reviewer workflow

The trust boundary is the local operator account. Run trusted code, a reviewed factory and a private state directory. A party able to replace Python, mutate the engine journal or invoke the operator API directly is already privileged. Never use a model or an untrusted application as that operator. The graph receives no shell, browser, arbitrary tool or policy interface. The two compiled graphs have a deliberate durable stop between them. Neither graph checkpoints a provider reply, browser, grant, generation or business record.

1. Inspect `engine.spec.load(path)`, including every referenced contract. Author a strict `Scope` with one local target, operation, effect and one to eight reviewed cards. A card contains public text and one to eight comparable string or integer facts. The reviewer warrants their meaning and public classification. Check all free text for secrets and hidden expectations. Syntax limits alone cannot do this. Where names coincide with inputs or rendered mutation fields the compiler checks equality. Other annotations such as an advertised fee are reviewer claims. They never populate a step. Review the source of every annotation before accepting a pin.
2. Use `compile_catalog(load(path), scope)` and independently preserve `catalog.pin`. It covers the public projections, version, instance, full contract digest, each scenario and digests of inputs and rendered payload templates with the correlation slot reserved. The real correlation key belongs to the engine grant. Reload the same files on resume. Reordering changes the pin and requires review.
3. Validate `Goal` from public data. Use its typed fields for all mandatory constraints. An objective is advisory language. It cannot enforce an omitted restriction. Do not send a prose-only hard constraint to execution without confirming the actual proposed values. Select one form among scenario ID, a whole operation description or paraphrase, and up to three numeric preferences. Hard facts filter in every form. Exact IDs, exact descriptions and unique fact matches bypass the adviser. Priorities apply lexicographically. Ties ask for clarification. Missing intent and a lone candidate with unresolved prose do too. Structured contradictions fail closed. Free-text contradictions can still fool a model, so a language proposal always requires review.
4. Call `preview` with the independent review digest. No adviser is the offline default. The exact control uses the same intake, constraints, reviewed contracts, review and execution. It requires explicit identification by ID, full description or unique facts. It asks on remaining alternatives. The optional graph adds priority optimization and semantic selection. There is no attempt to repurpose the frozen quote-desk control chooser as a business planner.
5. If asked, show the operator the returned question and the full reviewed candidate facts. A single `answer=(first_plan, chosen_id)` may re-enter preview with the same request, review and limits. Time spent waiting for the human is excluded. The operator can always stop. Never feed the question to another model automatically.
6. Register only the returned reviewable plan. The operator independently compares the plan and original source with the goal, checks the proposed arguments, policy and assertions, and confirms the specific proposal digest. Reject via `desk.reject(pin)` or explicitly approve. A pending review confers no permission. Approval ends at the grant expiry. After rejection discard any separately issued grant and retire its generation. P3 rejection cannot revoke credentials held outside P3. Only operate on synthetic local state under this procedure.

The following library sequence assumes a trusted host has already supplied the reviewed application, live owner, service and paths. Variables named `reviewed_…` come from the human review step. The callable example for disposable systems is `scripts.p3_evaluate.trial`.

```python
from releasepilot.engine.spec import load
from releasepilot.planning.contracts import Goal, Scope, compile_catalog
from releasepilot.planning.graph import preview
from releasepilot.planning.execution import Desk

catalog = compile_catalog(load(path), Scope.model_validate_json(public_scope))
goal = Goal.model_validate_json(public_request)
plan = await preview(path, catalog, goal, review=reviewed_catalog)
if plan.status == "review":
    desk = Desk(service)
    pin = desk.register(path, catalog, goal, plan, review=reviewed_catalog)
    # Stop here for an independent operator decision.
```

Only the trusted operator continues. In a v2 session the same live generation and original Store object must still exist.

```python
p = plan.proposal
if reviewed_proposal != p.pin:
    raise ValueError("renew review")
gid = owner.authorize(service.store, path, p.scenario, review=catalog.contract, ttl=60)
refs = dict(confirmed=reviewed_proposal, grant_id=gid, owner=owner)
desk.approve(path, catalog, goal, p, **refs)
result = await Desk(service).execute(path, catalog, goal, p, **refs)
```

## Bounds and failure handling

`contracts.py` defines frozen Pydantic schemas. `graph.py` uses a typed routing state and typed events. The default active planning budget is 12 seconds, 10 transitions and two adviser calls. Hard limits are 30 seconds, 12 transitions and two calls. There is a separate recursion fuse. One malformed response can receive one schema correction within the same clock. Every attempt receives fresh request-scoped aliases. Duplicate fields, invalid rankings and unsupported shapes cannot become proposals. Unknown or stale aliases terminate immediately. Internal node cancellation surfaces as LangGraph NodeCancelledError. Caller cancellation propagates. A timeout or outage cannot become a successful decision. These cooperative deadlines assume responsive local I/O and cancellable adapters. OS stalls and cleanup can extend wall time. Use an external process deadline for experiments.

`provider.py` routes only an explicitly constructed GroqAdvisor to the locked `model.client("groq")`, configured in `config/local.toml`. The old `model._ask` accepts a different control contract. P3 binds JSON object output, 192 output tokens and no tools. The frozen Groq SDK factory disables retries. The 4096-byte public data envelope includes objective, reviewed descriptions and facts, ephemeral aliases and a repair flag. Only eligible alternatives are sent. Target profiles, scenario IDs, private assertions, raw prompt logs, secrets, source records and evaluation labels are excluded. Live use requires separate operator approval of `public_pin(catalog, goal)` and the actual output projection. Provider tracing is disabled in the graph. Use a clean process without external callbacks, proxies or endpoint overrides. Unknown usage or charge is null. No secondary model or paid fallback is configured.

`execution.py` stores request and proposal digests, the operation reference, a bounded event trace, costs and a compact outcome in a private `planning.sqlite` beside the engine database. A unique request cannot acquire multiple review records in the same desk. The approval and the four-node continuation both recheck the current contract, identity, workspace, effect, grant, time and owner. A committed compare-and-set from approved to started precedes the single call into the original verifier. The continuation has a six-step recursion fuse and 125-second outer timeout around the engine's own command, journey and cleanup budgets. There is no retry or planning edge. Protect the sidecar like the journal. It is a local veto and audit aid. It is outside the existing engine backup format and cannot restore execution authority.

| Interruption | Operator action |
|---|---|
| Review or approval only | Re-present all trusted references. An absent owner, changed file, expired permission, wrong grant or changed storage requires renewed review. |
| Started with no bound run | Stop. Inspect the journal and operator lifecycle manually. P3 will refuse automatic retry even if the reservation preceded the write. |
| Bound, interrupted, cancelled or lost acknowledgement | Use `Desk(service).observe(pin)`. It looks up the bound operation and delegates to `Service.reconcile_business`. Active owners, absent evidence or retired records can prevent a conclusive observation. Never submit again. |
| Missing sidecar or restored state | Inspect the original engine journal and archived history. No inference of fresh permission. Do not recreate an old decision or replan the same operation. |

The viewer preserves historical verdict, dispatch state and original verification separately. An assertion is linked by its stable reference and an evidence ID present in that report for that evidence source. Missing or indeterminate links are gaps. The hypothesis list stays empty. No causal model can upgrade a verdict. No future success establishes historical repair. The human remediation proposal and approval path remains entirely separate.

## Existing entry points retained

- `releasepilot/workflow.py` builds the legacy graph in `build` and resumes via `invoke` with SQLite checkpoints, file locking and the human gate. `baseline.choose` selects quote-page controls. `freeze.components` and `freeze.check` protect the historical experiment. P3 adds no route to that workflow.
- `python -m releasepilot.cli target validate PROFILE` and `python -m releasepilot.cli target verify PROFILE SCENARIO --grant ID` remain the v3 CLI paths. V1 uses operator-issued permission such as `targets.harness.Running.authorize` and `engine.browser.PlaywrightBrowser.open` with the MCP tool contract. The P3 library passes the grant to `Service.verify` with no generation for v1.
- V2 is a Python API. `engine.hosted.host` constructs a fresh operator generation from reviewed code. `Generation.authorize/check` tie it to the instance, store and storage. `paired.drive` and `paired.cjs` perform the fixed browser steps and collect the submitted exchange. `Generation._admit` and `corroborate` constrain the write and evidence. No URL attachment, generated click plan or new v2 CLI was added.
- `engine.permissions.Grant.compile/validate_binding`, `Store.issue/prepare/dispatch/finish`, `Service.verify` and `original.assess` retain responsibility for durable authority, preconditions, dispatch, deterministic evidence and original-operation verification. The graph cannot request remediation.

## Development evaluation

`eval/p3/freeze.json` pins cases, labels, public cards, fixture templates, planner, host fixture code, harness and scorer. The parent tree pins the rest of the engine and locks. Each arm gets a fresh workspace and local instance. Only the generated origin and identity are substituted before compiling the catalog. Source order is reversed in selected rows. Both arms use the same constraints, 12-second planning budget, 22-second journey and 60-second grants. The synthetic test operator separately permits both reviewed choices on supported rows only. Neither permits nor labels enter planner input. A mistaken allowed choice can therefore be scored wrong. The static allowlists authorize only this experiment. Do not reuse them in a real operator flow.

Run `.venv/bin/python -m scripts.p3_evaluate --out "$HOME/p3-result.json"` with a new output path and the locked browser installed. One worker runs sequentially. The harness checks input hashes before and after, inspects physical records, checks for mutations during observation and only then decodes labels in the scoring step. It records planning and individual phase latencies, attempts, admissions, physical correctness, extra rows and original outcomes separately. A missing acknowledgement remains inconclusive even if the row exists. A duplicate attendance row can yield a correctly detected regression. Failed calls earn no success. Control rows test protocol safety and count as neutral pairs. Grouped comparisons use the sign of each objective's mean paired difference. All rows are development material. Do not infer live accuracy or statistical significance.
