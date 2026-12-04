# Codex 0.173.0 on macOS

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

The request was claimed about 11 ms after publication. Engine consumed the reply about 11 seconds after review published it. These are observations of this single run. The export carries the digest of the private input for reconciliation. [Redacted peer result](../../tests/compatibility/results/peer-macos-0.173.0.json)

### Reproduce the setup

From the public repository, use a fresh private directory name and Python 3.11+. The setup requires an installed Codex CLI with app-server schema generation.

```sh
python3 tests/compatibility/host_probe.py prepare /path/to/new-fixture
python3 tests/compatibility/host_probe.py handshake /path/to/new-fixture
```

In two ordinary terminals, run `python3 tests/compatibility/terminal_seat.py /path/to/new-fixture engine` and the same command with `review`. Let the operator authorize subsequent test work in those terminals. The pre-exec receipt and seat lock describe the local launcher. Verify native launch and READY separately.

Use the [live peer fixture](../../tests/compatibility/live_peer.md) for the disposable exchange and the [evidence checker](../../tests/compatibility/README.md) for the event trace. Raw receipts belong in private run storage. Synthetic checker examples exercise the validator independently of native observations.
