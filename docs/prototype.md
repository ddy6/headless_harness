# Historical v0.0.3 CLI prototype

The installation steps below reproduce the original v0.0.3 prototype. For the current CLI, follow the [v0.0.6 installation and support guide](releases/v0.0.6.md).

Use macOS or Linux with Python 3.11 or newer and Git with SHA-256 repository support. The terminal self-test uses POSIX pseudo-terminals. For the live launch, install Codex and sign in on the deployment host. The CLI also works with SHA-1 worktrees.

## Install and test

From the directory containing the prepared wheel and `SHA256SUMS`, verify the bytes and install into a dedicated environment. On Linux, use `sha256sum -c SHA256SUMS` for the checksum step.

```sh
shasum -a 256 -c SHA256SUMS &&
python3 -m venv "$HOME/.local/share/headless-harness-0.0.3" &&
"$HOME/.local/share/headless-harness-0.0.3/bin/python" -I -m pip install --no-index --no-deps ./headless_harness-0.0.3-py3-none-any.whl
export PATH="$HOME/.local/share/headless-harness-0.0.3/bin:$PATH"
harness --version
harness doctor --self-test
```

The self-test drives the installed CLI through setup, two simultaneous terminal launches, independent input, a duplicate launch refusal, pinned child instructions, and an authenticated-actor refusal. It creates its own Git repositories and deployment state and removes them on exit. A local stand-in receives the launch arguments, so this test requires no account. The JSON form is `harness doctor --self-test --json`.

To reproduce the wheel from a clean checkout of the matching source, run `.venv/bin/python -I scripts/ci.py --release-tag v0.0.3` with the development requirements installed. The wheel and checksum are written under `dist/v0.0.3/`.

## Launch in a live repository

In the trusted Git worktree where you want to configure the team, run these commands. Each launch takes over its own terminal.

```sh
harness doctor --host
harness init --template small-team --dry-run
harness init --template small-team
harness launch engine --dry-run
harness launch review --dry-run
harness launch engine
```

In a **second terminal**, use the same installed CLI, configured worktree and state home, then run `harness launch review`. For independent source editing, select an existing linked worktree with `harness root set review --worktree ../review` before previewing or launching. In a third shell, `harness status` shows the seats and `harness doctor --ledger` shows held operations.

The prototype supports operator-owned launches, role and team configuration, and backup and recovery. A successful launch keeps a reservation with unverified native binding. Closing a terminal can leave that seat occupied. Operator-only deployments use manual return to the original terminal for session-local jobs. Authenticated peer mail, automatic wake and transfer of running jobs require host capabilities that remain unqualified. The optional MCP server exposes read-only deployment summaries. [Operations and recovery](recovery.md) · [MCP setup](../README.md#inspect-a-deployment-with-mcp)

See [independent coordination](coordination.md) for lane owners and integration gates. The managed mail adapter commits each message before attempting a notice. A busy root can read the pending item at its next work boundary. An idle root can receive a native reference once. If the operator starts work first, the reference may join that active turn. A delivery receipt acknowledges input. The recipient claims the stored message to read and handle it. If direct delivery is unavailable or uncertain, the inbox retains the same item. A pending job return takes priority. The operator launch reports its binding and return modes through `harness status SEAT`.

### Managed root mail in the development CLI

An operator can record a directional grant between two managed roots in
different registered repositories on the same installation. From each
worktree, use `harness status SEAT --json` to obtain its deployment ID and
the seat's lineage ID and epoch. In the sending team's worktree, run:

```sh
harness peers link --source-lineage "$sender" --source-epoch "$sender_epoch" \
  --target-deployment "$other_team" --target-lineage "$recipient" --target-epoch "$recipient_epoch"
harness peers links
```

Use `harness peers unlink "$link_id"` from either endpoint's worktree to
revoke that grant. The link identifies the two original generations even
when both seats have the same alias. Create a separate grant in the other
direction to enable replies.

In an enrolled root, use `harness_mail` to send over a grant. Supply a
stable request ID so repeating the call returns the same envelope:

```json
{"action":"send","to":"link:<grant UUID>","id":"review-001","body":"Ready for slice review."}
```

The receiving root uses `list` to find its `peer:<UUID>` reference, `pickup`
to read the body, and `ack` with the returned `peer-claim:<UUID>`. To reply,
send through the reverse link with `reply_to` set to the original envelope
reference. The operator can revoke a grant while a peer is offline.
Revocation ends access to outstanding bodies. Recreating a grant gives it
a new identity.

Each team runs its own managed terminal. The sending team commits the
message, then signals the receiving terminal with its ID. The receiving
writer keeps busy mail in the inbox or starts a turn for an idle root. An open
job return takes priority. After a disconnect, resume the same root and
check its inbox. The operator can inspect incoming envelope metadata with
`harness inbox list SEAT --json`. Acknowledgment releases the retained
body and preserves the receipt.

An uncertain notice remains available for manual inbox pickup. Harness
records the native attempt once. An unresolved submission on the current
generation holds new automatic job returns across reconnects. If the original
result cannot be settled, inspect any session-local job before closing the
terminal. A verified cold resume binds a new writer endpoint and preserves
the old notice history.

The installation keeps cross-team grants and envelopes together in its
private state directory. Per-deployment backups cover the individual
deployment and exclude this shared store.

See the [Codex 0.174.0 managed host report](compatibility/codex-0.174.0-macos.md) for the tested operations.

On macOS with Codex 0.173.0 or 0.174.0, preview each seat with `harness launch SEAT --managed --dry-run`. Start the seats in their own terminals with `harness launch engine --managed` and `harness launch review --managed`. Each uses the native Codex terminal, the built-in read-only profile and on-request approvals. The managed launcher holds the connection to that terminal and registers its first verified turn. A root can use the native `harness_mail` tool to list its inbox, publish a message, claim it, read its body and acknowledge it. A correlated reply includes the original message ID. The operator can inspect envelope metadata with `harness inbox list review --json`.

Run `harness resume review --managed` after closing the review terminal. Enter an ordinary prompt to verify the new connection to the same thread. An open claim can be recovered by claiming its message ID again. A failed notice leaves the message available for pickup. The read-only managed mailbox applies to the enrolled roots. Opt-in delegated handlers are described below. Job return defaults to manual. A new read-only managed root can opt into automatic return. The default launcher continues to inherit the operator’s Codex settings. The managed path starts a Harness supervisor, a Codex app server and a foreground Codex terminal per seat.

To supply the first turn in the command itself, use `harness resume review --managed --prompt "Check your pending mail."`. A recorded endpoint shows the last enrollment. After a crash, the resume command checks the seat's local ownership lock and the native thread before accepting mail operations. Codex retains its configured provider and any separately authorized integrations. The read-only profile describes the local filesystem sandbox. The managed Harness tool grants only mailbox operations.

New managed threads offer `harness_mail` with `{"action":"pickup","id":"MESSAGE_ID"}`. The root receives the message body and its claim ID in one call. Repeating pickup before acknowledgment recovers that claim. After handling the message, use `{"action":"ack","claim_id":"CLAIM_ID"}`. Previously launched threads retain their registered tool schema and can use `claim` followed by `read`.

### Writable managed root

Use a new seat when combining worktree edits with authenticated root mail. Preview the exact seat and then launch it in its own terminal.

```sh
harness launch engine --managed --workspace-write --dry-run
harness launch engine --managed --workspace-write
```

The root can edit files in the selected worktree and use its enrolled mailbox. An operator can inspect the recorded scope with `harness status engine`. Worktree permission is selected at the original launch. `harness resume engine --managed` reconnects the original thread with that scope. An existing read-only seat resumes read-only.

The profile protects Git metadata, Harness configuration and Codex configuration, excludes system temp directories, and keeps on-request approvals. A role’s ordinary native children can inherit its worktree access. Use a read-only managed peer for delegated mail handlers.

For a dedicated development clone, opt in to the [development permission profile](development-permissions.md) to run local servers and Git transactions with Codex Auto-review.

### Change a root’s model or reasoning

The role's model and effort set the launch defaults. In the root’s Codex terminal, use `/model` to select an available model and reasoning level. For example, `/model --reasoning=high` changes effort and `/model gpt-6.2-astra --reasoning=high` changes both. The selection applies to subsequent turns. On a managed root, `harness status SEAT --json` reports the observed pair after Codex confirms the change. A managed reconnect uses the last verified pair for that generation. Child slots retain their own pinned configurations. [Codex slash commands](https://developers.openai.com/codex/cli/slash-commands)

### Delegate to an existing startup mail handler

To enroll the single-occupant startup slots named in the role’s mail-handler order, launch the receiving terminal with `harness launch engine --managed --delegate-mail`. The launcher registers a native role for each eligible slot using its pinned instructions, model and effort. Its startup prompt asks each handler to report `READY`. The launcher enables native dynamic-tool inheritance for that app server only. The ordinary managed launch gives the mailbox tool to the root.

At a work boundary, the root can call `harness_mail` with `{"action":"checkpoint"}`. Dispatch is due after 120 seconds in the active turn or when the oldest pending message reaches 300 seconds. A due checkpoint verifies an idle handler and returns its slot name and up to eight claim IDs. The root can use one native follow-up to give that batch to the named child. The child can read and acknowledge its own assigned claims. The root owns substantive replies and can still claim a pending message directly. A child with an open WAIT is unavailable for mail.

If the checkpoint response is lost, another checkpoint can return the existing owner's claim IDs. Reconcile an uncertain native follow-up before issuing another. Reconnect with `harness resume engine --managed` to reconnect to the original thread and its pinned handlers. If the reconnected terminal cannot verify the original child, the checkpoint returns `held` and each claim keeps its original owner.

## Return to a running job

On macOS with Codex 0.173.0 or 0.174.0, `harness launch engine --managed --automatic-return` opts a read-only root into one-shot job return. The seat needs one startup reviewer with the `wait-owner` duty. Use `--dry-run` to preview the launch. The root retains its original shell handle and assigns its verified reviewer the cycle and due time. A caller may supply a latest time to submit the wake. An ordinary WAIT has no expiry.

The reviewer checks the original parent after the due time. A competing human turn or withdrawal before dispatch prevents the wake. An unknown send stays recorded for reconciliation. Reconnecting preserves pending work and its handle reference.

On a guarded return, the root polls its original handle first, then calls `harness_wait` with action `report`, the cycle, the handle as a string, and the observed status. A successful report closes that WAIT and makes its reviewer available for another job. The ledger labels the inspection `parent-reported`. A missing report, mismatched handle, or unconfirmed return leaves the WAIT open. Status `running` records that the job was still running when inspected.


## Branch a managed root

On macOS with Codex 0.173.0 or 0.174.0, start from a second terminal in the initialized deployment. Supply a fresh seat alias. The source can continue working.

```sh
harness root branch engine --as experiment --dry-run
harness root branch engine --as experiment --at <completed-turn-id> --no-launch
harness status experiment
harness resume experiment --managed
```

Replace `<completed-turn-id>` with the ID from the preview, or omit `--at` to select the most recent completed turn at execution. Codex copies the conversation through that turn. Harness checks the native parent and the latest copied turn without storing messages. Without `--no-launch`, an interactive command opens the destination immediately. Outside an interactive terminal the command leaves the branch pending for a later managed resume.

A configured destination alias uses its configured role and worktree. An unconfigured alias defaults to the source role and worktree. Supply `--role <root-role>` or `--worktree /path/to/linked/worktree` to override those defaults. Harness pins the destination instructions in deployment state. The command leaves tracked project configuration untouched. The destination uses the read-only managed permission profile and on-request approvals. Harness verifies the new root’s binding on its first interactive turn. The startup instructions ask that root to spawn the children assigned by its role and report their native READY results. Inspect the terminal and each slot’s observed status separately. Previously approved role routes then apply to its new identity. The source keeps its children, jobs, waits, mail and grants. An inherited native goal is cleared on the new thread before adoption.

If the creation response is interrupted, inspect `harness status experiment` and run `harness root branch engine --as experiment --recover --no-launch`. Add `--candidate <native-thread-id>` to check a known candidate. Once a native creation may have been submitted, recovery checks persisted origin, tag and history before confirming an existing thread. An ambiguous result or a goal found during cold recovery stays held for operator inspection. Keep the pending thread unused until first adoption so its cutoff can still be verified.
