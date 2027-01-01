"""Pinned-host contract check, with no network.

Set HERMES_SOURCE_ROOT to the inspected Hermes checkout. CI always runs this.
"""

import importlib.util
import os
import shutil
import sys

import pytest
from conftest import ROOT


def test_installed_plugin_loads_routes_through_native_loader(tmp_path, monkeypatch):
    source = os.environ.get("HERMES_SOURCE_ROOT")
    if not source:
        pytest.skip("Set HERMES_SOURCE_ROOT to run the native Hermes contract check")
    monkeypatch.syspath_prepend(source)
    from hermes_cli.plugin_isolation import import_user_code

    installed = tmp_path / "plugins/wing"
    shutil.copytree(ROOT / "dashboard", installed / "dashboard")
    shutil.copytree(ROOT / "a2a", installed / "a2a")
    shutil.copy(ROOT / "plugin.yaml", installed / "plugin.yaml")
    shutil.copy(ROOT / "drafts.py", installed / "drafts.py")
    shutil.copy(ROOT / "connection_icons.py", installed / "connection_icons.py")
    shutil.copy(ROOT / "interactive_answers.py", installed / "interactive_answers.py")
    shutil.copy(ROOT / "quota_history.py", installed / "quota_history.py")
    shutil.copy(ROOT / "wing_sessions.py", installed / "wing_sessions.py")
    api = import_user_code(installed / "dashboard/plugin_api.py", "wing_native_contract")
    assert api is not None
    try:
        assert {route.path for route in api.router.routes} == {
            "/answers/v1/{session_id}/{surface_id}",
            "/answers/v1/{session_id}/{surface_id}/action",
            "/answers/v1/{session_id}/{surface_id}/receipt",
            "/quota-history/v1",
            "/sessions/v1",
            "/drafts/v1/{draft_id}/versions/{version}",
            "/a2a/v1/config",
            "/a2a/v1/agents/test",
            "/a2a/v1/requests",
            "/a2a/v1/requests/{request_id}/cancel",
            "/a2a/v1/requests/{request_id}/check",
            "/a2a/v1/agents/{agent}/avatar",
            "/a2a/v1/agents/{agent}/rename",
            "/connection-icons/v1",
            "/connection-icons/v1/{slug}",
        }
    finally:
        sys.modules.pop(api.__name__, None)


def test_native_profile_storage_keeps_exact_versions_without_provider_access(tmp_path, monkeypatch):
    source = os.environ.get("HERMES_SOURCE_ROOT")
    if not source:
        pytest.skip("Set HERMES_SOURCE_ROOT to run the native Hermes contract check")
    monkeypatch.syspath_prepend(source)
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    spec = importlib.util.spec_from_file_location("wing_draft_native", ROOT / "drafts.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    store = module.DraftStore()
    fields = {"to": ["hotel@example.com"], "cc": [], "bcc": [], "subject": "Stay", "body": "Hello"}
    token = set_hermes_home_override(tmp_path / "alice")
    try:
        saved = store.save(fields)
        assert store.read(saved["id"], 1) == saved
    finally:
        reset_hermes_home_override(token)
    token = set_hermes_home_override(tmp_path / "bob")
    try:
        with pytest.raises(module.DraftError) as error:
            store.read(saved["id"], 1)
        assert error.value.code == 404
    finally:
        reset_hermes_home_override(token)
    assert (tmp_path / "alice/plugin-data/wing/email-drafts.db").is_file()
