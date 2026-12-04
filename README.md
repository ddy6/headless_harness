# Harness

Harness is a Python 3.11+ CLI for configuring a small team of interactive Codex sessions in a trusted Git worktree. The bundled `small-team` preset defines engine and review seats, their roles and child instructions.

Development began with a disposable two-terminal experiment. Two interactive roots exchanged a decision within their original active turns on the first tested host. The compatibility report records the precise fixture, supported observations and remaining gates. [Codex 0.173.0 on macOS](docs/compatibility/codex-0.173.0-macos.md)

The 0.0.2 local candidate includes role reuse, ledger recovery and a disposable four-seat qualification kit. The first published prototype is v0.0.1. [Candidate operator guide](docs/operator-guide.md) · [Published prototype](https://github.com/ddy6/headless_harness/releases/tag/v0.0.1)

## Configure a worktree

Install the checkout into a virtual environment with `python -m pip install .`. Run the installed command from the Git worktree you want to configure.

```sh
harness init --template small-team --dry-run
harness init --template small-team
harness role list
```

The preview is read-only. An install writes the manifest to `.harness/team.toml`, instructions under `.harness/roles/`, and the managed base and role revisions to `.harness/lock.json`. A repeat install reports unchanged files. If a managed file has local edits, Harness stops before applying the update and shows changes from the recorded base to both the local and proposed files. Preserve any wanted edits before resolving the conflict.

Init also registers a private deployment for the Git common directory. Linked worktrees share its identity and an independent clone receives a fresh one. Run `harness init --dry-run --json` to inspect the deployment ID and repository-reported revision. On macOS the default state is under `~/Library/Application Support/headless-harness`. On Linux it is under `~/.local/state/headless-harness`. Set `XDG_STATE_HOME` to an absolute location outside your worktrees to choose another state root. Keep the state directory outside model-shell write access.

For a same-filesystem move of an unused deployment, run `harness rebind --from /old/path/.git --deployment ID` from the moved worktree. Harness checks the previous path, filesystem identity, object format and private ledger before accepting the move. A live or unresolved generation requires reconciliation.

Add `--json` for a schema-versioned response. Exit codes are 0 for success, 2 for validation, 3 for conflicts, 4 for an unavailable capability and 5 for an unresolved operation.

## Launch a team

With an installed, signed-in Codex CLI, use `harness doctor --host` to inspect the binary, bundled model catalog and supported modes. The host supplies its effective permissions, approvals and native capacity. The resolved preset gives each root its requested settings and startup roster.

```sh
harness root list
harness launch engine --dry-run
harness launch engine
```

In a second terminal, run `harness launch review` from the same configured worktree. To use a separate existing linked worktree for that seat, set `roots.review.worktree` in `.harness/team.toml` before launch. Relative paths start at the worktree containing that manifest. Each successful launch replaces its process with interactive Codex, so the terminal keeps its usual input, resize and Ctrl-C behavior.

Run `harness status --json` in another shell to see reservations and requested startup slots. On the tested topology the operator can observe child READY directly in each terminal. Harness keeps adoption and child identity unverified in its ledger until an authenticated adapter can establish them. An occupied or interrupted launch remains inspectable. A definite failure to execute the binary can be corrected and launched again.

## Local CI

The public Harness repository uses Git's SHA-256 object format. Clone the origin to inherit that format. For an independently initialized checkout intended to push here, use `git init -b main --object-format=sha256`. Run `git rev-parse --show-object-format` to inspect a checkout. GitHub documents Git 2.30+ for SHA-256 and 2.41+ for cloning an empty SHA-256 repository. [GitHub repository formats](https://docs.github.com/en/repositories/creating-and-managing-repositories/about-repositories#about-sha-256-repositories)

From the repository root, create the development environment and run the same gate used for review.

```sh
python3.11 -I -m venv .venv
.venv/bin/python -I -m pip install -r requirements-dev.txt
.venv/bin/python -I scripts/ci.py
```

Run the last command before committing and pushing each build slice. It checks Ruff formatting and lint, Git diff whitespace, local Markdown file links and the pytest suite. CI builds the wheel, installs it in a clean environment and exercises the installed command in a separate Git worktree, including preview, init, role listing and repeat init.

GitHub Actions invokes the same command on Ubuntu with Python 3.11 and macOS with Python 3.12 for pull requests and pushes to `main`. A version tag runs both checks before building and retaining the candidate artifact. [Workflow](.github/workflows/ci.yml)

## First prototype

The first working prototype is **v0.0.1**. The exact wheel opened two independently observed interactive root sessions from linked worktrees on macOS. A duplicate launch returned a conflict and preserved both reservations. Binding and child READY remain unverified in the operator-only ledger. [Release wheel and checksum](https://github.com/ddy6/headless_harness/releases/tag/v0.0.1) · [Prototype verification](docs/compatibility/codex-0.173.0-macos.md#installed-v001-prototype)

To reproduce the prototype wheel, run this command from the clean v0.0.1 tagged checkout.

```sh
.venv/bin/python -I scripts/ci.py --release-tag v0.0.1
```

The candidate build checks that the proposed tag name matches the package version and writes the tested wheel and its SHA-256 checksum to `dist/v0.0.1/`. Use that exact wheel for the two-terminal test and record its digest. Verify hosted CI on the same commit before public distribution. If a later build produces a different digest, qualify that artifact before distribution.

## Peer work on the development branch

`harness peers` lists adopted roots, and `harness peers --from engine` shows the
directional routes from an adopted engine seat. `harness inbox list [seat] --json`
shows envelope metadata and claim status. Bodies stay in private deployment
storage. Use `harness doctor --migrate` to upgrade an existing private ledger
when your worktree has local configuration edits.

Runtime publication, claim and acknowledgment require authenticated native
actors. On the qualified operator-only topology those commands report
`unavailable`. The SQLite exchange tests exercise delivery, interruption and
recovery with fixture bindings.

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
harness role set analyst --model gpt-6.2-sol --effort high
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
launches. Review instruction prose for private material before saving a bundle.

At child startup the parent reads the pinned slot assignment and sends its full
text directly to the clean child. From the registered worktree,
`harness child instructions --seat models --slot reviewer --json` prints the
verified instruction digest and text. If an already-spawned child reports a
missing file, its parent can send that text in one follow-up to the same native
task. Native READY, the requested settings and independently verified settings
are distinct observations. The v0.0.1 launcher supplied the private snapshot
path to the child. The parent-side handoff is available on the development branch.

## Operating a deployment

Inspect held work with `harness doctor --ledger`. Back up private state and
managed files before an upgrade. Recovery opens a separate inspection copy.
The runbook covers rollback, retention and cold CLI measurements. [Recovery guide](docs/recovery.md)
