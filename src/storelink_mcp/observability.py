"""Composite observability: every event fans out to THREE sinks.

Per CLAUDE.md principle 9, every event is populated to all three sinks:

  - stderr JSON  -> FDE debug
  - stdout JSON  -> Cloud Logging audit
  - SQLite       -> events.db, the local lens for the web UI (ADDITIVE, never a
                    Cloud Logging replacement)

SQLite uses WAL mode and a single ``events`` table. The hot columns the web UI
filters on (cid, ts, stream, store_id) are indexed; everything else lives in a
JSON-encoded TEXT ``payload`` column.

A correlation id threads through every event under one context via a ContextVar:
each MCP tool's first line is ``new_correlation_id()`` (principle 7).

The plain-English audit log (``AuditLog``) is a FOURTH, separate artifact: an
append-only file, one line per WRITE, no JSON (principle 8). It also emits an
``audit``-stream event to the three sinks above.

Key values are never logged anywhere (principle 6) — callers must not pass them.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

__all__ = [
    "new_correlation_id",
    "current_correlation_id",
    "debug_event",
    "timed",
    "AuditLog",
    "EventStore",
    "init_db",
]

DEFAULT_DB_PATH = "./events.db"
DEFAULT_AUDIT_LOG = "./audit.log"

_cid_var: ContextVar[str | None] = ContextVar("storelink_cid", default=None)


# --- correlation id -------------------------------------------------------------

def new_correlation_id() -> str:
    """Start a fresh correlation id for this context and return it."""
    cid = uuid.uuid4().hex[:12]
    _cid_var.set(cid)
    return cid


def current_correlation_id() -> str:
    """Return the current correlation id, creating one if none is set yet."""
    cid = _cid_var.get()
    if cid is None:
        cid = new_correlation_id()
    return cid


# --- SQLite events table --------------------------------------------------------

class EventStore:
    """Single-table SQLite events store in WAL mode with indexed hot columns."""

    def __init__(self, db_path: str) -> None:
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._lock = threading.Lock()
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id       INTEGER PRIMARY KEY AUTOINCREMENT,
                    cid      TEXT,
                    ts       TEXT,
                    stream   TEXT,
                    store_id TEXT,
                    event    TEXT,
                    payload  TEXT
                )
                """
            )
            for col in ("cid", "ts", "stream", "store_id"):
                self._conn.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_events_{col} ON events({col})"
                )

    def insert(self, *, cid: str, ts: str, stream: str, store_id: str | None,
               event: str, payload: dict) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO events (cid, ts, stream, store_id, event, payload) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (cid, ts, stream, store_id, event, json.dumps(payload, default=str)),
            )

    def close(self) -> None:
        self._conn.close()


_STORE: EventStore | None = None


def init_db(db_path: str | None = None) -> EventStore:
    """(Re)initialise the module-level event store. Returns it."""
    global _STORE
    if _STORE is not None:
        _STORE.close()
    _STORE = EventStore(db_path or os.environ.get("STORELINK_DB_PATH", DEFAULT_DB_PATH))
    return _STORE


def _store() -> EventStore:
    global _STORE
    if _STORE is None:
        _STORE = EventStore(os.environ.get("STORELINK_DB_PATH", DEFAULT_DB_PATH))
    return _STORE


# --- composite fan-out ----------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _emit(stream: str, event: str, fields: dict) -> dict:
    """Fan one event out to stderr JSON, stdout JSON, and SQLite."""
    store_id = fields.pop("store_id", None)
    if store_id is None:
        store_id = fields.pop("store", None)
    if store_id is not None:
        store_id = str(store_id)

    cid = current_correlation_id()
    ts = _now_iso()

    record = {"cid": cid, "ts": ts, "stream": stream, "event": event, "store_id": store_id}
    record.update(fields)
    line = json.dumps(record, default=str)

    # sys.stdout/stderr are resolved at call time so test capture works.
    print(line, file=sys.stderr, flush=True)
    # The stdout copy is the Cloud Logging audit stream. Under stdio MCP transport
    # stdout is reserved for the JSON-RPC protocol, so it must be silenced there:
    # set STORELINK_JSON_STDOUT=0. The line is identical to the stderr copy, so
    # nothing is lost — the event still lands on stderr and in SQLite.
    if os.environ.get("STORELINK_JSON_STDOUT", "1").lower() not in ("0", "false", "off", "no"):
        print(line, file=sys.stdout, flush=True)
    _store().insert(cid=cid, ts=ts, stream=stream, store_id=store_id, event=event, payload=fields)
    return record


def debug_event(event: str, **fields) -> dict:
    """Emit a debug-stream event to all three sinks."""
    return _emit("debug", event, fields)


@contextmanager
def timed(event: str, **fields):
    """Time a block, recording latency_ms and outcome ok/error.

    Emits exactly one debug event when the block exits. Does NOT swallow the
    exception — on error it records outcome='error' and re-raises.
    """
    start = time.perf_counter()
    outcome = "ok"
    try:
        yield
    except BaseException:
        outcome = "error"
        raise
    finally:
        latency_ms = round((time.perf_counter() - start) * 1000, 3)
        debug_event(event, latency_ms=latency_ms, outcome=outcome, **fields)


# --- plain-English audit log ----------------------------------------------------

class AuditLog:
    """Append-only, plain-English audit file plus an audit-stream event.

    One line per WRITE (principle 8). No JSON in the file; buyers read it.
    """

    def __init__(self, path: str | None = None) -> None:
        self._path = path or os.environ.get("STORELINK_AUDIT_LOG", DEFAULT_AUDIT_LOG)

    def record(self, action: str, *, summary: str, **ctx) -> str:
        """Write one audit line; also emit an audit event to the three sinks."""
        cid = current_correlation_id()
        ts = _now_iso()
        line = f"{ts} [{cid}] {action}: {summary}"
        if ctx:
            details = ", ".join(f"{k}={v}" for k, v in ctx.items())
            line += f" ({details})"
        with open(self._path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

        _emit("audit", action, {**ctx, "summary": summary})
        return line
