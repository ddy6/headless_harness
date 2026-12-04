# Operator guide for the 0.0.2 candidate

Use a fresh Git worktree and a Python 3.11 or newer interpreter. A wheel installs without runtime dependencies. Keep the matching SHA256SUMS file. For Git SHA-256 repositories, the installed Git must support that object format. Interactive launches also require a signed-in Codex CLI and a terminal for each root.

## Install the candidate

In the directory containing the candidate wheel and checksum, run the following commands on macOS. On Linux, use `sha256sum -c SHA256SUMS` for the first command. The displayed package version should be 0.0.2.

```sh
shasum -a 256 -c SHA256SUMS
python3 -m venv "$HOME/.venvs/harness-0.0.2"
"$HOME/.venvs/harness-0.0.2/bin/python" -I -m pip install --no-index --no-deps ./headless_harness-0.0.2-py3-none-any.whl
export PATH="$HOME/.venvs/harness-0.0.2/bin:$PATH"
harness --version
```

An existing pipx installation can use `pipx install --python python3 ./headless_harness-0.0.2-py3-none-any.whl`. An existing uv installation can use `uv tool install --python python3 ./headless_harness-0.0.2-py3-none-any.whl`. Use an interpreter that meets the package minimum.

## Configure and launch

From the first disposable worktree, run these commands. Preview both seats and review the resolved worktree, root model, child settings and local Codex catalog.

```sh
harness doctor --host --json
harness init --template small-team --dry-run
harness init --template small-team
harness launch engine --dry-run
harness launch review --dry-run
harness status
```

When both previews accept the catalog, run `harness launch engine` in one terminal and `harness launch review` in another, from the configured worktree. Each terminal becomes an independent interactive Codex session. An occupied seat reports conflict on another launch. If startup stops, inspect that same terminal and its original child. The parent can pass the verified text from `harness child instructions --seat engine --slot reviewer --json` to its existing native reviewer. Use the alias that actually launched that reviewer. A role name or an older terminal title cannot identify a native child across parents.

The bundled preset requests the GPT-6 family declared in its manifest. A CLI that advertises an older catalog can reject that layout. Inspect `harness doctor --host --json` and choose locally available models and effort levels for every role in a disposable manifest. Preview all seats again. Record the selected models with the host result. On a machine without Codex, configuration, inspection and dry-run remain available.

## Exercise the reduced operator workflow

| Task | Observable result |
| --- | --- |
| Reuse a role | Create `analyst` from `engineer`, save it as `analysis-lead`, and save the template. In an independent Git repo, initialize from the saved template and import the revision. Add `models`, preview the launch, and inspect its requested settings. The exact commands are in the [team editing guide](../README.md#editing-and-reusing-a-team). |
| Inspect peer work | `harness peers`, `harness inbox list` and `harness doctor --ledger` show recorded routes, envelope metadata and held work. Publication and claim require a native authenticated actor. |
| Re-enter a parent | After an expressly assigned WAIT, return manually to that original terminal. Its first action should inspect the original owned handle. Record the turn and inspection independently. |
| Inspect a workload | Use `harness jobs` and `harness job status JOB_ID`. An ordinary handle stays with its original terminal. Writer refresh, durable job transfer and managed retirement need adapter evidence. |
| Recover an interrupted operation | Take a backup, restore it to a fresh directory and compare against the current ledger. Preserve the current ledger and the original uncertain intent. Follow the [recovery runbook](recovery.md). |

The peer experiment and two independent interactive launches were witnessed on macOS with Codex 0.173.0. The compatibility report distinguishes those observations from authenticated actor binding and automatic wake. Operator commands that need an unavailable native capability exit 4. Backed-up or synthetic receipts alone cannot qualify a native delivery. [Native evidence](compatibility/codex-0.173.0-macos.md)

## Compatibility carried into qualification

| Host and CLI | Observed capability | Boundary |
| --- | --- | --- |
| Apple M1 Pro, macOS 26.2, Codex 0.173.0 | Independent interactive launch on v0.0.1. A later reused-role parent sent the complete assignment to its existing reviewer and reported READY. | Requested child model and effort need independent evidence. Parent return is manual. |
| Apple M1, macOS 14.2.1, Codex 0.150.1 | S08 installed-wheel status and launch preview with catalog-compatible roles. | Default preset fails validation. The measured layout used 5.6 Luna, Sol and Terra, with GPT-5.5 for integration and deep review. |
| Hosted Ubuntu x86-64 and macOS arm64, no Codex CLI | S08 installed-wheel configuration, recovery and preview. | Interactive Codex launch requires an installed, signed-in binary. |

Both hosted operating systems passed the S08 source and wheel checks. Timing reports identify the installed artifact and catalog availability. [S08 CI and artifacts](https://github.com/ddy6/headless_harness/actions/runs/47264427790)

## Verify a local build

From a clean candidate checkout with development dependencies installed, build the candidate and run the qualification kit against a new environment containing its exact wheel. The kit prepares temporary linked worktrees, a four-seat team and a synthetic predecessor mapping. Its JSON includes the artifact digest, outcomes and unobserved native operations.

```sh
.venv/bin/python -I scripts/ci.py --stage source
.venv/bin/python -I scripts/ci.py --stage wheel --release-tag v0.0.2
.venv/bin/python -I scripts/qualify.py --python "$HOME/.venvs/harness-0.0.2/bin/python" --wheel dist/v0.0.2/headless_harness-0.0.2-py3-none-any.whl
```

SHA-1 and SHA-256 Git repositories are supported. The pilot uses disposable data. A public tag, a live team migration and a successor's right to control an existing process each require their own evidence or operator decision.
