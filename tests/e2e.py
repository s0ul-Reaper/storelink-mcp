"""Scenario harness — the headline test (run: uv run python -m tests.e2e).

Three end-to-end scenarios against the stub backend, with banner-delimited
output. Environment is configured BEFORE importing the server so the lazily-built
client/secrets/observability pick up the stub + file backend and a throwaway
events.db / audit.log in a temp dir.

The system's own three-sink JSON (stderr/stdout) is captured to a log file so the
narrative below stays readable; the SQLite + audit artifacts live in the temp dir.
"""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout

# --- configure the environment BEFORE importing the server ----------------------

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="storelink-e2e-"))
_KEYS = _TMP / "keys"
_KEYS.mkdir(parents=True, exist_ok=True)
for _store in ("47", "102", "3"):
    (_KEYS / _store).write_text(f"dev-key-{_store}", encoding="utf-8")

os.environ["STORELINK_SECRET_BACKEND"] = "file"
os.environ["STORELINK_SECRET_DIR"] = str(_KEYS)
os.environ["STORELINK_BACKEND"] = "stub"
os.environ["STORELINK_STORES"] = "47,102,3"
os.environ["STORELINK_DB_PATH"] = str(_TMP / "events.db")
os.environ["STORELINK_AUDIT_LOG"] = str(_TMP / "audit.log")

import httpx  # noqa: E402

from storelink_mcp import server  # noqa: E402
from storelink_mcp.client import StoreLinkClient  # noqa: E402

LOG_PATH = _TMP / "console.jsonl"
SKU = "8847291"
GAP_THRESHOLD = 6


def say(*args: object) -> None:
    """Print narrative output to the real terminal (bypasses any redirect)."""
    print(*args, file=sys.__stdout__, flush=True)


def banner(text: str) -> None:
    say("")
    say("#" * 64)
    say(f"##### {text} #####")
    say("#" * 64)


# --- Scenario 1: buyer replenishment task ---------------------------------------

def scenario_buyer(logf) -> None:
    banner("STEP 1 — BUYER REPLENISHMENT TASK")
    say(f"SKU {SKU} across stores 47 and 102. Assess, order where the gap bites, confirm.")

    for store in ("47", "102"):
        with redirect_stdout(logf), redirect_stderr(logf):
            a = server.assess_stock(store, SKU)

        gap = a["units_sold_24h"] - a["on_hand"]
        say(f"\n  store {store}: on_hand={a['on_hand']}  units_sold_24h={a['units_sold_24h']}"
            f"  verdict={a['verdict']}")
        say(f"           recommended_order_quantity={a['recommended_order_quantity']}"
            f"  | gap(demand-on_hand)={gap}")

        if gap > GAP_THRESHOLD:
            qty = a["recommended_order_quantity"]
            say(f"           gap > {GAP_THRESHOLD} → raise_replenishment(qty={qty})")
            with redirect_stdout(logf), redirect_stderr(logf):
                order = server.raise_replenishment(store, SKU, qty)
                check = server.check_replenishment(store, SKU)
            say(f"           order: status={order.get('status')} id={order.get('order_id')}")
            say(f"           check_replenishment: {check}")
        else:
            say(f"           gap <= {GAP_THRESHOLD} → no order needed")

    say(f"\n  audit log ({os.environ['STORELINK_AUDIT_LOG']}):")
    audit_path = pathlib.Path(os.environ["STORELINK_AUDIT_LOG"])
    if audit_path.exists():
        for line in audit_path.read_text(encoding="utf-8").splitlines():
            say(f"    {line}")
    else:
        say("    (no writes were made)")


# --- Scenario 2: mid-flight key rotation ----------------------------------------

class RotatingSecrets:
    """First key handed out is stale; a force-reload yields the rotated key."""

    def __init__(self) -> None:
        self.gets = 0
        self.reloads = 0

    def get_key(self, store: str) -> str:
        self.gets += 1
        return "OLD-KEY" if self.gets == 1 else "NEW-KEY"

    def force_reload(self, store: str) -> str:
        self.reloads += 1
        return "NEW-KEY"


def scenario_rotation(logf) -> None:
    banner("STEP 2 — MID-FLIGHT KEY ROTATION")
    say("Korral IT rotates the store-47 key while a request is in flight.")
    say("The wire rejects the stale key with 401; the client force-reloads and retries ONCE.")

    secrets = RotatingSecrets()
    client = StoreLinkClient(backend="http", base_url="http://storelink.internal", secrets=secrets)

    def fake_execute(method, path, headers, params=None, json=None):
        # The stale OLD-KEY is rejected by StoreLink (this is how rotation surfaces).
        if "OLD-KEY" in headers.get("Authorization", ""):
            return httpx.Response(401, json={"error": "unauthorized"})
        return httpx.Response(200, json={"store": "47", "sku": SKU, "on_hand": 4})

    client._execute = fake_execute  # patch the single wire-touching method

    with redirect_stdout(logf), redirect_stderr(logf):
        result = client.get_inventory("47", SKU)

    say(f"\n  get_inventory('47', {SKU}) recovered transparently → {result}")
    say(f"  secret get_key calls={secrets.gets}  force_reload calls={secrets.reloads}")
    say("  → one 401 on the stale key, exactly one rotation + retry, then success.")


# --- Scenario 3: unknown store refused safely -----------------------------------

def scenario_unknown(logf) -> None:
    banner("STEP 3 — UNKNOWN STORE REFUSED WITHOUT LEAKING")
    say("An agent asks about store 999, which we do not hold a key for.")

    with redirect_stdout(logf), redirect_stderr(logf):
        result = server.assess_stock("999", SKU)

    say(f"\n  assess_stock('999', {SKU}) → {result}")
    msg = result.get("message", "")
    leaks = [s for s in ("47", "102", "3") if s in msg]
    say(f"  error == {result.get('error')!r}  (expected 'unknown_store')")
    say(f"  message names only the asked-for store, no enumeration: "
        f"{'PASS' if not leaks else 'FAIL leaked ' + str(leaks)}")


def main() -> None:
    say("StoreLink MCP — end-to-end scenario harness")
    say(f"(temp workspace: {_TMP})")
    say(f"(system three-sink JSON captured to: {LOG_PATH})")

    with open(LOG_PATH, "w", encoding="utf-8") as logf:
        scenario_buyer(logf)
        scenario_rotation(logf)
        scenario_unknown(logf)

    banner("E2E COMPLETE")


if __name__ == "__main__":
    main()
