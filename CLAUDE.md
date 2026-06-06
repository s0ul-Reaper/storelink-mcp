# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 1. Project overview

An MCP server that bridges a Duvo agent to **Korral's StoreLink** tool. Korral is a European
specialty grocery chain (~180 stores, ~18,000 active SKUs); StoreLink is their homegrown
store-ordering and stock-tracking system that category buyers use daily for replenishment
"detective work" — comparing on-hand vs POS, predicting which stores will run dry, and raising
orders. This server runs inside Korral's GCP tenancy, holds per-store StoreLink API keys that
rotate weekly, and exposes a small, **task-shaped** tool surface so the agent makes decisions
without orchestrating REST calls or doing arithmetic itself.

## 2. Architecture in one paragraph

Five task-shaped MCP tools sit on top of a `StoreLinkClient` (pluggable `stub`/`http` backend)
and a `SecretProvider` (pluggable, file-per-store by default). The hero tool `assess_stock`
collapses `/inventory + /pos + /skus + /suppliers` into a single verdict plus a recommended
order quantity. The only write tool is `raise_replenishment`, idempotent on `store:sku:qty:hour`.
Auth/retry/request-building is real even when the wire is stubbed. Every event fans out to three
sinks — stderr JSON (FDE debug), stdout JSON (Cloud Logging audit), and a local SQLite events
table (`events.db`) that backs a read-only FastAPI + Plotly web UI.

## 3. Repository layout

```
src/storelink_mcp/
  secrets.py          SecretProvider (file/env backends), per-store key load + TTL cache
  client.py           StoreLinkClient, stub/http backends, auth, retry, 401 rotation
  observability.py    new_correlation_id(), three-sink fan-out, audit writer
  server.py           FastMCP server + the five tools (python -m storelink_mcp.server)
  retention.py        prunes events.db past STORELINK_RETENTION_DAYS
  webui/
    app.py            FastAPI app on :8787, read-only over events.db
    index.html        Live / Audit / Timeline / Perf tabs
tests/
  e2e.py              scenario harness (python -m tests.e2e) — the headline test
  test_secrets.py  test_client.py  test_observability.py
  test_key_rotation.py  test_retention.py
secrets/keys/         gitignored local dev keys (one file per store)
Dockerfile  Dockerfile.webui  docker-compose.yml
README.md  DEPLOYMENT.md  pyproject.toml
```

## 4. Commands (uv-based)

```bash
uv sync                                    # install deps
uv run python -m storelink_mcp.server      # MCP server over stdio
uv run python -m storelink_mcp.webui.app   # web UI on :8787
uv run pytest                              # all tests
uv run pytest tests/test_client.py         # one test file
uv run pytest tests/test_client.py::test_name -q   # one test
uv run python -m tests.e2e                 # scenario harness
docker build -f Dockerfile -t storelink-mcp .
docker compose up -d --build
```

## 5. Environment variables

| Variable                  | Meaning                          | Default                |
|---------------------------|----------------------------------|------------------------|
| `STORELINK_SECRET_BACKEND`| `file` \| `env`                  | `file`                 |
| `STORELINK_SECRET_DIR`    | keys directory                   | `/etc/storelink/keys`  |
| `STORELINK_SECRET_TTL`    | key cache seconds                | `300`                  |
| `STORELINK_BACKEND`       | `stub` \| `http`                 | `stub`                 |
| `STORELINK_BASE_URL`      | StoreLink URL (http backend)     | —                      |
| `STORELINK_STORES`        | comma list of known stores       | `47,102,3`             |
| `STORELINK_DB_PATH`       | SQLite events path               | `./events.db`          |
| `STORELINK_AUDIT_LOG`     | audit log path                   | `./audit.log`          |
| `STORELINK_RETENTION_DAYS`| retention window                 | `30`                   |

## 6. Design principles — DO NOT VIOLATE

1. **Tools are task-shaped, not API-shaped.** A new tool must answer "what does the buyer
   actually do?" before "what endpoint does this map to?" Never add a 1:1 REST mirror.
2. **MCP tool functions return errors as data** — `{"error": "...", "message": "..."}` — and
   never raise. Internal modules raise; tools catch and convert at the boundary.
3. **Per-store key scope IS the security model.** No fallback "service" key. No tool that
   enumerates keys. Blast radius is always exactly one store.
4. **The 401 rotation retry is bounded to exactly ONE attempt, in code (not config).** On 401,
   force-reload the key and retry once. A second 401 raises a non-retryable error. Never loop.
5. **Unknown-store calls fail BEFORE any network request**, and the error message must NOT
   enumerate which stores we hold.
6. **Never log key values. Anywhere.** Not in stderr debug, not in audit, not in SQLite.
7. **Every MCP tool's first line is `new_correlation_id()`.** The FDE debug workflow depends on
   one id threading through every upstream call for a request.
8. **Audit log is plain English, append-only, one line per WRITE.** No JSON in the audit file.
   No audit entries for reads. No UPDATEs — append only.
9. **SQLite is ADDITIVE to stdout/stderr.** Prod still ships JSON to Cloud Logging; SQLite is
   the local lens, never a Cloud Logging replacement. All three sinks fire for every event.
10. **One write tool in v1 — `raise_replenishment`.** Cancel/modify/batch-write are out of pilot
    scope without explicit approval.
11. **Idempotency:** `raise_replenishment` is idempotent on `store:sku:qty:hour`.
12. **Caching:** SKU and supplier master data MAY be cached; inventory and POS NEVER are.

## 7. Module-by-module behavioural notes

- **secrets.py** — `SecretProvider` with `file` (one file per store, matching a k8s Secret / GCP
  Secret Manager CSI mount; same shape in dev and prod) and `env` backends. TTL-cached
  (`STORELINK_SECRET_TTL`). Exposes a per-store key lookup and a force-reload used by 401
  rotation. Must never return or log key material in errors.
- **client.py** — `StoreLinkClient` over `httpx`, with `stub` and `http` backends. Auth, retry,
  and request building are real even on the stub backend. Implements the bounded 401 rotation
  (principle 4) and the pre-flight unknown-store guard (principle 5).
- **observability.py** — `new_correlation_id()` and the three-sink fan-out (stderr JSON debug,
  stdout JSON audit-for-Cloud-Logging, SQLite events table) plus the plain-English append-only
  audit-log writer. Single chokepoint so no sink is ever skipped.
- **server.py** — FastMCP server hosting the five tools. `assess_stock` is the hero: fans out to
  inventory/pos/skus/suppliers and returns a verdict + recommended order qty. The server does
  the arithmetic and orchestration; the agent does not. `raise_replenishment` is the sole write.
- **retention.py** — prunes `events.db` rows older than `STORELINK_RETENTION_DAYS`. Operates only
  on the local SQLite lens, never on Cloud Logging.
- **webui/app.py + index.html** — FastAPI + Plotly, strictly read-only over `events.db`, four
  tabs: Live, Audit, Timeline, Perf. Serves on `:8787`.

## 8. Testing approach

The **scenario harness (`tests/e2e.py`, run via `python -m tests.e2e`) is the headline** — it
drives realistic buyer scenarios end-to-end against the stub backend. Per-module unit tests
support it: `test_secrets.py`, `test_client.py`, `test_observability.py`, `test_key_rotation.py`
(the exactly-once 401 retry is its own suite — guard the bound), and `test_retention.py`.

**Commit discipline:** after any feature, module, or meaningful unit of work, run `uv run pytest`.
If and only if all tests pass, immediately create a Git commit before moving on. Each commit must
be a stable, working checkpoint. If tests fail, fix first — do not commit a failing state.

## 9. Customer constraints (Korral)

- Runs inside Korral's GCP tenancy on **GKE**, not on the public internet.
- A **NetworkPolicy** lets the namespace reach only the StoreLink internal address — **no public
  egress**. Design assuming you cannot call out.
- Per-store keys **rotate weekly** by Korral IT, mounted via **Secret Manager CSI** (drives the
  file-per-store backend shape and the TTL cache + 401 force-reload).
- Frequent post-go-live updates → **digest-pinned images, GitOps deploys, rollback by digest**.

## 10. Common requests + how to respond

- *"Add a tool mirroring a StoreLink endpoint."* → Wrong shape. Reframe around the buyer's task
  (see principle 1).
- *"Add cancel/modify replenishment."* → Out of pilot scope; needs explicit approval (principle 10).
- *"Cache everything for speed."* → Fine for SKU/supplier master; NEVER for inventory or POS
  (principle 12).
- *"Make the 401 retry resilient by looping."* → No. The single-attempt bound is the safety
  property (principle 4).
- *"Move the audit log to JSON for consistency."* → No. Buyers read it in plain English
  (principle 8).
