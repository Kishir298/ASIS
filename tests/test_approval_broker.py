"""ASIS loopback confirmation broker client."""
from __future__ import annotations

import json

import asis.permissions.confirmation as confirmation
from asis.permissions.models import PermissionLevel
from asis.tools.authorizer import build_authorizer
from asis.tools.base import Tool, ToolMetadata
from asis.tools.executor import ToolExecutor
from asis.tools.result import ToolResult


class Response:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit):
        return self.payload


def test_no_broker_without_environment(monkeypatch):
    monkeypatch.delenv("RISARMS_APPROVAL_URL", raising=False)
    monkeypatch.delenv("RISARMS_APPROVAL_TOKEN", raising=False)
    assert confirmation.build_broker_confirmation() is None


def test_broker_confirmation_posts_action(monkeypatch):
    seen = []

    def fake_urlopen(request, timeout):
        seen.append((request, timeout))
        return Response({"decision": "allow_session"})

    monkeypatch.setenv("RISARMS_APPROVAL_URL", "http://127.0.0.1:9999/approve")
    monkeypatch.setenv("RISARMS_APPROVAL_TOKEN", "token-456")
    monkeypatch.setattr(confirmation, "urlopen", fake_urlopen)

    handler = confirmation.build_broker_confirmation()
    assert handler("delete file", PermissionLevel.HIGH) is True
    request, timeout = seen[0]
    assert request.get_header("X-risarms-approval-token") == "token-456"
    payload = json.loads(request.data)
    assert payload["service"] == "asis"
    assert payload["command"] == "delete file"
    assert payload["action"] == "HIGH"
    assert timeout == 125


def test_broker_confirmation_failure_denies(monkeypatch):
    def fail(_request, timeout):
        raise OSError("offline")

    monkeypatch.setenv("RISARMS_APPROVAL_URL", "http://127.0.0.1:9999/approve")
    monkeypatch.setenv("RISARMS_APPROVAL_TOKEN", "token-456")
    monkeypatch.setattr(confirmation, "urlopen", fail)
    handler = confirmation.build_broker_confirmation()
    assert handler("danger", PermissionLevel.HIGH) is False


def test_broker_includes_canonical_arguments_and_redacts_secrets(monkeypatch):
    seen = []

    def fake_urlopen(request, timeout):
        seen.append((request, timeout))
        return Response({"decision": "allow_once"})

    monkeypatch.setenv("RISARMS_APPROVAL_URL", "http://127.0.0.1:9999/approve")
    monkeypatch.setenv("RISARMS_APPROVAL_TOKEN", "token-456")
    monkeypatch.setattr(confirmation, "urlopen", fake_urlopen)

    handler = confirmation.build_broker_confirmation()
    assert confirmation.request_confirmation(
        "write_file",
        PermissionLevel.HIGH,
        handler=handler,
        details={"path": "/tmp/report", "access_token": "super-secret"},
    ) is True
    payload = json.loads(seen[0][0].data)
    assert '"path":"/tmp/report"' in payload["command"]
    assert "super-secret" not in payload["command"]
    assert payload["details"]["arguments"] == {
        "path": "/tmp/report", "access_token": "<redacted>",
    }


class DangerousTool(Tool):
    metadata = ToolMetadata(
        name="write_file", description="write", category="test",
        permission=PermissionLevel.HIGH,
    )

    def execute(self, **kwargs):
        return ToolResult.ok(kwargs, tool_name=self.name)


def test_tool_executor_passes_arguments_to_broker(monkeypatch):
    seen = []

    def fake_urlopen(request, timeout):
        seen.append((request, timeout))
        return Response({"decision": "allow_session"})

    monkeypatch.setenv("RISARMS_APPROVAL_URL", "http://127.0.0.1:9999/approve")
    monkeypatch.setenv("RISARMS_APPROVAL_TOKEN", "token-456")
    monkeypatch.setattr(confirmation, "urlopen", fake_urlopen)

    executor = ToolExecutor(authorizer=build_authorizer())
    result = executor.execute(DangerousTool(), path="/tmp/out", password="hidden")
    assert result.success is True
    payload = json.loads(seen[0][0].data)
    assert payload["command"].startswith("write_file ")
    assert '"path":"/tmp/out"' in payload["command"]
    assert "hidden" not in seen[0][0].data.decode("utf-8")
