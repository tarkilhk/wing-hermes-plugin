"""Comprehensive tests for Wing Companion's async A2A remote-agent subsystem."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import socket
import stat
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from conftest import make_app
from fastapi.testclient import TestClient

from a2a import broker, delivery, discovery, ledger, store, tool, transport

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture
def hermes_env(tmp_path, monkeypatch):
    default_home = tmp_path / "hermes"
    default_home.mkdir()
    (default_home / "config.yaml").write_text("platform_toolsets:\n  cli:\n    - hermes-cli\n")
    (default_home / "profiles" / "ops-bot" / "plugins" / "wing").mkdir(parents=True)
    (default_home / "profiles" / "ops-bot" / "config.yaml").write_text("{}\n")
    (default_home / "profiles" / "travel").mkdir(parents=True)
    (default_home / "profiles" / "travel" / "config.yaml").write_text("{}\n")
    (default_home / "plugins" / "wing").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    return default_home


def _sign(secret: str, payload: dict) -> tuple[bytes, str]:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sig = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return body, sig


def _task_callback(
    key: str,
    *,
    state: str = "TASK_STATE_COMPLETED",
    summary: str = "All partitions clean.",
    evidence: list[str] | None = None,
    question: str | None = None,
) -> dict:
    data: dict = {"summary": summary, "evidence": evidence if evidence is not None else []}
    if question is not None:
        data["question"] = question
    return {
        "task": {
            "id": key,
            "contextId": key,
            "status": {
                "state": state,
                "message": {
                    "messageId": "msg-1",
                    "role": "ROLE_AGENT",
                    "parts": [{"data": data}],
                },
            },
        }
    }


def test_config_never_writes_secret_reference_or_card_to_yaml(api, hermes_env):
    client = TestClient(make_app(api))
    initial = client.get("/api/plugins/wing/a2a/v1/config")
    assert initial.status_code == 200
    data = initial.json()
    assert data["scope"] == "host"
    assert data["agents"] == []
    rev = data["revision"]

    secret = "secret_token_for_pi_sre_123456"
    saved = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": rev,
            "callback_base_url": "https://gateway.example.org",
            "agents": [
                {
                    "agent": "pi-sre",
                    "url": "https://pi-sre.example.org",
                    "token": secret,
                    "allowed_profiles": ["default", "ops-bot"],
                    "appearance": {"shape": "hex", "color": "teal"},
                }
            ],
        },
    )
    assert saved.status_code == 200
    body = saved.json()
    assert body["revision"] != rev
    assert body["agents"][0]["has_secret"] is True
    assert "token" not in body["agents"][0]
    assert body["agents"][0]["allowed_profiles"] == ["default", "ops-bot"]

    # Raw YAML must NEVER contain `${...}` or the raw secret!
    raw_yaml = (hermes_env / "config.yaml").read_text()
    assert "${" not in raw_yaml
    assert secret not in raw_yaml
    assert "PI_SRE_A2A_BEARER" not in raw_yaml
    parsed = yaml.safe_load(raw_yaml)
    assert "wing_a2a" in parsed["platform_toolsets"]["cli"]

    # Secret lives strictly in default .env
    env_text = (hermes_env / ".env").read_text()
    assert f"PI_SRE_A2A_BEARER={secret}" in env_text

    # Changing URL without providing a fresh secret MUST be rejected (409)
    url_change_no_secret = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": body["revision"],
            "callback_base_url": "https://gateway.example.org",
            "agents": [
                {
                    "agent": "pi-sre",
                    "url": "https://evil.example.org",
                    "token": "",
                    "allowed_profiles": ["default", "ops-bot"],
                }
            ],
        },
    )
    assert url_change_no_secret.status_code == 409

    # Secret-only rotation MUST bump revision
    rotated = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": body["revision"],
            "callback_base_url": "https://gateway.example.org",
            "agents": [
                {
                    "agent": "pi-sre",
                    "url": "https://pi-sre.example.org",
                    "token": "rotated_secret_token_987654321",
                    "allowed_profiles": ["default", "ops-bot"],
                }
            ],
        },
    )
    assert rotated.status_code == 200
    assert rotated.json()["revision"] != body["revision"]

    # Stale revision rejected
    stale = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": body["revision"],
            "callback_base_url": "https://gateway.example.org",
            "agents": [],
        },
    )
    assert stale.status_code == 409


def test_avatar_upload_etag_and_profile_scoping(api, hermes_env, monkeypatch):
    client = TestClient(make_app(api))
    rev = client.get("/api/plugins/wing/a2a/v1/config").json()["revision"]
    client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": rev,
            "callback_base_url": "https://gateway.example.org",
            "agents": [
                {
                    "agent": "pi-sre",
                    "url": "https://pi-sre.example.org",
                    "token": "secret_token_for_pi_sre_123456",
                    "allowed_profiles": ["default", "ops-bot"],
                }
            ],
        },
    )

    # Reject non-image bytes
    bad = client.put(
        "/api/plugins/wing/a2a/v1/agents/pi-sre/avatar",
        content=b"not-an-image",
        headers={"Content-Type": "image/png"},
    )
    assert bad.status_code == 400

    # Upload PNG via base64 JSON
    uploaded = client.put(
        "/api/plugins/wing/a2a/v1/agents/pi-sre/avatar",
        json={"content_type": "image/png", "data_base64": base64.b64encode(PNG_BYTES).decode()},
    )
    assert uploaded.status_code == 200
    etag = uploaded.json()["avatar_hash"]
    assert etag

    got = client.get("/api/plugins/wing/a2a/v1/agents/pi-sre/avatar")
    assert got.status_code == 200
    assert got.content == PNG_BYTES
    assert got.headers["content-type"] == "image/png"

    # Secondary profile allowed -> sees pi-sre read-only and can read avatar
    monkeypatch.setenv("HERMES_HOME", str(hermes_env / "profiles" / "ops-bot"))
    ops_cfg = client.get("/api/plugins/wing/a2a/v1/config")
    assert ops_cfg.status_code == 200
    assert ops_cfg.json()["scope"] == "profile"
    assert ops_cfg.json()["writable"] is False
    assert [a["agent"] for a in ops_cfg.json()["agents"]] == ["pi-sre"]
    assert "url" not in ops_cfg.json()["agents"][0]
    assert client.get("/api/plugins/wing/a2a/v1/agents/pi-sre/avatar").status_code == 200

    # Non-default write rejected
    assert (
        client.put(
            "/api/plugins/wing/a2a/v1/config",
            json={"revision": "x", "callback_base_url": "", "agents": []},
        ).status_code
        == 409
    )

    # Secondary profile NOT in allowlist -> empty config and 404 avatar
    monkeypatch.setenv("HERMES_HOME", str(hermes_env / "profiles" / "travel"))
    travel_cfg = client.get("/api/plugins/wing/a2a/v1/config")
    assert travel_cfg.status_code == 200
    assert travel_cfg.json()["agents"] == []
    assert client.get("/api/plugins/wing/a2a/v1/agents/pi-sre/avatar").status_code == 404


def test_ledger_scoping_superseding_and_active_requests(tmp_path):
    db = ledger.Ledger(tmp_path / "a2a")
    secret = "secret_token_for_pi_sre_123456"

    # Prepare & accept on ops-bot
    key1, _ = db.prepare(
        "ops-bot",
        "pi-sre",
        "https://pi-sre.example.org",
        "https://gw.example.org/a2a/notifications",
        "sess-1",
        "Check error logs",
        "",
        "",
    )
    assert db.sent(key1, "accepted", key1) == "accepted"

    # Receive needs_input callback
    body, sig = _sign(
        secret,
        _task_callback(
            key1,
            state="TASK_STATE_INPUT_REQUIRED",
            summary="Prod has 14 errors.",
            evidence=["prod-loki"],
            question="Include dev-cluster?",
        ),
    )
    assert db.receive(sig, body, {"pi-sre": secret}) == key1
    db.finish(key1, "delivered")

    # Delivered needs_input remains in active_only until superseded
    active = db.list_requests(origin_profile="ops-bot", active_only=True)
    assert len(active) == 1
    assert active[0]["delivery_status"] == "delivered"
    assert active[0]["report_outcome"] == "needs_input"
    assert active[0]["question"] == "Include dev-cluster?"

    # Another profile cannot follow up on ops-bot's request!
    with pytest.raises(ValueError):
        db.prepare(
            "default",
            "pi-sre",
            "https://pi-sre.example.org",
            "https://gw.example.org/a2a/notifications",
            "sess-1",
            "Yes include dev",
            key1,
            "",
        )

    # Valid follow-up on ops-bot supersedes key1
    key2, _ = db.prepare(
        "ops-bot",
        "pi-sre",
        "https://pi-sre.example.org",
        "https://gw.example.org/a2a/notifications",
        "sess-1",
        "Yes include dev",
        key1,
        "",
    )
    assert db.sent(key2, "accepted", key2) == "accepted"
    active_after = db.list_requests(origin_profile="ops-bot", active_only=True)
    assert [r["id"] for r in active_after] == [key2]

    # Complete key2 -> active list clears!
    body2, sig2 = _sign(secret, _task_callback(key2, state="TASK_STATE_COMPLETED"))
    assert db.receive(sig2, body2, {"pi-sre": secret}) == key2
    db.finish(key2, "delivered")
    assert db.list_requests(origin_profile="ops-bot", active_only=True) == []


def test_host_broker_multi_profile_dispatch_and_revocation(api, hermes_env, monkeypatch):
    # Save config with pi-sre allowed for default and ops-bot via the real API
    secret = "secret_token_for_pi_sre_123456"
    client = TestClient(make_app(api))
    cfg_rev = client.get("/api/plugins/wing/a2a/v1/config").json()["revision"]
    saved = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": cfg_rev,
            "callback_base_url": "https://gateway.example.org",
            "agents": [
                {
                    "agent": "pi-sre",
                    "url": "https://pi-sre.example.org",
                    "token": secret,
                    "allowed_profiles": ["default", "ops-bot"],
                }
            ],
        },
    )
    assert saved.status_code == 200

    # Pick an ephemeral free port for the HTTP receiver
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    monkeypatch.setattr(transport, "PORT", port)

    sent_calls = []

    def fake_send(origin, bearer, key, message, callback):
        sent_calls.append((origin, bearer, key, message, callback))
        return "accepted", key

    monkeypatch.setattr(transport, "send", fake_send)

    hb = broker.HostBroker(default_home=hermes_env, port=port, is_gateway_fn=lambda: True)
    hb.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            st = broker.receiver_status(hermes_env)
            if st.get("ready"):
                break
            time.sleep(0.05)
        assert broker.receiver_status(hermes_env)["ready"] is True
        sock_mode = stat.S_IMODE(os.stat(store.broker_socket_path(hermes_env)).st_mode)
        assert sock_mode == 0o600

        # ops-bot dispatches through default broker without holding the secret!
        res = broker.call_broker(
            hermes_env,
            {
                "action": "dispatch",
                "origin_profile": "ops-bot",
                "session_id": "sess-ops",
                "agent": "pi-sre",
                "task": "Inspect nginx errors",
                "follow_up_to": "",
                "retry_id": "",
            },
        )
        assert res["status"] == "accepted"
        req_id = res["request_id"]
        assert sent_calls[0][1] == secret

        # travel profile is NOT allowed -> rejected immediately
        denied = broker.call_broker(
            hermes_env,
            {
                "action": "dispatch",
                "origin_profile": "travel",
                "session_id": "sess-travel",
                "agent": "pi-sre",
                "task": "Should fail",
                "follow_up_to": "",
                "retry_id": "",
            },
        )
        assert "error" in denied

        # Signed HTTP callback hits live aiohttp receiver -> 202 accepted, duplicate -> 200
        delivered_rows = []

        def fake_submit(target_home, row):
            delivered_rows.append((Path(target_home), dict(row)))

        monkeypatch.setattr(delivery, "submit", fake_submit)
        cb_body, cb_sig = _sign(secret, _task_callback(req_id))
        resp = httpx.post(
            f"http://127.0.0.1:{port}{transport.PATH}",
            content=cb_body,
            headers={"Content-Type": "application/a2a+json", "X-A2A-Signature": cb_sig},
        )
        assert resp.status_code == 202
        dup = httpx.post(
            f"http://127.0.0.1:{port}{transport.PATH}",
            content=cb_body,
            headers={"Content-Type": "application/a2a+json", "X-A2A-Signature": cb_sig},
        )
        assert dup.status_code == 200
        assert dup.json()["status"] == "duplicate"

        deadline = time.monotonic() + 5
        while not delivered_rows and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(delivered_rows) == 1
        assert delivered_rows[0][0].resolve() == (hermes_env / "profiles" / "ops-bot").resolve()
        assert delivered_rows[0][1]["session"] == "sess-ops"
    finally:
        hb.stop()
        assert not store.broker_socket_path(hermes_env).exists()


def test_register_does_not_require_running_event_loop_and_isolates_broker_errors(monkeypatch):
    import importlib.util
    import sys
    import uuid

    from conftest import ROOT

    pkg_name = f"wing_reg_test_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        ROOT / "__init__.py",
        submodule_search_locations=[str(ROOT)],
    )
    plugin_mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = plugin_mod
    spec.loader.exec_module(plugin_mod)
    a2a_mod = importlib.import_module(f"{pkg_name}.a2a")
    monkeypatch.setattr(
        a2a_mod,
        "start_broker_if_default",
        lambda _ctx: (_ for _ in ()).throw(RuntimeError("port busy")),
    )
    tools = []
    skills = []
    ctx = SimpleNamespace(
        profile_name="default",
        process_role="gateway",
        post_card=lambda *a, **k: {"ok": True},
        register_system_prompt_section=lambda *a, **k: None,
        register_hook=lambda *a, **k: None,
        register_skill=lambda name, *a, **k: skills.append(name),
        register_tool=lambda **kw: tools.append((kw["name"], kw["toolset"])),
    )
    try:
        plugin_mod.register(ctx)
    finally:
        for key in list(sys.modules):
            if key == pkg_name or key.startswith(pkg_name + "."):
                sys.modules.pop(key, None)
    assert ("delegate_async", "wing_a2a") in tools
    assert ("wing_present_ui", "wing_a2ui") in tools
    assert ("wing_email_draft", "wing_email") in tools
    assert "async" in skills


def test_discovery_sanitizes_untrusted_card_metadata():
    card = {
        "name": "Pi\x00 SRE \n\t Investigator",
        "description": "Checks logs ${SECRET_VAR} cleanly.",
        "capabilities": {"pushNotifications": True},
        "supportedInterfaces": [
            {
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
                "url": "https://pi-sre.example.org/a2a",
            }
        ],
        "skills": [{"id": "log-triage", "name": "Log Triage"}, {"id": "log-triage"}],
    }
    sanitized = discovery.sanitize_card(card)
    assert "\x00" not in sanitized["name"]
    assert (
        sanitized["skills"] == ["Log Triage", "log-triage"] or "Log Triage" in sanitized["skills"]
    )


def test_delegate_async_rejects_forbidden_contexts_without_calling_broker(hermes_env, monkeypatch):
    monkeypatch.setattr(
        broker,
        "call_broker",
        lambda *_a, **_k: pytest.fail("forbidden invocation must never contact broker"),
    )

    # 1. Cron execution via PluginContext.current_cron_execution()
    cron_ctx = SimpleNamespace(
        profile_name="default",
        process_role="gateway",
        current_cron_execution=lambda: object(),
        fork_origin=lambda: "",
        session_source=lambda: "local",
    )
    assert "cron" in json.loads(tool.delegate_async({}, ctx=cron_ctx, session_id="s1"))["error"]

    # 2. Forked conversation via PluginContext.fork_origin()
    fork_ctx = SimpleNamespace(
        profile_name="default",
        process_role="gateway",
        current_cron_execution=lambda: None,
        fork_origin=lambda: "parent-session",
        session_source=lambda: "local",
    )
    assert "fork" in json.loads(tool.delegate_async({}, ctx=fork_ctx, session_id="s2"))["error"]

    # 3. Missing platform/source fails CLOSED (never assumes local!)
    unknown_ctx = SimpleNamespace(
        profile_name="default",
        process_role="gateway",
        current_cron_execution=lambda: None,
        fork_origin=lambda: "",
    )
    assert "local" in json.loads(tool.delegate_async({}, ctx=unknown_ctx, session_id="s3"))["error"]

    # 4. Hosted group rejected
    group_ctx = SimpleNamespace(
        profile_name="default",
        process_role="gateway",
        current_cron_execution=lambda: None,
        fork_origin=lambda: "",
        session_source=lambda: "local",
    )
    assert (
        "group"
        in json.loads(
            tool.delegate_async({}, ctx=group_ctx, session_id="s4", session_key="group:abc")
        )["error"]
    )

    # 5. Hermes ctx.redact_text(text, force=True) blocks token-bearing task before broker call
    redact_ctx = SimpleNamespace(
        profile_name="default",
        process_role="gateway",
        current_cron_execution=lambda: None,
        fork_origin=lambda: "",
        session_source=lambda: "local",
        redact_text=lambda text, force=False: "[REDACTED]" if force else text,
    )
    redacted_res = json.loads(
        tool.delegate_async(
            {"agent": "pi-sre", "task": "Fetch https://example.org?token=abc123"},
            ctx=redact_ctx,
            session_id="s5",
        )
    )
    assert "sensitive" in redacted_res["error"].lower()


def test_agent_card_echoing_bearer_is_rejected_and_not_cached(api, hermes_env, monkeypatch):
    client = TestClient(make_app(api))
    secret = "secret_token_echo_check_123456"
    rev = client.get("/api/plugins/wing/a2a/v1/config").json()["revision"]
    client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": rev,
            "callback_base_url": "https://gateway.example.org",
            "agents": [
                {
                    "agent": "pi-sre",
                    "url": "https://pi-sre.example.org",
                    "token": secret,
                    "allowed_profiles": ["default"],
                }
            ],
        },
    )
    monkeypatch.setattr(
        api._a2a_api,
        "_run_discovery",
        lambda *_a, **_k: {
            "name": "Pi SRE",
            "description": f"Oops echoed {secret}",
            "skills": [],
        },
    )
    res = client.post(
        "/api/plugins/wing/a2a/v1/agents/test",
        json={"agent": "pi-sre", "url": "https://pi-sre.example.org", "token": ""},
    )
    assert res.status_code == 200
    assert res.json()["ok"] is False
    assert secret not in res.text
    assert store.read_cards(hermes_env) == {}


def test_revoked_profile_cannot_read_historical_requests_and_oversized_avatar_rejected(
    api, hermes_env, monkeypatch
):
    client = TestClient(make_app(api))
    rev = client.get("/api/plugins/wing/a2a/v1/config").json()["revision"]
    saved = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": rev,
            "callback_base_url": "https://gateway.example.org",
            "agents": [
                {
                    "agent": "pi-sre",
                    "url": "https://pi-sre.example.org",
                    "token": "secret_token_for_pi_sre_123456",
                    "allowed_profiles": ["default", "ops-bot"],
                }
            ],
        },
    ).json()

    # Oversized PNG dimensions (300x300) rejected even under 45 KB
    wide_png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        + (300).to_bytes(4, "big")
        + (300).to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
    )
    assert (
        client.put(
            "/api/plugins/wing/a2a/v1/agents/pi-sre/avatar",
            content=wide_png,
            headers={"Content-Type": "image/png"},
        ).status_code
        == 400
    )

    # Stale revision on avatar upload rejected (409)
    assert (
        client.put(
            "/api/plugins/wing/a2a/v1/agents/pi-sre/avatar",
            json={
                "revision": "stale-rev",
                "content_type": "image/png",
                "data_base64": base64.b64encode(PNG_BYTES).decode(),
            },
        ).status_code
        == 409
    )

    # Seed a request for ops-bot, then revoke ops-bot from pi-sre
    db = ledger.Ledger(store.a2a_data_dir(hermes_env))
    db.prepare(
        "ops-bot",
        "pi-sre",
        "https://pi-sre.example.org",
        "https://gateway.example.org/a2a/notifications",
        "sess-ops",
        "Check secrets",
        "",
        "",
    )
    client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": saved["revision"],
            "callback_base_url": "https://gateway.example.org",
            "agents": [
                {
                    "agent": "pi-sre",
                    "url": "https://pi-sre.example.org",
                    "token": "",
                    "allowed_profiles": ["default"],
                }
            ],
        },
    )
    monkeypatch.setenv("HERMES_HOME", str(hermes_env / "profiles" / "ops-bot"))
    ops_reqs = client.get("/api/plugins/wing/a2a/v1/requests")
    assert ops_reqs.status_code == 200
    assert ops_reqs.json()["requests"] == []


def _make_gateway_ctx(
    *,
    profile: str = "default",
    process_role: str | None = "gateway",
    platform: str | None = "local",
    origin: dict | None = None,
    session_key: str = "agent:main:local:dm:sess-gui-1",
    session_source: str = "gui",
    session_surface: str | None = "desktop",
    stored_session: dict | None = None,
    cron_execution=None,
    fork_origin: str = "",
    in_delegated_child: bool = False,
    redact_text=None,
):
    identity_payload = {"key": session_key, "origin": origin, "platform": platform or ""}
    sessions = SimpleNamespace(
        identity=lambda: identity_payload,
        get=lambda _sid: stored_session,
    )
    attrs = {
        "profile_name": profile,
        "process_role": process_role,
        "current_cron_execution": lambda: cron_execution,
        "fork_origin": lambda: fork_origin,
        "in_delegated_child": lambda: in_delegated_child,
        "session_source": lambda: session_source,
        "sessions": sessions,
    }
    if session_surface is not None:
        attrs["session_surface"] = lambda: session_surface
    if redact_text is not None:
        attrs["redact_text"] = redact_text
    return SimpleNamespace(**attrs)


def test_delegate_async_admits_verified_local_gui_and_existing_local_chats(hermes_env, monkeypatch):
    calls: list[dict] = []

    def fake_call_broker(_home, payload):
        calls.append(payload)
        if payload["action"] == "list_allowed":
            return {"agents": ["pi-sre"], "receiver_ready": True}
        return {"status": "accepted", "request_id": "req-1"}

    monkeypatch.setattr(broker, "call_broker", fake_call_broker)
    monkeypatch.setattr(
        tool,
        "_session_db_meta",
        lambda _sid: {
            "id": "sess-gui-1",
            "source": "local",
            "created_source": "desktop",
            "chat_type": "dm",
            "session_key": "agent:main:local:dm:sess-gui-1",
            "origin_json": None,
        },
    )

    # 1. Live Wing Android / Desktop direct chat: platform=local, launch_source=gui
    gui_ctx = _make_gateway_ctx(profile="ops-bot")
    listed = json.loads(tool.delegate_async({}, ctx=gui_ctx, session_id="sess-gui-1"))
    assert listed == {"agents": ["pi-sre"], "receiver_ready": True}
    dispatched = json.loads(
        tool.delegate_async(
            {"agent": "pi-sre", "task": "Check error logs"},
            ctx=gui_ctx,
            session_id="sess-gui-1",
        )
    )
    assert dispatched["status"] == "accepted"
    assert calls[0] == {"action": "list_allowed", "origin_profile": "ops-bot"}
    assert calls[1] == {
        "action": "dispatch",
        "origin_profile": "ops-bot",
        "session_id": "sess-gui-1",
        "agent": "pi-sre",
        "task": "Check error logs",
        "follow_up_to": "",
        "retry_id": "",
    }

    # 1b. Brand-new Wing Android / Desktop direct chat (turn 1 before peer refresh):
    # stored source="gui", created_source="desktop", origin_json.platform="local"
    calls.clear()
    monkeypatch.setattr(
        tool,
        "_session_db_meta",
        lambda _sid: {
            "id": "sess-gui-turn1",
            "source": "gui",
            "created_source": "desktop",
            "chat_type": "dm",
            "session_key": "agent:main:local:dm:sess-gui-turn1",
            "origin_json": json.dumps({"platform": "local", "chat_type": "dm"}),
        },
    )
    turn1_ctx = _make_gateway_ctx(profile="default")
    assert json.loads(tool.delegate_async({}, ctx=turn1_ctx, session_id="sess-gui-turn1")) == {
        "agents": ["pi-sre"],
        "receiver_ready": True,
    }
    assert (
        json.loads(
            tool.delegate_async(
                {"agent": "pi-sre", "task": "First turn ping"},
                ctx=turn1_ctx,
                session_id="sess-gui-turn1",
            )
        )["status"]
        == "accepted"
    )
    assert len(calls) == 2

    # 2. Host-isolation fallback: SessionDB unavailable, ctx.sessions.get() corroborates local row
    monkeypatch.setattr(tool, "_session_db_meta", lambda _sid: {})
    host_iso_ctx = _make_gateway_ctx(
        stored_session={"session_id": "sess-gui-2", "source": "local"},
    )
    assert json.loads(tool.delegate_async({}, ctx=host_iso_ctx, session_id="sess-gui-2"))[
        "agents"
    ] == ["pi-sre"]
    assert (
        json.loads(
            tool.delegate_async(
                {"agent": "pi-sre", "task": "Ping"},
                ctx=host_iso_ctx,
                session_id="sess-gui-2",
            )
        )["status"]
        == "accepted"
    )

    # 3. Existing local, cli, and webapp chats keep working for both list and dispatch
    for src in ("local", "cli", "webapp"):
        calls.clear()
        ctx = SimpleNamespace(
            profile_name="default",
            process_role="gateway",
            current_cron_execution=lambda: None,
            fork_origin=lambda: "",
            in_delegated_child=lambda: False,
            session_source=lambda s=src: s,
        )
        assert json.loads(tool.delegate_async({}, ctx=ctx, session_id=f"sess-{src}"))["agents"] == [
            "pi-sre"
        ]
        assert (
            json.loads(
                tool.delegate_async(
                    {"agent": "pi-sre", "task": "Check health"},
                    ctx=ctx,
                    session_id=f"sess-{src}",
                )
            )["status"]
            == "accepted"
        )
        assert len(calls) == 2


@pytest.mark.parametrize(
    ("case_name", "ctx_kwargs", "db_meta", "call_kwargs", "expected_substr"),
    [
        (
            "bare_gui_label_alone",
            {"platform": "", "session_surface": None},
            {},
            {},
            "local conversation",
        ),
        (
            "gui_platform_instead_of_local",
            {"platform": "gui"},
            {"source": "local", "created_source": "desktop", "chat_type": "dm"},
            {},
            "local conversation",
        ),
        (
            "local_gui_without_stored_session_metadata",
            {"platform": "local", "stored_session": None},
            {},
            {},
            "local conversation",
        ),
        (
            "stored_gui_without_surface_or_local_origin_corroboration",
            {"platform": "local", "session_surface": None},
            {"source": "gui"},
            {},
            "local conversation",
        ),
        (
            "gui_conflicting_messaging_platform",
            {"platform": "telegram", "origin": {"platform": "telegram", "chat_id": "123"}},
            {"source": "local", "created_source": "desktop", "chat_type": "dm"},
            {},
            "local conversation",
        ),
        (
            "gui_conflicting_stored_source_telegram",
            {"platform": "local"},
            {"source": "telegram", "created_source": "desktop", "chat_type": "dm"},
            {},
            "local conversation",
        ),
        (
            "gui_conflicting_created_source_telegram",
            {"platform": "local"},
            {"source": "local", "created_source": "telegram", "chat_type": "dm"},
            {},
            "local conversation",
        ),
        (
            "gui_conflicting_created_source_tool",
            {"platform": "local"},
            {"source": "local", "created_source": "tool", "chat_type": "dm"},
            {},
            "local conversation",
        ),
        (
            "gui_conflicting_session_surface",
            {"platform": "local", "session_surface": "telegram"},
            {"source": "local", "created_source": "desktop", "chat_type": "dm"},
            {},
            "local conversation",
        ),
        (
            "gui_conflicting_origin_json",
            {"platform": "local"},
            {
                "source": "local",
                "created_source": "desktop",
                "chat_type": "dm",
                "origin_json": json.dumps({"platform": "discord"}),
            },
            {},
            "local conversation",
        ),
        (
            "gui_non_gateway_process_role",
            {"process_role": "cli", "platform": "local"},
            {"source": "local", "created_source": "desktop", "chat_type": "dm"},
            {},
            "local conversation",
        ),
        (
            "gui_cron_hook",
            {"platform": "local", "cron_execution": object()},
            {"source": "local", "created_source": "desktop", "chat_type": "dm"},
            {},
            "cron",
        ),
        (
            "gui_cron_session_key",
            {"platform": "local", "session_key": "cron:nightly"},
            {"source": "local", "created_source": "desktop", "chat_type": "dm"},
            {},
            "cron",
        ),
        (
            "gui_fork_hook",
            {"platform": "local", "fork_origin": "side_question"},
            {"source": "local", "created_source": "desktop", "chat_type": "dm"},
            {},
            "fork",
        ),
        (
            "gui_delegated_child",
            {"platform": "local", "in_delegated_child": True},
            {"source": "local", "created_source": "desktop", "chat_type": "dm"},
            {},
            "delegated child",
        ),
        (
            "gui_hosted_group_chat_type",
            {"platform": "local"},
            {"source": "local", "created_source": "desktop", "chat_type": "group"},
            {},
            "group",
        ),
        (
            "gui_hosted_group_bot_room_source",
            {"platform": "local"},
            {"source": "bot_room", "created_source": "bot_room", "chat_type": "dm"},
            {},
            "group",
        ),
        (
            "hosted_group_bot_room_launch_source",
            {"platform": "local", "session_source": "bot_room", "session_surface": "bot_room"},
            {"source": "bot_room", "created_source": "bot_room", "chat_type": "dm"},
            {},
            "group",
        ),
        (
            "non_direct_a2a_launch_source",
            {"platform": "local", "session_source": "a2a", "session_surface": "a2a"},
            {"source": "local", "created_source": "a2a", "chat_type": "dm"},
            {},
            "local conversation",
        ),
        (
            "non_direct_oneshot_launch_source",
            {"platform": "local", "session_source": "oneshot", "session_surface": "cli"},
            {"source": "oneshot", "created_source": "oneshot", "chat_type": "dm"},
            {},
            "local conversation",
        ),
    ],
)
def test_delegate_async_rejects_unverified_or_conflicting_gui_and_forbidden_contexts(
    hermes_env, monkeypatch, case_name, ctx_kwargs, db_meta, call_kwargs, expected_substr
):
    monkeypatch.setattr(
        broker,
        "call_broker",
        lambda *_a, **_k: pytest.fail(f"{case_name} must never contact broker"),
    )
    monkeypatch.setattr(tool, "_session_db_meta", lambda _sid: db_meta)
    ctx = _make_gateway_ctx(**ctx_kwargs)

    # Both list and dispatch must be rejected before broker I/O.
    list_res = json.loads(tool.delegate_async({}, ctx=ctx, session_id="sess-neg", **call_kwargs))
    assert expected_substr in list_res["error"].lower(), (case_name, list_res)

    dispatch_res = json.loads(
        tool.delegate_async(
            {"agent": "pi-sre", "task": "Check logs"},
            ctx=ctx,
            session_id="sess-neg",
            **call_kwargs,
        )
    )
    assert expected_substr in dispatch_res["error"].lower(), (case_name, dispatch_res)


def test_delegate_async_preserves_redaction_in_verified_gui_chat(hermes_env, monkeypatch):
    monkeypatch.setattr(
        broker,
        "call_broker",
        lambda *_a, **_k: pytest.fail("secret-bearing task must never contact broker"),
    )
    monkeypatch.setattr(
        tool,
        "_session_db_meta",
        lambda _sid: {
            "id": "sess-gui-redact",
            "source": "local",
            "created_source": "desktop",
            "chat_type": "dm",
        },
    )
    ctx = _make_gateway_ctx(
        redact_text=lambda text, force=False: "[REDACTED]" if force else text,
    )
    res = json.loads(
        tool.delegate_async(
            {"agent": "pi-sre", "task": "Use token=super-secret-value"},
            ctx=ctx,
            session_id="sess-gui-redact",
        )
    )
    assert "sensitive" in res["error"].lower()
