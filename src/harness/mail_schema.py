"""Durable peer mail schema."""

SCHEMA = (
    """CREATE TABLE mail_routes (scope TEXT NOT NULL CHECK(scope IN ('role','lineage')),
       source TEXT NOT NULL, target TEXT NOT NULL, PRIMARY KEY(scope,source,target))""",
    """CREATE TABLE messages (seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
       sender TEXT NOT NULL, sender_epoch INTEGER NOT NULL, recipient TEXT NOT NULL,
       recipient_epoch INTEGER NOT NULL, address TEXT NOT NULL, kind TEXT NOT NULL,
       reply_to TEXT REFERENCES messages(id), digest TEXT NOT NULL, size INTEGER NOT NULL,
       inline TEXT, created REAL NOT NULL, expires REAL, status TEXT NOT NULL
       CHECK(status IN ('pending','claimed','acked','held','expired','declined')),
       FOREIGN KEY(sender,sender_epoch) REFERENCES generations(lineage,epoch),
       FOREIGN KEY(recipient,recipient_epoch) REFERENCES generations(lineage,epoch))""",
    "CREATE INDEX pickup ON messages(recipient,status,seq)",
    """CREATE TABLE claims (message TEXT PRIMARY KEY REFERENCES messages(id), id TEXT NOT NULL UNIQUE,
       parent TEXT NOT NULL, epoch INTEGER NOT NULL, owner TEXT NOT NULL, sender_parent TEXT NOT NULL,
       sender_epoch INTEGER NOT NULL, claimed REAL NOT NULL, acked REAL, effect TEXT REFERENCES effects(id))""",
    """CREATE TABLE delivery_attempts (message TEXT PRIMARY KEY REFERENCES messages(id),
       id TEXT NOT NULL UNIQUE, sender_parent TEXT NOT NULL, sender_epoch INTEGER NOT NULL,
       parent TEXT NOT NULL, epoch INTEGER NOT NULL, outcome TEXT NOT NULL, receipt TEXT)""",
)
