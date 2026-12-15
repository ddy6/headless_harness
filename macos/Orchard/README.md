# Harness Teams navigation prototypes

Compare **Outline** and **Wheel** on the same disposable teams. Both are standalone macOS apps. They simulate focus, review, resume and receipt checks in memory. They do not open a shell, contact a service, read a workspace, control a terminal or change the installed reader. Leave the existing reader in place for its real controls, WAIT details, reports and Usage.

## Run locally

On macOS 14 or later with the Swift 6 toolchain, run these commands from the checkout. Use a new output directory on each build. No installation is needed.

```sh
mkdir -p build
bash macos/Orchard/build.sh build/navigation
open -n build/navigation/Outline.app --args --roster 5
open -n build/navigation/Wheel.app --args --roster 5
```

The build checks the model first, then ad hoc signs and verifies both local bundles. Both use the same executable. Each bundle identifies its arrangement. The optional second build argument points to a **test-only** directory of disposable team inventories. For each of 1, 5 and 30, the test reads `teams.json` and `tasks.json` under the corresponding number. The test decodes the reader schema and checks a one-to-one mapping of synthetic deployments, seats, parents, lineages, terminals, routes and goals. Never supply operational data. The apps always generate demo IDs and have no fixture import path.

Start with 1, 5 or 30 teams. The default is five. Each roster keeps its own selection, history and receipts until you quit. To repeat a task from a clean state, quit the test app and reopen it. Closing a demo cannot undo or verify any real operation. Quit both apps to end the experiment. No selector or app replacement is involved.

## Navigate

**Outline** puts pinned teams first. A narrow window uses the Teams menu instead of the sidebar. **Wheel** centers the current team. Click a neighbor, use the arrows or drag across the strip to snap one team at a time. A supported trackpad gives an alignment tick. Reduce Motion removes travel and animated settling. Neither a gesture nor pressing a team card starts a session.

The decision banner points to the blocked deployment. Select a branch to inspect its identity, select a review link to visit the receiving team, or follow the child back to its parent. The two Birch entries have distinct shortcuts. Check the shortcut, deployment, lineage and generation. The older engine shares a lineage with its successor and stays read-only. Selecting a recent terminal only inspects it. **Focus terminal** returns to its existing simulated terminal. On a parked seat choose **Review resume**, check the exact target and explicitly choose **Simulate resume** or cancel with Escape.

Use Navigate and Simulation menus for keyboard alternatives. Find accepts a name, shortcut or demo ID. Return picks an exact shortcut or a unique result. The first team is pinned at startup.

| Operation | Shortcut |
| --- | --- |
| Find, jump to decision | ⌘F, ⌘B |
| Back, forward | ⌘[, ⌘] |
| Previous or next team | ⌥⌘←, ⌥⌘→ |
| Previous or next terminal | ⌥⌘[, ⌥⌘] |
| Builder, Review, Reader, archived Builder | ⌘1 through ⌘4 |
| Toggle child, pin team | ⌘D, ⌥⌘P |
| Focus, leave demo terminal | ⌘T, ⇧⌘W |
| Review, confirm in sheet | ⌘R, ⇧⌘R |
| Refresh snapshot | ⌘U |
| Switch to 1, 5 or 30 | ⌥⌘1 through ⌥⌘3 |

## Exercise recovery

Use Scenario or Simulation to choose a failure. Offline, denied, competing and changed-generation snapshots disable terminal actions. Removing a team or emptying the roster holds the original selection. Check the missing state before explicitly selecting any other team. Reconnect restores the original fixture. Refresh increments the snapshot and invalidates an open review. Make a new review before confirming. A cancelled or outdated review cannot create an attempt.

Try both arrangements with five teams. Select Birch, choose **Selection removed**, then click the Damson decision banner. The warning identifies the missing Birch seat separately from the Damson seat you are inspecting. Focus and resume stay disabled. Back cannot skip the unavailable Birch entry. Reconnect keeps the Damson inspection in place and restores Back to that exact Birch generation.

For the opposite direction, remove Birch again and use Back to visit Apricot. Forward is now disabled until reconnect. With **Empty roster**, neither direction is available. Compare the toolbar and Navigate menu, including their shortcuts. Blocked moves leave both stacks unchanged. An explicit inspection preserves unavailable history and never transfers a pending receipt. Reconnect restores navigation without executing an action or clearing an unknown result.

Choose **Lost resume reply** before reviewing a parked seat. Confirm once. The unknown result blocks more effects on that roster, even after switching teams. Reconnect and choose **Check receipt**. This reads the demo terminal's original completion by request ID, target and snapshot. Inspect the single receipt on the original seat. A duplicate confirmation, mismatched receipt or second check cannot add an attempt. All of this evidence is process-local. Quitting resets the simulation.

## Compare fairly

Use both apps at 550 × 680, 980 × 680 and 1280 × 800 points on each roster. Start each task on the first team. Identify the blocker and reason, inspect the Reader's parent and state, focus the last team's current engine without creating another, then independently review and resume the second team's parked seat once. For a one-team roster use that team throughout. For the child use the third team when available.

Keep the 72 task cells separate from keyboard and pointer repeats. Record first action, assistance, mistakes, reversals, end state, action count and time. Test the two similar names, back and forward, collapsed child, pinning, resize, scrolling through refresh, cancellation, interruption and repeated activation. Check tab order, visible focus, spoken labels, clipping, enlarged text, contrast, light and dark appearances and reduced motion. Distinguish first visible feedback from verified readiness. The checks run during build exercise state transitions, not real input or human discoverability. Timings in a memory-only demo do not predict backend refresh performance.
