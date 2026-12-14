# Root settings and generation history

Run commands in the configuration checkout. Replace `review` with the seat name. Start with `harness root settings review`. It reads the selected Codex worker's catalog in the target worktree and shows the source of each default alongside the last observed session. A missing observation means unknown. You can inspect a seat before starting it.

| Scope | How to choose | Where to check |
| --- | --- | --- |
| This session | Use the original terminal's native model and effort picker (`/model`) or Fast control (`/fast`) where available. Choose the thread option. | Check the native picker and `harness status review` after the next ordinary observation. |
| Default for this root | Run `harness root settings review --pick`, choose the model, effort and tier, read the preview and confirm. Enter cancels a choice. | Run `harness root settings review --json` and `harness launch review --managed --dry-run`. |
| Native user default | Use the native save-default action only when you intend to change other sessions that use the same user file. | Check the user save and effective layer in [terminal preferences](development-permissions.md). |

In a running tmux terminal, press the prefix (usually Ctrl-b), then the colon key. For a session opened in the configuration checkout enter `display-popup -E 'harness root settings review --pick'`. Use the same installed Harness and worker as the launcher. If your current directory, PATH or version differs, use the original operator shell in the configuration checkout with the pinned executable. Do not send a shell command as a prompt or start a second writer. The session option directs you back to the original native picker.

## Preview and confirm

```sh
harness root settings review --upgrade
harness root settings review --upgrade --apply PREVIEW
harness root settings review --model gpt-6.3-astra --effort high --tier default
harness root settings review --reset
```

Replace PREVIEW with the digest printed for that exact request. The last two commands also preview only. Repeat each desired command with its own `--apply PREVIEW`. Changed files, configuration lock, target, generation, worker or catalog require a new review. Simultaneous Harness edits serialize. Resolve a pending configuration journal before another edit. If confirmation was lost, read the saved choice and lock first. Keep concurrent local work intact.

* Upgrade only a Codex root whose effective launch model is still Astra 6.2. It preserves the effort and tier. The small-team review root now starts with Astra 6.3 high. An inherited or imported 6.2 xhigh choice upgrades to 6.3 xhigh if supported. Repeat the preview for each eligible destination. Shared roles, saved templates and fixed children keep their own settings. Sol defaults stay as configured.
* Choose a supported substitute when the target lacks a model, effort or tier. Only use the literal effort `none` where advertised. An empty effort list provides no verified choice. The menu follows the local catalog. Qwen and Claude retain their provider controls.
* Tier `inherit` removes the seat tier override. `default` requests ordinary service. `priority` requires worker support. Reset removes all three seat settings and shows the inherited values. A one-launch model or effort flag overrides the next launch only. Exact resume uses the original writer's observed settings. A refresh continues the reviewed work under its own session settings.
* A supported preference change preserves identity. Keep exact worktree, role, child policy, provider, grants and branch evidence. Older approvals sealed to an entire configuration still require that exact evidence. Reconcile those before changing a sealed configuration. A client that cannot parse a tier or verify a catalog must stop. Use a compatible client at an authorized boundary.

## Repair defaults after a worker change

If several roots show an unavailable default, repair them one at a time. On the receiving worker, preview a supported choice with `harness root settings review --model gpt-6.2-sol --effort high` where available. Confirm that preview and check the saved value with `harness root settings review --json`. A reset also requires a supported inherited choice. An unaffected root can still be edited while other repairs are pending.

Use `harness launch engine --dry-run` to check an unaffected root. Launch still checks the team structure and the selected checkout. If the worker bundles every model and effort in the selected roster, an unavailable sibling alone requires no extra catalog lookup. A choice outside the bundle still needs verification in the target worktree.

Each save checks this root and its fixed child requirements in the actual checkout. The lock records all declarations, including unchanged sibling choices. A lock entry gives no launch approval. Check each sibling separately. After an interrupted save, keep the original checkout and worker and use `harness init` to finish the recorded edit. If the catalog, ownership, worker, configuration or lock changed, stop and reconcile the original evidence. Never delete the journal or replace another editor's change.

### Interrupted saves and older clients

A root settings save keeps its versioned recovery record at the shared `.harness/.pending-edit.json` path until both the manifest and lock are in place. Older clients can see the pending operation but cannot apply its files. Even an unrelated edit or `init` can encounter this stop. Leave the journal, manifest and lock together. Do not switch to another writer to bypass the refusal.

Return to the original checkout, worker build and session generation with a compatible Harness. Reconcile any intervening edits with the owner and run `harness init` once. Check the selected root with `harness root settings review --json` and confirm the other roots kept their choices. If the original conditions cannot be verified, leave the edit pending. Ordinary earlier role and seat edits still use their existing recovery format.

## Inspect before a handoff

```sh
harness lineage history review --json
harness jobs review
harness team refresh NAME --dry-run
```

Use the registered shortcut for NAME. Review predecessor and successor epochs, original parents, child duties, transitions, handoff decisions and limits, spent effects, WAIT owners and deadlines, controller operations and slot receipts. The private history shows observed settings separately from launch settings and the policy digest. Check the actual loaded profile with the owner. A disk edit cannot widen it. The graph and retained seat usage are independent readbacks. Usage follows local opt-in and retention, can span multiple generations and cannot establish remaining authority. Keep the report private.

Before park, settle session handles and pending waits with the original owner. Keep unknown sends, spawns and controller attempts held. Never repeat them to obtain a receipt. Transfer only supported durable jobs with matching fences. Reconnect without replacing the original children. A separately confirmed successor needs fresh verified startup receipts. Predecessor history stays with the original actors. Inherited slot records reserve spent ordinals without asserting a new spawn, READY, task grant or closure.

A reviewer owns the return. A communicator may accept an eligible unattempted transfer only under the approved policy. Optional families have a reviewer and up to two bounded task places. Exceptional families have a reviewer, communicator and one scoped specialist place. Task actors have no peer, timer, descendant or account role. Only the current parent may archive its completed, safely parked specialist after effects settle. A confirmed archive allows at most one replacement under that parent's approved next-task policy. Failure or uncertainty holds the attempt. Refresh does not reset the allowance. Older writers may stop at an inherited reservation. Preserve the ledger and use a compatible owner for recovery.

Before you accept a task handoff, check its final reply with the original parent. Harness checks each completed assignment against its recorded turn and reply digest. A progress message alone cannot complete a task. The direct roster and individual read must agree on the child, parent, role and state. An idle child must have no background terminals. An unloaded child still needs verifiable history and permissions.

If the roster changes, a reply disappears or the history disagrees, stop with the same owner and reserved slot. Reconcile the original evidence before parking, refresh, optional reuse or specialist archive. After an archive request with missing or contradictory confirmation, keep the attempt pending. Do not send another request or reserve a replacement. Check the original task status and archived roster with the parent.

To reverse a future default, preview reset or the previously recorded values and confirm them. Do not downgrade a writer with in-flight work or restore an old ledger over newer effects. After an uncertain launch, verify the original writer and its receipt before any action. Keep unsupported shared writers, missing history and conflicting actor or clock evidence held.
