# Codex 0.173.0 on macOS

This report records the original two-terminal fixture and the installed v0.0.1 prototype. The later 0.0.2 wheel has its own qualification record. [0.0.2 qualification](../operator-guide.md#qualification-of-the-002-wheel)

## Terminal and peer observations

The test used macOS 26.2 on arm64, Apple Git 2.50.1, a disposable SHA-256 repository and two linked worktrees. Each seat ran the normal interactive Codex CLI in its own Terminal TTY. The stable app-server schema bundle contained 332 JSON files. Its SHA-256 digest was `c87c294d58a28e401d7593124e67707f4e661697356a7435ea158078a43081a4`. The probe hashes sorted relative filenames and exact file bytes with NUL delimiters.

| Capability | Result on this topology |
| --- | --- |
| Two interactive roots | Observed. The operator saw two distinct terminals and their READY results. Native records identified separate top-level threads. Advisory locks rejected another fixture reservation for each occupied seat. |
| Native startup children | Observed. Each original parent requested one clean-context Luna and received READY. The two child records matched their respective parents and reported `gpt-6-luna` with medium effort. Both native child activities reached completion. |
| Status from a fresh stdio server | The initialize handshake succeeded. A metadata-only history read reported `notLoaded` for roots whose terminal adapter reported idle. Use a writer-aware endpoint when testing an idle return. |
| Message from an outside controller | Both fixture roots received the kickoff. The engine held the requested mailbox operation for operator authorization. Review declined an assignment outside its startup scope. The mailbox contained zero events for this intent. |
| In-turn request and reply | Observed on a fresh operator-started fixture intent. The operator started each turn independently. Both original turns were active at publication. Review claimed once, chose green and published a correlated reply. Engine recorded independent work after publication and consumed that reply once in its original turn. There was no operator relay or wake. The reply had already been published when engine recorded its independent progress. |
| Authenticated actor and exclusive writer | Unqualified. The cooperative fixture checks a shell-provided thread hint against a registered seat. Native observations corroborate the tested turns. A privileged product mutation needs an authenticated channel and loaded-policy proof. |
| Delivery after a competing human turn starts | The controller sampled the review parent idle. The human then started a turn and authorized one no-op notice. The controller observed the turn active, sent the notice once and received a success receipt before the turn ended. The same turn contains the incoming delegation and the terminal's acknowledgment. This adapter can deliver into an active human turn. Automatic idle-only return is disabled on this topology. |
| WAIT and manual return | Each original parent started one 90-second marker job, assigned its own bound child and ended its turn. Each child verified the boot UUID, reached the monotonic deadline and sampled its exact parent idle once, with zero automatic pushes. After the operator returned, both parents reported their original shell session, exit 0 and matching finished marker. The operator saw the final results. The exported native turns omit the handle-inspection tool call, so first-operation order remains unverified for both. |

The request was claimed about 11 ms after publication. Engine consumed the reply about 11 seconds after review published it. These are observations of this single run. The export carries the digest of the private input for reconciliation. [Redacted peer result](../../tests/compatibility/results/peer-macos-0.173.0.json)

The engine child's due check started about 9.8 seconds after its deadline and the review child's about 5.5 seconds after its deadline. Both fell within their original expiry. The timings use each job's captured wall/monotonic anchor and the native status-call timestamp. [Redacted return result](../../tests/compatibility/results/return-macos-0.173.0.json)

## What the terminal fixture established

Use the operator's interactive terminal for launch and manual return. Metadata can corroborate the observations above. Privileged runtime actions need additional host capabilities.

| Operation | Scope and evidence required for broader support |
| --- | --- |
| Launch, reserve, inspect | The fixture launcher replaced itself with the normal interactive client and used a per-seat advisory lock. The installed Harness prototype kept its seat reservation in the private ledger. A verified native binding still needs actor, writer and loaded-policy evidence. |
| Peer work and handler selection | Two operator-authorized turns exercised a cooperative inbox. Production dispatch, role fallbacks, demand slots, a third adopted root and pickup across a refresh need authenticated bindings and claims fenced to the current generation. The two-seat result only covers the original turns. |
| Exact-parent return | A bounded native WAIT and zero-time check worked in both seats. Use manual re-entry on this adapter. Enabling automatic return requires an authenticated caller, a delivery operation that atomically refuses a competing writer, and a trace connecting a successful return to its first owned inspection. |
| Refresh, resume, retire | The generated protocol advertises thread start, resume and fork. Native ownership transfer, alias reuse and predecessor fencing across a Harness refresh are untested. Resume and fork alone supply no handoff receipt. |
| Close or archive | The protocol advertises archive, unarchive and close notifications. The fixture did not exercise an owner-verified terminal closure. Keep closure and capacity release unverified. |
| Durable job control | Two jobs completed in their original sessions. The app-server command protocol scopes process handles to a connection. Control across a successor requires the same fenced controller, workload and grants, with the predecessor unable to act. Keep these jobs session-local. |

The stable schema gives `turn/steer` an expected active turn ID. Its `turn/start` form requires a thread ID and input and exposes no conditional idle-writer reservation. A fresh server's history response also lacks the live writer signal observed in the terminal. A future adapter can qualify against the same competing-turn and first-inspection experiments.

## Shared Unix socket observation

On the same CLI version, two clients connected to a new app-server over a private Unix socket. Each completed a WebSocket handshake and initialized independently. The first started one ephemeral thread. Before any model turn, the second received `thread/started`, read the same thread by ID and found it in `thread/loaded/list`. Both clients saw idle. The experiment used an empty Codex home and a disposable work directory.

This establishes that a second client can observe thread creation on the same server. The trial contained zero tool calls or writer races. Verifying the first handle inspection requires an ordered record from the original interactive terminal, including enough coverage to detect an earlier tool call. Automatic delivery still requires an atomic writer guard. [App-server protocol](https://developers.openai.com/codex/app-server/)

## Installed v0.0.1 prototype

The clean candidate was built from Git SHA-256 commit `1f273e2a60b75f02b0a64bd832abdccd2d3e61961020d66639b4d806eeddd9dd`. The tested wheel was `headless_harness-0.0.1-py3-none-any.whl`, SHA-256 `51eec219a3d441868a18f3c05cdb48a3bd32b8283a257ff90a4b63080e31fe36`. Local CI passed 192 tests, and the same source passed hosted checks on Ubuntu with Python 3.11 and macOS with Python 3.12. [Candidate CI](https://github.com/ddy6/headless_harness/actions/runs/47255089432)

A fresh environment installed this wheel offline. The installed CLI initialized a disposable SHA-256 repository, listed its roles and seats, inspected the host and previewed both launches. Both previews left the two worktrees and private deployment state byte-for-byte unchanged. The operator saw two independent interactive Codex sessions. Native history matched distinct top-level roots to the expected worktrees and reported Sol 6.2 at xhigh for engine and Astra 6.2 at high for review.

A second engine launch exited with conflict code 3. Status still showed the two original epoch-1 reservations. Both native bindings and child READY states remained unverified in Harness. These results qualify the operator-only launch prototype.

## Reproduce the terminal fixture

The commands in this section use the experiment's standalone fixture tools. For the installed 0.0.2 command, follow the [disposable operator walkthrough](../operator-guide.md#configure-and-preview-a-disposable-team).

From the public repository, use a fresh private directory name and Python 3.11+. The setup requires an installed Codex CLI with app-server schema generation.

```sh
python3 tests/compatibility/host_probe.py prepare /path/to/new-fixture
python3 tests/compatibility/host_probe.py handshake /path/to/new-fixture
```

In two ordinary terminals, run `python3 tests/compatibility/terminal_seat.py /path/to/new-fixture engine` and the same command with `review`. Let the operator authorize subsequent test work in those terminals. The pre-exec receipt and seat lock describe the local launcher. Verify native launch and READY separately.

Use the [live peer fixture](../../tests/compatibility/live_peer.md) for the disposable exchange and the [evidence checker](../../tests/compatibility/README.md) for the event trace. Raw receipts belong in private run storage. Synthetic checker examples exercise the validator independently of native observations.

The [return experiment](../../tests/compatibility/live_wake.md) covers the separate competing-turn probe and inspection of a timed job in its original terminal.
