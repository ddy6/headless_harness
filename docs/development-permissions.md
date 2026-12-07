# Managed development permissions

Harness 0.0.4.dev24 adds an opt-in development profile for a single managed root in a standalone Git checkout on macOS with Codex 0.174.0. Use it for teams that build packages, commit local changes, and run dashboard or service tests.

## Enable the profile

For an existing managed writable root, finish the current task and enter `/exit` in its Codex terminal. Run the following from the registered checkout after `harness status lead` reports that the writer disconnected. Substitute your root alias for `lead`.

```sh
harness permissions development lead --json
harness open lead
```

The request records the current thread, lineage, epoch, checkout identity, and permission change. Repeating the request is safe. A connected writer must disconnect before its operator can change the profile.

Give the resumed root an ordinary task. From a second shell, run `harness permissions status lead --json`. The first verified terminal turn changes the effective policy to `development` and clears `pending`. To check an existing child, ask the parent to give it a follow-up using its default sandbox. The child’s next native turn records its effective settings.

For a new root, preview the settings and launch it with the same options.

```sh
harness launch lead --managed --development --dry-run
harness open lead --managed --development
```

Use a dedicated clone whose Git directory is inside the checkout. Keep deployment state outside that checkout. Linked worktrees, shared object stores and custom Git hook directories are ineligible.

## What the team can do

- **Build and test.** The working tree is writable. Harness supplies an owner-only `.harness-scratch/tmp/` as `TMPDIR`. Put temporary builds, caches and fixtures underneath it. To keep scratch out of Git, put `/.harness-scratch/` in this clone’s `.git/info/exclude` and verify with `git check-ignore -v .harness-scratch/tmp`.
- **Stage and commit.** The profile allows writes to the index, Git objects, local branch refs and the lock and log files a commit needs. Git configuration, object-store configuration, hooks and Harness configuration remain protected.
- **Serve local fixtures.** Raw loopback access covers all local TCP ports. macOS also permits binding to a wildcard address under this grant, so bind fixture listeners explicitly to `127.0.0.1`. The proxy allows `localhost` and `127.0.0.1`. The Unix socket grant covers the private temp directory.
- **Route approval requests.** Codex uses `on-request` with `auto_review`. Ordinary in-profile commands run directly. Codex reviews escalation requests and can deny them.

## Return to ordinary workspace-write

Finish the task, exit the managed terminal, and select the narrower profile from the same checkout.

```sh
harness permissions workspace-write lead --json
harness open lead
```

After a normal terminal turn, use `harness permissions status lead --json` to confirm that `workspace-write` is effective and `pending` is false. Both changes remain in the private generation history.
