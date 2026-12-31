"""FastAPI dashboard routes for Wing Companion remote A2A agents (/a2a/v1/*)."""

from __future__ import annotations

import base64
import binascii
import contextlib
import importlib
import inspect
import json
import socket
import sqlite3
import stat
import sys
import types
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response

_A2A_DIR = Path(__file__).resolve().parent


def _resolve_package_name() -> str:
    if __package__:
        return __package__
    pkg_name = f"_wing_a2a_pkg_{abs(hash(str(_A2A_DIR)))}"
    # Evict stale sibling modules on standalone hot-reload (e.g. in-place plugin
    # upgrades where plugin_api.py re-executes api.py without restarting Python).
    prefix = f"{pkg_name}."
    for mod_name in [k for k in sys.modules if k == pkg_name or k.startswith(prefix)]:
        sys.modules.pop(mod_name, None)
    importlib.invalidate_caches()
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(_A2A_DIR)]
    pkg.__package__ = pkg_name
    sys.modules[pkg_name] = pkg
    return pkg_name


_PKG_NAME = _resolve_package_name()


def _import_sibling(name: str, *, optional: bool = False):
    try:
        return importlib.import_module(f"{_PKG_NAME}.{name}")
    except ModuleNotFoundError as exc:
        if optional and exc.name in {name, f"{_PKG_NAME}.{name}"}:
            return None
        raise


store = _import_sibling("store")
avatars = _import_sibling("avatars")
discovery = _import_sibling("discovery", optional=True)
ledger_module = _import_sibling("ledger", optional=True)
broker_module = _import_sibling("broker", optional=True)

router = APIRouter(prefix="/a2a/v1")

_INPUT_AGENT_FIELDS = {"agent", "url", "token", "clear_token", "allowed_profiles", "appearance"}
_MAX_AVATAR_JSON_BYTES = 80 * 1024


def _require(ok: Any, message: str, status_code: int = 409) -> None:
    if not ok:
        raise HTTPException(status_code, message)


def _require_default_profile() -> None:
    _require(
        store.is_default_profile(),
        "Switch to the default profile to edit host Remote Agent settings.",
        409,
    )


def _receiver_status(default_home: Path) -> dict[str, Any]:
    global broker_module
    if broker_module is None:
        broker_module = _import_sibling("broker", optional=True)
    if broker_module is not None:
        call_broker = getattr(broker_module, "call_broker", None)
        if callable(call_broker):
            try:
                resp = call_broker(default_home, {"action": "status"}, timeout=1.0)
                if isinstance(resp, dict):
                    ready = bool(resp.get("ready"))
                    push_enabled = bool(resp.get("push_enabled"))
                    error = None if ready else (resp.get("listener_error") or resp.get("error"))
                    return {"ready": ready, "push_enabled": push_enabled, "error": error}
            except Exception as exc:
                return {"ready": False, "push_enabled": False, "error": str(exc)}
        for fn_name in ("receiver_status", "broker_status"):
            fn = getattr(broker_module, fn_name, None)
            if callable(fn):
                try:
                    sig = inspect.signature(fn)
                    result = fn(default_home) if len(sig.parameters) >= 1 else fn()
                    if isinstance(result, dict) and isinstance(result.get("ready"), bool):
                        return {
                            "ready": result["ready"],
                            "push_enabled": bool(result.get("push_enabled")),
                            "error": result.get("error"),
                        }
                except Exception as exc:
                    return {"ready": False, "push_enabled": False, "error": str(exc)}

    sock_path = store.broker_socket_path(default_home)
    try:
        st = sock_path.stat()
    except OSError:
        return {
            "ready": False,
            "push_enabled": False,
            "error": "Host broker is not running. Enable Wing Companion on the default profile.",
        }
    if not stat.S_ISSOCK(st.st_mode):
        return {
            "ready": False,
            "push_enabled": False,
            "error": "Host broker socket is unavailable.",
        }
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.25)
            sock.connect(str(sock_path))
        return {"ready": True, "push_enabled": False, "error": None}
    except OSError:
        return {
            "ready": False,
            "push_enabled": False,
            "error": "Host broker is not responding. Restart the default profile gateway.",
        }


def _build_host_snapshot(default_home: Path) -> tuple[Any, Any, dict[str, Any], dict[str, Any]]:
    try:
        store_handle, cas_version, raw_config = store.read_raw_config(default_home)
        base, rows = store.parse_a2a_settings(raw_config)
    except store.StoreError as exc:
        raise HTTPException(exc.status_code, str(exc)) from None

    env_map = store.load_default_env(default_home)
    cards = store.read_cards(default_home)
    native_agents = raw_config.get(store.A2A_AGENTS_KEY)
    native_map = native_agents if isinstance(native_agents, dict) else {}

    secrets_map: dict[str, str | None] = {}
    avatar_hashes: dict[str, str | None] = {}
    public_agents: list[dict[str, Any]] = []
    canonical_agents: list[dict[str, Any]] = []

    for row in rows:
        name = row["agent"]
        secret = store._resolve_peer_secret(name, native_map.get(name), env_map)
        secrets_map[name] = secret
        disk_avatar_hash = avatars.avatar_hash_for(name, default_home)
        appearance = dict(row["appearance"])
        if disk_avatar_hash:
            appearance["avatar_hash"] = disk_avatar_hash
        else:
            appearance.pop("avatar_hash", None)
        avatar_hashes[name] = disk_avatar_hash

        canonical_row: dict[str, Any] = {
            "agent": name,
            "url": row["url"],
            "allowed_profiles": list(row["allowed_profiles"]),
            "appearance": appearance,
        }
        canonical_agents.append(canonical_row)
        public_agents.append(
            {
                "agent": name,
                "url": row["url"],
                "has_secret": bool(secret),
                "allowed_profiles": list(row["allowed_profiles"]),
                "appearance": appearance,
                "card": cards.get(name),
            }
        )

    revision = store.compute_revision(
        cas_version,
        {"callback_base_url": base, "agents": canonical_agents},
        secrets_map,
        avatar_hashes,
        native_a2a=native_map,
    )
    host_view = {
        "revision": revision,
        "scope": "host",
        "profile": "default",
        "writable": True,
        "callback_base_url": base,
        "profiles": store.list_installed_profiles(default_home),
        "agents": public_agents,
    }
    return store_handle, cas_version, raw_config, host_view


def _filter_profile_view(host_view: dict[str, Any], profile: str) -> dict[str, Any]:
    allowed_agents = []
    for row in host_view["agents"]:
        if profile in row["allowed_profiles"]:
            allowed_agents.append(
                {
                    "agent": row["agent"],
                    "has_secret": row["has_secret"],
                    "allowed_profiles": [profile],
                    "appearance": row["appearance"],
                    "card": row["card"],
                }
            )
    return {
        "revision": host_view["revision"],
        "scope": "profile",
        "profile": profile,
        "writable": False,
        "receiver": host_view["receiver"],
        "agents": allowed_agents,
    }


def _stored_row(
    name: str,
    url: str,
    allowed_profiles: list[str],
    appearance: dict[str, str],
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "agent": name,
        "url": url,
        "allowed_profiles": allowed_profiles,
    }
    if appearance:
        item["appearance"] = appearance
    return item


@router.get("/config")
def get_config():
    default_home = store.default_hermes_home()
    with store.config_lock(default_home):
        _, _, _, host_view = _build_host_snapshot(default_home)
    host_view["receiver"] = _receiver_status(default_home)
    if store.is_default_profile():
        return host_view
    return _filter_profile_view(host_view, store.active_profile_name())


@router.put("/config")
def put_config(body: dict[str, Any]):
    _require_default_profile()
    _require(isinstance(body, dict), "Invalid configuration payload.")
    default_home = store.default_hermes_home()

    with store.config_lock(default_home):
        store_handle, cas_version, raw_config, previous = _build_host_snapshot(default_home)
        _require(
            body.get("revision") == previous["revision"],
            "Settings changed. Reload before saving.",
        )

        base = body.get("callback_base_url", "")
        rows = body.get("agents")
        _require(isinstance(base, str) and isinstance(rows, list), "Invalid agent settings.")
        base = base.strip()
        if base:
            try:
                store.validate_origin(base, agent=False)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None

        prev_by_name = {row["agent"]: row for row in previous["agents"]}
        seen_vars: set[str] = set()
        env_writes: dict[str, str] = {}
        env_removals: set[str] = set()
        token_written: set[str] = set()
        has_secret_map: dict[str, bool] = {}
        stored_agents: list[dict[str, Any]] = []
        keep_names: set[str] = set()

        for row in rows:
            _require(isinstance(row, dict), "Incomplete agent settings.")
            _require(
                set(row).issubset(_INPUT_AGENT_FIELDS) and {"agent", "url"}.issubset(row),
                "Incomplete agent settings.",
            )
            token = row.get("token", "")
            clear_token = row.get("clear_token", False)
            _require(isinstance(token, str), "Enter a valid bearer token.")
            _require(isinstance(clear_token, bool), "Invalid clear_token flag.")
            token = token.strip()
            try:
                name = store.validate_agent_name(row["agent"])
                env_key = store.env_var_for_agent(name)
                url = store.validate_agent_url(row["url"])
                allowed_profiles = store.validate_allowed_profiles(row.get("allowed_profiles"))
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None

            _require(
                env_key not in seen_vars,
                "Choose distinct agent names for separate secrets.",
            )
            seen_vars.add(env_key)
            keep_names.add(name)

            prev = prev_by_name.get(name)
            if token:
                try:
                    store.validate_token(token)
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from None
                env_writes[env_key] = token
                token_written.add(name)
                has_secret_map[name] = True
            elif clear_token:
                env_removals.add(env_key)
                has_secret_map[name] = False
            elif prev is not None and prev["has_secret"]:
                _require(
                    prev["url"] == url,
                    "Enter a fresh bearer token (or clear the saved token) when changing an agent's URL.",
                )
                has_secret_map[name] = True
            else:
                has_secret_map[name] = False

            if "appearance" in row and row["appearance"] is not None:
                try:
                    appearance = store.validate_appearance(row["appearance"])
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from None
            elif prev is not None:
                appearance = dict(prev["appearance"])
            else:
                appearance = {}

            disk_avatar_hash = avatars.avatar_hash_for(name, default_home)
            if disk_avatar_hash:
                appearance["avatar_hash"] = disk_avatar_hash
            else:
                appearance.pop("avatar_hash", None)

            stored_agents.append(_stored_row(name, url, allowed_profiles, appearance))

        removed_names = set(prev_by_name) - keep_names
        for removed in removed_names:
            removed_env_key = store.env_var_for_agent(removed)
            if removed_env_key not in seen_vars and removed_env_key not in env_writes:
                env_removals.add(removed_env_key)

        cards = store.read_cards(default_home)
        native_a2a = store.build_native_a2a_agents(
            stored_agents,
            has_secret_map=has_secret_map,
            existing_native=raw_config.get(store.A2A_AGENTS_KEY),
            cards=cards,
            token_written=token_written,
        )
        changes: dict[str, Any] = {
            f"{store.A2A_SETTINGS}.callback_base_url": base,
            f"{store.A2A_SETTINGS}.agents": stored_agents,
            store.A2A_AGENTS_KEY: native_a2a,
        }
        if any("default" in row["allowed_profiles"] for row in stored_agents):
            try:
                toolsets = store.section(raw_config, "platform_toolsets")
            except store.StoreError as exc:
                raise HTTPException(exc.status_code, str(exc)) from None
            cli = toolsets.get("cli", ["hermes-cli"])
            _require(isinstance(cli, list), "Invalid local toolset list.")
            if store.A2A_TOOLSET not in cli:
                changes["platform_toolsets.cli"] = [*cli, store.A2A_TOOLSET]

        existing_native = raw_config.get(store.A2A_AGENTS_KEY)
        preserved_auth_refs: dict[str, str] = {}
        if isinstance(existing_native, dict):
            for agent_name, entry in existing_native.items():
                if not isinstance(entry, dict) or agent_name in token_written:
                    continue
                auth = entry.get("auth")
                if isinstance(auth, dict) and isinstance(auth.get("token"), str):
                    tok_ref = auth["token"].strip()
                    if store._ENV_REF_RE.fullmatch(tok_ref):
                        preserved_auth_refs[agent_name] = tok_ref

        try:
            store.persist_config_and_secrets(
                store_handle,
                cas_version,
                changes,
                env_writes,
                env_removals=env_removals,
                preserved_auth_refs=preserved_auth_refs,
                default_home=default_home,
            )
        except store.StoreError as exc:
            raise HTTPException(exc.status_code, str(exc)) from None

        if removed_names:
            store.prune_cards_unlocked(keep_names, default_home=default_home)
            for removed in removed_names:
                avatars.delete_avatar(removed, default_home=default_home)

        _, _, _, updated = _build_host_snapshot(default_home)
    updated["receiver"] = _receiver_status(default_home)
    return updated


def _run_discovery(disc: Any, url: str, token: str) -> dict[str, Any]:
    discover_card = getattr(disc, "discover_card", None)
    if callable(discover_card):
        sig = inspect.signature(discover_card)
        params = list(sig.parameters)
        kwargs = {"probe_polling": True} if "probe_polling" in sig.parameters else {}
        if params and params[0] in {"client", "http_client", "session"}:
            origin = disc.agent_origin(url)
            with disc.client(token) as http_client:
                result = discover_card(http_client, origin, **kwargs)
        elif (
            len(params) >= 2
            and params[0] in {"url", "origin"}
            and params[1]
            in {
                "token",
                "bearer",
                "secret",
            }
        ):
            result = discover_card(url, token, **kwargs)
        elif hasattr(disc, "agent_origin") and hasattr(disc, "client"):
            origin = disc.agent_origin(url)
            with disc.client(token) as http_client:
                result = discover_card(http_client, origin, **kwargs)
        else:
            result = discover_card(url, token, **kwargs)
        if isinstance(result, dict):
            return result
        if isinstance(result, tuple):
            for item in result:
                if isinstance(item, dict):
                    return item
        return {}

    origin = disc.agent_origin(url)
    with disc.client(token) as http_client:
        disc.discover(http_client, origin)
    return {}


@router.post("/agents/test")
def test_agent_connection(body: dict[str, Any]):
    global discovery
    _require_default_profile()
    _require(isinstance(body, dict), "Invalid test request.")
    name = body.get("agent")
    url = body.get("url")
    token = body.get("token", "")
    _require(isinstance(token, str), "Enter a valid bearer token.")
    token = token.strip()
    try:
        name = store.validate_agent_name(name)
        url = store.validate_agent_url(url)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None

    default_home = store.default_hermes_home()
    with store.config_lock(default_home):
        _, _, raw_config, host_view = _build_host_snapshot(default_home)
        saved_row = next(
            (row for row in host_view["agents"] if row["agent"] == name and row["url"] == url),
            None,
        )
        saved_match = saved_row is not None
        if not token and saved_row is not None and saved_row["has_secret"]:
            env_map = store.load_default_env(default_home)
            native_map = raw_config.get(store.A2A_AGENTS_KEY)
            native_entry = native_map.get(name) if isinstance(native_map, dict) else None
            token = store._resolve_peer_secret(name, native_entry, env_map) or ""

    if token:
        try:
            store.validate_token(token)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    if discovery is None:
        discovery = _import_sibling("discovery", optional=True)
    if discovery is None:
        raise HTTPException(503, "A2A discovery module is unavailable.")

    discovery_error = getattr(discovery, "DiscoveryError", Exception)
    try:
        raw_card = _run_discovery(discovery, url, token)
    except discovery_error as exc:
        message = str(exc)
        if token and token in message:
            message = "Connection test failed."
        return {"ok": False, "message": message}

    card_summary = store.normalize_card(raw_card)
    if token and token in json.dumps(card_summary, ensure_ascii=False):
        return {
            "ok": False,
            "message": "Agent Card echoed credential material and was rejected.",
        }
    if saved_match:
        card_summary = store.save_card(name, card_summary, default_home=default_home)

    proto = card_summary.get("protocol_version") or "1.0"
    push_ok = card_summary.get("push_notifications") is True
    poll_ok = card_summary.get("polling_supported")
    if push_ok:
        mode_label = "Push supported"
    elif poll_ok is False:
        mode_label = "Sync only (no push or polling)"
    else:
        mode_label = "Polling mode"
    return {
        "ok": True,
        "message": f"Connected (A2A {proto} · {mode_label}).",
        "card": card_summary,
    }


@router.post("/agents/{agent}/rename")
def rename_agent(agent: str, body: dict[str, Any]):
    """Atomically rename a configured remote agent, migrating secret, card, avatar, and ledger."""
    global ledger_module
    _require_default_profile()
    _require(isinstance(body, dict), "Invalid rename payload.")
    try:
        old_name = store.validate_agent_name(agent)
        new_name = store.validate_agent_name(body.get("new_name"))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None

    _require(new_name != old_name, "Choose a different remote agent name.")
    default_home = store.default_hermes_home()

    with store.config_lock(default_home):
        store_handle, cas_version, raw_config, previous = _build_host_snapshot(default_home)
        _require(
            body.get("revision") == previous["revision"],
            "Settings changed. Reload before saving.",
        )

        prev_by_name = {row["agent"]: row for row in previous["agents"]}
        if old_name not in prev_by_name:
            raise HTTPException(404, f"Unknown remote agent '{old_name}'.")
        _require(new_name not in prev_by_name, f"Remote agent '{new_name}' already exists.")

        old_env_key = store.env_var_for_agent(old_name)
        new_env_key = store.env_var_for_agent(new_name)
        other_env_keys = {
            store.env_var_for_agent(name) for name in prev_by_name if name != old_name
        }
        _require(
            new_env_key not in other_env_keys,
            "Choose a distinct agent name for separate secrets.",
        )

        existing_native = raw_config.get(store.A2A_AGENTS_KEY)
        native_map = dict(existing_native) if isinstance(existing_native, dict) else {}
        env_map = store.load_default_env(default_home)
        old_native_entry = (
            dict(native_map[old_name]) if isinstance(native_map.get(old_name), dict) else None
        )

        env_writes: dict[str, str] = {}
        env_removals: set[str] = set()
        token_written: set[str] = set()
        preserved_auth_refs: dict[str, str] = {}

        # Preserve pre-existing native auth refs for unchanged peers.
        for agent_name, entry in native_map.items():
            if agent_name == old_name or not isinstance(entry, dict):
                continue
            auth = entry.get("auth")
            if isinstance(auth, dict) and isinstance(auth.get("token"), str):
                tok_ref = auth["token"].strip()
                if store._ENV_REF_RE.fullmatch(tok_ref):
                    preserved_auth_refs[agent_name] = tok_ref

        # Migrate the renamed agent's auth cleanly.
        target_row = prev_by_name[old_name]
        old_auth = (
            dict(old_native_entry["auth"])
            if isinstance(old_native_entry, dict) and isinstance(old_native_entry.get("auth"), dict)
            else None
        )
        old_auth_token = (
            old_auth.get("token", "").strip()
            if isinstance(old_auth, dict) and isinstance(old_auth.get("token"), str)
            else ""
        )
        expected_old_ref = "${" + old_env_key + "}"
        has_custom_native_ref = bool(
            old_auth_token
            and old_auth_token != expected_old_ref
            and store._ENV_REF_RE.fullmatch(old_auth_token)
        )
        if target_row["has_secret"]:
            if has_custom_native_ref:
                preserved_auth_refs[new_name] = old_auth_token
            else:
                resolved = store._resolve_peer_secret(old_name, old_native_entry, env_map)
                if resolved:
                    if new_env_key != old_env_key or new_env_key not in env_map:
                        env_writes[new_env_key] = resolved
                    if new_env_key != old_env_key:
                        env_removals.add(old_env_key)
                    token_written.add(new_name)

        # Build updated stored_agents and native a2a_agents with old_name -> new_name.
        stored_agents: list[dict[str, Any]] = []
        has_secret_map: dict[str, bool] = {}
        renamed_native_prior = dict(native_map)
        if old_native_entry is not None:
            renamed_native_prior.pop(old_name, None)
            renamed_native_prior[new_name] = old_native_entry

        for row in previous["agents"]:
            name = new_name if row["agent"] == old_name else row["agent"]
            appearance = dict(row["appearance"])
            stored_agents.append(
                _stored_row(name, row["url"], list(row["allowed_profiles"]), appearance)
            )
            has_secret_map[name] = bool(row["has_secret"])

        cards = store.read_cards(default_home)
        if old_name in cards:
            cards[new_name] = cards.pop(old_name)

        native_a2a = store.build_native_a2a_agents(
            stored_agents,
            has_secret_map=has_secret_map,
            existing_native=renamed_native_prior,
            cards=cards,
            token_written=token_written,
        )
        changes: dict[str, Any] = {
            f"{store.A2A_SETTINGS}.callback_base_url": previous["callback_base_url"],
            f"{store.A2A_SETTINGS}.agents": stored_agents,
            store.A2A_AGENTS_KEY: native_a2a,
        }
        try:
            store.persist_config_and_secrets(
                store_handle,
                cas_version,
                changes,
                env_writes,
                env_removals=env_removals,
                preserved_auth_refs=preserved_auth_refs,
                default_home=default_home,
            )
        except store.StoreError as exc:
            raise HTTPException(exc.status_code, str(exc)) from None

        store.rename_card_unlocked(old_name, new_name, default_home=default_home)
        avatars.rename_avatar(old_name, new_name, default_home=default_home)

        data_dir = store.a2a_data_dir(default_home)
        if (data_dir / "tasks.sqlite3").is_file():
            if ledger_module is None:
                ledger_module = _import_sibling("ledger", optional=True)
            if ledger_module is not None and hasattr(ledger_module, "Ledger"):
                try:
                    ledger_module.Ledger(data_dir).rename_agent(old_name, new_name)
                except Exception:
                    pass

        _, _, _, updated = _build_host_snapshot(default_home)
    updated["receiver"] = _receiver_status(default_home)
    updated["agent"] = new_name
    return updated


def _sanitize_request_row(row: Any) -> dict[str, Any]:
    mapping = dict(row) if not isinstance(row, dict) else dict(row)
    cleaned: dict[str, Any] = {}
    for key, value in mapping.items():
        if key in ("report_hash", "artifacts_json") or isinstance(value, (bytes, bytearray)):
            continue
        cleaned[key] = value
    return cleaned


def _query_requests_fallback(
    data_dir: Path,
    *,
    origin_profile: str | None,
    session_id: str | None,
    agent: str | None,
    active_only: bool,
    limit: int,
) -> list[dict[str, Any]]:
    db_path = data_dir / "tasks.sqlite3"
    if not db_path.is_file():
        return []
    clauses: list[str] = []
    params: list[Any] = []
    with contextlib.closing(sqlite3.connect(db_path, timeout=2)) as conn:
        conn.row_factory = sqlite3.Row
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(requests)").fetchall()}
        if not cols:
            return []
        status_col = "delivery_status" if "delivery_status" in cols else "status"
        if origin_profile is not None and "origin_profile" in cols:
            clauses.append("origin_profile = ?")
            params.append(origin_profile)
        if session_id is not None and "session" in cols:
            clauses.append("session = ?")
            params.append(session_id)
        if agent is not None and "agent" in cols:
            clauses.append("agent = ?")
            params.append(agent)
        if active_only:
            if "report_outcome" in cols and "superseded_by" in cols:
                clauses.append(
                    f"({status_col} IN ('uncertain', 'accepted', 'pending') OR "
                    f"({status_col} = 'delivered' AND report_outcome = 'needs_input' "
                    "AND (superseded_by IS NULL OR superseded_by = '')))"
                )
            else:
                clauses.append(f"{status_col} IN ('uncertain', 'accepted', 'pending')")

        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        order_col = "updated_at DESC, rowid DESC" if "updated_at" in cols else "rowid DESC"
        rows = conn.execute(
            f"SELECT * FROM requests{where_sql} ORDER BY {order_col} LIMIT ?",
            [*params, limit],
        ).fetchall()
    return [_sanitize_request_row(row) for row in rows]


@router.get("/requests")
def get_requests(
    origin_profile: str | None = None,
    session_id: str | None = None,
    agent: str | None = None,
    active_only: bool = False,
    limit: int = Query(50, ge=1, le=200),
):
    global ledger_module
    default_home = store.default_hermes_home()
    is_default = store.is_default_profile()
    active_profile = "default" if is_default else store.active_profile_name()

    allowed_agents: set[str] | None = None
    if not is_default:
        effective_origin_profile: str | None = active_profile
        with store.config_lock(default_home):
            _, _, _, host_view = _build_host_snapshot(default_home)
        allowed_agents = {
            row["agent"] for row in host_view["agents"] if active_profile in row["allowed_profiles"]
        }
    elif origin_profile is not None:
        try:
            effective_origin_profile = store.validate_profile_name(origin_profile)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
    else:
        effective_origin_profile = None

    if agent is not None:
        try:
            agent = store.validate_agent_name(agent)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        if allowed_agents is not None and agent not in allowed_agents:
            return {
                "scope": "profile",
                "profile": active_profile,
                "requests": [],
            }

    if allowed_agents is not None and not allowed_agents:
        return {
            "scope": "profile",
            "profile": active_profile,
            "requests": [],
        }

    data_dir = store.a2a_data_dir(default_home)
    if ledger_module is None:
        ledger_module = _import_sibling("ledger", optional=True)

    query_limit = limit if allowed_agents is None else max(limit * 4, 200)
    rows: list[dict[str, Any]]
    if ledger_module is not None and hasattr(ledger_module, "Ledger"):
        ledger = ledger_module.Ledger(data_dir)
        list_fn = getattr(ledger, "list_requests", None)
        if callable(list_fn):
            raw_rows = list_fn(
                origin_profile=effective_origin_profile,
                session_id=session_id,
                agent=agent,
                active_only=active_only,
                limit=query_limit,
            )
            rows = [_sanitize_request_row(row) for row in raw_rows]
        else:
            rows = _query_requests_fallback(
                data_dir,
                origin_profile=effective_origin_profile,
                session_id=session_id,
                agent=agent,
                active_only=active_only,
                limit=query_limit,
            )
    else:
        rows = _query_requests_fallback(
            data_dir,
            origin_profile=effective_origin_profile,
            session_id=session_id,
            agent=agent,
            active_only=active_only,
            limit=query_limit,
        )

    if allowed_agents is not None:
        rows = [row for row in rows if row.get("agent") in allowed_agents][:limit]

    return {
        "scope": "host" if is_default else "profile",
        "profile": active_profile,
        "requests": rows,
    }


@router.post("/requests/{request_id}/cancel")
def cancel_request(request_id: str):
    global broker_module, ledger_module
    cleaned_id = request_id.strip() if isinstance(request_id, str) else ""
    if not cleaned_id or len(cleaned_id) > 128:
        raise HTTPException(400, "Invalid request ID.")

    default_home = store.default_hermes_home()
    is_default = store.is_default_profile()
    scoped_profile = None if is_default else store.active_profile_name()

    if broker_module is None:
        broker_module = _import_sibling("broker", optional=True)
    if broker_module is not None and callable(getattr(broker_module, "call_broker", None)):
        resp = broker_module.call_broker(
            default_home,
            {
                "action": "cancel",
                "request_id": cleaned_id,
                "origin_profile": scoped_profile,
            },
            timeout=10.0,
        )
        if not resp.get("broker_unavailable"):
            if "error" in resp:
                raise HTTPException(409, str(resp["error"]))
            return {"request_id": cleaned_id, "status": "canceled"}

    if ledger_module is None:
        ledger_module = _import_sibling("ledger", optional=True)
    if ledger_module is None or not hasattr(ledger_module, "Ledger"):
        raise HTTPException(503, "Remote agent ledger is unavailable.")
    ledger = ledger_module.Ledger(store.a2a_data_dir(default_home))
    canceled = ledger.cancel(cleaned_id, origin_profile=scoped_profile)
    if canceled is None:
        raise HTTPException(409, "Active delegation not found or already finished.")
    return {"request_id": cleaned_id, "status": "canceled"}


@router.post("/requests/{request_id}/check")
def check_request(request_id: str, body: dict[str, Any] | None = None):
    global broker_module
    cleaned_id = request_id.strip() if isinstance(request_id, str) else ""
    if not cleaned_id or len(cleaned_id) > 128:
        raise HTTPException(400, "Invalid request ID.")
    resume_polling = bool(body.get("resume_polling")) if isinstance(body, dict) else False

    default_home = store.default_hermes_home()
    is_default = store.is_default_profile()
    scoped_profile = None if is_default else store.active_profile_name()

    if broker_module is None:
        broker_module = _import_sibling("broker", optional=True)
    if broker_module is None or not callable(getattr(broker_module, "call_broker", None)):
        raise HTTPException(503, "Remote agent host broker is unavailable.")

    resp = broker_module.call_broker(
        default_home,
        {
            "action": "check",
            "request_id": cleaned_id,
            "origin_profile": scoped_profile,
            "resume_polling": resume_polling,
        },
        timeout=20.0,
    )
    if resp.get("broker_unavailable"):
        raise HTTPException(503, str(resp.get("error") or "Host broker unavailable."))
    if "error" in resp and "delivery_status" not in resp:
        raise HTTPException(409, str(resp["error"]))
    return resp


@router.get("/agents/{agent}/avatar")
def get_agent_avatar(agent: str, request: Request):
    try:
        name = store.validate_agent_name(agent)
    except ValueError:
        raise HTTPException(404, "Avatar not found.") from None

    default_home = store.default_hermes_home()
    with store.config_lock(default_home):
        _, _, _, host_view = _build_host_snapshot(default_home)
        agent_row = next((row for row in host_view["agents"] if row["agent"] == name), None)
        if agent_row is None:
            raise HTTPException(404, "Avatar not found.")
        if not store.is_default_profile():
            profile = store.active_profile_name()
            if profile not in agent_row["allowed_profiles"]:
                raise HTTPException(404, "Avatar not found.")
        found = avatars.read_avatar(name, default_home)

    if found is None:
        raise HTTPException(404, "Avatar not found.")
    data, content_type, avatar_hash = found
    etag = f'"{avatar_hash}"'
    inm = request.headers.get("if-none-match", "").strip()
    if inm and inm.removeprefix("W/").strip('"') == avatar_hash:
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": "private, max-age=300"},
        )
    return Response(
        content=data,
        media_type=content_type,
        headers={"ETag": etag, "Cache-Control": "private, max-age=300"},
    )


def _extract_avatar_upload(raw_body: bytes, header_ct: str | None) -> tuple[bytes, str | None]:
    media = avatars.normalize_content_type(header_ct)
    if media == "application/json":
        if len(raw_body) > _MAX_AVATAR_JSON_BYTES:
            raise HTTPException(413, "Avatar upload exceeds 45 KB limit.")
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise HTTPException(400, "Invalid JSON avatar payload.") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("data_base64"), str):
            raise HTTPException(400, "Supply data_base64 for JSON avatar uploads.")
        expected_ct = payload.get("content_type")
        if expected_ct is not None and not isinstance(expected_ct, str):
            raise HTTPException(400, "Invalid content_type.")
        try:
            image_bytes = base64.b64decode(payload["data_base64"], validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(400, "Invalid base64 avatar image.") from None
        if len(image_bytes) > avatars.MAX_AVATAR_BYTES:
            raise HTTPException(413, "Avatar image must be at most 45 KB.")
        return image_bytes, expected_ct

    if len(raw_body) > avatars.MAX_AVATAR_BYTES:
        raise HTTPException(413, "Avatar image must be at most 45 KB.")
    return raw_body, media


def _update_agent_avatar_hash_in_config(
    default_home: Path,
    store_handle: Any,
    cas_version: Any,
    host_view: dict[str, Any],
    agent_name: str,
    new_hash: str | None,
) -> dict[str, Any]:
    stored_agents: list[dict[str, Any]] = []
    for row in host_view["agents"]:
        appearance = dict(row["appearance"])
        if row["agent"] == agent_name:
            if new_hash:
                appearance["avatar_hash"] = new_hash
            else:
                appearance.pop("avatar_hash", None)
        stored_agents.append(
            _stored_row(row["agent"], row["url"], list(row["allowed_profiles"]), appearance)
        )
    changes = {
        f"{store.A2A_SETTINGS}.callback_base_url": host_view["callback_base_url"],
        f"{store.A2A_SETTINGS}.agents": stored_agents,
    }
    store.persist_config_and_secrets(
        store_handle,
        cas_version,
        changes,
        {},
        default_home=default_home,
    )
    _, _, _, updated = _build_host_snapshot(default_home)
    return updated


@router.put("/agents/{agent}/avatar")
async def put_agent_avatar(agent: str, request: Request, revision: str | None = None):
    _require_default_profile()
    try:
        name = store.validate_agent_name(agent)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None

    raw_body = await request.body()
    expected_revision = revision or request.headers.get("if-match")
    if expected_revision:
        expected_revision = expected_revision.strip().strip('"')
    elif (request.headers.get("content-type") or "").lower().startswith("application/json"):
        with contextlib.suppress(Exception):
            parsed_json = json.loads(raw_body.decode("utf-8"))
            if isinstance(parsed_json, dict) and isinstance(parsed_json.get("revision"), str):
                expected_revision = parsed_json["revision"].strip()

    image_bytes, expected_ct = _extract_avatar_upload(raw_body, request.headers.get("content-type"))
    try:
        avatars.detect_image_type(image_bytes)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None

    default_home = store.default_hermes_home()
    with store.config_lock(default_home):
        store_handle, cas_version, _, host_view = _build_host_snapshot(default_home)
        if expected_revision is not None:
            _require(
                expected_revision == host_view["revision"],
                "Settings changed. Reload before saving.",
            )
        if not any(row["agent"] == name for row in host_view["agents"]):
            raise HTTPException(404, "Unknown remote agent.")

        previous_avatar = avatars.read_avatar(name, default_home)
        try:
            saved = avatars.save_avatar(
                name,
                image_bytes,
                expected_content_type=expected_ct,
                default_home=default_home,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

        try:
            updated = _update_agent_avatar_hash_in_config(
                default_home,
                store_handle,
                cas_version,
                host_view,
                name,
                str(saved["avatar_hash"]),
            )
        except store.StoreError as exc:
            with contextlib.suppress(Exception):
                if previous_avatar is not None:
                    avatars.save_avatar(
                        name,
                        previous_avatar[0],
                        expected_content_type=previous_avatar[1],
                        default_home=default_home,
                    )
                else:
                    avatars.delete_avatar(name, default_home=default_home)
            raise HTTPException(exc.status_code, str(exc)) from None

    return {
        "avatar_hash": saved["avatar_hash"],
        "content_type": saved["content_type"],
        "bytes": saved["bytes"],
        "revision": updated["revision"],
    }


@router.delete("/agents/{agent}/avatar")
def delete_agent_avatar(agent: str, request: Request, revision: str | None = None):
    _require_default_profile()
    try:
        name = store.validate_agent_name(agent)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None

    expected_revision = revision or request.headers.get("if-match")
    if expected_revision:
        expected_revision = expected_revision.strip().strip('"')

    default_home = store.default_hermes_home()
    with store.config_lock(default_home):
        store_handle, cas_version, _, host_view = _build_host_snapshot(default_home)
        if expected_revision is not None:
            _require(
                expected_revision == host_view["revision"],
                "Settings changed. Reload before saving.",
            )
        if not any(row["agent"] == name for row in host_view["agents"]):
            raise HTTPException(404, "Unknown remote agent.")

        previous_avatar = avatars.read_avatar(name, default_home)
        avatars.delete_avatar(name, default_home=default_home)
        try:
            updated = _update_agent_avatar_hash_in_config(
                default_home,
                store_handle,
                cas_version,
                host_view,
                name,
                None,
            )
        except store.StoreError as exc:
            with contextlib.suppress(Exception):
                if previous_avatar is not None:
                    avatars.save_avatar(
                        name,
                        previous_avatar[0],
                        expected_content_type=previous_avatar[1],
                        default_home=default_home,
                    )
            raise HTTPException(exc.status_code, str(exc)) from None

    return {"revision": updated["revision"]}
