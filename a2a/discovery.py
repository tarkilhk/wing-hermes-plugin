"""Authenticated A2A v1.0 discovery shared by settings tests and task dispatch."""

from __future__ import annotations

import json
import re
import socket
from urllib.parse import urlsplit

import httpx

_CONTROL_WHITESPACE_RE = re.compile(r"[\r\n\t]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_MAX_CARD_NAME = 120
_MAX_CARD_DESCRIPTION = 500
_MAX_SKILL_NAME = 64
_MAX_SKILLS = 20


class DiscoveryError(Exception):
    pass


def _clean_text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = _CONTROL_WHITESPACE_RE.sub(" ", value)
    text = _CONTROL_CHARS_RE.sub("", text).strip()
    return text[:limit]


def sanitize_card(card: object) -> dict:
    """Extract bounded, control-character-free Agent Card metadata for UI display."""
    if not isinstance(card, dict):
        return {"name": "", "description": "", "skills": []}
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
    return {"name": name, "description": description, "skills": skills}


def endpoint(origin: str, card: dict) -> tuple[str, str | None]:
    if not isinstance(card, dict):
        raise DiscoveryError("The response was not a valid A2A Agent Card.")
    capabilities = card.get("capabilities")
    if not isinstance(capabilities, dict) or capabilities.get("pushNotifications") is not True:
        raise DiscoveryError("The agent does not support push notifications.")
    interfaces = card.get("supportedInterfaces")
    if not isinstance(interfaces, list):
        raise DiscoveryError(
            "The card needs an A2A 1.0 JSON-RPC endpoint on the same host and port."
        )
    origin_netloc = urlsplit(origin).netloc
    for item in interfaces:
        if not isinstance(item, dict):
            continue
        if item.get("protocolBinding") != "JSONRPC" or item.get("protocolVersion") != "1.0":
            continue
        url = item.get("url")
        if not isinstance(url, str):
            continue
        if (
            url.startswith(origin + "/")
            and not re.search(r"[\s\\?#\x00-\x1f]", url)
            and urlsplit(url).netloc == origin_netloc
        ):
            tenant = item.get("tenant")
            if tenant is not None and not isinstance(tenant, str):
                raise DiscoveryError("The response was not a valid A2A Agent Card.")
            return url, tenant
    raise DiscoveryError("The card needs an A2A 1.0 JSON-RPC endpoint on the same host and port.")


def agent_origin(value: str) -> str:
    """Pin a short tunnel name to the numeric origin advertised by the peer."""
    url = urlsplit(value)
    if url.scheme == "https" or url.hostname in ("localhost", "127.0.0.1", "::1"):
        return value
    try:
        results = socket.getaddrinfo(url.hostname, url.port, type=socket.SOCK_STREAM)
    except OSError:
        raise DiscoveryError("Cannot resolve the agent tunnel name on the gateway.") from None
    if {addr[0] for *_, addr in results} != {"127.0.0.1"}:
        raise DiscoveryError("The HTTP agent name must resolve only to 127.0.0.1 on the gateway.")
    return f"http://127.0.0.1:{url.port}"


def read_json(response):
    response.raise_for_status()
    raw = bytearray()
    for chunk in response.iter_raw():
        raw.extend(chunk)
        if len(raw) > 65536:
            raise ValueError("Oversized peer response.")
    return json.loads(raw.decode("utf-8"))


def client(bearer: str) -> httpx.Client:
    """Create a hardened HTTP client without proxies, redirects, or compression."""
    headers = {
        "Authorization": "Bearer " + bearer,
        "A2A-Version": "1.0",
        "Accept-Encoding": "identity",
    }
    return httpx.Client(headers=headers, timeout=10, follow_redirects=False, trust_env=False)


def discover_card(http_client: httpx.Client, origin: str) -> tuple[str, str | None, dict]:
    """Fetch and validate the A2A Agent Card, returning (rpc_url, tenant, card_summary)."""
    try:
        with http_client.stream("GET", origin + "/.well-known/agent-card.json") as response:
            card = read_json(response)
            rpc_url, tenant = endpoint(origin, card)
            return rpc_url, tenant, sanitize_card(card)
    except DiscoveryError:
        raise
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in (401, 403):
            raise DiscoveryError("Access denied. Check the shared secret.") from None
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


def discover(http_client: httpx.Client, origin: str) -> tuple[str, str | None]:
    """Fetch the card only. Never echo a remote message, URL or credential."""
    rpc_url, tenant, _ = discover_card(http_client, origin)
    return rpc_url, tenant
