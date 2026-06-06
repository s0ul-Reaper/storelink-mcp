"""Unit tests for client.py: stub determinism, pre-flight unknown-store guard, bounded 401 retry."""

from __future__ import annotations

import httpx
import pytest

from storelink_mcp.client import StoreLinkClient, StoreLinkError
from storelink_mcp.secrets import UnknownStoreError


class FakeSecrets:
    """Minimal SecretProvider stand-in with reload bookkeeping."""

    def __init__(self, keys: dict[str, str]):
        self.keys = dict(keys)
        self.reloads: list[str] = []

    def get_key(self, store: str) -> str:
        store = str(store)
        if store not in self.keys:
            raise UnknownStoreError(f"No key configured for store {store!r}.")
        return self.keys[store]

    def force_reload(self, store: str) -> str:
        store = str(store)
        self.reloads.append(store)
        self.keys[store] = f"rotated-{store}"
        return self.keys[store]


def _stub_client():
    return StoreLinkClient(backend="stub", secrets=FakeSecrets({"47": "k47", "102": "k102"}))


def _http_client():
    return StoreLinkClient(backend="http", base_url="http://storelink.internal",
                           secrets=FakeSecrets({"47": "k47"}))


# --- stub determinism -----------------------------------------------------------

def test_stub_is_deterministic():
    a = _stub_client()
    b = _stub_client()
    assert a.get_inventory("47", "SKU-1") == b.get_inventory("47", "SKU-1")
    assert a.get_pos("47", "SKU-1") == b.get_pos("47", "SKU-1")


def test_stub_inventory_tends_low_pos_tends_high():
    client = _stub_client()
    for sku in (f"SKU-{i}" for i in range(50)):
        inv = client.get_inventory("47", sku)["on_hand"]
        pos = client.get_pos("47", sku)["units_sold"]
        assert 0 <= inv <= 11
        assert 8 <= pos <= 25


def test_stub_post_replenishment_carries_idempotency_key():
    client = _stub_client()
    key = StoreLinkClient.build_idempotency_key("47", "SKU-1", 24)
    result = client.post_replenishment("47", "SKU-1", 24, idempotency_key=key)
    assert result["idempotency_key"] == key
    assert result["status"] == "accepted"


# --- pre-flight unknown-store guard ---------------------------------------------

def test_unknown_store_fails_without_touching_execute(monkeypatch):
    client = _http_client()
    calls = {"n": 0}

    def spy(*args, **kwargs):
        calls["n"] += 1
        return httpx.Response(200, json={})

    monkeypatch.setattr(client, "_execute", spy)

    with pytest.raises(UnknownStoreError) as excinfo:
        client.get_inventory("999", "SKU-1")

    assert calls["n"] == 0  # never reached the wire
    assert "47" not in str(excinfo.value)  # does not enumerate held stores


# --- bounded 401 rotation -------------------------------------------------------

def test_401_recovered_after_single_rotation(monkeypatch):
    client = _http_client()
    secrets = client._secrets
    calls = {"n": 0}

    def execute(method, path, headers, params=None, json=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(401, json={"error": "unauthorized"})
        return httpx.Response(200, json={"store": "47", "sku": "SKU-1", "on_hand": 3})

    monkeypatch.setattr(client, "_execute", execute)

    result = client.get_inventory("47", "SKU-1")
    assert result["on_hand"] == 3
    assert calls["n"] == 2  # original + exactly one retry
    assert secrets.reloads == ["47"]  # rotation happened once


def test_second_401_raises_storelink_error_after_exactly_two_executes(monkeypatch):
    client = _http_client()
    secrets = client._secrets
    calls = {"n": 0}

    def execute(method, path, headers, params=None, json=None):
        calls["n"] += 1
        return httpx.Response(401, json={"error": "unauthorized"})

    monkeypatch.setattr(client, "_execute", execute)

    with pytest.raises(StoreLinkError):
        client.get_inventory("47", "SKU-1")

    assert calls["n"] == 2  # the bound: original + one retry, never a loop
    assert secrets.reloads == ["47"]  # rotated exactly once before giving up


def test_http_error_status_raises_storelink_error(monkeypatch):
    client = _http_client()

    monkeypatch.setattr(client, "_execute",
                        lambda *a, **k: httpx.Response(500, json={"error": "boom"}))

    with pytest.raises(StoreLinkError):
        client.get_inventory("47", "SKU-1")


# --- construction guards --------------------------------------------------------

def test_http_backend_requires_base_url():
    with pytest.raises(ValueError):
        StoreLinkClient(backend="http", secrets=FakeSecrets({}))


def test_invalid_backend_rejected():
    with pytest.raises(ValueError):
        StoreLinkClient(backend="grpc", secrets=FakeSecrets({}))
