# Keep an existing native team on its original threads

Use `harness team custody` only with an original launcher that has integrated the
owner protocol below. Start with a disposable family. A stock shared app-server
cannot establish exclusive access. A second client can attach through the same
writer PID. An idle thread, a successful read or a client unsubscribe proves
nothing about other subscribers. Keep the original route if any launcher, queue,
shortcut, remote client or direct connection can bypass the gate.

This command changes which launcher may request the next exact resume. The
same private owner continues to serve the family. The command never initializes
a seat, starts a server, copies a database, imports a rollout, forks history,
replaces a child or sends a prompt. Ordinary named launches and the
[released handoff planner](rehearsal.md) remain separate. Never use a fresh
launch to work around a custody refusal.

## Review one name

Obtain the gateway from the original owner. Use its canonical private Unix
socket outside Git. A launcher can instead pass a connected Unix socket with
`--owner-fd` on a dedicated inherited descriptor. Both endpoints check the
local peer user. Keep output private. The example uses shell variables for
values read from each preceding response, never literal tokens.

```sh
harness team custody forest --gateway "$gateway"
harness team custody forest --gateway "$gateway" --status
```

The first command is a read-only preview. Check generation, owner, provider,
server build, checkout, Git common directory and binding against the owner's
inventory. Compare hashed thread, parent, source and profile fields, exact
creation seconds, archive status, slot, lifecycle and turn counts for every
actor. An idle actor needs the original writer lock. An unloaded actor needs
no lock. Historical, retired and optional bindings remain accounted for.
A clock disagreement, even one second, needs owner reconciliation. Do not
round, repair, recreate missing history or infer authority from metadata.
A missing or incomplete history page, unexpected child, ambiguous client,
different provider, changed access or pending effect blocks transfer.

Every roster entry, individual read and resumed thread must independently
match the registered ID, parent, source, creation time, provider and canonical
checkout. The host must also confirm that the thread is persistent, unforked
and unattached. Check the provider and checkout on the resume response itself.
A later matching read cannot clear a contradiction. If adoption fails, inspect
the preparation and cancel it by receipt. If either launcher has already
attempted a resume, keep the opening receipt and reconcile before interacting.

Model, effort and service tier are reported separately. Null means unobserved.
A supported change alone leaves the review valid. No old setting is sent to
the server. If `supported` is false, have the owner choose an available option
on the same root, then check the preview again. Compare `at_resume` with the
preferences after detach. Authority or lineage changes require a separate
review even if the displayed model is unchanged.

## Transfer and resume

Settle all activity with the original owner. Read the current phase and use
only the token for the indicated operation. Inspect the result of each command
before moving to the next one.

```sh
harness team custody forest --gateway "$gateway" --prepare "$review"
harness team custody forest --gateway "$gateway" --adopt "$prepared_receipt"
harness team custody forest --gateway "$gateway" --resume "$next_review"
```

Preparation reserves the exact generation and fences both routes. Adoption
compares the reservation, original writer instance, authority, ancestry and
history again, then records Harness as sole launcher. A duplicate or stale
request is refused. The successful adoption response includes `next_review`.
Save it privately with the exact name, gateway and receipt after checking the
returned binding. Use it for the last command above. A successful managed
detach supplies the following `next_review`, so daily return takes one command
on an unchanged host. Each value binds the latest receipt, writer, authority
and completed turn history. Resume repeats the full inspection under the
owner's gate before recording intent. It never applies a saved preference.

If a reply is missing, inspect status first. Never submit a second open as
a probe. Status reports durable custody only. After recovery, or when an
earlier client lacks this field, first verify the host and reconcile prior
attempts. Run a new read-only preview and inspect its `review` before a
distinct authorized resume.

The original host attaches its authenticated foreground terminal, verifies the
exact root and waits for detach. Confirm prior root and child turns before
continuing. After detach verify the new receipt, identities and expected turn
counts. On a cold start or matched client update, use the same owner ledger
and native home, a verified current server and a new preview.

## Rehearse mixed ownership

Start two independent disposable sets with equivalent marker turns, saved
choices, histories and duties. Keep a separate authority and ledger for each.
Run one set through the predecessor and transfer one family at a time in
the other. Repeat in every order. At each boundary verify the original
route for untouched families, sole new route for transferred families and
unrelated clients' inability to open the same parent. Check both directions
of the [peer bridge](peer-bridge.md) using separate grants and correlated
receipts. Keep independent maintenance outside lane rotation and startup.

For each family record the outcome, operator command count including required
previews, actual effective permissions, ancestor and turn checks, recipients,
graph position, spent resources, remaining allowance and unresolved attempts.
Exercise cancellation, unused restoration, interrupted open and recovery on
separate trials. Recheck after changing preferences during preparation, while
parked and on reconnect. Keep the newest supported choice. An unavailable
one needs an explicit replacement on the same owner. Recheck conflicting
terminal edits before changing defaults.

Record a hold for missing proof of any mandatory capability. Simulated
history, offline service results and transport receipts cannot establish
native continuity, effective access or device delivery. Require explicit
operator approval of the exact family and handoff before a real transfer.

## Lost response or interruption

Stop and run `--status` on the same gateway. Status reads the durable chain
without opening any thread. It does not attest that a host is healthy.

| Phase | Safe next step |
| --- | --- |
| `available` | Check the owner and receipt. Use a fresh preview for a distinct next operation. |
| `prepared` | Use `--cancel "$prepared_receipt"` to release this reservation to the original launcher, or confirm it once after review. |
| `transferred` | Before any open, use `--restore "$transfer_receipt"` to restore the original route if identity, authority and history still match. |
| `opening` | Both routes remain fenced. The owner must reconcile the exact attempted open, including any external effects and outstanding work. Only then use `--recover "$opening_receipt"` to record the observed history and retain the same owner. |

An opening receipt is committed **before** any possible resume. From that point
restoration is forbidden, even if a reply was lost. Recovery performs no resume
or replay. Keep uncertainty held. Never delete the ledger, clear locks, force
shutdown, resend work or switch clients to bypass a hold.

## Original launcher integration contract

1. At an exclusive installation boundary the original authority builds
   `harness.custody.Family` records from its verified registry. Include every
   root and child in parent-first order, unique slots, exact UUIDs, source,
   creation time, parent, lifecycle, archive state and effective profile pins.
   Include historical roots. Bind a stable authority and provider, positive
   generation, canonical checkout and both identities from `workspace()`.
   Compare prior turns with the owner before using `history(rpc, thread)`
   to anchor full completed native turns in oldest-first order. Compressed
   storage is supported only when the native API returns the same full pages.
   Limits are 100 actors per family and 128 pages of 64 per query.
2. Call `Registry.provision(home, families)` once under the owner's gate in the
   original private native home (mode 0700 outside Git). Reopen with
   `Registry(home)`. Protect the single original ledger and its backups.
   Receipts are append-only with predecessor hashes and a unique family nonce.
   This assumes a trusted local user and owner. It cannot defend against that
   owner replacing state, rolling back a disk or creating a parallel authority.
3. Embed `harness.custody_gateway.StdioOwner` around the original private
   `app-server --listen stdio://` process. Supply its authenticated request
   function, a current `Observation` reader, a foreground interaction callback
   and an exclusive boundary context manager. The boundary serializes every
   entry point across processes through detach and survives launcher restarts
   via the durable ledger. Deny bypasses before enabling the gateway.
   Verify actual home, running build and client, immutable registration,
   effective grants, writer instance, inventory completeness, settled state
   and current selection independently. Fail closed if these facts or native
   lock owners cannot be observed. The interaction callback receives only
   name, original root ID and attempt receipt. Return true only after verified
   detach and settlement. Supply `reconciled_attempt` only after independently
   resolving that precise interrupted attempt.
4. Route every original open through `registry.original(host, name, review)`
   using a fresh `registry.request(host, name)["review"]`. Serve each local
   operator connection once with `custody_gateway.serve(sock, registry, host)`
   using a private owner-only listener or inherited socket pair. Authorize
   each client inside the owner's trust boundary. Never expose raw RPC or
   accept a client-supplied registration or history. Keep independent
   families separate even on the same checkout. A transfer grants no new
   repository, account, service or communication rights.
