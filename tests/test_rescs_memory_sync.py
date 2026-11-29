from __future__ import annotations

import json

import pytest

from asis.errors import MemoryError
from asis.integrations.rescs import (
    MemorySyncService,
    MemorySyncStore,
    RemoteConfig,
    RemoteMemoryClient,
    RemoteUnavailable,
    RESCSAdapter,
    StoredRecord,
)
from asis.integrations.rescs.remote import RemoteConflict


class FakeCore:
    def __init__(self):
        self.records: dict[tuple[str, str], dict] = {}
        self.calls = []
        self.conflict = False
        self.unavailable = False

    def request(self, method, path, *, payload=None, params=None, idempotency_key=None):
        self.calls.append((method, path, payload, params, idempotency_key))
        if self.unavailable:
            raise RemoteUnavailable("offline")
        if method == "PUT":
            assert payload is not None
            key = (payload["namespace"], payload["key"])
            existing = self.records.get(key)
            if self.conflict and existing is not None:
                raise RemoteConflict(payload["key"], existing)
            version = (existing or {}).get("version", 0) + 1
            self.records[key] = {**payload, "version": version, "updated_at": 1.0}
            return {"account_id": "acct-1"}
        if method == "DELETE":
            key = (payload["namespace"], payload["key"])
            self.records[key] = {
                "key": payload["key"],
                "namespace": payload["namespace"],
                "data": {},
                "deleted": True,
                "version": 2,
                "updated_at": 2.0,
            }
            return {"account_id": "acct-1"}
        if path == "/v1/memory/sync":
            return {
                "account_id": "acct-1",
                "records": list(self.records.values()),
                "cursor": "cursor-2",
            }
        key = ((params or {}).get("namespace", "default"), (params or {}).get("key", ""))
        record = self.records.get(key)
        return {"account_id": "acct-1", "record": record}


def config(**overrides):
    values = {
        "base_url": "https://core.example",
        "account_id": "acct-1",
        "credential": "device-credential",
    }
    values.update(overrides)
    return RemoteConfig(**values)


def test_unconfigured_client_is_unavailable_and_never_claims_cloud(tmp_path):
    client = RemoteMemoryClient(RemoteConfig())
    assert client.available() is False
    with pytest.raises(RemoteUnavailable):
        client.store("k", {"v": 1})


def test_adapter_unavailable_raises_memory_error():
    adapter = RESCSAdapter(RemoteConfig())
    assert adapter.available() is False
    with pytest.raises(MemoryError):
        adapter.store(StoredRecord(key="k", data={"v": 1}))


def test_store_and_retrieve_through_core():
    core = FakeCore()
    client = RemoteMemoryClient(config(), transport=core)
    assert client.store("likes-tea", {"value": "yes"}) is True
    record = client.retrieve("likes-tea")
    assert record is not None and record.data["value"] == "yes"
    assert record.version == 1


def test_wrong_account_response_is_rejected():
    class Leaky(FakeCore):
        def request(self, *args, **kwargs):
            return {"account_id": "someone-else", "records": []}

    client = RemoteMemoryClient(config(), transport=Leaky())
    with pytest.raises(RemoteUnavailable):
        client.search("anything")


def test_secrets_are_redacted_before_leaving():
    core = FakeCore()
    client = RemoteMemoryClient(config(), transport=core)
    client.store("k", {"password": "hunter2", "note": "ok"})
    stored = list(core.records.values())[0]
    assert stored["data"]["password"] == "[redacted]"
    assert stored["data"]["note"] == "ok"


def test_offline_mutations_are_durable_and_push_idempotently(tmp_path):
    core = FakeCore()
    core.unavailable = True
    client = RemoteMemoryClient(config(), transport=core)
    store = MemorySyncStore(tmp_path / "sync.sqlite3")
    service = MemorySyncService(client, store)
    service.queue_upsert("mem-1", {"value": "offline"})
    assert store.pending_count() == 1

    closed = store
    closed.close()
    reopened = MemorySyncStore(tmp_path / "sync.sqlite3")
    assert reopened.pending_count() == 1

    core.unavailable = False
    service = MemorySyncService(client, reopened)
    pushed, failed = service.push()
    assert (pushed, failed) == (1, 0)
    assert reopened.pending_count() == 0
    put_calls = [call for call in core.calls if call[0] == "PUT"]
    assert put_calls[-1][4] == "mem-default-mem-1"


def test_delete_is_propagated_as_tombstone(tmp_path):
    core = FakeCore()
    client = RemoteMemoryClient(config(), transport=core)
    client.store("gone", {"v": 1})
    store = MemorySyncStore(tmp_path / "sync.sqlite3")
    service = MemorySyncService(client, store)
    service.queue_delete("gone")
    service.push()
    record = client.retrieve("gone")
    assert record is not None and record.deleted is True


def test_remote_tombstone_deletes_local_record(tmp_path):
    class Local:
        def __init__(self):
            self.deleted = []
            self.stored = []

        def delete(self, key, namespace="default"):
            self.deleted.append((namespace, key))

        def store(self, key, data, namespace="default"):
            self.stored.append((namespace, key, data))

    core = FakeCore()
    client = RemoteMemoryClient(config(), transport=core)
    client.delete("removed")
    local = Local()
    service = MemorySyncService(client, MemorySyncStore(tmp_path / "s.db"), local=local)
    service.pull()
    assert ("default", "removed") in local.deleted


def test_conflict_preserves_unsynchronised_local_change(tmp_path):
    core = FakeCore()
    client = RemoteMemoryClient(config(), transport=core)
    client.store("k", {"value": "remote"})
    core.conflict = True
    store = MemorySyncStore(tmp_path / "s.db")
    service = MemorySyncService(client, store)
    service.queue_upsert("k", {"value": "local"})
    service.push()
    assert store.conflict_count() == 1
    conflicts = store.conflicts()
    assert json.loads(conflicts[0]["local_data"])["value"] == "local"
    conflict_keys = [key for (_, key) in core.records if "#conflict-" in key]
    assert conflict_keys, "conflicting local value must be preserved under a new key"


def test_status_reports_pending_and_conflicts(tmp_path):
    core = FakeCore()
    client = RemoteMemoryClient(config(), transport=core)
    store = MemorySyncStore(tmp_path / "s.db")
    service = MemorySyncService(client, store)
    assert store.status(configured=True).state == "synchronized"
    service.queue_upsert("k", {"v": 1})
    assert store.status(configured=True).state == "pending"
    assert store.status(configured=False).state == "disabled"


def test_sync_marks_success_and_advances_cursor(tmp_path):
    core = FakeCore()
    client = RemoteMemoryClient(config(), transport=core)
    client.store("k", {"v": 1})
    store = MemorySyncStore(tmp_path / "s.db")
    status = MemorySyncService(client, store).sync()
    assert store.cursor() == "cursor-2"
    assert status.last_success is not None
