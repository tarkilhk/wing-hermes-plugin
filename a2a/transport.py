"""Standard A2A v1.0 (with v0.3 fallback) JSON-RPC client and push notification receiver."""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx

from . import discovery, hermes_bridge
from .ledger import Refusal

PATH = "/a2a/notifications"
PORT = 8644
_MAX_CALLBACK_BYTES = 262_144
_JSONRPC_METHOD_NOT_FOUND = -32601
_JSONRPC_TASK_NOT_FOUND = -32001
_JSONRPC_UNSUPPORTED_OP = -32004
log = logging.getLogger(__name__)


class GetTaskError(Exception):
    """Typed error raised by ``get_task`` distinguishing definitive vs transient failures."""

    def __init__(self, message: str, *, definitive: bool = False, not_found: bool = False):
        super().__init__(message)
        self.definitive = definitive
        self.not_found = not_found


class SendMessageError(Exception):
    """Typed error raised by ``send_message`` for non-rejected RPC or HTTP failures."""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        http_status: int | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


def _clean_error_text(
    value: str,
    *,
    limit: int = 200,
    secret_to_scrub: str | None = None,
) -> str:
    text = hermes_bridge.redact_outbound(str(value or ""))
    if secret_to_scrub and secret_to_scrub.strip():
        text = text.replace(secret_to_scrub.strip(), "[REDACTED]")
    return " ".join(text.split())[:limit]


def _extract_http_error_detail(response: httpx.Response, *, max_bytes: int = 8192) -> str:
    """Safely extract a bounded, redacted error summary from an HTTP error response."""
    try:
        if response.is_stream_consumed:
            raw = response.content[:max_bytes]
        else:
            buf = bytearray()
            for chunk in response.iter_raw():
                buf.extend(chunk)
                if len(buf) >= max_bytes:
                    break
            raw = bytes(buf[:max_bytes])
    except Exception:
        return ""
    if not raw:
        return ""
    try:
        decoded = raw.decode("utf-8", errors="ignore").strip()
    except Exception:
        return ""
    if not decoded:
        return ""
    try:
        import json

        parsed = json.loads(decoded)
    except Exception:
        return ""
    if not isinstance(parsed, dict):
        return ""
    err = parsed.get("error")
    candidates: list[Any] = []
    if isinstance(err, dict):
        candidates.extend(
            [err.get("message"), err.get("detail"), err.get("reason"), err.get("error")]
        )
    elif isinstance(err, str):
        candidates.append(err)
    candidates.extend(
        [
            parsed.get("detail"),
            parsed.get("message"),
            parsed.get("reason"),
            parsed.get("error_description"),
        ]
    )
    for item in candidates:
        if isinstance(item, str) and item.strip():
            return _clean_error_text(item, limit=160)
    return ""


def describe_error(
    exc: Exception,
    *,
    timeout: float | None = None,
    secret_to_scrub: str | None = None,
) -> str:
    """Format a safe, user-readable explanation for a transport or JSON-RPC exception."""
    if isinstance(exc, (SendMessageError, GetTaskError)):
        msg = _clean_error_text(str(exc), limit=240, secret_to_scrub=secret_to_scrub)
        return msg or f"Remote agent call failed ({type(exc).__name__})."
    if isinstance(exc, httpx.TimeoutException):
        if timeout is not None and timeout > 0:
            return (
                f"Timed out waiting for remote agent after {int(round(timeout))}s "
                f"({type(exc).__name__})."
            )
        return f"Timed out waiting for remote agent ({type(exc).__name__})."
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        reason = _clean_error_text(
            getattr(exc.response, "reason_phrase", "") or "",
            limit=60,
            secret_to_scrub=secret_to_scrub,
        )
        detail = _extract_http_error_detail(exc.response)
        if detail:
            return _clean_error_text(
                f"Remote agent returned HTTP {status}: {detail}",
                limit=240,
                secret_to_scrub=secret_to_scrub,
            )
        if reason:
            return f"Remote agent returned HTTP {status} ({reason})."
        return f"Remote agent returned HTTP {status}."
    if isinstance(exc, httpx.ConnectError):
        return "Could not connect to remote agent (connection refused or unreachable)."
    if isinstance(exc, httpx.RemoteProtocolError):
        return "Remote agent closed the connection unexpectedly."
    if isinstance(exc, httpx.HTTPError):
        return f"Network error talking to remote agent ({type(exc).__name__})."
    if isinstance(exc, ValueError):
        msg = _clean_error_text(str(exc), limit=240, secret_to_scrub=secret_to_scrub)
        if msg:
            return msg
    return f"Remote agent call failed ({type(exc).__name__})."


@dataclass(frozen=True)
class SendOutcome:
    kind: str  # "working" | "terminal" | "rejected"
    task_id: str | None = None
    context_id: str = ""
    state: str = ""
    payload: dict[str, Any] | None = None
    rpc_url: str = ""
    tenant: str = ""
    push_supported: bool = False
    protocol_version: str = "1.0"
    error: str = ""


def build_send_request(
    *,
    message_id: str,
    context_id: str,
    task_text: str,
    task_id: str = "",
    callback_url: str = "",
    push_token: str = "",
    tenant: str = "",
    method: str = "SendMessage",
) -> dict[str, Any]:
    """Build a standard A2A v1.0 JSON-RPC SendMessage (or v0.3 message/send) payload."""
    is_v03 = method == "message/send"
    if is_v03:
        message: dict[str, Any] = {
            "kind": "message",
            "messageId": message_id,
            "role": "user",
            "parts": [{"kind": "text", "text": task_text}],
        }
        if context_id:
            message["contextId"] = context_id
        if task_id:
            message["taskId"] = task_id
        configuration: dict[str, Any] = {"blocking": False}
        if callback_url:
            push_cfg: dict[str, Any] = {"url": callback_url}
            if push_token:
                push_cfg["token"] = push_token
            configuration["pushNotificationConfig"] = push_cfg
    else:
        message = hermes_bridge.text_message(
            hermes_bridge.ROLE_USER,
            task_text,
            context_id=context_id,
            task_id=task_id,
            message_id=message_id,
        )
        configuration = {"returnImmediately": True}
        if callback_url:
            push_cfg = {"url": callback_url}
            if push_token:
                push_cfg["token"] = push_token
            if tenant:
                push_cfg["tenant"] = tenant
            configuration["taskPushNotificationConfig"] = push_cfg
    params: dict[str, Any] = {
        "message": message,
        "configuration": configuration,
    }
    if tenant and not is_v03:
        params["tenant"] = tenant
    return {
        "jsonrpc": "2.0",
        "id": uuid4().hex,
        "method": method,
        "params": params,
    }


def _post_jsonrpc(
    http_client: httpx.Client,
    rpc_url: str,
    body: dict[str, Any],
) -> tuple[int, dict[str, Any] | None, str]:
    with http_client.stream("POST", rpc_url, json=body) as response:
        if response.status_code != 200:
            detail = _extract_http_error_detail(response)
            return response.status_code, None, detail
        reply = discovery.read_json(response)
    if not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0":
        raise ValueError("Invalid JSON-RPC response.")
    if reply.get("id") != body["id"]:
        raise ValueError("Unmatched JSON-RPC acknowledgement.")
    return 200, reply, ""


_HTTP_REJECTION_STATUSES = frozenset({400, 401, 403, 404, 405, 410, 413, 415, 422})


def _http_rejection_error(
    status_code: int, detail: str, *, secret_to_scrub: str | None = None
) -> str:
    if status_code in (401, 403):
        return "Remote agent rejected authentication. Check the bearer token."
    clean = _clean_error_text(detail, limit=160, secret_to_scrub=secret_to_scrub)
    if clean:
        return f"Remote agent rejected the request (HTTP {status_code}: {clean})."
    return f"Remote agent rejected the request (HTTP {status_code})."


def _http_server_error(
    status_code: int, detail: str, *, secret_to_scrub: str | None = None
) -> SendMessageError:
    clean = _clean_error_text(detail, limit=160, secret_to_scrub=secret_to_scrub)
    if clean:
        msg = f"Remote agent returned HTTP {status_code}: {clean}"
    else:
        msg = f"Remote agent returned HTTP {status_code}."
    return SendMessageError(msg, http_status=status_code)


def send_message(
    base_url: str,
    bearer: str | None,
    *,
    message_id: str,
    context_id: str,
    task_text: str,
    task_id: str = "",
    callback_url: str = "",
    push_token: str = "",
    tenant: str = "",
    timeout: float = 300.0,
) -> SendOutcome:
    """Discover the peer's A2A Agent Card and dispatch a standard SendMessage request."""
    with discovery.client(bearer, timeout=min(timeout, 30.0)) as disc_client:
        rpc_url, card_tenant, card_summary = discovery.discover_card(disc_client, base_url)
    effective_tenant = card_tenant or tenant
    push_supported = bool(card_summary.get("push_notifications"))
    effective_callback = callback_url if (callback_url and push_supported) else ""
    card_proto = str(card_summary.get("protocol_version") or "1.0")
    prefer_v03 = card_proto.startswith("0.")
    primary_method, fallback_method = (
        ("message/send", "SendMessage") if prefer_v03 else ("SendMessage", "message/send")
    )
    used_method = primary_method

    with discovery.client(bearer, timeout=timeout) as rpc_client:
        body = build_send_request(
            message_id=message_id,
            context_id=context_id,
            task_text=task_text,
            task_id=task_id,
            callback_url=effective_callback,
            push_token=push_token if effective_callback else "",
            tenant=effective_tenant,
            method=primary_method,
        )
        status_code, reply, err_detail = _post_jsonrpc(rpc_client, rpc_url, body)
        if status_code != 200 or reply is None:
            if status_code in _HTTP_REJECTION_STATUSES:
                return SendOutcome(
                    kind="rejected",
                    rpc_url=rpc_url,
                    tenant=effective_tenant,
                    push_supported=push_supported,
                    protocol_version=card_proto,
                    error=_http_rejection_error(status_code, err_detail, secret_to_scrub=bearer),
                )
            raise _http_server_error(status_code, err_detail, secret_to_scrub=bearer)

        if "error" in reply:
            err = reply["error"] if isinstance(reply["error"], dict) else {}
            if err.get("code") == _JSONRPC_METHOD_NOT_FOUND:
                used_method = fallback_method
                body = build_send_request(
                    message_id=message_id,
                    context_id=context_id,
                    task_text=task_text,
                    task_id=task_id,
                    callback_url=effective_callback,
                    push_token=push_token if effective_callback else "",
                    tenant=effective_tenant,
                    method=fallback_method,
                )
                status_code, reply, err_detail = _post_jsonrpc(rpc_client, rpc_url, body)
                if status_code != 200 or reply is None:
                    if status_code in _HTTP_REJECTION_STATUSES:
                        return SendOutcome(
                            kind="rejected",
                            rpc_url=rpc_url,
                            tenant=effective_tenant,
                            push_supported=push_supported,
                            protocol_version="0.3" if used_method == "message/send" else "1.0",
                            error=_http_rejection_error(
                                status_code, err_detail, secret_to_scrub=bearer
                            ),
                        )
                    raise _http_server_error(status_code, err_detail, secret_to_scrub=bearer)

        effective_proto = "0.3" if used_method == "message/send" else "1.0"
        if "error" in reply:
            err = reply["error"] if isinstance(reply["error"], dict) else {}
            code = err.get("code")
            raw_msg = err.get("message") or "Remote agent returned an error."
            msg = _clean_error_text(str(raw_msg), limit=200, secret_to_scrub=bearer)
            if code in (-32600, -32601, -32602, -32050, -32052):
                return SendOutcome(
                    kind="rejected",
                    rpc_url=rpc_url,
                    tenant=effective_tenant,
                    push_supported=push_supported,
                    protocol_version=effective_proto,
                    error=msg,
                )
            if isinstance(code, int):
                raise SendMessageError(f"Remote agent error ({code}): {msg}", code=code)
            raise SendMessageError(msg)

        payload = hermes_bridge.unwrap_send_message_response(reply.get("result"))
        if not isinstance(payload, dict):
            raise ValueError("Invalid A2A SendMessage result.")

        # Case 1: A2A Task response
        if isinstance(payload.get("status"), dict):
            remote_task_id = payload.get("id")
            if not isinstance(remote_task_id, str) or not remote_task_id.strip():
                raise ValueError("Invalid A2A task ID.")
            remote_ctx = payload.get("contextId")
            effective_ctx = (
                remote_ctx.strip()
                if isinstance(remote_ctx, str) and remote_ctx.strip()
                else context_id
            )
            state = hermes_bridge.normalize_state(payload["status"].get("state"))
            if state in hermes_bridge.ACTIVE_STATES:
                return SendOutcome(
                    kind="working",
                    task_id=remote_task_id.strip(),
                    context_id=effective_ctx,
                    state=state,
                    payload=payload,
                    rpc_url=rpc_url,
                    tenant=effective_tenant,
                    push_supported=push_supported,
                    protocol_version=effective_proto,
                )
            if state in hermes_bridge.DELIVERABLE_STATES:
                return SendOutcome(
                    kind="terminal",
                    task_id=remote_task_id.strip(),
                    context_id=effective_ctx,
                    state=state,
                    payload=payload,
                    rpc_url=rpc_url,
                    tenant=effective_tenant,
                    push_supported=push_supported,
                    protocol_version=effective_proto,
                )
            raise ValueError("Unsupported A2A task state.")

        # Case 2: Direct A2A Message response (fast/synchronous peer)
        if isinstance(payload.get("parts"), list):
            remote_ctx = payload.get("contextId")
            effective_ctx = (
                remote_ctx.strip()
                if isinstance(remote_ctx, str) and remote_ctx.strip()
                else context_id
            )
            return SendOutcome(
                kind="terminal",
                task_id=None,
                context_id=effective_ctx,
                state=hermes_bridge.STATE_COMPLETED,
                payload=payload,
                rpc_url=rpc_url,
                tenant=effective_tenant,
                push_supported=push_supported,
                protocol_version=effective_proto,
            )

        raise ValueError("Unrecognized A2A SendMessage result.")


def get_task(
    rpc_url: str,
    bearer: str | None,
    task_id: str,
    *,
    tenant: str = "",
    protocol_version: str = "1.0",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Fetch current task status via A2A GetTask / v0.3 tasks/get (ordered by protocol version)."""
    prefer_v03 = str(protocol_version or "1.0").startswith("0.")
    primary, fallback = ("tasks/get", "GetTask") if prefer_v03 else ("GetTask", "tasks/get")
    params_v1: dict[str, Any] = {"id": task_id}
    if tenant:
        params_v1["tenant"] = tenant
    params_v03: dict[str, Any] = {"id": task_id}
    with discovery.client(bearer, timeout=timeout) as rpc_client:
        body = {
            "jsonrpc": "2.0",
            "id": uuid4().hex,
            "method": primary,
            "params": params_v03 if primary == "tasks/get" else params_v1,
        }
        status_code, reply, err_detail = _post_jsonrpc(rpc_client, rpc_url, body)
        if status_code != 200 or reply is None:
            if status_code in (401, 403):
                raise GetTaskError(
                    "Remote agent rejected authentication during status check.",
                    definitive=True,
                )
            if status_code in (404, 410):
                raise GetTaskError(
                    f"Remote task not found (HTTP {status_code}).",
                    definitive=True,
                    not_found=True,
                )
            clean_detail = _clean_error_text(err_detail, limit=160, secret_to_scrub=bearer)
            raise GetTaskError(
                f"{primary} returned HTTP {status_code}: {clean_detail}"
                if clean_detail
                else f"{primary} returned HTTP {status_code}."
            )
        if "error" in reply:
            err = reply["error"] if isinstance(reply["error"], dict) else {}
            if err.get("code") == _JSONRPC_METHOD_NOT_FOUND:
                body = {
                    "jsonrpc": "2.0",
                    "id": uuid4().hex,
                    "method": fallback,
                    "params": params_v03 if fallback == "tasks/get" else params_v1,
                }
                status_code, reply, err_detail = _post_jsonrpc(rpc_client, rpc_url, body)
                if status_code != 200 or reply is None:
                    if status_code in (404, 405, 410):
                        raise GetTaskError(
                            f"Remote task polling unavailable (HTTP {status_code}).",
                            definitive=True,
                            not_found=status_code in (404, 410),
                        )
                    clean_detail = _clean_error_text(err_detail, limit=160, secret_to_scrub=bearer)
                    raise GetTaskError(
                        f"{fallback} returned HTTP {status_code}: {clean_detail}"
                        if clean_detail
                        else f"{fallback} returned HTTP {status_code}."
                    )
        if "error" in reply:
            err = reply["error"] if isinstance(reply["error"], dict) else {}
            code = err.get("code")
            msg = str(err.get("message") or "GetTask failed.")[:200]
            if code == _JSONRPC_TASK_NOT_FOUND or "not found" in msg.lower():
                raise GetTaskError(msg, definitive=True, not_found=True)
            if code in (_JSONRPC_METHOD_NOT_FOUND, _JSONRPC_UNSUPPORTED_OP):
                raise GetTaskError(
                    "Remote agent does not support GetTask polling.",
                    definitive=True,
                )
            raise GetTaskError(msg)
        task = hermes_bridge.unwrap_send_message_response(reply.get("result"))
        if not isinstance(task, dict) or not isinstance(task.get("status"), dict):
            raise GetTaskError("Invalid A2A GetTask response.")
        return task


def cancel_task(
    rpc_url: str,
    bearer: str | None,
    task_id: str,
    *,
    tenant: str = "",
    protocol_version: str = "1.0",
    timeout: float = 15.0,
) -> dict[str, Any] | None:
    """Request task cancellation via A2A CancelTask / v0.3 tasks/cancel."""
    prefer_v03 = str(protocol_version or "1.0").startswith("0.")
    primary, fallback = (
        ("tasks/cancel", "CancelTask") if prefer_v03 else ("CancelTask", "tasks/cancel")
    )
    params_v1: dict[str, Any] = {"id": task_id}
    if tenant:
        params_v1["tenant"] = tenant
    params_v03: dict[str, Any] = {"id": task_id}
    with discovery.client(bearer, timeout=timeout) as rpc_client:
        body = {
            "jsonrpc": "2.0",
            "id": uuid4().hex,
            "method": primary,
            "params": params_v03 if primary == "tasks/cancel" else params_v1,
        }
        status_code, reply, _ = _post_jsonrpc(rpc_client, rpc_url, body)
        if status_code != 200 or reply is None:
            return None
        if "error" in reply:
            err = reply["error"] if isinstance(reply["error"], dict) else {}
            if err.get("code") == _JSONRPC_METHOD_NOT_FOUND:
                body = {
                    "jsonrpc": "2.0",
                    "id": uuid4().hex,
                    "method": fallback,
                    "params": params_v03 if fallback == "tasks/cancel" else params_v1,
                }
                status_code, reply, _ = _post_jsonrpc(rpc_client, rpc_url, body)
                if status_code != 200 or reply is None:
                    return None
        if "error" in reply:
            return None
        result = hermes_bridge.unwrap_send_message_response(reply.get("result"))
        return result if isinstance(result, dict) else None


def receiver(runtime):
    from aiohttp import web

    async def receive(http_request):
        if (
            http_request.content_type not in ("application/a2a+json", "application/json")
            or "Content-Encoding" in http_request.headers
        ):
            return web.Response(status=415)

        tokens = http_request.headers.getall("X-A2A-Notification-Token", [])
        signatures = http_request.headers.getall("X-A2A-Signature", [])
        if len(tokens) > 1 or len(signatures) > 1:
            return web.Response(status=401)
        notif_token = tokens[0].strip() if tokens else ""
        signature = signatures[0].strip() if signatures else ""
        if not notif_token and not signature:
            return web.Response(status=401)

        try:
            body = await asyncio.wait_for(http_request.read(), timeout=10)
            outcome, key = await asyncio.to_thread(
                runtime.ledger.receive,
                body,
                token=notif_token,
                signature=signature,
                secrets=runtime.secrets(),
            )
        except Refusal as exc:
            return web.Response(status=exc.status)
        except TimeoutError:
            return web.Response(status=408)
        if outcome == "accepted" and key:
            runtime.wake(key)
            return web.json_response({"status": "accepted"}, status=202)
        if outcome == "progress":
            return web.json_response({"status": "progress"}, status=202)
        return web.json_response({"status": "duplicate"})

    app = web.Application(client_max_size=_MAX_CALLBACK_BYTES)
    app.router.add_post(PATH, receive)
    return app


async def listen(
    runtime,
    *,
    host: str | None = None,
    port: int | None = None,
    stop_event: asyncio.Event | None = None,
) -> None:
    from aiohttp import web

    is_gateway = getattr(runtime, "is_gateway", None)
    if callable(is_gateway):
        while not is_gateway():
            if stop_event is not None:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=1.0)
                    return
                except TimeoutError:
                    continue
            else:
                await asyncio.sleep(1)

    bind_host = host if host is not None else os.environ.get("HERMES_A2A_BIND", "127.0.0.1")
    bind_port = PORT if port is None else port
    runner = web.AppRunner(receiver(runtime), access_log=None, auto_decompress=False)
    await runner.setup()
    try:
        await web.TCPSite(runner, bind_host, bind_port).start()
        runtime.ready = True
        if hasattr(runtime, "listener_error"):
            runtime.listener_error = None
        runtime.wake()
        while True:
            if stop_event is not None:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=60.0)
                    break
                except TimeoutError:
                    pass
            else:
                await asyncio.sleep(60)
            await asyncio.to_thread(runtime.ledger.expire)
    except OSError as exc:
        if hasattr(runtime, "listener_error"):
            runtime.listener_error = (
                f"A2A callback listener unavailable on {bind_host}:{bind_port} "
                f"({type(exc).__name__})"
            )
        log.error("A2A callback listener unavailable on %s:%d", bind_host, bind_port)
    finally:
        runtime.ready = False
        await runner.cleanup()
