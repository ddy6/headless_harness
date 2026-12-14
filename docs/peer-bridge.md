# Exchange messages with an original launcher

Use the bridge only when both owners can enforce a single private delivery path. An unmodified older executable has no bridge capability. Keep its current route intact until its owner supplies a compatible reader. Do not copy an active inbox, move a live handle, start a root to test connectivity, or infer permission from a launch name.

## Choose the recipient

1. Within a family, use native collaboration first. Inspect any outstanding original handle before administration. A child never receives a terminal push.
2. For a peer root, assign the verified original read-only communicator one specific message by native follow-up. Include an owner-issued stable ID, class, exact destination, text and absolute Unix expiry. A parent fallback requires affirmative proof of unavailability **before** any reservation. Preserve the same allowance. A busy destination can collect from the shared inbox.
3. Independent maintenance roots use individual on-demand grants to original roots. Verify each reverse direction separately. They have no startup fan-out, lane pass, study membership, timer delegation or implied service rights. Reviewers, optional workers and specialists cannot stand in for communicators.
4. For two ordinary managed endpoints outside bridge enrollment, retain the existing [local and linked mail](coordination.md) rules. A local managed send accepts an optional decimal string `expires` in Unix seconds. Linked messages use the original link expiry. Never send the same assignment by both systems.

## Local expiry and recovery

For local managed mail, use an exclusive Unix deadline only with readers and writers that enforce it. Fence earlier clients before using expiring local mail. Do not assume an older executable rechecks the clock after a slow lookup. A reply inherits a bounded request's deadline unless the sender chooses an earlier one.

The mailbox checks time again after authorization and attachment I/O, before committing and before releasing text. A batch must finish within every included deadline. Clock rollback or expiry during a write stops the transaction. If the commit finishes late or its reply is lost, inspect the stored envelope and original claim before doing anything else. A recorded claim, notice attempt or acknowledgment stays spent. Recover only the same owner's still-valid claim. A matching terminal acknowledgment can confirm the existing receipt without exposing text or changing its timestamp. Never send again to work around a timeout.

After a confirmed rollback, the deployment writer checks committed references and removes only the unreferenced attachment it created. Existing files and shared attachments stay in place. If the process dies or cleanup cannot be verified, keep the deployment isolated from backup and reconcile the file and ledger with the original owner. Never sweep the attachment directory or infer a failed send from a missing response.

## Send and inspect

These examples use synthetic names. The original launcher supplies a **fresh dedicated inherited socket** for each command, plus the reviewed ID and expiry. No socket path, sender flag or local username can substitute for the owner. Do not place sensitive text in command-line arguments.

```sh
harness team peer ash --owner-fd "$FD" --to elm --kind request --id "$ID" --expires "$END" --m "Check fixture" --print
harness team peer ash --owner-fd "$FD" --to elm --kind request --id "$ID" --expires "$END" --m "Check fixture" --confirm "$TICKET"
harness team peer ash --owner-fd "$FD" --status "$ID"
harness team peer elm --owner-fd "$FD" --list
harness team peer elm --owner-fd "$FD" --pickup "$ID"
harness team peer elm --owner-fd "$FD" --ack "$ID" --claim "$CLAIM"
```

Preview is read-only. Compare the destination thread, generation, class, text hash and expiry. Confirm only the identical request. Allowed peer classes are `request`, `status`, `blocker`, `handoff` and `reply`, subject to narrower grants. Peer bodies are bounded to 4096 UTF-8 bytes. A peer handoff alone conveys no source acceptance. After acknowledgment, a reverse-authorized sender can send one `--kind reply --reply-to "$ID"` with its own ID and no later expiry. Recheck the original grant too.

Managed roots use the authenticated `harness_mail` action `coordinate` with JSON text as `body`. An example preview follows. Substitute the actual grant's expiry.

```json
{"op":"bridge","request":{"op":"peer","id":"check-1","kind":"request","to":"elm","body":"Check fixture","expires":1900000000}}
```

For confirmation include `confirm` inside `request`. For a reply include `reply_to`. To read, replace the inner request with `{"op":"list"}`, `{"op":"status","id":"check-1"}`, `{"op":"pickup","id":"check-1"}` or `{"op":"ack","id":"check-1","claim":"CLAIM"}`. Managed communicators use only their authenticated `send` shape with `to` set to `bridge:elm`, the same `id` and the inner peer request as JSON text in `body`. They cannot read the destination inbox. An enrolled writer uses the bridge for all direct peer sends. Existing lane operations retain their own protocol.

### Launcher shortcuts

```sh
harness team resume ash --owner-fd "$FD" --id "$ID" --expires "$END" --m "Continue fixture" --print
harness team notify ash --owner-fd "$FD" --id "$NOTE" --expires "$END" --kind decision --m "Fixture needs review" --print
```

For either preview use the identical arguments with `--confirm "$TICKET"` in place of `--print` to authorize the action. Only an operator port can queue `--m` on the exact READY owner. The owner must atomically queue against that generation and resume it without a fresh fallback. Preserve the ID, ticket and body digest through the resumed turn. Use peer status with the operator port after a lost response. Only the original root can pick up the consumption receipt and acknowledge it against that same observed turn. The bridge never returns queued text as new input.

A human notification goes to the original root's own preauthorized service on its root port. Normalize legacy `complete` to `completion` before preview and authorization. Keep the same allowance for the same work. Once the owner has an [enrolled service ledger](service-custody.md), use the service operation alone. Disable the previous sender under the host boundary before enrollment. The managed port refuses a parallel bridge alert. Use `progress`, `stopped`, `decision` or `completion`, at most 400 characters. Progress reserves a 900-second quiet period even if the result is lost. Keep any stricter existing service policy, ledger, priority and content checks. Never use an alert for peer input, job returns or queue acknowledgments.

## Recovery

| Receipt | Next safe action |
| --- | --- |
| prepared | Original owner verifies no intent and unchanged grants. Finish only that preparation with its original confirmation. |
| inbox | Busy or waiting at reservation. No native send. Collect naturally from the same inbox after the original return. |
| queued | Hint or resume accepted by transport. Check the original recipient's receipt. No wake or task completion is implied. |
| unknown or denied | The attempt is spent. Preserve the ledger. Reconcile with the original owner and never dispatch again. Peer hints contain no body. The existing inbox item remains the sole copy available for pickup. |
| claimed | Resume the existing claim on the same root. Reconcile any actual work before acknowledgment. |
| acknowledged | Receipt of handling only. Preserve any unknown delivery outcome and independent work or approval requirements. |

Stop on expiry, stale writer, conflicting digest, missing history, unknown authority, unavailable proof or a changed family. No timer retries a message. Before refresh or rollback settle all original claims and outstanding effects with their owners, fence all access and retire the port. The managed refresh inventory refuses an attached port. Preserve the original ledger and spent IDs. Never rebuild an empty ledger to recover service.

Expiry is exclusive. A lookup that starts in time must also finish in time. Both readers recheck the clock after authority, reply ancestry and queued-turn verification, before writes and before releasing content. A clock reversal during the operation or a time earlier than a relevant recorded event stops the operation. Use status to inspect prior receipts without retrieving the text. If expiry intervenes after intent or a committed claim, keep that record and reconcile it with the original owner. An in-time pickup can recover the same unacknowledged claim. Expiry does not free the allowance.

For both fresh and recovered pickups, the managed tool and the legacy socket recheck the same deadline after encoding the response. A late response withholds the text and claim token. The original claim stays recorded. The check covers local handoff only. A slow network can still delay arrival. On a partial socket write, stop and inspect status on the original ledger. Never retry the write.

Bridge ledger version 2 records claim time with the claim. The earlier experimental version 1 lacks that evidence. Keep it for receipt inspection only and fence its older writers. Do not transfer outstanding work, reset the ledger or change its version by hand.

## Embedding contract

The trusted launcher provisions `Bridge.provision` once in an owner-only directory outside Git. Keep its SQLite file private and retain the same identity across restarts. Pin unique names, native threads, deployments, lineages, generations, original writer and authority fingerprints, optional original communicator and protocol (`legacy` or `managed`). Root model settings supply no rights. Use `bridge_gateway.Port` with the matching binding. Supply it in process as `managed.run(..., bridge_port=port)` or use `Port.legacy` inside the original compatible reader. Both readers share the same claim. Legacy text is named `message`, managed text is named `body`. The original launcher may serve a single operator or legacy request with `bridge_gateway.serve` on a private socket pair. Bind `Caller` from verified native identity or explicit operator capability before issuing the socket. Withhold the route on a stock shared server, an unmediated alternate path or an incompatible legacy format.

The host implements these operations under the same ownership fence across all clients and restarts.

- `boundary()` excludes concurrent delivery, independent old routes, grant edits, changes to jobs, waits and new generations during a request. Keep a stable allowance even if an ID or protocol changes.
- `observe(name)` verifies loaded identity, writer, policy, checkout, current jobs and original children and returns the current binding and `idle`, `busy`, `waiting` or `ready` (exact resumable). Unknown observations must fail. Mark any return awaiting original inspection as waiting.
- `grant(document)` looks up an **existing** exact instruction in the owner's private policy. Verify the sender, recipient, allowed class, consent, expiry and original native assignment. Return a `Grant` with the single immutable allowance ID, authorized route, expiry and canonical digest of that instruction. Routes are `assigned`, `unattempted-fallback`, `direct`, `on-demand`, `resume` and `notify`. Never authorize by echoing caller input. Preserve historical verification through pickup and reply.
- `submit(packet)` checks original readiness and expiry at submission, performs at most one bounded action and returns exactly the ID, ticket, thread, generation, op and status (`queued`, `sent` for human notices, or `denied`). A missing or contradictory answer leaves the intent unknown. No notification provider or arbitrary RPC is installed by this command.
- `consumed(binding,id,ticket,body_hash)` reads independent native input evidence. Require exactly one matching original turn and return `id`, `ticket`, `thread`, `generation`, `body_hash` and `turn`. No projection from a queue acknowledgment.

The fixtures in `tests/test_bridge.py` exercise these interfaces with simulated grants and native callbacks. They do not certify a particular private launcher or provider.
