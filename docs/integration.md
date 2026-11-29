# Integrations (C.O.R.E. real / R.E.S.C.S. future)

C.O.R.E. is a **real, optional** uplink — A.S.I.S. runs fully without
it. R.E.S.C.S. remains a future boundary. Nothing in `asis/` imports
C.O.R.E.-HOST or R.E.S.C.S. server code.

## C.O.R.E. (implemented)

```text
A.S.I.S. (AssistantApp, GENERAL + A.S.C.S. modes, voice)
   ↓  ToolRouter / PermissionManager / ToolExecutor
CORE tools (core_status/discover/device_info/data/service/agent/send)
   ↓
CoreClient ABC  asis/integrations/core/client.py
   ↓
RealCoreAdapter asis/integrations/core/adapter.py (lifecycle: CoreConnectionManager)
   ↓
CoreDeviceClient (CORE-CLIENT, TCP+TLS, ephemeral session)
   ↓
CORE-HOST
```

CORE tools are also exposed to the LLM as native function definitions
with parameter schemas; native CORE calls travel the identical
ToolRouter/permission/adapter path as explicit `core:` commands.

`CoreClient` defines the contract (legacy `send_message` /
`request_service` / `publish_event` / `get_resource` /
`register_component` / `get_health` plus lifecycle `connect` /
`disconnect` / `is_connected` / `device_status` / `send_request` /
`request`). `RealCoreAdapter` implements it over the real device
client; `MockCoreAdapter` remains the offline stand-in. Configuration:
`ASIS_CORE_*` (see `docs/configuration.md` and `.env.example`);
standalone by default; bounded reconnect; bounded shutdown.
The `asis` and `asis voice` entry points (`asis/cli/main.py:
build_core_manager`) own the single process-wide manager and pass it
to `AssistantApp`, so text, A.S.C.S., and voice share one connection;
the provisioning credential arrives only via the runtime-only
`ASIS_CORE_CREDENTIAL` environment variable.
Physical Windows ↔ Mac LAN validation: NOT PERFORMED.

## Web (implemented)

Basic web access is a separate, CORE-independent capability:

```text
A.S.I.S. (AssistantApp, GENERAL + A.S.C.S. modes, voice)
   ↓  ToolRouter / PermissionManager / ToolExecutor
web_search / web_fetch (shared registry, LOW permission)
   ↓
WebProvider ABC  asis/web/provider.py (DuckDuckGo HTTP backend, no key)
   ↓
Internet
```

Web traffic is never routed through CORE, and CORE code is never
touched by web changes. Configuration: `ASIS_WEB_*` (see
`docs/configuration.md` and `.env.example`); optional and off-switchable
via `ASIS_WEB_ENABLED`; bounded and shutdown-safe. Retrieved pages are
untrusted data (see `docs/tools-permissions.md`). Live internet
validation: PERFORMED (2026-09-17, `ASIS_WEB_LIVE=1`: real fetch of a
public page + real search query, both passing).

## R.E.S.C.S. (future)

Intended relationship:

```text
A.S.I.S.
   ↓
MemoryProvider / StorageProvider   (local SQLite, always authoritative offline)
   ↓
RESCS Adapter                      asis/integrations/rescs/adapter.py (optional)
   ↓
C.O.R.E. authenticated memory API
   ↓
R.E.S.C.S. ai_memory area
```

`StorageClient` defines the contract (`store/retrieve/search/delete`).

## Structured memory sync (implemented, optional)

`asis/integrations/rescs/remote.py` provides an authenticated account-scoped
client plus a durable sync layer:

- `RemoteMemoryClient` — CORE-mediated `PUT/GET/DELETE /v1/memory/records` and
  `GET /v1/memory/sync`; responses for another account are rejected; records
  are redacted before they leave the process.
- `MemorySyncStore` — SQLite queue of pending upserts/tombstones with attempt
  counts, conflict records, and a sync cursor.
- `MemorySyncService` — push/pull with idempotency keys, tombstone propagation
  (a deleted memory cannot reappear), conflict copies that preserve the
  unsynchronised local value, and an explicit `SyncStatus`.

Configuration is optional (`RISARMS_CORE_URL`, `RISARMS_ACCOUNT_ID`,
`RISARMS_MEMORY_CREDENTIAL`). With no configuration the adapter reports
`disabled`, `available()` is `False`, and local SQLite memory remains the only
store. Conversation transcripts, short-term model context, structured
long-term memories and coding experience remain distinct concepts; uploading
transcripts alone does not synchronise structured memory.
The shipped adapter reports unavailable and raises `MemoryError`
directing callers to local memory. Rules: no direct cloud-DB coupling
in A.S.I.S., no fake cloud integration, integration arrives through
these abstractions.


## Quota and local-only control (2026-11-28)

`MemorySyncService.push` asks CORE for the account's `ai_memory` headroom
(`GET /v1/memory/usage`) and refuses to upload records that would exceed it;
the change stays queued and the error is reported through `SyncStatus`. A
missing endpoint (older CORE) disables only the client pre-check — the server
still enforces quota, and the client never fabricates a zero or success.

`RISARMS_MEMORY_LOCAL_ONLY=1` (or `MemorySyncService(local_only=True)`) stops
queueing mutations entirely, so private notes are never uploaded later when
sync is enabled.
