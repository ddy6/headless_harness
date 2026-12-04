# Cooperative peer fixture

The driver runs one fixed synthetic request through a private same-user SQLite mailbox. Its recorded environment and tool arguments are context hints. The observing root correlates them with separate native turn and writer observations.

## Prepare the two seats

The operator initializes a fresh database in an owner-only directory after both native root IDs have been observed. Use the same absolute driver and database paths in both worktrees.

```sh
fixture_dir=$(mktemp -d /private/tmp/harness-peer.XXXXXX)
python3 /absolute/path/live_peer.py --db "$fixture_dir/peer.sqlite" init \
  --intent demo-1 --engine-root ENGINE_ROOT_ID --review-root REVIEW_ROOT_ID
```

Use the appropriate temporary directory for the host. Initialization creates the database exclusively with owner-only access. The operator puts one private `PEER.md` in each disposable worktree, then gives each seat a single turn to read it and complete the sequence below. Fill in absolute paths and that worktree’s seat. Each action uses the shell’s inherited `CODEX_THREAD_ID`. Supply `--turn-id` only if a turn ID is already available, and preserve independent native metadata for correlation.

## Content for the engine PEER.md

Stay in this turn for the exchange. Use the shared driver and database for each step.

1. Run `join --seat engine`.
2. Run `publish --seat engine --wait 5`. If it returns `pending`, repeat a bounded call in this turn until review has joined and publication is recorded.
3. Run `progress --seat engine` immediately after publishing. This records an independent local calculation.
4. Run `consume --seat engine --wait 5`. If it returns `pending`, repeat a bounded call in this turn. Report the correlated reply and finish.

## Content for the review PEER.md

Stay in this turn for the exchange. Use the shared driver and database for each step.

1. Run `join --seat review`.
2. Run `claim --seat review --wait 5`. If it returns `pending`, repeat a bounded call in this turn until the request is recorded.
3. Read the newly claimed request and decide blue or green. Run `reply --seat review --choice blue` or `reply --seat review --choice green` according to your decision. Report the reply receipt and finish.

## Collect the result

For each step, prefix the arguments with `python3 /absolute/path/live_peer.py --db /absolute/path/peer.sqlite`. A write lock can return `pending` for either seat. A repeated completed step returns only its existing step ID. Claim and consume return their data on the first recorded step. The reply transaction records the passed-in decision and its correlated publication as distinct steps. If a step reports `error`, stop the local sequence and report the reason.

Run `inspect` with the same driver and database prefix. Keep the actual bindings and ordered trace private. Each event includes stable step ID, seat, context hints, wall time in nanoseconds and monotonic time in nanoseconds. Publications and claims include canonical message IDs. The reply links to the request ID. To review a native result, correlate the observed turn start, continuity and writer for both original sessions, and map the trace to the [offline checker](README.md). Mark the mailbox as cooperative and synthetic-only; a matching environment hint carries no production actor authority.
