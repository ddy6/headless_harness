# Open a persistent terminal

## Before the first managed Codex launch

Run `harness launch SEAT --managed --dry-run --json` and inspect the worktree. Harness checks for an explicit trusted project entry for that exact canonical directory in the user's Codex configuration before creating a launch ticket and again before reserving the seat. A parent directory or an alias does not qualify. The preview does not grant trust.

If you have reviewed and trust this checkout, open `codex` directly in that directory with the same user and Codex home, confirm project trust there, and exit without starting work. Review the launch again. Declining or canceling this step leaves a fresh seat available. Harness never forwards project trust as a model preference. If an earlier attempt already reserved a seat, inspect `harness status SEAT --json` and reconcile the original attempt before proceeding. Changing trust cannot release a held seat.

## Claude Code operator seats

In a new deployment, `harness init --template claude-team` configures the `analysis` seat. For a custom team, set `provider = "claude"` on the root and its root role. A fresh Claude seat uses the operator's interactive terminal. Run `harness doctor --host --provider claude --json` in the environment that will open the terminal. It resolves the native `claude` executable on PATH, records its version and SHA-256, and checks local help for the launch options. A missing executable or an unsupported script wrapper leaves the seat available.

Use `harness open SEAT --dry-run --json` to review the provider, target worktree and role. Start with `harness launch SEAT`, `harness open SEAT --foreground`, or the attached tmux opener. In the Teams dashboard, review **operator-controlled** access. Harness passes the configured role instructions and any explicit model choice as arguments and leaves sign-in, project trust, and approval prompts to Claude Code. Use `harness status SEAT --json` to inspect the saved generation and distinguish requested settings from observed ones.

An attempted Claude launch holds the seat. If Claude exits unsuccessfully during `open --foreground`, Harness exits 4 (`unavailable`). The JSON receipt gives Claude’s exit status in `exit_code`. Inspect the held seat with `harness status SEAT`. Harness reports the native session ID as unverified until an adapter can corroborate it at startup and resume the same UUID in its original worktree. A session name or most-recent selector can refer to another conversation. Standalone detached launch, verified reattachment, managed access and exact resume are unavailable in this version.

On the tested macOS arm64 Claude Code 2.1.332 build, the host report identifies observations from native print mode. A completed session resumed at its exact UUID. A peer retained its own history, and a fork taken after one completed turn continued independently. The resumed print process streamed a fresh reply and reported the fixture's supplied token counts. Two fresh interactive terminals stopped at the provider connectivity check before their first model request. Harness therefore keeps Claude seats operator-controlled. Team Usage aggregates covered managed turns only.

In a Claude/Codex team, use `harness peers --from SOURCE --to TARGET --json` after both seats have a generation. Inspect each direction. The unbound Claude seat cannot receive a route grant or authenticate a mail send. For an operator handoff, use the shared graph to reserve, deliver and record each occurrence. A job result still requires its original owner and handle. See the [CLI adapter qualification recipe](cli-adapters.md) for the build checks and evidence needed to extend this behavior.

## Qwen operator seats

Install the `mixed-team` template in a new deployment with `harness init --template mixed-team`. Its `engine` seat uses Codex. Its `analysis` seat selects `provider = "qwen"` and a root role declared compatible with Qwen. Existing templates default to Codex. Use a distinct lineage for a provider handoff.

Run `harness doctor --host --provider qwen --json` to inspect the npm Qwen Code launcher and Node runtime on the terminal PATH. Use `harness launch analysis --dry-run --json` to review the worktree, model source and available operations. Launch with `harness launch analysis` or `harness open analysis --foreground`. Preview the shared opener with `harness open analysis --dry-run --json`. The tmux opener can also start an attached operator terminal. A standalone detached start requires verified reattachment and is unavailable for Qwen. In Teams, review **operator-controlled** access for a fresh Qwen seat. Managed Codex access presets require a Codex seat.

Qwen handles its own sign-in, project trust and permissions. Harness passes the role instructions through the native appended-system-prompt option and leaves the model at its native default unless the configuration or operator selects one. The instructions are arguments of the local process and are redacted in Harness previews. Use `harness status analysis --json` to inspect the saved generation and build. An attempted launch holds its seat while native identity is unverified. Inspect the original terminal after an uncertain exit. Harness currently has no qualified Qwen native binding, exact resume, managed mail, child dispatch, or attributable usage.

On the qualified Qwen build, the host report labels native ACP tool results and replayed events as transport observations. Headless counters have a separate scope. A missing total leaves token coverage unknown. Each managed operation investigated in the capability probes lists the next probe required to qualify it.

After both seats have a launch generation, inspect each direction with `harness peers --from engine --to analysis --json` and `harness peers --from analysis --to engine --json`. Both report `route_approved: false` for this mixed team. The Qwen seat lacks the verified binding required by `harness route allow`, and configuration validation rejects either direction in `routes.by_role`. Mail to or from the Qwen seat is unavailable.

For a mixed graph, the operator can reserve, deliver and complete each seat's occurrence with explicit evidence. Use `harness job status ID` to inspect the shared record and return to the owning terminal for the original job result.

Run `harness open SEAT` from an initialized project worktree. On a supported managed host, Harness uses tmux to open a fresh seat, attach to its verified terminal, or reconnect its exact disconnected generation. The tmux server belongs to the deployment. Separate Git deployments can open the same seat name independently.

```sh
harness open engine
harness open engine --detach --json
harness open engine --foreground
```

`--detach` leaves the seat available independently of the calling shell. This is also the form for a caller without a TTY. After startup, run `harness open engine` from an outer shell to attach. Use tmux’s detach key sequence, normally `Ctrl-b` then `d`, to leave the native writer running. An attach from inside another tmux client requires an outer shell. The explicit `--foreground` form uses the current interactive terminal and works without tmux for a fresh seat.

The dedicated server enables mouse scrolling. It starts with a controlled tmux configuration so global hooks and shell commands do not start unrelated work alongside the seat.

Harness uses the selected role as the terminal title. When the managed writer binds, it sets the name of that exact Codex thread and reads it back without submitting a turn. The CLI, Teams dashboard and macOS app share the opener. Reattaching or resuming an existing generation uses its saved role, even after its seat configuration changes. The generation’s `managed-role-title` history event distinguishes native name readback, tmux title configuration and a foreground title request.

A fresh managed seat accepts the usual `--workspace-write`, `--model`, `--effort`, `--delegate-mail`, `--automatic-return`, and graph enrollment options. Reopening a known live terminal uses the original writer and its existing settings. Cold reconnect uses the saved settings and original thread. Run `harness open SEAT` without launch overrides for a reconnect. The opener uses the normal launch or resume command path. An ordinary first launch retains its startup packet, and returning to an existing seat leaves the next task to the operator.

## Inspect an unresolved open

The opener combines the private creation receipt, tmux server and pane identity, a live worker lock, and the current managed writer binding before attaching to an existing terminal. Two simultaneous requests can race for ownership, but only one may create a pane. A newly created pane can still be in startup when a following open reports that it is unverified.

Use `harness status SEAT --json` from another shell when startup, attach or disconnect is uncertain. Keep the original terminal available. A managed writer opened outside the opener and an occupied operator-only seat require inspection in the original terminal. A missing pane permits an automatic reconnect only after the original managed generation has a confirmed disconnected state. A lost creation result, replaced pane, stale writer, or uncertain generation remains held for inspection.

The existing `harness launch` and `harness resume --managed` commands are also available for operators using their own terminals. `harness open --foreground` keeps the same duplicate checks. Use a normal resume only after confirming the original managed terminal has released the seat.

## Codex updates and reconnects

A live managed terminal keeps the Codex executable that opened its writer. Reattach with `harness open SEAT`. After a confirmed disconnect, the opener resolves the installed Codex again. The CLI, Teams and the worker use the same selection. Each confirmation applies to one attempt. If the executable changes after preview, request a fresh preview.

On a build change, Harness checks the local protocol, required operations and exact-thread storage readback in a disposable home. It reuses receipts for matching executable bytes, platform, package and requested capabilities. Generation history retains the launch build and records each writer separately. A busy or ambiguous original generation stays reserved. An operator can explicitly select a retained executable with `HARNESS_CODEX_EXECUTABLE` set to its absolute path. Returning to a retained host requires a compatibility check against a copy of the native data. If the installed CLI has lost its interactive interface, a cold preview identifies the verified retained executable and the reason for selecting it. The worker rechecks this selection and the original store before opening the thread. A historical generation whose launch binary and compatibility sample have both been retired can qualify the current host using a disposable copy of its original rollout. Incomplete or changed evidence requires reconciliation on the original generation.

The disposable reader preserves the recorded model provider identity. If a custom provider definition is needed for that storage check, Harness supplies a loopback-only definition in the disposable request. On reconnection, the receiving server loads the generation’s named permission table before checking the original root and each startup child against their saved grants.

Fresh writable teams with a reviewer start read-only. The broker records the original reviewer and verifies its read-only READY before transitioning the original root and checking its next turn. Writable copilot startup follows those checks. When a new writer takes over this family, it resumes the original root read-only and loads its original reviewer. It restores the saved writable root grant and verifies each actor’s effective access before opening the terminal. For a later demand child, the broker joins the original READY binding to the last completed native turn and its recorded permission profile, then checks the effective grant on the receiving writer. An unknown child or missing original grant holds the connection for inspection. Ordinary reviewer observation, writable work and guarded job return have separate requirements. Existing manual-return jobs keep their owner and handle.

After a historical team reconnects, `harness status SEAT --json` shows the original startup children observed on that connection. Harness checks the native spawn items, original child IDs, first completed replies and effective access. A historical reply such as “Ready.” can establish ordinary reviewer presence. Guarded return requires its own enrollment and exact READY evidence.

## Launch names

In an existing checkout, select the preset and the root you want to open.

```sh
harness init --template small-team --name core --seat engine
harness team name audit --seat review
```

Use the second command for an already registered seat. Check the worktree, role, model and effort before confirming. Use `--dry-run` for a preview, or `--json` for an unattended operation. If native startup instructions conflict, inspect the target checkout’s `.codex/config.toml`. Use a separate checkout or explicitly acknowledge a compatible route with `--accept-startup` during naming. Changing that file requires another review. Harness leaves separate dispatchers alone.

From any directory with the same private state home, run these commands as needed.

```sh
harness team list
harness team status core
harness team preview core --json
harness team launch core
harness team resume core
```

Launch starts the first generation, attaches the existing terminal or reconnects its verified thread. Resume requires an existing native binding. Operator-controlled providers without exact resume support still require the original terminal. A successful detached request means a pane was requested. Check status for the binding, child readiness, settings and any outstanding recovery. The existing seat commands, saved repository access and policy limits still apply. Use `--foreground` for a direct interactive terminal or `--detach` for a managed tmux pane.

An identified foreground Codex updater can wait for your choice. Skip once to keep the loaded build, or select the offered update. If the client exits, wait for the original worker to settle, then preview again and repeat the original command. Harness checks the installed executable again. Cancel through the original client. To recover a detached opening before admission use `harness team launch core --pending` or `harness open engine --pending` from its checkout. These commands can only attach the verified original pane. Leave uncertain attempts and pending work with their original owner.

Names are private to the state home. Use 1–64 ASCII letters, digits, dots, hyphens or underscores, starting with a letter or digit. Case variants identify the same shortcut. Use `harness team rename core primary` and `harness team unlink primary` to change or remove the shortcut. Unlink preserves the seat, lineage and history. After a move or retirement, verify the registration and worktree first, then unlink the old shortcut and explicitly name the intended seat.

In browser Teams, choose the configuration worktree and root in the team editor. Review the launch name, rename or unlink, then confirm. In the Mac app select the configuration worktree and seat, then choose **Name seat** or its current name. Refresh Teams after saving. Review the terminal action and verify the name, target directory and generation before opening it.

## Replace a named managed family

Run `harness team refresh core` from any directory when you need a new conversation for the same role. To return to the existing conversation use `harness team resume core`. A compatible host upgrade alone only needs resume.

1. Check the Git common directory, launch worktree, seat, original thread, policy and fixed children. Ask for the handoff at the prompt. Leave the original terminal connected. A busy root must finish its turn first.
2. Review the original owner's summary, last result, references and next decision. Confirm only when outstanding work has been reconciled. A decline at this point cancels the replacement and leaves the handoff turn in history.
3. Watch for **ready**. Harness parks the owner, reserves the next epoch, checks that the old server and frontend have stopped, and starts a new native family. The new root must complete a verification turn that repeats the reviewed next decision. Verify the new identities and settings with `harness team status core --json`. The old epoch remains in the history.

In Teams on the web or in the Mac app, choose the named seat and **Team refresh and progress**. Use **Request owner handoff**, **Read progress**, then **Confirm replacement** or **Cancel refresh**. Refreshing the page or reading status never authorizes replacement.

For scripts, use `harness team refresh core --dry-run --json` and pass the returned `refresh.review` as `--request DIGEST`. Read `--status --json` until review. Pass the reviewed `refresh.confirmation` as `--confirm TOKEN`, or the operation ID as `--cancel ID` when cancellation is available. Reuse the original ticket after a lost reply. A plain noninteractive invocation reads progress. Keep these receipts private.

### When progress stops

- An older writer, unavailable provider, changed build, unsupported family or disconnected terminal cannot prove a handoff. Reconnect the original managed Codex family first and complete a turn. Verify fixed startup roles, the saved model, service tier and enrolled permissions. Resolve pending policy changes with the original owner. A narrowed profile blocks replacement.
- Finish local processes, reviews and claimed work on the owning generation. A guarded return must close there. The new reviewer must authenticate separately on the next guarded job. Manual return stays manual. A running durable job requires a qualified controller that can fence the original lease and observe the same process on its next epoch. The stock CLI supplies no external job controller.
- Pending or unverified optional children hold replacement. Keep their history and establish closure with the original parent. A queued graph occurrence stays queued until verification. Settle active assignments or graph holds first. The next eligible turn must use the existing graph cursor.
- After an interruption, read the same operation from any client. Compare the current connection with the original endpoint. If the original disconnected after confirmation and before park, use **Cancel refresh** or `harness team refresh core --cancel OPERATION`. Cancellation checks the original generation and writer attempt under the same lock as park. It can undo only that operation’s graph hold. If progress shows `cancelling`, repeat that cancellation. Wait for `cancelled` before using `harness team resume core` to reconnect the original.
- If progress shows `verified`, the successor already completed its verification turn. Choose **Finish verified transfer** or repeat `--confirm TOKEN` to finish recording the graph and lifecycle receipts. This sends no new verification turn. Check the queued occurrence and coordinator in graph status.
- If the deployment has no graph, confirmation reserves that state. A first graph preview or apply identifies the blocking refresh. Finish it or cancel before park, then preview the plan again. A plan applied before confirmation invalidates the earlier review.
- Once park commits, inspect the recorded phase, writer, candidate, reservation and native turn. An interrupted submission, uncertain release, missing child or unverified successor can require manual reconciliation. Never start a parallel replacement, clear a reservation, edit a ledger or repeat a possible send. Disconnecting a terminal supplies no release proof.

## Choose and recover a command wait

Preview an unused managed Codex seat with `harness launch engine --managed --dry-run --json`. Open it with `harness open engine`. For a registered seat use `harness team preview NAME --json` and `harness team status NAME`. Read `harness status engine --json` or the WAIT summary in Teams. The configured policy is a request. The effective route starts as manual. A verified startup can establish native capability. Preparation checks the route again before assigning a timer. Check the owner, work class, state, fallback and next action. The due value is monotonic nanoseconds on this boot, never a calendar time.

The Teams terminal review shows the same WAIT summary when the CLI supplies it. A fresh launch estimates capability from the requested policy. Reattach uses the current generation and writer. If the summary changes before confirmation, review the action again. A native READY probe verifies the wake route. The reviewer slot can still show as unverified until WAIT preparation checks the original child and grants. A probe never assigns a timer.

| Work | Owner and next action |
| --- | --- |
| Short noninteractive command | The parent gives the initial call 10–30 seconds and allows the outer call time to finish. Return early for exit, input, approval, interruption or an earlier deadline. A completed call needs no reviewer. |
| Only exit matters | Outside a mandatory wait, collect once with empty input on the original session, bounded by the remaining budget. Keep a still-running session for explicit inspection. |
| Enrolled running session or scheduled check | Prepare immediately on the original writer. No grace poll. Assign the exact packet once to the bound idle reviewer. A pending cycle takes precedence over ordinary review, mail and graph work. Registered workloads keep their separate controller and fence. |

Command budgets are agent instructions. The broker checks the actual live session and return evidence. The fresh small and mixed templates request `wake = "auto"` in `[defaults]` and use one Luna Medium reviewer. Existing snapshots, explicit reviewer choices and approved guarded families retain their own enrollment. For a fresh seat set `wake = "manual"` to opt out, or `wake = "open"` to avoid post-turn wake. Resolve conflicts with mandatory guarded family enrollment before opening. Keep operator-controlled providers manual. Change policy only at a settled launch or reviewed refresh. A configuration edit cannot withdraw an existing obligation.

* **Native** requires the matched private client and server, a verified startup reviewer and an observed separate READY completion turn. The parent thread requests the feature. On hosts where the child inherits it, only a single-level private writer with just that family loaded is eligible. End the parent turn immediately after the direct follow-up. The reviewer makes one local timer call and returns its exact final once. No terminal input or additional sender is involved.
* **Open** uses one interruptible mailbox wait in the original turn on a compatible writer with wake off. Harness checks the original reviewer assignment, matching mailbox call and result IDs, and an unambiguous completion before accepting the first inspection. If evidence is missing, contradictory or unrelated, leave the original cycle pending for operator inspection. Do not assign another timer or switch routes. The due interval is at most 3,300 seconds with a cutoff at most one hour. Both timer routes default to a cutoff 120 seconds after due. The native cutoff is at most one day from preparation.
* **Guarded** retains the explicit `--automatic-return` and enrolled family procedure. Only a separately qualified, unattempted guarded return can use the acknowledged sibling route. Preserve lane intervals of 120, 300 and 600 seconds and any enrolled repeat rule.
* **Manual** keeps the handle with its original owner. Use this path before assignment when the provider, reviewer, clock or wake evidence is unavailable. Never switch routes after a possible delivery.

Harness checks the full feature list at launch and checks the parent and reviewer separately at preparation, timer expiry and return. Open mode requires both threads to report wake disabled. If a list is incomplete or inconsistent, keep manual ownership before assignment. After assignment, keep the original cycle and inspect its status with the operator. Do not assign a second timer.

For a fresh native launch, the separate READY completion can establish an idle boundary only after Harness checks the original spawn, reviewer, boot reply and tool-free parent turn. A queued graph assignment still requires a separate controller turn. Leave an unverified completion with its original writer. If READY arrives in the startup turn, do not assume a later automatic wake.

In automatic mode a sole startup reviewer may return READY directly or after one requested one-second native sleep. Harness verifies the recorded duration, timestamps and item against the same child and boot turn. Extra activity, an ambiguous return or an incomplete read leaves automatic wake unavailable. Exact resume can recheck the original reviewer’s identity, but cannot inherit a previous writer’s wake proof.

The session timer uses the monotonic deadline. Neither terminal text nor the host’s list of command sessions supplies a trusted early completion signal. The current session adapter has no such signal. A separately authenticated early completion could only invite inspection of the original handle. It could never replace that inspection.

On a matching final the first tool must inspect the original handle alone with empty input. Report its actual status against the same cycle. Check the exit code and output before relying on a completed job. For a running result reconcile that cycle before scheduling another. A message alone never proves exit. Leave a new user turn or unrelated review separate from the job receipt.

Some hosts protect the text of a reviewer assignment. Harness leaves that text sealed. It checks the original writer’s interaction and completion IDs, the parent’s last assignment and its receipt, the bound reviewer’s timer turn, and the single matching final before verifying the first poll. Open mode also requires the original mailbox exchange. A protected message without corroborating evidence cannot close a cycle. The stock poll and report wrappers may end in a single newline.

If the reviewer’s timer yields a running cell, the reviewer collects only that cell with `functions.wait`. Each continuation needs a fresh call ID, its matching result and the same cell ID until completion. The deadline and allowance stay fixed. A continuation never starts a new timer or collects the parent’s command. A changed cell, interruption, unrelated action or missing result leaves the original cycle pending. Do not retry the assignment.

The reviewer must finish by the time the mailbox returns or the new parent turn starts. Delivery, inspection and report must follow in order. Equal timestamps are allowed. If the history conflicts or the poll reports an error alongside a successful exit, leave the cycle pending. Preserve the original owner and receipts for reconciliation. Do not collect the handle again or assign another timer.

If you already collected the session but the report failed, keep the pending cycle with its original owner. Check the seat status and preserve the original assignment, timer, delivery and collection receipts privately. Do not poll the consumed handle again, resend the final, transfer ownership or force a close. A later install cannot recreate the original writer’s proof. Leave graph progress on hold when that proof is unavailable and review recovery with the operator.

Reopen a detached live terminal through its original seat. If a different writer holds a family member, keep that writer and use its own attachment path. Do not remove locks or restart a server. On a supported single-reviewer auto or open reconnect, the managed broker pins the receiving server, client build, endpoint and original generation. It checks both native locks independently. An idle reviewer may remain loaded on that same server while the parent unloads. The broker waits up to 150 seconds for the parent, keeps the exact resume subscription through terminal attachment and checks ownership again before admission. The CLI cannot adopt an unrelated shared daemon. Cold reconnect disables post-turn wake and requires fresh open-wait verification or manual inspection. It cannot carry an earlier wake observation or a session-local handle. If attachment fails, check status and the original writer before any further action.

Before final delivery, the original parent may use `harness_wait` action `withdraw` for the pending cycle. On a fresh terminal turn of that same writer inspect the original handle first, then use `close` with the cycle, handle and observed status. For an unconfirmed final, expired receipt, changed boot or lost writer, preserve the ledger and reconcile the original process and delivery evidence with the operator. Leave uncertain effects held. Never retry the assignment, launch a replacement job or clear the ledger. To roll back, settle obligations first and choose manual for the next eligible launch.
