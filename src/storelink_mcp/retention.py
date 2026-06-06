"""Retention pruning for the local events.db lens.

Deletes events older than ``STORELINK_RETENTION_DAYS`` (default 30). Operates
ONLY on the local SQLite lens — never on Cloud Logging (CLAUDE.md principle 9).
"""

from __future__ import annotations


def prune(db_path: str, retention_days: int = 30) -> int:
    """Delete events older than the retention window. Returns rows removed."""
    raise NotImplementedError
