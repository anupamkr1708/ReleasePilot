# Second-journey sandbox: interface specification (deferred in 1.3)

**Status: not implemented.** The brief allowed an independent synthetic "lead review" journey only if it fit without restructuring the trusted core. It does not: the target profile, scenario contracts, origin check (`core.py`: only the local quote desk), parser candidate roles, evidence assertions (`core.assess`) and the frozen frontend hash are quote-specific, and changing them would invalidate the evaluation freeze. Nothing here is cross-application evidence.

A future integration needs, each reviewed on its own:

| Piece | Contract |
|---|---|
| Target profile | fixed loopback origin and port, fictional data only, no real credentials, mail or CRM |
| Journey | `lead-preview` (read-only estimate, writes nothing) and `lead-confirm` (idempotent confirm keyed by a runner-minted `Idempotency-Key`) |
| Evidence | visible confirmation text, HTTP status of the single POST, `GET /api/requests/KEY`, `GET /api/leads/ID` |
| Mismatch to detect | visible score or owner differs from the persisted record |
| Ambiguity | two plausible confirm controls, one preview-only |
| Repeat | a second confirm with the same key returns the same record |
| Authority | no new privileged remediation; verification-only |
| Default | off |

Offline tests to write with it: one correct action, one persisted mismatch, one ambiguous case (abstain), one repeated submission (one record).
