"""delegate_async tool handler for Wing Companion (wing_a2a toolset)."""

from __future__ import annotations

import json
import re

from . import broker, store

_PROFILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_FALLBACK_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:sk|pk)_(?:live|test)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bAuthorization\s*:\s*Bearer\s+\S{8,}"),
)

DELEGATE_SCHEMA = {
    "name": "delegate_async",
    "description": (
        "Call without arguments to list async agents. Provide agent and task to delegate "
        "work under the remote agent's normal permissions. Report acceptance and wait for an "
        "automatic result in this chat. Use the same agent for a follow_up_to on a delivered "
        "request or a retry_id on an uncertain send. Omit task when retrying."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "agent": {"type": "string", "description": "Configured remote agent name."},
            "task": {"type": "string", "description": "Task instructions for the remote agent."},
            "follow_up_to": {
                "type": "string",
                "description": "Delivered request ID from this chat to follow up on.",
            },
            "retry_id": {
                "type": "string",
                "description": "Uncertain request ID from this chat to retry without changing it.",
            },
        },
        "additionalProperties": False,
    },
}


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False)


def _attr(obj, name: str, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    value = getattr(obj, name, default)
    if callable(value):
        try:
            return value()
        except Exception:
            return default
    return value


def _origin_profile(ctx) -> str | None:
    for candidate in (
        _attr(ctx, "profile_name"),
        _attr(getattr(ctx, "services", None), "profile"),
    ):
        if isinstance(candidate, str) and _PROFILE_RE.fullmatch(candidate):
            return candidate
    try:
        from hermes_constants import get_default_hermes_root, get_hermes_home

        home = get_hermes_home().resolve()
        default_root = get_default_hermes_root().resolve()
        if home == default_root:
            return "default"
        if home.parent == (default_root / "profiles").resolve() and _PROFILE_RE.fullmatch(
            home.name
        ):
            return home.name
    except Exception:
        pass
    return None


def _process_role(ctx) -> str | None:
    role = _attr(ctx, "process_role")
    if isinstance(role, str) and role:
        return role
    svc_role = _attr(getattr(ctx, "services", None), "process_role")
    return svc_role if isinstance(svc_role, str) and svc_role else None


def _plugin_session_meta() -> dict:
    try:
        from hermes_cli import plugin_session
    except Exception:
        return {}
    for fn_name in ("session_metadata", "session_context", "current_session"):
        fn = getattr(plugin_session, fn_name, None)
        if callable(fn):
            try:
                value = fn()
                if isinstance(value, dict):
                    return value
            except Exception:
                continue
    return {}


def _session_db_meta(session_id: str) -> dict:
    try:
        from hermes_state import SessionDB
    except Exception:
        return {}
    db = None
    try:
        db = SessionDB(read_only=True)
        get_session = getattr(db, "get_session", None)
        if callable(get_session):
            row = get_session(session_id)
            if isinstance(row, dict):
                return row
    except Exception:
        pass
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
    return {}


def _first_present(sources: list, *keys):
    for source in sources:
        if source is None:
            continue
        for key in keys:
            val = _attr(source, key, None)
            if val is not None:
                return val
    return None


def _is_hosted_group(sources: list, session_key: str | None) -> bool:
    if _first_present(sources, "is_group", "hosted_group", "group_id"):
        return True
    chat_type = _first_present(sources, "chat_type", "conversation_type", "kind")
    if isinstance(chat_type, str) and chat_type.lower() in ("group", "hosted_group"):
        return True
    if isinstance(session_key, str) and (
        ":group:" in session_key or session_key.startswith("group:")
    ):
        return True
    return False


def _redact_text(text: str, ctx) -> str:
    # 1. Hermes PluginContext.redact_text(text, force=True) when available.
    ctx_redact_text = getattr(ctx, "redact_text", None)
    if callable(ctx_redact_text):
        try:
            return ctx_redact_text(text, force=True)
        except TypeError:
            return ctx_redact_text(text)

    # 2. Context-provided redaction service (hermes_sdk or custom ctx).
    services = getattr(ctx, "services", None)
    redaction_svc = getattr(services, "redaction", None)
    if redaction_svc is not None and callable(getattr(redaction_svc, "redact", None)):
        return redaction_svc.redact(text)
    ctx_redact = getattr(ctx, "redact", None)
    if callable(ctx_redact):
        return ctx_redact(text)

    # 2. Hermes built-in redactor when running inside Hermes.
    for mod_name, fn_name in (
        ("agent.redact", "redact_sensitive_text"),
        ("agent.redaction", "redact_sensitive_text"),
        ("hermes_cli.redact", "redact_sensitive_text"),
    ):
        try:
            module = __import__(mod_name, fromlist=[fn_name])
            fn = getattr(module, fn_name, None)
            if callable(fn):
                return fn(text)
        except Exception:
            continue

    # 3. Conservative fallback detector for common high-confidence credentials.
    redacted = text
    for pattern in _FALLBACK_SECRET_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


def _validate_admission(ctx, kwargs: dict) -> tuple[str | None, str | None, str | None]:
    """Return (origin_profile, session_id, error_message). Fails closed."""
    if _process_role(ctx) != "gateway":
        return None, None, "Requires a gateway-owned local conversation."

    origin_profile = _origin_profile(ctx)
    if not origin_profile:
        return None, None, "Requires an active Hermes profile."

    # Explicitly consult Hermes 1.1.2 PluginContext invocation hooks first.
    ctx_cron = _attr(ctx, "current_cron_execution")
    if ctx_cron:
        return None, None, "Async delegation is not available in scheduled cron sessions."
    ctx_fork = _attr(ctx, "fork_origin")
    if ctx_fork:
        return None, None, "Async delegation is not available in forked conversations."
    if _attr(ctx, "in_delegated_child"):
        return None, None, "Async delegation is not available inside delegated child runs."

    ctx_sessions = _attr(ctx, "sessions")
    ctx_identity = _attr(ctx_sessions, "identity") if ctx_sessions is not None else None
    ctx_session = _attr(ctx, "session")
    turn_session = _attr(ctx, "turn_session")
    plugin_meta = _plugin_session_meta()
    sources = [kwargs, kwargs.get("session"), ctx_identity, ctx_session, turn_session, plugin_meta]

    session_id = _first_present(sources, "session_id", "id") or _attr(ctx, "session_id")
    if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 256:
        return None, None, "Requires an active local conversation."

    db_meta = _session_db_meta(session_id)
    if db_meta:
        sources.append(db_meta)

    session_key = _first_present(sources, "session_key") or _attr(ctx, "session_key")
    session_source = _attr(ctx, "session_source")
    platform = _first_present(sources, "platform", "origin_platform", "source")
    if platform is None and isinstance(session_source, str) and session_source.strip():
        platform = session_source.strip()
    cron = _first_present(sources, "cron", "cron_job_id")
    fork_origin = _first_present(sources, "fork_origin", "forked_from")

    # Fail closed: require confirmed local platform/source (never assume local when unknown).
    if platform not in ("local", "webapp", "cli"):
        return None, None, "Requires a gateway-owned local conversation."
    if (
        isinstance(session_source, str)
        and session_source.strip()
        and session_source.strip()
        not in (
            "local",
            "webapp",
            "cli",
        )
    ):
        return None, None, "Requires a gateway-owned local conversation."
    if cron or (
        isinstance(session_key, str)
        and (session_key.startswith("cron:") or ":cron:" in session_key)
    ):
        return None, None, "Async delegation is not available in scheduled cron sessions."
    if fork_origin:
        return None, None, "Async delegation is not available in forked conversations."
    if _is_hosted_group(sources, session_key if isinstance(session_key, str) else None):
        return None, None, "Async delegation is not available in hosted group sessions."

    return origin_profile, session_id, None


def delegate_async(args, *, ctx=None, **kwargs) -> str:
    """List permitted remote agents or dispatch an asynchronous A2A task via the host broker."""
    origin_profile, session_id, error = _validate_admission(ctx, kwargs)
    if error is not None:
        return _json({"error": error})

    params = {} if args is None else args
    if not isinstance(params, dict):
        return _json({"error": "Delegation arguments must be an object."})

    agent = params.get("agent", "")
    task = params.get("task", "")
    follow_up_to = params.get("follow_up_to", "")
    retry_id = params.get("retry_id", "")

    if not all(isinstance(v, str) for v in (agent, task, follow_up_to, retry_id)):
        return _json({"error": "Delegation arguments must be strings."})

    default_home = store.default_hermes_home()

    if not any((agent, task, follow_up_to, retry_id)):
        result = broker.call_broker(
            default_home,
            {"action": "list_allowed", "origin_profile": origin_profile},
        )
        return _json(result)

    if task and _redact_text(task, ctx) != task:
        return _json({"error": "Remove sensitive data before delegating."})

    result = broker.call_broker(
        default_home,
        {
            "action": "dispatch",
            "origin_profile": origin_profile,
            "session_id": session_id,
            "agent": agent,
            "task": task,
            "follow_up_to": follow_up_to,
            "retry_id": retry_id,
        },
    )
    return _json(result)
