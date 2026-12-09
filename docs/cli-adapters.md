# Qualify an installed CLI adapter

Start with an operator terminal in a disposable worktree. Qualify each additional operation on the transport that will perform it. Three host behaviors explain the distinction.

| Tested host | Observed behavior | Harness scope |
| --- | --- | --- |
| Managed Codex 0.174.0 on macOS | The owned terminal rejected a second writer and resumed its original thread. | Managed operations require a verified generation and writer endpoint. [Compatibility report](compatibility/codex-0.174.0-macos.md) |
| Qwen Code 0.13.0, Node 24.14.0 | An ACP client submitted a turn to the session while the original PTY remained interactive. | Operator launch and transport-specific observations. |
| Claude Code 2.1.332 on macOS arm64 | Print mode resumed and forked completed sessions by UUID. The interactive probe stopped before its first turn. | Operator launch and print-mode observations. Interactive writer ownership is unqualified. |

## Register an operator adapter

1. Register the provider name and its module in `OPERATOR_ADAPTERS` in [config.py](../src/harness/config.py). Configuration validation, CLI provider choices and the shared opener use that registry. Select the provider on the root and its root role in the portable manifest. Legacy roots default to Codex. A provider handoff starts a distinct lineage.
2. Implement `host_report()`, `operations()` and `launch_argv(build, model, instructions)`. Follow [the Claude adapter](../src/harness/claude.py) for a native executable or [the Qwen adapter](../src/harness/qwen.py) for a launcher with a separate runtime. Resolve absolute paths, pin version and file digests, and bound the time and output of local discovery. Distinguish an available launch interface from an observed exact-build capability. A missing executable must leave the seat available.
3. Construct literal arguments from the selected build and requested settings. The shared launch path calls the argument builder with a placeholder for previews. Keep discovery and argument construction free of sign-in or model turns. Use the shared opener and reservation so direct launch, Teams and the foreground terminal enforce the same generation checks. Leave trust and permissions with the operator until verified effective settings are available.

## Qualify the installed wheel

Install the candidate in an isolated environment. Use a disposable Git deployment and private state directory. First exercise discovery, argument ordering, private instruction redaction, duplicate refusal and TTY exit handling with a deterministic fixture. Then repeat the applicable operations on the **actual pinned host** and record the binary digest, OS, architecture, adapter, transport and exit status.

For example, from a disposable Git worktree with the candidate wheel installed, these commands inspect the Claude adapter and its launch plan. For another provider, substitute its name, template and seat.

```sh
harness init --template claude-team
harness doctor --host --provider claude --json
harness launch analysis --dry-run --json
harness open analysis --foreground
harness status analysis --json
```

| Operation | Evidence to collect |
| --- | --- |
| Interactive writer and resume | Observe a reply and native ID on the original terminal. Attempt a second writer while it is live. After disconnect, resume that exact ID in its worktree with a distinct live peer as a control. Check an unknown ID, wrong project and stale generation. |
| Mail, graph and jobs | Exercise both directions through the installed CLI. Check grants, authenticated actors, duplicates, busy/offline behavior and the original job handle. Record operator graph handoffs separately. A start acknowledgment alone leaves completion unknown. |
| Fork, events and Usage | Verify distinct branch histories at the tested cutoff. Correlate fresh events with the bound turn and test replay. Exercise supplied and omitted counters. Record attribution and coverage before including usage in team aggregates. |
| Passive compatibility | With provider binaries absent, inspect the registered team, archived lineage list and seat-scoped Usage. Verify saved generations survive backup/restore and pilot rollback. Run the normal wheel checks and Codex two-terminal doctor. Keep optional host executables outside the portable wheel. |

For each unmet condition, report the specific reason and the next probe. Keep the earlier generation's recorded evidence when a build changes. Store redacted outcomes and digests. Exclude credentials, role text and transcripts from capability reports.
