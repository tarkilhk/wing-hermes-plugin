import importlib.util
import sqlite3
import sys
from types import ModuleType, SimpleNamespace

import pytest
from conftest import PROFILE, ROOT, make_app
from fastapi.testclient import TestClient

_spec = importlib.util.spec_from_file_location("wing_sessions_test", ROOT / "wing_sessions.py")
sessions = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sessions)


def _wire_profile_db(tmp_path, monkeypatch, api=None):
    def db():
        conn = sqlite3.connect(tmp_path / f"{PROFILE.get()}.db")
        conn.execute("CREATE TABLE IF NOT EXISTS wing_sessions (session_id TEXT PRIMARY KEY)")
        return conn

    monkeypatch.setattr(sessions, "_database", db)
    if api is not None:
        monkeypatch.setattr(api._sessions, "_database", db)


def _mock_session_client(monkeypatch, value):
    hermes_cli = ModuleType("hermes_cli")
    plugin_session = ModuleType("hermes_cli.plugin_session")
    plugin_session.session_client = value if callable(value) else (lambda: value)
    hermes_cli.plugin_session = plugin_session
    monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.plugin_session", plugin_session)


def test_records_wing_created_session_idempotently_on_create_and_resume(tmp_path, monkeypatch):
    _wire_profile_db(tmp_path, monkeypatch)
    _mock_session_client(monkeypatch, {"name": "wing", "version": "1.6.0"})

    sessions.record_session_open(session_id="sess-b", action="create")
    sessions.record_session_open(session_id="sess-b", action="resume")
    sessions.record_session_open(session_id="sess-a", action="create")
    sessions.record_session_open(session_id="sess-a", action="resume")

    assert sessions.list_session_ids() == ["sess-a", "sess-b"]


@pytest.mark.parametrize(
    "creator",
    [
        None,
        {"name": "desktop", "version": "2.0.0"},
        {"name": "cli", "version": "0.24.0"},
        {"version": "1.6.0"},
        "wing",
    ],
)
def test_ignores_non_wing_session_creators_even_when_opened_from_wing(
    tmp_path, monkeypatch, creator
):
    _wire_profile_db(tmp_path, monkeypatch)
    _mock_session_client(monkeypatch, creator)

    sessions.record_session_open(
        session_id="sess-foreign",
        action="resume",
        turn_client={"name": "wing", "version": "1.6.0"},
    )

    assert sessions.list_session_ids() == []


def test_ignores_missing_plugin_session_module_and_invalid_ids(tmp_path, monkeypatch):
    _wire_profile_db(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, "hermes_cli.plugin_session", None)

    sessions.record_session_open(session_id="sess-no-host")
    assert sessions.list_session_ids() == []

    _mock_session_client(monkeypatch, {"name": "wing", "version": "1.6.0"})
    for bad_id in (None, "", "   ", 123, "x" * 257, " " * 257 + "a"):
        sessions.record_session_open(session_id=bad_id)
    assert sessions.list_session_ids() == []


def test_record_session_delete_removes_single_and_batch_preserving_others(tmp_path, monkeypatch):
    _wire_profile_db(tmp_path, monkeypatch)
    _mock_session_client(monkeypatch, {"name": "wing", "version": "1.6.0"})

    for sid in ("s1", "s2", "s3", "s4", "s5"):
        sessions.record_session_open(session_id=sid)

    sessions.record_session_delete(session_id="s2")
    assert sessions.list_session_ids() == ["s1", "s3", "s4", "s5"]

    sessions.record_session_delete(deleted_ids=["s1", "s4", "", None, 99])
    assert sessions.list_session_ids() == ["s3", "s5"]

    # Non-iterable or bare string deleted_ids must not delete characters or raise.
    sessions.record_session_delete(deleted_ids="s3")
    sessions.record_session_delete(session_id=None, deleted_ids=None)
    assert sessions.list_session_ids() == ["s3", "s5"]

    # Combining session_id and deleted_ids works in one call.
    sessions.record_session_delete(session_id="s3", deleted_ids=["s3"])
    assert sessions.list_session_ids() == ["s5"]


def test_dashboard_sessions_route_returns_sorted_profile_scoped_ids(api, tmp_path, monkeypatch):
    _wire_profile_db(tmp_path, monkeypatch, api=api)
    _mock_session_client(monkeypatch, {"name": "wing", "version": "1.6.0"})

    token = PROFILE.set("alice")
    try:
        sessions.record_session_open(session_id="sess-2")
        sessions.record_session_open(session_id="sess-1")
    finally:
        PROFILE.reset(token)

    token = PROFILE.set("bob")
    try:
        sessions.record_session_open(session_id="bob-only")
    finally:
        PROFILE.reset(token)

    with TestClient(make_app(api)) as client:
        alice = client.get("/api/plugins/wing/sessions/v1", params={"profile": "alice"})
        assert alice.status_code == 200
        assert alice.json() == {"session_ids": ["sess-1", "sess-2"]}

        bob = client.get("/api/plugins/wing/sessions/v1", params={"profile": "bob"})
        assert bob.status_code == 200
        assert bob.json() == {"session_ids": ["bob-only"]}

        default = client.get("/api/plugins/wing/sessions/v1")
        assert default.status_code == 200
        assert default.json() == {"session_ids": []}


def test_register_hooks_includes_session_open_and_delete(monkeypatch):
    pkg_name = "wing_session_hooks_test"
    spec = importlib.util.spec_from_file_location(
        pkg_name, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, pkg_name, module)
    spec.loader.exec_module(module)

    hooks = {}
    ctx = SimpleNamespace(
        register_system_prompt_section=lambda *args, **kwargs: None,
        register_hook=lambda name, fn: hooks.__setitem__(name, fn),
        register_skill=lambda *args, **kwargs: None,
        register_tool=lambda **kwargs: None,
        post_card=lambda card: {"ok": True},
    )
    module.register(ctx)

    ws = sys.modules[f"{pkg_name}.wing_sessions"]
    qh = sys.modules[f"{pkg_name}.quota_history"]
    assert set(hooks) == {
        "pre_llm_call",
        "post_llm_call",
        "on_session_open",
        "on_session_end",
        "on_session_delete",
    }
    assert hooks["on_session_open"] is ws.record_session_open
    assert hooks["on_session_delete"] is ws.record_session_delete
    assert hooks["post_llm_call"] is qh.record_from_cache
    assert hooks["on_session_end"] is qh.record_from_cache
