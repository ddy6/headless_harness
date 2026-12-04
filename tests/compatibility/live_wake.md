# Witness a return to the original terminal

Use the disposable terminals from the host experiment. The tested delivery adapter supports manual re-entry for this fixture. Identify the original parent, its native child, its terminal writer and its generation before starting. Keep those identifiers in private run storage. [Host experiment](../../docs/compatibility/codex-0.173.0-macos.md)

## Check delivery during a competing turn

1. On the disposable review seat, sample the parent's idle state through the adapter under test.
2. Have the operator begin a real turn at that terminal and authorize one harmless notice for this specific trial. Observe the original parent actively executing that turn.
3. Record one attempt before submitting the notice. Record the transport receipt separately from any resulting turn start or steer. A dropped connection leaves the attempt spent.
4. If the adapter accepts or queues the notice during the active turn, use manual return for that adapter. A rejection demonstrates what occurred in this trial. Check the adapter's writer guarantees and authenticated caller before relying on it for automated returns.

## Start one timed job in each seat

The following command runs inside one original parent. Choose a fresh private directory, cycle ID and job ID for each seat. The directory's parent must already exist. Start it through the parent's shell tool with a short yield, so that the parent receives the live handle. Run each intent once.

```sh
python3 /path/to/wake_fixture.py /private/fixture/engine/wake-run \
    --cycle engine-wake-001 --job engine-marker-001
```

The fixture reads the host boot UUID on macOS or Linux, prints its monotonic clock, first-check deadline and expiry, and writes its result after 90 seconds. If the job sandbox needs a separate boot probe, obtain the UUID on this same host first and pass it using `--observed-boot`. The anchor records the source. Copy `marker_job.py` alongside `wake_fixture.py` if the fixture script runs in a different worktree.

The parent sends one native WAIT to its bound child with the printed anchors, actual handle, generation, return allowance and guard disposition, then ends its turn. The child verifies the clock and boot identity, waits until the original deadline and makes one zero-time check on its exact parent within the expiry. A verified adapter may return once to an eligible idle parent. An unavailable guard, changed binding, busy writer or ambiguous result leaves a disposition for the operator.

## Verify the original result

Capture the new turn's cause, actual parent and first tool operation. The original parent must inspect the original handle first. A matching job marker and exit status show what the operation recovered. For manual return, the human enters the new turn and requests that same first inspection. A file seen from another seat or a queue acknowledgment cannot establish this sequence.

Keep the initial handle receipt, original turn's WAIT and end, child's status and delivery disposition, new turn and inspection result private. A final message reporting job completion can corroborate the result. Record first-operation order as unverified when the exported turn omits the inspection call. Generate the public summary with the evidence checker. [Offline checker](README.md)
