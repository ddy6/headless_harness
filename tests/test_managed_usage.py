from types import SimpleNamespace
from uuid import uuid4

from harness import mail, usage
from harness.managed_usage import ManagedUsage


def test_only_joined_spawn_contributes_and_reconnect_baselines(tmp_path):
    tmp_path.chmod(0o700)
    root = mail.Root("lineage", 1, str(uuid4()))
    owner = SimpleNamespace(writer_for=lambda _, turn: "terminal" if turn == "joined" else None)
    assert ManagedUsage.open(tmp_path, "one", root, fresh=True) is None
    usage.configure(tmp_path, enabled=True)
    monitor = ManagedUsage.open(tmp_path, "one", root, fresh=True)
    child, unrelated = str(uuid4()), str(uuid4())

    def spawn(child_id, turn):
        monitor.event(
            "item/completed",
            {
                "threadId": root.thread,
                "turnId": turn,
                "item": {
                    "type": "subAgentActivity",
                    "kind": "started",
                    "agentPath": "/root/reviewer",
                    "agentThreadId": child_id,
                    "id": "spawn",
                    "model": "model",
                    "reasoningEffort": "high",
                },
            },
            owner,
        )

    def observe(thread, total):
        counts = dict.fromkeys(usage.TOKEN_FIELDS, 0)
        counts.update(inputTokens=total, totalTokens=total)
        monitor.event(
            "thread/tokenUsage/updated",
            {"threadId": thread, "tokenUsage": {"total": counts}},
            owner,
        )

    spawn(unrelated, "unjoined")
    observe(unrelated, 300)
    spawn(child, "joined")
    observe(child, 10)
    observe(root.thread, 20)
    monitor.close()
    monitor = ManagedUsage.open(tmp_path, "one", root, fresh=False)
    observe(root.thread, 28)
    observe(child, 16)
    observe(child, 19)
    observe(child, 19)
    observe(root.thread, 35)
    monitor.close()
    report = usage.report(tmp_path)
    assert report["totals"]["root"]["totalTokens"] == 27
    assert report["totals"]["child"]["totalTokens"] == 13
    assert report["coverage"] == {"threads": 2, "baseline_intervals": 2, "counter_gaps": 0}
