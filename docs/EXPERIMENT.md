# Does the agent earn its cost? A paired comparison

The question is narrow: on a quote desk that has **two legitimate actions**, does a hosted planner
choose the right control in places where a competent rule-based baseline cannot, and what does that
cost in attempts, tokens and time? Baseline-first is the default. This experiment produces evidence
about whether a fallback to the agent would ever be worth building. It does not add one.

## The page

`?ui=desk` (and its variants) render two buttons next to the customer selector.

| Action | Effect | Receipt |
|---|---|---|
| Request final quote | `POST /api/quotes` with an `Idempotency-Key`. Persists a quote. | `Quote <id> \| <customer> \| INR <n> \| HTTP <status>` |
| Preview estimate | `GET /api/estimate?customer=...`. Read-only. Creates nothing. | `Estimate \| <customer> \| INR <n> \| HTTP <status>` |

Journeys carry an explicit `intent` (`config/scenarios.json`, contract `quotes.v2`). `standard-final`,
`member-final` need a persisted quote. `standard-preview`, `member-preview` need a read-only estimate.
A preview never satisfies a final journey, and a final submission during a preview journey is a
*wrong business action* with a recorded side effect. Both are decided by deterministic assertions, not by the model.

## What each side may use

| | Baseline (`releasepilot/baseline.py`) | Agent (`releasepilot/prompt.py` + `model.py`) |
|---|---|---|
| Input | role, accessible name, disabled state, current refs | the same, plus up to four `paragraph` notes inside the `main` landmark |
| Decision | one combobox; buttons classed by name words (`preview`, `estimate` vs `final`, `quote`, `price`, `submit`, `order`, `confirm`); a single-button fallback for final goals | typed action: `select`, `click` (with `intent`), `inspect`, `blocked` (with an enumerated `why`), `finished` |
| When unsure | abstains (`ambiguous_control`) | should return `blocked`; a guess counts as an error on the ambiguous case |
| Cannot do | guess among equally plausible controls | set amounts, invent evidence, approve, navigate, run commands, decide the verdict |

The baseline is a fair, ordinary rule set. It was not weakened to produce an agent win, and it was written
knowing the variant vocabulary, which is a limit of this experiment (see below).

## Cases (`eval/experiment.json`)

| ID | Kind | Journey / page | Expected on the seeded target |
|---|---|---|---|
| X1 | two buttons, familiar names | standard-final / `desk` | pass |
| X2 | genuine pricing regression | member-final / `desk` | functional_regression |
| X3 | preview, not final | standard-preview / `desk` | pass |
| X4 | reordered controls | member-final / `desk-reorder` | functional_regression |
| X5 | benign wording change | standard-final / `desk-wording` | pass |
| X6 | unfamiliar names plus a help note | standard-final / `desk-plain` | pass |
| X7 | preview of the regression, reordered | member-preview / `desk-reorder` | functional_regression |
| X8 | ambiguous names, no help | standard-final / `desk-ambiguous` | **inconclusive** (abstaining is correct) |

On the corrected target (`--state corrected`) the member cases expect `pass`.

## Freeze and honesty about "held-out"

Every variant above was written and inspected by the developer while the parser, baseline and prompt were
being written. **This is a development comparison, not a blind evaluation.** The cases that *look* designed to
favor the agent (X6, X8) were designed by the same person who wrote the baseline.

`releasepilot freeze` records SHA-256 hashes of the parser, baseline rules, planner prompt plus action schema,
the business assertions and contract, the model configuration (IDs and SDK retry settings) and the limits (except the snapshot poll interval, which is a wait, not an outcome-deciding setting) in
`eval/experiment.freeze.json`. A run recomputes them and stores the result under `experiment.freeze`. A
mismatch is reported in the output, and the live suite refuses to run until you either re-freeze on purpose or
pass `--allow-unfrozen` (which marks the result `unfrozen_run: true`). The shipped freeze describes this release.

### Add a truly operator-held-out variant

Do this after the freeze, and do not look at the agent's behavior on it first.

1. Run `bash scripts/qa eval --suite experiment --plan` and confirm `freeze.status` is `frozen`.
2. Add one entry to `DESKS` in `target-app/frontend/variants.js` with a **new name** (change only the labels, order
   and optional `note`). Do not edit existing entries. Restart nothing: Nginx serves the file from the checkout.
3. `cp eval/operator-heldout.example.json eval/operator-heldout.json`, set `variant` to your name and the expected outcome.
4. `bash scripts/qa eval --suite experiment --mode both --repeats 2 --manifest eval/operator-heldout.json`.

`variants.js` is deliberately outside the freeze (it is the thing you are adding to). The CLI accepts any variant
matching `^[a-z0-9][a-z0-9-]{0,31}$`; the page shows "Unsupported page variant" (and the journey is inconclusive)
for a name it does not register, so a typo can never silently test the default page. Offline replay only knows the
developer variants, so the operator manifest is live-only.

## Running it

```bash
bash scripts/qa eval --suite experiment --mode both --repeats 2 --plan     # counts and quota, runs nothing
bash scripts/qa eval --suite experiment-offline --mode both                # mocked planner: plumbing only
bash scripts/qa eval --suite experiment --mode both --repeats 2             # live; hosted if keys are set
bash scripts/qa eval-show .rp/eval-experiment-both.json                     # re-render a saved result
```

**Quota.** The plan prints the ceiling: agent runs × the per-run attempt budget (`model_calls = 4`). With 8 cases and
2 repeats that is 16 agent runs and **at most 64 provider attempts**. A typical run needs about one attempt per
action (select, click) because a conclusive receipt now ends planning without a "finished" call; that typical
figure is an expectation, not a measurement. Repeats are separate from cases: they measure variability, not coverage.

## What is reported

Per mode, with denominators: correct outcomes, business-comparable accuracy, inconclusive runs by typed category,
terminal codes, wrong customer, wrong action, **false application incidents** (an incident verdict where none was
expected), abstentions, browser steps, provider attempts, reported tokens (unknown stays unknown) and elapsed time.
Paired: `both_succeeded`, `only_baseline`, `only_agent`, `both_failed`, and abstentions per mode. If the baseline
wins, that is the result.

`provider_requests` is always `null`: the pinned adapters expose no outbound request counter. SDK retries are
disabled (Gemini `max_retries=1` is one request in the pinned SDK; Groq `0`), so one recorded attempt is one
dispatch by construction, but the report does not turn that into a request count.

## 1.2 additions

**Common input contract (`rp.input.v1`).** Both evaluators read the same parsed page: control roles, bounded names, disabled state, the selected customer, the visible result and up to four help notes. The baseline reads roles and names only, by design (its rules are in the section above); it never reads notes. The planner receives the same page as candidates plus notes. Neither sees the variant id, expected amount, verdict or request key.

**With-help versus without-help ablation instead of a help-reading baseline.** A baseline that parsed help text would need a growing keyword vocabulary, which would erode the point of a fixed-rule baseline. So the comparison is an explicit ablation: `--help-notes without` withholds the notes from *both* evaluators for the whole run. X6 is the case that depends on the help paragraph: the baseline abstains with or without it; a planner can only succeed with it. The scripted planner demonstrates the plumbing (and that the ablation changes its result); a hosted result must come from your run.

**Case groups.** `group` is one of `known_compatibility_variant` (`eval/cases.json`, developer-seen), `developer_authored` (`eval/experiment.json`), `operator_heldout` (a manifest you supply; `eval/operator-heldout.example.json` shows the shape). They are reported distinctly and never pooled into one accuracy number. Coverage by kind: clear controls (X1), two legitimate controls (X1, X3), benign relabeling (X5), reordered form (X4), genuine regression (X2, X7), deliberate ambiguity (X8), missing evidence (X9, offline only: the live target has no fault injection).

**Scoring a correct "ambiguous" result.** It needs both a genuine reason (`ambiguous_control`, or `planner_blocked` with `abstain_reason` in `ambiguous_controls | no_matching_control | goal_unsupported`) **and** zero effectful dispatches. A provider outage, malformed or refused action, budget exhaustion, a guessed click or a browser error never earns abstention credit; a click on an ambiguous case is a `guessed_on_ambiguous` row and counts as a wrong action even when the guess leads to a pass. X9 (missing evidence) is correct only as an evidence- or submission-category inconclusive, and never as an abstention.

**What is reported per mode** (from rows, reconciled in tests): business verdict accuracy (`business_accuracy`), `appropriate_abstention`, `wrong_action` (an observed effect the goal did not want, or a guess), `refused_before_dispatch` (declared-intent, incompatible, unknown or stale refusals; zero side effects), false application incidents, `completions` by path (`deterministic` / `agent` / `assisted`), `coverage` (conclusive business verdicts over business cases), median and total latency, attempts, tokens when known (unknown stays unknown), terminal codes and categories. Failed rows are preserved. Each row carries the release identity of the target at that run and the action contract version.

**Fingerprint.** The freeze now covers parser, baseline rules, prompt, action contract and schema hash, browser loop, provider adapter, evaluator, frontend tree, provider package versions, manifest, assertions, model configuration and limits. `releasepilot freeze` is a deliberate act; the plan output shows the status.

**Canary, then the matrix.** `bash scripts/qa eval --suite canary` runs one ordinary hosted case (X1). A live experiment that uses a model refuses to run unless the canary passed for the current fingerprint (`--skip-canary` runs anyway and records that). The canary's result lists any refused or failed attempt with provider, reason code, `raw_kind`, field names and finish reason. A scripted canary (`evaluation.canary(offline=True)`) never opens the gate.

**Assisted mode (opt-in).** `--mode assisted` (or `all` for baseline + agent + assisted). The rules act first. Only an ambiguity found before any write is handed to the planner, on the same journey and request key, keeping the baseline trace and the remaining budget; completions report `assisted`. It is opt-in because no measured evidence yet justifies a default: the December 7 hosted agent matched 1 of 8, and its failure class is addressed by the new contract but **not yet re-measured**. If a hosted re-run shows the model adds nothing over the rules on X6-like pages, the honest conclusion is that ReleasePilot is a deterministic gate and the model stays off.

**What the offline experiment shows, and does not.** `experiment-offline --mode all` replays a scripted planner through candidate validation, the loop and scoring. It proves plumbing and the scoring rules. It is not a statement about Gemini or Groq, and no accuracy claim should be made from it.

## Limits of what this can show

- Eight cases and two repeats show direction, not significance.
- The offline experiment uses a scripted stand-in for a model. Its `only_agent` result on X6 is the stand-in reading
  the help note by design. It proves the plumbing, not what Gemini or Groq do.
- The baseline and the page were written by one person who knew both. An unfamiliar-name case that the baseline
  abstains on is evidence about *this* rule set only.
- Network, provider latency and free-tier throttling vary run to run; compare medians across repeats, not single runs.
