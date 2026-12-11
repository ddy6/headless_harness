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

## Team network domains

Open **Network domains** in the Teams dashboard or Swift team workspace. The form
shows the deployment and checkout. Preview the exact additions or removals before
confirming. From the same registered checkout:

```sh
harness domains list
harness domains add github.com
harness domains confirm -- TICKET
harness domains remove github.com
harness domains cancel -- TICKET
```

Each ticket expires after two minutes and can be used once. Confirmation checks
the selected backend, worktree, policy sources and revision again. Linked
worktrees share a deployment's desired list. Confirm the edit from the checkout
where it was previewed. New deployments start with an empty grant list.

A saved edit takes effect on an eligible Codex actor at verified fresh startup
or cold reconnect. Active writers retain their current grant until that boundary,
including after a removal. Collect outstanding work on its original owner before
closing the writer. The domain view reports the desired revision, each actor's
current or pending status, and prior verified observations. The built-in read-only
profile keeps its network restriction. Trusted project rules can independently
permit a hostname after a team grant is removed. The panel lists local project
rule sources. Administrators can also restrict the native backend.

### Enrolled Codex terminal settings

Use the original root terminal's model, reasoning effort and Fast pickers to change that thread. The native save-default operation writes the selected preference to the Codex user configuration, which other teams using that configuration also read. A reset removes the user-layer value. After the native save, Harness reads the effective default and its source for the enrolled worktree. Status and Teams show the saved user value separately from an effective project or administrator setting. An unavailable readback is shown as unknown. The Harness seat keeps its launch settings for future generations.

Use `harness status SEAT --json` or the seat in Teams to inspect the last native thread observation, user-default save, permission selection and worker identity. In the terminal permission picker, select the generated profile described as Read Only (enrolled root). Its native identifier also appears in the verified receipt. While a permission change is pending, queued graph work waits for the original root to become eligible. A reduction waits for native readback before another turn can start. Returning to the enrolled writable profile requires a cold reconnect so Harness can verify the worktree, original children and network revision. A disconnected operator can also use `harness permissions read-only SEAT` and `harness permissions status SEAT`.

Reconnect through the saved opener or `harness resume SEAT --managed`. If the receiving catalog cannot honor the saved choice, inspect its limitation. To explicitly select a replacement use `harness resume SEAT --managed --model MODEL --effort EFFORT --tier default`. The tier also accepts `priority` or `inherit`. The original selection remains in the generation history.
