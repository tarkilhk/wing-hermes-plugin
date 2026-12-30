"""Narrow A2A v1.0 JSON-RPC client and private push notification receiver."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from uuid import uuid4

from . import discovery
from .ledger import Refusal

PATH = "/a2a/notifications"
PORT = 8644
log = logging.getLogger(__name__)


def request(key: str, message: str, callback: str, tenant: str | None = None) -> dict:
    config = {"url": callback}
    params = {
        "message": {
            "messageId": key,
            "contextId": key,
            "role": "ROLE_USER",
            "parts": [{"mediaType": "text/plain", "text": message}],
        },
        "configuration": {
            "returnImmediately": True,
            "taskPushNotificationConfig": config,
        },
    }
    if tenant:
        params["tenant"] = config["tenant"] = tenant
    return {
        "jsonrpc": "2.0",
        "id": uuid4().hex,
        "method": "SendMessage",
        "params": params,
    }


def send(origin: str, bearer: str, key: str, message: str, callback: str) -> tuple[str, str | None]:
    with discovery.client(bearer) as client:
        url, tenant = discovery.discover(client, origin)
        body = request(key, message, callback, tenant)
        with client.stream("POST", url, json=body) as response:
            if response.status_code in (400, 401, 403, 404, 405, 413, 415, 422):
                return "rejected", None
            reply = discovery.read_json(response)
        if reply["jsonrpc"] != "2.0" or reply["id"] != body["id"]:
            raise ValueError("Unmatched acknowledgement.")
        if "error" in reply:
            if reply["error"]["code"] in (-32600, -32601, -32602):
                return "rejected", None
            raise ValueError("Unconfirmed send.")
        task = reply["result"]["task"]
        if (
            task["contextId"] != key
            or not isinstance(task["id"], str)
            or not task["id"].strip()
            or task["status"]["state"] not in ("TASK_STATE_WORKING", "TASK_STATE_SUBMITTED")
        ):
            raise ValueError("Invalid task acknowledgement.")
        return "accepted", task["id"]


def receiver(runtime):
    from aiohttp import web

    async def receive(http_request):
        signatures = http_request.headers.getall("X-A2A-Signature", [])
        if len(signatures) != 1 or not re.fullmatch(r"sha256=[0-9a-f]{64}", signatures[0]):
            return web.Response(status=401)
        if (
            http_request.content_type != "application/a2a+json"
            or "Content-Encoding" in http_request.headers
        ):
            return web.Response(status=415)
        try:
            body = await asyncio.wait_for(http_request.read(), timeout=10)
            key = await asyncio.to_thread(
                runtime.ledger.receive, signatures[0], body, runtime.secrets()
            )
        except Refusal as exc:
            return web.Response(status=exc.status)
        except TimeoutError:
            return web.Response(status=408)
        if key:
            runtime.wake(key)
            return web.json_response({"status": "accepted"}, status=202)
        return web.json_response({"status": "duplicate"})

    app = web.Application(client_max_size=16385)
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
            runtime.listener_error = f"A2A callback listener unavailable on {bind_host}:{bind_port} ({type(exc).__name__})"
        log.error("A2A callback listener unavailable on %s:%d", bind_host, bind_port)
    finally:
        runtime.ready = False
        await runner.cleanup()
