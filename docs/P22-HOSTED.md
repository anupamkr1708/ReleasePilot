# Optional hosted verification | v3 boundary version 2

This mode is for an operator who already controls a reviewed, disposable, local ASGI deployment. It is a Python library interface. No CLI flag, profile value, model or browser can register an application. It cannot attach to a separately running service. Version 1 and profiles without a write boundary keep the original MCP, discovery, header and receipt behavior. The unsupported version 1 alternatives remain refused.

## Trust and lifecycle

The trusted operator controls the Python supervisor, the reviewed application factory and its static page, installed code and browser binaries, private state, filesystem permissions and isolated loopback namespace. The factory must initialize one new database in the supplied fresh directory, own the only writer, expose no other listener or channels, and require no ASGI lifespan callbacks. GETs, entry, fills and selects must be safe. No background writers or active content from other origins may participate. No secrets, authentication, cookies, unreviewed data or external resources are permitted. This is an admission mechanism inside a reviewed deployment, not a sandbox for untrusted application code. A hostile local process or application with access to the supervisor, journal or workspace is outside this model.

The operator imports host from releasepilot.engine.hosted. The following outline assumes an independently authorized disposable test, a trusted factory supplied by the operator and an independent digest review. No factory is selected from a contract. The tests provide two executable examples.

~~~python
with host(reviewed_factory, new_workspace, "records.sqlite") as generation:
    # The operator includes generation.origin and generation.identity in a fresh contract.
    # Obtain the independent review digest for these exact contract bytes before proceeding.
    service = Service(private_state, environ={"SYNTH": str(new_workspace)})
    gid = generation.authorize(service.store, profile, scenario, review=approved_digest, ttl=60)
    report = await service.verify(profile, scenario, grant_id=gid, generation=generation)
~~~

The process holds an exclusive loopback listener across the lifetime of a server thread, passing a duplicate of that socket to Uvicorn. The supervisor checks the retained socket and bound address, process, server state, workspace and single-link database identities, exact reviewed grant, journal object and file, and loaded profile and scenario. The header-free REST path requires the same live generation. Never use this mechanism where exclusive custody cannot be established. The profile has exactly one allowed origin, matching the held listener. Do not change an old assessment profile to approximate these conditions.

## Contract

~~~json
{
  "write_boundary": {
    "version": "2",
    "mode": "operator_asgi",
    "media": "application/json",
    "max_bytes": 512,
    "business_key": "ticket",
    "accepted_ms": "received",
    "storage_source": "ledger"
  }
}
~~~

The existing mutation declares an exact flat payload of strings and integers including one correlation field. The proof declares the non-correlation identity fields under the same column names and fixed invariants. The only allowed successful response has every payload field, every invariant and one positive safe integer server timestamp under accepted_ms. The named SQLite source selects exactly those columns using the correlation key in the same table. A proven absent key before navigation and an asserted stored result are mandatory. A business identifier is a distinct string field. The grant operation UUID and browser exchange UUID are separate. The compiler restricts interactive actions to exact-name textbox fills and combobox selects followed by a single named button click. UI verdicts and remediation are unavailable. Both directions require an explicit byte length, application/json and no content or transfer encoding. The limit is 64 through 8192 bytes within the evidence budget. The response must be sent as one body frame. No redirect or write query is allowed.

A REST observation must identify both business key and correlation, compare an integer time to the stored server timestamp with gte and opt into dispatch_lower_bound. For polling use pending_when. Readiness must declare seconds when configured. Business-specific invariants such as aggregate uniqueness remain explicit assertions. A point observation of absence cannot prove a complete original snapshot. Require separate authenticated custody if other facts matter. No exact server acceptance clock is inferred.

## Dispatch, privacy and recovery

The fixed worker owns one context and never receives code or URLs from a model. It allows the entry GET and the single declared fetch or XHR POST. It sends readiness over a private pipe, waits for the supervisor's durable dispatch claim and then clicks once. A generation admits at most one reviewed POST. The gate checks the actual bytes against the grant before the application handles them. It independently decodes and validates the bounded response. Invalid or unframed replies fail closed. No supplementary HTTP endpoint, tracing proxy, second session or direct write is involved.

Playwright pairs the response by request object identity. The worker assigns an opaque exchange UUID to that object and returns only status and transient SHA-256 fingerprints. The supervisor compares both fingerprints to the admission boundary before accepting its typed projection. Chromium can omit its generated Content-Length from the routed request metadata. The worker checks actual request buffer length and any supplied length. The server requires the actual header. Response length is checked before fetching the complete browser body. Browser and ASGI internals can buffer data before an observer runs, so this capability requires a reviewed bounded producer. It is unsuitable for arbitrary pages. The private record retains a digest of the approved projection, minimal assertion evidence and step metadata. The existing public report allowlist excludes the digest, bodies and identifiers. No wire body is archived.

A matching receipt proves an exchange, not exactly-once effects. Missing proof or conflicting storage stays inconclusive. Attributed business assertion failures are handled by the existing assertion evaluator. The monotonic bound starts before the durable claim. Browser teardown and all earlier work consume it. Lost acknowledgement or cancellation never authorizes another click. Restart uses Service.reconcile_business against the original journal and reviewed storage, with no network or write capability. It can identify a committed row while retaining uncertainty about the original receipt. It cannot recreate missing history, change the historical verdict or authorize a new generation.
