"""Host-scoped A2A configuration, secrets, profile discovery, and Agent Card store.

Unifies Wing Companion's Remote Agents metadata (``plugins.entries.wing.settings.a2a``)
with Hermes's native A2A peer registry (``a2a_agents`` in ``config.yaml``).
Raw bearer tokens are stored strictly in the default profile's ``.env`` under a
deterministic ``<AGENT>_A2A_BEARER`` variable derived from the validated agent name.
Untrusted Agent Card text and user-supplied ``${VAR}`` placeholders are never written
into ``config.yaml``.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import threading
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

try:
    from ruamel.yaml import YAML as _RuamelYAML
    from ruamel.yaml import YAMLError as _RuamelYAMLError
except ImportError:
    _RuamelYAML = None
    _RuamelYAMLError = None

try:
    import yaml as _pyyaml
except ImportError:
    _pyyaml = None


def _yaml_safe_load(text: str) -> Any:
    if _RuamelYAML is not None:
        loader = _RuamelYAML(typ="safe")
        return loader.load(text)
    if _pyyaml is not None:
        return _pyyaml.safe_load(text)
    raise StoreError("No YAML parser available (install ruamel.yaml or PyYAML).")


def _yaml_error_types() -> tuple[type[BaseException], ...]:
    types: list[type[BaseException]] = [OSError, ValueError]
    if _RuamelYAMLError is not None:
        types.append(_RuamelYAMLError)
    if _pyyaml is not None:
        types.append(_pyyaml.YAMLError)
    return tuple(types)


PLUGIN = "wing"
A2A_SETTINGS = f"plugins.entries.{PLUGIN}.settings.a2a"
A2A_AGENTS_KEY = "a2a_agents"
A2A_TOOLSET = "wing_a2a"
DEFAULT_TIMEOUT = 300

_SAFE_NAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
_ORIGIN_RE = re.compile(r"https?://(?:[A-Za-z0-9._-]+|\[[0-9a-fA-F:]+\])(?::\d+)?")
_ENV_KEY_RE = re.compile(r"[A-Z_][A-Z0-9_]*")
_ENV_REF_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")
_SHAPE_RE = re.compile(r"[a-z0-9_-]{1,32}")
_COLOR_RE = re.compile(r"[a-z0-9_#-]{1,32}")
_HASH_RE = re.compile(r"[0-9a-f]{64}")
_FORBIDDEN_TOKEN_CHARS_RE = re.compile(r"[\s\x00-\x1f\x7f]")

_PROCESS_LOCK = threading.Lock()


class StoreError(ValueError):
    """Base error for A2A configuration store failures."""

    def __init__(self, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


class ConfigVersionConflictError(StoreError):
    """Raised when a compare-and-swap config revision check fails."""


def default_hermes_home() -> Path:
    """Return the default Hermes root directory."""
    try:
        from hermes_constants import get_default_hermes_root

        return Path(get_default_hermes_root()).expanduser()
    except ImportError:
        env = os.environ.get("HERMES_HOME")
        path = Path(env).expanduser() if env else Path.home() / ".hermes"
        if (
            path.parent.name == "profiles"
            and path.name != "default"
            and _SAFE_NAME_RE.fullmatch(path.name)
        ):
            return path.parent.parent
        return path


def active_hermes_home() -> Path:
    """Return the active Hermes profile home directory."""
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home()).expanduser()
    except ImportError:
        env = os.environ.get("HERMES_HOME")
        return Path(env).expanduser() if env else Path.home() / ".hermes"


def is_default_profile() -> bool:
    """Return True when the active Hermes home is the default profile."""
    return active_hermes_home().resolve() == default_hermes_home().resolve()


def active_profile_name() -> str:
    """Return 'default' on the default profile, else derive profile name from profiles/<name>."""
    active = active_hermes_home().resolve()
    default = default_hermes_home().resolve()
    if active == default:
        return "default"
    profiles_root = (default / "profiles").resolve()
    try:
        rel = active.relative_to(profiles_root)
        if (
            len(rel.parts) == 1
            and rel.parts[0] != "default"
            and _SAFE_NAME_RE.fullmatch(rel.parts[0])
        ):
            return rel.parts[0]
    except ValueError:
        pass
    if (
        active.parent.name == "profiles"
        and active.name != "default"
        and _SAFE_NAME_RE.fullmatch(active.name)
    ):
        return active.name
    return active.name if active.name and active.name != "default" else "unknown"


def a2a_data_dir(default_home: Path | None = None) -> Path:
    """Return the host-scoped Wing A2A data directory under the default Hermes home."""
    base = (default_home or default_hermes_home()).expanduser()
    return base / "plugin-data" / PLUGIN / "a2a"


def validate_profile_name(profile_name: str) -> str:
    """Validate a Hermes profile name ('default' or a safe profile directory name)."""
    if not isinstance(profile_name, str) or not profile_name:
        raise ValueError("Invalid profile name.")
    if profile_name == "default":
        return "default"
    if not _SAFE_NAME_RE.fullmatch(profile_name):
        raise ValueError("Invalid profile name.")
    return profile_name


def resolve_profile_home(profile_name: str, default_home: Path | None = None) -> Path:
    """Resolve a validated profile name to its Hermes home directory."""
    name = validate_profile_name(profile_name)
    base = (default_home or default_hermes_home()).expanduser()
    if name == "default":
        return base
    return base / "profiles" / name


def broker_socket_path(default_home: Path | None = None) -> Path:
    """Return the Host broker Unix domain socket path."""
    return a2a_data_dir(default_home) / "broker.sock"


def broker_lock_path(default_home: Path | None = None) -> Path:
    """Return the Host broker exclusive lockfile path."""
    return a2a_data_dir(default_home) / "broker.lock"


def config_lock_path(default_home: Path | None = None) -> Path:
    """Return the cross-process lockfile path for A2A config, secret, card, and avatar updates."""
    return a2a_data_dir(default_home) / "config.lock"


def cards_path(default_home: Path | None = None) -> Path:
    """Return the path to the untrusted cached Agent Card metadata file."""
    return a2a_data_dir(default_home) / "cards.json"


def validate_agent_name(name: str) -> str:
    """Validate a remote agent identifier."""
    if not isinstance(name, str) or not _SAFE_NAME_RE.fullmatch(name):
        raise ValueError("Invalid agent name.")
    return name


def env_var_for_agent(agent: str) -> str:
    """Derive the deterministic .env variable name for an agent's bearer token."""
    name = validate_agent_name(agent)
    slug = re.sub(r"[.-]", "_", name.upper())
    return ("_" if slug[0].isdigit() else "") + slug + "_A2A_BEARER"


def validate_agent_url(value: str) -> str:
    """Validate an A2A agent base URL (http/https, optional path, no userinfo/query/fragment)."""
    message = "Enter a valid HTTP or HTTPS agent URL without credentials, query, or fragment."
    if not isinstance(value, str):
        raise ValueError(message)
    cleaned = value.strip().rstrip("/")
    if not cleaned or not cleaned.isprintable() or re.search(r"[\s\\#\?\x00-\x1f]", cleaned):
        raise ValueError(message)
    if "${" in cleaned:
        raise ValueError(message)
    try:
        url = urlsplit(cleaned)
        port = url.port
    except ValueError:
        raise ValueError(message) from None
    if (
        url.scheme.lower() not in ("http", "https")
        or not url.hostname
        or port == 0
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or url.netloc.endswith(":")
    ):
        raise ValueError(message)
    return urlunsplit((url.scheme.lower(), url.netloc, url.path.rstrip("/"), "", ""))


def validate_origin(value: str, *, agent: bool = False) -> str:
    """Validate a callback base URL (origin only) or an A2A agent URL (path allowed)."""
    if agent:
        return validate_agent_url(value)
    message = "Enter an HTTP or HTTPS callback base URL without a path or trailing slash."
    if not isinstance(value, str) or not _ORIGIN_RE.fullmatch(value):
        raise ValueError(message)
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        raise ValueError(message) from None
    if port == 0:
        raise ValueError(message)
    return value


def validate_token(token: str) -> str:
    """Validate a bearer token (non-empty, bounded, no whitespace or control characters)."""
    if (
        not isinstance(token, str)
        or not (1 <= len(token) <= 512)
        or _FORBIDDEN_TOKEN_CHARS_RE.search(token)
        or "${" in token
    ):
        raise ValueError("Enter a valid bearer token (1–512 characters without whitespace).")
    return token


def validate_allowed_profiles(profiles: Any) -> list[str]:
    """Validate and deduplicate an agent's allowed_profiles list (defaulting omitted to default)."""
    if profiles is None:
        return ["default"]
    if not isinstance(profiles, list):
        raise ValueError("allowed_profiles must be a list of profile names.")
    seen: set[str] = set()
    normalized: list[str] = []
    for item in profiles:
        name = validate_profile_name(item)
        if name not in seen:
            seen.add(name)
            normalized.append(name)
    return normalized


def validate_appearance(appearance: Any) -> dict[str, str]:
    """Validate optional agent appearance metadata (shape, color, avatar_hash)."""
    if appearance is None:
        return {}
    if not isinstance(appearance, dict):
        raise ValueError("Invalid appearance settings.")
    allowed_keys = {"shape", "color", "avatar_hash"}
    if not set(appearance).issubset(allowed_keys):
        raise ValueError("Invalid appearance settings.")
    cleaned: dict[str, str] = {}
    if "shape" in appearance and appearance["shape"] not in (None, ""):
        shape = appearance["shape"]
        if not isinstance(shape, str) or not _SHAPE_RE.fullmatch(shape):
            raise ValueError("Invalid appearance shape.")
        cleaned["shape"] = shape
    if "color" in appearance and appearance["color"] not in (None, ""):
        color = appearance["color"]
        if not isinstance(color, str) or not _COLOR_RE.fullmatch(color):
            raise ValueError("Invalid appearance color.")
        cleaned["color"] = color
    if "avatar_hash" in appearance and appearance["avatar_hash"] not in (None, ""):
        digest = appearance["avatar_hash"]
        if not isinstance(digest, str) or not _HASH_RE.fullmatch(digest):
            raise ValueError("Invalid avatar hash.")
        cleaned["avatar_hash"] = digest
    return cleaned


def contains_env_placeholder(value: Any) -> bool:
    """Return True if any nested string contains '${' (expandable by Hermes config)."""
    if isinstance(value, str):
        return "${" in value
    if isinstance(value, dict):
        return any(
            contains_env_placeholder(k) or contains_env_placeholder(v) for k, v in value.items()
        )
    if isinstance(value, list):
        return any(contains_env_placeholder(item) for item in value)
    return False


@contextlib.contextmanager
def config_lock(default_home: Path | None = None):
    """Acquire an exclusive thread + cross-process flock on <a2a_data_dir>/config.lock."""
    data_dir = a2a_data_dir(default_home)
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_file = data_dir / "config.lock"
    with _PROCESS_LOCK:
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _parse_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        result[key] = val
    return result


def _write_env_file_value(path: Path, key: str, value: str | None) -> None:
    if not _ENV_KEY_RE.fullmatch(key):
        raise ValueError("Invalid environment variable name.")
    if value is not None and any(ch in value for ch in ("\r", "\n", "\x00")):
        raise ValueError("Invalid environment variable value.")
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    out: list[str] = []
    replaced = False
    for line in lines:
        stripped = line.strip()
        candidate = stripped[7:].lstrip() if stripped.startswith("export ") else stripped
        if "=" in candidate and candidate.split("=", 1)[0].strip() == key:
            if value is not None and not replaced:
                out.append(f"{key}={value}")
                replaced = True
            continue
        out.append(line)
    if value is not None and not replaced:
        out.append(f"{key}={value}")
    content = ("\n".join(out) + "\n") if out else ""
    _atomic_write_text(path, content, mode=0o600)


def _use_hermes_active_backend(home: Path) -> bool:
    try:
        from hermes_cli import config as _hermes  # noqa: F401
    except ImportError:
        return False
    return home.resolve() == active_hermes_home().resolve()


def load_default_env(default_home: Path | None = None) -> dict[str, str]:
    """Read key/value pairs strictly from the default profile's .env file."""
    home = (default_home or default_hermes_home()).expanduser()
    if _use_hermes_active_backend(home):
        from hermes_cli import config as hermes

        data = hermes.load_env()
        return dict(data) if isinstance(data, dict) else {}
    return _parse_env_file(home / ".env")


def _file_cas_version(config_path: Path) -> str:
    if not config_path.is_file():
        return "missing"
    raw = config_path.read_bytes()
    return hashlib.sha256(raw).hexdigest()


def read_raw_config(default_home: Path | None = None) -> tuple[Any, Any, dict[str, Any]]:
    """Read default profile's raw config.yaml without ${VAR} expansion.

    Returns ``(store_handle_or_None, cas_version, raw_config_dict)``.
    """
    home = (default_home or default_hermes_home()).expanduser()
    if _use_hermes_active_backend(home):
        from hermes_cli.config import ConfigStore

        store = ConfigStore.active()
        version = store.cas_version()
        config = store.read("raw", on_error="raise")
        if config is None:
            config = {}
        if not isinstance(config, dict):
            raise StoreError("Invalid Hermes configuration.")
        return store, version, config

    try:
        from hermes_cli.config import ConfigStore

        for_home = getattr(ConfigStore, "for_home", None)
        if callable(for_home):
            store = for_home(home)
            version = store.cas_version()
            config = store.read("raw", on_error="raise")
            if config is None:
                config = {}
            if not isinstance(config, dict):
                raise StoreError("Invalid Hermes configuration.")
            return store, version, config
    except ImportError:
        pass
    except Exception as exc:
        raise StoreError(f"Could not read config.yaml: {exc}") from None

    config_path = home / "config.yaml"
    version = _file_cas_version(config_path)
    if not config_path.is_file():
        return None, version, {}
    try:
        loaded = _yaml_safe_load(config_path.read_text(encoding="utf-8"))
    except _yaml_error_types() as exc:
        raise StoreError(f"Could not read config.yaml: {exc}") from None
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict):
        raise StoreError("Invalid Hermes configuration.")
    return None, version, loaded


def _set_dotted_key(mapping: dict[str, Any], dotted_key: str, value: Any) -> None:
    parts = dotted_key.split(".")
    cursor: Any = mapping
    for part in parts[:-1]:
        existing = cursor.get(part)
        if existing is None:
            existing = {}
            cursor[part] = existing
        elif not isinstance(existing, dict):
            raise StoreError(f"Invalid {dotted_key} settings.")
        cursor = existing
    cursor[parts[-1]] = value


def _patch_config_fallback(
    home: Path,
    changes: dict[str, Any],
    expected_version: Any,
) -> None:
    config_path = home / "config.yaml"
    current_version = _file_cas_version(config_path)
    if current_version != expected_version:
        raise ConfigVersionConflictError("Settings changed. Reload before saving.")
    if _RuamelYAML is not None:
        ryaml = _RuamelYAML()
        ryaml.preserve_quotes = True
        if config_path.is_file():
            doc = ryaml.load(config_path.read_text(encoding="utf-8"))
        else:
            doc = {}
        if doc is None:
            doc = {}
        if not isinstance(doc, dict):
            raise StoreError("Invalid Hermes configuration.")
        for key, value in changes.items():
            _set_dotted_key(doc, key, value)
        buf = StringIO()
        ryaml.dump(doc, buf)
        serialized = buf.getvalue()
    elif _pyyaml is not None:
        doc = (
            _pyyaml.safe_load(config_path.read_text(encoding="utf-8"))
            if config_path.is_file()
            else {}
        )
        if doc is None:
            doc = {}
        for key, value in changes.items():
            _set_dotted_key(doc, key, value)
        serialized = _pyyaml.safe_dump(doc, sort_keys=False)
    else:
        raise StoreError("No YAML serializer available (install ruamel.yaml or PyYAML).")
    _atomic_write_text(config_path, serialized, mode=0o600)


def _validate_changes_env_safety(
    changes: dict[str, Any],
    *,
    preserved_auth_refs: dict[str, str] | None = None,
) -> None:
    """Allow only server-derived ``${<AGENT>_A2A_BEARER}`` or pre-existing native env refs
    inside ``a2a_agents.<name>.auth.token``; reject all other ``${...}`` placeholders."""
    preserved = preserved_auth_refs or {}
    for key, value in changes.items():
        if key == A2A_AGENTS_KEY and isinstance(value, dict):
            for agent_name, entry in value.items():
                if not isinstance(agent_name, str) or contains_env_placeholder(agent_name):
                    raise StoreError("Configuration must not contain expandable secret references.")
                if not isinstance(entry, dict):
                    continue
                expected_ref = "${" + env_var_for_agent(agent_name) + "}"
                preserved_ref = preserved.get(agent_name)
                for field, field_val in entry.items():
                    if field == "auth" and isinstance(field_val, dict):
                        for auth_k, auth_v in field_val.items():
                            if auth_k == "token" and (
                                auth_v == expected_ref
                                or (
                                    isinstance(preserved_ref, str)
                                    and auth_v == preserved_ref
                                    and _ENV_REF_RE.fullmatch(auth_v) is not None
                                )
                            ):
                                continue
                            if contains_env_placeholder(auth_k) or contains_env_placeholder(auth_v):
                                raise StoreError(
                                    "Configuration must not contain expandable secret references."
                                )
                    elif contains_env_placeholder(field) or contains_env_placeholder(field_val):
                        raise StoreError(
                            "Configuration must not contain expandable secret references."
                        )
        elif contains_env_placeholder(key) or contains_env_placeholder(value):
            raise StoreError("Configuration must not contain expandable secret references.")


def persist_config_and_secrets(
    store_handle: Any,
    expected_version: Any,
    changes: dict[str, Any],
    env_writes: dict[str, str],
    *,
    env_removals: set[str] | None = None,
    preserved_auth_refs: dict[str, str] | None = None,
    default_home: Path | None = None,
) -> None:
    """Persist .env secret writes/removals and config.yaml patches atomically with rollback."""
    home = (default_home or default_hermes_home()).expanduser()
    _validate_changes_env_safety(changes, preserved_auth_refs=preserved_auth_refs)
    removals = set(env_removals or ()) - set(env_writes)

    use_hermes = store_handle is not None and _use_hermes_active_backend(home)
    originals: dict[str, str | None] = {}
    if use_hermes:
        from hermes_cli import config as hermes
        from hermes_cli.config import ConfigWriteError

        try:
            for key in env_writes:
                hermes.require_env_writable(key, "set")
                hermes.validate_env_var_name_for_write(key)
            for key in removals:
                hermes.require_env_writable(key, "remove")
                hermes.validate_env_var_name_for_write(key)
            current_env = hermes.load_env()
            for key, value in env_writes.items():
                originals[key] = current_env.get(key)
                hermes.save_env_value(key, value)
                if hermes.load_env().get(key) != value:
                    raise ValueError("Credential write failed")
            for key in removals:
                originals[key] = current_env.get(key)
                if originals[key] is not None:
                    hermes.remove_env_value(key, only_if_stored=True)
            store_handle.patch_keys(set_keys=changes, expected_version=expected_version)
        except Exception as exc:
            try:
                for key, original in originals.items():
                    if original is None:
                        hermes.remove_env_value(key, only_if_stored=True)
                    else:
                        hermes.save_env_value(key, original)
            except Exception:
                raise StoreError(
                    "Save incomplete. Check your Hermes credentials before retrying."
                ) from None
            if isinstance(exc, ConfigWriteError) and getattr(exc, "code", None) == (
                "config_version_conflict"
            ):
                raise ConfigVersionConflictError(
                    "Settings changed. Reload before saving."
                ) from None
            raise StoreError(
                "Hermes could not save the settings. Check the bearer token and profile permissions."
            ) from None
        return

    env_path = home / ".env"
    try:
        current_env = _parse_env_file(env_path)
        for key, value in env_writes.items():
            originals[key] = current_env.get(key)
            _write_env_file_value(env_path, key, value)
        for key in removals:
            originals[key] = current_env.get(key)
            if originals[key] is not None:
                _write_env_file_value(env_path, key, None)
        _patch_config_fallback(home, changes, expected_version)
    except Exception as exc:
        try:
            for key, original in originals.items():
                _write_env_file_value(env_path, key, original)
        except Exception:
            raise StoreError(
                "Save incomplete. Check your Hermes credentials before retrying."
            ) from None
        if isinstance(exc, ConfigVersionConflictError):
            raise
        raise StoreError(
            "Hermes could not save the settings. Check the bearer token and profile permissions."
        ) from None


def section(config: dict[str, Any], path: str) -> dict[str, Any]:
    """Traverse a dotted dictionary path in config, raising StoreError on non-dict nodes."""
    cursor: Any = config
    for key in path.split("."):
        cursor = cursor.get(key, {})
        if not isinstance(cursor, dict):
            raise StoreError(f"Invalid {path} settings.")
    return cursor


def _resolve_peer_secret(
    name: str,
    native_entry: dict[str, Any] | None,
    env_map: dict[str, str],
) -> str | None:
    """Resolve an agent's bearer token from native a2a_agents auth block or default's .env."""
    if isinstance(native_entry, dict):
        auth = native_entry.get("auth")
        if not isinstance(auth, dict):
            return None
        if str(auth.get("type") or "").strip().lower() not in ("", "bearer"):
            return None
        raw_token = auth.get("token")
        if not isinstance(raw_token, str) or not raw_token.strip():
            return None
        raw_token = raw_token.strip()
        ref_match = _ENV_REF_RE.fullmatch(raw_token)
        if ref_match:
            resolved = env_map.get(ref_match.group(1))
            return resolved.strip() if isinstance(resolved, str) and resolved.strip() else None
        if "${" in raw_token:
            return None
        return raw_token
    env_secret = env_map.get(env_var_for_agent(name))
    if isinstance(env_secret, str) and env_secret.strip():
        return env_secret.strip()
    return None


def build_native_a2a_agents(
    stored_agents: list[dict[str, Any]],
    *,
    has_secret_map: dict[str, bool],
    existing_native: dict[str, Any] | None = None,
    cards: dict[str, dict[str, Any]] | None = None,
    token_written: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Build Hermes's native ``a2a_agents`` mapping for config.yaml."""
    prev_native = existing_native if isinstance(existing_native, dict) else {}
    card_map = cards if isinstance(cards, dict) else {}
    written = token_written or set()
    result: dict[str, dict[str, Any]] = {}
    for row in stored_agents:
        name = row["agent"]
        url = row["url"]
        prior = prev_native.get(name) if isinstance(prev_native.get(name), dict) else {}
        entry: dict[str, Any] = {"url": url}
        if has_secret_map.get(name):
            prior_auth = prior.get("auth")
            if (
                name not in written
                and isinstance(prior_auth, dict)
                and isinstance(prior_auth.get("token"), str)
                and prior_auth["token"].strip()
            ):
                entry["auth"] = dict(prior_auth)
            else:
                entry["auth"] = {
                    "type": "bearer",
                    "token": "${" + env_var_for_agent(name) + "}",
                }
        timeout = prior.get("timeout")
        if isinstance(timeout, int) and timeout > 0:
            entry["timeout"] = timeout
        else:
            entry["timeout"] = DEFAULT_TIMEOUT
        capabilities = prior.get("capabilities")
        if isinstance(capabilities, list) and capabilities:
            entry["capabilities"] = list(capabilities)
        else:
            card_skills = (card_map.get(name) or {}).get("skills")
            if isinstance(card_skills, list) and card_skills:
                entry["capabilities"] = list(card_skills)
        tenant = prior.get("tenant")
        if isinstance(tenant, str) and tenant.strip():
            entry["tenant"] = tenant.strip()
        result[name] = entry
    return result


def parse_a2a_settings(config: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Extract and merge Hermes's ``a2a_agents`` and ``plugins.entries.wing.settings.a2a``."""
    settings = section(config, A2A_SETTINGS)
    base = settings.get("callback_base_url", "")
    raw_wing_agents = settings.get("agents", [])
    if not isinstance(base, str) or not isinstance(raw_wing_agents, list):
        raise StoreError("Invalid agent settings.")
    if base:
        try:
            validate_origin(base, agent=False)
        except ValueError as exc:
            raise StoreError(str(exc)) from None

    native_raw = config.get(A2A_AGENTS_KEY)
    if native_raw is not None and not isinstance(native_raw, dict):
        raise StoreError("Invalid a2a_agents settings.")
    native_agents: dict[str, Any] = native_raw if isinstance(native_raw, dict) else {}

    wing_by_name: dict[str, dict[str, Any]] = {}
    ordered_names: list[str] = []
    seen_vars: set[str] = set()
    allowed_stored_keys = {"agent", "url", "allowed_profiles", "appearance"}

    for row in raw_wing_agents:
        if not isinstance(row, dict) or not set(row).issubset(allowed_stored_keys):
            raise StoreError("Invalid stored agent settings.")
        if "token" in row:
            raise StoreError("Bearer tokens must not be stored in Wing plugin settings.")
        if "agent" not in row:
            raise StoreError("Incomplete agent settings.")
        try:
            name = validate_agent_name(row["agent"])
            env_var = env_var_for_agent(name)
            native_entry = native_agents.get(name)
            raw_url = row.get("url") or (
                native_entry.get("url") if isinstance(native_entry, dict) else None
            )
            if not isinstance(raw_url, str) or not raw_url.strip():
                raise ValueError("Incomplete agent settings.")
            url = validate_agent_url(raw_url)
            allowed_profiles = validate_allowed_profiles(row.get("allowed_profiles"))
            appearance = validate_appearance(row.get("appearance"))
        except ValueError as exc:
            raise StoreError(str(exc)) from None
        if env_var in seen_vars:
            raise StoreError("Choose distinct agent names for separate secrets.")
        seen_vars.add(env_var)
        wing_by_name[name] = {
            "agent": name,
            "url": url,
            "allowed_profiles": allowed_profiles,
            "appearance": appearance,
        }
        ordered_names.append(name)

    # Also surface any peers configured directly under Hermes's native `a2a_agents`.
    for raw_name, native_entry in native_agents.items():
        if raw_name in wing_by_name:
            continue
        if not isinstance(native_entry, dict):
            continue
        try:
            name = validate_agent_name(raw_name)
            env_var = env_var_for_agent(name)
            url = validate_agent_url(str(native_entry.get("url") or ""))
        except ValueError:
            continue
        if env_var in seen_vars:
            continue
        seen_vars.add(env_var)
        wing_by_name[name] = {
            "agent": name,
            "url": url,
            "allowed_profiles": ["default"],
            "appearance": {},
        }
        ordered_names.append(name)

    parsed_agents = []
    for name in ordered_names:
        row = wing_by_name[name]
        native_entry = native_agents.get(name)
        timeout = DEFAULT_TIMEOUT
        tenant = ""
        if isinstance(native_entry, dict):
            if isinstance(native_entry.get("timeout"), int) and native_entry["timeout"] > 0:
                timeout = native_entry["timeout"]
            if isinstance(native_entry.get("tenant"), str):
                tenant = native_entry["tenant"].strip()
        parsed_agents.append({**row, "timeout": timeout, "tenant": tenant})

    return base, parsed_agents


def compute_revision(
    cas_version: Any,
    a2a_config: dict[str, Any],
    secrets_map: dict[str, str | None],
    avatar_hashes: dict[str, str | None],
    *,
    native_a2a: Any = None,
) -> str:
    """Compute an honest SHA-256 CAS revision over A2A config, secrets, and avatar hashes.

    Intentionally excludes unrelated whole-file ``config.yaml`` changes (such as
    model switches or plugin upgrades) so those do not cause false 409 conflicts
    when editing Remote Agents. File-level ``cas_version`` is still enforced
    atomically inside ``persist_config_and_secrets``.
    """
    _ = cas_version  # Retained in signature for callers; write-time CAS uses store_handle.
    secret_fingerprints: dict[str, str | None] = {}
    for row in a2a_config.get("agents", []):
        name = row["agent"]
        secret = secrets_map.get(name)
        secret_fingerprints[name] = (
            hashlib.sha256(secret.encode("utf-8")).hexdigest() if secret else None
        )
    payload: dict[str, Any] = {
        "a2a": a2a_config,
        "secrets": secret_fingerprints,
        "avatars": avatar_hashes,
    }
    if isinstance(native_a2a, dict) and native_a2a:
        payload["native_a2a"] = native_a2a
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def load_runtime_config(default_home: Path | None = None) -> dict[str, Any]:
    """Load the host A2A runtime config with bearer tokens resolved from default's .env."""
    home = (default_home or default_hermes_home()).expanduser()
    with config_lock(home):
        _, _, raw_config = read_raw_config(home)
        base, rows = parse_a2a_settings(raw_config)
        env_map = load_default_env(home)
    native_agents = raw_config.get(A2A_AGENTS_KEY)
    native_map = native_agents if isinstance(native_agents, dict) else {}
    agents: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = row["agent"]
        secret = _resolve_peer_secret(name, native_map.get(name), env_map)
        agents[name] = {
            "agent": name,
            "url": row["url"],
            "allowed_profiles": list(row["allowed_profiles"]),
            "secret": secret,
            "timeout": row.get("timeout", DEFAULT_TIMEOUT),
            "tenant": row.get("tenant", ""),
        }
    return {"callback_base_url": base, "agents": agents}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


_CONTROL_WHITESPACE_RE = re.compile(r"[\r\n\t]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _clean_card_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = _CONTROL_WHITESPACE_RE.sub(" ", value)
    text = _CONTROL_CHARS_RE.sub("", text).strip()
    return text[:limit]


def normalize_card(card: Any) -> dict[str, Any]:
    """Normalize an untrusted Agent Card dict into a bounded metadata summary."""
    if not isinstance(card, dict):
        card = {}
    name = _clean_card_text(card.get("name"), 120)
    description = _clean_card_text(card.get("description"), 500)
    checked_at = _clean_card_text(card.get("checked_at"), 64)
    protocol_version = _clean_card_text(card.get("protocol_version"), 16)
    raw_skills = card.get("skills")

    skills: list[str] = []
    seen: set[str] = set()
    if isinstance(raw_skills, list):
        for item in raw_skills:
            if len(skills) >= 20:
                break
            candidate = ""
            if isinstance(item, dict):
                candidate = _clean_card_text(item.get("name"), 64) or _clean_card_text(
                    item.get("id"), 64
                )
            elif isinstance(item, str):
                candidate = _clean_card_text(item, 64)
            if candidate and candidate not in seen:
                seen.add(candidate)
                skills.append(candidate)

    result: dict[str, Any] = {
        "name": name,
        "description": description,
        "skills": skills,
        "checked_at": checked_at or _utc_now_iso(),
    }
    if isinstance(card.get("push_notifications"), bool):
        result["push_notifications"] = card["push_notifications"]
    if isinstance(card.get("polling_supported"), bool):
        result["polling_supported"] = card["polling_supported"]
    if isinstance(card.get("streaming"), bool):
        result["streaming"] = card["streaming"]
    if isinstance(card.get("auth_required"), bool):
        result["auth_required"] = card["auth_required"]
    if protocol_version:
        result["protocol_version"] = protocol_version
    return result


def _read_cards_unlocked(default_home: Path | None = None) -> dict[str, dict[str, Any]]:
    path = cards_path(default_home)
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for key, val in loaded.items():
        if isinstance(key, str) and _SAFE_NAME_RE.fullmatch(key) and isinstance(val, dict):
            result[key] = normalize_card(val)
    return result


def read_cards(default_home: Path | None = None) -> dict[str, dict[str, Any]]:
    """Read all cached untrusted Agent Card summaries from <a2a_data_dir>/cards.json."""
    return _read_cards_unlocked(default_home)


def save_card(
    agent: str,
    card: dict[str, Any],
    default_home: Path | None = None,
) -> dict[str, Any]:
    """Persist an untrusted Agent Card summary into <a2a_data_dir>/cards.json (never config.yaml)."""
    name = validate_agent_name(agent)
    summary = normalize_card(card)
    with config_lock(default_home):
        cards = _read_cards_unlocked(default_home)
        cards[name] = summary
        _atomic_write_text(
            cards_path(default_home),
            json.dumps(cards, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            mode=0o600,
        )
    return summary


def prune_cards_unlocked(keep_agents: set[str], default_home: Path | None = None) -> None:
    """Remove cached cards for deleted agents. Caller must hold config_lock."""
    path = cards_path(default_home)
    if not path.is_file():
        return
    cards = _read_cards_unlocked(default_home)
    pruned = {k: v for k, v in cards.items() if k in keep_agents}
    if len(pruned) == len(cards):
        return
    _atomic_write_text(
        path,
        json.dumps(pruned, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        mode=0o600,
    )


def rename_card_unlocked(
    old_agent: str,
    new_agent: str,
    default_home: Path | None = None,
) -> None:
    """Move a cached Agent Card from old_agent to new_agent. Caller must hold config_lock."""
    old_name = validate_agent_name(old_agent)
    new_name = validate_agent_name(new_agent)
    if old_name == new_name:
        return
    path = cards_path(default_home)
    if not path.is_file():
        return
    cards = _read_cards_unlocked(default_home)
    card = cards.pop(old_name, None)
    if card is None:
        return
    cards[new_name] = card
    _atomic_write_text(
        path,
        json.dumps(cards, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        mode=0o600,
    )


def _wing_installed_in_home(profile_home: Path) -> bool:
    if (profile_home / "plugins" / PLUGIN).is_dir():
        return True
    config_path = profile_home / "config.yaml"
    if not config_path.is_file():
        return False
    try:
        cfg = _yaml_safe_load(config_path.read_text(encoding="utf-8"))
    except _yaml_error_types():
        return False
    if not isinstance(cfg, dict):
        return False
    plugins = cfg.get("plugins")
    if not isinstance(plugins, dict):
        return False
    enabled = plugins.get("enabled")
    if isinstance(enabled, list) and PLUGIN in enabled:
        return True
    entries = plugins.get("entries")
    if isinstance(entries, dict):
        wing_entry = entries.get(PLUGIN)
        if isinstance(wing_entry, dict) and wing_entry.get("enabled") is True:
            return True
    return False


def list_installed_profiles(default_home: Path | None = None) -> list[dict[str, Any]]:
    """List default + sibling profiles under <default_home>/profiles with wing_installed status."""
    home = (default_home or default_hermes_home()).expanduser()
    profiles: list[dict[str, Any]] = [
        {"profile": "default", "wing_installed": _wing_installed_in_home(home)}
    ]
    profiles_dir = home / "profiles"
    if not profiles_dir.is_dir():
        return profiles
    try:
        entries = sorted(profiles_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return profiles
    resolved_root = profiles_dir.resolve()
    for entry in entries:
        name = entry.name
        if name == "default" or not _SAFE_NAME_RE.fullmatch(name):
            continue
        if not entry.is_dir():
            continue
        try:
            entry.resolve().relative_to(resolved_root)
        except ValueError:
            continue
        profiles.append({"profile": name, "wing_installed": _wing_installed_in_home(entry)})
    return profiles
