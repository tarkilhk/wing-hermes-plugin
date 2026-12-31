"""delegate_async tool handler for Wing Companion (wing_a2a toolset)."""

from __future__ import annotations

import json
import re

from . import broker, hermes_bridge, store

_PROFILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_LOCAL_PLATFORMS = frozenset({"local", "webapp", "cli"})
_DIRECT_LAUNCH_SOURCES = frozenset({"local", "webapp", "cli"})
_GUI_LAUNCH_SOURCE = "gui"
_LOCAL_STORED_SOURCES = frozenset({"local", "webapp", "cli"})
_GUI_CREATED_SURFACES = frozenset({"desktop", "gui", "webui", "webapp"})
_GUI_ALLOWED_SURFACES = frozenset({"desktop", "gui", "local"})
_LOCAL_ALLOWED_SURFACES = frozenset({"local", "webapp", "cli", "desktop"})
_DIRECT_CHAT_TYPES = frozenset({"dm", "direct", "private"})
_HOSTED_GROUP_CHAT_TYPES = frozenset({"group", "hosted_group", "room", "channel", "bot_room"})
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
        "Call without arguments to list remote A2A agents. Provide agent and task to delegate "
        "work asynchronously under the remote agent's normal permissions. Report acceptance and "
        "wait for an automatic result in this chat. Use the same agent with follow_up_to on a "
        "delivered request to continue its A2A context, retry_id on an uncertain send (omitting "
        "task), or cancel_id to cancel an active delegation."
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
            "cancel_id": {
                "type": "string",
                "description": "Active request ID from this chat to cancel.",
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


def _norm_str(value) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _stored_session_meta(ctx_sessions, session_id: str) -> dict:
    db_meta = _session_db_meta(session_id)
    if db_meta:
        return db_meta
    get_fn = getattr(ctx_sessions, "get", None) if ctx_sessions is not None else None
    if callable(get_fn):
        try:
            row = get_fn(session_id)
            if isinstance(row, dict):
                return row
        except Exception:
            pass
    return {}


def _origin_json_platform(raw_origin) -> tuple[str, bool]:
    """Return (platform, invalid) parsed from stored SessionDB origin_json."""
    if raw_origin is None:
        return "", False
    if isinstance(raw_origin, str):
        raw_origin = raw_origin.strip()
        if not raw_origin:
            return "", False
        try:
            raw_origin = json.loads(raw_origin)
        except Exception:
            return "", True
    if not isinstance(raw_origin, dict):
        return "", True
    return _norm_str(raw_origin.get("platform")), False


def _any_truthy(sources: list, *keys) -> bool:
    for source in sources:
        if source is None:
            continue
        for key in keys:
            if _attr(source, key, None):
                return True
    return False


def _first_nonempty_str(sources: list, *keys) -> str:
    for source in sources:
        if source is None:
            continue
        for key in keys:
            val = _attr(source, key, None)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _is_hosted_group(sources: list, session_key: str | None) -> bool:
    if _any_truthy(sources, "is_group", "hosted_group", "group_id"):
        return True
    chat_type = _norm_str(_first_nonempty_str(sources, "chat_type", "conversation_type", "kind"))
    if chat_type in _HOSTED_GROUP_CHAT_TYPES:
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

    # 3. Hermes built-in A2A outbound redactor + conservative fallback detector.
    redacted = hermes_bridge.redact_outbound(text)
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
    if ctx_sessions is not None and _attr(ctx_sessions, "kanban_task"):
        return None, None, "Requires a gateway-owned local conversation."
    ctx_identity = _attr(ctx_sessions, "identity") if ctx_sessions is not None else None
    ctx_session = _attr(ctx, "session")
    turn_session = _attr(ctx, "turn_session")
    plugin_meta = _plugin_session_meta()
    runtime_sources = [
        kwargs,
        kwargs.get("session"),
        ctx_identity,
        ctx_session,
        turn_session,
        plugin_meta,
    ]

    session_id = _first_nonempty_str(runtime_sources, "session_id", "id") or _first_nonempty_str(
        [ctx], "session_id"
    )
    if not session_id or len(session_id) > 256:
        return None, None, "Requires an active local conversation."

    db_meta = _stored_session_meta(ctx_sessions, session_id)
    all_sources = [*runtime_sources, db_meta] if db_meta else list(runtime_sources)

    session_key = (
        _first_nonempty_str(all_sources, "session_key")
        or _first_nonempty_str([ctx_identity], "key")
        or _first_nonempty_str([ctx], "session_key")
    )
    launch_source = _norm_str(_attr(ctx, "session_source"))
    session_surface = _norm_str(_attr(ctx, "session_surface"))
    explicit_platform = _norm_str(
        _first_nonempty_str(runtime_sources, "platform", "origin_platform")
    )
    runtime_source = _norm_str(_first_nonempty_str(runtime_sources, "source"))
    stored_source = _norm_str(db_meta.get("source")) if db_meta else ""
    created_source = _norm_str(_first_nonempty_str(all_sources, "created_source"))
    chat_type = _norm_str(
        _first_nonempty_str(all_sources, "chat_type", "conversation_type", "kind")
    )
    identity_origin = _attr(ctx_identity, "origin")
    origin_platform, origin_invalid = (
        _origin_json_platform(db_meta.get("origin_json")) if db_meta else ("", False)
    )
    cron = _any_truthy(all_sources, "cron", "cron_job_id")
    fork_origin = _any_truthy(all_sources, "fork_origin", "forked_from")

    if (
        cron
        or launch_source == "cron"
        or stored_source == "cron"
        or created_source == "cron"
        or (bool(session_key) and (session_key.startswith("cron:") or ":cron:" in session_key))
    ):
        return None, None, "Async delegation is not available in scheduled cron sessions."
    if fork_origin:
        return None, None, "Async delegation is not available in forked conversations."
    if _is_hosted_group(all_sources, session_key or None) or any(
        val == "bot_room"
        for val in (
            launch_source,
            session_surface,
            stored_source,
            created_source,
            explicit_platform,
            runtime_source,
        )
    ):
        return None, None, "Async delegation is not available in hosted group sessions."
    if (
        identity_origin
        or origin_invalid
        or (origin_platform and origin_platform not in _LOCAL_PLATFORMS)
    ):
        return None, None, "Requires a gateway-owned local conversation."

    # Hermes separates gateway platform ("local") from launch policy source ("gui", "cli", ...).
    # A bare "gui" launch label never grants access on its own: require confirmed gateway
    # platform="local" plus corroborating stored local session metadata with no conflicting fields.
    # Newly created GUI sessions store source="gui" (with created_source="desktop" / local origin)
    # before peer refresh rewrites source to "local"; both states are valid when corroborated.
    if launch_source == _GUI_LAUNCH_SOURCE:
        if explicit_platform != "local":
            return None, None, "Requires a gateway-owned local conversation."
        if runtime_source and runtime_source not in ("local", _GUI_LAUNCH_SOURCE):
            return None, None, "Requires a gateway-owned local conversation."
        if session_surface and session_surface not in _GUI_ALLOWED_SURFACES:
            return None, None, "Requires a gateway-owned local conversation."
        if stored_source not in ("local", _GUI_LAUNCH_SOURCE):
            return None, None, "Requires a gateway-owned local conversation."
        if created_source and created_source not in _GUI_CREATED_SURFACES:
            return None, None, "Requires a gateway-owned local conversation."
        if chat_type and chat_type not in _DIRECT_CHAT_TYPES:
            return None, None, "Requires a gateway-owned local conversation."
        if stored_source == _GUI_LAUNCH_SOURCE and not (
            origin_platform == "local"
            or created_source in _GUI_CREATED_SURFACES
            or session_surface == "desktop"
        ):
            return None, None, "Requires a gateway-owned local conversation."
    else:
        if launch_source and launch_source not in _DIRECT_LAUNCH_SOURCES:
            return None, None, "Requires a gateway-owned local conversation."
        platform = explicit_platform or runtime_source or stored_source or launch_source
        if platform not in _LOCAL_PLATFORMS:
            return None, None, "Requires a gateway-owned local conversation."
        if runtime_source and runtime_source not in _LOCAL_PLATFORMS:
            return None, None, "Requires a gateway-owned local conversation."
        if stored_source and stored_source not in _LOCAL_STORED_SOURCES:
            return None, None, "Requires a gateway-owned local conversation."
        if session_surface and session_surface not in _LOCAL_ALLOWED_SURFACES:
            return None, None, "Requires a gateway-owned local conversation."
        if chat_type and chat_type not in _DIRECT_CHAT_TYPES:
            return None, None, "Requires a gateway-owned local conversation."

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
    cancel_id = params.get("cancel_id", "")

    if not all(isinstance(v, str) for v in (agent, task, follow_up_to, retry_id, cancel_id)):
        return _json({"error": "Delegation arguments must be strings."})

    default_home = store.default_hermes_home()

    if cancel_id:
        if any((task, follow_up_to, retry_id)):
            return _json({"error": "Provide only cancel_id when cancelling a delegation."})
        result = broker.call_broker(
            default_home,
            {
                "action": "cancel",
                "origin_profile": origin_profile,
                "session_id": session_id,
                "request_id": cancel_id,
            },
        )
        return _json(result)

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
