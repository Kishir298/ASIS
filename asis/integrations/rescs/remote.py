"""Authenticated, account-scoped cloud memory through C.O.R.E.

A.S.I.S. keeps structured long-term memories locally.  When the user opts in
and C.O.R.E. is reachable, this module synchronises them with the account's
RESCS ``ai_memory`` area through authenticated CORE endpoints.

Design rules
============
* **Optional.** With no configuration the client reports unavailable and the
  local store remains authoritative.
* **Account scoped.** Every request carries the account id; responses for a
  different account are rejected.  One user's memories are never exposed to
  another.
* **Distinct concepts.** Conversation transcripts, short-term model context,
  structured long-term memories and coding experience are different things.
  This module only syncs structured memory records.
* **Durable offline queue.** Mutations are written to SQLite before any
  network attempt and retried idempotently with stable ids.
* **Tombstones.** Deletes propagate as tombstones so a deleted memory cannot
  reappear from another device.
* **Conflicts preserve work.** A conflicting remote version never overwrites
  an unsynchronised local change; the local value is kept as a conflict copy.
* **Secrets stay out.** Credential-like keys are stripped from records before
  they are stored or queued, and the server credential is never handed to a
  model process (it lives in this integration object only).
"""

from __future__ import annotations

import json
import os
import sqlite3
import ssl
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

SCHEMA_VERSION = 1
MEMORY_PATH = "/v1/memory/records"
SYNC_PATH = "/v1/memory/sync"

_SENSITIVE = ("secret", "password", "token", "credential", "authorization", "api_key")
_MAX_ATTEMPTS = 3


class RemoteConfigError(ValueError):
    """The remote integration is configured incorrectly."""


class RemoteUnavailable(Exception):
    """C.O.R.E. or RESCS could not be reached."""


class RemoteConflict(Exception):
    """The server rejected a write because the record changed."""

    def __init__(self, key: str, remote: dict[str, Any] | None) -> None:
        self.key = key
        self.remote = remote or {}
        super().__init__(f"conflict on {key!r}")


def _redact(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return "[truncated]"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(part in lowered for part in _SENSITIVE):
                result[str(key)] = "[redacted]"
            else:
                result[str(key)] = _redact(item, depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_redact(item, depth + 1) for item in value[:64]]
    if isinstance(value, str):
        return value[:8000]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:512]


@dataclass(frozen=True)
class RemoteConfig:
    base_url: str = ""
    account_id: str = ""
    credential: str = field(default="", repr=False)
    timeout: float = 10.0
    tls_verify: bool = True
    ca_file: str | None = None
    local_only: bool = False

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.account_id and self.credential)

    def __post_init__(self) -> None:
        if self.base_url and not self.base_url.startswith(("https://", "http://")):
            raise RemoteConfigError("base_url must be an http(s) URL")
        if self.timeout <= 0:
            raise RemoteConfigError("timeout must be > 0")

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> RemoteConfig:
        environ = os.environ if env is None else env
        return cls(
            base_url=environ.get("RISARMS_CORE_URL", "").strip(),
            account_id=environ.get("RISARMS_ACCOUNT_ID", "").strip(),
            credential=environ.get("RISARMS_MEMORY_CREDENTIAL", "").strip(),
            timeout=float(environ.get("RISARMS_MEMORY_TIMEOUT", "10") or 10),
            tls_verify=environ.get("RISARMS_MEMORY_TLS_VERIFY", "1").lower()
            not in ("0", "false", "no"),
            local_only=environ.get("RISARMS_MEMORY_LOCAL_ONLY", "").lower()
            in ("1", "true", "yes"),
        )


class _HttpTransport:
    def __init__(self, config: RemoteConfig, opener: Any = None) -> None:
        self.config = config
        self._opener = opener
        self._context = None
        if config.tls_verify:
            self._context = ssl.create_default_context(cafile=config.ca_file or None)

    def request(
        self,
        method: str,
        path: str,
        *,
        payload: dict | None = None,
        params: dict | None = None,
        idempotency_key: str | None = None,
        headers: dict | None = None,
    ) -> dict[str, Any]:
        url = f"{self.config.base_url.rstrip('/')}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        request_headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.config.credential}",
            "X-RISARMS-Account": self.config.account_id,
        }
        request_headers.update(headers or {})
        body = None
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
            request_headers["Content-Type"] = "application/json"
        if idempotency_key:
            request_headers["Idempotency-Key"] = idempotency_key
        request = Request(url, data=body, headers=request_headers, method=method)
        try:
            if self._opener is not None:
                response = self._opener(request, timeout=self.config.timeout)
            else:
                response = urlopen(
                    request, timeout=self.config.timeout, context=self._context
                )
            with response:
                raw = response.read()
        except HTTPError as exc:
            if exc.code == 409:
                try:
                    detail = json.loads(exc.read(8192).decode("utf-8"))
                except Exception:
                    detail = {}
                raise RemoteConflict(str(detail.get("key", "")), detail.get("record")) from exc
            if exc.code in (401, 403):
                raise RemoteUnavailable("C.O.R.E. rejected the account credential") from exc
            raise RemoteUnavailable(f"C.O.R.E. returned HTTP {exc.code}") from exc
        except (URLError, OSError, ssl.SSLError) as exc:
            raise RemoteUnavailable(str(exc)) from exc
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RemoteUnavailable("C.O.R.E. returned malformed JSON") from exc
        if not isinstance(parsed, dict):
            raise RemoteUnavailable("C.O.R.E. returned a non-object response")
        account = parsed.get("account_id")
        if account is not None and account != self.config.account_id:
            raise RemoteUnavailable("C.O.R.E. returned another account's data")
        return parsed


@dataclass(frozen=True)
class RemoteRecord:
    key: str
    namespace: str = "default"
    data: dict[str, Any] = field(default_factory=dict)
    version: int = 1
    deleted: bool = False
    updated_at: float = 0.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RemoteRecord:
        return cls(
            key=str(data["key"]),
            namespace=str(data.get("namespace", "default")),
            data=dict(data.get("data") or {}),
            version=int(data.get("version", 1)),
            deleted=bool(data.get("deleted", False)),
            updated_at=float(data.get("updated_at", 0.0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "namespace": self.namespace,
            "data": dict(self.data),
            "version": self.version,
            "deleted": self.deleted,
            "updated_at": self.updated_at,
        }


class RemoteMemoryClient:
    """Account-scoped cloud memory client (CORE-mediated, RESCS-backed)."""

    name = "rescs"

    def __init__(
        self, config: RemoteConfig | None = None, *, transport: Any = None
    ) -> None:
        self.config = config or RemoteConfig()
        self._transport = transport or (
            _HttpTransport(self.config) if self.config.configured else None
        )
        self._available = False

    def available(self) -> bool:
        return self._transport is not None and self._available

    def probe(self) -> bool:
        """Attempt a cheap read to establish availability."""
        if self._transport is None:
            self._available = False
            return False
        try:
            self._transport.request("GET", MEMORY_PATH, params={"limit": "1"})
            self._available = True
        except RemoteUnavailable:
            self._available = False
        return self._available

    def _require(self) -> Any:
        if self._transport is None:
            raise RemoteUnavailable(
                "cloud memory is not configured; local memory remains active"
            )
        return self._transport

    def _guard(self, result: dict[str, Any]) -> dict[str, Any]:
        """Reject responses that belong to another account."""
        account = result.get("account_id")
        if account is not None and account != self.config.account_id:
            raise RemoteUnavailable("C.O.R.E. returned another account's data")
        return result

    @staticmethod
    def _envelope(key: str, namespace: str, data: dict, *, deleted: bool, version: int) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "key": key,
            "namespace": namespace,
            "data": _redact(data),
            "deleted": deleted,
            "version": version,
        }

    def store(self, key: str, data: dict, *, namespace: str = "default") -> bool:
        transport = self._require()
        payload = self._envelope(key, namespace, data, deleted=False, version=0)
        try:
            self._guard(
                transport.request(
                    "PUT",
                    MEMORY_PATH,
                    payload=payload,
                    idempotency_key=f"mem-{namespace}-{key}",
                )
            )
        except (RemoteUnavailable, RemoteConflict):
            self._available = False
            raise
        self._available = True
        return True

    def retrieve(self, key: str, *, namespace: str = "default") -> RemoteRecord | None:
        transport = self._require()
        try:
            result = self._guard(
                transport.request(
                    "GET", MEMORY_PATH, params={"key": key, "namespace": namespace}
                )
            )
        except RemoteUnavailable:
            self._available = False
            raise
        self._available = True
        record = result.get("record")
        if not isinstance(record, dict):
            return None
        return RemoteRecord.from_dict(record)

    def search(self, query: str, *, namespace: str = "default") -> list[RemoteRecord]:
        transport = self._require()
        try:
            result = self._guard(
                transport.request(
                    "GET",
                    MEMORY_PATH,
                    params={"q": query, "namespace": namespace},
                )
            )
        except RemoteUnavailable:
            self._available = False
            raise
        self._available = True
        records = result.get("records", [])
        if not isinstance(records, list):
            return []
        return [RemoteRecord.from_dict(item) for item in records if isinstance(item, dict)]

    def delete(self, key: str, *, namespace: str = "default") -> bool:
        """Push a tombstone (idempotent)."""
        transport = self._require()
        payload = self._envelope(key, namespace, {}, deleted=True, version=0)
        try:
            self._guard(
                transport.request(
                    "DELETE",
                    MEMORY_PATH,
                    payload=payload,
                    idempotency_key=f"del-{namespace}-{key}",
                )
            )
        except RemoteUnavailable:
            self._available = False
            raise
        self._available = True
        return True

    def usage(self) -> dict | None:
        """Return the account's ai_memory quota snapshot, if the host exposes it.

        A missing endpoint (older CORE) is not an error: the server still
        enforces quotas and the client simply cannot pre-check.
        """
        transport = self._require()
        try:
            result = self._guard(transport.request("GET", "/v1/memory/usage"))
        except RemoteUnavailable as exc:
            if "404" in str(exc):
                return None
            self._available = False
            raise
        self._available = True
        quota = result.get("quota")
        if not isinstance(quota, dict):
            return None
        used = quota.get("used_bytes")
        limit = quota.get("limit_bytes")
        if not isinstance(used, int) or not isinstance(limit, int):
            return None
        return {"used_bytes": used, "limit_bytes": limit}

    def pull(self, cursor: str = "") -> tuple[list[RemoteRecord], str]:
        """Fetch records changed since ``cursor`` (tombstones included)."""
        transport = self._require()
        params = {"cursor": cursor} if cursor else {}
        try:
            result = self._guard(transport.request("GET", SYNC_PATH, params=params))
        except RemoteUnavailable:
            self._available = False
            raise
        self._available = True
        records = result.get("records", [])
        if not isinstance(records, list):
            raise RemoteUnavailable("sync response has no record list")
        return (
            [RemoteRecord.from_dict(item) for item in records if isinstance(item, dict)],
            str(result.get("cursor", cursor)),
        )


@dataclass(frozen=True)
class SyncStatus:
    state: str
    pending: int
    conflicts: int
    last_success: float | None
    last_error: str = ""


class MemorySyncStore:
    """Durable local queue for memory mutations + tombstones."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS pending(
              op_id TEXT PRIMARY KEY,
              key TEXT NOT NULL,
              namespace TEXT NOT NULL,
              data TEXT NOT NULL,
              deleted INTEGER NOT NULL DEFAULT 0,
              base_version INTEGER NOT NULL DEFAULT 0,
              created REAL NOT NULL,
              attempts INTEGER NOT NULL DEFAULT 0,
              UNIQUE(namespace, key)
            );
            CREATE TABLE IF NOT EXISTS conflicts(
              id TEXT PRIMARY KEY,
              key TEXT NOT NULL,
              namespace TEXT NOT NULL,
              local_data TEXT NOT NULL,
              remote_data TEXT NOT NULL,
              created REAL NOT NULL,
              resolved INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """
        )
        self.db.commit()

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def enqueue(
        self,
        key: str,
        data: dict[str, Any] | None,
        *,
        namespace: str = "default",
        deleted: bool = False,
        base_version: int = 0,
    ) -> str:
        op_id = uuid.uuid4().hex
        with self._lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO pending(op_id,key,namespace,data,deleted,base_version,created,attempts) "
                "VALUES(?,?,?,?,?,?,?,0)",
                (
                    op_id,
                    key,
                    namespace,
                    json.dumps(_redact(data or {}), sort_keys=True),
                    1 if deleted else 0,
                    base_version,
                    time.time(),
                ),
            )
        return op_id

    def pending(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM pending ORDER BY created ASC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def pending_count(self) -> int:
        with self._lock:
            return self.db.execute("SELECT COUNT(*) FROM pending").fetchone()[0]

    def remove(self, namespace: str, key: str) -> None:
        with self._lock, self.db:
            self.db.execute(
                "DELETE FROM pending WHERE namespace=? AND key=?", (namespace, key)
            )

    def bump_attempt(self, op_id: str) -> None:
        with self._lock, self.db:
            self.db.execute(
                "UPDATE pending SET attempts=attempts+1 WHERE op_id=?", (op_id,)
            )

    def record_conflict(
        self,
        key: str,
        namespace: str,
        local: dict[str, Any],
        remote: dict[str, Any],
    ) -> str:
        conflict_id = uuid.uuid4().hex
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO conflicts(id,key,namespace,local_data,remote_data,created,resolved) "
                "VALUES(?,?,?,?,?,?,0)",
                (
                    conflict_id,
                    key,
                    namespace,
                    json.dumps(_redact(local), sort_keys=True),
                    json.dumps(_redact(remote), sort_keys=True),
                    time.time(),
                ),
            )
        return conflict_id

    def conflicts(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM conflicts WHERE resolved=0 ORDER BY created"
            ).fetchall()
        return [dict(row) for row in rows]

    def conflict_count(self) -> int:
        return len(self.conflicts())

    def cursor(self) -> str:
        with self._lock:
            row = self.db.execute(
                "SELECT value FROM meta WHERE key='cursor'"
            ).fetchone()
            return str(row[0]) if row else ""

    def set_cursor(self, cursor: str) -> None:
        with self._lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES('cursor',?)", (str(cursor),)
            )

    def mark_success(self) -> None:
        with self._lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES('last_success',?)",
                (str(time.time()),),
            )
            self.db.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES('last_error','')"
            )

    def mark_error(self, message: str) -> None:
        with self._lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES('last_error',?)",
                (str(message)[:500],),
            )

    def status(self, *, configured: bool) -> SyncStatus:
        with self._lock:
            last = self.db.execute(
                "SELECT value FROM meta WHERE key='last_success'"
            ).fetchone()
            error = self.db.execute(
                "SELECT value FROM meta WHERE key='last_error'"
            ).fetchone()
            pending = self.pending_count()
            conflicts = self.conflict_count()
        if not configured:
            state = "disabled"
        elif pending or conflicts:
            state = "pending" if not conflicts else "attention"
        else:
            state = "synchronized"
        return SyncStatus(
            state=state,
            pending=pending,
            conflicts=conflicts,
            last_success=float(last[0]) if last else None,
            last_error=str(error[0]) if error else "",
        )


class MemorySyncService:
    """Push local memory changes and pull remote ones, preserving conflicts."""

    def __init__(
        self,
        client: RemoteMemoryClient,
        store: MemorySyncStore,
        *,
        local: Any = None,
        local_only: bool = False,
    ) -> None:
        self.client = client
        self.store = store
        self.local = local
        # Local-only is a user choice: nothing is queued for upload, so a
        # later switch to sync does not silently publish old private notes.
        self.local_only = bool(local_only or client.config.local_only)

    def set_local_only(self, enabled: bool) -> None:
        self.local_only = bool(enabled)

    def queue_upsert(self, key: str, data: dict[str, Any], *, namespace: str = "default") -> str:
        if self.local_only:
            return ""
        return self.store.enqueue(key, data, namespace=namespace)

    def queue_delete(self, key: str, *, namespace: str = "default") -> str:
        if self.local_only:
            return ""
        return self.store.enqueue(key, {}, namespace=namespace, deleted=True)

    def push(self, *, limit: int = 100) -> tuple[int, int]:
        """Push queued mutations. Returns (pushed, failed)."""
        pushed = failed = 0
        remaining = self._remaining_ai_memory_bytes()
        for item in self.store.pending(limit=limit):
            estimate = 0
            if not item["deleted"]:
                payload = json.loads(item["data"])
                estimate = len(json.dumps(payload, separators=(",", ":")).encode()) + len(
                    item["key"]
                )
                if remaining is not None and estimate > remaining:
                    self.store.mark_error(
                        "AI memory quota is full; keep the change local or free space"
                    )
                    failed += 1
                    break
            try:
                if item["deleted"]:
                    self.client.delete(item["key"], namespace=item["namespace"])
                else:
                    data = json.loads(item["data"])
                    self.client.store(item["key"], data, namespace=item["namespace"])
            except RemoteConflict as exc:
                local = json.loads(item["data"])
                self.store.record_conflict(
                    item["key"], item["namespace"], local, exc.remote or {}
                )
                # Preserve the unsynchronised local value under a new key
                # rather than overwriting it with the remote version.
                conflict_key = f"{item['key']}#conflict-{uuid.uuid4().hex[:8]}"
                if not item["deleted"]:
                    try:
                        self.client.store(
                            conflict_key, local, namespace=item["namespace"]
                        )
                    except (RemoteUnavailable, RemoteConflict):
                        self.store.enqueue(conflict_key, local, namespace=item["namespace"])
                if self.local is not None and not item["deleted"]:
                    try:
                        self.local.store(conflict_key, local, namespace=item["namespace"])
                    except Exception:
                        pass
                self.store.remove(item["namespace"], item["key"])
                failed += 1
            except RemoteUnavailable as exc:
                self.store.bump_attempt(item["op_id"])
                self.store.mark_error(str(exc))
                failed += 1
                break
            else:
                self.store.remove(item["namespace"], item["key"])
                pushed += 1
                if remaining is not None and not item["deleted"]:
                    remaining = max(0, remaining - estimate)
        return pushed, failed

    def _remaining_ai_memory_bytes(self) -> int | None:
        """Ask CORE for the authoritative ai_memory headroom.

        ``None`` means "not measurable"; the server still enforces the
        quota, and the client must not invent a zero or a fake success.
        """
        try:
            snapshot = self.client.usage()
        except RemoteUnavailable:
            return None
        if not snapshot:
            return None
        return max(0, int(snapshot["limit_bytes"]) - int(snapshot["used_bytes"]))

    def pull(self, *, limit: int = 500) -> int:
        """Apply remote changes locally, including deletions (tombstones)."""
        records, cursor = self.client.pull(self.store.cursor())
        applied = 0
        for record in records[:limit]:
            if self.local is None:
                break
            try:
                if record.deleted:
                    self.local.delete(record.key, record.namespace)
                else:
                    self.local.store(record.key, record.data, record.namespace)
                applied += 1
            except Exception:
                continue
        if cursor:
            self.store.set_cursor(cursor)
        return applied

    def sync(self) -> SyncStatus:
        state = self.store.status(configured=self.client.config.configured)
        if not state.state == "disabled":
            try:
                self.pull()
                self.push()
            except RemoteUnavailable as exc:
                self.store.mark_error(str(exc))
                return self.store.status(configured=True)
            else:
                self.store.mark_success()
        return self.store.status(configured=self.client.config.configured)


__all__ = [
    "MEMORY_PATH",
    "MemorySyncService",
    "MemorySyncStore",
    "RemoteConfig",
    "RemoteConfigError",
    "RemoteConflict",
    "RemoteMemoryClient",
    "RemoteRecord",
    "RemoteUnavailable",
    "SCHEMA_VERSION",
    "SYNC_PATH",
    "SyncStatus",
]
