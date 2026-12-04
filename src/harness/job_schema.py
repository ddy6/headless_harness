"""Stable job leases and the separate ledger of outside controller attempts."""

SCHEMA = (
    """CREATE TABLE jobs (
        id TEXT PRIMARY KEY, lineage TEXT NOT NULL, epoch INTEGER NOT NULL, owner TEXT NOT NULL,
        mode TEXT NOT NULL CHECK(mode IN ('session-local','observe-only','durable')),
        controller TEXT, session_handle TEXT, process TEXT,
        state TEXT NOT NULL CHECK(state IN ('running','finished','cancelled','unknown')),
        exit_code INTEGER, output_ref TEXT, grant_digest TEXT, request_digest TEXT,
        limits TEXT NOT NULL DEFAULT '{}', needs_inspection INTEGER NOT NULL DEFAULT 0
            CHECK(needs_inspection IN (0,1)), fence_receipt TEXT, revision INTEGER NOT NULL DEFAULT 0,
        CHECK ((mode='session-local' AND controller IS NULL AND session_handle IS NOT NULL)
            OR (mode!='session-local' AND controller IS NOT NULL AND session_handle IS NULL)),
        FOREIGN KEY(lineage,epoch) REFERENCES generations(lineage,epoch))""",
    """CREATE INDEX jobs_by_lease ON jobs(lineage,epoch,state)""",
    """CREATE UNIQUE INDEX live_session_handles ON jobs(owner,session_handle)
       WHERE mode='session-local' AND state='running'""",
    """CREATE TABLE job_operations (
        id TEXT PRIMARY KEY, job TEXT NOT NULL REFERENCES jobs(id), epoch INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('start','cancel')),
        outcome TEXT NOT NULL CHECK(outcome IN ('unknown','confirmed','reconciled')),
        UNIQUE(job,kind))""",
)
