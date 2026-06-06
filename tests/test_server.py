"""Unit tests for server.py: error-as-data, assess_stock shape/verdict, audited write."""

from __future__ import annotations

import pytest

from storelink_mcp import server
from storelink_mcp.client import StoreLinkClient, StoreLinkError
from storelink_mcp.observability import AuditLog, init_db
from storelink_mcp.secrets import UnknownStoreError

KNOWN_STORES = ["47", "102", "3"]


class FakeSecrets:
    def get_key(self, store: str) -> str:
        if str(store) in KNOWN_STORES:
            return "k"
        raise UnknownStoreError(f"No key configured for store {store!r}.")

    def force_reload(self, store: str) -> str:
        return "k"


@pytest.fixture(autouse=True)
def wired(tmp_path):
    init_db(str(tmp_path / "events.db"))
    server._CLIENT = StoreLinkClient(backend="stub", secrets=FakeSecrets())
    server._AUDIT = AuditLog(str(tmp_path / "audit.log"))
    server._STORES = list(KNOWN_STORES)
    yield tmp_path
    server._CLIENT = None
    server._AUDIT = None
    server._STORES = None


# --- list_stores / get_store ----------------------------------------------------

def test_list_stores():
    assert server.list_stores() == {"stores": KNOWN_STORES}


def test_get_store_known():
    assert server.get_store("47") == {"store": "47", "known": True}


def test_get_store_unknown_returns_error_data():
    result = server.get_store("999")
    assert result["error"] == "unknown_store"
    assert "999" in result["message"]
    assert "47" not in result["message"]  # never enumerate held stores


# --- assess_stock ---------------------------------------------------------------

def test_assess_stock_returns_flat_result():
    result = server.assess_stock("47", "OAT-1")
    for key in ("store", "sku", "on_hand", "units_sold_24h", "case_pack",
                "supplier_lead_time_days", "verdict", "recommended_order_quantity"):
        assert key in result
    assert result["verdict"] in ("out_of_stock", "running_empty", "tight", "ok")
    assert isinstance(result["recommended_order_quantity"], int)
    # flat: top-level numerics, no nested upstream dicts
    assert not any(isinstance(v, dict) for v in result.values())


def test_assess_stock_unknown_store_returns_error_not_raise():
    result = server.assess_stock("999", "OAT-1")
    assert result["error"] == "unknown_store"


def test_assess_stock_supplier_is_best_effort(monkeypatch):
    monkeypatch.setattr(server._CLIENT, "get_supplier",
                        lambda *a, **k: (_ for _ in ()).throw(StoreLinkError("supplier down")))

    result = server.assess_stock("47", "OAT-1")
    assert "error" not in result  # degrades, does not fail the assessment
    assert result["supplier_lead_time_days"] is None
    assert result["supplier_id"] is None
    assert isinstance(result["recommended_order_quantity"], int)


def test_assess_stock_out_of_stock(monkeypatch):
    monkeypatch.setattr(server._CLIENT, "get_inventory",
                        lambda *a, **k: {"store": "47", "sku": "OAT-1", "on_hand": 0})
    result = server.assess_stock("47", "OAT-1")
    assert result["verdict"] == "out_of_stock"


# --- pure decision logic --------------------------------------------------------

@pytest.mark.parametrize("on_hand,daily,lead,expected", [
    (0, 10, 3, "out_of_stock"),
    (5, 10, 3, "running_empty"),   # 0.5 days cover
    (20, 10, 3, "tight"),          # 2 days cover, < lead 3
    (40, 10, 3, "ok"),             # 4 days cover
    (5, 0, 3, "ok"),               # no demand
    (3, 10, None, "running_empty"),
])
def test_verdict(on_hand, daily, lead, expected):
    assert server._verdict(on_hand, daily, lead) == expected


def test_recommend_rounds_up_to_case_pack_and_respects_moq():
    # horizon = 3 + 7 = 10 days; target = 100; shortfall = 100; ceil(100/12)*12 = 108
    assert server._recommend(0, 10, 3, 12, 24) == 108


def test_recommend_zero_when_covered():
    assert server._recommend(200, 10, 3, 12, 24) == 0


def test_recommend_zero_when_no_demand():
    assert server._recommend(5, 0, 3, 12, 24) == 0


# --- raise_replenishment --------------------------------------------------------

def test_raise_replenishment_writes_audit_line(wired):
    result = server.raise_replenishment("47", "OAT-1", 24)
    assert result["status"] == "accepted"

    audit_contents = (wired / "audit.log").read_text(encoding="utf-8")
    assert "Raised replenishment of 24 units of OAT-1 for store 47" in audit_contents
    assert audit_contents.count("\n") == 1  # exactly one line per write


def test_raise_replenishment_rejects_non_positive_qty(wired):
    result = server.raise_replenishment("47", "OAT-1", 0)
    assert result["error"] == "invalid_quantity"
    # no audit entry written for a rejected write
    assert not (wired / "audit.log").exists() or (wired / "audit.log").read_text() == ""


def test_raise_replenishment_unknown_store_returns_error():
    result = server.raise_replenishment("999", "OAT-1", 24)
    assert result["error"] == "unknown_store"


# --- check_replenishment --------------------------------------------------------

def test_check_replenishment_returns_data():
    result = server.check_replenishment("47")
    assert result["store"] == "47"
    assert "orders" in result
