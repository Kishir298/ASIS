"""R.E.S.C.S. memory adapter.

Maps A.S.I.S. :class:`~asis.integrations.rescs.client.StorageClient` calls onto
the authenticated, account-scoped CORE memory client.  The integration is
optional: with no configuration :meth:`available` is ``False`` and local
memory remains authoritative.  A configured but unreachable CORE raises
:class:`asis.errors.MemoryError` so callers can fall back to local storage
instead of silently losing data.
"""

from __future__ import annotations

from asis.errors import MemoryError
from asis.logging.logger import get_logger

from .client import StorageClient, StoredRecord
from .remote import (
    RemoteConfig,
    RemoteMemoryClient,
    RemoteUnavailable,
    SyncStatus,
)

_UNAVAILABLE_MESSAGE = (
    "R.E.S.C.S. cloud memory is not configured or unreachable. A.S.I.S. keeps "
    "using its local memory store; unsynchronised changes are preserved locally."
)


class RESCSAdapter(StorageClient):
    """Optional cloud-memory adapter backed by CORE-authenticated RESCS."""

    def __init__(
        self,
        config: RemoteConfig | None = None,
        *,
        client: RemoteMemoryClient | None = None,
    ) -> None:
        self._logger = get_logger("integrations.rescs")
        self._client = client or RemoteMemoryClient(config or RemoteConfig.from_env())

    @property
    def name(self) -> str:
        return "rescs"

    @property
    def client(self) -> RemoteMemoryClient:
        return self._client

    @property
    def configured(self) -> bool:
        return self._client.config.configured

    def available(self) -> bool:
        return self._client.available()

    def probe(self) -> bool:
        return self._client.probe()

    def sync_status(self) -> SyncStatus:
        """Report cloud sync state without contacting CORE."""
        # A status without a queue is derived from configuration only.
        return SyncStatus(
            state="disabled" if not self.configured else (
                "synchronized" if self.available() else "pending"
            ),
            pending=0,
            conflicts=0,
            last_success=None,
            last_error="" if self.configured else _UNAVAILABLE_MESSAGE,
        )

    def store(self, record: StoredRecord) -> bool:
        try:
            return self._client.store(
                record.key, record.data, namespace=record.namespace
            )
        except (RemoteUnavailable, ValueError) as exc:
            self._logger.warning("cloud memory store failed: %s", type(exc).__name__)
            raise MemoryError(_UNAVAILABLE_MESSAGE) from exc

    def store_with_queue(self, store, record: StoredRecord) -> str:
        """Persist locally first, then queue for cloud sync (offline-safe)."""
        from .remote import MemorySyncService

        service = MemorySyncService(self._client, store)
        return service.queue_upsert(record.key, record.data, namespace=record.namespace)

    def retrieve(self, key: str, namespace: str = "default") -> StoredRecord | None:
        try:
            record = self._client.retrieve(key, namespace=namespace)
        except RemoteUnavailable as exc:
            self._logger.warning("cloud memory retrieve failed: %s", type(exc).__name__)
            raise MemoryError(_UNAVAILABLE_MESSAGE) from exc
        if record is None or record.deleted:
            return None
        return StoredRecord(key=record.key, data=record.data, namespace=record.namespace)

    def search(self, query: str, namespace: str = "default") -> list[StoredRecord]:
        try:
            records = self._client.search(query, namespace=namespace)
        except RemoteUnavailable as exc:
            self._logger.warning("cloud memory search failed: %s", type(exc).__name__)
            raise MemoryError(_UNAVAILABLE_MESSAGE) from exc
        return [
            StoredRecord(key=record.key, data=record.data, namespace=record.namespace)
            for record in records
            if not record.deleted
        ]

    def delete(self, key: str, namespace: str = "default") -> bool:
        try:
            return self._client.delete(key, namespace=namespace)
        except RemoteUnavailable as exc:
            self._logger.warning("cloud memory delete failed: %s", type(exc).__name__)
            raise MemoryError(_UNAVAILABLE_MESSAGE) from exc
