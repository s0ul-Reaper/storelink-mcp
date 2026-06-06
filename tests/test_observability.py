"""Unit tests for observability.py: three-sink fan-out, timed(), AuditLog, cid threading."""

from __future__ import annotations

import json
import sqlite3

import pytest

from storelink_mcp.observability import (
    AuditLog,
    current_correlation_id,
    debug_event,
    init_db,
    new_correlation_id,
    timed,
)


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "events.db"
    init_db(str(path))
    return path


def _rows(path, **where):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    sql = "SELECT * FROM events"
    params: list = []
    if where:
        clauses = " AND ".join(f"{k} = ?" for k in where)
        sql += " WHERE " + clauses
        params = list(where.values())
    sql += " ORDER BY id"
    rows = conn.execute(sql, params).fetchall()
    conn.close()
    return rows


# --- debug_event ----------------------------------------------------------------

def test_debug_event_writes_a_row(db_path):
    new_correlation_id()
    debug_event("assess_stock.start", store="47", sku="OAT-1")

    rows = _rows(db_path, event="assess_stock.start")
    assert len(rows) == 1
    row = rows[0]
    assert row["stream"] == "debug"
    assert row["store_id"] == "47"
    payload = json.loads(row["payload"])
    assert payload["sku"] == "OAT-1"
    assert "store_id" not in payload  # hot column lifted out of the JSON payload


def test_debug_event_fans_out_to_stdout_and_stderr(db_path, capsys):
    new_correlation_id()
    debug_event("ping", foo=1)

    captured = capsys.readouterr()
    out = json.loads(captured.out.strip())
    err = json.loads(captured.err.strip())
    assert out == err
    assert out["event"] == "ping"
    assert out["foo"] == 1


# --- timed ----------------------------------------------------------------------

def test_timed_records_latency_on_ok(db_path):
    new_correlation_id()
    with timed("upstream.inventory"):
        pass

    rows = _rows(db_path, event="upstream.inventory")
    assert len(rows) == 1
    payload = json.loads(rows[0]["payload"])
    assert payload["outcome"] == "ok"
    assert payload["latency_ms"] >= 0


def test_timed_records_error_and_reraises(db_path):
    new_correlation_id()
    with pytest.raises(ValueError):
        with timed("upstream.inventory"):
            raise ValueError("boom")

    rows = _rows(db_path, event="upstream.inventory")
    assert len(rows) == 1
    payload = json.loads(rows[0]["payload"])
    assert payload["outcome"] == "error"
    assert payload["latency_ms"] >= 0


# --- AuditLog -------------------------------------------------------------------

def test_audit_writes_file_and_sqlite(db_path, tmp_path):
    audit_path = tmp_path / "audit.log"
    new_correlation_id()
    audit = AuditLog(str(audit_path))

    audit.record(
        "raise_replenishment",
        summary="Ordered 24 of OAT-1 for store 47",
        store="47", sku="OAT-1", qty=24,
    )

    # Plain-English file: one line, no JSON.
    contents = audit_path.read_text(encoding="utf-8").strip()
    assert contents.count("\n") == 0
    assert "Ordered 24 of OAT-1 for store 47" in contents
    assert "{" not in contents

    # SQLite audit-stream row.
    rows = _rows(db_path, stream="audit")
    assert len(rows) == 1
    assert rows[0]["event"] == "raise_replenishment"
    assert rows[0]["store_id"] == "47"
    payload = json.loads(rows[0]["payload"])
    assert payload["qty"] == 24
    assert payload["summary"].startswith("Ordered 24")


# --- correlation id threading ---------------------------------------------------

def test_cid_threads_across_events(db_path):
    cid = new_correlation_id()
    debug_event("first")
    debug_event("second")
    AuditLog(str(db_path.parent / "audit.log")).record("write", summary="did a thing")

    rows = _rows(db_path)
    assert len(rows) == 3
    assert {r["cid"] for r in rows} == {cid}
    assert current_correlation_id() == cid
