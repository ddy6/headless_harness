"""Mail retirement, retention and deduplication receipts."""

SCHEMA = (
    """CREATE TABLE retirements (lineage TEXT PRIMARY KEY REFERENCES lineages(id),
       receipt TEXT UNIQUE NOT NULL REFERENCES writer_receipts(id), retired REAL NOT NULL)""",
    """CREATE TABLE terminal_mail (message TEXT PRIMARY KEY REFERENCES messages(id),
       finished REAL NOT NULL)""",
    """CREATE TRIGGER terminal_mail_time AFTER UPDATE OF status ON messages
       WHEN NEW.status IN ('acked','expired','declined') AND NEW.status != OLD.status
       BEGIN INSERT OR REPLACE INTO terminal_mail VALUES(NEW.id,strftime('%s','now')); END""",
    """CREATE TABLE retention_pins (message TEXT REFERENCES messages(id), reason TEXT NOT NULL,
       PRIMARY KEY(message,reason))""",
    """CREATE TABLE message_tombstones (message TEXT PRIMARY KEY REFERENCES messages(id),
       digest TEXT NOT NULL, compacted REAL NOT NULL, attachment INTEGER NOT NULL)""",
)
