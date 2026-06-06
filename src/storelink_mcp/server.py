"""FastMCP server hosting the five task-shaped tools (CLAUDE.md).

Tools are task-shaped, not API-shaped (principle 1):

  - list_stores        which stores this server can act on
  - get_store          confirm a single store is served
  - assess_stock       HERO: collapse inventory + 24h POS + SKU + supplier into
                       ONE flat result with a verdict + recommended order qty
  - raise_replenishment  the ONLY write; idempotent on store:sku:qty:hour; audited
  - check_replenishment  read recent replenishment for a store

Contract rules enforced here:
  - Every tool's first line is new_correlation_id() (principle 7).
  - Each upstream call is wrapped in timed("storelink.<op>", ...) so latency and
    outcome land in all three sinks.
  - Tools return errors as data — {"error": ..., "message": ...} — and never
    raise out (principle 2). Internal modules raise; tools catch + convert.
  - assess_stock's supplier lookup is best-effort: on failure it sets
    supplier_lead_time_days=None and continues with a safe default.
  - The assess_stock result is FLAT — every numeric the agent reasons about is
    top-level — and verdict is one of out_of_stock|running_empty|tight|ok.
"""

from __future__ import annotations

import math
import os

from mcp.server.fastmcp import FastMCP

from .client import StoreLinkError, client_from_env
from .observability import AuditLog, debug_event, new_correlation_id, timed
from .secrets import UnknownStoreError, secret_provider_from_env

# Host/port only matter for the HTTP/SSE transports; ignored under stdio.
mcp = FastMCP(
    "storelink",
    host=os.environ.get("STORELINK_MCP_HOST", "127.0.0.1"),
    port=int(os.environ.get("STORELINK_MCP_PORT", "8080")),
)

# Replenishment math defaults (in code, not config — see CLAUDE.md philosophy).
DEFAULT_LEAD_DAYS = 3
REVIEW_DAYS = 7

# Lazily-built singletons. Tests may assign these directly to inject fakes.
_CLIENT = None
_AUDIT: AuditLog | None = None
_STORES: list[str] | None = None


def _client():
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = client_from_env(secret_provider_from_env())
    return _CLIENT


def _audit() -> AuditLog:
    global _AUDIT
    if _AUDIT is None:
        _AUDIT = AuditLog()
    return _AUDIT


def _stores() -> list[str]:
    global _STORES
    if _STORES is None:
        raw = os.environ.get("STORELINK_STORES", "47,102,3")
        _STORES = [s.strip() for s in raw.split(",") if s.strip()]
    return _STORES


def _error(exc: Exception) -> dict:
    """Convert an internal exception into the tool error-as-data shape."""
    if isinstance(exc, UnknownStoreError):
        return {"error": "unknown_store", "message": str(exc)}
    if isinstance(exc, StoreLinkError):
        return {"error": "upstream_error", "message": str(exc)}
    return {"error": "internal_error", "message": str(exc)}


# --- replenishment decision logic (pure, testable) ------------------------------

def _verdict(on_hand: int, units_sold_24h: int, lead_days: int | None) -> str:
    if on_hand <= 0:
        return "out_of_stock"
    if units_sold_24h <= 0:
        return "ok"  # no recent demand → current stock is plenty
    days_cover = on_hand / units_sold_24h
    tight_below = lead_days if lead_days is not None else DEFAULT_LEAD_DAYS
    if days_cover < 1:
        return "running_empty"
    if days_cover < tight_below:
        return "tight"
    return "ok"


def _recommend(on_hand: int, units_sold_24h: int, lead_days: int | None,
               case_pack: int | None, min_order_qty: int | None) -> int:
    """Order enough to cover lead time + a review cycle, rounded to a case pack."""
    if units_sold_24h <= 0:
        return 0
    lead = lead_days if lead_days is not None else DEFAULT_LEAD_DAYS
    horizon = lead + REVIEW_DAYS
    target_units = math.ceil(units_sold_24h * horizon)
    shortfall = max(0, target_units - on_hand)
    if shortfall == 0:
        return 0
    order = shortfall
    if min_order_qty:
        order = max(order, int(min_order_qty))
    if case_pack:
        order = math.ceil(order / case_pack) * case_pack
    return int(order)


# --- tools ----------------------------------------------------------------------

@mcp.tool()
def list_stores() -> dict:
    """List the stores this server is authorised to act on (no key material)."""
    new_correlation_id()
    try:
        with timed("tool.list_stores"):
            return {"stores": _stores()}
    except Exception as exc:  # noqa: BLE001 - tools return errors as data
        return _error(exc)


@mcp.tool()
def get_store(store: str) -> dict:
    """Confirm a single store is served by this server."""
    new_correlation_id()
    try:
        store = str(store)
        with timed("tool.get_store", store=store):
            if store not in _stores():
                return {"error": "unknown_store",
                        "message": f"Store {store!r} is not served by this server."}
            return {"store": store, "known": True}
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@mcp.tool()
def assess_stock(store: str, sku: str) -> dict:
    """Hero tool: one flat stock verdict + recommended order qty for store/sku."""
    new_correlation_id()
    try:
        store = str(store)
        client = _client()

        # tool.assess_stock captures end-to-end latency/outcome for the whole call;
        # the nested storelink.* spans capture each upstream leg.
        with timed("tool.assess_stock", store=store, sku=sku):
            with timed("storelink.inventory", store=store, sku=sku):
                inventory = client.get_inventory(store, sku)
            with timed("storelink.pos", store=store, sku=sku):
                pos = client.get_pos(store, sku, since="P1D")  # 24h POS
            with timed("storelink.sku", store=store, sku=sku):
                sku_info = client.get_sku(store, sku)

            # Supplier is best-effort: on failure, continue without lead-time data.
            supplier_id = None
            supplier_lead_time_days = None
            min_order_qty = None
            try:
                with timed("storelink.supplier", store=store, sku=sku):
                    supplier = client.get_supplier(store, sku)
                supplier_id = supplier.get("supplier_id")
                supplier_lead_time_days = supplier.get("lead_time_days")
                min_order_qty = supplier.get("min_order_qty")
            except Exception as exc:  # noqa: BLE001 - degrade gracefully
                debug_event("storelink.supplier.degraded", store=store, sku=sku, reason=str(exc))

            on_hand = int(inventory.get("on_hand", 0))
            units_sold_24h = int(pos.get("units_sold", 0))
            case_pack = sku_info.get("case_pack")

            verdict = _verdict(on_hand, units_sold_24h, supplier_lead_time_days)
            recommended = _recommend(on_hand, units_sold_24h, supplier_lead_time_days,
                                     case_pack, min_order_qty)

            debug_event("assess_stock.verdict", store=store, sku=sku, verdict=verdict,
                        recommended_order_quantity=recommended)
            return {
                "store": store,
                "sku": sku,
                "sku_name": sku_info.get("name"),
                "on_hand": on_hand,
                "units_sold_24h": units_sold_24h,
                "case_pack": case_pack,
                "supplier_id": supplier_id,
                "supplier_lead_time_days": supplier_lead_time_days,
                "min_order_qty": min_order_qty,
                "verdict": verdict,
                "recommended_order_quantity": recommended,
            }
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@mcp.tool()
def raise_replenishment(store: str, sku: str, qty: int) -> dict:
    """The ONLY write tool. Idempotent on store:sku:qty:hour. Audited on success."""
    new_correlation_id()
    try:
        store = str(store)
        qty = int(qty)
        if qty <= 0:
            return {"error": "invalid_quantity", "message": "qty must be a positive integer."}

        client = _client()
        idempotency_key = client.build_idempotency_key(store, sku, qty)
        with timed("tool.raise_replenishment", store=store, sku=sku, qty=qty):
            with timed("storelink.replenishment.post", store=store, sku=sku, qty=qty):
                result = client.post_replenishment(store, sku, qty, idempotency_key=idempotency_key)

            # Audit only on a successful write — plain English, one line.
            _audit().record(
                "raise_replenishment",
                summary=f"Raised replenishment of {qty} units of {sku} for store {store}",
                store=store, sku=sku, qty=qty,
                order_id=result.get("order_id"), idempotency_key=idempotency_key,
            )
            return result
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@mcp.tool()
def check_replenishment(store: str, sku: str | None = None) -> dict:
    """Read recent replenishment activity for a store (optionally one sku)."""
    new_correlation_id()
    try:
        store = str(store)
        client = _client()
        with timed("tool.check_replenishment", store=store, sku=sku):
            with timed("storelink.replenishment.get", store=store, sku=sku):
                return client.get_replenishment(store, sku)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


def main() -> None:
    """Run the MCP server, logging server.start at boot.

    Transport is chosen by STORELINK_TRANSPORT (default ``stdio`` for local
    clients that launch the server as a subprocess). Set ``streamable-http`` to
    expose a network endpoint a client can connect to — this is how the Docker
    image is run so a reviewer's real traffic is captured into events.db.
    """
    transport = os.environ.get("STORELINK_TRANSPORT", "stdio")
    debug_event("server.start",
                backend=os.environ.get("STORELINK_BACKEND", "stub"),
                transport=transport,
                stores=_stores())
    if transport == "stdio":
        mcp.run()
    else:
        mcp.run(transport=transport)


if __name__ == "__main__":
    main()
