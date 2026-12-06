# Run development teams from a local pilot channel

One installation serves multiple trusted Git repositories. Each unrelated repository gets its own deployment and ledger. Linked worktrees share their Git repository’s deployment. Harness finds the correct deployment from your current directory and state home. Keep the same state home across terminals for a team.

## Install a qualified wheel

Use a dedicated channel directory outside your Git worktrees. From the development checkout, give the installer the exact wheel and the SHA-256 recorded in its qualification report. The command creates a versioned virtual environment, installs offline, and exercises the installed CLI before selecting it.

~~~sh
channel="$HOME/.local/share/headless-harness-pilot"
python3.11 -I scripts/pilot_channel.py --home "$channel" install "$wheel" --sha256 "$digest"
export PATH="$channel/bin:$PATH"
harness --version
~~~

Here `wheel` is the path to the qualified wheel file and `digest` is its 64-character SHA-256. Add the channel's bin directory to your usual shell path once, or link its `harness` executable into a directory already on that path. Run `harness doctor --host` to inspect the local Codex version.

## Start a team

In a new trusted Git worktree, run the commands below. Review the preview before applying the preset. In an existing deployment, begin with `harness status` and check seat availability before launching.

~~~sh
harness init --template small-team --dry-run
harness init --template small-team
harness launch engine --dry-run
harness launch review --dry-run
~~~

Run `harness launch engine` and `harness launch review` in separate terminals. The default launcher uses the operator’s Codex workspace permissions. For independent editing, create a linked review worktree, then use `harness root set review --worktree /absolute/path/to/review` before launching. Repeat initialization in an unrelated repository for a separate team. The opt-in managed launcher supports authenticated mail on macOS with Codex 0.173.0 or 0.174.0 and uses read-only filesystem access. To opt into guarded job return on a new read-only seat with a startup reviewer, use `harness launch engine --managed --automatic-return`. [Launcher modes](prototype.md)

If Codex leaves the first startup prompt queued after a submission error, keep the original terminal open and run `harness status engine` from a second shell in the same repository. Substitute the alias you launched. For a fresh managed launch, Harness reports the first refusal it observed, including the setting name or native error code when available. A seat with an attempted launch and an unverified binding is still held.

## Ship an update locally

For teams that follow work slices and review decisions, use a private graph. Each participating managed seat opts in at launch. [Graph setup and operator commands](graph.md)

Give each pilot build a new package version. Commit the source and run the following from the clean development checkout. The build produces a wheel, `SHA256SUMS` and its installed qualification report under `dist/vVERSION/`.

~~~sh
.venv/bin/python -I scripts/ci.py --pilot-wheel
~~~

Check that hosted CI passed for that commit, compare both hosted wheel digests to the local build, and exercise the feature through the installed candidate. For a behavior change affecting active teams, exercise the old and new versions against representative disposable deployment state. Promote the verified wheel with the same `install` command used for bootstrap. This switches the shared executable atomically. Everyone using the channel gets the update on their next CLI invocation. Running processes and startup packets keep their version-specific interpreters. There is no polling service or package index.

The selector checks the registry and ledger schema definitions. If either differs, use an isolated state copy to test the migration and arrange a deployment cutover. A matching schema still requires testing any changed behavior or saved-record format. Use the retained executable for a live team that needs the previous behavior.

~~~sh
python3.11 -I scripts/pilot_channel.py --home "$channel" status
"$channel/versions/$version/bin/harness" --version
python3.11 -I scripts/pilot_channel.py --home "$channel" rollback "$version"
~~~

Rollback selects a previously installed executable. Deployment data stays at its current revision. Confirm that the older version can read the current deployment state before rollback. Keep a matching backup for any data recovery. Public tagged releases have their own qualification and publication step. [Recovery](recovery.md) · [Release installation](operator-guide.md)

## Inspect observed token usage

Run `harness usage enable` in a registered deployment before starting or reconnecting its managed terminals. Use `harness usage` for the team and `harness usage --seat engine` for a root and its direct children. Add `--json` for numeric counters. Each deployment controls collection separately.

The report separates the root's own usage from its verified children's usage. Cached input and reasoning output are included in the corresponding input and output counts. A reconnect starts a new observation interval. The first snapshot establishes a baseline if earlier work may have been missed. The report shows baseline intervals and counter gaps.

Managed roots report connected and active-turn time between observed events. A verified clean exit closes an idle connected interval. An unexpected stop or a turn that ends without a matching completion leaves time after the last observation uncovered. Ordinary terminals, disconnected time and detected clock jumps contribute no time. An idle connected root accrues observed time when the next event or clean exit confirms it.

The hourly rate divides matched root and verified-child tokens by observed connected root-hours. Team rates sum the hours of each managed root. The dashboard and JSON include UTC days. A token increment that spans midnight, an unobserved interval or a clock discontinuity can remain in the token totals without contributing to the rate. The rate is unavailable until an observed span has a matched token sample.

The private store retains daily aggregates for 30 days, with separate caps of 256 tracked threads and 256 managed seats by default. Set the bounds with `harness usage enable --retention-days 7 --max-threads 64`. Reports omit expired days. The next recording write removes expired rows. `harness usage disable` stops collection and keeps retained observations available. Enabling timed collection preserves historical token counts. Dev9 and dev11 read the token counts. Timed observations begin with dev12.

Use `harness usage dashboard --to /private/path/team.html --open` to view a snapshot in your browser. Choose a fresh output filename. Add `--seat engine` to focus on a root or `--compare-worktree /path/to/another/team` to include another deployment. The HTML file works offline and contains the selected statistics.


The pilot also supports branching a connected managed root with `harness root branch engine --as experiment`. A branch can use another role and a linked Git worktree. [CLI examples and recovery](prototype.md#branch-a-managed-root)
