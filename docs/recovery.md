# Recover a deployment

Run backup and live-ledger commands from the registered worktree with its original `XDG_STATE_HOME` if one was set. Keep snapshots on private local storage outside the worktrees and deployment state. A snapshot contains private mail, instructions and operating receipts. Save the manifest SHA-256 printed by backup alongside the release wheel checksum.

```sh
harness status
harness doctor --ledger --json
harness inbox list --json
harness jobs
harness lineage history engine
harness backup --to "$HOME/harness-before-upgrade"
harness recovery inspect "$HOME/harness-before-upgrade"
harness restore "$HOME/harness-before-upgrade" --to "$HOME/harness-inspection"
harness recovery compare "$HOME/harness-inspection"
```

Backup holds the configuration and ledger locks while copying committed SQLite state, attachments, immutable launch instructions and the current worktree’s managed files. Take a backup in each linked worktree whose portable configuration you need. The manifest records the project's Git object format and commit, Harness version and installed package content digest. Keep the wheel checksum separately to identify the distribution artifact. A hard interruption can leave an incomplete directory. Use a fresh destination and verify the completed image with `harness recovery inspect`.

Restore checks the inventory, deployment identity, SQLite integrity, foreign keys, pinned instructions and referenced attachments. Managed files are under `managed/` in the isolated image, which Harness opens read-only. `restore` and `recovery inspect` also work outside Git. Use `recovery compare` from the live registered worktree of the same deployment. The inspection copy stays outside the live registry.

## Rollback

1. Quiesce affected writers and wait for in-flight external calls to report. Keep the original terminals open for owned session handles.
2. Take a second backup of the current deployment. Compare the older snapshot to the current ledger with `harness recovery compare`. This compares rows and receipts, including updates that did not append a history event. Review the two sets of managed files and verify the saved wheel checksum.
3. Before any external effects, identical ledger contents let you review the old managed files in the isolated restore. Recover the selected files and matching runtime in a disposable worktree first. In a live worktree preserve local edits and review the changes before applying them. Keep the existing registered ledger in place.
4. After effects, keep the newer ledger authoritative. For each changed table, reconcile the original intent, writer, epoch and receipt. A denied send, ambiguous delivery, unknown job start or consumed WAIT still owns its original attempt. Re-enter the original terminal for a session-local handle. A configuration rollback can proceed once compatible with the current ledger and those receipts. Switching the live ledger requires a separately verified cutover.
5. If status reports a pending WAL checkpoint, quiesce the deployment and run `harness doctor --migrate` in the original registered worktree. It verifies the deployment, checkpoints the WAL and, when upgrading, backs up the earlier schema before applying the migration. Then inspect `harness doctor --ledger` again. Unknown outcomes remain held until the original attempt is reconciled.

An interrupted managed configuration edit has its own journal. Run `harness init` in that worktree to resume the recorded edit once the files have been reconciled. Ledger migration operates on SQLite state.

## Mail retention

```sh
harness compact --json
harness compact --apply --json
```

Use `harness retention pin MESSAGE_ID --reason review` to keep a specific payload, then `harness retention unpin MESSAGE_ID --reason review` to release that reason. A deployment accepts up to 64 MiB of retained envelope bodies and 256 KiB per envelope. Publishing reports a conflict when its budget is full.

Preview lists each eligible message ID, SHA-256, size and storage type. Apply repeats the check under the deployment lock. The default grace period is 30 days from the later of verified recipient retirement and terminal disposition. Change it with `--grace-days`. Records that predate either timestamp stay retained. Open claims, pins, dependent replies, ambiguous addresses or deliveries, parked handoffs, live jobs, WAITs and unknown effects hold their payloads.

Compaction keeps the envelope ID, digest, routing and receipts. It clears eligible inline bodies and removes an attachment after its final reference is compacted. Interrupted cleanup can continue on the next apply. The output reports bytes of attachment files actually removed. SQLite may reuse pages that held inline bodies. An older backup still contains those payloads.

## Timings

Run the measurement script from the source checkout with the Python interpreter that has the tested wheel installed. Point it at an initialized test worktree and use that worktree’s state home. Each command starts 30 fresh CLI processes with OS caches available. Launch timing ends at the dry-run response, before a native terminal starts.

```sh
export XDG_STATE_HOME=/path/to/test-state
/path/to/installed-venv/bin/python -I scripts/measure.py --repo /path/to/test-worktree --command status
/path/to/installed-venv/bin/python -I scripts/measure.py --repo /path/to/test-worktree --command launch --seat engine
```

The JSON identifies the host, CLI availability, successful samples and p95. Targets are under 250 ms for status and under 500 ms for preparation. Unobserved native READY, peer pickup and return metrics remain empty. Keep a standalone report with the wheel checksum. Hosted checks include the installed wheel digest in the timing artifact. [0.0.2 measurements](operator-guide.md#qualification-of-the-002-wheel)
