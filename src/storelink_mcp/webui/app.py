"""Read-only FastAPI + Plotly web UI over events.db (CLAUDE.md principle 9).

The UI is strictly READ-ONLY: SQLite is opened in URI ``mode=ro`` so a UI bug can
never mutate the events store. It is the local lens, not a Cloud Logging
replacement. Run with:

    uv run python -m storelink_mcp.webui.app   # serves on :8787

Four tabs (single page, vanilla JS + Plotly via CDN):
  - Live      newest-first event stream, rows coloured by outcome
  - Audit     stream='audit' only, plain-English and print-friendly
  - Timeline  one cid's events in order, with cumulative latency
  - Perf      latency boxplot by event + calls/hour stacked bar by tool (last 24h)

API: /api/events (filterable), /api/timeline?cid=, /api/latency, /api/calls
"""

from __future__ import annotations

import json
import os
import pathlib
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI(title="StoreLink MCP — Web UI")

_HERE = pathlib.Path(__file__).parent
DEFAULT_DB_PATH = "./events.db"


# --- read-only db access --------------------------------------------------------

def _connect() -> sqlite3.Connection | None:
    path = pathlib.Path(os.environ.get("STORELINK_DB_PATH", DEFAULT_DB_PATH))
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _read(sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = _connect()
    if conn is None:
        return []
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []  # table not created yet
    finally:
        conn.close()


def _cutoff_24h() -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()


def _to_event(row: sqlite3.Row) -> dict:
    try:
        payload = json.loads(row["payload"]) if row["payload"] else {}
    except (json.JSONDecodeError, TypeError):
        payload = {}
    return {
        "id": row["id"],
        "cid": row["cid"],
        "ts": row["ts"],
        "stream": row["stream"],
        "store_id": row["store_id"],
        "event": row["event"],
        "outcome": payload.get("outcome"),
        "latency_ms": payload.get("latency_ms"),
        "summary": payload.get("summary"),
        "payload": payload,
    }


# --- page -----------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return (_HERE / "index.html").read_text(encoding="utf-8")


# --- api ------------------------------------------------------------------------

@app.get("/api/events")
def api_events(stream: str | None = None, store_id: str | None = None,
               event: str | None = None, event_prefix: str | None = None,
               cid: str | None = None, limit: int = 200) -> list[dict]:
    clauses, params = [], []
    if stream:
        clauses.append("stream = ?"); params.append(stream)
    if store_id:
        clauses.append("store_id = ?"); params.append(store_id)
    if event:
        clauses.append("event = ?"); params.append(event)
    if event_prefix:
        clauses.append("event LIKE ?"); params.append(event_prefix.replace("%", "") + "%")
    if cid:
        clauses.append("cid = ?"); params.append(cid)

    sql = "SELECT id, cid, ts, stream, store_id, event, payload FROM events"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(int(limit), 1000)))
    return [_to_event(r) for r in _read(sql, tuple(params))]


@app.get("/api/timeline")
def api_timeline(cid: str | None = None) -> list[dict]:
    if not cid:
        return []
    rows = _read(
        "SELECT id, cid, ts, stream, store_id, event, payload FROM events "
        "WHERE cid = ? ORDER BY id ASC",
        (cid,),
    )
    events = [_to_event(r) for r in rows]
    cumulative = 0.0
    for e in events:
        if e["latency_ms"] is not None:
            cumulative += e["latency_ms"]
        e["cumulative_latency_ms"] = round(cumulative, 3)
    return events


@app.get("/api/latency")
def api_latency() -> dict[str, list[float]]:
    """latency_ms samples grouped by event over the last 24h (for the boxplot)."""
    rows = _read("SELECT event, payload FROM events WHERE ts >= ?", (_cutoff_24h(),))
    out: dict[str, list[float]] = {}
    for r in rows:
        try:
            payload = json.loads(r["payload"]) if r["payload"] else {}
        except (json.JSONDecodeError, TypeError):
            continue
        latency = payload.get("latency_ms")
        if latency is None:
            continue
        out.setdefault(r["event"], []).append(latency)
    return out


@app.get("/api/calls")
def api_calls() -> list[dict]:
    """Calls per hour per tool (event) over the last 24h (for the stacked bar)."""
    rows = _read("SELECT ts, event FROM events WHERE ts >= ?", (_cutoff_24h(),))
    counts: Counter = Counter()
    for r in rows:
        hour = (r["ts"] or "")[:13]  # YYYY-MM-DDTHH
        counts[(hour, r["event"])] += 1
    return [{"hour": h, "tool": t, "count": c} for (h, t), c in sorted(counts.items())]


def main() -> None:
    import uvicorn

    host = os.environ.get("STORELINK_WEBUI_HOST", "0.0.0.0")
    port = int(os.environ.get("STORELINK_WEBUI_PORT", "8787"))
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
