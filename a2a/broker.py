"""Supervised default-profile host broker for multi-profile standard A2A async delegation."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import json
import logging
import os
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any

from . import delivery, discovery, hermes_bridge, store, transport
from . import ledger as ledger_mod

log = logging.getLogger(__name__)
_MAX_RPC_BYTES = 65536
# Tapered ~30-minute auto-poll budget for polling peers (26 checks total, then pauses cleanly).
_POLL_SCHEDULE_SECONDS: tuple[float, ...] = (
    2.0,
    3.0,
    5.0,
    8.0,
    12.0,
    15.0,
    20.0,
    30.0,
    30.0,
    30.0,
    30.0,
    30.0,
    30.0,
    30.0,
    30.0,
    60.0,
    60.0,
    60.0,
    60.0,
    120.0,
    120.0,
    120.0,
    120.0,
    300.0,
    300.0,
    300.0,
)
# Sparse safety-net schedule for push peers: silent for 5 min, then 4 checks at 5m/15m/30m/60m.
_PUSH_SAFETY_SCHEDULE_SECONDS: tuple[float, ...] = (300.0, 600.0, 900.0, 1800.0)
_MAX_CONSECUTIVE_POLL_ERRORS = 5
_MAX_ACTIVE_POLLERS = 20
_DEFAULT_ACK_WAIT_SECONDS = 1.5


def _ctx_attr(ctx, name: str, default=None):
    if ctx is None:
        return default
    value = getattr(ctx, name, default)
    if callable(value):
        try:
            return value()
        except Exception:
            return default
    return value


def _profile_name(ctx) -> str | None:
    name = _ctx_attr(ctx, "profile_name")
    if isinstance(name, str) and name:
        return name
    services = getattr(ctx, "services", None)
    svc_name = _ctx_attr(services, "profile")
    if isinstance(svc_name, str) and svc_name:
        return svc_name
    return None


def _is_gateway(ctx) -> bool:
    role = _ctx_attr(ctx, "process_role")
    if role == "gateway":
        return True
    services = getattr(ctx, "services", None)
    return _ctx_attr(services, "process_role") == "gateway"


def _peer_uid_matches(sock: socket.socket | None) -> bool:
    if sock is None or not hasattr(socket, "SO_PEERCRED"):
        return True
    try:
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", creds)
        return uid == os.getuid()
    except OSError:
        return False


def _probe_and_clear_stale_socket(sock_path: Path) -> str | None:
    """Return None if safe to bind sock_path, or an error string if already live."""
    if not sock_path.exists() and not sock_path.is_symlink():
        return None
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.5)
    try:
        probe.connect(str(sock_path))
    except ConnectionRefusedError:
        try:
            sock_path.unlink(missing_ok=True)
        except OSError as exc:
            return f"Unable to remove stale broker socket ({type(exc).__name__})."
        return None
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"Broker socket path unavailable ({type(exc).__name__})."
    else:
        return "Another remote agent broker is already listening on the broker socket."
    finally:
        try:
            probe.close()
        except OSError:
            pass


class HostBroker:
    """Owns the callback receiver, GetTask poller, SQLite ledger, and Unix socket on default."""

    def __init__(
        self,
        ctx=None,
        *,
        default_home: Path | None = None,
        host: str | None = None,
        port: int | None = None,
        is_gateway_fn=None,
        ack_wait: float = _DEFAULT_ACK_WAIT_SECONDS,
        poll_backoff: tuple[float, ...] = _POLL_SCHEDULE_SECONDS,
        push_safety_schedule: tuple[float, ...] = _PUSH_SAFETY_SCHEDULE_SECONDS,
    ):
        self.ctx = ctx
        self.default_home = (
            Path(default_home) if default_home is not None else store.default_hermes_home()
        )
        self.host = host if host is not None else os.environ.get("HERMES_A2A_BIND", "127.0.0.1")
        if port is not None:
            self.port = int(port)
        else:
            raw_port = os.environ.get("HERMES_A2A_PORT")
            try:
                self.port = int(raw_port) if raw_port else transport.PORT
            except ValueError:
                self.port = transport.PORT
        self._is_gateway_fn = is_gateway_fn or (lambda: _is_gateway(ctx))
        self._ack_wait = max(0.05, float(ack_wait))
        self._poll_backoff = poll_backoff
        self._push_safety_schedule = push_safety_schedule

        self.ledger: ledger_mod.Ledger | None = None
        self.ready: bool = False
        self.listener_error: str | None = None
        self._bound_socket: bool = False

        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None
        self._stopping = threading.Event()
        self._started = threading.Event()
        self._lock_file = None
        self._delivering: set[str] = set()
        self._poll_tasks: dict[str, asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()

    def is_gateway(self) -> bool:
        try:
            return bool(self._is_gateway_fn())
        except Exception:
            return False

    def secrets(self) -> dict[str, str]:
        try:
            config = store.load_runtime_config(self.default_home)
        except Exception as exc:
            log.warning("Failed to load A2A runtime config for secrets (%s)", type(exc).__name__)
            return {}
        agents = config.get("agents") or {}
        return {
            name: cfg["secret"]
            for name, cfg in agents.items()
            if isinstance(cfg, dict)
            and isinstance(cfg.get("secret"), str)
            and cfg["secret"].strip()
            and "${" not in cfg["secret"]
        }

    def _resolve_peer_for_row(self, row: dict[str, Any]) -> tuple[str | None, bool]:
        """Resolve bearer token ONLY if the agent is still configured at the same URL origin.

        Prevents disclosing a rotated peer's bearer token to a previously persisted RPC URL.
        """
        agent_name = row.get("agent")
        row_rpc_url = row.get("rpc_url")
        if not isinstance(agent_name, str) or not agent_name.strip():
            return None, False
        if not isinstance(row_rpc_url, str) or not row_rpc_url.strip():
            return None, False
        try:
            config = store.load_runtime_config(self.default_home)
        except Exception:
            return None, False
        agents = config.get("agents") or {}
        cfg = agents.get(agent_name)
        if not isinstance(cfg, dict):
            return None, False
        current_url = cfg.get("url")
        if not isinstance(current_url, str) or not current_url.strip():
            return None, False
        try:
            if discovery.agent_origin(current_url) != discovery.agent_origin(row_rpc_url):
                return None, False
        except Exception:
            return None, False
        raw_secret = cfg.get("secret")
        bearer = (
            raw_secret.strip()
            if isinstance(raw_secret, str) and raw_secret.strip() and "${" not in raw_secret
            else None
        )
        return bearer, True

    def wake(self, key: str | None = None) -> None:
        if key:
            self._cancel_poll(key)
        if self.ledger is None or self._loop is None or self._loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            self._schedule_recovery(key)
        else:
            try:
                self._loop.call_soon_threadsafe(self._schedule_recovery, key)
            except RuntimeError:
                pass

    def _schedule_recovery(self, key: str | None = None) -> None:
        if self.ledger is None or self._loop is None or self._stopping.is_set():
            return
        rows = [row for row in self.ledger.pending(key) if row["id"] not in self._delivering]
        if not rows:
            return
        ids = {row["id"] for row in rows}
        self._delivering.update(ids)

        async def _run():
            try:
                await delivery.recover(
                    self.is_gateway,
                    lambda profile: store.resolve_profile_home(profile, self.default_home),
                    self.ledger,
                    rows,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("A2A delivery recovery error (%s)", type(exc).__name__)
            finally:
                self._delivering.difference_update(ids)

        task = self._loop.create_task(_run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _schedule_poll(self, request_id: str) -> None:
        if self.ledger is None or self._loop is None or self._loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            self._start_poll_task(request_id)
        else:
            try:
                self._loop.call_soon_threadsafe(self._start_poll_task, request_id)
            except RuntimeError:
                pass

    def _cancel_poll(self, request_id: str) -> None:
        if self._loop is None or self._loop.is_closed():
            return

        def _do_cancel() -> None:
            task = self._poll_tasks.pop(request_id, None)
            if task is not None and not task.done():
                task.cancel()

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            _do_cancel()
        else:
            try:
                self._loop.call_soon_threadsafe(_do_cancel)
            except RuntimeError:
                pass

    def _start_poll_task(self, request_id: str) -> None:
        if self.ledger is None or self._loop is None or self._stopping.is_set():
            return
        existing = self._poll_tasks.get(request_id)
        if existing is not None and not existing.done():
            return
        if len(self._poll_tasks) >= _MAX_ACTIVE_POLLERS:
            self.ledger.record_poll_tick(
                request_id,
                poll_state="paused",
                poll_error="Active poll limit reached; check manually.",
            )
            return

        async def _poll_loop():
            consecutive_errors = 0
            try:
                row = await asyncio.to_thread(self.ledger.get_request, request_id)
                if (
                    row is None
                    or row["delivery_status"] != "accepted"
                    or not row.get("task_id")
                    or not row.get("rpc_url")
                ):
                    return
                push_registered = bool(row.get("push_registered"))
                schedule = self._push_safety_schedule if push_registered else self._poll_backoff

                for wait_s in schedule:
                    if self._stopping.is_set():
                        return
                    assert self._stop_event is not None
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=wait_s)
                        return
                    except TimeoutError:
                        pass

                    row = await asyncio.to_thread(self.ledger.get_request, request_id)
                    if (
                        row is None
                        or row["delivery_status"] != "accepted"
                        or row.get("poll_state") not in (None, "active")
                        or not row.get("task_id")
                        or not row.get("rpc_url")
                    ):
                        return
                    if row["expires"] <= time.time():
                        await asyncio.to_thread(self.ledger.expire)
                        return

                    bearer, peer_matches = await asyncio.to_thread(self._resolve_peer_for_row, row)
                    if not peer_matches:
                        msg = (
                            "Remote agent was removed or its URL changed; "
                            "stopped polling previous endpoint."
                        )
                        if await asyncio.to_thread(
                            self.ledger.record_failure,
                            request_id,
                            msg,
                            source="status poll (GetTask)",
                        ):
                            self.wake(request_id)
                        return
                    try:
                        task_obj = await asyncio.to_thread(
                            transport.get_task,
                            row["rpc_url"],
                            bearer,
                            row["task_id"],
                            tenant=row.get("tenant") or "",
                            protocol_version=row.get("protocol_version") or "1.0",
                        )
                    except transport.GetTaskError as exc:
                        if exc.definitive:
                            log.warning(
                                "A2A definitive GetTask failure for %s: %s", request_id, exc
                            )
                            if await asyncio.to_thread(
                                self.ledger.record_failure,
                                request_id,
                                str(exc),
                                source="status poll (GetTask)",
                            ):
                                self.wake(request_id)
                            return
                        consecutive_errors += 1
                        if consecutive_errors >= _MAX_CONSECUTIVE_POLL_ERRORS:
                            await asyncio.to_thread(
                                self.ledger.record_poll_tick,
                                request_id,
                                poll_state="paused",
                                poll_error=(
                                    f"Paused after {_MAX_CONSECUTIVE_POLL_ERRORS} connection errors."
                                ),
                            )
                            return
                        await asyncio.to_thread(
                            self.ledger.record_poll_tick,
                            request_id,
                            poll_error=str(exc),
                        )
                        continue
                    except Exception as exc:
                        consecutive_errors += 1
                        log.debug(
                            "A2A GetTask poll error for %s (%s)", request_id, type(exc).__name__
                        )
                        err_msg = transport.describe_error(
                            exc, timeout=15.0, secret_to_scrub=bearer
                        )
                        if consecutive_errors >= _MAX_CONSECUTIVE_POLL_ERRORS:
                            await asyncio.to_thread(
                                self.ledger.record_poll_tick,
                                request_id,
                                poll_state="paused",
                                poll_error=(
                                    f"Paused after {_MAX_CONSECUTIVE_POLL_ERRORS} errors: {err_msg}"
                                ),
                            )
                            return
                        await asyncio.to_thread(
                            self.ledger.record_poll_tick,
                            request_id,
                            poll_error=err_msg,
                        )
                        continue

                    consecutive_errors = 0
                    status = task_obj.get("status") if isinstance(task_obj, dict) else {}
                    state = hermes_bridge.normalize_state(
                        status.get("state") if isinstance(status, dict) else ""
                    )
                    if state in hermes_bridge.DELIVERABLE_STATES:
                        committed = await asyncio.to_thread(
                            self.ledger.record_result,
                            request_id,
                            task_obj,
                            task_id=str(task_obj.get("id") or row["task_id"]),
                            remote_context_id=str(
                                task_obj.get("contextId") or row.get("remote_context_id") or ""
                            ),
                            secret_to_scrub=bearer,
                            source="status poll (GetTask)",
                        )
                        if committed:
                            self.wake(request_id)
                        return
                    progress = (
                        hermes_bridge.extract_text(status.get("message") or {})
                        if isinstance(status, dict)
                        else ""
                    )
                    await asyncio.to_thread(
                        self.ledger.record_poll_tick,
                        request_id,
                        status_text=progress or None,
                        clear_error=True,
                    )

                # Schedule exhausted: pause cleanly (polling) or stop safety-net (push) without failing!
                final_poll_state = "stopped" if push_registered else "paused"
                await asyncio.to_thread(
                    self.ledger.record_poll_tick,
                    request_id,
                    poll_state=final_poll_state,
                    clear_error=True,
                )
            except asyncio.CancelledError:
                raise
            finally:
                self._poll_tasks.pop(request_id, None)

        task = self._loop.create_task(_poll_loop())
        self._poll_tasks[request_id] = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _resume_pollers(self) -> None:
        if self.ledger is None:
            return
        for row in self.ledger.pollable():
            self._schedule_poll(row["id"])

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stopping.clear()
        self._started.clear()
        self._thread = threading.Thread(
            target=self._run_thread,
            name="wing-a2a-broker",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stopping.set()
        loop = self._loop
        stop_event = self._stop_event
        if loop is not None and stop_event is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stop_event.set)
            except RuntimeError:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive() and threading.current_thread() is not thread:
            thread.join(timeout=min(max(timeout, 0.1), 3.0))

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._stop_event = asyncio.Event()
        if self._stopping.is_set():
            self._stop_event.set()
        try:
            loop.run_until_complete(self._serve())
        except Exception as exc:
            self.listener_error = f"A2A host broker stopped unexpectedly ({type(exc).__name__})."
            log.warning("A2A host broker thread error (%s)", type(exc).__name__)
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            finally:
                self._started.set()
                loop.close()

    def _acquire_lock(self) -> bool:
        lock_path = store.broker_lock_path(self.default_home)
        lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        lock_file = os.fdopen(fd, "r+")
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            lock_file.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                self.listener_error = "Another remote agent broker instance is already active."
                log.info("A2A host broker lock already held; skipping duplicate startup.")
                return False
            self.listener_error = f"Unable to lock A2A host broker ({type(exc).__name__})."
            log.warning("A2A host broker lock failed (%s)", type(exc).__name__)
            return False
        self._lock_file = lock_file
        return True

    def _release_lock(self) -> None:
        lock_file = self._lock_file
        self._lock_file = None
        if lock_file is None:
            return
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            lock_file.close()
        except OSError:
            pass

    async def _wait_for_gateway(self) -> bool:
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            if self.is_gateway():
                return True
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=0.5)
                return False
            except TimeoutError:
                continue
        return False

    async def _serve(self) -> None:
        assert self._stop_event is not None
        if not await self._wait_for_gateway():
            return
        while not self._acquire_lock():
            self._started.set()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=0.5)
                return
            except TimeoutError:
                continue

        unix_server = None
        http_runner = None
        sock_path = store.broker_socket_path(self.default_home)
        try:
            data_dir = store.a2a_data_dir(self.default_home)
            data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.ledger = ledger_mod.Ledger(data_dir)

            stale_error = _probe_and_clear_stale_socket(sock_path)
            if stale_error is not None:
                self.listener_error = stale_error
                log.warning("A2A host broker socket unavailable: %s", stale_error)
                self._started.set()
                return

            try:
                unix_server = await asyncio.start_unix_server(
                    self._handle_client, path=str(sock_path)
                )
                os.chmod(sock_path, 0o600)
                self._bound_socket = True
            except OSError as exc:
                self.listener_error = f"A2A broker socket bind failed ({type(exc).__name__})."
                log.error("A2A broker socket bind failed (%s)", type(exc).__name__)
                self._started.set()
                return

            try:
                from aiohttp import web

                http_runner = web.AppRunner(
                    transport.receiver(self), access_log=None, auto_decompress=False
                )
                await http_runner.setup()
                await web.TCPSite(http_runner, self.host, self.port).start()
                self.ready = True
                self.listener_error = None
            except Exception as exc:
                self.ready = False
                self.listener_error = (
                    f"A2A callback listener unavailable on {self.host}:{self.port} "
                    f"({type(exc).__name__})"
                )
                log.error(
                    "A2A callback listener unavailable on %s:%d (%s)",
                    self.host,
                    self.port,
                    type(exc).__name__,
                )
                if http_runner is not None:
                    try:
                        await http_runner.cleanup()
                    except Exception:
                        pass
                    http_runner = None

            self._started.set()
            self.wake()
            self._resume_pollers()

            while not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=60.0)
                    break
                except TimeoutError:
                    if self.ledger is not None:
                        await asyncio.to_thread(self.ledger.expire)
        finally:
            self.ready = False
            for task in list(self._tasks):
                task.cancel()
            if self._tasks:
                await asyncio.gather(*list(self._tasks), return_exceptions=True)
            self._poll_tasks.clear()
            if http_runner is not None:
                try:
                    await http_runner.cleanup()
                except Exception:
                    pass
            if unix_server is not None:
                unix_server.close()
                try:
                    await unix_server.wait_closed()
                except Exception:
                    pass
            if self._bound_socket:
                self._bound_socket = False
                try:
                    sock_path.unlink(missing_ok=True)
                except OSError:
                    pass
            self._release_lock()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            sock = writer.get_extra_info("socket")
            if not _peer_uid_matches(sock):
                log.warning("Rejected A2A broker connection from mismatched UID")
                return
            try:
                raw = await asyncio.wait_for(reader.readline(), timeout=10.0)
            except TimeoutError:
                return
            if not raw:
                return
            if len(raw) > _MAX_RPC_BYTES:
                response = {"error": "Broker request too large."}
            else:
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    response = {"error": "Invalid JSON broker request."}
                else:
                    if not isinstance(payload, dict):
                        response = {"error": "Broker request must be a JSON object."}
                    else:
                        response = await asyncio.to_thread(self._handle_rpc, payload)
            data = json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            writer.write(data + b"\n")
            await writer.drain()
        except Exception as exc:
            log.warning("A2A broker client handling error (%s)", type(exc).__name__)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    def _handle_rpc(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = payload.get("action")
        if action == "status":
            return self._rpc_status()
        if action == "list_allowed":
            return self._rpc_list_allowed(payload)
        if action == "dispatch":
            return self._rpc_dispatch(payload)
        if action == "cancel":
            return self._rpc_cancel(payload)
        if action == "check":
            return self._rpc_check(payload)
        return {"error": "Unsupported broker action."}

    def _rpc_status(self) -> dict[str, Any]:
        callback_base_url = ""
        try:
            config = store.load_runtime_config(self.default_home)
            raw_base = config.get("callback_base_url", "")
            if isinstance(raw_base, str):
                callback_base_url = raw_base
        except Exception as exc:
            return {
                "ready": False,
                "push_enabled": False,
                "callback_base_url": "",
                "listener_error": self.listener_error or f"Invalid configuration ({exc})",
            }
        push_enabled = bool(self.ready and callback_base_url)
        return {
            "ready": bool(self._bound_socket),
            "push_enabled": push_enabled,
            "callback_base_url": callback_base_url,
            "listener_error": self.listener_error if callback_base_url and not self.ready else None,
        }

    def _rpc_list_allowed(self, payload: dict[str, Any]) -> dict[str, Any]:
        origin_profile = payload.get("origin_profile")
        if not isinstance(origin_profile, str) or not origin_profile.strip():
            return {"error": "Missing origin profile."}
        try:
            config = store.load_runtime_config(self.default_home)
        except Exception as exc:
            return {"error": str(exc)}
        agents = config.get("agents") or {}
        allowed = [
            name
            for name, cfg in agents.items()
            if isinstance(cfg, dict) and origin_profile in (cfg.get("allowed_profiles") or [])
        ]
        callback_base_url = config.get("callback_base_url") or ""
        push_enabled = bool(self.ready and isinstance(callback_base_url, str) and callback_base_url)
        return {
            "agents": allowed,
            "broker_ready": bool(self._bound_socket),
            "receiver_ready": bool(self._bound_socket),
            "push_enabled": push_enabled,
        }

    def _rpc_cancel(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.ledger is None:
            return {"error": "Remote agent host broker is not ready."}
        request_id = payload.get("request_id")
        origin_profile = payload.get("origin_profile")
        session_id = payload.get("session_id")
        if not isinstance(request_id, str) or not request_id.strip():
            return {"error": "Missing request_id."}
        key = request_id.strip()
        scoped_profile = (
            origin_profile.strip()
            if isinstance(origin_profile, str) and origin_profile.strip()
            else None
        )
        scoped_session = (
            session_id.strip() if isinstance(session_id, str) and session_id.strip() else None
        )
        canceled = self.ledger.cancel(
            key,
            origin_profile=scoped_profile,
            session_id=scoped_session,
        )
        if canceled is None:
            return {"error": "Active delegation not found or already finished."}
        self._cancel_poll(key)
        if canceled.get("task_id") and canceled.get("rpc_url"):
            bearer, peer_matches = self._resolve_peer_for_row(canceled)
            if peer_matches:
                rpc_url = canceled["rpc_url"]
                task_id = canceled["task_id"]
                tenant = canceled.get("tenant") or ""
                proto_ver = canceled.get("protocol_version") or "1.0"

                def _notify_peer_cancel() -> None:
                    try:
                        transport.cancel_task(
                            rpc_url,
                            bearer,
                            task_id,
                            tenant=tenant,
                            protocol_version=proto_ver,
                        )
                    except Exception as exc:
                        log.debug("A2A CancelTask error for %s (%s)", key, type(exc).__name__)

                threading.Thread(
                    target=_notify_peer_cancel,
                    name=f"wing-a2a-cancel-{key[:8]}",
                    daemon=True,
                ).start()
        return {"request_id": key, "status": "canceled"}

    def _rpc_check(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run one immediate on-demand GetTask pull for an active or paused delegation."""
        if self.ledger is None:
            return {"error": "Remote agent host broker is not ready."}
        request_id = payload.get("request_id")
        origin_profile = payload.get("origin_profile")
        resume_polling = bool(payload.get("resume_polling", False))
        if not isinstance(request_id, str) or not request_id.strip():
            return {"error": "Missing request_id."}
        key = request_id.strip()
        row = self.ledger.get_request(key)
        if row is None:
            return {"error": "Delegation not found."}
        if (
            isinstance(origin_profile, str)
            and origin_profile.strip()
            and row["origin_profile"] != origin_profile.strip()
        ):
            return {"error": "Delegation not found."}

        if row["delivery_status"] in ("pending", "delivered", "canceled", "rejected", "expired"):
            return {
                "request_id": key,
                "delivery_status": row["delivery_status"],
                "report_outcome": row.get("report_outcome"),
                "poll_state": row.get("poll_state"),
                "last_checked_at": row.get("last_checked_at"),
                "delivered": row["delivery_status"] in ("pending", "delivered"),
            }

        if not row.get("task_id") or not row.get("rpc_url"):
            return {
                "error": (
                    "This delegation does not have a remote task ID for polling "
                    "(sync-only peer or still initializing)."
                )
            }

        bearer, peer_matches = self._resolve_peer_for_row(row)
        if not peer_matches:
            return {
                "error": (
                    "Remote agent was removed or its URL changed; "
                    "cannot check the previous endpoint."
                )
            }
        try:
            task_obj = transport.get_task(
                row["rpc_url"],
                bearer,
                row["task_id"],
                tenant=row.get("tenant") or "",
                protocol_version=row.get("protocol_version") or "1.0",
            )
        except transport.GetTaskError as exc:
            if exc.definitive:
                self._cancel_poll(key)
                if self.ledger.record_failure(key, str(exc), source="manual status check"):
                    self.wake(key)
                return {
                    "request_id": key,
                    "delivery_status": "pending",
                    "report_outcome": "failed",
                    "poll_state": "stopped",
                    "error": str(exc),
                }
            checked_at = self.ledger.record_poll_tick(key, poll_error=str(exc))
            return {
                "error": str(exc),
                "last_checked_at": checked_at,
            }
        except Exception as exc:
            msg = transport.describe_error(exc, timeout=15.0, secret_to_scrub=bearer)
            checked_at = self.ledger.record_poll_tick(key, poll_error=msg)
            return {"error": msg, "last_checked_at": checked_at}

        status = task_obj.get("status") if isinstance(task_obj, dict) else {}
        state = hermes_bridge.normalize_state(
            status.get("state") if isinstance(status, dict) else ""
        )
        if state in hermes_bridge.DELIVERABLE_STATES:
            self._cancel_poll(key)
            committed = self.ledger.record_result(
                key,
                task_obj,
                task_id=str(task_obj.get("id") or row["task_id"]),
                remote_context_id=str(
                    task_obj.get("contextId") or row.get("remote_context_id") or ""
                ),
                secret_to_scrub=bearer,
                source="manual status check",
            )
            if committed:
                self.wake(key)
            updated = self.ledger.get_request(key) or row
            return {
                "request_id": key,
                "delivery_status": updated["delivery_status"],
                "report_outcome": updated.get("report_outcome"),
                "poll_state": "stopped",
                "delivered": True,
            }

        progress = (
            hermes_bridge.extract_text(status.get("message") or {})
            if isinstance(status, dict)
            else ""
        )
        next_poll_state = "active" if resume_polling else row.get("poll_state")
        checked_at = self.ledger.record_poll_tick(
            key,
            status_text=progress or None,
            poll_state=next_poll_state,
            clear_error=True,
        )
        if resume_polling:
            self._schedule_poll(key)
        return {
            "request_id": key,
            "delivery_status": "accepted",
            "poll_state": next_poll_state,
            "status_text": progress or row.get("status_text"),
            "last_checked_at": checked_at,
            "delivered": False,
        }

    def _rpc_dispatch(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.ledger is None:
            return {"error": "Remote agent host broker is not ready."}
        origin_profile = payload.get("origin_profile")
        session_id = payload.get("session_id")
        agent = payload.get("agent", "")
        task = payload.get("task", "")
        follow_up_to = payload.get("follow_up_to", "")
        retry_id = payload.get("retry_id", "")

        if not isinstance(origin_profile, str) or not origin_profile.strip():
            return {"error": "Missing origin profile."}
        if not isinstance(session_id, str) or not session_id.strip():
            return {"error": "Missing session ID."}
        if not all(isinstance(v, str) for v in (agent, task, follow_up_to, retry_id)):
            return {"error": "Delegation arguments must be strings."}

        try:
            config = store.load_runtime_config(self.default_home)
        except Exception as exc:
            return {"error": str(exc)}

        agents = config.get("agents") or {}
        allowed = [
            name
            for name, cfg in agents.items()
            if isinstance(cfg, dict) and origin_profile in (cfg.get("allowed_profiles") or [])
        ]
        agent_cfg = agents.get(agent)
        if not isinstance(agent_cfg, dict) or origin_profile not in (
            agent_cfg.get("allowed_profiles") or []
        ):
            return {"error": "Choose a configured remote agent.", "agents": allowed}

        try:
            raw_base = (config.get("callback_base_url") or "").strip()
            callback = (
                store.validate_origin(raw_base) + transport.PATH
                if (raw_base and self.ready)
                else ""
            )
            agent_url = store.validate_agent_url(agent_cfg.get("url", ""))
        except ValueError as exc:
            return {"error": str(exc)}

        bearer = agent_cfg.get("secret")
        if isinstance(bearer, str) and bearer.strip() and "${" not in bearer:
            bearer = bearer.strip()
        else:
            bearer = None

        if bearer and task and bearer in task:
            return {"error": "Remove sensitive data before delegating."}

        timeout = float(agent_cfg.get("timeout") or store.DEFAULT_TIMEOUT)
        cfg_tenant = str(agent_cfg.get("tenant") or "")

        try:
            pinned_url = discovery.agent_origin(agent_url)
            key, remote_ctx, parent_task_id, push_token, task_text = self.ledger.prepare(
                origin_profile,
                agent,
                pinned_url,
                callback,
                session_id,
                task,
                follow_up_to,
                retry_id,
            )
        except (ValueError, discovery.DiscoveryError) as exc:
            return {"error": str(exc)}

        # Execute SendMessage in a background thread so synchronous/blocking A2A peers
        # (including stock Hermes plugins/platforms/a2a) still behave asynchronously in chat.
        done = threading.Event()
        handoff_lock = threading.Lock()
        holder: dict[str, Any] = {}
        handed_off = False

        def _worker() -> None:
            try:
                outcome = transport.send_message(
                    pinned_url,
                    bearer,
                    message_id=key,
                    context_id=remote_ctx,
                    task_text=task_text,
                    task_id=parent_task_id,
                    callback_url=callback,
                    push_token=push_token,
                    tenant=cfg_tenant,
                    timeout=timeout,
                )
                holder["outcome"] = outcome
            except discovery.DiscoveryError as exc:
                holder["discovery_error"] = str(exc)
            except Exception as exc:
                holder["error"] = exc
            finally:
                with handoff_lock:
                    done.set()
                    run_in_background = handed_off

            if not run_in_background:
                return

            # Background completion path (after _rpc_dispatch already returned "accepted").
            assert self.ledger is not None
            row_now = self.ledger.get_request(key)
            if row_now is None or row_now["delivery_status"] not in ("accepted", "uncertain"):
                return
            if "discovery_error" in holder:
                if self.ledger.record_failure(
                    key, holder["discovery_error"], source="background dispatch"
                ):
                    self.wake(key)
                return
            if "error" in holder:
                exc = holder["error"]
                detail = transport.describe_error(exc, timeout=timeout, secret_to_scrub=bearer)
                log.warning(
                    "Background A2A send failed %s (%s): %s", key, type(exc).__name__, detail
                )
                if self.ledger.record_failure(key, detail, source="background dispatch"):
                    self.wake(key)
                return
            outcome: transport.SendOutcome = holder["outcome"]
            self._apply_send_outcome(
                key,
                outcome,
                bearer,
                callback_configured=bool(callback),
                retry_id=retry_id,
                background=True,
            )

        worker = threading.Thread(
            target=_worker,
            name=f"wing-a2a-send-{key[:8]}",
            daemon=True,
        )
        worker.start()

        if not done.wait(timeout=self._ack_wait):
            with handoff_lock:
                if not done.is_set():
                    handed_off = True
                    final_status = self.ledger.sent(
                        key,
                        "accepted",
                        delivery_mode="sync",
                        poll_state="stopped",
                    )
                    return {
                        "request_id": key,
                        "status": final_status,
                        "delivery_mode": "sync",
                    }

        if "discovery_error" in holder:
            if not retry_id:
                self.ledger.sent(key, "rejected", error_summary=holder["discovery_error"])
                return {
                    "request_id": key,
                    "status": "rejected",
                    "error": holder["discovery_error"],
                }
            final_status = self.ledger.sent(key, "uncertain")
            self.ledger.record_poll_tick(key, poll_error=holder["discovery_error"])
            return {
                "request_id": key,
                "status": final_status,
                "error_detail": holder["discovery_error"],
            }

        if "error" in holder:
            exc = holder["error"]
            detail = transport.describe_error(exc, timeout=timeout, secret_to_scrub=bearer)
            log.warning("Unconfirmed A2A send %s (%s): %s", key, type(exc).__name__, detail)
            final_status = self.ledger.sent(key, "uncertain")
            self.ledger.record_poll_tick(key, poll_error=detail)
            return {"request_id": key, "status": final_status, "error_detail": detail}

        outcome = holder["outcome"]
        return self._apply_send_outcome(
            key,
            outcome,
            bearer,
            callback_configured=bool(callback),
            retry_id=retry_id,
            background=False,
        )

    def _apply_send_outcome(
        self,
        key: str,
        outcome: transport.SendOutcome,
        bearer: str | None,
        *,
        callback_configured: bool,
        retry_id: str,
        background: bool,
    ) -> dict[str, Any]:
        assert self.ledger is not None
        if outcome.kind == "rejected":
            err = outcome.error or "Remote agent rejected the task."
            if background:
                if self.ledger.record_failure(
                    key,
                    err,
                    source="background dispatch",
                ):
                    self.wake(key)
                return {"request_id": key, "status": "accepted"}
            if retry_id:
                final_status = self.ledger.sent(key, "uncertain")
                self.ledger.record_poll_tick(key, poll_error=err)
                return {"request_id": key, "status": final_status, "error_detail": err}
            self.ledger.sent(key, "rejected", error_summary=err)
            return {"request_id": key, "status": "rejected", "error": err}

        if outcome.kind == "terminal":
            self.ledger.sent(
                key,
                "accepted",
                outcome.task_id,
                remote_context_id=outcome.context_id or None,
                rpc_url=outcome.rpc_url or None,
                tenant=outcome.tenant or None,
                delivery_mode="sync",
                poll_state="stopped",
                protocol_version=outcome.protocol_version or None,
            )
            if outcome.payload and self.ledger.record_result(
                key,
                outcome.payload,
                task_id=outcome.task_id,
                remote_context_id=outcome.context_id or None,
                secret_to_scrub=bearer,
                source="SendMessage response",
            ):
                self.wake(key)
            return {"request_id": key, "status": "accepted", "delivery_mode": "sync"}

        # outcome.kind == "working"
        use_push = bool(callback_configured and outcome.push_supported)
        mode = "push" if use_push else "polling"
        final_status = self.ledger.sent(
            key,
            "accepted",
            outcome.task_id,
            remote_context_id=outcome.context_id or None,
            rpc_url=outcome.rpc_url or None,
            tenant=outcome.tenant or None,
            push_registered=use_push,
            delivery_mode=mode,
            poll_state="active",
            protocol_version=outcome.protocol_version or None,
        )
        if outcome.task_id and outcome.rpc_url:
            self._schedule_poll(key)
        return {"request_id": key, "status": final_status, "delivery_mode": mode}


def call_broker(
    default_home: Path | None, payload: dict[str, Any], timeout: float = 30.0
) -> dict[str, Any]:
    """Send one newline-delimited JSON RPC request to the local default-profile broker."""
    sock_path = store.broker_socket_path(default_home)
    wire = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(sock_path))
        sock.sendall(wire)
        chunks = bytearray()
        while len(chunks) <= _MAX_RPC_BYTES:
            chunk = sock.recv(4096)
            if not chunk:
                break
            chunks.extend(chunk)
            if b"\n" in chunk:
                break
        line = bytes(chunks).split(b"\n", 1)[0]
        if not line:
            return {
                "error": "Empty response from remote agent host broker.",
                "broker_unavailable": True,
            }
        data = json.loads(line.decode("utf-8"))
        if not isinstance(data, dict):
            return {"error": "Invalid response from remote agent host broker."}
        return data
    except (FileNotFoundError, ConnectionRefusedError, TimeoutError, OSError):
        return {
            "error": (
                "Remote agent host broker is unavailable. Ensure Wing Companion is enabled "
                "on the default profile."
            ),
            "broker_unavailable": True,
        }
    except (ValueError, UnicodeDecodeError):
        return {"error": "Invalid response from remote agent host broker."}
    finally:
        try:
            sock.close()
        except OSError:
            pass


def receiver_status(default_home: Path | None = None) -> dict[str, Any]:
    """Query the local host broker for live readiness and push receiver status."""
    resp = call_broker(default_home, {"action": "status"}, timeout=2.0)
    if resp.get("broker_unavailable"):
        return {"ready": False, "push_enabled": False, "error": resp.get("error")}
    return {
        "ready": bool(resp.get("ready")),
        "push_enabled": bool(resp.get("push_enabled")),
        "error": resp.get("listener_error") or resp.get("error"),
    }


def start_broker_if_default(ctx) -> HostBroker | None:
    """Start the supervised HostBroker on the default profile, isolating all errors."""
    try:
        if _profile_name(ctx) != "default":
            return None
        default_home = store.default_hermes_home()
        broker = HostBroker(ctx, default_home=default_home)
        broker.start()
        on_unload = getattr(ctx, "on_unload", None)
        if callable(on_unload):
            on_unload(broker.stop)
        else:
            on_cleanup = getattr(ctx, "on_cleanup", None)
            if callable(on_cleanup):
                on_cleanup(broker.stop)
        return broker
    except Exception as exc:
        log.warning("Failed to start A2A host broker (%s)", type(exc).__name__)
        return None
