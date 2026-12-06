# Private workflow graphs

A deployment can run an ordered sequence of slices. Each slice contains work or review nodes assigned to named seats. Finishing the last node of a slice opens the first node of the next one. Plans, revisions, reviewer feedback and execution receipts live in the deployment’s private state outside Git.

## Create or update a plan

Run these commands in an initialized team worktree.

```sh
harness graph draft
# Edit the plan field in the private file whose path was printed.
harness graph apply /path/to/private/draft.json
harness graph status
```

Each draft creates a fresh owner-only file with the current base revision. A stale draft reports a conflict. Make a new draft to incorporate intervening edits. You can append slices, revise future work, and change instructions or loop rules for future visits to a node. An assignment already in progress keeps its original instructions. Attempted nodes retain their order, IDs, kinds and assigned seats.

Use `draft --to PATH` to choose a private destination. You can also apply an owner-only JSON plan directly. Supply `--expected-revision REVISION` when replacing an existing plan from a plain file. The CLI checks that the file is outside Git, has one link and uses seats configured for this team.

For example, this plan gives the default review seat up to two opportunities to request corrections.

```json
{
  "schema": 1,
  "slices": [
    {
      "id": "implementation",
      "nodes": [
        {"id": "build", "kind": "work", "seat": "engine", "task": "Implement the change and run the focused tests."},
        {"id": "verify", "kind": "review", "seat": "review", "task": "Check the implementation against the acceptance criteria.",
         "on_changes": {"target": "build", "limit": 2}}
      ]
    }
  ]
}
```

A review can `approve`, request `changes`, or `block`. A work node can return `done`, `repeat`, or `block`. Give a work node an `on_repeat` edge with a target and limit to iterate on itself or an earlier work node. Loops can cross slice boundaries. Each return creates a fresh occurrence with its predecessor’s outcome and evidence. A missing edge or exhausted budget holds the graph for an operator decision.

## Run on managed terminals

On a supported managed host, launch each participating seat in its own terminal.

```sh
harness launch engine --managed --graph
harness launch review --managed --graph
```

Enrollment is pinned at launch. Resuming an enrolled generation restores its graph tool. The usual managed filesystem and approval settings apply. Add `--workspace-write` at initial launch when a seat needs to edit its worktree.

Harness checks the graph at a joined turn boundary. An idle, enrolled recipient can pick up its next assignment through a local socket. A busy recipient gets its turn to finish. An offline seat can pick up queued work on its next managed return. An outstanding job WAIT takes priority. A graph assignment does not return a session-local job handle.

The root uses its `harness_graph` tool to report an outcome and evidence. The cursor shows `awaiting-turn` until that exact native turn finishes successfully. An interrupted turn holds its result. To inspect the current occurrence, its handoff and recent history, use `harness graph status --json`.

## Operate or recover a node manually

```sh
harness graph reserve --seat engine
harness graph delivery TOKEN delivered
harness graph complete TOKEN done --evidence "The focused tests passed."
```

Use the token from the reservation. An operator can also pause the graph, draft and apply edits, and resume it. Resume can signal an already-idle enrolled recipient.

```sh
harness graph pause --evidence "Updating the acceptance criteria."
harness graph resume --evidence "Revised criteria are ready."
```

If delivery is uncertain, inspect the original terminal. Use `graph reconcile TOKEN delivered --native-turn TURN_ID --evidence ...` for a confirmed managed delivery, or `not-delivered` with evidence of a definite refusal. After an interrupted or lost completion, an operator who verified the work can record the outcome with `graph complete TOKEN OUTCOME --evidence ...`. If the interrupted graph is paused, run `graph resume --evidence ...` to release its successor.

A completed, blocked node can be retried with `graph reconcile TOKEN retry --evidence ...` or advanced with `advance`. Use `graph resume --evidence ...` after reconciliation. The prior outcome, decision and loop counts remain in private history.

Graph revisions and receipts persist in the deployment’s private `graph.sqlite3` across CLI updates. Restoring this history to another directory requires a separate SQLite backup of that database. The standard deployment backup covers the operational ledger and managed files.

## Enroll a fresh managed root

New drafts propose `"enrollment": {"mode": "auto"}`. Check the assignment before applying it with `harness graph apply PATH --dry-run`. Once applied, a managed launch enrolls each assigned seat as a participant. A legacy plan, a manual plan, an unassigned seat or a draft alone leaves automatic graph work off. Use `harness launch ALIAS --managed --dry-run` to inspect the resolution. `--graph-mode off` opts out of an individual launch. `--graph-mode participant` and its existing alias `--graph` opt in for an assigned seat. A managed resume keeps the original generation's enrollment.

## Link serial execution plans

A private orchestration plan can designate a coordinator with `"enrollment": {"mode":"auto","coordinator":"lead"}`. Configure that exact seat in the team's manifest. Assign the first and final nodes to it. To link another root's execution plan, use a slice such as `{"id":"implementation","execution_file":"builder.json"}`. Place the execution file next to the orchestration file with owner-only permissions, outside Git. A minimal execution file looks like this.

```json
{"id":"build","seat":"builder","nodes":[
  {"id":"implement","kind":"work","seat":"builder","task":"Implement the reviewed change."}
]}
```

Use unique node IDs across the plan. Each linked file has one owner. Apply snapshots the file contents and records their revision. A private draft of an applied graph shows its pinned copies. Reapply the orchestration file with its expected base revision to pick up later edits to the separate files. A link may also carry `expected_revision` to insist on a reviewed execution revision. Ordinary inline slices and review loops can connect the linked groups.

The assigned coordinator frames and closes work using the same durable turn and evidence receipts as other seats. Each successor receives its predecessor's outcome, evidence and occurrence reference. One occurrence runs at a time. An outstanding WAIT or unresolved delivery holds further native dispatch. A stale or different coordinator generation needs an explicit operator transfer at a settled boundary. Inspect `harness graph status --json` for the previous binding and `harness graph rebind-coordinator --help` for the exact previous and replacement generation arguments.
