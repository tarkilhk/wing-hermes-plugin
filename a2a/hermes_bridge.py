"""Bridge to Hermes's built-in A2A platform plugin (``plugins.platforms.a2a``).

Reuses Hermes's A2A v1.0 wire framing, part extraction, JWKS Agent Card
verification, and outbound secret redaction whenever running inside Hermes,
with minimal stdlib fallbacks for isolated unit tests.
"""

from __future__ import annotations

import importlib
import json
import re
from typing import Any
from uuid import uuid4

PROTOCOL_VERSION = "1.0"

STATE_SUBMITTED = "TASK_STATE_SUBMITTED"
STATE_WORKING = "TASK_STATE_WORKING"
STATE_INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
STATE_AUTH_REQUIRED = "TASK_STATE_AUTH_REQUIRED"
STATE_COMPLETED = "TASK_STATE_COMPLETED"
STATE_FAILED = "TASK_STATE_FAILED"
STATE_CANCELED = "TASK_STATE_CANCELED"
STATE_REJECTED = "TASK_STATE_REJECTED"

ACTIVE_STATES = frozenset({STATE_SUBMITTED, STATE_WORKING})
WAITING_STATES = frozenset({STATE_INPUT_REQUIRED, STATE_AUTH_REQUIRED})
TERMINAL_STATES = frozenset({STATE_COMPLETED, STATE_FAILED, STATE_CANCELED, STATE_REJECTED})
DELIVERABLE_STATES = WAITING_STATES | TERMINAL_STATES

ROLE_USER = "ROLE_USER"
ROLE_AGENT = "ROLE_AGENT"

_STATE_ALIASES = {
    "submitted": STATE_SUBMITTED,
    "task_state_submitted": STATE_SUBMITTED,
    "working": STATE_WORKING,
    "task_state_working": STATE_WORKING,
    "input-required": STATE_INPUT_REQUIRED,
    "input_required": STATE_INPUT_REQUIRED,
    "task_state_input_required": STATE_INPUT_REQUIRED,
    "auth-required": STATE_AUTH_REQUIRED,
    "auth_required": STATE_AUTH_REQUIRED,
    "task_state_auth_required": STATE_AUTH_REQUIRED,
    "completed": STATE_COMPLETED,
    "task_state_completed": STATE_COMPLETED,
    "failed": STATE_FAILED,
    "task_state_failed": STATE_FAILED,
    "canceled": STATE_CANCELED,
    "cancelled": STATE_CANCELED,
    "task_state_canceled": STATE_CANCELED,
    "task_state_cancelled": STATE_CANCELED,
    "rejected": STATE_REJECTED,
    "task_state_rejected": STATE_REJECTED,
}

_FALLBACK_REDACT_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:sk|pk)_(?:live|test)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bAuthorization\s*:\s*Bearer\s+\S{8,}"),
)


def _load_hermes_a2a_submodule(name: str) -> Any | None:
    try:
        return importlib.import_module(f"plugins.platforms.a2a.{name}")
    except Exception:
        return None


def normalize_state(raw_state: Any) -> str:
    """Normalize A2A v1.0 SCREAMING_SNAKE_CASE or v0.3 lowercase task states."""
    if not isinstance(raw_state, str):
        return ""
    return _STATE_ALIASES.get(raw_state.strip().lower(), "")


def unwrap_send_message_response(result: Any) -> Any:
    """Unwrap A2A v1.0 SendMessageResponse oneof (``task`` / ``message``) or bare payload."""
    proto = _load_hermes_a2a_submodule("protocol")
    fn = getattr(proto, "unwrap_send_message_response", None)
    if callable(fn):
        return fn(result)
    if isinstance(result, dict):
        if isinstance(result.get("task"), dict):
            return result["task"]
        if isinstance(result.get("message"), dict):
            return result["message"]
    return result


def text_message(
    role: str,
    text: str,
    *,
    context_id: str = "",
    task_id: str = "",
    message_id: str = "",
) -> dict[str, Any]:
    """Build an A2A v1.0 Message with a single plain-text Part."""
    proto = _load_hermes_a2a_submodule("protocol")
    fn = getattr(proto, "text_message", None)
    if callable(fn):
        msg = dict(fn(role, text, context_id=context_id))
        if message_id:
            msg["messageId"] = message_id
        if task_id:
            msg["taskId"] = task_id
        return msg
    msg: dict[str, Any] = {
        "role": role,
        "parts": [{"text": text, "mediaType": "text/plain"}],
        "messageId": message_id or uuid4().hex,
    }
    if context_id:
        msg["contextId"] = context_id
    if task_id:
        msg["taskId"] = task_id
    return msg


def _file_note(fname: str, body: str, mtype: str) -> str:
    label = f"[file: {fname}]" if fname else "[file]"
    return f"{label} {body}" + (f" ({mtype})" if mtype else "")


def extract_text(payload: Any) -> str:
    """Extract concatenated text from an A2A Message, Artifact, or Task status payload."""
    if not isinstance(payload, dict):
        return ""
    proto = _load_hermes_a2a_submodule("protocol")
    fn = getattr(proto, "extract_text", None)
    if callable(fn):
        return str(fn(payload) or "")
    msg = payload.get("message", payload)
    parts = msg.get("parts") if isinstance(msg, dict) else None
    if not isinstance(parts, list):
        return ""
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str):
            chunks.append(part["text"])
        elif isinstance(part.get("url"), str) and part["url"]:
            chunks.append(
                _file_note(
                    str(part.get("filename") or part.get("name") or ""),
                    part["url"],
                    str(part.get("mediaType") or part.get("mimeType") or ""),
                )
            )
        elif isinstance(part.get("file"), dict) and isinstance(
            part["file"].get("fileWithUri"), str
        ):
            file_obj = part["file"]
            chunks.append(
                _file_note(
                    str(file_obj.get("name") or ""),
                    file_obj["fileWithUri"],
                    str(file_obj.get("mimeType") or ""),
                )
            )
        elif isinstance(part.get("raw"), str):
            chunks.append(
                _file_note(
                    str(part.get("filename") or ""),
                    f"{len(part['raw'])} bytes base64-encoded",
                    str(part.get("mediaType") or ""),
                )
            )
        elif part.get("data") is not None:
            try:
                rendered = json.dumps(part["data"], ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                rendered = str(part["data"])
            mtype = part.get("mediaType") or "application/json"
            chunks.append(f"[data ({mtype})]\n{rendered}")
    return "\n".join(chunks).strip()


def verify_peer_card(card: dict[str, Any] | None) -> tuple[bool, str]:
    """Verify a peer's Agent Card signature via Hermes's A2A security policy when installed."""
    sec = _load_hermes_a2a_submodule("security")
    fn = getattr(sec, "verify_peer_card", None)
    if callable(fn):
        try:
            trusted, reason = fn(card)
            return bool(trusted), str(reason or "")
        except Exception:
            return False, "Agent Card signature verification failed."
    return True, ""


def redact_outbound(text: str) -> str:
    """Scrub credential-shaped strings using Hermes's A2A outbound redactor when installed."""
    sec = _load_hermes_a2a_submodule("security")
    fn = getattr(sec, "redact_outbound", None)
    if callable(fn):
        try:
            return str(fn(text))
        except Exception:
            pass
    redacted = text
    for pattern in _FALLBACK_REDACT_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    return redacted
