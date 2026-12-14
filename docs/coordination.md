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

## Shared Git ownership

Choose one coordinator for the verified Git common directory. Keep raw metadata protected for every managed root. Engineers edit, test and accept their own source. A shared primary checkout has one index even when a maintenance seat has a separate ledger. The maintenance seat has no integration rights. Verify the actual loaded profiles, all other writers and any outstanding intents before enabling this broker. Keep older clients, arbitrary shells and other unmediated writers fenced. The broker cannot restrict them.

Use an isolated bare file remote outside the worktrees and an unoccupied linked integration checkout in this common directory. Put absolute canonical paths, the branch ref and an exclusive Unix expiry in the private plan's `git` object. For example, replace the paths and expiry in this fragment before preview.

```json
{
  "worktree": "/workspace/integrate",
  "remote": "/workspace/fixture.git",
  "ref": "refs/heads/integrate",
  "expires": 0
}
```

The preview binds protocol 3, current owners and physical locations. Check the ticket before apply. A previous Git plan or pending handoff stays on its original version for reconciliation. Never rewrite a stored plan or silently carry old approvals into a new protocol. A coordinator operation takes an exclusive common-directory lock. The first authorized write reserves its intent and creates a private `harness-lane-writer` digest in the Git common directory for that deployment, ledger and coordinator lineage. A conflicting, damaged or missing established pin requires owner review. Never remove a pin or lock to proceed.

Inspect `git worktree list --porcelain` for the whole common directory, including checkouts without a seat. Exactly one checkout may hold the integration branch, at the approved path. A second checkout on that branch would advance with the commit and could show staged changes even with untouched files. A cleanly detached peer or a distinct branch at the same commit can remain in place. Use a standard primary checkout and linked worktrees with direct, verifiable HEAD records. Stop for duplicate holders, stale registrations, indirect or unclear ownership, locks and unfinished operations. Leave each checkout with its owner. Never detach, switch or prune a peer to clear a hold.

The broker checks ownership at setup and source acceptance, then again under the common lock before reserving a write, applying a patch and committing. On a late failure inspect the original intent, destination index, peer HEADs and remote with their owners. Preserve partial staging and unknown receipts. Do not retry, push or accept another write while the result is uncertain.

For an optional new sibling checkout add `prepare` inside `git` with `base` (the full common local and remote commit ID), `branch` (a fresh simple branch name) and `path` (an unused absolute sibling of the integration checkout). Only the coordinator can issue `{"op":"fetch"}`, then `{"op":"worktree-add"}` once. Fetch verifies the granted remote branch at that base and creates only the fresh tracking ref under `refs/harness/`. Registration starts a new branch there without switching an existing branch. Review both receipts in `preparation`. No new lane membership follows. General fetch, remote configuration, arbitrary ref edits, hosted Git and merge remain outside this grant.

1. For a shared checkout, multiple files or unrelated staged content, declare the exact sorted tracked files on the step, for example `{"id":"format","canonical":"beta","paths":["src/format.py"]}`. Select 1–128 regular files outside hidden paths. Start with the selected files clean in both index and worktree. Keep unrelated edits with their owners. Resolve overlapping edits with the original owners before starting. Without explicit paths only one changed tracked file in a previously clean, separate lane can enter the broker.
2. Start the lane, edit and test, then run `{"op":"git-preview"}`. Inspect every selected change and evidence with the owner. A digest cannot prove authorship. Hold mixed edits within a selected file. Finish with the returned patch SHA-256 and include the complete preview as `git` on accept. Keep the exact source branch, base, index entries, worktree and accepted files through publication. The tracked binary patch limit is 1 MiB. The canonical owner signs where required. Hand off once and review the coordinator's disposition.
3. Check `harness lanes status --json`. The `delivery` map records acceptance independently of a commit. The coordinator issues `commit` and then `push` with the accepted `node` and original `request`. The broker checks ownership, clean destination, pending operations, exact staged change, single parent and remote lease. Inspect each receipt, destination ref and unresolved list. Published means the local bare destination was observed at the commit. Merge is unverified. No other publication or CI decision follows.
4. Stop on drift, a partial operation, a missing response or an unknown receipt. Preserve the original checkout, branch, index, worktree registrations and refs. Inspect the original intent and actual result with the owner. Never switch a peer's branch, remove locks, take over edits or repeat an uncertain operation. Roll back only at a settled compatible boundary.

## Bounded account batches

Keep private operator files outside Git with owner-only permissions. Use an exact directional maintenance-to-coordinator link. Both original writers must remain current, with the maintenance root outside lane scheduling. Direct connectors and shell commands are outside mediation. Network reachability grants no account, publication, CI, merge or workload authority.

1. From the coordinator deployment run `harness lanes batch-grant FILE`. Review the digest with `harness lanes batch-status --json`. The private object names `link`, `service` (gitlab or jira), `url`, `issue`, `purpose`, existing `authority`, `gates`, exclusive integer `expiry`, `completion`, ordered `operations`, `credentials` by eligible role and `ca`. Each file descriptor contains an absolute `path` and `sha256`. Use separate, pinned private header files with exactly PRIVATE-TOKEN for GitLab or Authorization for Jira. Keep credentials inside the adapter. Never change credentials to finish a held batch.
2. Use HTTPS loopback at 127.0.0.1 with an explicit port for fixtures. A separately authorized HTTPS DNS origin requires a `principals` map binding every eligible role to a distinct approved account and distinct authentication material. Verify the account mapping with the provider owner before granting even a read. No redirects, URL path, query or user information. GitLab uses `/api/v4/projects/NUMBER/issues/NUMBER` and its notes collection. Jira uses `/rest/api/3/issue/KEY-NUMBER` and its comment collection. Only use services with matching response formats. External collection checks need a complete single page, GitLab X-Total and no next page, or Jira total and zero start. Provider identity, credential provisioning and external connectivity require independent verification.
3. Choose metadata alone, metadata then comments, or both reads followed by post and readback. Only the last sequence includes `payload` with the exact approved `body`. Use a unique marker. Hold missing, duplicate, partial, foreign or mismatched results. The response bound is 256 KiB. Inspect the receipt digest, status, actor, target and expected principal against service evidence. A credential pin alone cannot establish who authenticated.

   Check that the service returns one explicit decimal Content-Length and exactly that many bytes, or HTTP/1.1 chunked encoding with complete separators, a zero chunk and a final empty line. Use plain chunk sizes without extensions or trailers. Length and chunk size fields are limited to 16 digits. The 256 KiB limit applies to the complete body after removing chunk framing. Ambiguous, close-delimited, malformed, oversized or truncated responses leave the attempt unknown even when the bytes parse as JSON.

   Stop before writing if either initial read is incomplete. A short POST response leaves the POST unknown. Only a complete, matching readback already granted to the original handler before expiry can settle it. A partial readback spends that read and leaves any unresolved write unknown. Never repeat either attempt. All new batches, including fixture and read-only batches, carry the `bounded-http-v1` framing marker. Keep older clients fenced. Earlier grants remain inspectable but cannot continue under this adapter. Preserve their original owners and records for reconciliation without rewriting grants or copying earlier receipts.

   For external Jira comments and readback, require explicit JSON integers `startAt` equal to zero and `total` equal to the number of returned comments, even on an empty page. Only the loopback fixture may omit these fields. An invalid page leaves that read unknown. Stop before posting on a failed initial read. A failed readback cannot settle a lost post. Keep the original receipts and do not repeat either action. Strict Jira collection grants carry a pagination marker. Older grants remain inspectable and require original-owner reconciliation before changing clients. Never edit the journal to add the marker.

   For a structured Jira comment, approve a document with `type` set to `doc`, integer `version` set to `1` and a nonempty `content` array. Check every nested value and array position. Object key order can differ. The values `true`, `1` and `1.0` are distinct. A type collision on the initial page stops the batch before a post. A changed response cannot confirm the post. After a lost response, only one exact document with the expected author and resource can reconcile the attempt. A conflicting copy alongside the exact document also leaves the result unknown.

   Structured grants carry a separate document marker, including on loopback. Keep earlier handlers away from these grants. A newer handler also refuses to continue an older structured grant. Preserve the original ledger and inspect earlier decisions with both owners. Do not rewrite prior evidence, add markers by hand, or create a replacement batch to repeat an uncertain action.
4. Maintenance issues `batch-request` even for reads. The coordinator issues `batch-ack` with one `handler` (maintenance or coordinator). Both use the exact `grant` digest, `link`, `role` and `op`. Only that handler may invoke the ordered operations with the `batch-` prefix. Inspect decisions and ordered attempt IDs after each step. The journal binds the exact grants and blocks older adapters from invoking new batches. Retain previous records for original-owner reconciliation. Do not mix writers.
5. Use `batch-revoke GRANT` to stop remaining access. Check the original receipts before any further batch. Missing HTTPS support before reservation preserves the next step. After reservation, expiry, offline reads or a lost response can leave an unknown. Never retry or transfer it. Only an already authorized readback by the same handler before expiry can reconcile a lost post. Inspect the unique matching body, author and resource. An unknown read or ambiguous readback stays held even after revocation. Have the coordinator and original owner reconcile against independent evidence. Do not infer another grant or a successful close.

## Other private fixture adapters

* Use `service-grant FILE` with seat, expiry and kind. The `object` fixture pins the local profile and returns only the object digest. The `ssh-status` fixture pins a loopback port, agent socket, public identity and known_hosts file and accepts only the fixed status check. Unix `status` and `notify` pin the exact private socket. The original root uses op `service` with grant, kind and stable event id. A notification also needs text of up to 400 printable characters and category progress, stopped, decision or completion. Progress has a 900-second cooldown per owner lineage. Inspect `service-status`, revoke with `service-revoke GRANT`, and use `service-ack EVENT` only after the operator acknowledges an accepted notification. Missing responses remain unknown. Never retry a spent ID.

For role-bound access, see [service custody and recovery](service-custody.md). See [named handoff rehearsal](rehearsal.md) for independent registration, private evidence and process leases.
