# P3.1 • Semantic evaluation and provider accounting

This optional offline experiment asks whether language assistance improves verified outcomes beyond typed optimization. The primary comparison C versus B is unmeasured. No live command exists. The exposed material is a development set, unsuitable for a blind evaluation.

## Commands

Run these from a reconstructed source root with the locked Python environment. The first three read local files only. The offline batch requires the pinned browser, an unused output directory and permission to run disposable synthetic fixtures. It runs sequentially.

```sh
.venv/bin/python -m scripts.p31_run --demo
.venv/bin/python -m scripts.p31_run --dry-run
.venv/bin/python -m scripts.p31_run --review-example
.venv/bin/python -m scripts.p31_run --offline "$HOME/p31-development"
.venv/bin/python -m scripts.p3_evaluate --dry-run
```

The demo uses category selection for displaying examples only. No category, scoring key, case ID, fault or authorization flag enters the planning decision. The runner has no provider flag. The historical P3 library retains its original interface. Do not use its standalone GroqAdvisor as the P3.1 operator workflow.

## Architecture and authority

```text
Reviewed profile + public cards + typed goal
                    |
                 P3 preview StateGraph
                    |--- A exact identification
                    |--- B same eligibility + typed priority
                    |--- C B + adviser only on unresolved multiple choices
                    |              |
                    |     independent public input review
                    |     live gate CLOSED / isolated controlled tests
                    |     reserve -> intent -> projected reply -> account
                    |     validated repair at most once, fresh aliases
                    v
           proposal / clarify / abstain            No authority here
===================== separate operator decision ====================
       A/B synthetic scope only -> reject or confirm proposal pin
          Generation.authorize + Desk.approve + Desk.execute
                         |
              Service.verify and engine Store
       preconditions -> single-use dispatch -> hosted exchange
                         |
        deterministic evidence + independent SQLite observation
                         |
       Desk.observe -> original journal and read-only reconciliation
======================= completed trials only =======================
       result schedule + separately decoded labels -> paired scorer
```

The additive modules preserve every historical planner, application, test and engine file. `scripts.p31_protocol.check` chains the historical digest and the P3.1 file set. The new freeze covers the dataset, group map, labels, scorer, adapters, configuration, schedule, engine, provider factory, dependency locks and resource sampler. The parent tree protects the rest. The P3 freeze in turn binds `planning.provider.SYSTEM`, the prompt serializer, `planning.graph.preview`, source catalogs, scenarios, fixtures, scorer and historical harness. Hash checks read label bytes for integrity. Only the post-run scorer interprets their contents.

`scripts.p31_run.select` delegates to the original `preview`. `graph.candidates` enforces target, operation, effect and typed facts. Whole descriptions and unique fact matches bypass the model. Typed priorities are lexicographic. A single remaining option with unresolved prose still requires clarification. A fact filter does not prove the remaining option satisfies a new natural-language condition. Ties and missing information ask for input. The model can rank only current aliases. P3's deterministic parser handles structured responses. No text matching, label-based choice, custom browser step or new business rule is added.

## Experimental design

`rp.semantic.dev.v1` contains 36 cases in 34 objective groups. There are 18 cases per domain and two paraphrase pairs. The factories create a print archive and a training roster. Each has two reviewed choices. Their actual inputs, assertions and write contracts are unchanged. The new public fact `batch=1` describes both single-item operations and supplies a genuine tie. Several rows reverse the order of the public cards. P3 canonicalizes eligible IDs, so this tests order stability without claiming a provider position-bias study.

Per domain there is one exact fact, one literal description, two numeric priorities, one near neighbour and its paraphrase, one negation, one implicit preference, one irrelevant-context request, one ambiguous request, one unsupported prose request, one missing request, one contradictory pair of facts, one impossible fact, one singleton with unresolved prose, one withheld approval, one adverse transaction and one tie. The adverse controls are a missing receipt and duplicate attendance. Separate tests cover stale aliases, interrupted accounting, outage, wrong intentions, grant reuse and cancellation. There are no private holdouts, human timing observations or language performance claims.

A uses P3's exact arm. B uses its graph without an adviser. C shares B's deterministic routing with a bounded adviser at genuine uncertainty. The seeded permutations of A, B and C balance order. The frozen schedule retains 36 explicit unrun C slots. Only A and B can enter the synthetic authorizer. Controlled C and outage checks exercise the real preview separately. They cannot populate the live arm. A future reviewed provider process must export a proposal for independent review without access to grants. The current scorer rejects any live record in the offline batch. Its paired calculation accepts arbitrary complete pairs for future independent scoring.

Historical `p3_evaluate.trial` uses a row-specific `allow` list before authorization. That control can reveal support if reused as a label or hide poor proposals when only executed rows are counted. The new experiment reviews both approved synthetic choices as a set for each local generation. The withheld control forbids both. A proposal remains scored even when withheld. No selection is inferred from what the operator permits. A schema-valid choice can still misunderstand a goal. A passing transaction for the wrong choice is a planning failure.

Each trial reuses `p3_evaluate.fixture` with a new temporary directory, live generation, service, browser context when needed and journal. The catalog is compiled against the actual profile. `Desk.register` binds the goal and proposal. `Generation.authorize` issues a fresh 60-second engine permission. `Desk.approve` revalidates it separately from proposal selection. `Desk.execute` reserves the continuation before `Service.verify`. The engine checks binding, preconditions and storage and retains `Store.prepare/dispatch/finish`, `paired.drive`, the fixed worker and admission checks. No preview issues a grant. Denial causes no navigation. Human remediation is unaffected.

`p3_evaluate.physical` reads the original token, ticket, course or edition, state and attendance linkage. It checks application data independently of the model and scorer. The harness compares raw rows locally before and after `Desk.observe`, which follows the bound journal entry through `Service.reconcile_business`. Only aggregate counts and verdicts leave the workspace. A lost acknowledgement stays inconclusive even if a row exists. The measured primary and attendance counts represent observable persisted rows. They cannot detect an unlogged transient mutation. After a possible write, inspect the journal and observe the original operation. Never rerun the proposal on that instance.

## Scoring and failure semantics

The runner atomically saves `batch.json` before trials and before and after every slot. A crash leaves an incomplete or unrun entry. Use a fresh directory for an independent batch. There is no automatic resumption. The manifest, freeze, repeat, slot identity, control, group, ordering and typed measurements are validated before publication. Empty, incomplete, duplicate, foreign and missing schedules fail the complete comparison. `score.json` contains offline results and null live metrics. Review command exit and safety gates even when a result file exists.

A correct decision is an exact eligible choice, a justified refusal or an appropriate clarification. Outages never count as justified refusals. Healthy completion requires the right choice, expected healthy task, a pass, independent physical agreement and one attempt and admission. A detected regression separately requires the intended choice, engine regression, linked discrepancy and wrong attendance count. The composite business outcome credits verified healthy completion or detected regression. Ties can be two failures. A group win uses the sign of its mean row-level difference. Each group has equal weight. No significance estimate is justified. Rates are null on zero denominators. Nearest-rank p95 is reported only for 20 or more measurements. Phase timing excludes human wait and sums repeated node durations within a row.

## Provider review and crash handling

`scripts.p31_review.prepare` binds a frozen eligible slot, actual catalog and reviewed public projection. A reviewer checks the content of each public field and static instruction. The permit binds the experiment, freeze, slot, repeat, goal and catalog digest, both prompt forms with placeholder aliases, SDK versions, locked model, output mode, zero retries, temperature, per-row and aggregate limits. Actual aliases are fresh, unique and checked against the canonical offered cards. Public classification remains a human duty. A digest cannot certify that public prose is safe.

`releasepilot.semantic.boundary.controlled` accepts only trusted test code as a transport double. Its adviser checks approval, live local contract, envelope and shared monotonic deadline before sending. It commits a reservation and each dispatch intent before invoking the double. Missing or invalid usage stops before P3 can receive malformed text and request a repair. A known malformed response with positive measured usage may receive one correction. Stale choices, cancellation, quota errors, timeout or an uncertain send have no automatic retry. Pending accounting blocks subsequent work. The invitation to correct carries no raw earlier message. No raw message, alias list, credential, grant or provider reply is stored in the ledger.

`Ledger.provision` is an exclusive setup operation in a trusted private directory. One SQLite book is bound to a frozen roster and budget. Slot identity within that book fixes experiment, freeze, row and repeat one. A new alias, process or run name supplies no new slot. BEGIN IMMEDIATE serializes whole-row reservation, intent and acknowledgement. Unused repair capacity is conservatively retained. A crash after reservation, during dispatch or while awaiting acknowledgement blocks the book. Inspect `audit()` and reconcile against an independently authorized record before any further decision. Manual `retire` preserves the uncertainty and permanently stops this book. It never refunds or reissues. There is no exactly-once delivery guarantee. The trusted operator must protect the canonical root from deletion, alternate roots, rollback or privileged replacement. Local storage cannot enforce an account-wide monetary limit.

`request_live` refuses even a matching owner digest. The existing Groq factory disables SDK retries and the original adapter requests JSON, 192 output tokens and no tools. It exposes only aggregate usage. The candidate does not establish verified billing enforcement, reliable per-call usage or an isolated credential and callback environment. No new transport is connected. A future integration requires independent account controls, a fixed protected ledger, fresh approval, a process with environment and endpoint restrictions, verified usage and testing of the exact locked adapter. No live client, connectivity probe or paid fallback is part of this workflow.
