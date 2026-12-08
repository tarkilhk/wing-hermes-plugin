import importlib.util
import json
import sqlite3
from types import SimpleNamespace

import pytest
from conftest import ROOT, make_app
from fastapi.testclient import TestClient

_spec = importlib.util.spec_from_file_location(
    "answer_test_module", ROOT / "interactive_answers.py"
)
answers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(answers)
EXAMPLE = [
    {"id": "root", "component": "Column", "children": ["scope"]},
    {
        "id": "scope",
        "component": "ChoicePicker",
        "label": "Project scope",
        "options": [{"label": "API", "value": "api"}, {"label": "UI", "value": "ui"}],
    },
]


def test_round_trip_and_replay(api, tmp_path, monkeypatch):
    def db():
        connection = sqlite3.connect(tmp_path / "test.db")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS answers(id TEXT PRIMARY KEY,session_id TEXT,document TEXT,fields TEXT,response TEXT)"
        )
        return connection

    monkeypatch.setattr(answers, "_database", db)
    monkeypatch.setattr(api._answers, "_database", db)
    cards = []
    ctx = SimpleNamespace(
        turn_client=lambda: {"name": "wing", "version": "1.5.0"},
        post_card=lambda card, **kw: cards.append(card) or {"ok": True},
    )
    args = {"summary": "Pick a scope", "components": EXAMPLE}
    key = json.loads(answers.present(args, ctx=ctx, session_id="origin"))["surface_id"]
    assert json.loads(answers.present(args, ctx=ctx, session_id="origin"))["surface_id"] == key
    assert cards[0] == cards[1]
    client = TestClient(make_app(api))
    path = "/api/plugins/wing/answers/v1/origin/" + key
    assert client.get(path.replace("/origin/", "/other/")).status_code == 404
    document = client.get(path).json()["document"]
    assert document["createSurface"]["components"][1]["value"] == {"@path": "/answers/scope"}
    event = {
        "version": "1.0",
        "action": {
            "surfaceId": key,
            "name": "submit",
            "timestamp": "2026-12-08T00:00:00Z",
            "sourceComponentId": "root",
            "context": {"answers": {"scope": ["api"]}},
        },
    }
    from a2ui.core.schema import AgentToRendererMessage, RendererToAgentMessage
    from pydantic import TypeAdapter

    TypeAdapter(AgentToRendererMessage).validate_python(document)
    TypeAdapter(RendererToAgentMessage).validate_python(event)
    sent = client.post(path + "/action", json=event)
    assert sent.status_code == 200, sent.text
    assert sent.json() == {"event": event, "submission_id": key, "text": "Project scope: API"}
    assert client.post(path + "/action", json=event).json() == sent.json()
    assert client.post(path + "/receipt", json={"admission_id": "a-1"}).status_code == 200
    assert client.get(path).json()["response"]["admission_id"] == "a-1"
    event["action"]["context"]["answers"]["scope"] = ["ui"]
    assert client.post(path + "/action", json=event).status_code == 422
    event["action"]["context"]["answers"]["scope"] = ["bogus"]
    assert client.post(path + "/action", json=event).status_code == 422


@pytest.mark.parametrize(
    "client", [None, {"name": "desktop", "version": "3.0.0"}, {"name": "wing", "version": "1.4.2"}]
)
def test_only_capable_submitting_client(client):
    ctx = SimpleNamespace(turn_client=lambda: client)
    assert "error" in json.loads(answers.present({}, ctx=ctx, session_id="origin"))


def test_rejects_unsupported_components():
    with pytest.raises(ValueError):
        answers.compile_answer('root = Image("https://example.org/img")')


def test_model_can_discover_when_to_load_the_plugin_skill():
    path = ROOT / "__init__.py"
    spec = importlib.util.spec_from_file_location("wing_skill_registration", path)
    import sys

    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    skills = []
    sections = []
    ctx = SimpleNamespace(
        register_system_prompt_section=lambda name, render, **kwargs: sections.append(render),
        register_skill=lambda name, path, **meta: skills.append((name, path, meta)),
        register_tool=lambda **tool: None,
        post_card=lambda *args, **kwargs: {},
    )
    module.register(ctx)
    [guidance] = sections
    assert guidance({"client": "desktop", "client_version": "4.0.0"}) == ""
    assert guidance({"client": "wing", "client_version": "1.4.2"}) == ""
    for version in ("1.5.0", "1.5.0-dev", "1.5.0-perfqa"):
        assert "wing_present_ui" in guidance({"client": "wing", "client_version": version})
    for version in ("1.4.9-dev", "1.5.0-unknown"):
        assert guidance({"client": "wing", "client_version": version}) == ""
    [(name, skill_path, meta)] = skills
    assert name == "interactive-answer"
    assert meta["description"] == answers.WHEN
    assert meta["frontmatter"]["metadata"]["hermes"]["requires_tools"] == ["wing_present_ui"]
    assert answers.WHEN in skill_path.read_text()


def test_packaged_skill_matches_the_google_sdk_catalog_generator():
    spec = importlib.util.spec_from_file_location(
        "wing_catalog_build", ROOT / "scripts/build_interactive_skill.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert answers.SKILL.read_text() == mod.generate()


@pytest.mark.parametrize("bad_children", [["scope", "scope"], ["missing"], ["root"], []])
def test_form_tree_must_reach_each_field_once(bad_children):
    nodes = [{"id": "root", "component": "Column", "children": bad_children}, EXAMPLE[1]]
    with pytest.raises(answers.AnswerError):
        answers.compile_answer(nodes)
