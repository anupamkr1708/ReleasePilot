# The hosted action boundary (1.2)

What failed on 7 December, what was reproduced, what is still a hypothesis, and what changed. Evidence is labelled:
**reproduced** (a host test or script shows it), **read** (visible in the code or the saved reports), **hypothesis** (not yet shown).

## The two signatures

| Run | Saved terminal | Dispatches | Meaning in 1.1 |
|---|---|---|---|
| X6 `808c5ed8` agent | `invalid_action` / control / `unexpected_intent` | 0 | `core.validate()` refused the planner's *first* recorded action |
| Pricing verification `4a5aa3dc` | `wrong_business_action` / wrong_action / `declared_intent_mismatch` | 0 | the planner's click declared an intent that differs from the goal |

Both are refusals **before** any browser side effect. The saved reports contain no step with a click.

## What was reproduced (offline, no keys)

`scripts/repro_hosted_boundary.py --root <1.1 checkout>` runs the 1.1 code's own schema binding, structured-output parser, validation and journey loop with only the provider network call replaced by a Gemini-shaped JSON answer:

* an action `{"kind":"select", ..., "intent":"final_quote"}` reproduces **exactly** `invalid_action / control / unexpected_intent / 0 dispatches`;
* a click declaring `intent: preview` on a final-quote goal reproduces **exactly** `wrong_business_action / wrong_action / declared_intent_mismatch / 0 dispatches`.

So these are the real code paths that produced the saved codes. They show what *can* produce them. They do **not** show that Gemini sent those exact fields.

## Causes, as findings and hypotheses

1. **(read, reproduced) The 1.1 wire contract could not express its own rules.** The model was asked for the executor's `Action`: five kinds and six optional fields, where `intent` is legal only on a click, `value` only on a select, `why` only on a blocked action. The schema is a flat object with nullable fields, so a structurally valid answer can be semantically illegal, and trusted code refused it. Both pinned adapters send that schema as-is (Gemini as `response_json_schema`, Groq as a forced function call), including `anyOf: [..., null]`, `pattern` and `additionalProperties: false`.
2. **(read) A refused *claim* was reported as a wrong *action*.** `declared_intent_mismatch` happens before dispatch, yet 1.1 gave it `wrong_business_action` (category `wrong_action`). That inflated the "wrong action" signal and hid that nothing had happened. 1.2 reports it as `declared_intent_mismatch`, category `control`, and counts a wrong action only when the app *observed* an effect the goal did not want.
3. **(read) The offline mock bypassed the provider shape.** 1.1's `MockModel` returned an internal `Action` object directly, with `intent` set only on clicks. A mock that cannot emit an incompatible field combination cannot catch one, which is why "mock-only X6 success" was evidence about the harness only. In 1.2 the scripted planner answers through the same three-field wire model a real adapter parses, and tests drive the real pinned adapters with sanitized provider-shaped answers.
4. **(read) One refusal ended a decision with no recourse, and a schema failure could be blamed on the provider.** All providers failing for output reasons ended as `model_providers_unavailable` / `provider_unavailable`.
5. **(hypothesis, not established) Which field combination Gemini actually emitted** in X6, and why the model declared `preview` in the pricing verification when the QA stage, with the same prompt, chose correctly twice. Sampling is not pinned for this model (the adapter discards temperature), so run-to-run variation is expected. The saved reports hold the answer: see "Evidence still wanted".
6. **(hypothesis) The remaining four `control` rows and the `provider` row** in the eight-case comparison. Only three runs were shown. Cause 1 predicts that many `control` rows are the same class; that is a prediction, not a result.

## Diagnosing a saved run

```bash
.venv/bin/python scripts/inspect_run.py --labels RUN_ID
```

For a 1.1 report it prints each recorded `choice` (kind, value, intent, why; never the element reference), flags fields that do not belong to their kind (for example an intent on a select), lists the control names and help notes the model saw, and shows the terminal code. 1.2 reports add the provider attempts with safe field names only. The rejected raw provider output is not stored.

## The 1.2 contract (`rp.action.v2`)

The model's job is to choose from a list trusted code built from the *current* observation.

```
choice  one candidate id offered for THIS snapshot (s<epoch>c<n>), or inspect, or abstain
effect  saves_quote | estimate_only | none     what the model believes a chosen click does
reason  ambiguous_controls | no_matching_control | goal_unsupported | none      only for abstain
```

* The schema is three required strings. Pinned by a test: only `type`, `properties`, `required`, `enum`, `description`, `title`. No `anyOf`, `pattern`, `default` or `additionalProperties`.
* Candidates come from the bounded accessibility observation and the declared journey. The select candidate's value is the journey's customer: the model cannot choose a different tier. Buttons are offered only after the declared customer is selected.
* Playwright element references never reach the model. Ids are scoped to a snapshot: an id from an earlier snapshot is `stale_candidate`, an id never offered is `unknown_candidate`.
* Control names and help notes are passed as untrusted data (`untrusted_page_notes`). Prompt text is frozen; its hash is part of the freeze.
* Fields that do not apply to the chosen action (an `effect` on a select, a `reason` on a click) are **ignored and recorded** (`normalized`), not refused. This is the direct fix for `unexpected_intent`.
* **Declared versus observed.** A click must declare its effect. A declaration that differs from the goal is refused *before dispatch* (`declared_intent_mismatch`). After any click, `effect.observed` (`quote_persisted` / `estimate_shown` / `none` / `unknown`) is derived from the network and the keyed lookup, and `effect.consistent` compares the two. They are never merged.
* **Intent that cannot be established.** The model is told to prefer `abstain` (reason `ambiguous_controls`) when names and notes do not settle it, and may choose `inspect` for a read-only refresh. A click on a preview goal is the only action whose wrong choice has a side effect; the declared-effect gate applies before it.

### Failure taxonomy (one code each)

| Code | Category | Meaning | Dispatched? |
|---|---|---|---|
| `provider_timeout`, `provider_unavailable` | provider | transport; `error_code` is an HTTP status or exception class, never a message | no |
| `provider_missing_output` | provider_output | nothing parsed and no tool arguments or JSON | no |
| `provider_schema_invalid` | provider_output | something arrived and failed the wire schema; `raw_kind`, `output_fields`, `finish_reason` recorded | no |
| `unknown_candidate`, `stale_candidate` | control | id never offered / offered for an earlier snapshot | no |
| `incompatible_fields` | control | a click that did not declare its effect | no |
| `declared_intent_mismatch` | control | declared effect differs from the goal | no |
| `planner_budget_exhausted` | planner_stop | no attempt left | no |
| `planner_blocked` + `abstain_reason` | planner_stop | the planner abstained | no |
| `wrong_business_action` | wrong_action | the app *observed* an effect the goal did not want | yes |

### One correction, same budget

After `unknown_candidate`, `stale_candidate`, `incompatible_fields`, `declared_intent_mismatch` or a schema failure, the planner may be asked **once** to choose again, with the refusal code and the permitted ids. The correction is an ordinary attempt: it counts against `model_calls` (default four), runs inside the journey deadline, and a second refusal ends the decision with that refusal's own code. A refused *choice* does not fall back to the other provider; a transport or output failure of a *provider* does, under the same budget. A correction only ever answers a refused choice, which by definition had no side effect.

### After an ambiguous dispatch

Unchanged and tested: reconcile read-only with the existing request key and receipt first; never launch a new attempt with a new key; button activations stay capped; idempotent replay is one quote. The assisted path (below) never engages after a dispatch.

### What is recorded (safe fields only)

Per attempt: provider, model, decision number, outcome, `reason_code`, `permitted_actions`, `correction`, `raw_kind` (`text_json`, `tool_call`, `text_non_json`, `content_blocks`, `empty`, `absent`), `output_fields` (names only, bounded and identifier-shaped), `unexpected_fields`, `finish_reason` (bounded enum-like string, e.g. a truncation), `error_code`, `validation`, `choice_kind`, `declared_effect`, `normalized`, tokens, elapsed. Per decision (`planner_trace`): snapshot epoch, permitted action count, chosen kind, declared intent, `effectful_dispatch`. Never stored: provider payloads, message text, prompts, headers, keys, private DOM. A test feeds a secret-looking string through the error and the output and asserts it is absent.

## Assisted path (opt-in)

`--mode assisted`: the deterministic rules act first. If, **before any write**, they report an ambiguous control, that snapshot is handed to the planner on the **same journey and request key**, with the remaining budget, and the baseline trace is kept in `assist`. A business failure, provider outage or uncertain write is never retried by starting over, and the planner is never engaged after a dispatch. It is opt-in; see [EXPERIMENT.md](EXPERIMENT.md) for why the default stays deterministic.

## Tests that fail against 1.1

`tests/test_action_contract.py`: an `effect` on the select step (`test_x6_effect_on_a_select_no_longer_ends_the_journey`), schema keyword subset, stale/unknown/incompatible/declared-mismatch with exactly one correction, correction counted against the limit, fallback only for provider failures, declared-versus-observed, secrets absent from diagnostics, real Gemini and Groq adapters with valid, omitted-field, empty, non-JSON, truncated, bad-enum, timeout and 429-shaped answers. `tests/test_release_12.py`: verification modes, frozen pre-approval report, assisted engagement, scoring rules, canary gate.

## Opt-in real-provider smoke test

```bash
.venv/bin/python scripts/provider_smoke.py --provider gemini --plan
RP_PROVIDER_SMOKE=1 .venv/bin/python scripts/provider_smoke.py --provider gemini
RP_PROVIDER_SMOKE=1 .venv/bin/python scripts/provider_smoke.py --provider groq --max-calls 2
```

Not part of pytest or CI. You name each provider; a hard per-probe attempt ceiling (default 2, at most 4) is enforced through the product's own budget; two probes (a select step, and the `desk-plain` click step with its help note); one JSON document per provider with typed outcome, safe fields and tokens, written to `.rp/smoke/`. An abstention on the click probe is reported as `abstained`, never as a pass.
