# Operating the isolated target engine

## Scope and migration

Use one trusted operator, a private state directory and one disposable loopback fixture at a time.
Only this fixture boundary implements the write protocol. A production observation must be a
noninteractive read-only SQLite contract. A profile, objective or browser control cannot issue
permission. Keep the separate Quote Desk evaluation frozen.

Profile and scenario files now require schema version "3". Copy all files together,
review the differences against the three bundled examples, run validation and issue a fresh
grant for each new operation. Earlier JSON files need explicit migration. Database version 2
is unchanged. Earlier runs remain in private state. Missing plan bindings invalidate a pending
decision or execution, and a dead claim without proof closes as unconfirmed with an unreadable
observation. Never transplant a permission, decision or claim between instances.

~~~bash
umask 077
export RP_STATE="$(mktemp -d)"
.venv/bin/python -m releasepilot.cli target --help
.venv/bin/python -m releasepilot.cli target schema
.venv/bin/python -m releasepilot.cli target validate targets/inventory/profile.json
~~~

## Contract review

- Declare the instance, allowed effects and policy explicitly. Only one exact test-write click
  is permitted. Deliver the disposable opaque key by a declared query parameter or a preceding
  fill. Never use business data, credentials or customer identifiers as URL parameters. A lookup
  key in a URL is visible to the trusted local transport. Bearer credentials come from the named
  environment variable. Never put them in a profile.
- Review the POST endpoint and payload. Map proof identity fields to payload field names with
  `identity_fields`. Declare typed source `fields` by RFC 6901 pointer. Use zero-based index 0 for
  the single expected collection item. An empty pointer selects the entire source for a root check.
  Map returned identity pointers to `key` or `payload.<field>`. For a collection, use row-relative
  identity pointers and a length-equals-one assertion. All returned identities must match.
  A linked read must name its returned `linked_id`. The engine checks the original mapping,
  payload fingerprint and unique linked row. SQL uses a bound value and checks the returned key.
- Use exact accessible names or a template with ordered, unique identifier captures. Declare
  `before:<source>` for preconditions. Only already available facts can supply expected values.
  Integer offsets require numeric references. Responses expose only /status and /count.
  See [the schemas](target-schemas.json) and the inventory stock change assertion.
- The isolated harness checks a one-shot capability at the POST boundary. The engine requires
  a stable pre-click network prefix, exactly one matching method and URL in the subsequent log,
  a complete status and a matching operation receipt. A missing receipt, wrong instance, reordered
  log or ambiguous response cannot establish success. A separate proof may still show persistence.
- The default visibility policy permits one GET. Explicit pending statuses 202, 425 or 503 can
  permit at most four reads per source within at most 15 seconds including waits. Each attempt
  uses the remaining monotonic budget. A precise absence marker ends the lookup. A declared
  singleton collection with multiple proven members fails uniqueness. Missing or untrusted
  evidence leaves the result inconclusive. Cancellation propagates. No click is repeated.

## Review and recovery

For a real synthetic journey use the harness as shown in `tests/test_engine_browser.py`.
Within the same live harness context use `running.authorize(state, scenario)` and pass that
single grant to `service.verify`, or use `running.verify(service, scenario)`. A stock server
started independently lacks the permission journal and receipt boundary. The following commands
assume the operator keeps that harness and its workspace available.

~~~bash
.venv/bin/python -m releasepilot.cli target verify "$PROFILE" "$SCENARIO" --grant "$GRANT"
.venv/bin/python -m releasepilot.cli target show "$RUN"
.venv/bin/python -m releasepilot.cli target review "$RUN"
.venv/bin/python -m releasepilot.cli target approve "$RUN" --digest "$DIGEST"
.venv/bin/python -m releasepilot.cli target execute "$RUN"
.venv/bin/python -m releasepilot.cli target reverify "$RUN"
~~~

Verify exits 0 on pass, 1 on incident, 2 on configuration error or refusal and 3 on
inconclusive evidence. Inspect the exact diff and escaped before/after text privately before
approving the proposal digest. The permission deadline uses persisted UTC epoch seconds.
Equality means expired. A claim is conditional after the database lock. The service checks
the claim, instance, resource, contract, review and deadline again immediately before replacement.
A proven pre-dispatch refusal after claim is recorded as not executed. File dispatch and
SQLite cannot commit atomically. A lost receipt leaves an unconfirmed action.

Use `target reconcile RUN` for a dead file claim and `target observe RUN` for the original
business operation. Both are observational. Reverification uses the original record. A correct
future trial needs a separate disposable workspace and identity. It cannot repair the original.

## Privacy and distribution

Keep RP_STATE private. The SQLite file retains an operator audit, profile path, scoped operation
identity, proof facts and hashes. The working profiles and operator identifiers must be trusted.
Full diffs live under reviews by SHA-256 with Linux directory mode 0700 and file mode 0600.
The review command prints private material. Local show --json additionally includes the deciding
operator. Share only inspected v3 report exports. Older exports may contain inline diffs and
raw values. Rebuilding an export does not erase prior copies or rewrite historical SQLite rows.
Retention and removal of unreferenced private reviews and evidence remain operator responsibilities.

Use Python 3.11, uv with the locked packages already cached, Node 24 with a warm npm cache,
the pinned browser dependencies, cached Playwright Chromium, system libraries and a working
unprivileged Chromium sandbox. Run the following from the source root with a temporary directory
outside the checkout. The default command runs both Chromium journeys serially.

~~~bash
.venv/bin/python scripts/package_release.py --check
.venv/bin/python -m scripts.handoff --structure-only
.venv/bin/python -m scripts.handoff
~~~

Handoff compares two archives and the committed manifest, restores modes and installs dependencies
offline in the extracted tree without installing the project. It validates an external profile,
checks local import resolution and runs a healthy and an inconclusive synthetic case. A missing
cache or sandbox capability blocks the gate. This exercises a temporary directory on the same
Linux account. Wheel, second-machine and cross-account portability remain untested.
