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
        recorder.connected()
        return cls(recorder, root.thread, fresh=fresh)

    def event(self, method, params, transport, *, stamp=None, timed=True):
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
            self.recorder.observe(
                thread, None, usage["total"], fresh=self.fresh_root, stamp=stamp, timed=timed
            )
            self.fresh_root = False
        elif thread in self.children or self.recorder.parent_for(thread) == self.thread:
            self.recorder.observe(
                thread,
                self.thread,
                usage["total"],
                fresh=self.children.get(thread, False),
                stamp=stamp,
                timed=timed,
            )
            if thread in self.children:
                self.children[thread] = False

    def turn_started(self, turn, *, stamp=None):
        self.recorder.turn_started(turn, stamp=stamp)

    def turn_completed(self, turn, *, stamp=None, timed=True):
        self.recorder.turn_completed(turn, stamp=stamp, timed=timed)

    def close(self, *, clean=False, stamp=None):
        if clean:
            self.recorder.disconnected(stamp=stamp)
        else:
            self.recorder.close()
