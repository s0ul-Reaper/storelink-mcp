"""StoreLinkClient: wraps the StoreLink API with a pluggable stub/http backend.

Auth, retry, and request-building are real even when the wire is stubbed for
demos (CLAUDE.md). Three contract rules live here:

  - The per-store key is resolved BEFORE any network call. An unknown store
    therefore fails without ever touching ``_execute`` (the wire), and its
    error does NOT enumerate which stores we hold (principles 3, 5).
  - On a 401 from the http backend, force-reload the key and retry EXACTLY
    ONCE. A second 401 raises a non-retryable ``StoreLinkError``. The bound is
    in code, not config — never loop (principle 4).
  - The stub backend returns data deterministically hashed from the inputs so
    demos and tests are repeatable. Inventory tends low (0-11 units) and POS
    tends higher (8-25) so the buyer's replenishment task naturally finds gaps.

Inventory and POS are never cached; SKU/supplier master data may be (principle 12)
— caching is a concern for callers, not this client.
"""

from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone

import httpx

from .secrets import SecretProvider, UnknownStoreError

__all__ = ["StoreLinkClient", "StoreLinkError", "UnknownStoreError", "client_from_env"]


class StoreLinkError(Exception):
    """Non-retryable failure talking to StoreLink (incl. a second 401)."""


# --- deterministic stub helpers -------------------------------------------------

_CASE_PACKS = (6, 8, 12, 24)
_MOQS = (12, 24, 48)


def _seed(*parts: object) -> int:
    digest = hashlib.sha256(":".join(str(p) for p in parts).encode()).hexdigest()
    return int(digest[:8], 16)


def _ranged(seed: int, lo: int, hi: int) -> int:
    """Map ``seed`` into the inclusive range [lo, hi] deterministically."""
    return lo + (seed % (hi - lo + 1))


class StoreLinkClient:
    def __init__(self, backend: str, secrets: SecretProvider, base_url: str | None = None,
                 stores: list[str] | None = None, timeout: float = 10.0) -> None:
        if backend not in ("stub", "http"):
            raise ValueError(f"Unknown StoreLink backend: {backend!r}")
        if backend == "http" and not base_url:
            raise ValueError("http backend requires base_url")
        self._backend = backend
        self._secrets = secrets
        self._base_url = base_url
        self._stores = {str(s) for s in stores} if stores else None
        self._timeout = timeout
        self._http: httpx.Client | None = None

    # --- public, task-supporting surface ----------------------------------------

    def get_inventory(self, store: str, sku: str) -> dict:
        return self._request("GET", "/inventory", store, params={"store": store, "sku": sku})

    def get_pos(self, store: str, sku: str, since: str = "P7D") -> dict:
        return self._request("GET", "/pos", store, params={"store": store, "sku": sku, "since": since})

    def get_sku(self, store: str, sku: str) -> dict:
        return self._request("GET", "/skus", store, params={"sku": sku})

    def get_supplier(self, store: str, sku: str) -> dict:
        return self._request("GET", "/suppliers", store, params={"sku": sku})

    def post_replenishment(self, store: str, sku: str, qty: int,
                           idempotency_key: str | None = None) -> dict:
        if idempotency_key is None:
            idempotency_key = self.build_idempotency_key(store, sku, qty)
        return self._request(
            "POST", "/replenishment", store,
            json={"store": str(store), "sku": sku, "qty": qty},
            idempotency_key=idempotency_key,
        )

    def get_replenishment(self, store: str, sku: str | None = None) -> dict:
        params = {"store": store}
        if sku is not None:
            params["sku"] = sku
        return self._request("GET", "/replenishment", store, params=params)

    @staticmethod
    def build_idempotency_key(store: str, sku: str, qty: int,
                              when: datetime | None = None) -> str:
        """Idempotency key for a write: store:sku:qty:hour (CLAUDE.md principle 11)."""
        when = when or datetime.now(timezone.utc)
        return f"{store}:{sku}:{qty}:{when.strftime('%Y-%m-%dT%H')}"

    def close(self) -> None:
        if self._http is not None:
            self._http.close()
            self._http = None

    # --- request pipeline -------------------------------------------------------

    def _request(self, method: str, path: str, store: str, *, params: dict | None = None,
                 json: dict | None = None, idempotency_key: str | None = None) -> dict:
        store = str(store)
        # Pre-flight: resolve the per-store key BEFORE any network call. Both the
        # optional whitelist and the secret lookup raise UnknownStoreError, so an
        # unknown store never reaches _execute and the error never lists stores.
        if self._stores is not None and store not in self._stores:
            raise UnknownStoreError(f"No key configured for store {store!r}.")
        key = self._secrets.get_key(store)

        if self._backend == "stub":
            return self._stub_request(method, path, store, params=params, json=json,
                                      idempotency_key=idempotency_key)

        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        return self._http_request(method, path, store, headers, params=params, json=json)

    def _http_request(self, method: str, path: str, store: str, headers: dict, *,
                      params: dict | None = None, json: dict | None = None) -> dict:
        response = self._execute(method, path, headers, params=params, json=json)
        if response.status_code == 401:
            # Bounded rotation: reload the key once and retry EXACTLY once.
            new_key = self._secrets.force_reload(store)
            headers = {**headers, "Authorization": f"Bearer {new_key}"}
            response = self._execute(method, path, headers, params=params, json=json)
            if response.status_code == 401:
                raise StoreLinkError(
                    f"Authentication rejected for store {store!r} after key rotation."
                )
        if response.status_code >= 400:
            raise StoreLinkError(
                f"StoreLink returned {response.status_code} for {method} {path}."
            )
        return response.json()

    def _execute(self, method: str, path: str, headers: dict, *,
                 params: dict | None = None, json: dict | None = None) -> httpx.Response:
        """The single point that touches the wire. Mocked in tests."""
        if self._http is None:
            self._http = httpx.Client(base_url=self._base_url, timeout=self._timeout)
        return self._http.request(method, path, headers=headers, params=params, json=json)

    # --- deterministic stub backend ---------------------------------------------

    def _stub_request(self, method: str, path: str, store: str, *, params: dict | None = None,
                      json: dict | None = None, idempotency_key: str | None = None) -> dict:
        params = params or {}
        if path == "/inventory":
            sku = params["sku"]
            return {"store": store, "sku": sku,
                    "on_hand": _ranged(_seed("inv", store, sku), 0, 11)}
        if path == "/pos":
            sku = params["sku"]
            return {"store": store, "sku": sku, "since": params.get("since"),
                    "units_sold": _ranged(_seed("pos", store, sku), 8, 25)}
        if path == "/skus":
            sku = params["sku"]
            s = _seed("sku", sku)
            return {"sku": sku, "name": f"SKU {sku}",
                    "case_pack": _CASE_PACKS[s % len(_CASE_PACKS)]}
        if path == "/suppliers":
            sku = params["sku"]
            s = _seed("sup", sku)
            return {"sku": sku, "supplier_id": f"SUP-{1000 + s % 9000}",
                    "lead_time_days": _ranged(_seed("lt", sku), 1, 7),
                    "min_order_qty": _MOQS[s % len(_MOQS)]}
        if path == "/replenishment" and method == "POST":
            body = json or {}
            return {"store": store, "sku": body.get("sku"), "qty": body.get("qty"),
                    "status": "accepted", "idempotency_key": idempotency_key,
                    "order_id": f"RPL-{_seed('rpl', idempotency_key) % 1_000_000:06d}"}
        if path == "/replenishment" and method == "GET":
            return {"store": store, "orders": []}
        raise StoreLinkError(f"Stub backend has no route for {method} {path}.")


def client_from_env(secrets: SecretProvider) -> StoreLinkClient:
    """Build a StoreLinkClient from STORELINK_* environment variables."""
    backend = os.environ.get("STORELINK_BACKEND", "stub")
    base_url = os.environ.get("STORELINK_BASE_URL")
    stores = [s.strip() for s in os.environ.get("STORELINK_STORES", "47,102,3").split(",") if s.strip()]
    return StoreLinkClient(backend=backend, secrets=secrets, base_url=base_url, stores=stores)
