"""Prove a new reader on a metadata-only projection before opening a mixed native store."""

import json
import os
import platform
import secrets
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import codex_compat as compat
from . import store
from .codex_downgrade import _read_db, _schema_digest, migrations
from .managed_transport import ManagedTransport, ManagedTransportError, _thread_uuid


def _project(source, destination, expected):
    # One read transaction binds every DDL statement to the checked fingerprint.
    # Copy only catalog objects and migration IDs/checksums. No rollout, application
    # row, migration description or provider configuration is read into the test.
    with closing(_read_db(source)) as original, closing(sqlite3.connect(destination)) as copy:
        original.execute("BEGIN")
        if _schema_digest(original) != expected:
            raise compat.Incompatible("Native store layout changed during projection.")
        names = set()
        for name, ddl in original.execute(
            "SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY "
            "CASE type WHEN 'table' THEN 1 WHEN 'index' THEN 2 ELSE 3 END,rowid"
        ):
            names.add(name)
            if not name.startswith("sqlite_"):
                copy.execute(ddl)
        if (
            "sqlite_sequence" in names
            and not copy.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'"
            ).fetchone()
        ):
            copy.execute("CREATE TABLE harness_sequence(id INTEGER PRIMARY KEY AUTOINCREMENT)")
            copy.execute("DROP TABLE harness_sequence")
        if "_sqlx_migrations" in names:
            copy.executemany(
                "INSERT INTO _sqlx_migrations(version,description,success,checksum,execution_time) "
                "VALUES(?,'disposable migration',?,?,0)",
                original.execute("SELECT version,success,checksum FROM _sqlx_migrations"),
            )
        copy.commit()
        if _schema_digest(copy) != expected:
            raise compat.Incompatible("Disposable projection did not reproduce the native schema.")


class _LocalProvider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        if self.path != self.server.route + "/responses" or not 0 < length <= 2_000_000:
            self.send_error(400)
            return
        self.connection.settimeout(3)
        self.rfile.read(length)
        item = {
            "id": "msg_probe",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": self.server.marker}],
        }
        events = [
            {"type": "response.created", "response": {"id": "resp_probe"}},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_probe",
                    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                },
            },
        ]
        data = "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _marked(turn, expected, marker):
    return (
        turn.get("id") == expected
        and turn.get("status") == "completed"
        and any(
            item.get("type") == "agentMessage" and item.get("text") == marker
            for item in turn.get("items", [])
        )
    )


def _turn_metadata(path, turn):
    if not path.exists():
        return []
    with closing(_read_db(path)) as db:
        return db.execute(
            "SELECT t.rollout,t.turn_id,t.position,t.final_agent_ordinal,f.ordinal,f.fact_index,f.item_id,f.payload "
            "FROM turns t LEFT JOIN facts f ON f.turn=t.id WHERE t.turn_id=? ORDER BY f.ordinal,f.fact_index",
            (turn,),
        ).fetchall()


def _measure(tmp, original, seed, build, expected, fresh):
    cwd, env, policy, params = compat._fixture(tmp, "gpt-6.2-astra", "high", "read-only")
    home = Path(env["CODEX_HOME"])
    for name, digest in expected.items():
        source = seed if fresh.get(name) == digest else original
        _project(source / name, home / name, digest)
    marker = "Harness-" + secrets.token_hex(12)
    history = home / "thread_history_1.sqlite"
    with closing(sqlite3.connect(history)) as db:
        client_id = "client_turn_id" in {
            row[1] for row in db.execute("PRAGMA table_info(thread_turns)")
        }
        columns = ",client_turn_id" if client_id else ""
        extra = ",?" if client_id else ""
        db.execute(
            "INSERT INTO thread_turns(thread_id,turn_id,rollout_ordinal,status" + columns + ") "
            "VALUES(?,?,0,'completed'" + extra + ")",
            (marker, marker, marker) if client_id else (marker, marker),
        )
        db.commit()
    settings_db = home / ".codex-global-state.sqlite"
    if settings_db.exists():
        with closing(sqlite3.connect(settings_db)) as db:
            db.execute(
                "INSERT INTO settings(scope,key,value) VALUES(?,?,?)", (marker, marker, marker)
            )
            db.commit()
    metadata_db = home / "turn_metadata_1.sqlite"
    exe = str(compat.verify_entry(build))

    def native():
        return ManagedTransport(
            exe, cwd, env=env, root_permissions=policy, executable_digest=build["entry_sha256"]
        )

    def turns(host, thread):
        return host._request(
            "thread/turns/list", {"threadId": thread, "itemsView": "full", "limit": 2}
        )["data"]

    with ThreadingHTTPServer(("127.0.0.1", 0), _LocalProvider) as server:
        server.route, server.marker = "/" + secrets.token_hex(16), marker
        config = home / "config.toml"
        config.write_text(
            config.read_text().replace(
                "127.0.0.1:1/v1", f"127.0.0.1:{server.server_port}{server.route}"
            )
        )
        worker = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        worker.start()
        try:
            with native() as host:
                fixed = host._fixed_start(params)
                started = host._request("thread/start", fixed)
                host._accept_start(started, fixed)
                thread = started["thread"]["id"]
                host._request(
                    "thread/inject_items",
                    {
                        "threadId": thread,
                        "items": [
                            {
                                "type": "message",
                                "role": "user",
                                "content": [
                                    {"type": "input_text", "text": "Private synthetic seed"}
                                ],
                            }
                        ],
                    },
                )
            with native() as host:
                host._resume_id = thread
                fixed = host._fixed_start(params)
                resumed = host._request("thread/resume", {**fixed, "threadId": thread})
                host._accept_start(resumed, fixed, resumed=True)
                reply = host._request(
                    "turn/start",
                    {
                        "threadId": thread,
                        "input": [{"type": "text", "text": "storage check", "text_elements": []}],
                    },
                )
                turn = reply["turn"]["id"]
                deadline = time.monotonic() + 8
                while not any(_marked(row, turn, marker) for row in turns(host, thread)):
                    if time.monotonic() >= deadline:
                        raise compat.Incompatible(
                            "Reader did not persist the completed private store check."
                        )
                    time.sleep(0.08)
            # A host can maintain an index for real rollouts and collect orphan rows.
            # Compare its own completed turn across the cold reopen.
            metadata_before = _turn_metadata(metadata_db, turn)
            with native() as host:
                host._resume_id = thread
                fixed = host._fixed_start(params)
                result = host._request("thread/resume", {**fixed, "threadId": thread})
                host._accept_start(result, fixed, resumed=True)
                view = host._request("thread/read", {"threadId": thread, "includeTurns": True})[
                    "thread"
                ]
                if view["id"] != thread or not all(
                    any(_marked(r, turn, marker) for r in rows)
                    for rows in (view["turns"], turns(host, thread))
                ):
                    raise compat.Incompatible(
                        "Cold native read/list did not recover the completed store check."
                    )
        finally:
            server.shutdown()
            worker.join()
    with closing(_read_db(history)) as db:
        rows = db.execute(
            "SELECT count(*) FROM thread_turns WHERE thread_id=? AND turn_id=? AND status='completed'",
            (thread, turn),
        ).fetchone()
        kept = db.execute(
            "SELECT "
            + ("client_turn_id" if client_id else "turn_id")
            + " FROM thread_turns WHERE thread_id=?",
            (marker,),
        ).fetchone()
        if rows != (1,) or kept != (marker,):
            raise compat.Incompatible(
                "Mixed store lost its completed index row or historical client ID."
            )
    if settings_db.exists():
        with closing(_read_db(settings_db)) as db:
            if db.execute(
                "SELECT value FROM settings WHERE scope=? AND key=?", (marker, marker)
            ).fetchone() != (marker,):
                raise compat.Incompatible("Mixed store lost its private sidecar control.")
    if metadata_before and _turn_metadata(metadata_db, turn) != metadata_before:
        raise compat.Incompatible("Mixed store lost its completed turn metadata on cold recovery.")
    if migrations(home) != expected:
        raise compat.Incompatible("Reader changed the measured native store layout.")
    return thread, turn


def qualify_layout(directory, original, seed, build, expected, fresh):
    basis = {
        "probe": 1,
        "profile": "read-only",
        "package": compat._package_identity(),
        "platform": platform.platform(),
        "adapter": build.get("adapter", "codex-v1"),
        "entry": build["entry_sha256"],
        "actual": expected,
        "initialized": fresh,
    }
    key = store.fingerprint(store.encoded(basis))
    cache = directory / "codex-store-layouts"
    cache.mkdir(mode=0o700, exist_ok=True)
    store.private_dir(cache)
    receipt = cache / (key + ".json")
    if receipt.exists():
        saved = json.loads(compat._capsule(receipt))
        if saved.get("basis") != basis or not all(
            _thread_uuid(saved.get(k)) for k in ("thread", "turn")
        ):
            raise compat.Incompatible("Mixed-store receipt requires reconciliation.")
        compat.verify_entry(build)
        return key
    with tempfile.TemporaryDirectory(dir=cache, prefix=".measure-") as scratch:
        tmp = Path(scratch)
        try:
            thread, turn = _measure(tmp, original, seed, build, expected, fresh)
        except (OSError, sqlite3.Error, ManagedTransportError) as error:
            raise compat.Incompatible(
                f"Mixed-store capability check unavailable or refused: {error}"
            ) from error
        compat.verify_entry(build)
        path = tmp / "receipt"
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
            json.dump({"basis": basis, "thread": thread, "turn": turn}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(path, receipt)
    return key
