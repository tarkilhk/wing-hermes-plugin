"""Standard A2A v1.0 (with v0.3 fallback) Agent Card discovery shared by tests and dispatch."""

from __future__ import annotations

import json
import re
import socket
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from . import hermes_bridge

_CONTROL_WHITESPACE_RE = re.compile(r"[\r\n\t]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_MAX_CARD_NAME = 120
_MAX_CARD_DESCRIPTION = 500
_MAX_SKILL_NAME = 64
_MAX_SKILLS = 20
_MAX_RESPONSE_BYTES = 262_144


class DiscoveryError(Exception):
    pass


def _clean_text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = _CONTROL_WHITESPACE_RE.sub(" ", value)
    text = _CONTROL_CHARS_RE.sub("", text).strip()
    return text[:limit]


def _http_origin_tuple(url: str) -> tuple[str, str, int]:
    if not isinstance(url, str) or not url.isprintable() or " " in url:
        raise DiscoveryError("Invalid A2A agent URL.")
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        port = parsed.port
    except ValueError:
        raise DiscoveryError("Invalid A2A agent URL.") from None
    if (
        scheme not in ("http", "https")
        or not host
        or port == 0
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise DiscoveryError("Invalid A2A agent URL.")
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    return scheme, host, effective_port


def _detect_protocol_version(card: dict[str, Any]) -> str:
    interfaces = card.get("supportedInterfaces")
    if isinstance(interfaces, list):
        for item in interfaces:
            if isinstance(item, dict) and item.get("protocolBinding") == "JSONRPC":
                ver = _clean_text(item.get("protocolVersion"), 16)
                if ver:
                    return ver
        return "1.0"
    ver = _clean_text(card.get("protocolVersion"), 16)
    return ver or "0.3"


def sanitize_card(card: object) -> dict[str, Any]:
    """Extract bounded, control-character-free Agent Card metadata for UI display & dispatch."""
    if not isinstance(card, dict):
        return {
            "name": "",
            "description": "",
            "skills": [],
            "push_notifications": False,
            "streaming": False,
            "auth_required": False,
            "protocol_version": "1.0",
        }
    name = _clean_text(card.get("name"), _MAX_CARD_NAME)
    description = _clean_text(card.get("description"), _MAX_CARD_DESCRIPTION)
    skills: list[str] = []
    seen: set[str] = set()
    raw_skills = card.get("skills")
    if isinstance(raw_skills, list):
        for item in raw_skills:
            if len(skills) >= _MAX_SKILLS:
                break
            candidate = ""
            if isinstance(item, dict):
                candidate = _clean_text(item.get("name"), _MAX_SKILL_NAME) or _clean_text(
                    item.get("id"), _MAX_SKILL_NAME
                )
            elif isinstance(item, str):
                candidate = _clean_text(item, _MAX_SKILL_NAME)
            if candidate and candidate not in seen:
                seen.add(candidate)
                skills.append(candidate)
    capabilities = card.get("capabilities")
    caps = capabilities if isinstance(capabilities, dict) else {}
    return {
        "name": name,
        "description": description,
        "skills": skills,
        "push_notifications": caps.get("pushNotifications") is True,
        "streaming": caps.get("streaming") is True,
        "auth_required": bool(card.get("security")),
        "protocol_version": _detect_protocol_version(card),
    }


def _same_origin_rpc_url(base_url: str, candidate: str) -> str | None:
    if not isinstance(candidate, str) or not candidate.strip():
        return None
    if re.search(r"[\s\\#\x00-\x1f]", candidate):
        return None
    try:
        if _http_origin_tuple(candidate) != _http_origin_tuple(base_url):
            return None
    except DiscoveryError:
        return None
    parsed_base = urlsplit(base_url)
    parsed_cand = urlsplit(candidate)
    return urlunsplit(
        (parsed_base.scheme, parsed_base.netloc, parsed_cand.path or "/", parsed_cand.query, "")
    )


def endpoint(base_url: str, card: dict[str, Any]) -> tuple[str, str | None]:
    """Resolve a same-origin JSON-RPC endpoint and optional tenant from an A2A Agent Card.

    Accepts canonical A2A v1.0 ``supportedInterfaces`` (``protocolBinding: "JSONRPC"``) as well
    as v0.3 top-level ``url``, falling back safely to ``base_url`` when a card omits or has an
    unusable interface URL. Push notifications are optional (broker falls back to GetTask polling).
    """
    if not isinstance(card, dict):
        raise DiscoveryError("The response was not a valid A2A Agent Card.")

    # Reject non-card JSON objects that lack every recognizable A2A Agent Card marker.
    if not any(
        key in card for key in ("supportedInterfaces", "name", "url", "capabilities", "skills")
    ):
        raise DiscoveryError("The response was not a valid A2A Agent Card.")

    interfaces = card.get("supportedInterfaces")
    if isinstance(interfaces, list):
        # Prefer A2A 1.0 JSONRPC, then any JSONRPC interface.
        ordered = sorted(
            (item for item in interfaces if isinstance(item, dict)),
            key=lambda item: (
                0 if item.get("protocolBinding") == "JSONRPC" else 1,
                0 if str(item.get("protocolVersion") or "").startswith("1.") else 1,
            ),
        )
        for item in ordered:
            if item.get("protocolBinding") != "JSONRPC":
                continue
            tenant = item.get("tenant")
            if tenant is not None and not isinstance(tenant, str):
                raise DiscoveryError("The response was not a valid A2A Agent Card.")
            raw_url = item.get("url")
            if isinstance(raw_url, str):
                resolved = _same_origin_rpc_url(base_url, raw_url)
                if resolved is not None:
                    return resolved, (tenant or None)
        # If supportedInterfaces is present with non-JSONRPC bindings only, reject clearly.
        bindings = {
            str(item.get("protocolBinding") or "")
            for item in interfaces
            if isinstance(item, dict) and item.get("protocolBinding")
        }
        if bindings and "JSONRPC" not in bindings:
            raise DiscoveryError(
                "The Agent Card does not advertise a JSON-RPC interface on this origin."
            )

    raw_top_url = card.get("url")
    if isinstance(raw_top_url, str):
        resolved = _same_origin_rpc_url(base_url, raw_top_url)
        if resolved is not None:
            return resolved, None

    return base_url.rstrip("/"), None


def agent_origin(value: str) -> str:
    """Resolve short loopback tunnel names to 127.0.0.1 while preserving path and HTTPS/LAN URLs."""
    cleaned = value.rstrip("/")
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme == "https"
        or parsed.hostname in ("localhost", "127.0.0.1", "::1")
        or parsed.hostname is None
    ):
        return cleaned
    # Only pin single-label short tunnel names (no dots, e.g. http://researcher:9000) when they
    # resolve exclusively to 127.0.0.1; ordinary LAN hostnames / IPs pass through unchanged.
    if "." not in parsed.hostname and ":" not in parsed.hostname and parsed.port is not None:
        try:
            results = socket.getaddrinfo(parsed.hostname, parsed.port, type=socket.SOCK_STREAM)
        except OSError:
            raise DiscoveryError("Cannot resolve the agent host on the gateway.") from None
        addrs = {addr[0] for *_, addr in results}
        if addrs == {"127.0.0.1"}:
            return urlunsplit((parsed.scheme, f"127.0.0.1:{parsed.port}", parsed.path, "", ""))
    return cleaned


def read_json(response: httpx.Response, *, max_bytes: int = _MAX_RESPONSE_BYTES) -> Any:
    response.raise_for_status()
    if response.is_stream_consumed:
        raw = response.content
        if len(raw) > max_bytes:
            raise ValueError("Oversized peer response.")
        return json.loads(raw.decode("utf-8"))
    raw_buf = bytearray()
    for chunk in response.iter_raw():
        raw_buf.extend(chunk)
        if len(raw_buf) > max_bytes:
            raise ValueError("Oversized peer response.")
    return json.loads(raw_buf.decode("utf-8"))


def client(bearer: str | None = None, *, timeout: float = 15.0) -> httpx.Client:
    """Create a hardened HTTP client without proxies, redirects, or compression."""
    headers = {
        "A2A-Version": hermes_bridge.PROTOCOL_VERSION,
        "Accept-Encoding": "identity",
    }
    if isinstance(bearer, str) and bearer.strip():
        headers["Authorization"] = "Bearer " + bearer.strip()
    return httpx.Client(headers=headers, timeout=timeout, follow_redirects=False, trust_env=False)


def _fetch_card_json(http_client: httpx.Client, base_url: str) -> Any:
    """GET /.well-known/agent-card.json, falling back to v0.3 /.well-known/agent.json on 404."""
    base = base_url.rstrip("/")
    with http_client.stream("GET", base + "/.well-known/agent-card.json") as response:
        if response.status_code != 404:
            return read_json(response)
    with http_client.stream("GET", base + "/.well-known/agent.json") as fallback:
        return read_json(fallback)


def probe_polling_support(
    http_client: httpx.Client,
    rpc_url: str,
    *,
    tenant: str = "",
    protocol_version: str = "1.0",
) -> bool | None:
    """Zero-cost A2A GetTask capability probe using a nonexistent probe task ID.

    Returns True if the peer recognizes GetTask / tasks/get (e.g. -32001 TaskNotFound),
    False if the peer explicitly reports Method Not Found / UnsupportedOperation / 404 / 405,
    or None if the result is inconclusive.
    """
    params: dict[str, Any] = {"id": "wing-capability-probe"}
    if tenant and not str(protocol_version).startswith("0."):
        params["tenant"] = tenant

    methods = (
        ("tasks/get", "GetTask")
        if str(protocol_version).startswith("0.")
        else ("GetTask", "tasks/get")
    )
    for idx, method in enumerate(methods):
        body = {
            "jsonrpc": "2.0",
            "id": "wing-probe",
            "method": method,
            "params": params,
        }
        try:
            with http_client.stream("POST", rpc_url, json=body) as response:
                if response.status_code in (404, 405):
                    return False
                if response.status_code != 200:
                    return None
                reply = read_json(response)
        except Exception:
            return None
        if not isinstance(reply, dict):
            return None
        if "result" in reply:
            return True
        err = reply.get("error")
        if not isinstance(err, dict):
            return None
        code = err.get("code")
        msg = str(err.get("message") or "").lower()
        if code == -32601:
            if idx == 0:
                continue
            return False
        if code == -32004:
            return False
        if code == -32001 or "not found" in msg or "unknown task" in msg:
            return True
        if code == -32602:
            return True
        return None
    return False


def discover_card(
    http_client: httpx.Client,
    base_url: str,
    *,
    probe_polling: bool = False,
) -> tuple[str, str | None, dict[str, Any]]:
    """Fetch and validate the A2A Agent Card, returning (rpc_url, tenant, card_summary)."""
    try:
        card = _fetch_card_json(http_client, base_url)
        trusted, reason = hermes_bridge.verify_peer_card(card if isinstance(card, dict) else None)
        if not trusted:
            raise DiscoveryError(f"Agent Card signature rejected: {reason}")
        rpc_url, tenant = endpoint(base_url, card)
        summary = sanitize_card(card)
        if probe_polling:
            supported = probe_polling_support(
                http_client,
                rpc_url,
                tenant=tenant or "",
                protocol_version=str(summary.get("protocol_version") or "1.0"),
            )
            if supported is not None:
                summary["polling_supported"] = supported
        return rpc_url, tenant, summary
    except DiscoveryError:
        raise
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in (401, 403):
            raise DiscoveryError("Access denied. Check the bearer token.") from None
        raise DiscoveryError(
            f"Agent Card request returned HTTP {status}. Check the agent URL."
        ) from None
    except httpx.TimeoutException:
        raise DiscoveryError("The agent timed out. Check the address and port.") from None
    except (httpx.HTTPError, httpx.InvalidURL):
        raise DiscoveryError(
            "Could not connect. Check the address, port and agent service."
        ) from None
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        raise DiscoveryError("The response was not a valid A2A Agent Card.") from None


def discover(http_client: httpx.Client, base_url: str) -> tuple[str, str | None]:
    """Fetch the card only. Never echo a remote message, URL or credential."""
    rpc_url, tenant, _ = discover_card(http_client, base_url)
    return rpc_url, tenant
