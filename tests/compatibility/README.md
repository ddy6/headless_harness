# Offline terminal evidence

Run these commands from the repository root with Python 3.11 or later. The examples exercise the evidence checker locally without Codex or account access. Install the repository's development requirements to run pytest.

```sh
fixture_dir=$(mktemp -d)
python3 tests/compatibility/evidence.py demo peer --git-format sha256 > "$fixture_dir/peer.json"
python3 tests/compatibility/evidence.py check "$fixture_dir/peer.json"
python3 tests/compatibility/evidence.py demo wake --case busy-race > "$fixture_dir/race.json"
python3 tests/compatibility/evidence.py check "$fixture_dir/race.json"
python3 -m pytest -q tests/compatibility/test_evidence.py
```

Use `--git-format sha1` to exercise the other Git object format. The peer cases are `happy` and `later-turn`. The wake cases are `happy`, `busy-race`, `queue-only`, `unknown`, `stale` and `manual`. Each case emits a synthetic trace. For the two-seat experiment, see the [cooperative peer fixture](live_peer.md).

### Public summary and private audit

`check` emits controlled outcome labels, counters, timing summaries and `input_sha256`, the digest of the exact submitted file bytes. The public summary omits native identifiers, event and host strings, file paths, observer names and private evidence references. An unreadable input has no digest. A consistent reduced case returns exit status 0 with its outcome. A conflicting or malformed record returns 2 with a generic error label.

Run `check FILE --private-audit` for private review. This includes identifiers, receipts, host metadata, submitted witness details and specific validation errors. Keep that output with the submitted trace and observation references. `primary_pattern_complete` describes whether the submitted evidence meets the scenario's primary checks. A declared witness is a submitted observation and requires operator review. Reviewers use the private reference and matching input digest to corroborate the recording and assess the exact topology and capability.

## Recording one intent

Use the corresponding `demo` output as the schema example. Include the events you can substantiate and keep stable, unique correlations for root, writer, turn, job and transport IDs. Use `source: "witnessed"` and set `witness.observer` and `witness.evidence_ref` to the observer and private evidence reference. Store witnessed traces outside the source tree. Each intent uses its own record. An incomplete run should retain its actual prefix and any conflict. Record adapter fallback experiments under fresh intent IDs.

Both scenarios require `schema`, `scenario`, `source`, `intent_id`, `host`, `bindings` and `events`. Host includes OS, CLI build, topology, adapter, schema digest, actor attestation, policy, and the Git-reported `git_format` and full opaque `git_commit`. Capture synthetic or unauthenticated parts of a witnessed topology in these fields. Use a single elapsed timeline in milliseconds. Every event includes `event`, `at_ms`, `seat`, `root_id` and `epoch`. Root bindings contain `root_id`, `lineage_id`, `epoch` and `writer_id`. Record actual `turn_id` and `writer_id` for every `turn_started`, and `turn_id` for `turn_ended` or work within a turn.

### Peer exchange

Record the original active turns for seats A and B. Then record `request_published` by A, `request_claimed` by B, `decision` by B, `reply_published` by B and `reply_claimed` by A. Each step includes `message_id`. Publications specify the opposite seat as `recipient`. The reply has its own message ID and includes the original `request_id`. Record a genuine `progress` operation by A between publication and reply pickup and preserve any observed relay by adding an `operator_relay` event. Keep any later turn boundaries in the timeline. Later-turn pickup is a distinct outcome.

`in-turn-exchange` requires both seats to complete their exchange operations in their original turns and A to make independent progress after publishing the request and before consuming the reply. For a complete exchange, `progress_before_reply_publication` is true only when that progress occurs during B's replying turn and before reply publication. The checker uses event order even when timestamps tie.

When testing optional notification, record `notice_attempted` and `notice_receipt` on the sending seat with `message_id`, `target_root_id` and `target_epoch`. Receipt adds `outcome` and `receipt_id`. The checker permits one attempt per published message and holds policy-denied mail. A notice and a claim are separate observations.

### Exact-parent return

Record the parent under A. Add `child_id` and `child_parent_id` to its binding. The owning turn records `job_running` and one `wait_assigned` for the same `job_id`, then ends. WAIT also contains `cycle_id`, `child_id`, `clock`, `boot_id`, `deadline_ms`, `expires_ms` and `allowance`. Use the same monotonic origin for elapsed event timestamps and deadlines. Record `status_checked` with the cycle, child, clock, boot identity, `timeout_ms` and `outcome` (`idle`, `busy`, `stale` or `unknown`). A push uses `wake_attempted` with the cycle, child and witnessed `writer_guard: true`. Record its result separately as `wake_receipt` with cycle, child, `receipt_id` and `outcome`. Receipt outcomes are `delivered`, `queued`, `busy`, `denied`, `rejected` and `unknown`.

Record a matching new native `turn_started` with `cause: "wake"` and `cycle_id` on the same parent and writer. Use `cause: "operator"` for a competing human turn or manual re-entry. `job_inspected` carries the cycle, job and `operation_index: 1`. Optionally record `result: "recovered"` for observed result recovery or `result: "failed"` for an observed inspection failure. A missing result or explicit `"unverified"` leaves result recovery unverified. Record any other operation as `operation` in its actual turn. Use `wait_closed` with the cycle after inspection. If a parent refreshes during the test, log `generation_changed` pinned to the old binding with `new_root_id` and `new_epoch`. A queue receipt, automatic turn start, first owned inspection and recovered result are separate observations. After a timely push, a native wake start or inspection in the wake-started turn at or after expiry is a `late-return`.

Primary automatic success (`exact-parent-return`) requires a delivered wake, a timely return and first matching inspection, an explicit `result: "recovered"`, and observed WAIT closure. A delivered automatic wake followed by a timely failed or unverified inspection yields `automatic-inspection-failed` or `automatic-result-unverified`. The checker keeps the receipt and reports the inspection result with `primary_pattern_complete: false`.

### Manual recovery

Record `turn_started` with `cause: "operator"` for the actual operator-started return on the original parent, epoch and writer. The first operation must inspect the original owned job. An inspection after a recorded generation change is invalid. The checker reports `manual_inspection_observed` for this matching first action, and `job_inspection_result` separately. For a cycle with zero recorded push attempts the outcome is `manual-return`. If a push was attempted, the report retains its automatic disposition, count and receipt. A delivered receipt followed by manual recovery records `delivered-without-wake` when the native wake start is unobserved or `wake-without-inspection` when the automatic turn did not inspect the owned job. The summary's `turn_started` field tracks automatic wake starts.

When the original terminal shows the final result but tool-call order is unavailable, use `manual-result`. Record the assignment when the job starts, then fill in the return using the actual report. Use a parent reference specific to that terminal session and generation. Store the receipt privately. The two handle values are strings because their identity is local to the originating shell session.

```json
{
  "schema": 1,
  "assignment": {"parent": "session-A-epoch-1", "handle": "123", "cycle": "cycle-1", "job": "marker-1"},
  "return_report": {"parent": "session-A-epoch-1", "handle": "123", "job": "marker-1", "exit_code": 0}
}
```

Pass the receipt and the original marker directory created by `wake_fixture.py`.

```sh
python3 tests/compatibility/evidence.py manual-result "$receipt_file" "$marker_directory"
```

The command reads the receipt, `anchor.json` and `result.json`. It compares the parent and handle reported by the operator, the cycle, the job, the reported exit and the finished marker. A match exits 0 and records `matching-manual-result`. A mismatch, missing file or malformed input exits 2. Output contains only fixed labels and booleans. The first inspection, child status check, wake and runtime identity each need separate evidence. Use a unique job ID and fresh directory for each intent.

For the separate, authorized native experiment, the parent can start the benign marker job from its disposable fixture. The caller chooses a new path and a harmless job ID. The default delay is 90 seconds. The marker is created exclusively at completion and an existing file is preserved.

```sh
python3 tests/compatibility/marker_job.py "$fixture_dir/marker.json" --job-id marker-1 --delay 90
```
