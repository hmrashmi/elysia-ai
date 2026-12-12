from __future__ import annotations

import secrets
import time
from typing import Any, Dict

from .registry import STATE, ToolError

TOKEN_TTL_SECONDS = 60.0
_BROWSER_ACTION = "browser_action"


def create_browser_approval(
    action: str,
    fingerprint: str,
    summary: str,
    details: Dict[str, Any],
) -> Dict[str, Any]:
    now = time.time()
    with STATE.lock:
        expired = [
            token
            for token, value in STATE.confirmations.items()
            if value.get("expires", 0) < now
        ]
        for token in expired:
            STATE.confirmations.pop(token, None)

        token = secrets.token_urlsafe(24)
        STATE.confirmations[token] = {
            "action": _BROWSER_ACTION,
            "browser_action": action,
            "fingerprint": fingerprint,
            "summary": summary,
            "details": details,
            "approved": False,
            "expires": now + TOKEN_TTL_SECONDS,
        }

    return {
        "requires_confirmation": True,
        "approval_token": token,
        "expires_in_seconds": int(TOKEN_TTL_SECONDS),
        "action": action,
        "summary": summary,
        "details": details,
    }


def resolve_browser_approval(token: str, approved: bool) -> None:
    now = time.time()
    with STATE.lock:
        entry = STATE.confirmations.get(token)
        if (
            entry is None
            or entry.get("action") != _BROWSER_ACTION
            or entry.get("expires", 0) < now
        ):
            STATE.confirmations.pop(token, None)
            raise ToolError("Browser approval request is invalid or expired.")

        if approved:
            entry["approved"] = True
        else:
            STATE.confirmations.pop(token, None)


def consume_browser_approval(
    token: str | None,
    action: str,
    fingerprint: str,
) -> None:
    if not token:
        raise ToolError("A browser action approval token is required.")

    now = time.time()
    with STATE.lock:
        entry = STATE.confirmations.get(token)
        if (
            entry is None
            or entry.get("action") != _BROWSER_ACTION
            or entry.get("expires", 0) < now
        ):
            STATE.confirmations.pop(token, None)
            raise ToolError("Browser action approval is invalid or expired. Request approval again.")
        if not entry.get("approved"):
            raise ToolError("This browser action has not been approved in the ELYSIA confirmation dialog.")
        if entry.get("browser_action") != action or entry.get("fingerprint") != fingerprint:
            STATE.confirmations.pop(token, None)
            raise ToolError("The approved browser action does not match this operation. Request approval again.")
        STATE.confirmations.pop(token, None)


__all__ = [
    "TOKEN_TTL_SECONDS",
    "create_browser_approval",
    "resolve_browser_approval",
    "consume_browser_approval",
]
