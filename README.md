# Harness

Harness is a Python 3.11+ CLI for configuring a small team of interactive Codex sessions in a trusted Git worktree. The bundled `small-team` preset defines engine and review seats, their roles and child instructions.

Development began with a disposable two-terminal experiment. Two interactive roots exchanged a decision within their original active turns on the first tested host. The compatibility report records the precise fixture, supported observations and remaining gates. [Codex 0.173.0 on macOS](docs/compatibility/codex-0.173.0-macos.md)

Harness v0.0.2 supports operator-owned terminals, manual return and session-local jobs. Its Python wheel passed configuration, role reuse, launch previews and recovery checks on four host configurations. Download the wheel and its checksum from GitHub Releases. [v0.0.2 downloads](https://github.com/ddy6/headless_harness/releases/tag/v0.0.2) · [Installation and operator guide](docs/operator-guide.md)

The 0.0.3 CLI prototype adds an unattended two-terminal check. Run `harness doctor --self-test` from any directory after installing its wheel. The command uses disposable Git worktrees and a fixture host. The live deployment uses your installed Codex CLI. [Prototype installation and live start](docs/prototype.md)

In the development checkout, `harness status engine` inspects the engine seat. It shows the recorded generation and binding, the source of its model and effort settings, each startup slot's recorded readiness, and the return mode. Use `harness status engine --json` for scripts. A new launch packet includes the exact command for its seat so a root can use the same installation from its worktree. The 0.0.3 wheel provides the whole-deployment view with `harness status --json`.

For a local rolling pilot, use a dedicated installation shared by your repositories. Each qualified update selects a new version for future CLI invocations. Running terminals retain their original installation. [Local pilot installation and updates](docs/pilot-channel.md)

## Inspect a deployment with MCP

Version 0.0.3 includes an optional local stdio server. From the wheel directory, install it with `python -m pip install './headless_harness-0.0.3-py3-none-any.whl[mcp]'`. From the source checkout, use `python -m pip install '.[mcp]'`. Configure your MCP client to launch the installed `harness-mcp` executable with arguments `["--worktree", "/absolute/path/to/worktree"]`. Supply the same `XDG_STATE_HOME` as the CLI if you use a custom state directory. Initialize the deployment with the CLI before connecting.

Both tools take an empty argument object. `harness_status` reports the number of non-retired seats recorded in the deployment ledger and the actor, return and job modes. A configured seat first enters this count when it has a ledger record. `harness_held_counts` counts the records reported by `harness doctor --ledger`, grouped by recovery category. Counts cover the deployment shared by linked worktrees. Responses use schema version 1. The server rechecks its binding on each call. A pending ledger checkpoint returns `checkpoint_required`. Use the CLI to inspect and reconcile it.

## Configure a worktree

Install the checkout into a virtual environment with `python -m pip install .`. Run the installed command from the Git worktree you want to configure.

```sh
harness init --template small-team --dry-run
harness init --template small-team
harness role list
```

The preview is read-only. An install writes `.harness/team.toml`, the instruction files under `.harness/roles/`, and the managed base to `.harness/lock.json`. The lock includes the managed file contents and role revisions. A repeat install reports unchanged files when they match the selected configuration. If a file differs from both the managed base and the proposed version, Harness blocks the update and shows both diffs.

Init also registers a private deployment for the Git common directory. Linked worktrees share its identity and an independent clone receives a fresh one. Run `harness init --dry-run --json` to inspect the deployment ID and repository-reported revision. On macOS the default state is under `~/Library/Application Support/headless-harness`. On Linux it is under `~/.local/state/headless-harness`. Set `XDG_STATE_HOME` to an absolute location outside your worktrees to choose another state root. Keep the state directory outside model-shell write access.

For a same-filesystem move of an unused deployment, run `harness rebind --from /old/path/.git --deployment ID` from the moved worktree. Harness checks the previous path, filesystem identity, object format and private ledger before accepting the move. A live or unresolved generation requires reconciliation.

Add `--json` for a schema-versioned response. Exit codes are 0 for success, 2 for validation, 3 for conflicts, 4 for an unavailable capability and 5 for an unresolved operation.

## Launch a team

With an installed, signed-in Codex CLI, use `harness doctor --host --json` to inspect the binary and available bundled model catalog. The catalog describes the local binary. Account access, effective permissions, approvals and native capacity come from the actual Codex session. `launch --dry-run --json` shows the requested settings, their sources and the requested child slots.

```sh
harness root list
harness launch engine --dry-run --json
harness launch engine
```

In a second terminal, run `harness launch review` from the same configured worktree. To use a separate existing linked worktree for that seat, set `roots.review.worktree` in `.harness/team.toml` before launch. Relative paths start at the worktree containing that manifest. Each successful launch replaces its process with interactive Codex, so the terminal keeps its usual input, resize and Ctrl-C behavior.

Run `harness status --json` in another shell to see reservations and requested startup slots. On the tested topology the operator can observe child READY directly in each terminal. Harness keeps adoption and child identity unverified in its ledger until an authenticated adapter can establish them. For an occupied or interrupted launch, inspect the original terminal and `harness doctor --ledger`. A launch recorded as `failed` means exec failed explicitly and the operator can correct the cause and try again.

Without Codex you can install the configuration, inspect it and preview launches. If Codex is present and its bundled catalog rejects the preset, update the complete portable role and seat configuration before previewing again. [Catalog compatibility and disposable walkthrough](docs/operator-guide.md#configure-and-preview-a-disposable-team)

## Local CI

Harness supports SHA-1 and SHA-256 user repositories. Its own public repository uses SHA-256. Clone the origin to inherit that format. Run `git rev-parse --show-object-format` to inspect a checkout. [GitHub repository formats](https://docs.github.com/en/repositories/creating-and-managing-repositories/about-repositories#about-sha-256-repositories)

From the repository root, create the development environment and run the same gate used for review.

```sh
python3.11 -I -m venv .venv
.venv/bin/python -I -m pip install -r requirements-dev.txt
.venv/bin/python -I scripts/ci.py
```

The command checks Ruff formatting and lint, Git diff whitespace, local Markdown links and pytest. It also builds the wheel, installs it in a clean environment and exercises the installed command in a disposable Git worktree.

GitHub Actions runs the source and wheel stages separately on Ubuntu with Python 3.11 and macOS with Python 3.12 for pull requests and pushes to `main`. The wheel stage also records the cold timings and disposable pilot. For a version tag, a separate job builds and retains an artifact after both platforms pass. [Workflow](.github/workflows/ci.yml)

## First prototype

The first working prototype is **v0.0.1**. The exact wheel opened two independently observed interactive root sessions from linked worktrees on macOS. A duplicate launch returned a conflict and preserved both reservations. Binding and child READY remain unverified in the operator-only ledger. [Release wheel and checksum](https://github.com/ddy6/headless_harness/releases/tag/v0.0.1) · [Prototype verification](docs/compatibility/codex-0.173.0-macos.md#installed-v001-prototype)

To reproduce the prototype wheel, run this command from the clean v0.0.1 tagged checkout.

```sh
.venv/bin/python -I scripts/ci.py --release-tag v0.0.1
```

The candidate build checks that the proposed tag name matches the package version and writes the tested wheel and its SHA-256 checksum to `dist/v0.0.1/`. Use that exact wheel for the two-terminal test and record its digest. Verify hosted CI on the same commit before public distribution. If a later build produces a different digest, qualify that artifact before distribution.

## Peer work and held operations

The development CLI includes an opt-in managed root mailbox for Codex 0.173.0 or 0.174.0 on macOS. In two terminals for one initialized deployment, run `harness launch engine --managed` and `harness launch review --managed`. Each terminal uses the Codex read-only permission profile with on-request approvals. Ask either root to send a message to its peer using the `harness_mail` tool. The recipient chooses when to handle the inbox reference. When the recipient is disconnected, its message remains in the durable inbox.

Use `harness status review` to inspect the recorded channel and `harness resume review --managed` to reconnect the same thread. Submit a prompt in Codex to verify the new terminal connection. You can also supply that first turn with `--prompt`. A repeated claim by that root recovers its original claim ID. The shipped v0.0.2 launcher and the default development launch remain operator-controlled. For one-shot job returns on a new read-only managed seat, add `--automatic-return`. The returned root polls the original handle and reports the result to release its reviewer. [Managed returns](docs/prototype.md#return-to-a-running-job) To let a pinned startup handler read and acknowledge claims assigned by its root, add `--delegate-mail` to the managed launch. [Delegated mail](docs/prototype.md#delegate-to-an-existing-startup-mail-handler)

To branch a connected managed root at its latest completed turn, run `harness root branch engine --as experiment` in another terminal. The new seat gets its own lineage and role assignment. Use `--dry-run` to see the selected turn. [Branching and recovery](docs/prototype.md#branch-a-managed-root)


`harness peers` lists adopted roots, and `harness peers --from engine` shows the
directional routes from an adopted engine seat. `harness inbox list [seat] --json`
shows envelope metadata and claim status. Bodies stay in private deployment
storage. An operator-only deployment can have configured seats and an empty
peer list while native binding remains unverified.

Runtime publication, claim and acknowledgment require authenticated native
actors. On the qualified operator-only topology those commands report
`unavailable` with exit code 4. Use `harness doctor --ledger --json` for held
operations and `harness doctor --migrate` for a ledger upgrade or WAL recovery.
The SQLite exchange tests exercise delivery, interruption and recovery with
fixture bindings. [Recovery guide](docs/recovery.md)

To let a new managed root edit its worktree and send peer mail, launch it with `harness launch engine --managed --workspace-write`. Existing processes keep their launch permissions. Ordinary Codex children can inherit the root’s write access. A separate read-only managed peer can use `--delegate-mail` for its enrolled handlers. [Writable managed root](docs/prototype.md#writable-managed-root)

## Returning to a running job

Keep a terminal job's session handle in the parent that started it. After the
reviewer receives the native WAIT assignment, the parent ends its turn. On the
operator-only topology, return manually in that same terminal and ask the parent
to inspect the original handle as its first action. `harness status --json`
includes `pending_returns` for cycles recorded by an authenticated adapter.
A manually assigned native WAIT can exist only in the terminal history when
that adapter is unavailable. The two-terminal compatibility report records the
observed outcomes and the limits of the exported evidence.

## Jobs and seat history

`harness jobs [seat]` shows the workload ledger. `harness job status JOB_ID` and
`harness job result JOB_ID` show the last recorded observation. Use
`harness lineage history SEAT` to follow assignments, park and resume receipts,
successor epochs and retirement, including separate lineages that reused a name.

A parked seat keeps its epoch. Refresh needs a pinned handoff, proof that the
previous native writer released its children, and verified startup of the new
writer. The successor must inspect each carried controller job. A session-local
handle stays with its original terminal. On the tested topology, job mutation
and writer transitions report unavailable. The deterministic tests exercise
these transitions against injected receipts and controllers.

## Editing and reusing a team

To create a role and use it in another repository, run these commands in the
source worktree.

```sh
harness role create analyst --from engineer
harness role save analyst --as analysis-lead
harness template save research-pair
```

In the destination repository, initialize the saved team, preview the pinned
role import, then apply it and add a seat.

```sh
harness init --template research-pair@1
harness role import analysis-lead@1
harness role import analysis-lead@1 --apply
harness root add models --role analysis-lead
harness launch models --dry-run
```

Saved templates bind each seat to the destination worktree by default. Select
another existing worktree with `harness root set models --worktree ../linked`.
Use `--dry-run` on edit commands to inspect the file diff and affected future
launches. Saving returns a pinned reference such as `analysis-lead@1`. Use the
returned revision in the destination. The examples use two repositories under
the same private state home, where the role and template library is available.
Use `harness role set analyst --model MODEL --effort EFFORT` before saving to
choose a different model and effort supported by your catalog. Review instruction
prose for private material before saving a bundle.

At child startup the parent reads the pinned slot assignment and sends its full
text directly to the clean child. From the registered worktree,
`harness child instructions --seat models --slot reviewer --json` prints the
verified instruction digest and private text. If an already-spawned child reports
a missing file, its parent can send that text in one follow-up to the same
native task. Native READY, requested settings and independently verified settings
are distinct observations. The published v0.0.1 launcher used a child-side
snapshot path. Version 0.0.2 includes the parent-side reader.

## Teams dashboard

In the local pilot, run `harness teams dashboard --open` from any directory to inspect teams, manage terminal sessions, configure roles and save reusable team presets. For a terminal snapshot, run `harness teams`. [Teams dashboard](docs/teams.md)

## Operating a deployment

Inspect held work with `harness doctor --ledger`. Back up private state and
managed files before an upgrade. Recovery opens a separate inspection copy.
The runbook covers rollback, retention and cold CLI measurements. [Recovery guide](docs/recovery.md)
