# Rehearse a named handoff

Use disposable registrations and private evidence. An operator reviews one owner at a time.
Leave other seats on their existing launch routes. A successful comparison grants no permission
to move a live deployment, use a hosted account or restart a job.

For an existing native family with a cooperating exclusive owner, see
[in-place custody](native-custody.md). This planner still refuses native import.

## Independent seat in the same checkout

Initialize the primary deployment and define all seats in the configuration. Before naming,
configuring access or launching the independent seat, run these in its canonical checkout.

```sh
harness team sidecar care --json
harness team sidecar care --confirm REVIEW
harness team name grove --seat care
harness team status grove --json
```

Use the first result's `sidecar.review` for REVIEW. The separate deployment gets its own
ledger in the same private registry. The original alias is excluded from the primary roster.
This is a permanent registry upgrade to version 2. Keep compatible clients on every seat.
Older clients refuse this registry. Do not copy databases or change state directories to
recover it. After an interrupted confirmation check the registration and name the existing
seat. Stop on a moved checkout or conflicting identity.

Review access and the [family configuration](coordination.md) for each seat separately.
Shared registrations require protected Git metadata. Keep the independent seat out of the
lane plan. Use `harness peers --team grove links` to inspect directional grants.
Use `link --help` in place of `links` for the exact source and target arguments.
Verify both current owners before granting each direction. Revoke with
`harness peers --team grove unlink LINK_ID`. Review new identities after refresh.
A name does not authorize peer delivery.

## Administer a named service

From any directory inspect the current generation and deployment before granting a private
[fixture service](coordination.md). The grant file must use the selected seat alias
(`care` in this example). Keep the packet and the target outside Git.

```sh
harness lanes --team grove service-status --json
harness lanes --team grove service-grant /private/path/service.json --json
harness lanes --team grove service-status --json
harness lanes --team grove service-ack EVENT --json
harness lanes --team grove service-revoke GRANT --json
```

Only acknowledge an accepted notification after checking its event ID. Use the grant ID
to revoke access. Review uncertain results with the original owner and never repeat a
spent event. Revocation preserves history. A replacement generation needs fresh review.
Named commands show the selected current owner's scopes and up to 100 recent events.
Without `--team`, service administration uses the checkout's primary deployment.
Keep lane scheduling and account batch administration in the primary deployment.

## Compare and decide

1. Run `harness team migration grove --json` from any directory. Check the binding,
   checkout, configuration, family, access, domains and generation. Only an unused managed
   Codex seat may start this handoff. Resume an existing owner with `harness team resume grove`.
2. Put the mapping and its evidence in a private directory outside Git. Use owner-only,
   single-link regular files up to 64 KiB each. Set `schema` to 1, `target` to
   `migration.target_sha256`, `predecessor` to the predecessor ID and `route` to
   `live`, `import` or `released`. For a new seat with no predecessor use `initial` and
   a null predecessor. List unresolved owner decisions as IDs in `pending`.
3. Set `references` to an object keyed by `assignment`, `authority`, `history`, `effects`,
   `budget`, `gates`, `jobs`, `claims`, `timers` and `route`. Use distinct records such as
   `{"id":"task-7","sha256":"<64 lowercase hex digits>"}` for adjacent files such as
   `task-7.json`. Include `release` for a released route and applicable `comparison`, `study`,
   `checkpoint`, `acceptance`, `lane`, `artifacts` and `controller` records. Use opaque IDs and
   digests. Keep credentials, protected contents and logs out of this packet.
4. Run `harness team migration grove --file /private/path/map.json --json`. This compares
   without saving. Resolve blockers with the original owner. Import of a native identity,
   a live predecessor, missing release evidence and pending work hold the transition.
   Harness checks hashes. The operator must verify the evidence, original writer release,
   stopped grants and spent effects. References convey history only. They cannot restore
   permissions or translate a foreign budget, job, timer or cursor into active state.
5. Repeat the file command with `--prepare REVIEW` using `migration.review`. Inspect
   `migration.current` on a fresh read. Preparation holds opening. To decline use
   `harness team migration grove --withdraw TICKET` with the current ticket. Keep the
   original route and obtain a fresh review before trying another preparation.
6. After checking the unchanged owner handoff, repeat the file command with
   `--activate TICKET`. This records a decision only. Preserve the files and shortcut.
   Run `harness team launch grove --dry-run`, then `harness team launch grove`.
   Verify the new identity and children before releasing work. Activation starts a fresh
   history on first launch. For an enrolled family use `harness team refresh grove` for
   a successor and `harness team resume grove` for exact reconnect.

After a lost result read the current decision and team status first. After activation
reconcile forward. Restore exact evidence if it drifted. Stop on missing owner proof,
an unresolved writer, stale identity or unknown effect. Never replay a send, fence or job.
A detach alone proves neither writer exit nor restoration of automatic return. Confirm the
original handle and a subsequent authenticated return before relying on it.

### Recover a changed policy before first launch

An access or deployment domain edit advances its revision even when you restore
the original values. If the seat was already activated and has never opened,
the original owner can review those revisions without withdrawing the release.

1. Read `harness team migration grove --json` and `harness team status grove --json`.
   Check the active decision, the original release, the absence of a generation
   and the current access and domain lists. Resolve any pending opening with its
   original owner. Leave broader grants, changed bindings and changed evidence on hold.
2. Keep the approved file and references intact. Make a new owner-only file
   next to it changing only `target` to the current `migration.target_sha256`.
   Compare with `harness team migration grove --file /private/path/next.json --json`.
   Verify the predecessor, all evidence digests and both revisions. Only an unchanged
   or reduced domain set and the same access mode with equal or fewer hosts, or
   a return to read-only access, can proceed. Stop if any blocker remains.
3. With the owner's approval, repeat the comparison command with
   `--reconcile REVIEW` using `migration.reconcile_review`. This appends an activated
   decision linked to the prior ticket. It starts no process and changes no grants.
   If the result is lost, read the current decision and check `current.supersedes`
   and the new target before continuing. Preserve all packets.
4. Preview `harness team launch grove --dry-run`, then open once by name. If an
   opening or lineage already exists, return to its original terminal or use the
   exact resume path. Never edit the ledger or create a second seat to recover.

## Optional local process lease

Only use an independently verified, confined controller with atomic epoch fencing and
an already running process. The operator owns controller verification. A shared key
authenticates the exchange but cannot prove confinement. Keep session-only handles with
the original parent through completion.

Use `harness team controller grove --file /private/path/grant.json --json` on an admitted
independent root. Verify the review and repeat with `--confirm REVIEW`. Supply exactly
`controller`, `job`, `process` (pid, started, boot_id), `checkpoint`, `grant`, `deployment`,
`lineage`, `epoch`, `thread`, `endpoint`, `key_file`, `key_digest` and `expiry`.
Use absolute private paths for the owner Unix socket and 32-byte key. Use SHA-256 for the
checkpoint, grant and key digest. Expiry is Unix time in whole seconds within one day.
The approval pins the socket and one lineage for one transition. Reconnect the original
writer. On its authenticated `harness_mail` coordinate route submit
`{"op":"process-register","job":"task-7"}` once. Inspect via `process-status` with the same
job. The controller owns the process throughout. Leave more than a minute of validity
before refresh. On expiry, changed socket, failed inspection or ambiguous transfer, stop
and reconcile with that controller. Never launch a replacement process.

The socket accepts one newline-delimited JSON envelope per connection. The request
contains operation (inspect or fence), nonce, epoch and scope (the grant excluding endpoint,
key_file and key_digest). The envelope contains request and mac. The response envelope
contains response and mac. The response contains epoch, process, checkpoint, state,
exit_code and receipt (SHA-256). Inspect the same epoch for running with null exit or
finished with integer exit. Fence once to the immediate next epoch while running.
Use hex HMAC-SHA256 over compact sorted ASCII JSON of `["request",request]` and
`["response",[request,response]]` respectively. Validate scope, expiry, nonce and the
current lease at the controller before acting. Persist the transition before replying.
