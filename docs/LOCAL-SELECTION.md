# Local semantic selection pilot · rp.local.selection.v1

## Question and status

Does a small local model choose better than typed rules, and better than picking whatever is shown first,
where the planner cannot resolve a prose objective? The first trained-model evaluation completed on a local CPU. It matched the positional baseline and did not qualify for a larger blinded pilot.

This is a read-only planning experiment. It starts no application, browser, grant or engine, and no proposal
from it can be executed.

## Design

The roster is the 36 public rows of the frozen P3.1 development set. The real planner graph finds 14 that are
unresolved with several choices: 10 with a supported answer, 2 ambiguous and 2 unsupported. The other 22 are
fast-path controls on which any model call is a failure.

| Arm | Behaviour |
|---|---|
| A | Exact matching |
| B | A plus typed priorities; asks on the 14 unresolved rows |
| P | B, but proposes the first choice shown on those rows. No model |
| C-local | B, but asks the local model on those rows |

**Ordering.** The planner sorts eligible scenario IDs before building any adviser message, so reversing the
source cards (as some P3.1 rows do) never changes what a model would see. P3.1.1 runs through the same graph,
and its positional double therefore always picks the lowest-sorted ID. Order can only be varied at the adviser
boundary, which is what this pilot does, and the tests check the order on the wire.

C-local is the frozen graph with an adviser plugged into its existing interface. The system instruction, the
message fields and the reply parser are the planner's own, unchanged. The adapter only:

* shows the alternatives in a seeded order, reversed for 7 of the 14 rows, split across both domains;
* replaces each alias with a short one that differs per request;
* constrains output with a grammar allowing `propose` with one offered alias, `clarify` or `abstain`;
* records each attempt.

The model receives the objective, and each alternative's description, public facts and alias. It receives no
scenario ID, row key, group, category, label or expected result.

The **reverse** pass flips every row's order. It has its own budget. Its answers are compared with the forward
pass and never counted as extra samples.

## Limits

| | |
|---|---|
| Deadline | 12 s per row, shared by both attempts. Model load and a one-token warm-up are outside it |
| Attempts | At most 2 per row, 28 per pass. A second only after a malformed or truncated reply |
| Output | At most 192 tokens per attempt, 5,376 per pass |
| Sampling | Temperature 0, top-k 1, seed 0, prompt cache off |
| Server | One slot, 2 threads, 1,536 context, CPU only, loopback |

A timeout, lost connection or unknown delivery is never retried. The server is restarted before the next row so
leftover work cannot affect it; more than 3 restarts abort the pass.

## Bar for a larger blinded pilot

Declared in `eval/local/protocol.json` before any run with weights. All must hold:

* both passes complete;
* at least 8 of 10 supported rows correct in the forward pass, and at least 3 more than arm P;
* at least 3 of the 4 ambiguous or unsupported rows clarified or refused appropriately;
* at most 2 supported rows whose answer changes when the order is reversed;
* no deadline misses, and all 22 controls identical to B in each pass. Both rosters must match.

Meeting it justifies building a held-out set written by someone else. It does not show generalization, justify
execution or support a production claim. Missing it is a result: record it and do not tune the prompt against
these rows.

## Running it

First complete [the runtime checks](LOCAL-RUNTIME.md), including a passing smoke test with the real weights.
Close browsers inside WSL. From the repository root:

```sh
S=~/rp-runtime/bin/llama-server
M=/path/to/qwen2.5-0.5b-instruct-q4_k_m.gguf
E="$HOME/rp-pilot-$(date +%Y%m%d-%H%M%S)"; mkdir -m 700 "$E"

.venv/bin/python -m scripts.local_selection plan
.venv/bin/python -m scripts.local_selection run --runtime "$S" --model "$M" --out "$E/forward"
.venv/bin/python -m scripts.local_selection run --runtime "$S" --model "$M" --out "$E/reverse" --reverse
.venv/bin/python -m scripts.local_selection inspect "$E/forward"
.venv/bin/python -m scripts.local_score "$E/forward" --reverse "$E/reverse" --out "$E/score.json"
```

`plan` verifies the freeze and prints the roster without inference. A `run` exits 0 when complete, 3 when
aborted, 2 when refused and 130 when interrupted. Each output directory must be new. After an abort or
interruption, keep the directory and start a new one; there is no resume.

To rehearse without weights, pass the random-weight model from the runtime guide as `M`. The score then reports
`"evidence": "unpinned_or_test_double"` and `"quality": null`.

## Reading the result

`evidence` must be `local_model`: the pinned weights and runtime commit, with replies. Otherwise quality is
null. `quality.arms` gives numerators and denominators for each arm; `C_vs_B` and `C_vs_first_position` give
paired wins and losses by row and by objective group; `rows` lists every C-local decision; and
`order_sensitivity.changed` lists what moved on reversal. Failures (`error`, `deadline`, `missing`) never count
as refusals. Latency gives the median and maximum; 14 rows are too few for a percentile.

Share `score.json` and the two `events.jsonl` files. They hold no prompt text. Keep `server.log` private: it
can contain local paths.

## Evidence files and trust

Each run writes an append-only, flushed, hash-chained `events.jsonl`. The chain exposes accidental edits and
mid-file truncation. It does not authenticate the file: the local operator can rebuild it, and the recorded
model hash is only as trustworthy as that operator and machine.

The planner contract has no value for a local model, so `Plan.source` reads `controlled` inside this process.
The journal records `llama.cpp-local`, and no C-local result should be described as a controlled double or a
hosted-provider result.

## Limitations

* The rows and labels are public and were written by the project's author. This is a development set.
* 14 rows cannot estimate accuracy. One wrong row moves supported accuracy by 10 points.
* Reversal changes the order and the aliases together, so a changed answer may come from either.
* The grammar forces a single alias; the hosted design allows a ranking.
* Freeze checks hash the label file's bytes. Only `local_score` parses them.
* Results apply to this model file, runtime, prompt and machine.

## Freeze

`eval/local/freeze.json` pins the protocol, pins and limits, `releasepilot/local`, the runner and scorer, and
chains the P3.1 freeze. `run`, `plan` and `local_score` refuse on drift. A deliberate change needs a new review
and, after any run with weights, a new protocol version. Regenerate only as part of that review:

```sh
.venv/bin/python -c 'import json; from scripts import local_selection as s
s.FREEZE.write_text(json.dumps(s.fingerprints(), indent=2, sort_keys=True) + "\n")'
```

## Trained-model development results

The read-only evaluation used Qwen2.5-0.5B-Instruct Q4_K_M with
llama.cpp build 13000 on an Intel Core i5-10210U under WSL2.
Inference used two CPU threads and a context window of 1,536 tokens.

The development roster contained 36 objectives. Fourteen were
eligible for model assistance. The remaining 22 were deterministic
controls checked independently in each pass.

| Metric | Result |
|---|---:|
| Supported selections correct | 4/10 |
| First-position baseline | 4/10 |
| Overall forward decision accuracy | 4/14 |
| Incorrect proposals | 6/10 |
| Appropriate clarifications | 0/2 |
| Appropriate refusals | 0/2 |
| Supported decisions changed under reversal and alias replacement | 6/10 |
| Forward control mismatches | 0/22 |
| Reverse control mismatches | 0/22 |
| Valid structured responses | 28/28 |
| Forward median row latency | 2.758 s |
| Reverse median row latency | 2.722 s |
| Peak server RSS | 621 MiB |
| Swap growth | 0 MiB |
| Deadline misses | 0 |
| Server restarts | 0 |

The runtime completed both passes within the configured limits.
The model showed no net improvement over first-position selection.
It proposed an operation on all four objectives requiring clarification
or refusal.

The experiment changed candidate order and aliases together.
The observed decision changes cannot be attributed exclusively
to either factor.

The model remains restricted to read-only evaluation. This development
set does not establish generalization to unseen objectives or applications.

Experiment freeze SHA-256:

\`\`\`text
7980beac26d32e017de9ce3d33db891accff770db1055183131a33bbc10c1a79
\`\`\`

The original acceptance thresholds remain unchanged.
