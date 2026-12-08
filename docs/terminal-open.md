# Open a persistent terminal

Run `harness open SEAT` from an initialized project worktree. On a supported managed host, Harness uses tmux to open a fresh seat, attach to its verified terminal, or reconnect its exact disconnected generation. The tmux server belongs to the deployment. Separate Git deployments can open the same seat name independently.

```sh
harness open engine
harness open engine --detach --json
harness open engine --foreground
```

`--detach` leaves the seat available independently of the calling shell. This is also the form for a caller without a TTY. After startup, run `harness open engine` from an outer shell to attach. Use tmux’s detach key sequence, normally `Ctrl-b` then `d`, to leave the native writer running. An attach from inside another tmux client requires an outer shell. The explicit `--foreground` form uses the current interactive terminal and works without tmux for a fresh seat.

The dedicated server enables mouse scrolling. It starts with a controlled tmux configuration so global hooks and shell commands do not start unrelated work alongside the seat.

Harness uses the selected role as the terminal title. When the managed writer binds, it sets the name of that exact Codex thread and reads it back without submitting a turn. The CLI, Teams dashboard and macOS app share the opener. Reattaching or resuming an existing generation uses its saved role, even after its seat configuration changes. The generation’s `managed-role-title` history event distinguishes native name readback, tmux title configuration and a foreground title request.

A fresh managed seat accepts the usual `--workspace-write`, `--model`, `--effort`, `--delegate-mail`, `--automatic-return`, and graph enrollment options. Reopening a known live terminal uses the original writer and its existing settings. Cold reconnect uses the saved settings and original thread. Run `harness open SEAT` without launch overrides for a reconnect. The opener uses the normal launch or resume command path. An ordinary first launch retains its startup packet, and returning to an existing seat leaves the next task to the operator.

## Inspect an unresolved open

The opener combines the private creation receipt, tmux server and pane identity, a live worker lock, and the current managed writer binding before attaching to an existing terminal. Two simultaneous requests can race for ownership, but only one may create a pane. A newly created pane can still be in startup when a following open reports that it is unverified.

Use `harness status SEAT --json` from another shell when startup, attach or disconnect is uncertain. Keep the original terminal available. A managed writer opened outside the opener and an occupied operator-only seat require inspection in the original terminal. A missing pane permits an automatic reconnect only after the original managed generation has a confirmed disconnected state. A lost creation result, replaced pane, stale writer, or uncertain generation remains held for inspection.

The existing `harness launch` and `harness resume --managed` commands are also available for operators using their own terminals. `harness open --foreground` keeps the same duplicate checks. Use a normal resume only after confirming the original managed terminal has released the seat.
