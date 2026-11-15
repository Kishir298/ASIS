"""
Confirmation handling for potentially dangerous A.S.I.S. operations.

Confirmation is a pluggable handler so the CLI app can prompt the user
while tests can inject a deterministic handler.
"""

from __future__ import annotations

import contextvars
import json
import os
from collections.abc import Callable, Mapping
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

from asis.configuration.settings import settings
from asis.logging.logger import get_logger

from .models import PermissionLevel, requires_confirmation

ConfirmationHandler = Callable[[str, PermissionLevel], bool]
_CALL_DETAILS: contextvars.ContextVar[Mapping[str, Any] | None] = (
    contextvars.ContextVar("asis_confirmation_details", default=None)
)

_MAX_COMMAND_CHARS = 4000
_MAX_STRING_CHARS = 500
_MAX_CONTAINER_ITEMS = 50
_MAX_DEPTH = 5
_REDACTED = "<redacted>"
_SENSITIVE_KEY_PARTS = (
    "token", "secret", "password", "passwd", "credential", "authorization",
    "api_key", "apikey", "cookie", "session",
)


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _sensitive_key(key: Any) -> bool:
    normalized = str(key).lower().replace("-", "_")
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)


def _sanitize(value: Any, depth: int = 0) -> Any:
    if depth > _MAX_DEPTH:
        return "<max-depth>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _truncate(value, _MAX_STRING_CHARS)
    if isinstance(value, bytes):
        return f"<bytes:{len(value)}>"
    if isinstance(value, Mapping):
        return {
            _truncate(str(key), 100): (
                _REDACTED if _sensitive_key(key) else _sanitize(item, depth + 1)
            )
            for key, item in list(value.items())[:_MAX_CONTAINER_ITEMS]
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [
            _sanitize(item, depth + 1)
            for item in list(value)[:_MAX_CONTAINER_ITEMS]
        ]
    try:
        rendered = str(value)
    except Exception:
        rendered = f"<{type(value).__name__}>"
    return _truncate(rendered, _MAX_STRING_CHARS)


def _command(action: str, details: Mapping[str, Any] | None) -> str:
    if not details:
        return _truncate(action, _MAX_COMMAND_CHARS)
    try:
        rendered = json.dumps(
            _sanitize(details),
            sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        )
    except (TypeError, ValueError):
        rendered = "{}"
    return _truncate(f"{action} {rendered}", _MAX_COMMAND_CHARS)


def request_confirmation(
    action: str,
    level: PermissionLevel,
    handler: ConfirmationHandler | None = None,
    details: Mapping[str, Any] | None = None,
) -> bool:
    """
    Decide whether an operation may proceed.

    Safe/low-risk operations proceed automatically. Dangerous operations
    require explicit confirmation unless the "confirm dangerous tools"
    option is disabled. Returns True when approved.
    """
    if not requires_confirmation(level):
        return True

    if not settings.security.require_confirmation_for_dangerous:
        return True

    if handler is None:
        handler = build_broker_confirmation() or build_console_confirmation()

    token = _CALL_DETAILS.set(details)
    try:
        return handler(action, level)
    finally:
        _CALL_DETAILS.reset(token)


def build_broker_confirmation() -> ConfirmationHandler | None:
    """Return a loopback approval handler when RISARMS-ui launched ASIS."""
    url = os.environ.get("RISARMS_APPROVAL_URL", "").strip()
    token = os.environ.get("RISARMS_APPROVAL_TOKEN", "").strip()
    if not url or not token:
        return None

    def confirm(action: str, level: PermissionLevel) -> bool:
        details = _CALL_DETAILS.get()
        body = json.dumps({
            "service": "asis",
            "action": str(level.name),
            "command": _command(str(action), details),
            "workspace": os.getcwd(),
            "details": {
                "job": os.environ.get("RISARMS_APPROVAL_JOB", ""),
                "arguments": _sanitize(details) if details else {},
            },
        }).encode("utf-8")
        request = Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-RISARMS-Approval-Token": token,
            },
        )
        try:
            with urlopen(request, timeout=125) as response:
                result = json.loads(response.read(8192))
        except (URLError, OSError, ValueError):
            return False
        return result.get("decision") in ("allow_once", "allow_session")

    return confirm


def build_console_confirmation() -> ConfirmationHandler:
    """Return a handler that prompts the user on the console."""
    logger = get_logger("permissions.confirmation")

    def confirm(action: str, level: PermissionLevel) -> bool:
        print()
        print("A.S.I.S. security confirmation required.")
        print(f"Action: {action}")
        print(f"Risk level: {level.name}")
        details = _CALL_DETAILS.get()
        if details:
            print(f"Details: {json.dumps(_sanitize(details), sort_keys=True)}")
        print("Type 'yes' to continue.")

        try:
            response = input("> ").strip().lower()
            return response == "yes"

        except (EOFError, KeyboardInterrupt):
            logger.warning("Confirmation prompt aborted.")
            return False

    return confirm


def auto_approve() -> ConfirmationHandler:
    """Return a handler that always approves (test/demo helper)."""

    def approve(action: str, level: PermissionLevel) -> bool:
        return True

    return approve


def auto_deny() -> ConfirmationHandler:
    """Return a handler that always denies (test/demo helper)."""

    def deny(action: str, level: PermissionLevel) -> bool:
        return False

    return deny
