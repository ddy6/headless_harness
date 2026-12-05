# Operator guide for Harness v0.0.2

Harness v0.0.2 configures and inspects independent Codex terminals. It supports operator-owned launches, manual return and session-local jobs. Download the Python wheel and `SHA256SUMS` from the release assets. [v0.0.2 downloads](https://github.com/ddy6/headless_harness/releases/tag/v0.0.2)

## Verify and install the release

Use Python 3.11 or newer. The wheel has no runtime Python dependencies. Run these commands from the directory containing the downloaded wheel. On Linux, use `sha256sum -c -` in place of `shasum -a 256 -c -`. Proceed after checksum verification succeeds.

```sh
harness_wheel=headless_harness-0.0.2-py3-none-any.whl
printf '%s  %s\n' 0ab88a16d45cc1dba31e670ba2f5608d2c50a84b1f3ed4d00b8177a3f31ad1f8 "$harness_wheel" | shasum -a 256 -c -
harness_demo=$(mktemp -d)
python3 -I -m venv "$harness_demo/venv"
"$harness_demo/venv/bin/python" -I -m pip install --no-index --no-deps "./$harness_wheel"
export PATH="$harness_demo/venv/bin:$PATH"
export XDG_STATE_HOME="$harness_demo/state"
harness --version
printf '%s\n' "$harness_demo"
```

Use this state home throughout the walkthrough, including in the second terminal. Existing `pipx` or `uv` users can install the same checked wheel with `pipx install --python python3 ./headless_harness-0.0.2-py3-none-any.whl` or `uv tool install --python python3 ./headless_harness-0.0.2-py3-none-any.whl` instead.

### Upgrading a v0.0.1 deployment

After installing the verified v0.0.2 wheel, run `harness --version` and `harness status --json` from the registered worktree with its original state home. A schema-3 deployment reports that it needs migration. Run `harness doctor --migrate --json` to create a pre-migration ledger backup and advance to schema 9. Run `harness doctor --ledger --json` to inspect the held operations. Reinstalling the v0.0.1 executable leaves the ledger at schema 9, which v0.0.1 cannot open. Retain the original wheel, managed files and matching state backup for rollback. [Recovery procedure](recovery.md)

## Configure and preview a disposable team

Create a new Git repository and a linked review worktree. These commands use SHA-256, with SHA-1 also supported for user repositories.

```sh
git init -b main --object-format=sha256 "$harness_demo/pilot"
git -C "$harness_demo/pilot" -c user.name='Harness Pilot' -c user.email=fixture@example.invalid -c commit.gpgsign=false commit --allow-empty -m 'Disposable pilot base'
git -C "$harness_demo/pilot" worktree add -b pilot-review "$harness_demo/review"
cd "$harness_demo/pilot"
harness doctor --host --json
harness init --template small-team --dry-run
harness init --template small-team
harness root set review --worktree ../review --dry-run
harness root set review --worktree ../review
harness launch engine --dry-run --json
harness launch review --dry-run --json
harness status --json
```

Check the selected worktree, `resolved` model and effort, `resolved.slots` and `catalog_source` in each preview. Both seats should be unlaunched after a preview. Without Codex, configuration, inspection and preview still work with the bundled offline defaults. Interactive launch requires a signed-in Codex CLI and its locally loaded policy.

Codex 0.150.1 rejected the default GPT-6 layout because its bundled catalog lacked those models. Check `host.models` in `harness doctor --host --json` before adapting the disposable team. Update `.harness/team.toml` as a single change to give every configured role and seat a model and effort available on that host. The compatible test used `gpt-5.6-luna` for `luna`, `gpt-5.6-sol` for `engineer`, `gpt-5.6-terra` for `communicator` and `gpt-5.5` for `integrator` and `deep-review`. Choose effort levels from the reported catalog and preview both seats again. Launch validates the full configuration, so a seat-level override alone cannot repair an unsupported child role.

### Launch and inspect the original terminals

When both previews pass with `cli_available` set to `true`, run `harness launch engine` from the configured pilot worktree. In a second terminal set `harness_demo` to the path printed during installation, then run the review launch. Harness opens review in the linked worktree selected in the manifest.

```sh
harness_demo=/path/printed/during/installation
export PATH="$harness_demo/venv/bin:$PATH"
export XDG_STATE_HOME="$harness_demo/state"
cd "$harness_demo/pilot"
harness launch review
```

Open a third shell while both Codex sessions remain open. Set `harness_demo`, `PATH` and `XDG_STATE_HOME` as above and enter the configured pilot worktree. Check that status shows the original engine launch as `attempted`. Then exercise the occupied-seat check and the authenticated-actor check with a synthetic message label.

```sh
harness status --json
if harness launch engine --json
then
    printf 'Expected the original engine reservation to be occupied.\n'
else
    printf 'Duplicate launch exit %s (expected 3)\n' "$?"
fi
if harness inbox claim fixture-unavailable --json
then
    printf 'Expected the actor capability to be unavailable.\n'
else
    printf 'Actor-only claim exit %s (expected 4)\n' "$?"
fi
harness status --json
```

The first refusal should report `conflict` and the second `unavailable`. Check that status still shows the original reservations. Compare requested settings with what each native terminal actually reports. A terminal can report child READY while Harness still has an unverified binding. If a launch is interrupted, inspect its original terminal and `harness doctor --ledger` before taking further action. An explicit exec failure recorded as `failed` permits a fresh attempt after correcting the cause.

If an already-spawned reviewer reports a missing instruction file, return to its original parent terminal. The parent can read `harness child instructions --seat engine --slot reviewer --json`, then send the verified instruction text in one native follow-up to that existing child. Use the current launch alias and actual native child task. The reader emits private text and validates the launch-time instruction digest. Older reservations without that digest require the matching portable role revision as well. If verification fails, preserve the original child and reconcile the snapshot before proceeding.

## Reuse a role in an independent worktree

In the third shell, keep the shared disposable state home and create a second Git repository. The example assumes a fresh library that returns `@1`. Use the revisions printed by the two save commands.

```sh
cd "$harness_demo/pilot"
harness role create analyst --from engineer
harness role save analyst --as analysis-lead
harness template save research-pair
harness role import analysis-lead@1 --apply
harness role list --json
git init -b main --object-format=sha256 "$harness_demo/reuse"
cd "$harness_demo/reuse"
harness init --template research-pair@1 --json
harness role import analysis-lead@1
harness role import analysis-lead@1 --apply
harness role list --json
harness root add models --role analysis-lead
harness launch models --dry-run --json
harness status --json
harness peers --json
harness jobs --json
```

Compare `role_revisions.analysis-lead` in the two role listings and the deployment IDs from the two repositories. The role revision should match and the independent clone or repo should have a distinct deployment ID. The new deployment can have empty peer and workload lists. Those commands show recorded bindings and workloads. A session handle from a native shell stays with its original terminal.

## Re-enter the parent and inspect its original job

Use the already running engine terminal and its existing reviewer for this part of the walkthrough. Verify the reviewer belongs to this parent and has reported READY. The 90-second marker uses two fixture scripts from the qualified source revision. In the third shell, obtain that revision in the disposable directory. For an offline walkthrough, use a local clone containing the same commit in place of the GitHub URL. [Fixture instructions](../tests/compatibility/live_wake.md)

```sh
harness_source="$harness_demo/fixture-source"
harness_revision=503b46eb19bbcab2661a067da642f06dab17b3cecf18ea0052170b1c60ebdac0
git clone --no-checkout https://github.com/ddy6/headless_harness.git "$harness_source"
git -C "$harness_source" checkout --detach "$harness_revision"
git -C "$harness_source" rev-parse --show-object-format HEAD
```

The last command should print `sha256` and the full revision above. After they match, copy the two scripts into the engine worktree.

```sh
mkdir "$harness_demo/pilot/harness-wait-fixture"
cp "$harness_source/tests/compatibility/wake_fixture.py" \
   "$harness_source/tests/compatibility/marker_job.py" "$harness_demo/pilot/harness-wait-fixture/"
```

Ask engine to start this command once through its own shell tool with a short initial yield, such as one second, to obtain a live session handle.

```sh
python3 harness-wait-fixture/wake_fixture.py harness-wait-fixture/engine-wait \
    --cycle walkthrough-engine-wait-1 --job walkthrough-engine-marker-1
```

1. Record the original handle and owning terminal. Ask that parent to assign one native WAIT to its existing reviewer as the sole owner. Include the full printed cycle ID, job ID, boot identity, monotonic clock, fixed check deadline and expiry, plus the original handle and exact parent identity. Request one zero-time status check of that parent at the deadline if the check is available. The reviewer sends zero pushes and leaves the single return allowance unspent. Have the parent end its turn and leave the terminal open.
2. After the check deadline, enter a new turn manually in the same engine terminal. Ask it to inspect the original shell handle as its first operation. Record the manual turn, first tool operation, exit status and matching `result: "finished"` job marker when each is visible.
3. If the existing child, shell handle, status tool or visible call order is unavailable, mark the corresponding observation partial. Keep the original handle and its disposition. A final completion message corroborates the result on its own. The visible tool call establishes first-operation order.

## Inspect and restore the pilot ledger

Return to the third shell with the pilot state home. Use the two unverified launch reservations as the held records for this check. Record them before and after restoring the inspection copy.

```sh
cd "$harness_demo/pilot"
harness doctor --ledger --json
harness backup --to "$harness_demo/pilot-backup"
harness recovery inspect "$harness_demo/pilot-backup"
harness restore "$harness_demo/pilot-backup" --to "$harness_demo/pilot-inspection"
harness recovery compare "$harness_demo/pilot-inspection"
harness doctor --ledger --json
```

The comparison should report no changed tables if no intervening ledger operation occurred. Keep newer state and original uncertain intents if it reports differences. Record any unexpected interruption and recovery as its own observation. The automated pilot below covers an injected process exit. [Recovery runbook](recovery.md)

For an independent walkthrough, record the wheel digest, guide revision, host and catalog, terminal and preview outcomes, errors, and any point where you needed assistance. Keep the raw observations private.

## Qualification of the 0.0.2 wheel

The wheel checked above was built from Git SHA-256 commit `503b46eb19bbcab2661a067da642f06dab17b3cecf18ea0052170b1c60ebdac0`. All four installations used that exact wheel. Each timing uses 30 successful fresh processes. Preparation ends at the dry-run response.

| Host | Catalog | Status p95 | Preparation p95 |
| --- | --- | ---: | ---: |
| Apple M1 Pro, macOS 26.2, Python 3.11.12 | Codex 0.173.0, default preset | 115.742 ms | 200.692 ms |
| Apple M1, macOS 14.2.1, Python 3.14.3 | Codex 0.150.1, compatible fixture roles | 151.547 ms | 183.686 ms |
| Hosted Ubuntu x86-64, Python 3.11 | Offline preview | 77.968 ms | 82.806 ms |
| Hosted macOS 15 arm64, Python 3.12 | Offline preview | 178.066 ms | 269.325 ms |

All four hosts met the 250 ms status and 500 ms preparation targets. The earlier 0.0.2 build exceeded the status target on hosted macOS. The corrected build passed the source checks and installed-wheel pilot on both hosted platforms. [Earlier timing run](https://github.com/ddy6/headless_harness/actions/runs/47280912706) · [Passing qualification run](https://github.com/ddy6/headless_harness/actions/runs/47282757754)

The disposable pilot previewed four seats, checked a pinned role across linked and independent repositories, and confirmed exit 4 and preserved state for 11 unavailable operations. A controlled process exit left two held reservations. The duplicate launch was refused, and isolated recovery retained both records. A read-only synthetic predecessor review left three records held and one available for review. The pilot imported no live state.

A maintainer then exercised this exact 0.0.2 wheel with step-by-step guidance. Both terminals reported READY, role reuse preserved the revision in a distinct deployment, and both expected refusals preserved the launch reservations. On manual return the original terminal reported exit 0 on its assigned handle and the matching marker finished. The visible evidence left first-tool-call order unverified. The reviewer reported skipping the due check on an unverified binding and sending zero pushes. Isolated restore preserved both held launch records. Authenticated peer work, guarded automatic wake, native retirement and durable job transfer still require native qualification. [Native evidence](compatibility/codex-0.173.0-macos.md)

## Reproduce the pinned artifact

From a clone containing the qualification commit, create a separate detached worktree. The reconstructed wheel goes under the new worktree's `dist/` directory. `--release-tag` sets the local build version and output directory.

```sh
harness_build=$(mktemp -d)
git worktree add --detach "$harness_build/source" 503b46eb19bbcab2661a067da642f06dab17b3cecf18ea0052170b1c60ebdac0
cd "$harness_build/source"
python3 -I -m venv "$harness_build/venv"
"$harness_build/venv/bin/python" -I -m pip install -r requirements-dev.txt
"$harness_build/venv/bin/python" -I scripts/ci.py --release-tag v0.0.2
```

Verify the reconstructed wheel against the fixed checksum above from its `dist/v0.0.2` directory. With that wheel installed as shown above, run the disposable qualification kit from the pinned checkout. It verifies the installed package bytes and reports unobserved native operations. Add `--no-codex` for the offline path or `--codex /absolute/path/to/codex` to select a local binary for passive probes.

```sh
"$harness_build/venv/bin/python" -I scripts/qualify.py \
  --python "$harness_demo/venv/bin/python" \
  --wheel dist/v0.0.2/headless_harness-0.0.2-py3-none-any.whl
```
