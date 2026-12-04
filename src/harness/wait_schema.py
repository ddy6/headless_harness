"""Parent-pinned WAIT cycles and their receipts."""

SCHEMA = (
    """CREATE TABLE child_duties (child TEXT NOT NULL REFERENCES child_bindings(child),
      duty TEXT NOT NULL, PRIMARY KEY(child,duty))""",
    """CREATE TABLE waits (
      id TEXT PRIMARY KEY, lineage TEXT NOT NULL, epoch INTEGER NOT NULL, parent TEXT NOT NULL,
      original_child TEXT NOT NULL, owner TEXT NOT NULL, job_kind TEXT NOT NULL, job TEXT NOT NULL,
      clock TEXT NOT NULL, boot TEXT NOT NULL, deadline INTEGER NOT NULL, expires INTEGER NOT NULL,
      phase TEXT NOT NULL, assignment TEXT, checked INTEGER NOT NULL DEFAULT 0,
      pushed INTEGER NOT NULL DEFAULT 0, disposition TEXT, transfer_target TEXT,
      transfer_allowed INTEGER NOT NULL, turn TEXT, inspection TEXT, check_result TEXT, push_receipt TEXT,
      FOREIGN KEY(lineage,epoch) REFERENCES generations(lineage,epoch))""",
    "CREATE UNIQUE INDEX open_parent_wait ON waits(lineage) WHERE phase!='closed'",
)
