"""Per-store API key loading via a pluggable SecretProvider.

Per-store key scope IS the security model (CLAUDE.md principle 3): there is no
fallback "service" key and no method that enumerates the stores we hold.

Backends:
  - ``file``: one file per store under ``secret_dir``, named exactly the store
    id, contents are the key. Matches a k8s Secret / GCP Secret Manager CSI
    mount — same shape in dev and prod.
  - ``env``: key read from ``STORELINK_KEY_<store>`` (dev convenience).

Keys are TTL-cached (``STORELINK_SECRET_TTL``). ``force_reload`` bypasses the
cache so the 401 rotation path in client.py picks up a freshly rotated key.

Two contract rules from CLAUDE.md hold here:
  - An unknown store fails with a message that does NOT enumerate which stores
    we hold (principle 5).
  - Key values are NEVER logged or placed in error messages (principle 6).
"""

from __future__ import annotations

import os
import threading
import time

DEFAULT_SECRET_DIR = "/etc/storelink/keys"
DEFAULT_TTL = 300


class UnknownStoreError(Exception):
    """Raised when no key is configured for the requested store.

    The message intentionally names only the requested store, never the set of
    stores we do hold.
    """


def _unknown_store_message(store: str) -> str:
    return f"No key configured for store {store!r}."


class SecretProvider:
    """Loads per-store StoreLink API keys with a TTL cache.

    Thread-safe: the cache is guarded by a lock so concurrent tool invocations
    sharing one provider stay consistent.
    """

    def __init__(self, backend: str = "file", secret_dir: str | None = None, ttl: int = DEFAULT_TTL) -> None:
        if backend not in ("file", "env"):
            raise ValueError(f"Unknown secret backend: {backend!r}")
        self._backend = backend
        self._secret_dir = secret_dir or DEFAULT_SECRET_DIR
        self._ttl = ttl
        self._cache: dict[str, tuple[str, float]] = {}  # store -> (key, expires_at)
        self._lock = threading.Lock()

    def get_key(self, store: str) -> str:
        """Return the key for ``store``, serving a warm cache entry when valid."""
        store = str(store)
        now = time.monotonic()
        with self._lock:
            entry = self._cache.get(store)
            if entry is not None and entry[1] > now:
                return entry[0]
        return self._load_and_cache(store)

    def force_reload(self, store: str) -> str:
        """Reload ``store``'s key from the backend, bypassing the cache.

        Used by the bounded 401 rotation retry after a weekly key rotation.
        """
        return self._load_and_cache(str(store))

    def _load_and_cache(self, store: str) -> str:
        key = self._load(store)
        with self._lock:
            self._cache[store] = (key, time.monotonic() + self._ttl)
        return key

    def _load(self, store: str) -> str:
        if self._backend == "file":
            return self._load_file(store)
        return self._load_env(store)

    def _load_file(self, store: str) -> str:
        path = os.path.join(self._secret_dir, store)
        try:
            with open(path, encoding="utf-8") as fh:
                key = fh.read().strip()
        except FileNotFoundError:
            raise UnknownStoreError(_unknown_store_message(store)) from None
        if not key:
            # An empty file (e.g. a rotation mid-write) is not a usable key.
            raise UnknownStoreError(_unknown_store_message(store))
        return key

    def _load_env(self, store: str) -> str:
        key = os.environ.get(f"STORELINK_KEY_{store}")
        if not key:
            raise UnknownStoreError(_unknown_store_message(store))
        return key


def secret_provider_from_env() -> SecretProvider:
    """Build a SecretProvider from STORELINK_SECRET_* environment variables."""
    backend = os.environ.get("STORELINK_SECRET_BACKEND", "file")
    secret_dir = os.environ.get("STORELINK_SECRET_DIR", DEFAULT_SECRET_DIR)
    ttl = int(os.environ.get("STORELINK_SECRET_TTL", str(DEFAULT_TTL)))
    return SecretProvider(backend=backend, secret_dir=secret_dir, ttl=ttl)
