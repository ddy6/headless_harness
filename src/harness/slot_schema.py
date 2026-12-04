"""Demand child capacity reservations."""

SCHEMA = (
    """CREATE TABLE child_slots(id TEXT PRIMARY KEY,lineage TEXT NOT NULL,epoch INTEGER NOT NULL,
      parent TEXT NOT NULL,slot TEXT NOT NULL,ordinal INTEGER NOT NULL,state TEXT NOT NULL,
      child TEXT,receipt TEXT, FOREIGN KEY(lineage,epoch) REFERENCES generations(lineage,epoch))""",
    "CREATE UNIQUE INDEX occupied_slot ON child_slots(lineage,epoch,slot,ordinal) WHERE state!='closed'",
)

RECEIPTS = (
    "CREATE TABLE slot_receipts (id TEXT PRIMARY KEY, intent TEXT NOT NULL REFERENCES child_slots(id), step TEXT NOT NULL)",
)
