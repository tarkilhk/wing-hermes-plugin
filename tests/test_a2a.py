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

    secret = "secret_token_for_researcher_123456"
    saved = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": rev,
            "callback_base_url": "https://gateway.example.org",
            "agents": [
                {
                    "agent": "researcher",
                    "url": "https://researcher.example.org",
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

    # Raw YAML must NEVER contain the raw secret, and Wing settings must NEVER contain `${...}`!
    # Hermes's native `a2a_agents` references only the server-derived deterministic env var.
    raw_yaml = (hermes_env / "config.yaml").read_text()
    assert secret not in raw_yaml
    parsed = yaml.safe_load(raw_yaml)
    assert "wing_a2a" in parsed["platform_toolsets"]["cli"]
    wing_settings_yaml = yaml.safe_dump(parsed["plugins"]["entries"]["wing"]["settings"]["a2a"])
    assert "${" not in wing_settings_yaml
    assert parsed["a2a_agents"]["researcher"]["url"] == "https://researcher.example.org"
    assert parsed["a2a_agents"]["researcher"]["auth"] == {
        "type": "bearer",
        "token": "${RESEARCHER_A2A_BEARER}",
    }

    # Secret lives strictly in default .env
    env_text = (hermes_env / ".env").read_text()
    assert f"RESEARCHER_A2A_BEARER={secret}" in env_text

    # Changing URL without providing a fresh secret MUST be rejected (409)
    url_change_no_secret = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": body["revision"],
            "callback_base_url": "https://gateway.example.org",
            "agents": [
                {
                    "agent": "researcher",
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
                    "agent": "researcher",
                    "url": "https://researcher.example.org",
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
                    "agent": "researcher",
                    "url": "https://researcher.example.org",
                    "token": "secret_token_for_researcher_123456",
                    "allowed_profiles": ["default", "ops-bot"],
                }
            ],
        },
    )

    # Reject non-image bytes
    bad = client.put(
        "/api/plugins/wing/a2a/v1/agents/researcher/avatar",
        content=b"not-an-image",
        headers={"Content-Type": "image/png"},
    )
    assert bad.status_code == 400

    # Upload PNG via base64 JSON
    uploaded = client.put(
        "/api/plugins/wing/a2a/v1/agents/researcher/avatar",
        json={"content_type": "image/png", "data_base64": base64.b64encode(PNG_BYTES).decode()},
    )
    assert uploaded.status_code == 200
    etag = uploaded.json()["avatar_hash"]
    assert etag

    got = client.get("/api/plugins/wing/a2a/v1/agents/researcher/avatar")
    assert got.status_code == 200
    assert got.content == PNG_BYTES
    assert got.headers["content-type"] == "image/png"

    # Secondary profile allowed -> sees researcher read-only and can read avatar
    monkeypatch.setenv("HERMES_HOME", str(hermes_env / "profiles" / "ops-bot"))
    ops_cfg = client.get("/api/plugins/wing/a2a/v1/config")
    assert ops_cfg.status_code == 200
    assert ops_cfg.json()["scope"] == "profile"
    assert ops_cfg.json()["writable"] is False
    assert [a["agent"] for a in ops_cfg.json()["agents"]] == ["researcher"]
    assert "url" not in ops_cfg.json()["agents"][0]
    assert client.get("/api/plugins/wing/a2a/v1/agents/researcher/avatar").status_code == 200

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
    assert client.get("/api/plugins/wing/a2a/v1/agents/researcher/avatar").status_code == 404


def test_ledger_scoping_superseding_and_active_requests(tmp_path):
    db = ledger.Ledger(tmp_path / "a2a")
    secret = "secret_token_for_researcher_123456"

    # Prepare & accept on ops-bot
    key1, remote_ctx1, parent_task1, push_tok1, task_text1 = db.prepare(
        "ops-bot",
        "researcher",
        "https://researcher.example.org",
        "https://gw.example.org/a2a/notifications",
        "sess-1",
        "Check error logs",
        "",
        "",
    )
    assert remote_ctx1 == key1
    assert parent_task1 == ""
    assert push_tok1
    assert task_text1 == "Check error logs"
    assert db.sent(key1, "accepted", "remote-task-1", remote_context_id=remote_ctx1) == "accepted"

    # Receive needs_input callback (using standard A2A X-A2A-Notification-Token)
    body, _ = _sign(
        secret,
        {
            "task": {
                "id": "remote-task-1",
                "contextId": remote_ctx1,
                "status": {
                    "state": "TASK_STATE_INPUT_REQUIRED",
                    "message": {
                        "messageId": "msg-1",
                        "role": "ROLE_AGENT",
                        "parts": [{"text": "Include dev-cluster?"}],
                    },
                },
            }
        },
    )
    assert db.receive(body, token=push_tok1) == ("accepted", key1)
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
            "researcher",
            "https://researcher.example.org",
            "https://gw.example.org/a2a/notifications",
            "sess-1",
            "Yes include dev",
            key1,
            "",
        )

    # Valid follow-up on ops-bot supersedes key1 and reuses A2A contextId + taskId!
    key2, remote_ctx2, parent_task2, push_tok2, task_text2 = db.prepare(
        "ops-bot",
        "researcher",
        "https://researcher.example.org",
        "https://gw.example.org/a2a/notifications",
        "sess-1",
        "Yes include dev",
        key1,
        "",
    )
    assert remote_ctx2 == remote_ctx1
    assert parent_task2 == "remote-task-1"
    assert task_text2 == "Yes include dev"
    assert db.sent(key2, "accepted", "remote-task-2", remote_context_id=remote_ctx2) == "accepted"
    active_after = db.list_requests(origin_profile="ops-bot", active_only=True)
    assert [r["id"] for r in active_after] == [key2]

    # Complete key2 via Hermes-style HMAC-signed statusUpdate -> active list clears!
    body2, sig2 = _sign(
        secret,
        {
            "statusUpdate": {
                "taskId": "remote-task-2",
                "contextId": remote_ctx2,
                "status": {
                    "state": "TASK_STATE_COMPLETED",
                    "message": {
                        "messageId": "msg-2",
                        "role": "ROLE_AGENT",
                        "parts": [{"text": "All partitions clean."}],
                    },
                },
            }
        },
    )
    assert db.receive(body2, signature=sig2, secrets={"researcher": secret}) == ("accepted", key2)
    db.finish(key2, "delivered")
    assert db.list_requests(origin_profile="ops-bot", active_only=True) == []


def test_host_broker_multi_profile_dispatch_and_revocation(api, hermes_env, monkeypatch):
    # Save config with researcher allowed for default and ops-bot via the real API
    secret = "secret_token_for_researcher_123456"
    client = TestClient(make_app(api))
    cfg_rev = client.get("/api/plugins/wing/a2a/v1/config").json()["revision"]
    saved = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": cfg_rev,
            "callback_base_url": "https://gateway.example.org",
            "agents": [
                {
                    "agent": "researcher",
                    "url": "https://researcher.example.org",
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

    def fake_send_message(
        base_url,
        bearer,
        *,
        message_id,
        context_id,
        task_text,
        task_id="",
        callback_url="",
        push_token="",
        tenant="",
        timeout=300.0,
    ):
        sent_calls.append(
            {
                "base_url": base_url,
                "bearer": bearer,
                "message_id": message_id,
                "context_id": context_id,
                "task_text": task_text,
                "callback_url": callback_url,
                "push_token": push_token,
            }
        )
        return transport.SendOutcome(
            kind="working",
            task_id="peer-task-1",
            context_id=context_id,
            state="TASK_STATE_WORKING",
            rpc_url=base_url + "/a2a",
            push_supported=True,
        )

    monkeypatch.setattr(transport, "send_message", fake_send_message)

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
                "agent": "researcher",
                "task": "Inspect nginx errors",
                "follow_up_to": "",
                "retry_id": "",
            },
        )
        assert res["status"] == "accepted"
        req_id = res["request_id"]
        assert sent_calls[0]["bearer"] == secret
        assert sent_calls[0]["task_text"] == "Inspect nginx errors"
        assert sent_calls[0]["push_token"]

        # travel profile is NOT allowed -> rejected immediately
        denied = broker.call_broker(
            hermes_env,
            {
                "action": "dispatch",
                "origin_profile": "travel",
                "session_id": "sess-travel",
                "agent": "researcher",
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
        cb_payload = {
            "task": {
                "id": "peer-task-1",
                "contextId": req_id,
                "status": {
                    "state": "TASK_STATE_COMPLETED",
                    "message": {
                        "messageId": "msg-done-1",
                        "role": "ROLE_AGENT",
                        "parts": [{"text": "All nginx workers healthy."}],
                    },
                },
            }
        }
        cb_body, _ = _sign(secret, cb_payload)
        resp = httpx.post(
            f"http://127.0.0.1:{port}{transport.PATH}",
            content=cb_body,
            headers={
                "Content-Type": "application/a2a+json",
                "X-A2A-Notification-Token": sent_calls[0]["push_token"],
            },
        )
        assert resp.status_code == 202
        dup = httpx.post(
            f"http://127.0.0.1:{port}{transport.PATH}",
            content=cb_body,
            headers={
                "Content-Type": "application/a2a+json",
                "X-A2A-Notification-Token": sent_calls[0]["push_token"],
            },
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
                "url": "https://researcher.example.org/a2a",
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
            {"agent": "researcher", "task": "Fetch https://example.org?token=abc123"},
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
                    "agent": "researcher",
                    "url": "https://researcher.example.org",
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
            "name": "Researcher",
            "description": f"Oops echoed {secret}",
            "skills": [],
        },
    )
    res = client.post(
        "/api/plugins/wing/a2a/v1/agents/test",
        json={"agent": "researcher", "url": "https://researcher.example.org", "token": ""},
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
                    "agent": "researcher",
                    "url": "https://researcher.example.org",
                    "token": "secret_token_for_researcher_123456",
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
            "/api/plugins/wing/a2a/v1/agents/researcher/avatar",
            content=wide_png,
            headers={"Content-Type": "image/png"},
        ).status_code
        == 400
    )

    # Stale revision on avatar upload rejected (409)
    assert (
        client.put(
            "/api/plugins/wing/a2a/v1/agents/researcher/avatar",
            json={
                "revision": "stale-rev",
                "content_type": "image/png",
                "data_base64": base64.b64encode(PNG_BYTES).decode(),
            },
        ).status_code
        == 409
    )

    # Seed a request for ops-bot, then revoke ops-bot from researcher
    db = ledger.Ledger(store.a2a_data_dir(hermes_env))
    db.prepare(
        "ops-bot",
        "researcher",
        "https://researcher.example.org",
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
                    "agent": "researcher",
                    "url": "https://researcher.example.org",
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
            return {"agents": ["researcher"], "receiver_ready": True}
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
    assert listed == {"agents": ["researcher"], "receiver_ready": True}
    dispatched = json.loads(
        tool.delegate_async(
            {"agent": "researcher", "task": "Check error logs"},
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
        "agent": "researcher",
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
        "agents": ["researcher"],
        "receiver_ready": True,
    }
    assert (
        json.loads(
            tool.delegate_async(
                {"agent": "researcher", "task": "First turn ping"},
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
    ] == ["researcher"]
    assert (
        json.loads(
            tool.delegate_async(
                {"agent": "researcher", "task": "Ping"},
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
            "researcher"
        ]
        assert (
            json.loads(
                tool.delegate_async(
                    {"agent": "researcher", "task": "Check health"},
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
            {"agent": "researcher", "task": "Check logs"},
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
            {"agent": "researcher", "task": "Use token=super-secret-value"},
            ctx=ctx,
            session_id="sess-gui-redact",
        )
    )
    assert "sensitive" in res["error"].lower()


def test_native_a2a_agents_interop_optional_callback_and_open_peer(api, hermes_env, monkeypatch):
    # Pre-seed a peer configured directly in Hermes's native a2a_agents (no Wing settings yet!)
    (hermes_env / "config.yaml").write_text(
        "a2a_agents:\n"
        "  local-hermes:\n"
        "    url: http://127.0.0.1:9900/agents/ops\n"
        "    timeout: 180\n"
    )
    client = TestClient(make_app(api))
    initial = client.get("/api/plugins/wing/a2a/v1/config")
    assert initial.status_code == 200
    body = initial.json()
    assert body["callback_base_url"] == ""
    assert len(body["agents"]) == 1
    assert body["agents"][0]["agent"] == "local-hermes"
    assert body["agents"][0]["url"] == "http://127.0.0.1:9900/agents/ops"
    assert body["agents"][0]["has_secret"] is False

    # Add a second open (no-token) peer with empty callback_base_url -> succeeds!
    saved = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": body["revision"],
            "callback_base_url": "",
            "agents": [
                {
                    "agent": "local-hermes",
                    "url": "http://127.0.0.1:9900/agents/ops",
                    "allowed_profiles": ["default"],
                },
                {
                    "agent": "grok-peer",
                    "url": "https://agents.example.org/grok",
                    "allowed_profiles": ["default", "ops-bot"],
                },
            ],
        },
    )
    assert saved.status_code == 200
    parsed = yaml.safe_load((hermes_env / "config.yaml").read_text())
    assert parsed["a2a_agents"]["local-hermes"]["url"] == "http://127.0.0.1:9900/agents/ops"
    assert parsed["a2a_agents"]["local-hermes"]["timeout"] == 180
    assert "auth" not in parsed["a2a_agents"]["local-hermes"]
    assert parsed["a2a_agents"]["grok-peer"]["url"] == "https://agents.example.org/grok"
    assert "auth" not in parsed["a2a_agents"]["grok-peer"]

    # Test connection on an open peer without a token works and reports polling vs push.
    def fake_discover(http_client, base_url):
        return (
            base_url + "/rpc",
            None,
            {
                "name": "Grok Agent",
                "description": "Standard A2A peer",
                "skills": ["search"],
                "push_notifications": False,
                "streaming": True,
                "auth_required": False,
                "protocol_version": "1.0",
            },
        )

    import sys

    for mod_name, mod in list(sys.modules.items()):
        if mod is not None and (mod_name == "a2a.discovery" or mod_name.endswith(".discovery")):
            if hasattr(mod, "discover_card"):
                monkeypatch.setattr(mod, "discover_card", fake_discover)
    tested = client.post(
        "/api/plugins/wing/a2a/v1/agents/test",
        json={"agent": "grok-peer", "url": "https://agents.example.org/grok", "token": ""},
    )
    assert tested.status_code == 200
    assert tested.json()["ok"] is True
    assert "Polling mode" in tested.json()["message"]
    assert tested.json()["card"]["push_notifications"] is False
    assert tested.json()["card"]["protocol_version"] == "1.0"


def test_standard_a2a_discovery_v03_fallback_and_non_push_peer():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agents/ops/.well-known/agent-card.json":
            return httpx.Response(404)
        if request.url.path == "/agents/ops/.well-known/agent.json":
            return httpx.Response(
                200,
                json={
                    "name": "Legacy Hermes A2A",
                    "description": "v0.3 card without pushNotifications",
                    "url": "http://127.0.0.1:9900/agents/ops",
                    "capabilities": {"streaming": True, "pushNotifications": False},
                    "skills": [{"id": "web", "name": "web_search"}],
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as mock_client:
        rpc_url, tenant, card = discovery.discover_card(
            mock_client, "http://127.0.0.1:9900/agents/ops"
        )
    assert rpc_url == "http://127.0.0.1:9900/agents/ops"
    assert tenant is None
    assert card["name"] == "Legacy Hermes A2A"
    assert card["push_notifications"] is False
    assert card["streaming"] is True
    assert card["skills"] == ["web_search"]


def test_host_broker_get_task_polling_and_sync_background_and_cancel(api, hermes_env, monkeypatch):
    client = TestClient(make_app(api))
    rev = client.get("/api/plugins/wing/a2a/v1/config").json()["revision"]
    assert (
        client.put(
            "/api/plugins/wing/a2a/v1/config",
            json={
                "revision": rev,
                "callback_base_url": "",
                "agents": [
                    {
                        "agent": "poll-peer",
                        "url": "http://127.0.0.1:9900",
                        "allowed_profiles": ["default"],
                    },
                    {
                        "agent": "sync-hermes",
                        "url": "http://127.0.0.1:9901",
                        "allowed_profiles": ["default"],
                    },
                ],
            },
        ).status_code
        == 200
    )

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    delivered = []
    monkeypatch.setattr(delivery, "submit", lambda home, row: delivered.append(dict(row)))

    poll_count = {"n": 0}
    canceled_remote = []

    def fake_send_message(base_url, bearer, *, message_id, context_id, task_text, **kwargs):
        if base_url.endswith(":9900"):
            return transport.SendOutcome(
                kind="working",
                task_id="poll-task-1" if "cancel" not in task_text else "cancel-task-1",
                context_id=context_id,
                state="TASK_STATE_WORKING",
                rpc_url=base_url,
                push_supported=False,
            )
        # Simulate slow synchronous Hermes A2A server exceeding ack_wait
        time.sleep(0.6)
        return transport.SendOutcome(
            kind="terminal",
            task_id="sync-task-1",
            context_id=context_id,
            state="TASK_STATE_COMPLETED",
            rpc_url=base_url,
            payload={
                "id": "sync-task-1",
                "contextId": context_id,
                "status": {
                    "state": "TASK_STATE_COMPLETED",
                    "message": {
                        "role": "ROLE_AGENT",
                        "parts": [{"text": "Finished synchronously in background!"}],
                    },
                },
                "artifacts": [
                    {
                        "artifactId": "a1",
                        "parts": [
                            {"text": "Finished synchronously in background!"},
                            {"url": "https://logs.example.org/run-1", "filename": "run-1.log"},
                        ],
                    }
                ],
            },
        )

    def fake_get_task(rpc_url, bearer, task_id, *, tenant="", timeout=15.0, **kwargs):
        poll_count["n"] += 1
        if task_id == "cancel-task-1":
            return {
                "id": task_id,
                "contextId": "ctx",
                "status": {"state": "TASK_STATE_WORKING"},
            }
        if poll_count["n"] < 2:
            return {
                "id": task_id,
                "contextId": "ctx",
                "status": {
                    "state": "TASK_STATE_WORKING",
                    "message": {"role": "ROLE_AGENT", "parts": [{"text": "Scanning cluster"}]},
                },
            }
        return {
            "id": task_id,
            "contextId": "ctx",
            "status": {
                "state": "TASK_STATE_COMPLETED",
                "message": {"role": "ROLE_AGENT", "parts": [{"text": "Cluster healthy via poll."}]},
            },
        }

    def fake_cancel_task(rpc_url, bearer, task_id, *, tenant="", timeout=15.0, **kwargs):
        canceled_remote.append((rpc_url, task_id))
        return {"id": task_id, "status": {"state": "TASK_STATE_CANCELED"}}

    monkeypatch.setattr(transport, "send_message", fake_send_message)
    monkeypatch.setattr(transport, "get_task", fake_get_task)
    monkeypatch.setattr(transport, "cancel_task", fake_cancel_task)

    hb = broker.HostBroker(
        default_home=hermes_env,
        port=port,
        is_gateway_fn=lambda: True,
        ack_wait=0.08,
        poll_backoff=(0.05, 0.05, 0.05),
    )
    hb.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not broker.receiver_status(hermes_env).get("ready"):
            time.sleep(0.05)

        # 1. Polling peer (no callback_base_url, no token!) -> delivers via GetTask polling
        r1 = broker.call_broker(
            hermes_env,
            {
                "action": "dispatch",
                "origin_profile": "default",
                "session_id": "sess-poll",
                "agent": "poll-peer",
                "task": "Check cluster health",
            },
        )
        assert r1["status"] == "accepted"

        # 2. Slow blocking/sync peer -> returns immediately (< ack_wait+overhead) and delivers async!
        t0 = time.monotonic()
        r2 = broker.call_broker(
            hermes_env,
            {
                "action": "dispatch",
                "origin_profile": "default",
                "session_id": "sess-sync",
                "agent": "sync-hermes",
                "task": "Run deep analysis",
            },
        )
        assert r2["status"] == "accepted"
        assert time.monotonic() - t0 < 0.45

        deadline = time.monotonic() + 5
        while len(delivered) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(delivered) == 2
        reports_by_session = {row["session"]: json.loads(row["report"]) for row in delivered}
        assert reports_by_session["sess-poll"]["summary"] == "Cluster healthy via poll."
        assert reports_by_session["sess-sync"]["summary"] == "Finished synchronously in background!"
        assert reports_by_session["sess-sync"]["evidence"] == [
            "run-1.log: https://logs.example.org/run-1"
        ]

        # 3. Cancel active task via REST API -> marks canceled and sends CancelTask to peer!
        r3 = broker.call_broker(
            hermes_env,
            {
                "action": "dispatch",
                "origin_profile": "default",
                "session_id": "sess-cancel",
                "agent": "poll-peer",
                "task": "Long task to cancel",
            },
        )
        assert r3["status"] == "accepted"
        cancel_resp = client.post(f"/api/plugins/wing/a2a/v1/requests/{r3['request_id']}/cancel")
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["status"] == "canceled"
        assert canceled_remote == [("http://127.0.0.1:9900", "cancel-task-1")]
    finally:
        hb.stop()


def test_probe_polling_support_detects_supported_and_sync_only_peers():
    def supported_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/agent-card.json"):
            return httpx.Response(
                200,
                json={
                    "name": "Polling Peer",
                    "supportedInterfaces": [
                        {
                            "url": "http://127.0.0.1:9900/rpc",
                            "protocolBinding": "JSONRPC",
                            "protocolVersion": "1.0",
                        }
                    ],
                    "capabilities": {"pushNotifications": False},
                },
            )
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "wing-probe",
                "error": {"code": -32001, "message": "task not found"},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(supported_handler)) as c1:
        _, _, card1 = discovery.discover_card(c1, "http://127.0.0.1:9900", probe_polling=True)
    assert card1["polling_supported"] is True

    def sync_only_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/agent-card.json"):
            return httpx.Response(
                200,
                json={
                    "name": "Stateless Sync Peer",
                    "supportedInterfaces": [
                        {
                            "url": "http://127.0.0.1:9900/rpc",
                            "protocolBinding": "JSONRPC",
                            "protocolVersion": "1.0",
                        }
                    ],
                    "capabilities": {"pushNotifications": False},
                },
            )
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "wing-probe",
                "error": {"code": -32601, "message": "Method not found"},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(sync_only_handler)) as c2:
        _, _, card2 = discovery.discover_card(c2, "http://127.0.0.1:9900", probe_polling=True)
    assert card2["polling_supported"] is False


def test_bounded_polling_pauses_cleanly_and_manual_check_delivers_answer(
    api, hermes_env, monkeypatch
):
    client = TestClient(make_app(api))
    rev = client.get("/api/plugins/wing/a2a/v1/config").json()["revision"]
    assert (
        client.put(
            "/api/plugins/wing/a2a/v1/config",
            json={
                "revision": rev,
                "callback_base_url": "",
                "agents": [
                    {
                        "agent": "long-runner",
                        "url": "http://127.0.0.1:9910",
                        "allowed_profiles": ["default"],
                    }
                ],
            },
        ).status_code
        == 200
    )

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    delivered = []
    monkeypatch.setattr(delivery, "submit", lambda home, row: delivered.append(dict(row)))

    peer_state = {"done": False, "polls": 0}

    def fake_send_message(base_url, bearer, *, message_id, context_id, task_text, **kwargs):
        return transport.SendOutcome(
            kind="working",
            task_id="overnight-task-1",
            context_id=context_id,
            state="TASK_STATE_WORKING",
            rpc_url=base_url,
            push_supported=False,
        )

    def fake_get_task(rpc_url, bearer, task_id, *, tenant="", timeout=15.0, **kwargs):
        peer_state["polls"] += 1
        if not peer_state["done"]:
            return {
                "id": task_id,
                "contextId": "ctx",
                "status": {
                    "state": "TASK_STATE_WORKING",
                    "message": {
                        "role": "ROLE_AGENT",
                        "parts": [{"text": f"Step {peer_state['polls']} running"}],
                    },
                },
            }
        return {
            "id": task_id,
            "contextId": "ctx",
            "status": {
                "state": "TASK_STATE_COMPLETED",
                "message": {
                    "role": "ROLE_AGENT",
                    "parts": [{"text": "Overnight migration complete!"}],
                },
            },
        }

    monkeypatch.setattr(transport, "send_message", fake_send_message)
    monkeypatch.setattr(transport, "get_task", fake_get_task)

    # Short 2-tick poll schedule so auto-check pauses deterministically after 2 checks.
    hb = broker.HostBroker(
        default_home=hermes_env,
        port=port,
        is_gateway_fn=lambda: True,
        ack_wait=0.2,
        poll_backoff=(0.03, 0.03),
    )
    hb.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not broker.receiver_status(hermes_env).get("ready"):
            time.sleep(0.03)

        res = broker.call_broker(
            hermes_env,
            {
                "action": "dispatch",
                "origin_profile": "default",
                "session_id": "sess-long",
                "agent": "long-runner",
                "task": "Run overnight migration",
            },
        )
        assert res["status"] == "accepted"
        assert res["delivery_mode"] == "polling"
        req_id = res["request_id"]

        # Wait until bounded schedule finishes -> poll_state transitions cleanly to 'paused'.
        deadline = time.monotonic() + 5
        row = None
        while time.monotonic() < deadline:
            rows = client.get("/api/plugins/wing/a2a/v1/requests").json()["requests"]
            row = next((r for r in rows if r["id"] == req_id), None)
            if row and row.get("poll_state") == "paused":
                break
            time.sleep(0.03)
        assert row is not None
        assert row["delivery_status"] == "accepted"
        assert row["poll_state"] == "paused"
        assert row["can_check"] is True
        assert row["last_checked_at"] is not None
        assert peer_state["polls"] == 2
        assert delivered == []

        # Remote agent finishes later -> manual Check now delivers immediately!
        peer_state["done"] = True
        check_resp = client.post(f"/api/plugins/wing/a2a/v1/requests/{req_id}/check", json={})
        assert check_resp.status_code == 200
        assert check_resp.json()["delivered"] is True

        deadline = time.monotonic() + 5
        while not delivered and time.monotonic() < deadline:
            time.sleep(0.03)
        assert len(delivered) == 1
        assert json.loads(delivered[0]["report"])["summary"] == "Overnight migration complete!"
    finally:
        hb.stop()


def test_review_security_and_protocol_regressions(api, hermes_env, monkeypatch):
    """Covers Astra 6.3 review findings: delete/recreate secret cleanup, custom native auth
    preservation, URL-rotation bearer isolation, v0.3 payload shape, artifactUpdate + statusUpdate,
    HTTP 410 definitive GetTaskError, push completion poller-slot release, and session-scoped cancel.
    """
    client = TestClient(make_app(api))

    # 1. Deleting an agent removes its .env token; recreating with no token does NOT leak it.
    rev = client.get("/api/plugins/wing/a2a/v1/config").json()["revision"]
    r = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": rev,
            "callback_base_url": "",
            "agents": [
                {
                    "agent": "recreated",
                    "url": "https://peer-a.example.test/a2a",
                    "token": "secret-for-peer-a-1234",
                    "allowed_profiles": ["default"],
                }
            ],
        },
    )
    assert r.status_code == 200
    assert "RECREATED_A2A_BEARER=secret-for-peer-a-1234" in (hermes_env / ".env").read_text()

    # Delete the agent.
    r = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={"revision": r.json()["revision"], "callback_base_url": "", "agents": []},
    )
    assert r.status_code == 200
    assert "RECREATED_A2A_BEARER" not in (hermes_env / ".env").read_text()

    # Recreate under same name with a different URL and no token -> secret must remain None.
    r = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": r.json()["revision"],
            "callback_base_url": "",
            "agents": [
                {
                    "agent": "recreated",
                    "url": "https://peer-b.example.test/a2a",
                    "allowed_profiles": ["default"],
                }
            ],
        },
    )
    assert r.status_code == 200
    rt = store.load_runtime_config(hermes_env)
    assert rt["agents"]["recreated"]["secret"] is None

    # 2. Preserves existing native Hermes ${CUSTOM_TOKEN} auth across unrelated settings saves.
    cfg_path = hermes_env / "config.yaml"
    raw_cfg = yaml.safe_load(cfg_path.read_text())
    raw_cfg["a2a_agents"]["native-custom"] = {
        "url": "https://native-custom.example.test/a2a",
        "auth": {"type": "bearer", "token": "${CUSTOM_NATIVE_TOKEN}"},
        "timeout": 60,
    }
    cfg_path.write_text(yaml.safe_dump(raw_cfg, sort_keys=False))
    with (hermes_env / ".env").open("a", encoding="utf-8") as fh:
        fh.write("CUSTOM_NATIVE_TOKEN=custom-secret-value-999\n")

    snap = client.get("/api/plugins/wing/a2a/v1/config").json()
    agents_payload = [
        {
            "agent": a["agent"],
            "url": a["url"],
            "allowed_profiles": a["allowed_profiles"] or ["default"],
        }
        for a in snap["agents"]
    ]
    r = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": snap["revision"],
            "callback_base_url": "https://gw.example.test",
            "agents": agents_payload,
        },
    )
    assert r.status_code == 200
    after_cfg = yaml.safe_load(cfg_path.read_text())
    assert after_cfg["a2a_agents"]["native-custom"]["auth"]["token"] == "${CUSTOM_NATIVE_TOKEN}"
    assert store.load_runtime_config(hermes_env)["agents"]["native-custom"]["secret"] == (
        "custom-secret-value-999"
    )

    # 3. v0.3 message/send payload shape uses role="user", kind discriminators, and blocking=False.
    v03_body = transport.build_send_request(
        message_id="msg-1",
        context_id="ctx-1",
        task_text="Check status",
        callback_url="https://gw.example.test/a2a/v1/callback",
        push_token="tok-123",
        method="message/send",
    )
    assert v03_body["params"]["message"]["kind"] == "message"
    assert v03_body["params"]["message"]["role"] == "user"
    assert v03_body["params"]["message"]["parts"] == [{"kind": "text", "text": "Check status"}]
    assert v03_body["params"]["configuration"]["blocking"] is False
    assert v03_body["params"]["configuration"]["pushNotificationConfig"]["url"] == (
        "https://gw.example.test/a2a/v1/callback"
    )

    # 4. HTTP 410 on GetTask raises definitive GetTaskError(not_found=True).
    def _mock_410(request: httpx.Request) -> httpx.Response:
        return httpx.Response(410, text="Gone")

    monkeypatch.setattr(
        discovery,
        "client",
        lambda bearer, timeout=15.0: httpx.Client(transport=httpx.MockTransport(_mock_410)),
    )
    with pytest.raises(transport.GetTaskError) as exc_info:
        transport.get_task("https://peer.example.test/a2a", None, "task-gone")
    assert exc_info.value.definitive is True
    assert exc_info.value.not_found is True

    # 5. artifactUpdate followed by statusUpdate(COMPLETED) without message preserves artifact text.
    lg = ledger.Ledger(store.a2a_data_dir(hermes_env))
    req_id, _ctx, _parent, push_tok, _task = lg.prepare(
        "default",
        "recreated",
        "https://peer-b.example.test",
        "https://gw.example.test/a2a/v1/callback",
        "sess-art",
        "Produce report",
        "",
        "",
    )
    lg.sent(
        req_id,
        "accepted",
        task_id="task-art-1",
        rpc_url="https://peer-b.example.test/a2a",
        push_registered=True,
        delivery_mode="push",
        poll_state="active",
    )
    art_body = json.dumps(
        {
            "artifactUpdate": {
                "taskId": "task-art-1",
                "contextId": req_id,
                "artifact": {
                    "artifactId": "a1",
                    "parts": [{"text": "Actual artifact answer: 42 pods healthy."}],
                },
            }
        }
    ).encode("utf-8")
    assert lg.receive(art_body, token=push_tok) == ("progress", None)
    done_body = json.dumps(
        {
            "statusUpdate": {
                "taskId": "task-art-1",
                "contextId": req_id,
                "status": {"state": "TASK_STATE_COMPLETED"},
            }
        }
    ).encode("utf-8")
    outcome, key = lg.receive(done_body, token=push_tok)
    assert (outcome, key) == ("accepted", req_id)
    row = lg.get_request(req_id)
    assert row is not None
    assert "42 pods healthy." in json.loads(row["report"])["summary"]

    # 6. Session-scoped cancel cannot cancel another chat's delegation in the same profile.
    req2_id, *_ = lg.prepare(
        "default",
        "recreated",
        "https://peer-b.example.test",
        "",
        "sess-A",
        "Chat A task",
        "",
        "",
    )
    lg.sent(req2_id, "accepted", task_id="task-a", rpc_url="https://peer-b.example.test/a2a")
    assert lg.cancel(req2_id, origin_profile="default", session_id="sess-B") is None
    assert lg.cancel(req2_id, origin_profile="default", session_id="sess-A") is not None

    # 7. URL-rotation bearer isolation: broker refuses to send B's token to A's persisted rpc_url.
    hb = broker.HostBroker(default_home=hermes_env, port=0, is_gateway_fn=lambda: True)
    hb.ledger = lg
    req3_id, *_ = lg.prepare(
        "default",
        "native-custom",
        "https://old-peer.example.test",
        "",
        "sess-rot",
        "Check old peer",
        "",
        "",
    )
    lg.sent(req3_id, "accepted", task_id="task-old", rpc_url="https://old-peer.example.test/a2a")
    row3 = lg.get_request(req3_id)
    assert row3 is not None
    bearer, matches = hb._resolve_peer_for_row(row3)
    assert matches is False
    assert bearer is None
    check_res = hb._rpc_check({"request_id": req3_id, "origin_profile": "default"})
    assert "URL changed" in check_res["error"]


def test_v03_card_skips_v1_round_trip_on_send_poll_and_cancel(monkeypatch):
    """When a peer's Agent Card declares A2A 0.3, send/probe/poll/cancel go straight to v0.3 methods."""
    seen_methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/agent-card.json":
            return httpx.Response(404)
        if request.url.path == "/.well-known/agent.json":
            return httpx.Response(
                200,
                json={
                    "name": "Legacy ADK Bot",
                    "url": "https://v03.example.test/rpc",
                    "protocolVersion": "0.3.0",
                    "capabilities": {"pushNotifications": False},
                },
            )
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        seen_methods.append(method)
        if method == "tasks/get" and body["params"]["id"] == "wing-capability-probe":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "error": {"code": -32001, "message": "Task not found"},
                },
            )
        if method == "message/send":
            assert body["params"]["message"]["role"] == "user"
            assert body["params"]["message"]["kind"] == "message"
            assert body["params"]["configuration"]["blocking"] is False
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "id": "v03-task-1",
                        "contextId": "ctx-v03",
                        "status": {"state": "working"},
                    },
                },
            )
        if method == "tasks/get":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "id": "v03-task-1",
                        "contextId": "ctx-v03",
                        "status": {
                            "state": "completed",
                            "message": {
                                "role": "agent",
                                "parts": [{"kind": "text", "text": "v0.3 done"}],
                            },
                        },
                    },
                },
            )
        if method == "tasks/cancel":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"id": "v03-task-1", "status": {"state": "canceled"}},
                },
            )
        raise AssertionError(f"Unexpected v1.0 round-trip method on v0.3 peer: {method}")

    monkeypatch.setattr(
        discovery,
        "client",
        lambda bearer, timeout=15.0: httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with discovery.client(None) as c:
        rpc_url, _tenant, summary = discovery.discover_card(
            c, "https://v03.example.test", probe_polling=True
        )
    assert summary["protocol_version"] == "0.3.0"
    assert summary["polling_supported"] is True

    outcome = transport.send_message(
        "https://v03.example.test",
        None,
        message_id="m1",
        context_id="ctx-v03",
        task_text="Hello v0.3",
    )
    assert outcome.kind == "working"
    assert outcome.protocol_version == "0.3"

    task_obj = transport.get_task(
        rpc_url, None, "v03-task-1", protocol_version=outcome.protocol_version
    )
    assert task_obj["status"]["state"] == "completed"

    canceled = transport.cancel_task(
        rpc_url, None, "v03-task-1", protocol_version=outcome.protocol_version
    )
    assert canceled is not None
    # Every RPC went directly to v0.3 with zero wasted v1.0 calls.
    assert seen_methods == ["tasks/get", "message/send", "tasks/get", "tasks/cancel"]


def test_rename_agent_migrates_secret_card_avatar_and_ledger(api, hermes_env):
    """POST /a2a/v1/agents/{agent}/rename atomically migrates config, .env secret,
    cached Agent Card, custom avatar, and delegation ledger rows.
    """
    client = TestClient(make_app(api))
    rev = client.get("/api/plugins/wing/a2a/v1/config").json()["revision"]
    r = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": rev,
            "callback_base_url": "",
            "agents": [
                {
                    "agent": "pi-rse",
                    "url": "http://pi-sre:30142",
                    "token": "rename-secret-token-1234",
                    "allowed_profiles": ["default"],
                    "appearance": {"shape": "circle", "color": "blue"},
                }
            ],
        },
    )
    assert r.status_code == 200
    assert "PI_RSE_A2A_BEARER=rename-secret-token-1234" in (hermes_env / ".env").read_text()

    # Attach cached card, custom avatar, and a delegation ledger row under old name.
    store.save_card(
        "pi-rse",
        {"name": "pi-sre", "description": "Pi coding agent", "skills": ["coding"]},
        default_home=hermes_env,
    )
    av_resp = client.put(
        "/api/plugins/wing/a2a/v1/agents/pi-rse/avatar",
        json={"content_type": "image/png", "data_base64": base64.b64encode(PNG_BYTES).decode()},
    )
    assert av_resp.status_code == 200

    lg = ledger.Ledger(store.a2a_data_dir(hermes_env))
    req_id, *_ = lg.prepare(
        "default",
        "pi-rse",
        "http://pi-sre:30142",
        "",
        "sess-ren",
        "Fix typo check",
        "",
        "",
    )
    lg.sent(req_id, "accepted", task_id="task-ren-1", rpc_url="http://pi-sre:30142")

    snap = client.get("/api/plugins/wing/a2a/v1/config").json()
    rename_resp = client.post(
        "/api/plugins/wing/a2a/v1/agents/pi-rse/rename",
        json={"new_name": "pi-sre", "revision": snap["revision"]},
    )
    assert rename_resp.status_code == 200
    renamed = rename_resp.json()
    assert renamed["agent"] == "pi-sre"
    assert [a["agent"] for a in renamed["agents"]] == ["pi-sre"]
    agent_view = renamed["agents"][0]
    assert agent_view["url"] == "http://pi-sre:30142"
    assert agent_view["has_secret"] is True
    assert agent_view["appearance"]["shape"] == "circle"
    assert agent_view["appearance"]["color"] == "blue"
    assert agent_view["appearance"]["avatar_hash"]
    assert agent_view["card"]["skills"] == ["coding"]

    # Secret migrated to new env key and old key removed.
    env_text = (hermes_env / ".env").read_text()
    assert "PI_SRE_A2A_BEARER=rename-secret-token-1234" in env_text
    assert "PI_RSE_A2A_BEARER" not in env_text
    assert store.load_runtime_config(hermes_env)["agents"]["pi-sre"]["secret"] == (
        "rename-secret-token-1234"
    )

    # Avatar moved and served under new name; old name returns 404.
    assert client.get("/api/plugins/wing/a2a/v1/agents/pi-sre/avatar").status_code == 200
    assert client.get("/api/plugins/wing/a2a/v1/agents/pi-rse/avatar").status_code == 404

    # Ledger row now belongs to pi-sre.
    row = lg.get_request(req_id)
    assert row is not None and row["agent"] == "pi-sre"

    # Rejects stale revision and invalid/same name cleanly.
    assert (
        client.post(
            "/api/plugins/wing/a2a/v1/agents/pi-sre/rename",
            json={"new_name": "pi-sre-2", "revision": snap["revision"]},
        ).status_code
        == 409
    )
    assert (
        client.post(
            "/api/plugins/wing/a2a/v1/agents/pi-sre/rename",
            json={"new_name": "pi-sre", "revision": renamed["revision"]},
        ).status_code
        == 409
    )


def test_project_a2a_result_extracts_failure_reasons_from_alternate_shapes():
    # 1. Plain string status.message
    rep, outcome, _, _ = ledger.project_a2a_result(
        {
            "id": "remote-task-1",
            "status": {"state": "TASK_STATE_FAILED", "message": "Provider quota exhausted."},
        },
        "req-1",
    )
    data = json.loads(rep)
    assert outcome == "failed"
    assert data["summary"] == "Provider quota exhausted."
    assert "Remote task ID: remote-task-1" in data["evidence"]

    # 2. Structured data part with error/code (no summary key)
    rep, outcome, _, _ = ledger.project_a2a_result(
        {
            "id": "req-2",
            "status": {
                "state": "TASK_STATE_FAILED",
                "message": {
                    "role": "ROLE_AGENT",
                    "parts": [{"data": {"code": "E_TIMEOUT", "error": "SSH dial timed out"}}],
                },
            },
        },
        "req-2",
    )
    data = json.loads(rep)
    assert outcome == "failed"
    assert data["summary"] == "SSH dial timed out (code E_TIMEOUT)"

    # 3. status.error / status.metadata fallback (does not duplicate code already in message)
    rep, outcome, _, _ = ledger.project_a2a_result(
        {
            "id": "req-3",
            "status": {
                "state": "TASK_STATE_FAILED",
                "metadata": {"error_message": "Upstream returned 503", "code": 503},
            },
        },
        "req-3",
    )
    data = json.loads(rep)
    assert outcome == "failed"
    assert data["summary"] == "Upstream returned 503"

    rep_code, outcome_code, _, _ = ledger.project_a2a_result(
        {
            "id": "req-3b",
            "status": {
                "state": "TASK_STATE_FAILED",
                "metadata": {"error_message": "Upstream unavailable", "code": 503},
            },
        },
        "req-3b",
    )
    data_code = json.loads(rep_code)
    assert outcome_code == "failed"
    assert data_code["summary"] == "Upstream unavailable (code 503)"

    # 4. task.history last agent message (ignoring ROLE_USER prompts)
    rep, outcome, _, _ = ledger.project_a2a_result(
        {
            "id": "req-4",
            "status": {"state": "TASK_STATE_FAILED"},
            "history": [
                {"role": "ROLE_USER", "parts": [{"text": "Check pod logs"}]},
                {
                    "role": "ROLE_AGENT",
                    "parts": [{"text": "kubectl failed: unauthorized for namespace prod"}],
                },
            ],
        },
        "req-4",
    )
    data = json.loads(rep)
    assert outcome == "failed"
    assert data["summary"] == "kubectl failed: unauthorized for namespace prod"

    # 5. task.history with only ROLE_USER must NOT echo user prompt as failure reason
    rep, outcome, _, _ = ledger.project_a2a_result(
        {
            "id": "req-5",
            "status": {"state": "TASK_STATE_FAILED"},
            "history": [{"role": "ROLE_USER", "parts": [{"text": "Private user prompt"}]}],
        },
        "req-5",
    )
    data = json.loads(rep)
    assert outcome == "failed"
    assert "Private user prompt" not in data["summary"]
    assert data["summary"] == "Remote agent reported task failure without an error message."


def test_project_a2a_result_distinguishes_empty_terminal_states_and_adds_diagnostics():
    # Empty TASK_STATE_FAILED with broker diagnostics
    rep, outcome, _, _ = ledger.project_a2a_result(
        {"id": "peer-task-99", "status": {"state": "TASK_STATE_FAILED"}},
        "req-empty-fail",
        secret_to_scrub="top-secret-token-1234",
        diagnostics={
            "source": "push callback",
            "remote_task_id": "peer-task-99",
            "last_status_text": "Calling peer with top-secret-token-1234",
            "last_poll_error": "GetTask returned HTTP 502",
            "elapsed_seconds": 19,
        },
    )
    data = json.loads(rep)
    assert outcome == "failed"
    assert data["summary"] == "Remote agent reported task failure without an error message."
    assert "A2A state: TASK_STATE_FAILED" in data["evidence"]
    assert "Received via: push callback" in data["evidence"]
    assert "Remote task ID: peer-task-99" in data["evidence"]
    assert "Last progress: Calling peer with [REDACTED]" in data["evidence"]
    assert "Last poll error: GetTask returned HTTP 502" in data["evidence"]
    assert "Duration: 19s" in data["evidence"]
    assert "top-secret-token-1234" not in rep

    # Empty TASK_STATE_CANCELED
    rep_c, outcome_c, _, _ = ledger.project_a2a_result(
        {"id": "req-empty-cancel", "status": {"state": "TASK_STATE_CANCELED"}},
        "req-empty-cancel",
    )
    data_c = json.loads(rep_c)
    assert outcome_c == "failed"
    assert data_c["summary"] == "Remote agent canceled the task without providing a reason."
    assert "A2A state: TASK_STATE_CANCELED" in data_c["evidence"]

    # Empty TASK_STATE_REJECTED
    rep_r, outcome_r, _, _ = ledger.project_a2a_result(
        {"id": "req-empty-reject", "status": {"state": "TASK_STATE_REJECTED"}},
        "req-empty-reject",
    )
    data_r = json.loads(rep_r)
    assert outcome_r == "failed"
    assert data_r["summary"] == "Remote agent rejected the task without providing a reason."
    assert "A2A state: TASK_STATE_REJECTED" in data_r["evidence"]


def test_empty_failed_push_webhook_keeps_duplicate_retry_deterministic(tmp_path):
    lg = ledger.Ledger(tmp_path)
    req_id, _ctx, _parent, push_token, _task = lg.prepare(
        "default",
        "pi-sre",
        "http://pi-sre:30142",
        "http://127.0.0.1:8644/a2a/notifications",
        "sess-dup-fail",
        "Investigate alert",
        "",
        "",
    )
    lg.sent(req_id, "accepted", task_id="remote-job-42", delivery_mode="push", push_registered=True)
    lg.update_progress(req_id, "Running diagnostics on node-2")

    payload = {
        "task": {
            "id": "remote-job-42",
            "contextId": req_id,
            "status": {
                "state": "TASK_STATE_FAILED",
                "timestamp": "2026-12-31T15:47:19Z",
            },
        }
    }
    body = json.dumps(payload).encode("utf-8")

    status1, accepted_id = lg.receive(body, token=push_token)
    assert status1 == "accepted"
    assert accepted_id == req_id

    row = lg.get_request(req_id)
    assert row is not None
    report = json.loads(row["report"])
    assert report["summary"] == "Remote agent reported task failure without an error message."
    assert "A2A state: TASK_STATE_FAILED" in report["evidence"]
    assert "Received via: push callback" in report["evidence"]
    assert "Remote task ID: remote-job-42" in report["evidence"]
    assert "Last progress: Running diagnostics on node-2" in report["evidence"]

    # Identical retry arriving later must still return 'duplicate' (never 409 Conflict).
    status2, dup_id = lg.receive(body, token=push_token)
    assert status2 == "duplicate"
    assert dup_id is None


def test_transport_preserves_http_and_jsonrpc_error_details(monkeypatch):
    def fake_discover(client, base_url):
        return (
            "http://127.0.0.1:9920/a2a",
            None,
            {"push_notifications": False, "protocol_version": "1.0"},
        )

    monkeypatch.setattr(discovery, "discover_card", fake_discover)

    # 1. HTTP 400 with JSON error body surfaces clean detail in rejected SendOutcome.
    def handler_400(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": "Invalid task parameters: missing field"}},
        )

    monkeypatch.setattr(
        discovery,
        "client",
        lambda bearer=None, timeout=15.0: httpx.Client(transport=httpx.MockTransport(handler_400)),
    )
    out = transport.send_message(
        "http://127.0.0.1:9920",
        "secret-tok-1234",
        message_id="m1",
        context_id="c1",
        task_text="Check health",
    )
    assert out.kind == "rejected"
    assert "HTTP 400" in out.error
    assert "Invalid task parameters: missing field" in out.error

    # 2. JSON-RPC -32603 raises SendMessageError with code & message (not swallowed).
    def handler_rpc_err(request: httpx.Request) -> httpx.Response:
        req_body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": req_body["id"],
                "error": {"code": -32603, "message": "Worker pool saturated"},
            },
        )

    monkeypatch.setattr(
        discovery,
        "client",
        lambda bearer=None, timeout=15.0: httpx.Client(
            transport=httpx.MockTransport(handler_rpc_err)
        ),
    )
    with pytest.raises(transport.SendMessageError) as exc_info:
        transport.send_message(
            "http://127.0.0.1:9920",
            "secret-tok-1234",
            message_id="m2",
            context_id="c2",
            task_text="Check health",
        )
    assert exc_info.value.code == -32603
    assert "Worker pool saturated" in str(exc_info.value)

    # 3. HTTP 502 with error detail raises SendMessageError preserving status & detail.
    def handler_502(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"detail": "Upstream gateway unavailable"})

    monkeypatch.setattr(
        discovery,
        "client",
        lambda bearer=None, timeout=15.0: httpx.Client(transport=httpx.MockTransport(handler_502)),
    )
    with pytest.raises(transport.SendMessageError) as exc_502:
        transport.send_message(
            "http://127.0.0.1:9920",
            "secret-tok-1234",
            message_id="m3",
            context_id="c3",
            task_text="Check health",
        )
    assert exc_502.value.http_status == 502
    assert "HTTP 502" in str(exc_502.value)
    assert "Upstream gateway unavailable" in str(exc_502.value)

    # 4. describe_error formats timeouts, connect errors, and scrubs bearer secrets.
    assert "Timed out waiting for remote agent after 300s (ReadTimeout)." == (
        transport.describe_error(httpx.ReadTimeout("timed out"), timeout=300.0)
    )
    assert "connection refused or unreachable" in transport.describe_error(
        httpx.ConnectError("failed")
    )
    scrubbed = transport.describe_error(
        transport.SendMessageError("Failed with secret-tok-1234"),
        secret_to_scrub="secret-tok-1234",
    )
    assert "secret-tok-1234" not in scrubbed
    assert "[REDACTED]" in scrubbed


def test_background_send_failure_reports_real_error_detail(api, hermes_env, monkeypatch):
    client = TestClient(make_app(api))
    rev = client.get("/api/plugins/wing/a2a/v1/config").json()["revision"]
    assert (
        client.put(
            "/api/plugins/wing/a2a/v1/config",
            json={
                "revision": rev,
                "callback_base_url": "",
                "agents": [
                    {
                        "agent": "slow-fail-peer",
                        "url": "http://127.0.0.1:9930",
                        "allowed_profiles": ["default"],
                    }
                ],
            },
        ).status_code
        == 200
    )

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    delivered = []
    monkeypatch.setattr(delivery, "submit", lambda home, row: delivered.append(dict(row)))

    def slow_failing_send(base_url, bearer, *, message_id, context_id, task_text, **kwargs):
        time.sleep(0.15)
        raise transport.SendMessageError(
            "Remote agent error (-32603): Model runner crashed with OOM",
            code=-32603,
        )

    monkeypatch.setattr(transport, "send_message", slow_failing_send)

    hb = broker.HostBroker(
        default_home=hermes_env,
        port=port,
        is_gateway_fn=lambda: True,
        ack_wait=0.05,
    )
    hb.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not broker.receiver_status(hermes_env).get("ready"):
            time.sleep(0.03)

        resp = broker.call_broker(
            hermes_env,
            {
                "action": "dispatch",
                "origin_profile": "default",
                "session_id": "sess-bg-fail",
                "agent": "slow-fail-peer",
                "task": "Run heavy job",
            },
        )
        assert resp["status"] == "accepted"

        deadline = time.monotonic() + 5
        while not delivered and time.monotonic() < deadline:
            time.sleep(0.03)
        assert len(delivered) == 1
        report = json.loads(delivered[0]["report"])
        assert report["outcome"] == "failed"
        assert "Model runner crashed with OOM" in report["summary"]
    finally:
        hb.stop()


def test_standalone_api_reload_evicts_stale_sibling_modules():
    """In-place plugin upgrades reload a2a/api.py; sibling modules must not stay stale."""
    import importlib.util
    import sys
    import types

    api_path = Path(__file__).resolve().parents[1] / "a2a" / "api.py"
    a2a_dir = api_path.parent
    pkg_name = f"_wing_a2a_pkg_{abs(hash(str(a2a_dir)))}"

    # Seed a stale synthetic package & stale store module lacking rename_card_unlocked.
    stale_pkg = types.ModuleType(pkg_name)
    stale_pkg.__path__ = [str(a2a_dir)]
    stale_pkg.__package__ = pkg_name
    stale_store = types.ModuleType(f"{pkg_name}.store")
    sys.modules[pkg_name] = stale_pkg
    sys.modules[f"{pkg_name}.store"] = stale_store

    spec = importlib.util.spec_from_file_location("wing_a2a_api_reload_test", api_path)
    assert spec is not None and spec.loader is not None
    reloaded_api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reloaded_api)

    assert reloaded_api.store is not stale_store
    assert hasattr(reloaded_api.store, "rename_card_unlocked")
    assert hasattr(reloaded_api.avatars, "rename_avatar")


def test_unrelated_config_yaml_change_does_not_cause_false_409_on_rename(api, hermes_env):
    """Unrelated writes to config.yaml (e.g. plugin update, model change) must not break A2A rename."""
    client = TestClient(make_app(api))
    rev0 = client.get("/api/plugins/wing/a2a/v1/config").json()["revision"]
    saved = client.put(
        "/api/plugins/wing/a2a/v1/config",
        json={
            "revision": rev0,
            "callback_base_url": "",
            "agents": [
                {
                    "agent": "pi-rse",
                    "url": "http://pi-sre:30142",
                    "allowed_profiles": ["default"],
                }
            ],
        },
    )
    assert saved.status_code == 200
    rev1 = saved.json()["revision"]

    # Mutate an unrelated key in config.yaml (simulating plugin update or model change).
    cfg_path = hermes_env / "config.yaml"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8") + "\nmodel: unrelated-change\n",
        encoding="utf-8",
    )

    # Rename with rev1 MUST succeed without false 409!
    renamed = client.post(
        "/api/plugins/wing/a2a/v1/agents/pi-rse/rename",
        json={"new_name": "pi-sre", "revision": rev1},
    )
    assert renamed.status_code == 200
    assert renamed.json()["agent"] == "pi-sre"

    # Real A2A change (now pi-sre) MUST still reject stale rev1 with 409.
    stale = client.post(
        "/api/plugins/wing/a2a/v1/agents/pi-sre/rename",
        json={"new_name": "pi-sre-2", "revision": rev1},
    )
    assert stale.status_code == 409


def test_prepare_reports_specific_rejection_reasons_for_follow_up_and_retry(tmp_path):
    lg = ledger.Ledger(tmp_path)
    req_id, _ctx, _parent, _tok, _task = lg.prepare(
        "default",
        "pi-sre",
        "http://pi-sre:30142",
        "",
        "sess-1",
        "Check nginx logs",
        "",
        "",
    )
    lg.sent(req_id, "accepted", task_id="remote-1", delivery_mode="polling", poll_state="active")

    # 1. Missing follow_up_to ID
    with pytest.raises(ValueError, match="was not found"):
        lg.prepare(
            "default", "pi-sre", "http://pi-sre:30142", "", "sess-1", "More", "missing-id", ""
        )

    # 2. Wrong agent in same chat
    with pytest.raises(ValueError, match="belongs to agent 'pi-sre', not 'other-agent'"):
        lg.prepare("default", "other-agent", "http://other:30142", "", "sess-1", "More", req_id, "")

    # 3. Different chat (must not leak agent or session details)
    with pytest.raises(ValueError, match="belongs to a different chat"):
        lg.prepare("default", "pi-sre", "http://pi-sre:30142", "", "sess-other", "More", req_id, "")

    # 4. Target request still accepted (not yet delivered)
    with pytest.raises(ValueError, match="status is 'accepted'"):
        lg.prepare("default", "pi-sre", "http://pi-sre:30142", "", "sess-1", "More", req_id, "")

    # 5. Target request was canceled
    lg.cancel(req_id)
    with pytest.raises(ValueError, match="was 'canceled'"):
        lg.prepare("default", "pi-sre", "http://pi-sre:30142", "", "sess-1", "More", req_id, "")

    # 6. Retry a non-uncertain request names its current status
    with pytest.raises(ValueError, match="status is 'canceled'"):
        lg.prepare("default", "pi-sre", "http://pi-sre:30142", "", "sess-1", "", "", req_id)

    # 7. Retry with changed task names the exact restriction
    with pytest.raises(ValueError, match="without changing task or follow_up_to"):
        lg.prepare("default", "pi-sre", "http://pi-sre:30142", "", "sess-1", "Edited", "", req_id)


def test_failed_report_with_nonempty_error_still_includes_full_diagnostics_and_rejected_summary(
    tmp_path,
):
    # Non-empty peer failure still attaches state, source, remote_task_id, progress, poll_error, and duration.
    rep, outcome, summary_preview, _ = ledger.project_a2a_result(
        {
            "id": "peer-task-77",
            "status": {
                "state": "TASK_STATE_FAILED",
                "message": {
                    "role": "ROLE_AGENT",
                    "parts": [{"text": "Tool exited with code 1"}],
                },
            },
        },
        "req-diag-nonempty",
        diagnostics={
            "source": "status poll (GetTask)",
            "remote_task_id": "peer-task-77",
            "last_status_text": "Running alert probe",
            "last_poll_error": "GetTask returned HTTP 503",
            "elapsed_seconds": 42,
        },
    )
    data = json.loads(rep)
    assert outcome == "failed"
    assert summary_preview == "Tool exited with code 1"
    assert "A2A state: TASK_STATE_FAILED" in data["evidence"]
    assert "Received via: status poll (GetTask)" in data["evidence"]
    assert "Remote task ID: peer-task-77" in data["evidence"]
    assert "Last progress: Running alert probe" in data["evidence"]
    assert "Last poll error: GetTask returned HTTP 503" in data["evidence"]
    assert "Duration: 42s" in data["evidence"]

    # Ledger.sent(..., status='rejected', error_summary=...) persists summary_preview,
    # and list_requests includes remote_task_id.
    lg = ledger.Ledger(tmp_path)
    req_id, _ctx, _parent, _tok, _task = lg.prepare(
        "default",
        "pi-sre",
        "http://pi-sre:30142",
        "",
        "sess-rej",
        "Check memory",
        "",
        "",
    )
    lg.sent(req_id, "rejected", error_summary="Remote agent returned HTTP 400: invalid params")
    items = lg.list_requests(origin_profile="default", session_id="sess-rej")
    assert len(items) == 1
    assert items[0]["delivery_status"] == "rejected"
    assert items[0]["summary_preview"] == "Remote agent returned HTTP 400: invalid params"
    assert "remote_task_id" in items[0]
