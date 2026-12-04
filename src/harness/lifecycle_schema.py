"""Fenced generation transitions, with immutable handoff and candidate identities."""

SCHEMA = (
    """CREATE TABLE observed_settings (lineage TEXT NOT NULL,epoch INTEGER NOT NULL,
        model TEXT NOT NULL,effort TEXT NOT NULL,receipt TEXT NOT NULL UNIQUE,
        PRIMARY KEY(lineage,epoch),FOREIGN KEY(lineage,epoch) REFERENCES generations(lineage,epoch))""",
    "CREATE TABLE writer_receipts (id TEXT PRIMARY KEY, lineage TEXT NOT NULL, epoch INTEGER NOT NULL, disposition TEXT NOT NULL)",
    """CREATE TABLE handoffs (id TEXT PRIMARY KEY,lineage TEXT NOT NULL,epoch INTEGER NOT NULL,
        summary TEXT NOT NULL, inventory TEXT NOT NULL, writer_receipt TEXT NOT NULL,
        FOREIGN KEY(lineage,epoch) REFERENCES generations(lineage,epoch))""",
    """CREATE TABLE transitions (id TEXT PRIMARY KEY,lineage TEXT NOT NULL,previous INTEGER NOT NULL,
        epoch INTEGER NOT NULL, handoff TEXT NOT NULL REFERENCES handoffs(id), nonce_hash TEXT NOT NULL,
        spec TEXT NOT NULL, config_digest TEXT NOT NULL, worktree TEXT NOT NULL,
        phase TEXT NOT NULL, receipt TEXT,
        FOREIGN KEY(lineage,previous) REFERENCES generations(lineage,epoch))""",
    """CREATE TABLE controller_transfers (
        intent TEXT NOT NULL REFERENCES transitions(id), job TEXT NOT NULL REFERENCES jobs(id),
        state TEXT NOT NULL, PRIMARY KEY(intent,job))""",
    "CREATE UNIQUE INDEX open_transition ON transitions(lineage) WHERE phase='reserved'",
)
