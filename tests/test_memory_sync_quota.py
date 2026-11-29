"""Memory sync respects quota headroom and the local-only choice."""

from __future__ import annotations

from asis.integrations.rescs import (
    MemorySyncService,
    MemorySyncStore,
    RemoteConfig,
    RemoteMemoryClient,
)


class FakeCore:
    def __init__(self, used: int = 0, limit: int = 1000) -> None:
        self.used = used
        self.limit = limit
        self.puts: list[str] = []

    def request(self, method, path, *, payload=None, params=None, idempotency_key=None):
        if path == "/v1/memory/usage":
            return {
                "account_id": "acct-1",
                "quota": {"used_bytes": self.used, "limit_bytes": self.limit},
            }
        if method == "PUT":
            assert payload is not None
            self.puts.append(payload["key"])
            self.used += len(str(payload.get("data", {})))
            return {"account_id": "acct-1"}
        if method == "DELETE":
            return {"account_id": "acct-1"}
        if path == "/v1/memory/sync":
            return {"account_id": "acct-1", "records": [], "cursor": ""}
        return {"account_id": "acct-1", "record": None}


def make_service(tmp_path, core: FakeCore, **kwargs):
    config = RemoteConfig(
        base_url="https://core.example",
        account_id="acct-1",
        credential="device-credential",
    )
    client = RemoteMemoryClient(config, transport=core)
    store = MemorySyncStore(tmp_path / "sync.sqlite3")
    return MemorySyncService(client, store, **kwargs), store


def test_full_quota_keeps_the_change_queued(tmp_path):
    core = FakeCore(used=1000, limit=1000)
    service, store = make_service(tmp_path, core)
    service.queue_upsert("note", {"text": "x" * 50})

    pushed, failed = service.push()
    assert pushed == 0
    assert failed == 1
    assert core.puts == []
    assert store.pending()
    assert "quota" in store.status(configured=True).last_error.lower()


def test_available_headroom_admits_the_change(tmp_path):
    core = FakeCore(used=100, limit=1000)
    service, store = make_service(tmp_path, core)
    service.queue_upsert("note", {"text": "ok"})

    pushed, failed = service.push()
    assert (pushed, failed) == (1, 0)
    assert core.puts == ["note"]
    assert store.pending() == []


def test_unmeasurable_quota_does_not_block_or_fake_success(tmp_path):
    class NoUsage(FakeCore):
        def request(self, method, path, **kwargs):
            if path == "/v1/memory/usage":
                from asis.integrations.rescs import RemoteUnavailable

                raise RemoteUnavailable("C.O.R.E. returned HTTP 404")
            return super().request(method, path, **kwargs)

    core = NoUsage(used=0, limit=1)
    service, _ = make_service(tmp_path, core)
    service.queue_upsert("note", {"text": "still synced"})
    pushed, failed = service.push()
    assert (pushed, failed) == (1, 0)


def test_local_only_never_queues_private_notes(tmp_path):
    core = FakeCore()
    service, store = make_service(tmp_path, core, local_only=True)
    assert service.queue_upsert("private", {"text": "secret"}) == ""
    assert service.queue_delete("private") == ""
    assert store.pending() == []

    service.set_local_only(False)
    service.queue_upsert("shared", {"text": "ok"})
    assert len(store.pending()) == 1
