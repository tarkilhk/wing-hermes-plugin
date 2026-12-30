"""Supervised default-profile host broker for multi-profile async A2A delegation."""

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
from pathlib import Path

from . import delivery, discovery, store, transport
from . import ledger as ledger_mod

log = logging.getLogger(__name__)
_MAX_RPC_BYTES = 65536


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
    """Owns the single callback listener, SQLite ledger, and local Unix socket on default."""

    def __init__(
        self,
        ctx=None,
        *,
        default_home: Path | None = None,
        host: str | None = None,
        port: int | None = None,
        is_gateway_fn=None,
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

    def wake(self, key: str | None = None) -> None:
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
        # Retry lock acquisition while active so a replacement broker cleanly
        # takes over when an earlier instance stops during concurrent reload.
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

    def _handle_rpc(self, payload: dict) -> dict:
        action = payload.get("action")
        if action == "status":
            return self._rpc_status()
        if action == "list_allowed":
            return self._rpc_list_allowed(payload)
        if action == "dispatch":
            return self._rpc_dispatch(payload)
        return {"error": "Unsupported broker action."}

    def _rpc_status(self) -> dict:
        callback_base_url = ""
        try:
            config = store.load_runtime_config(self.default_home)
            raw_base = config.get("callback_base_url", "")
            if isinstance(raw_base, str):
                callback_base_url = raw_base
        except Exception as exc:
            return {
                "ready": False,
                "callback_base_url": "",
                "listener_error": self.listener_error or f"Invalid configuration ({exc})",
            }
        return {
            "ready": bool(self.ready),
            "callback_base_url": callback_base_url,
            "listener_error": self.listener_error,
        }

    def _rpc_list_allowed(self, payload: dict) -> dict:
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
        return {
            "agents": allowed,
            "receiver_ready": bool(
                self.ready and isinstance(callback_base_url, str) and callback_base_url
            ),
        }

    def _rpc_dispatch(self, payload: dict) -> dict:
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
            return {"error": "Choose a configured async agent.", "agents": allowed}

        if not self.ready:
            return {
                "error": (
                    "Callback receiver unavailable. Check the gateway and restart after "
                    "configuration."
                )
            }

        try:
            callback_base = store.validate_origin(config.get("callback_base_url", ""))
            agent_url = store.validate_origin(agent_cfg.get("url", ""), agent=True)
        except ValueError as exc:
            return {"error": str(exc)}
        callback = callback_base + transport.PATH

        bearer = agent_cfg.get("secret")
        if not isinstance(bearer, str) or not bearer.strip() or "${" in bearer:
            return {"error": "Agent authentication is not configured."}
        if task and bearer in task:
            return {"error": "Remove sensitive data before delegating."}

        try:
            pinned_origin = discovery.agent_origin(agent_url)
            key, message = self.ledger.prepare(
                origin_profile,
                agent,
                pinned_origin,
                callback,
                session_id,
                task,
                follow_up_to,
                retry_id,
            )
        except (ValueError, discovery.DiscoveryError) as exc:
            return {"error": str(exc)}

        try:
            status, task_id = transport.send(pinned_origin, bearer, key, message, callback)
        except discovery.DiscoveryError:
            if not retry_id:
                self.ledger.sent(key, "rejected")
                return {"error": "No task sent. Check agent access and A2A 1.0 push support."}
            status, task_id = "uncertain", None
        except Exception as exc:  # An acknowledgement can be lost after durable acceptance.
            log.warning("Unconfirmed A2A send %s (%s)", key, type(exc).__name__)
            status, task_id = "uncertain", None

        # The first send may already have been accepted.
        if retry_id and status == "rejected":
            status = "uncertain"
        final_status = self.ledger.sent(key, status, task_id)
        return {"request_id": key, "status": final_status}


def call_broker(default_home: Path | None, payload: dict, timeout: float = 30.0) -> dict:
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


def receiver_status(default_home: Path | None = None) -> dict:
    """Query the local host broker for live callback receiver readiness."""
    resp = call_broker(default_home, {"action": "status"}, timeout=2.0)
    if resp.get("broker_unavailable"):
        return {"ready": False, "error": resp.get("error")}
    return {
        "ready": bool(resp.get("ready")),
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
