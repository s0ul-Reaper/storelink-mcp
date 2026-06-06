# StoreLink MCP Server

An [MCP](https://modelcontextprotocol.io) server that bridges an AI agent to
**Korral's StoreLink** store-ordering and stock-tracking system. It gives a
category buyer's agent a small, **task-shaped** tool surface so the agent makes
replenishment decisions without orchestrating REST calls or doing arithmetic —
the server does that.

> Pilot context: Korral is a European specialty grocery chain (~180 stores,
> ~18k SKUs). The server runs inside Korral's GCP tenancy, holds per-store
> StoreLink API keys that rotate weekly, and exposes five tools to the agent.
> See [DEPLOYMENT.md](DEPLOYMENT.md) for the customer-facing deployment guide.

## What's here

- **Five task-shaped MCP tools** (not nine REST mirrors):
  - `list_stores` / `get_store` — which stores this server can act on.
  - `assess_stock` — the hero. Collapses inventory + 24h POS + SKU + supplier
    into **one flat result** with a `verdict`
    (`out_of_stock | running_empty | tight | ok`) and a
    `recommended_order_quantity`.
  - `raise_replenishment` — the **only write**. Idempotent on
    `store:sku:qty:hour`, audited in plain English on success.
  - `check_replenishment` — recent replenishment activity for a store.
- **Pluggable backend** — a `stub` backend returns deterministic, repeatable
  data (great for demos/tests); an `http` backend talks to the real StoreLink
  API. Auth, retry, and request-building are real either way.
- **Per-store key security** — keys load via a file-per-store `SecretProvider`
  (mirrors a GCP Secret Manager CSI mount). Short TTL cache, **force-reload on a
  401 with exactly one bounded retry** so weekly rotations land live. Keys are
  never logged. Unknown-store calls fail before any network request without
  enumerating the stores we hold.
- **Three-sink observability** — every event fans out to stderr JSON (debug),
  stdout JSON (audit/Cloud Logging), and a local SQLite events store. One
  correlation id threads through every upstream call.
- **Read-only web UI** — FastAPI + Plotly over the SQLite events store, with
  Live / Audit / Timeline / Perf tabs.
- **Containerised** — two images (server + web UI) and a `docker-compose.yml`.
- **Tested** — unit tests per module plus a scenario harness; `uv run pytest`.

## Quickstart

Prerequisites: [uv](https://docs.astral.sh/uv/) and Python 3.12+.

```bash
uv sync                      # create the venv and install deps

# Dev keys for the stub backend (the stub still resolves a per-store key).
# secrets/ is gitignored — these never leave your machine.
mkdir -p secrets/keys
for s in 47 102 3; do echo "dev-key-$s" > "secrets/keys/$s"; done

# Run the MCP server over stdio (stub backend, no real StoreLink needed):
STORELINK_BACKEND=stub \
STORELINK_SECRET_DIR="$PWD/secrets/keys" \
STORELINK_JSON_STDOUT=0 \
uv run python -m storelink_mcp.server
```

`STORELINK_JSON_STDOUT=0` is important when running over **stdio**: stdout is
reserved for the MCP JSON-RPC protocol, so the audit JSON copy is silenced there
(it still goes to stderr and SQLite). Leave it unset for HTTP/Cloud Logging
deployments where stdout is the captured log stream.

## Connecting it to a client

### Claude Code

```bash
claude mcp add storelink -s local \
  -e STORELINK_BACKEND=stub \
  -e STORELINK_SECRET_DIR="$PWD/secrets/keys" \
  -e STORELINK_DB_PATH="$PWD/events.db" \
  -e STORELINK_AUDIT_LOG="$PWD/audit.log" \
  -e STORELINK_JSON_STDOUT=0 \
  -- uv run --directory "$PWD" python -m storelink_mcp.server
```

Then restart Claude Code (MCP servers load at session start) and try:
*"Assess stock for SKU 8847291 at store 47, and order if it's running low."*
Verify with `claude mcp get storelink` (should report **✓ Connected**).

### Any other MCP client

Point your client's MCP config at the same stdio command:

```json
{
  "mcpServers": {
    "storelink": {
      "command": "uv",
      "args": ["run", "--directory", "/abs/path/to/storelink-mcp",
               "python", "-m", "storelink_mcp.server"],
      "env": {
        "STORELINK_BACKEND": "stub",
        "STORELINK_SECRET_DIR": "/abs/path/to/storelink-mcp/secrets/keys",
        "STORELINK_JSON_STDOUT": "0"
      }
    }
  }
}
```

To talk to a real StoreLink instance, set `STORELINK_BACKEND=http` and
`STORELINK_BASE_URL=...`, and provide real per-store keys at
`STORELINK_SECRET_DIR`.

## Web UI & observability

Every event the server emits fans out to **three sinks**, so the same activity
is visible to a debugging FDE, to Cloud Logging, and to a local UI:

| Sink | What | How to read it |
|---|---|---|
| **stderr** | structured debug JSON (per-call latency, outcome, correlation id) | watch the server's stderr |
| **stdout** | audit JSON for Cloud Logging | the server's stdout (disabled under stdio via `STORELINK_JSON_STDOUT=0`) |
| **`audit.log`** | plain-English, one line per write | `cat $STORELINK_AUDIT_LOG` (default `./audit.log`) |
| **`events.db`** | SQLite events table (powers the web UI) | the web UI, or any SQLite reader |

Each tool invocation starts a new correlation id (`cid`) that threads through
all of its upstream calls — grep one `cid` to see a whole action end to end.
Every MCP tool call is wrapped so its **own latency and outcome** are recorded
(`tool.assess_stock`, `tool.raise_replenishment`, …), nested above the
`storelink.*` spans for each upstream leg.

The web UI is a **read-only** lens over `events.db` (it opens SQLite in
`mode=ro` — a UI bug can never mutate the events store). Run it alongside the
server:

```bash
uv run python -m storelink_mcp.webui.app    # serves on http://localhost:8787
# STORELINK_WEBUI_PORT / STORELINK_WEBUI_HOST override the bind address
```

### Live — event stream, coloured by outcome

Newest-first stream with per-call `latency_ms`. Rows are green for `ok`, red for
`error`. Tick **"tool calls only"** to filter to the MCP tool calls, or click a
`cid` to jump to its timeline.

![Live tab — event stream coloured by outcome, with per-call latency](assets/webui-live.png)

### Audit — plain-English writes

Write actions only (`raise_replenishment`), one human-readable line each,
print-friendly. No JSON — buyers read this.

![Audit tab — plain-English replenishment write log](assets/webui-audit.png)

### Perf — latency and throughput (last 24h)

A Plotly boxplot of `latency_ms` by event (tool calls and upstream legs side by
side) and a stacked bar of calls/hour by tool.

![Perf tab — latency boxplot by event and calls/hour stacked bar](assets/webui-perf.png)

### Timeline

Enter a `cid` (or click one in Live) to see every event for that one action in
order, with cumulative latency down the call.

## Testing

```bash
uv run pytest                      # full unit suite
uv run pytest tests/test_client.py # one module
uv run python -m tests.e2e         # scenario harness: buyer task, key rotation,
                                   # unknown-store refusal (banner-delimited output)
```

## Running with Docker (captures live traffic)

`docker compose` runs the server over the **streamable-HTTP transport** so your
MCP client can connect to it and **every tool call you make is captured** into
the shared `events.db` — which the web UI reads live. No fake/seed data.

```bash
docker compose up -d --build
```

This starts two services against the stub backend, sharing an `events.db` volume:
- **mcp** — the server, MCP endpoint at `http://localhost:8080/mcp`
- **webui** — read-only UI at `http://localhost:8787`

Point your client at the running server, then watch it live:

```bash
# Claude Code (HTTP transport):
claude mcp add --transport http storelink-docker http://localhost:8080/mcp
# ...then restart Claude Code and make some tool calls.
```

Open <http://localhost:8787>, tick **"auto (5s)"** on the Live tab, and your
calls appear as they happen — latency, outcomes, audit lines, Perf charts.
`./secrets/keys` is mounted read-only into the server, mirroring the production
CSI mount.

## Configuration

| Variable | Meaning | Default |
|---|---|---|
| `STORELINK_BACKEND` | `stub` or `http` | `stub` |
| `STORELINK_BASE_URL` | StoreLink URL (http backend) | — |
| `STORELINK_STORES` | comma list of served stores | `47,102,3` |
| `STORELINK_SECRET_BACKEND` | `file` or `env` | `file` |
| `STORELINK_SECRET_DIR` | per-store keys directory | `/etc/storelink/keys` |
| `STORELINK_SECRET_TTL` | key cache seconds | `300` |
| `STORELINK_DB_PATH` | SQLite events path | `./events.db` |
| `STORELINK_AUDIT_LOG` | audit log path | `./audit.log` |
| `STORELINK_RETENTION_DAYS` | events retention window (policy; pruning not yet scheduled — see Next steps) | `30` |
| `STORELINK_JSON_STDOUT` | mirror audit JSON to stdout (`0` to disable for stdio) | `1` |
| `STORELINK_TRANSPORT` | `stdio` or `streamable-http` | `stdio` |
| `STORELINK_MCP_HOST` | MCP bind host (HTTP transport) | `127.0.0.1` |
| `STORELINK_MCP_PORT` | MCP bind port (HTTP transport) | `8080` |
| `STORELINK_WEBUI_HOST` | web UI bind host | `0.0.0.0` |
| `STORELINK_WEBUI_PORT` | web UI bind port | `8787` |

## Next steps & success metrics

The pilot's goal is to prove that an agent on top of StoreLink makes Korral's
buyers **faster and more accurate** at replenishment — measurably. We instrument
for that from day one: the `events.db` / audit log already capture per-call
latency, outcomes, throughput, and every order raised.

### Operational KPIs (measured directly from this server)

These come straight from the observability we ship — the Perf tab and `events.db`.

| KPI | How it's measured | Pilot target |
|---|---|---|
| `assess_stock` latency (p50 / p95) | `latency_ms` on `tool.assess_stock` events | p95 < 2 s end-to-end (real backend) |
| Tool error rate | share of `tool.*` events with `outcome=error` | < 1% of calls |
| Duplicate orders | distinct `idempotency_key` vs orders raised | exactly 0 duplicates |
| Throughput | calls/hour by tool (Perf tab) | sustains pilot store volume |
| Upstream health | `outcome=error` on `storelink.*` spans | < 0.5%, alert on spikes |

### Business KPIs (Korral measures; the agent moves them)

| KPI | Definition | Success direction |
|---|---|---|
| Stockout rate | % of in-scope SKUs out of stock at pilot stores | ↓ vs pre-pilot baseline |
| Replenishment decision time | time from "which stores run dry?" to a raised order | ↓ from minutes to seconds |
| Lost sales (€) | estimated revenue lost to stockouts on pilot SKUs | ↓ |
| Overstock / waste | over-ordering of perishables (specialty grocery is waste-sensitive) | ↓, no regression |
| Buyer adoption | % of replenishment decisions made via the agent | ↑ over the pilot |
| Recommendation acceptance | % of `recommended_order_quantity` raised unchanged | high & stable |

### What a successful Korral pilot looks like (measurable)

> Over an **8-week pilot across the agreed pilot stores and SKUs**, the agent cut
> the average replenishment decision from **~X minutes to under Y seconds**,
> reduced stockouts on pilot SKUs by **Z%** with **no increase in overstock**,
> held **p95 `assess_stock` latency under 2 s** and **tool error rate under 1%**,
> and raised **zero duplicate orders**. Buyers accepted **≥ N%** of the agent's
> recommendations unchanged.

Baselines for X, Y, Z, N are set with Korral in week 0 (see DEPLOYMENT.md
day-1 confirmations: pilot store scope and log/PII policy).

### Engineering next steps

- Wire `STORELINK_RETENTION_DAYS` to a scheduled prune (Kubernetes CronJob).
- Harden the image: non-root `securityContext`, read-only root filesystem.
- Exercise the `http` backend against a real StoreLink staging endpoint.
- Put the (read-only) web UI behind Korral SSO before exposing it.

## Repository layout

```
src/storelink_mcp/
  secrets.py          per-store key loading (file/env), TTL cache, force-reload
  client.py           StoreLinkClient — stub/http, auth, bounded 401 rotation
  observability.py    correlation ids + three-sink fan-out + audit log
  server.py           FastMCP server and the five tools
  retention.py        events.db retention policy (prune; scheduling TBD)
  webui/              read-only FastAPI + Plotly UI (app.py, index.html)
tests/                unit tests per module + e2e scenario harness
Dockerfile  Dockerfile.webui  docker-compose.yml
CLAUDE.md             architecture + non-negotiable design principles
DEPLOYMENT.md         customer-facing deployment guide
```

> Note: `secrets/`, `events.db`, and `*.log` are gitignored and never committed.
