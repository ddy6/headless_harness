# Coordinate independent lanes

Use disposable managed families for qualification. Keep a deployment with a serial graph on that graph. A lane plan is a separate, opt-in ledger. It never imports or runs a prototype graph.

## Enroll current owners

Start each managed root and verify the startup children, worktree and current permissions. In the registered checkout use `harness route allow SOURCE TARGET` for each reviewed direction. Include both directions between each engineer and the coordinator. The maintenance root stays in its own deployment. Use [directional links](prototype.md) separately for its original root pairs.

Keep a private JSON file outside Git. Step IDs are unique across lanes. Each step follows the previous accepted step in its lane and all IDs in its optional `after` array. A canonical owner signs after the implementer accepts the source.

```json
{
  "schema": 1,
  "coordinator": "integration",
  "lanes": [
    {"seat": "alpha", "steps": [{"id": "format", "canonical": "beta"}]},
    {"seat": "beta", "steps": [{"id": "import", "after": ["format"]}]},
    {"seat": "gamma", "steps": [{"id": "inspect"}]}
  ]
}
```

```sh
harness lanes preview "$PLAN" --json
harness lanes apply "$PLAN" "$TICKET" --json
harness lanes status --json
```

Inspect the preview's owners and scope before using its ticket. Reapplying an unchanged file with a new ticket can rebind a verified later generation at a settled boundary. Finish active handoffs and integration on their original owners first. A changed plan needs a separate review. CLI team status and Teams root details show the owner, cursor, outstanding decision and coordinator rotation.

## At an owner boundary

Use `harness status --json` to inspect the local roster, recovery holds and coordination summaries. Status reads existing service and batch records without opening a service connection. Even in a repository with no commits, Harness verifies the current worktree and checks that its branch is absent before reporting an unborn revision. If Git cannot establish that state, resolve the repository conflict before continuing.

Keep [original and managed peer routes](peer-bridge.md) on one enrolled delivery path. The independent maintenance root stays outside lane continuation and study accounting.

On the original managed root, call `harness_mail` with action `coordinate` and a JSON string as `body`. Start with `{"op":"status"}`. For example, alpha supplies `{"op":"start","lane":"alpha","occurrence":1,"id":"alpha-start-1"}`. Use a new stable ID for each subsequent decision. An identical replay returns the recorded result. Different content under that ID is refused.

1. The engineer starts, edits and tests, then issues `finish` and `accept` separately. Each carries the same lane and occurrence plus `patch` (SHA-256) and `evidence`. Preserve independent test and acceptance evidence.
2. If required, the designated source owner issues `canonical` on that lane with the same digest and its own evidence. The original engineer issues `handoff` and retains the returned request ID.
3. After inspecting the original returned handle and outstanding effects, the coordinator can issue `{"op":"pass","id":"review-1","decisions":{"alpha":{"request":"REQUEST_ID","decision":"accept","evidence":"review reference"}}}`. Each pass visits each lane once and rotates the starting seat. Omitted requests stay pending. Each decision sends a correlated reply. Only acceptance unlocks dependents. Use `revise` for another occurrence or `human` to wait for an operator. Release a reviewed stop with `harness lanes release SEAT CURRENT_OCCURRENCE EVIDENCE`.
4. For a pending native job, poll the original handle first and close its existing return. An enrolled family may include `lane` on `harness_wait` prepare for a witnessed running session and pending producer. Use 120, 300 and 600 seconds in order with a cutoff at most 120 seconds later. Before preparing the next interval, report the running result on the original parent's confirmed return turn. Harness matches the delivery receipt to that turn's verified first poll and checks the same producer, item and live handle. Closing a withdrawn return cannot authorize another interval. Only an explicitly reviewed plan with `repeat_ten` set to true permits further 600-second intervals under the same checks. Stop after the budget or on stale ownership or unknown disposition. A cursor alone supplies no background timer.

Managed mail defaults to the exact generation. Only explicit `seat:ALIAS` allows an unsent pending notice to follow the same lineage. An attempted notice stays spent. Check the inbox before acting. Claim, read and acknowledge on the original owner. An inbox acknowledgment suppresses pending input and cannot settle an unknown native send. A plan can opt into a `delegates` array of [sender, recipient] seat pairs for existing directions. Before the first follow-up or after reconnect, the parent calls coordinate with `{"op":"delegate","to":"secondary"}`, substituting the approved seat. Require a ready receipt for the original fixed communicator before giving it the native follow-up. This is a readiness check. The read-only communicator uses `harness_mail` with action `send`, the exact target, stable id and body. Each send verifies the active child invocation, original binding and approved direction again. Linked teams require independent reverse grants and one correlated reply. No peer checks run on maintenance startup.

### Blockers and returns

During a working occurrence the lane owner may report `{"op":"block","id":"blocked-1","lane":"alpha","occurrence":1,"evidence":"fixture dependency missing"}`. Keep the returned request ID. Its distinct blocked phase prevents an older coordinator from accepting it as finished source. In a finite pass, choose `revise` to return a new occurrence or `human` to hold for a reviewed release. Neither unlocks dependent work. Other lanes can finish and obtain their own decisions while this request waits. After reconnect, inspect the saved rotation, request and occurrence before continuing. Preserve the original owners until the handoff is settled.

Follow the running policy actually loaded by each family. Short completed calls need no timer. A mandatory running result requires one immediate direct native WAIT to the original reviewer and immediate parent yield. Never insert a grace poll. An existing manual policy stays manual. Use only one qualified native, open or guarded route. For guarded returns keep the original monotonic deadline, boot, cutoff and single allowance. Stop previously assigned frozen review before the review margin. At due time perform one zero-time original-parent check. Only a busy check with no dispatch reservation and an explicit family grant permits an offer to the original communicator. Offer once and make one native follow-up in that turn. The communicator explicitly accepts the same cycle. Verify the successful offer call precedes the unique interaction and retain both call receipts. Both senders stay fenced if uncertain. The new owner may perform the remaining check before the same expiry. No bounce, second timer, child terminal wake or alternative after a send attempt.

At return, inspect the exact original handle as the first action and report once. A bare blocker or message cannot authorize polling. Continue only with a live witnessed original session, connected producer and current request. Stop on an acknowledgment, received reply, withdrawal, lost producer, unknown effect or exhausted allowance. Do independent eligible work at the next natural boundary. No background supervisor is required.

## Optional local integration

In the reviewed plan, `git` has absolute `worktree` and `remote` paths, the destination `ref` under refs/heads and a Unix `expires` time. Use a clean dedicated linked integration checkout, protected workspace profiles and an isolated bare fixture remote at the same base. Keep the integration checkout free of other seat reservations, active families and parked work. A clean diff can hide an unfinished Git operation. Resolve any pending merge, rebase, cherry-pick or bisect with its original owner before enrollment or a write. The broker checks the destination again before staging, committing and publishing. It requires a single parent and the accepted change. The coordinator alone can invoke this broker. No root receives unrestricted Git metadata writes. Raw linked development, worktree registration, fetch, hosted push and merge remain outside this grant.

Before finishing, use `{"op":"git-preview"}` as the source owner and use the returned patch digest. Supply the full snapshot as `git` on accept. Only bounded tracked edits outside hidden paths are supported. After a positive disposition the coordinator issues `commit`, then `push`, each with the accepted `node` and original `request`. Check local commit and destination receipts separately. On a stale base stop for owner review. On an unknown effect preserve the checkout, index and refs and reconcile the original intent without another submission.

## Private fixture adapters

Use private operator files outside Git with owner-only permissions. Keep credentials in the adapter. These routes qualify local fixtures only. Direct connectors and shell commands remain outside mediation. No hosted write, cloud session, compute allocation or live notification is granted.

* From the coordinator deployment, `harness lanes batch-grant FILE` pins the maintenance-to-coordinator link, service (`gitlab` or `jira`), exact HTTPS loopback URL, issue path, purpose, authority, gates, expiry, completion, ordered operations, handler credential descriptors and fixture CA. File descriptors contain path and sha256. Use metadata alone, metadata then comments, or both reads followed by post and readback with an approved payload body. Inspect `batch-status` and revoke by digest with `batch-revoke GRANT`.
* Coordinate with `op`, `grant`, `link` and `role`. Maintenance uses `batch-request`. The coordinator uses `batch-ack` with exactly one `handler`, maintenance or coordinator. That handler issues the ordered operations with the `batch-` prefix. Every call rechecks the link and grant. Only the preauthorized readback can reconcile a lost post response. Retain unresolved or predecessor-owned attempts for manual investigation. No automatic takeover.
* If the handler reports that HTTPS transport is unavailable before reservation, inspect `batch-status`. The grant, signatures and earlier receipts remain unchanged. Restore TLS support on the authorized host and verify the next permitted step and expiry. If a post is already unknown, keep it with the original handler and use only the authorized readback. Never repeat the post.
* Use `service-grant FILE` with seat, expiry and kind. The `object` fixture returns a pinned local profile, path digest only. The `ssh-status` fixture pins a loopback port, agent socket, public identity and known_hosts file and accepts only the fixed status check. Unix `status` and `notify` pin the exact private socket. The original root uses op `service` with grant, kind and stable event id. A notification also needs text of up to 400 printable characters and category progress, stopped, decision or completion. Progress has a 900-second cooldown per owner lineage. Inspect `service-status`, revoke with `service-revoke GRANT`, and use `service-ack EVENT` only after the operator acknowledges an accepted notification. Missing responses remain unknown. Never retry a spent ID.

See [named handoff rehearsal](rehearsal.md) for independent registration, private evidence and process leases.
