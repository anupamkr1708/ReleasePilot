# Optional v3 capabilities | P2.1 candidate

Existing v3 contracts keep discovery, operation receipts, REST instance headers and status-only pending behavior. Missing new fields never select a less restrictive boundary. Old engines reject the new fields. Review every modified contract and issue a new grant only in a separately authorized exercise.

## Required proofs

A profile may explicitly require the existing one-shot protocol.

~~~json
{
  "write_boundary": {
    "version": "1",
    "instance": "fixture",
    "rest": "instance_header",
    "exchange": "fixture_receipt"
  }
}
~~~

The trusted operator controls the loopback process, deployment generation, storage, journal, key distribution and network namespace. This tuple declares what the operator requires. It cannot authenticate a server on its own. Only the existing trusted boundary supplies all three proofs. A caller declaring instance or rest as operator_lifecycle, or exchange as typed_http, receives a configuration refusal before resolution or any network operation. These declarations describe **unavailable** capabilities. Do not omit a requirement to make a target load. No fallback, proxy or automatic registration is provided. Legacy profiles still assume the existing protocol, so do not run them against a service without it.

The trusted operator interface remains Grant.issue followed by Store.issue in a private process with an independently reviewed target and scenario. Review the raw profile and scenario digests, instance generation, origin, exact payload and allowed effect, private workspace and expiry before reserving anything. Store.issue alone cannot authorize a server to accept traffic. The same one-shot grant must be admitted out of band at an independently controlled boundary that verifies the durable dispatch claim and consumes the permit once. Running.authorize illustrates this pairing in synthetic tests. No profile, model, command default or arbitrary remote server receives this power. No new issuer is exposed. Where such a trusted boundary is absent, refuse before contact.

## Observation settings

Health may declare seconds in (0,60]. The cap wraps the entire configured readiness fetch and JSON decode, independently of the existing mandatory discovery request. A stalled read or elapsed deadline stops the journey. Without seconds the old transport cap remains. Health is never evidence of business success.

A REST source may declare this visibility object.

~~~json
{
  "reads": 3,
  "seconds": 6,
  "delay": 0.25,
  "anchor": "dispatch_lower_bound",
  "pending_when": [{"status": 425, "pointer": "/stage", "equals": "sorting"}]
}
~~~

Use either pending or pending_when. Each typed predicate needs a distinct status in 202, 425 or 503, a nonempty RFC 6901 pointer, and a string, integer or boolean. A matching status without the exact JSON type and value ends observation as unavailable. A malformed body, unrelated marker, declared absence and exhausted read budget remain distinguishable. Only a true predicate allows another read. No write is retried.

The default anchor is collection. dispatch_lower_bound samples the process monotonic clock **before** the durable claim. A trusted one-shot service cannot accept this operation before that sample. The engine uses this conservative bound only after a unique, corroborated exchange with the contracted successful status. It never uses receipt arrival as acceptance time. Missing corroboration, a future anchor or expiration prevents a GET. Claim latency, the click, settling, teardown and all earlier reads consume the window. The remaining command budget also applies. This can abstain earlier than a precise server-acceptance deadline. It cannot certify the actual acceptance instant or a full window from that instant. Do not choose it when the business requires that exact interval. There is no persistent monotonic timestamp for a restart or a pre-action observation.

## Before-state

A mutation may require an absent record at a reviewed lookup before browsing. Example precondition follows.

~~~json
{"id":"unused","evidence":"before:entry","op":"absent"}
~~~

Use the whole record with no pointer or operand. SQLite requires a single placeholder key and an actual no-row result. REST requires a parameterized lookup, a nonempty string marker at a declared nonempty pointer, status 404 and no collection. The normal source ownership, address and instance requirements remain. An unrecognized 404, ambiguous row, missing database, malformed payload, unavailable source or empty collection cannot pass. A present record fails the precondition. Only this negative precondition may check a freshly reserved correlation before the write. No positive correlated preimage is inferred.

The assertion proves absence only at that lookup and time. An authenticated custodian must still control data generation, concurrent writers and any other starting facts the application cannot expose. Do not infer an empty database, ownership or a fresh workspace from a single absence check.

Synthetic contracts are generated in tests/test_p21_compatibility.py. The suite separates transport doubles, actual SQLite reads and disposable boundary integration. Run the original pinned browser suite and coverage gate independently.
