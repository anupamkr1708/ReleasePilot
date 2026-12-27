# Engine custody and recovery · schema 3

This procedure covers the ReleasePilot journal and its referenced private reviews. Quote Desk backups, application databases, browser state, credentials and service identity are separate. Use a non-root owner on local Linux storage. Keep state and archives outside source, with no untrusted writers or symlinked ancestors. Never copy a live SQLite main file by itself.

## Upgrade

1. Stop every worker, exporter, scheduler and operator command using this state. Inventory unfinished work, database version and prior deployment identity. Preserve a separate protected rollback image of the entire quiescent directory including journal sidecars and reviews. Use a supported SQLite online backup if the database cannot be cleanly closed. Test on a disposable clone first. Keep any old image offline, since the old software can still honor old permissions.
2. With the existing locked environment, set RP_STATE explicitly to the selected private directory. Run `releasepilot target pending` to open and upgrade. Empty databases initialize at 3. Version 1 gains the business journal with no retroactive grants. Versions 1 and 2 rebuild ordered transitions and verifications with owning runs, create custody and cleanup tables and check foreign keys and permission binding inside one immediate transaction. IDs and historical results survive. Public reports remain at version 3 independently.
3. For an unrecognized schema, missing parent or integrity error stop opening the state. Keep original evidence, investigate against authenticated historical records and rehearse a reviewed data correction offline. Never discard an orphan or make up a grant. A failed migration rolls back. After a successful migration there is no downgrade command. Rollback requires stopped workers and a separate verified pre-upgrade image for investigation. Reconcile external activity first. Do not restart a prior authority from an old copy.

## Snapshot and restore

Choose an existing trusted private parent and new sibling names. The example assumes the owner has already selected an initialized engine state and activated the locked environment. Use a unique directory on each run.

~~~bash
set -euo pipefail
umask 077
: "${RP_STATE:?select the initialized private engine directory}"
test -f "$RP_STATE/engine.sqlite"
mkdir -p -m 700 "$HOME/releasepilot-recovery"
trial=$(mktemp -d "$HOME/releasepilot-recovery/trial.XXXXXXXX")
releasepilot target backup "$trial/snapshot"
releasepilot target check-backup "$trial/snapshot"
releasepilot target restore "$trial/snapshot" "$trial/history"
RP_STATE="$trial/history" releasepilot target pending
# With an actual retained run ID, inspect a derived public report.
# RP_STATE="$trial/history" releasepilot target show "$RUN_ID" --json
~~~

The SQLite online backup pins a read revision at the first version read. The UTC timestamp immediately before that read gives a conservative age. WAL writers may continue. Rollback-journal commits can wait for the reader. Supported live journal modes are WAL, DELETE, TRUNCATE and PERSIST. Copy pages in batches, end the live transaction, switch the copy to DELETE, set custody to archived, then copy content-addressed reviews referenced by operations. Never edit or collect reviews concurrently. If a legacy proposal lacks its required review, recover it from authenticated history or keep the isolated original for investigation. No review is synthesized.

The canonical archive.json lists format version, schema, snapshot time, table counts, sizes and SHA-256 digests for engine.sqlite and reviews. Payload limit is 256 MiB, at most 1,024 unique reviews, each up to 2,000,000 bytes. Reported bytes exclude manifest and directory overhead. Protect the entire directory as sensitive, including historical paths, grant bodies and operator identifiers. Store an authenticated manifest separately and use protected encrypted storage. Checksums detect damage and cannot authenticate an untrusted archive. Never open an untrusted SQLite file.

Verification rejects wrong custody, unsupported versions, invalid ownership, broken integrity, extra entries, damaged reviews, unsafe links and exposed Linux permissions. Both commands stage privately beside a nonexistent destination, validate before publication, and use Linux renameat2 with no replacement. Existing directories, even empty ones, are refused. No fallback overwrite. Archive conflicts and I/O errors require investigation. A crash can leave a hidden .rp-private-* staging directory or a complete published directory after rename. Isolate any remnant, including an unsealed staging database that may predate quarantine. Never open staging as live state. Verify the destination independently, retain evidence and retry only to a new path. Cleanup is restricted to owned temporary storage.

## Recovery decision

The archive itself is sealed. Only the restored copy supports inspection. Restored SQL history stays quarantined, including apparently fresh grants and approved repairs. Use pending and show only. An approved field describes the historical decision. No restore resumes execution or opens a target. Repeated restores create independent read-only histories. There is no promote or unquarantine command.

1. Fence displaced workers and revoke their external permissions. Protect live logs, provider receipts and independent target audit records, including all activity after the snapshot. Compare counts, committed identities, postimages, attempt IDs, correlation IDs, claims and receipts through authorized read-only channels.
2. Treat prepared, unknown, dispatched and claimed work as unresolved until independently proven. Missing evidence is unknown. A later healthy trial cannot certify an earlier outcome. Escalate conflicts and possible duplicate effects to the business owner. Keep the affected scope blocked.
3. Only after reconciliation, establish a separately reviewed new deployment with fresh identity, independent duplicate controls and explicitly authorized new work. Do not reuse prior operations, pending repairs or permissions. The tool cannot fence a separate old deployment. Record recovery point, missing interval, evidence, reviewer and authorization separately.
4. Schedule and test backups against operator-defined loss and downtime budgets. Run `python -m scripts.p2_drill --out "$trial/drill.json"` from the source checkout for an isolated synthetic rehearsal. Compare observed snapshot age, restore duration, payload size and missed later commit with those budgets. These observations do not establish a service guarantee.
