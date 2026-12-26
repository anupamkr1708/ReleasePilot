# Adding a target

No change to `releasepilot/` is needed for an application that fits these limits:

- Controls have a unique accessible role and name.
- A per-run id can be passed in a URL query parameter or typed into a field, and the application
  stores it with the record.
- Records can be read by that id through a GET endpoint or a local SQLite file.
- Remediation, if any, is replacing one local file with a reviewed version.

Otherwise the result is `inconclusive`, or the profile is rejected.

## Files

```
targets/<name>/
  profile.json
  scenarios/<scenario>.json
  reviewed/<artifact>        only if you declare a remediation
```

Start from `targets/inventory` (query-parameter id, SQLite and REST) or `targets/billing`
(typed id, bearer token, list response). The full schemas are in
[`target-schemas.json`](target-schemas.json) and `releasepilot target schema`.

## Profile

| Key | Meaning |
|---|---|
| `target.environment` | `local`, `test`, `staging` or `production`. Production refuses writes and remediations |
| `connection` | `base_url`, `allowed_origins`, optional `allowed_private_cidrs`. HTTPS is required except for trusted local addresses |
| `evidence_sources` | `rest` (`path`, optional `absent` marker and `bearer_env`) or `sqlite` (`database`, `table`, `key_column`, `key`, `columns`) |
| `workspace_env` | Variable naming the directory that holds SQLite files and remediable files |
| `health`, `budgets`, `policy` | Optional |
| `remediations` | `target_file`, `artifact`, `expected_base_sha256`, `applies_when_failed` |

Declare `absent` for a by-id endpoint: it names the exact response that means "no such record".
Without it, a mistyped route would look like missing data.

## Scenario

`objective`, `inputs`, `correlation`, `preconditions`, `steps` (`fill`, `select`, `click`,
`wait_for`; mark the writing click `side_effect`), `ui_fields`, `responses` and `assertions`.

Operations: `exists`, `equals`, `not_equals`, `gt`, `gte`, `lt`, `lte`, `length_equals`,
`matches_schema`. Comparisons never convert types. `expected_from` can name the run's
correlation id or a value from other evidence, including `before:<source>` with an `offset`.

A remediation is proposed only if it is the single one whose `applies_when_failed` covers every
failed assertion.

## Check it

```bash
uv run releasepilot target validate targets/<name>/profile.json
uv run releasepilot target verify targets/<name>/profile.json <scenario>
```

Exit status: 0 pass, 1 incident, 2 configuration error or refusal, 3 inconclusive.

Before trusting a `pass`, seed a defect and confirm the contract reports it. A wrong pointer
shows up as a false failure; a missing assertion shows up as a false pass.

Verification **performs the journey**, including its write. Recovery verification writes again.

## Fixture

Add a case to `tests/` (see `targets/harness.py` and `tests/test_engine_browser.py`).

## Docker group users

`scripts/qa` drops variables other than `RP_STATE` and `RP_CHROMIUM`. Put workspace paths and
evidence tokens in the git-ignored `.env`, which `releasepilot` loads. This route was not
tested while writing this guide.
