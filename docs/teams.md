# Teams dashboard

Run this from any directory on the machine where you use Harness.

```sh
harness teams dashboard --open
```

The command opens a private loopback URL in your browser. Leave that terminal running while using the page. Choose **Refresh** to read the current inventory, expand **Root details** to inspect seats, or choose **View usage** for a team's opt-in usage aggregates. Ctrl-C closes the dashboard. Run `harness teams` for the terminal view or `harness teams --json` for a timestamped snapshot.

Teams lists repositories explicitly registered under the current Harness state home. Linked worktrees share a deployment. Identical team or directory names in unrelated repositories remain distinct by deployment ID. A moved or unavailable registration stays visible. Partial coverage means some worktrees, configurations or root assignments could not be confirmed at refresh.

**Known roots** counts current configured seats and other current ledger seats, including deployment-local forks. **Configured** counts unique aliases found in the available worktree manifests. Retired generations appear in the details and are excluded from live-root totals. Missing counts display as unavailable.

**Connected** means the original managed supervisor answered during this refresh with the identity of the bound generation. Detaching tmux preserves that connection. **Disconnected** means the managed supervisor recorded its disconnect. A previously bound root on an older pilot can show **connection unconfirmed** until it resumes on a version that supports this check. **Launch unresolved** includes attempted operator-only launches. Those seats may be open in their original terminals. **Awaiting verification** counts unresolved launches, unconfirmed connections and unknown seats.

Opening the page leaves usage recording at its existing setting. Status checks run on page requests and do not submit Codex turns. The page provides status and navigation. Terminal operations are available separately through `harness open`.
