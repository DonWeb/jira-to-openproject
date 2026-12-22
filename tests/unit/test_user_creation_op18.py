"""User creation must leave every created user mapped, with its Jira status.

Run of 2026-12-22 against OpenProject 18.0.3: ``create_missing_users``
created all 23 Jira users (OP ids 6-28), yet ``user_mapping.json`` ended
with ``openproject_id: null`` for all 23.

``op_client.get_users()`` caches the user list for five minutes. The list
was read before the creation; ``extract_openproject_users(force=True)``
only skips the component's own copy, so the refresh after the creation got
the stale five users back from the client, and ``create_user_mapping()``
rebuilt the mapping from them — erasing the ids just written.

The same run created the 12 users that are inactive in Jira as ``active``:
the payload hard-coded ``"status": "active"``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.application.components import user_migration as um
from src.application.components.user_migration import UserMigration, _op_status_for_jira_user

pytestmark = pytest.mark.unit


class CachingOpClient:
    """Serves the user list from a cache until told to drop it, like the real client."""

    def __init__(self, existing: list[dict[str, Any]], *, supports_invalidation: bool = True) -> None:
        self.db = [dict(u) for u in existing]
        self._cache: list[dict[str, Any]] | None = None
        self.created_records: list[dict[str, Any]] = []
        if not supports_invalidation:
            self.invalidate_users_cache = None  # type: ignore[assignment]

    def get_users(self) -> list[dict[str, Any]]:
        if self._cache is None:
            self._cache = [dict(u) for u in self.db]
        return self._cache

    def invalidate_users_cache(self) -> None:
        self._cache = None

    def get_user(self, identifier: Any) -> dict[str, Any]:
        msg = f"lookup of {identifier!r} not expected to succeed"
        raise LookupError(msg)

    def bulk_create_records(self, *, model: str, records: list[dict[str, Any]], **_: Any) -> dict[str, Any]:
        assert model == "User"
        created = []
        for idx, rec in enumerate(records):
            new_id = max(u["id"] for u in self.db) + 1
            self.db.append({"id": new_id, "login": rec["login"], "mail": rec["mail"], "status": rec["status"]})
            self.created_records.append(rec)
            created.append({"index": idx, "id": new_id})
        return {"status": "success", "created": created, "errors": []}


JIRA_USERS = [
    {
        "key": "JIRAUSER1",
        "name": "ana.activa",
        "emailAddress": "ana@example.com",
        "displayName": "Ana Activa",
        "active": True,
    },
    {
        "key": "JIRAUSER2",
        "name": "ivan.inactivo",
        "emailAddress": "ivan@example.com",
        "displayName": "Ivan Inactivo",
        "active": False,
    },
]
OP_USERS = [{"id": 4, "login": "admin", "mail": "admin@example.com"}]


@pytest.fixture(autouse=True)
def _mappings(monkeypatch: pytest.MonkeyPatch) -> None:
    import src.config as cfg

    store: dict[str, Any] = {}
    monkeypatch.setattr(
        cfg,
        "mappings",
        SimpleNamespace(get_mapping=lambda name: store.get(name, {}), set_mapping=store.__setitem__),
        raising=False,
    )


@pytest.fixture(autouse=True)
def _silent_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(um, "ProgressTracker", MagicMock())


def _migration(op_client: CachingOpClient) -> UserMigration:
    m = UserMigration.__new__(UserMigration)
    m.logger = MagicMock()
    m.op_client = op_client
    m.jira_users = [dict(u) for u in JIRA_USERS]
    m.op_users = []
    m.user_mapping = {}
    m._save_to_json = lambda *a, **k: None
    m._build_user_origin_metadata = lambda ju: {"user_key": ju.get("key")}
    m._get_jira_user_index = lambda: {u["key"]: u for u in JIRA_USERS}
    m._get_user_origin_cf_ids = dict
    m.backfill_user_origin_metadata = lambda: {"updated": 0, "errors": 0}
    return m


def test_created_users_survive_the_mapping_rebuild() -> None:
    client = CachingOpClient(OP_USERS)
    migration = _migration(client)
    # The run reads OP users first (the cache is primed with the pre-creation list).
    migration.extract_openproject_users()
    migration.create_user_mapping()

    result = migration.create_missing_users(batch_size=10)

    assert result["created"] == 2
    ids = {k: v["openproject_id"] for k, v in migration.user_mapping.items()}
    assert ids == {"JIRAUSER1": 5, "JIRAUSER2": 6}, f"created users must stay mapped, got {ids}"
    assert {v["matched_by"] for v in migration.user_mapping.values()} == {"username"}
    migration.logger.error.assert_not_called()


def test_inactive_jira_user_is_created_locked() -> None:
    client = CachingOpClient(OP_USERS)
    migration = _migration(client)
    migration.create_user_mapping()

    migration.create_missing_users(batch_size=10)

    statuses = {r["login"]: r["status"] for r in client.created_records}
    assert statuses == {"ana.activa": "active", "ivan.inactivo": "locked"}


def test_unmapped_created_user_is_reported() -> None:
    """A client that cannot drop its cache reproduces the bug; it must not go unnoticed."""
    client = CachingOpClient(OP_USERS, supports_invalidation=False)
    migration = _migration(client)
    migration.extract_openproject_users()
    migration.create_user_mapping()

    migration.create_missing_users(batch_size=10)

    migration.logger.error.assert_called_once()
    assert "missing from the user mapping" in migration.logger.error.call_args.args[0]


@pytest.mark.parametrize(
    ("jira_user", "expected"),
    [
        ({"active": True}, "active"),
        ({"active": False}, "locked"),
        ({}, "active"),  # no flag: do not lock on a guess
        (None, "active"),
    ],
)
def test_status_follows_jira_active_flag(jira_user: dict[str, Any] | None, expected: str) -> None:
    assert _op_status_for_jira_user(jira_user) == expected
