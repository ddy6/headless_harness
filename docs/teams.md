# Teams dashboard

Run this from any directory on the machine where you use Harness.

```sh
harness teams dashboard --open
```

The command opens a private loopback URL in your browser. Leave that terminal running while using the page. Choose **Refresh** to read the current inventory, expand **Root details** to inspect seats, or choose **View usage** for a team's opt-in usage aggregates. Ctrl-C closes the dashboard. Run `harness teams` for the terminal view or `harness teams --json` for a timestamped snapshot.

Teams lists repositories explicitly registered under the current Harness state home. Linked worktrees share a deployment. Identical team or directory names in unrelated repositories remain distinct by deployment ID. A moved or unavailable registration stays visible. Partial coverage means some worktrees, configurations or root assignments could not be confirmed at refresh.

**Known roots** counts current configured seats and other current ledger seats, including deployment-local forks. **Configured** counts unique aliases found in the available worktree manifests. Retired generations appear in the details and are excluded from live-root totals. Missing counts display as unavailable.

Under **Root details**, choose **Review archive** on a retired row. Check the deployment, alias, full lineage ID, final epoch and current visibility before confirming. The **Archived** view lists hidden lineages and offers **Review unarchive** to return one to Root details. Both views show the total number of retired roots and how many are archived. If a confirmation response is lost, refresh the inventory to see the recorded visibility.

From a registered worktree, use `harness root list --retired` or `harness root list --archived` to find the full ID. Use `harness root show LINEAGE` to inspect it and `harness root archive LINEAGE` or `harness root unarchive LINEAGE` to change visibility. An incomplete retirement record stays visible with the reason its visibility is held.

**Connected** means the original managed supervisor answered during this refresh with the identity of the bound generation. Detaching tmux preserves that connection. **Disconnected** means the managed supervisor recorded its disconnect. A previously bound root on an older pilot can show **connection unconfirmed** until it resumes on a version that supports this check. **Launch unresolved** includes attempted operator-only launches. Those seats may be open in their original terminals. **Awaiting verification** counts unresolved launches, unconfirmed connections and unknown seats.

For a connected Codex seat, `harness status SEAT`, the Teams dashboard and the macOS app’s seat details show the running and installed versions. A deferred update takes effect at a compatible cold reconnect. An unknown comparison means the writer admission or installed build could not be verified. You can read this status while the original terminal client is attached.

Opening the page leaves usage recording at its existing setting. Status checks run on page requests and do not submit Codex turns. Each team card links to its worktree controls. The CLI also supports terminal operations through `harness open`.

The **Graph** section on each card and team page shows the current task, its assigned seat, and its delivery or review state. Refresh to see a correction return to the builder or the coordinator close the plan. **Awaiting turn completion** means a root reported an outcome and its native turn is still pending. For a blocked graph, run `harness graph status` in that team's worktree to inspect the underlying receipt. Graph files and receipts stay in the deployment's private state.

## Manage a team

Choose **Manage team** on a team card. When multiple linked worktrees have manifests, choose the worktree you intend to edit. Its path appears on both the form and the confirmation page.

- Select a role to edit its instructions, model and reasoning effort. **Create from an existing role** copies its configuration and instruction file. Under **Root seats**, assign a role to an existing seat or add a seat. Review the proposed file diff and affected seats before confirming. Edits take effect on the next fresh launch.
- Under **Private library**, save a role with its child dependencies, or save the whole team as a preset. The review shows the versioned reference and included files. **View saved revisions** lists the latest versions. Import a role using its exact reference, such as `analysis-lead@1`. In a new Git worktree, `harness init --template research-team@1` uses the saved team layout and instructions. Worktree paths are local to the destination.
- **Review terminal action** shows what Harness can do for that seat on a supported Mac. Confirm to open macOS Terminal on the selected tmux session, attach to a verified detached writer or resume the saved generation. A seat already attached, held, or lacking sufficient evidence gives an inspection message. Closing the dashboard leaves the terminal available.

For a fresh builder, choose **workspace-write** when it needs to edit its worktree. The default is **read-only**. Review the target directory, role, model, effort, workspace access and graph enrollment before confirming. Apply the private graph before the first launch if that generation should receive assignments automatically. A reconnect uses the generation's original settings.

Start `harness teams dashboard --open --read-only` for status and usage alone. Dashboard controls use the running loopback session. Refresh the team and review again if the worktree, saved revision or seat has changed.

A versioned pilot installation can select a previously qualified Codex bundle for dashboard terminals with a `dashboard-codex` symlink in its private channel directory. The target must be the executable named `codex` inside that channel's `hosts` directory. The selected bundle applies to this dashboard process and the terminals it opens. Other installations use the Codex on their shell path.

### Read Usage by deployment

From any directory, copy the deployment ID from `harness teams --json` and run the team or seat query.

```sh
harness teams usage --deployment "$deployment" --json
harness teams usage --deployment "$deployment" --seat engine --json
```

The response includes the deployment, UTC refresh time and the same aggregate report as worktree-scoped `harness usage --json`. An unknown ID returns conflict (exit 3). An inaccessible registration or store returns unavailable (exit 4). A verified deployment without observations returns an empty report. Disabling collection preserves retained observations.

### macOS app

See [Workspace setup and recovery](workspace-setup.md) for client checks, templates, trust and interrupted operations.

From the repository root, run `sh macos/HarnessReader/build.sh` with Xcode and Swift 6 on macOS 14 or later. Open `build/HarnessReader/Harness Teams.app`, choose **Connection** (⌘,), and select the absolute path to an installed Harness CLI. Deployment-keyed Usage requires 0.0.4.dev26 or a compatible successor. Set the absolute state directory if your terminal uses a custom `XDG_STATE_HOME`. A blank field selects the platform default.

Choose a team in the sidebar or, in a narrow window, the **Team** picker. Repository names distinguish teams with the same preset name. Open **Team details** for the full deployment ID, configuration path, refresh time and retirement counts. Select a seat with the mouse or arrow keys. The row shows the reported state and role when available. Reviewing a proposal supplies the role for that seat and configuration until the next refresh or configuration change. The seat’s actions menu also opens its Usage report.

In **Usage**, choose all seats or one alias and optionally a second deployment. The comparison always shows all seats in the second deployment. The reports appear side by side when space permits and stack in narrow windows. Each has its own totals, coverage, timestamp and UTC days. Use **Refresh** (⌘R) to reread the inventory. The app stores connection settings locally and keeps report data in memory.

Each CLI read has a 12-second deadline and a 4 MiB output limit. Cancelling a read or reaching its deadline stops that CLI and its Git helpers. Quitting the app stops all active reads. Run `sh macos/HarnessReader/test.sh` for the reader checks. Swift builds separately from the Python wheel.

Select a configured worktree and choose **Review terminal** for its seat. The selected CLI must support `teams control --stdio` protocol 1 for terminal actions. Earlier reader-compatible CLIs still provide Team and Usage views. Check the proposed deployment, target worktree, generation, role and access before confirming. Fresh launches default to read-only access. Choosing **Workspace write** in the access picker requests a new preview. For a configured Claude or Qwen seat, explicitly select **Operator-controlled** and check the provider and target in the returned proposal. The provider handles interactive sign-in and permissions. Cancel with Escape. A new review starts with read-only access. Reattach and exact resume use the saved settings.

Each review opens a private helper process. Its confirmation expires after two minutes and belongs to that connection. **Window requested** means Terminal acknowledged the open request. Refresh Team to see whether the writer connected. If a confirmation is interrupted or its outcome is unresolved, inspect the original seat with `harness status SEAT --json` and the original terminal before trying another action. The terminal and its managed writer run independently of the app window.

For a local-development ZIP, run `sh macos/HarnessReader/package.sh` on the target Mac. It builds the shared **Harness Teams** Xcode scheme, verifies the local signature and prints the archive path and SHA-256. Select an installed CLI separately. The macOS app build and the Python wheel have independent CI jobs.

To check the native accessibility tree, open the app in a graphical macOS session and select a disposable deployment. From a terminal with Accessibility access, run the commands below for the selected tab. Use the same CLI and state directory as the app. On Team, expand **Team details**. On Usage, choose the same seat in both places, expand identity, coverage, counters and timing (including each UTC day), and leave the comparison team unset.

```sh
app="$PWD/build/HarnessReader/Harness Teams.app"
probe="$PWD/build/HarnessReader/AccessibilityChecks"
harness teams --json | "$probe" "$app" team "$deployment"
harness teams usage --deployment "$deployment" --seat "$seat" --json | "$probe" "$app" usage "$deployment"
```

On Team, the **Configuration worktree** picker can expose the full selected path as its accessibility value, or a unique folder name as its value and the full path in Help. The probe checks that the picker is operable, the path belongs to this deployment, and the same path appears in expanded **Team details**. It also checks each metric’s accessibility label, seat states and disclosures. On Usage, an empty deployment with **All seats** selected exercises the unavailable rate. Omit `--seat` for that check. Exit 77 means the probe needs a graphical session or Accessibility access and has not inspected the window.

## Bounded task families

A named Codex seat can opt into a private family policy before first launch. Keep the local team manifest, role instructions and worktree choices private. Review the exact checkout, managed workspace grant and role defaults. For example, with an existing name and workspace-write access, run these commands from any directory.

```sh
harness team family studio --mode optional --dry-run --json
harness team family studio --mode optional
harness team launch studio
harness team status studio --json
```

Use one startup reviewer with the wait-owner duty and one demand slot of count two with only scoped-review duties. Pin its model and effort. For a second shape use a reviewer, one startup copilot with peer-mail duty and one high-effort scoped-review demand slot of count one. Approve that seat with `harness team family workshop --mode exceptional --next-task --transfer`. Each switch is optional. Transfer also requires the copilot in the approved handler list and sibling_wait_transfer enabled. The original reviewer and a transfer-enabled copilot start read-only. The root model selects no child authority. Select `--mode off` before launch to withdraw the policy. Recheck stale worktrees or changed roles before any fresh launch. Existing generations keep their own enrollment.

The parent calls the managed harness_family tool. Reserve a unique task key before a single clean native spawn with the returned task name, agent type, model and effort. Ask for READY only. Verify ready with that intent. Use begin with that task before one bounded follow-up. Require a completed final response, then complete and accept its digest with park only once work, handles, descendants, claims and effects are settled. A parked optional child can begin another unique task. A task may inherit actual workspace writes despite read-only role configuration. Before assignment, check the observed grant. Harness compares the latest completed task turn’s saved sandbox with the enrolled profile at READY, subsequent task actions and reconnect. Missing or conflicting sandbox evidence blocks the action. Inspect the original task with its parent and keep its reservation. Tasks have no delegated WAIT, account, Git, network, descendant or peer authority. Development, Git synchronization and network grants hold task creation.

Only the owning parent may archive a parked exceptional child. Confirmation does not establish native capacity release. The next-task switch permits one new reservation after confirmed archival. Never repeat a spawn or archive on refusal, interruption or missing evidence. Inspect the original parent, task intent and native result. Keep ambiguous effects held. Use strict team resume for the same generation. At a settled seam use team refresh for a new parent and fixed roster. Retain earlier task records and keys.

The original parent assigns one running shell handle with harness_wait prepare, sends the packet once to the specified reviewer via native followup_task and yields. The reviewer owns the monotonic due time. New family packets expire 120 seconds after due unless the parent specifies an earlier or later valid cutoff. When due, call due once. Only a checked busy parent with zero dispatch attempts and an enrolled sibling permits offer. Send one native follow-up to the named sibling, which acknowledges the original cycle with accept before calling due and before the original expiry. Uncertain transfer holds both. No child terminal input or second dispatch is authorized.

The returned parent runs the exact empty-input poll supplied in the packet as its first tool and reports the observed status. A fresh running result requires a new assignment. On a missed or withdrawn unattempted return, withdraw automatic eligibility, then inspect first on the original parent and use close. Preserve unknown delivery for reconciliation. Keep legacy manual jobs on their original path.
