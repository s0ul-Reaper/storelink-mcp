"""Unit tests for secrets.py: file/env backends, TTL cache, force_reload, no key leakage."""

from __future__ import annotations

import pytest

from storelink_mcp.secrets import (
    SecretProvider,
    UnknownStoreError,
    secret_provider_from_env,
)


def _write_key(secret_dir, store: str, key: str) -> None:
    (secret_dir / store).write_text(key, encoding="utf-8")


def test_file_backend_reads_keys(tmp_path):
    _write_key(tmp_path, "47", "key-for-47")
    _write_key(tmp_path, "102", "key-for-102")
    provider = SecretProvider(backend="file", secret_dir=str(tmp_path))

    assert provider.get_key("47") == "key-for-47"
    assert provider.get_key("102") == "key-for-102"


def test_file_backend_strips_whitespace(tmp_path):
    _write_key(tmp_path, "47", "  key-for-47\n")
    provider = SecretProvider(backend="file", secret_dir=str(tmp_path))

    assert provider.get_key("47") == "key-for-47"


def test_unknown_store_raises_without_listing_other_stores(tmp_path):
    _write_key(tmp_path, "47", "key-for-47")
    _write_key(tmp_path, "102", "key-for-102")
    provider = SecretProvider(backend="file", secret_dir=str(tmp_path))

    with pytest.raises(UnknownStoreError) as excinfo:
        provider.get_key("999")

    message = str(excinfo.value)
    assert "999" in message  # informative about what was asked for
    assert "47" not in message  # but never enumerates what we hold
    assert "102" not in message


def test_empty_key_file_is_treated_as_unknown(tmp_path):
    _write_key(tmp_path, "47", "   \n")
    provider = SecretProvider(backend="file", secret_dir=str(tmp_path))

    with pytest.raises(UnknownStoreError):
        provider.get_key("47")


def test_get_key_serves_from_cache(tmp_path):
    _write_key(tmp_path, "47", "original")
    provider = SecretProvider(backend="file", secret_dir=str(tmp_path), ttl=300)

    assert provider.get_key("47") == "original"
    _write_key(tmp_path, "47", "rotated")  # rotate on disk

    # Within TTL, the cached value is still served.
    assert provider.get_key("47") == "original"


def test_force_reload_bypasses_cache(tmp_path):
    _write_key(tmp_path, "47", "original")
    provider = SecretProvider(backend="file", secret_dir=str(tmp_path), ttl=300)

    assert provider.get_key("47") == "original"  # prime cache
    _write_key(tmp_path, "47", "rotated")

    assert provider.force_reload("47") == "rotated"
    # The reloaded value is now the cached value too.
    assert provider.get_key("47") == "rotated"


def test_expired_cache_reloads(tmp_path):
    _write_key(tmp_path, "47", "original")
    provider = SecretProvider(backend="file", secret_dir=str(tmp_path), ttl=0)

    assert provider.get_key("47") == "original"
    _write_key(tmp_path, "47", "rotated")
    # ttl=0 means entries are immediately stale, so the next read reloads.
    assert provider.get_key("47") == "rotated"


def test_env_backend_reads_key(monkeypatch):
    monkeypatch.setenv("STORELINK_KEY_47", "env-key-47")
    provider = SecretProvider(backend="env")

    assert provider.get_key("47") == "env-key-47"


def test_env_backend_unknown_store_raises(monkeypatch):
    monkeypatch.delenv("STORELINK_KEY_999", raising=False)
    provider = SecretProvider(backend="env")

    with pytest.raises(UnknownStoreError):
        provider.get_key("999")


def test_invalid_backend_rejected():
    with pytest.raises(ValueError):
        SecretProvider(backend="vault")


def test_provider_from_env(tmp_path, monkeypatch):
    _write_key(tmp_path, "47", "key-for-47")
    monkeypatch.setenv("STORELINK_SECRET_BACKEND", "file")
    monkeypatch.setenv("STORELINK_SECRET_DIR", str(tmp_path))
    monkeypatch.setenv("STORELINK_SECRET_TTL", "120")

    provider = secret_provider_from_env()
    assert provider.get_key("47") == "key-for-47"
