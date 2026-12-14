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

## Save access before the first launch

Run these commands from the registered configuration worktree. The preview names the deployment, target checkout, Git common directory and root seat. Its ticket expires after two minutes. Use the option terminator when passing the ticket.

```sh
harness access status engine --json
harness access preview engine git-sync --github-git --json
harness access apply engine --json -- "$ticket"
harness open engine --dry-run --json
```

The Teams web page and the macOS Teams seat panel offer the same repository-access preview and confirmation. Cancel a preview with `harness access cancel engine --json -- "$ticket"`. Use `harness access reset engine --json` and apply that ticket to restore the inherited launch choice. A fresh managed Codex seat inherits read-only access. An explicit `open --access` choice takes precedence for that launch.

Read-only protects the checkout. Workspace-write allows ordinary workspace edits. Development adds the local Git transaction paths and private scratch directory. Git-sync also allows HEAD updates, fetch bookkeeping and remote-tracking refs for a private standalone checkout. Shared Git directories, alternates and indirect metadata paths need separate qualification. Git configuration, hooks, tags and packed-ref rewrites stay protected. A first-time upstream save can fail locally after remote acceptance. Check the destination ref before retrying.

GitHub Git selects HTTPS on `github.com`. GitHub API selects HTTPS on `api.github.com`. The receipt lists separate fetch and push transports, checkout rules and team policy. An SSH push URL requires separate transport support. Authentication and remote write authorization depend on the existing account and branch permissions.

Saving a default targets future starts. For an existing enrolled writable family, settle and disconnect the original writer, then preview `harness access preview engine adopt --json` and apply its ticket. The requested change takes effect on a verified same-root reconnect. Changes that would require a different family-wide filesystem grant are held. Read-only narrowing uses the existing root permission receipt. Check each actor's profile, worker and observed revision after adoption.

## Recover a stopped opener

The verified stock frontend keeps its foreground terminal while it waits for input at an updater prompt. A second open identifies the pending pane. A matched preconnection exit or timeout records the opening attempt, worker, selected binary and frontend termination. Retry through the ordinary open preview after the worker closes. A partial transaction or uncertain delivery holds the generation. For older openings, use `harness recovery opening SEAT --evidence PATH --sha256 SHA256 --json` to inspect a pinned, owner-private JSON packet containing independent before, intent, settled and closed witnesses, plus the updater process observation and native call inventory. Repeat with `--apply` to record a verified reconciliation. The command checks the original private worker receipt, native family and turn frontiers, generation, graph and work ledgers. Resume through the ordinary opener after the reconciliation.

For direct evidence, the independent `native_calls` receipt must identify the original `worker_pid`, its `physical_frontend_pid` and `physical_server_pid` with `both_direct_children` true, the server process UUID, `frontend_resume_root`, `frontend_worktree` and executable `entry_sha256`. Match these to the one frontend and one server seen in `updater.physical`, the worker token and TTY, and the original intent. The multiplexer and all three processes must be distinct and stopped. Supply the complete ordered `request_headers` on connection zero starting at request 1, matching `request_counts`. Every resume needs a thread ID and one corresponding idle result in `original_thread_resumes`, including repeated restores. Match actor, thread, connection and request. The active-turn flag must be false and both ID and status must be the native log string `None`. Missing replies, settings updates, work submissions or conflicting observations keep this path blocked. Never fill missing evidence from a later attempt.

For a legacy 0.0.7.dev3 receiver with one startup reviewer on Codex 0.175.0, an independent operator can instead supply a `qualified_receiver` trace. Keep the original four snapshots. Bind the prior wheel and installed CLI, worker token and TTY, direct frontend and server observations, original IDs, admission and settled journal to the same attempt. The bounded server trace must show the complete ordered restoration, a root span under request 9, the original reviewer's explicit idle result under request 12 and the final inventory before the stock prompt. This proof relies on the verified receiver checking the original root before the reviewer. It does not reconstruct a raw root reply. A missing actor, partial trace, later work or uncertain owner keeps recovery blocked. Inspect the proof kind in the preview before applying. A successful apply consumes that opening and leaves the prior journal intact.

Check the admitted build after reconnect. The proposed installed binary may fail its copied-store check, leaving a verified retained build to open the original history. If this happens, confirm the actual writer before sending input. After a clean close a new ordinary open can qualify the newer build against the latest store. If neither build qualifies, keep the original history and restore the compatible binary or obtain a qualified recovery path. Do not clear the guard or replay the reconciliation.

See [root settings and generation history](root-settings.md) for a per-seat terminal picker, inherited defaults and handoff checks.
