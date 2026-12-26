# Configuration-driven engine: fault matrix

Author-written synthetic cases, real Chromium, no model. Not held-out evidence.

26 cases x 3 repeats = 78 runs. Environment: Linux x86_64, Python 3.11.15, Node v22.24.0.

| Metric | Result | Wilson 95% |
|---|---|---|
| exact_verdict_match | 78/78 | [0.953, 1.0] |
| defect_precision | 36/36 | [0.904, 1.0] |
| defect_recall | 36/36 | [0.904, 1.0] |
| false_positive_rate | 0/24 | [0.0, 0.138] |
| false_negative_rate | 0/36 | [0.0, 0.096] |
| false_pass_rate | 0/54 | [0.0, 0.066] |
| correct_abstention | 18/18 | [0.824, 1.0] |
| coverage_of_decidable_cases | 60/60 | [0.94, 1.0] |
| runner_repeated_write | 0/78 | [0.0, 0.047] |
| stored_duplicates_not_injected | 0/78 | [0.0, 0.047] |
| verified_recovery | 9/9 | [0.701, 1.0] |
| replayed_execution_refused | 9/9 | [0.701, 1.0] |
| stale_approval_refused | 9/9 | [0.701, 1.0] |

F1: 1.0. Journey time p50 5.556 s, p95 10.804 s, max 11.757 s.
Peak RSS: runner 99 MiB, largest child process 148 MiB.
Cases whose verdict varied between repeats: none.

Intervals treat repeats as independent. They are not: repeats of a deterministic case show stability, not extra coverage, so read the intervals as optimistic.
