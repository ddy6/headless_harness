"""Project numeric notifications from one admitted managed connection."""

from .managed_transport import ManagedTransport
from .usage import UsageRecorder


class ManagedUsage:
    def __init__(self, recorder, thread, *, fresh):
        self.recorder = recorder
        self.thread = thread
        self.fresh_root = fresh
        self.children = {}

    @classmethod
    def open(cls, directory, seat, root, *, fresh):
        recorder = UsageRecorder.open(directory, seat=seat, lineage=root.lineage, epoch=root.epoch)
        if recorder is None:
            return None
        recorder.attach(root.thread)
        return cls(recorder, root.thread, fresh=fresh)

    def event(self, method, params, transport):
        thread = params.get("threadId")
        if method == "item/completed" and thread == self.thread:
            turn, item = params.get("turnId"), params.get("item")
            if isinstance(item, dict) and item.get("type") == "subAgentActivity":
                spawn = ManagedTransport._spawn_evidence(thread, turn, item)
                if spawn and transport.writer_for(thread, turn) and len(self.children) < 4096:
                    self.children.setdefault(spawn[0], True)
            return
        if method != "thread/tokenUsage/updated" or not isinstance(thread, str):
            return
        usage = params.get("tokenUsage")
        if not isinstance(usage, dict) or not isinstance(usage.get("total"), dict):
            return
        if thread == self.thread:
            self.recorder.observe(thread, None, usage["total"], fresh=self.fresh_root)
            self.fresh_root = False
        elif thread in self.children or self.recorder.parent_for(thread) == self.thread:
            self.recorder.observe(
                thread, self.thread, usage["total"], fresh=self.children.get(thread, False)
            )
            if thread in self.children:
                self.children[thread] = False

    def close(self):
        self.recorder.close()
