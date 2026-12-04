# Recover a deployment

Run these commands in the registered worktree. Keep snapshots on private local storage outside the project. A snapshot contains private mail, instructions and operating receipts. Save the manifest SHA-256 printed by backup alongside the release wheel checksum.

```sh
harness status
harness doctor --ledger
harness inbox list --json
harness jobs
harness lineage history engine
harness backup --to "$HOME/harness-before-upgrade"
harness recovery inspect "$HOME/harness-before-upgrade"
harness restore "$HOME/harness-before-upgrade" --to "$HOME/harness-inspection"
harness recovery compare "$HOME/harness-inspection"
```

Backup holds the portable configuration and ledger locks while copying committed SQLite state, attachments, immutable launch instructions and the current worktree’s managed files. Take a backup in each linked worktree whose portable configuration you need. The manifest records the deployed project's Git object format and commit, Harness version and installed package content digest. A hard interruption can leave an incomplete directory. Use a fresh destination and verify the completed image.

Restore checks the inventory, deployment identity, SQLite integrity, foreign keys, pinned instructions and referenced attachments. It copies managed files under `managed/` in an independent inspection directory. Harness refuses writable connections to a recovery image. Inspection works outside the repository.

## Rollback

1. Quiesce affected writers and wait for in-flight external calls to report. Keep the original terminals open for owned session handles.
2. Take a second backup of the current deployment. Compare the older snapshot to the current ledger with `harness recovery compare`. This compares rows and receipts, including updates that did not append a history event. Review the two sets of managed files and verify the saved wheel checksum.
3. Before any external effects, identical ledger contents let you review the old managed files in the isolated restore. Recover the selected files and matching runtime in a disposable worktree first. In a live worktree preserve local edits and review the changes before applying them. Keep the existing registered ledger in place.
4. After effects, keep the newer ledger authoritative. For each changed table, reconcile the original intent, writer, epoch and receipt. A denied send, ambiguous delivery, unknown job start or consumed WAIT still owns its original attempt. Re-enter the original terminal for a session-local handle. A configuration rollback can proceed once compatible with the current ledger and those receipts. Switching the live ledger requires a separately verified cutover.
5. For a crash that left a WAL, run `harness doctor --migrate` on the live deployment. Initialization verifies the deployment identity, backs up the older schema and applies schema changes transactionally. Its automatic SQLite copy and inventory supplement the operator backup.

## Mail retention

```sh
harness compact --json
harness compact --apply --json
```

Use `harness retention pin MESSAGE_ID --reason review` to keep a specific payload, then `harness retention unpin MESSAGE_ID --reason review` to release that reason. A deployment accepts up to 64 MiB of retained envelope bodies and 256 KiB per envelope. Publishing reports a conflict when its budget is full.

Preview lists each eligible message ID, SHA-256, size and storage type. Apply repeats the check under the deployment lock. The default grace period is 30 days from the later of verified recipient retirement and terminal disposition. Change it with `--grace-days`. Records that predate either timestamp stay retained. Open claims, pins, dependent replies, ambiguous addresses or deliveries, parked handoffs, live jobs, WAITs and unknown effects hold their payloads.

Compaction keeps the envelope ID, digest, routing and receipts. It clears eligible inline bodies and removes an attachment after its final reference is compacted. Interrupted cleanup can continue on the next apply. The output reports bytes of attachment files actually removed. SQLite may reuse pages that held inline bodies. An older backup still contains those payloads.

## Timings

Run the measurement script with an installed Harness interpreter. Give it an initialized test worktree and its private state home. Each command starts 30 fresh CLI processes with OS caches available. Launch timing ends at the dry-run response, before a native terminal starts.

```sh
python -I scripts/measure.py --repo /path/to/test-worktree --command status
python -I scripts/measure.py --repo /path/to/test-worktree --command launch
```

The JSON identifies the host, CLI availability, successful samples and p95. Targets are under 250 ms for status and under 500 ms for preparation. Unobserved native READY, peer pickup and return metrics remain empty. Hosted checks attach the report with the installed wheel digest.
