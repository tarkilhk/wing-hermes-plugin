import importlib.util
import json
import re
import sqlite3
import sys
from types import ModuleType, SimpleNamespace

import pytest
import yaml
from a2ui.core.basic_catalog import BasicCatalog
from a2ui.core.schema import AgentToRendererMessage, ProtocolVersion, RendererToAgentMessage
from conftest import ROOT, make_app
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from pydantic import TypeAdapter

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

_AGENT_ADAPTER = TypeAdapter(AgentToRendererMessage)
_RENDERER_ADAPTER = TypeAdapter(RendererToAgentMessage)
_BASIC_V1_CATALOG = BasicCatalog(ProtocolVersion.V1_0)


def _assert_basic_catalog_v1_valid(nodes):
    for node in nodes:
        schema = _BASIC_V1_CATALOG.resolved_component_schema(node["component"])
        errors = list(Draft202012Validator(schema).iter_errors(node))
        assert not errors, (
            f"Component {node['id']} ({node['component']}) failed A2UI v1.0 BasicCatalog "
            f"validation: {[e.message for e in errors]}"
        )


def _wire_db(api, tmp_path, monkeypatch):
    def db():
        connection = sqlite3.connect(tmp_path / "test.db")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS answers("
            "id TEXT PRIMARY KEY,session_id TEXT,document TEXT,fields TEXT,response TEXT)"
        )
        return connection

    monkeypatch.setattr(answers, "_database", db)
    monkeypatch.setattr(api._answers, "_database", db)


def _ctx(version="1.6.0", cards=None):
    bucket = cards if cards is not None else []
    return SimpleNamespace(
        turn_client=lambda: {"name": "wing", "version": version},
        post_card=lambda card, **kw: bucket.append(card) or {"ok": True},
    )


def test_round_trip_and_replay_v1_backward_compat(api, tmp_path, monkeypatch):
    _wire_db(api, tmp_path, monkeypatch)
    cards = []
    ctx = _ctx("1.5.0", cards)
    args = {"summary": "Pick a scope", "components": EXAMPLE}
    key = json.loads(answers.present(args, ctx=ctx, session_id="origin"))["surface_id"]
    assert json.loads(answers.present(args, ctx=ctx, session_id="origin"))["surface_id"] == key
    assert cards[0] == cards[1]
    client = TestClient(make_app(api))
    path = "/api/plugins/wing/answers/v1/origin/" + key
    assert client.get(path.replace("/origin/", "/other/")).status_code == 404
    document = client.get(path).json()["document"]
    assert document["createSurface"]["catalogId"] == answers.V1_CATALOG_ID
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
    _AGENT_ADAPTER.validate_python(document)
    _RENDERER_ADAPTER.validate_python(event)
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


def test_v1_client_rejects_v2_components_and_data(api, tmp_path, monkeypatch):
    _wire_db(api, tmp_path, monkeypatch)
    ctx = _ctx("1.5.2")
    tf_result = json.loads(
        answers.present(
            {
                "summary": "Enter weight",
                "components": [
                    {"id": "root", "component": "Column", "children": ["weight"]},
                    {
                        "id": "weight",
                        "component": "TextField",
                        "label": "Weight",
                        "variant": "number",
                    },
                ],
            },
            ctx=ctx,
            session_id="origin",
        )
    )
    assert "error" in tf_result
    data_result = json.loads(
        answers.present(
            {"summary": "Pick", "components": EXAMPLE, "data": {"items": [1]}},
            ctx=ctx,
            session_id="origin",
        )
    )
    assert "error" in data_result


def test_v2_all_18_components_validate_against_google_a2ui_schema(api, tmp_path, monkeypatch):
    _wire_db(api, tmp_path, monkeypatch)
    ctx = _ctx("1.6.0-dev")
    components = [
        {
            "id": "root",
            "component": "Tabs",
            "tabs": [
                {"title": "Form", "child": "formCard"},
                {"title": "Media", "child": "mediaList"},
            ],
        },
        {"id": "formCard", "component": "Card", "child": "formCol"},
        {
            "id": "formCol",
            "component": "Column",
            "align": "stretch",
            "justify": "start",
            "children": [
                "headerRow",
                "sep",
                "weight",
                "notes",
                "pin",
                "tags",
                "agree",
                "score",
                "when",
                "helpModal",
                "btnRow",
            ],
        },
        {
            "id": "headerRow",
            "component": "Row",
            "align": "center",
            "children": ["icoStd", "icoSvg", "heading"],
        },
        {"id": "icoStd", "component": "Icon", "name": "favorite"},
        {"id": "icoSvg", "component": "Icon", "name": {"svgPath": "M10 10 H 90 V 90 H 10 Z"}},
        {
            "id": "heading",
            "component": "Text",
            "variant": "h3",
            "text": "Daily Check-in",
            "weight": 1,
        },
        {"id": "sep", "component": "Divider", "axis": "horizontal"},
        {
            "id": "weight",
            "component": "TextField",
            "label": "Weight (kg)",
            "placeholder": "70.5",
            "variant": "number",
            "value": "70.5",
            "required": True,
            "@checks": [
                {
                    "condition": {
                        "@call": "required",
                        "args": {"value": {"@path": "/answers/weight"}},
                    },
                    "message": "Weight is required.",
                }
            ],
        },
        {"id": "notes", "component": "TextField", "label": "Notes", "variant": "longText"},
        {"id": "pin", "component": "TextField", "label": "PIN", "variant": "obscured"},
        {
            "id": "tags",
            "component": "ChoicePicker",
            "label": "Mood",
            "variant": "multipleSelection",
            "displayStyle": "chips",
            "filterable": True,
            "required": False,
            "value": ["calm"],
            "options": [
                {"label": "Calm", "value": "calm"},
                {"label": "Energized", "value": "energized"},
                {"label": "Tired", "value": "tired"},
            ],
        },
        {"id": "agree", "component": "CheckBox", "label": "Fasted", "value": True},
        {
            "id": "score",
            "component": "Slider",
            "label": "Energy",
            "min": 1,
            "max": 10,
            "steps": 9,
            "value": 7,
        },
        {
            "id": "when",
            "component": "DateTimeInput",
            "label": "Timestamp",
            "enableDate": True,
            "enableTime": True,
            "min": "2026-01-01",
            "max": "2026-12-31",
            "value": "2026-12-12T08:30:00Z",
        },
        {"id": "helpModal", "component": "Modal", "trigger": "helpBtn", "content": "helpText"},
        {
            "id": "helpBtn",
            "component": "Button",
            "variant": "borderless",
            "child": "helpLbl",
            "action": {"event": {"name": "opened_help"}},
        },
        {"id": "helpLbl", "component": "Text", "variant": "caption", "text": "Help"},
        {"id": "helpText", "component": "Text", "variant": "body", "text": "Enter morning weight."},
        {
            "id": "btnRow",
            "component": "Row",
            "justify": "end",
            "children": ["submitBtn", "docsBtn"],
        },
        {
            "id": "submitBtn",
            "component": "Button",
            "variant": "primary",
            "child": "submitLbl",
            "action": {"event": {"name": "submit"}},
        },
        {"id": "submitLbl", "component": "Text", "text": "Save"},
        {
            "id": "docsBtn",
            "component": "Button",
            "variant": "default",
            "child": "docsLbl",
            "action": {
                "functionCall": {"@call": "openUrl", "args": {"url": "https://example.com/guide"}}
            },
        },
        {"id": "docsLbl", "component": "Text", "text": "Guide"},
        {
            "id": "mediaList",
            "component": "List",
            "direction": "vertical",
            "align": "stretch",
            "children": ["pic", "clip", "audio"],
        },
        {
            "id": "pic",
            "component": "Image",
            "url": "https://example.com/photo.png",
            "description": "Chart",
            "fit": "cover",
            "variant": "mediumFeature",
        },
        {
            "id": "clip",
            "component": "Video",
            "url": "https://example.com/demo.mp4",
            "posterUrl": "https://example.com/poster.png",
        },
        {
            "id": "audio",
            "component": "AudioPlayer",
            "url": "https://example.com/note.mp3",
            "description": "Voice memo",
        },
    ]
    all_kinds = {c["component"] for c in components}
    assert all_kinds == set(answers.V2_COMPONENTS.keys()) and len(all_kinds) == 18

    res = json.loads(
        answers.present(
            {"summary": "Daily check-in", "components": components, "data": {"unit": "metric"}},
            ctx=ctx,
            session_id="s1",
        )
    )
    key = res["surface_id"]
    client = TestClient(make_app(api))
    path = f"/api/plugins/wing/answers/v1/s1/{key}"
    document = client.get(path).json()["document"]
    _AGENT_ADAPTER.validate_python(document)

    surface = document["createSurface"]
    assert surface["catalogId"] == answers.V2_CATALOG_ID
    assert surface["dataModel"] == {
        "unit": "metric",
        "answers": {
            "weight": "70.5",
            "notes": "",
            "pin": "",
            "tags": ["calm"],
            "agree": True,
            "score": 7,
            "when": "2026-12-12T08:30:00Z",
        },
    }
    by_id = {c["id"]: c for c in surface["components"]}
    for field_id in ("weight", "notes", "pin", "tags", "agree", "score", "when"):
        assert by_id[field_id]["value"] == {"@path": f"/answers/{field_id}"}
        assert "required" not in by_id[field_id]

    event = {
        "version": "1.0",
        "action": {
            "surfaceId": key,
            "name": "submit",
            "timestamp": "2026-12-12T09:00:00Z",
            "sourceComponentId": "submitBtn",
            "context": {
                "answers": {
                    "weight": "71.2",
                    "notes": "",
                    "pin": "",
                    "tags": [],
                    "agree": False,
                    "score": 8,
                    "when": "2026-12-12",
                }
            },
        },
    }
    _RENDERER_ADAPTER.validate_python(event)
    sent = client.post(path + "/action", json=event)
    assert sent.status_code == 200, sent.text
    assert sent.json()["text"] == "\n".join(
        [
            "Weight (kg): 71.2",
            "Fasted: No",
            "Energy: 8",
            "Timestamp: 2026-12-12",
        ]
    )


def test_v2_textfield_number_optional_and_validation(api, tmp_path, monkeypatch):
    _wire_db(api, tmp_path, monkeypatch)
    ctx = _ctx("1.6.0")
    components = [
        {"id": "root", "component": "Column", "children": ["weight", "waist", "note"]},
        {
            "id": "weight",
            "component": "TextField",
            "label": "Weight (kg)",
            "variant": "number",
            "required": True,
            "value": 70.5,
        },
        {"id": "waist", "component": "TextField", "label": "Waist (cm)", "variant": "number"},
        {"id": "note", "component": "TextField", "label": "Note", "variant": "shortText"},
    ]
    key = json.loads(
        answers.present(
            {"summary": "Measurements", "components": components}, ctx=ctx, session_id="s1"
        )
    )["surface_id"]
    client = TestClient(make_app(api))
    path = f"/api/plugins/wing/answers/v1/s1/{key}"
    doc = client.get(path).json()["document"]
    assert doc["createSurface"]["dataModel"]["answers"] == {
        "weight": "70.5",
        "waist": "",
        "note": "",
    }

    def post(ans):
        ev = {
            "version": "1.0",
            "action": {
                "surfaceId": key,
                "name": "submit",
                "timestamp": "2026-12-12T09:00:00Z",
                "sourceComponentId": "root",
                "context": {"answers": ans},
            },
        }
        _RENDERER_ADAPTER.validate_python(ev)
        return client.post(path + "/action", json=ev)

    # Required blank rejected
    assert post({"weight": "  ", "waist": "", "note": ""}).status_code == 422
    # Non-numeric / NaN / inf rejected
    for bad in ("abc", "NaN", "inf", "-Infinity"):
        assert post({"weight": bad, "waist": "", "note": ""}).status_code == 422
    # Optional blank accepted
    ok = post({"weight": "70.5", "waist": "", "note": ""})
    assert ok.status_code == 200, ok.text
    assert ok.json()["text"] == "Weight (kg): 70.5"


def test_v2_checkbox_slider_datetime_validation(api, tmp_path, monkeypatch):
    _wire_db(api, tmp_path, monkeypatch)
    ctx = _ctx("1.6.0")
    components = [
        {"id": "root", "component": "Column", "children": ["agree", "optCheck", "rating", "dt"]},
        {"id": "agree", "component": "CheckBox", "label": "Accept terms", "required": True},
        {"id": "optCheck", "component": "CheckBox", "label": "Subscribe"},
        {"id": "rating", "component": "Slider", "label": "Rating", "min": 0, "max": 5, "steps": 5},
        {
            "id": "dt",
            "component": "DateTimeInput",
            "label": "Date",
            "enableDate": True,
            "required": True,
        },
    ]
    key = json.loads(
        answers.present({"summary": "Feedback", "components": components}, ctx=ctx, session_id="s1")
    )["surface_id"]
    client = TestClient(make_app(api))
    path = f"/api/plugins/wing/answers/v1/s1/{key}"

    def post(ans):
        return client.post(
            path + "/action",
            json={
                "version": "1.0",
                "action": {
                    "surfaceId": key,
                    "name": "submit",
                    "timestamp": "2026-12-12T09:00:00Z",
                    "sourceComponentId": "root",
                    "context": {"answers": ans},
                },
            },
        )

    assert (
        post({"agree": False, "optCheck": False, "rating": 3, "dt": "2026-12-12"}).status_code
        == 422
    )
    assert (
        post({"agree": True, "optCheck": False, "rating": 6, "dt": "2026-12-12"}).status_code == 422
    )
    assert (
        post({"agree": True, "optCheck": False, "rating": True, "dt": "2026-12-12"}).status_code
        == 422
    )
    assert (
        post({"agree": True, "optCheck": False, "rating": 3, "dt": "tomorrow"}).status_code == 422
    )
    assert post({"agree": True, "optCheck": False, "rating": 3, "dt": ""}).status_code == 422

    ok = post({"agree": True, "optCheck": False, "rating": 4.0, "dt": "2026-12-12"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["text"] == "Accept terms: Yes\nSubscribe: No\nRating: 4\nDate: 2026-12-12"


def test_v2_custom_button_event_and_pure_display_card(api, tmp_path, monkeypatch):
    _wire_db(api, tmp_path, monkeypatch)
    ctx = _ctx("1.6.0")
    components = [
        {"id": "root", "component": "Card", "child": "col"},
        {"id": "col", "component": "Column", "children": ["title", "note", "bookBtn"]},
        {"id": "title", "component": "Text", "variant": "h2", "text": "Flight JL43"},
        {"id": "note", "component": "TextField", "label": "Seat preference"},
        {
            "id": "bookBtn",
            "component": "Button",
            "variant": "primary",
            "child": "bookLbl",
            "action": {"event": {"name": "book_flight", "context": {"flight": "JL43"}}},
        },
        {"id": "bookLbl", "component": "Text", "text": "Book now"},
    ]
    key = json.loads(
        answers.present(
            {"summary": "Flight card", "components": components}, ctx=ctx, session_id="s1"
        )
    )["surface_id"]
    client = TestClient(make_app(api))
    path = f"/api/plugins/wing/answers/v1/s1/{key}"

    # Undeclared event name rejected
    bad = client.post(
        path + "/action",
        json={
            "version": "1.0",
            "action": {
                "surfaceId": key,
                "name": "delete_everything",
                "timestamp": "2026-12-12T09:00:00Z",
                "sourceComponentId": "bookBtn",
                "context": {},
            },
        },
    )
    assert bad.status_code == 422

    ev = {
        "version": "1.0",
        "action": {
            "surfaceId": key,
            "name": "book_flight",
            "timestamp": "2026-12-12T09:00:00Z",
            "sourceComponentId": "bookBtn",
            "context": {"flight": "JL43", "answers": {"note": "Window"}},
        },
    }
    _RENDERER_ADAPTER.validate_python(ev)
    ok = client.post(path + "/action", json=ev)
    assert ok.status_code == 200, ok.text
    assert (
        ok.json()["text"] == "Action: Book now (book_flight)\nSeat preference: Window\nflight: JL43"
    )

    # Pure display card (no inputs, no buttons) compiles cleanly in v2, rejected in v1
    display = [
        {"id": "root", "component": "Card", "child": "msg"},
        {"id": "msg", "component": "Text", "variant": "h4", "text": "All systems operational."},
    ]
    nodes, fields = answers.compile_answer(display, catalog_version=2)
    assert len(nodes) == 2 and fields == {}
    with pytest.raises(answers.AnswerError):
        answers.compile_answer(display, catalog_version=1)


@pytest.mark.parametrize(
    "bad_url",
    [
        "javascript:alert(1)",
        "file:///etc/passwd",
        "data:text/html,<script>alert(1)</script>",
        "ftp://example.com/a.png",
        "not-a-url",
    ],
)
def test_rejects_unsafe_urls_across_media_and_open_url(bad_url):
    for comp in (
        {"id": "item", "component": "Image", "url": bad_url},
        {"id": "item", "component": "AudioPlayer", "url": bad_url},
        {"id": "item", "component": "Video", "url": bad_url},
        {
            "id": "item",
            "component": "Video",
            "url": "https://example.com/v.mp4",
            "posterUrl": bad_url,
        },
    ):
        with pytest.raises(answers.AnswerError):
            answers.compile_answer(
                [{"id": "root", "component": "Column", "children": ["item"]}, comp],
                catalog_version=2,
            )
    with pytest.raises(answers.AnswerError):
        answers.compile_answer(
            [
                {"id": "root", "component": "Column", "children": ["btn"]},
                {
                    "id": "btn",
                    "component": "Button",
                    "child": "lbl",
                    "action": {"functionCall": {"@call": "openUrl", "args": {"url": bad_url}}},
                },
                {"id": "lbl", "component": "Text", "text": "Open"},
            ],
            catalog_version=2,
        )


def test_component_count_limits_v1_vs_v2():
    # 50 components: rejected in v1 (max 48), accepted in v2 (max 128)
    children = [f"t{i}" for i in range(49)]
    nodes = [{"id": "root", "component": "Column", "children": children}] + [
        {"id": cid, "component": "Text", "text": f"Item {cid}"} for cid in children
    ]
    with pytest.raises(answers.AnswerError):
        answers.compile_answer(nodes, catalog_version=1)
    compiled, _ = answers.compile_answer(nodes, catalog_version=2)
    assert len(compiled) == 50

    # 129 components: rejected in v2
    too_many = [f"t{i}" for i in range(128)]
    big = [{"id": "root", "component": "Column", "children": too_many}] + [
        {"id": cid, "component": "Text", "text": f"Item {cid}"} for cid in too_many
    ]
    with pytest.raises(answers.AnswerError):
        answers.compile_answer(big, catalog_version=2)


@pytest.mark.parametrize(
    ("client", "session_id"),
    [
        (None, "origin"),
        ({"name": "desktop", "version": "3.0.0"}, "origin"),
        ({"name": "wing", "version": "1.4.2"}, "origin"),
        ({"name": "wing", "version": "1.5.0-unknown"}, "origin"),
        ({"name": "wing", "version": "1.6.0"}, None),
        ({"name": "wing", "version": "1.6.0"}, ""),
    ],
)
def test_only_capable_submitting_client(api, tmp_path, monkeypatch, client, session_id):
    _wire_db(api, tmp_path, monkeypatch)
    valid_args = {"summary": "Pick a scope", "components": EXAMPLE}
    cards = []
    ctx = SimpleNamespace(
        turn_client=lambda: client,
        post_card=lambda card, **kw: cards.append(card) or {"ok": True},
    )
    result = json.loads(answers.present(valid_args, ctx=ctx, session_id=session_id))
    assert result == {"error": "This turn has no Wing renderer. Answer the user in chat."}
    assert cards == []


@pytest.mark.parametrize("version", ["1.5.0", "1.6.0"])
def test_capable_client_succeeds_with_valid_payload(api, tmp_path, monkeypatch, version):
    _wire_db(api, tmp_path, monkeypatch)
    valid_args = {"summary": "Pick a scope", "components": EXAMPLE}
    cards = []
    ctx = _ctx(version, cards)
    result = json.loads(answers.present(valid_args, ctx=ctx, session_id="origin"))
    assert "error" not in result
    assert result["surface_id"].startswith("ui_")
    assert len(cards) == 1


def test_rejects_unsupported_components():
    with pytest.raises(ValueError):
        answers.compile_answer('root = Image("https://example.org/img")')
    with pytest.raises(answers.AnswerError):
        answers.compile_answer(
            [
                {"id": "root", "component": "Column", "children": ["wv"]},
                {"id": "wv", "component": "WebView", "url": "https://example.com"},
            ],
            catalog_version=2,
        )


def test_tool_search_keyword_discoverability():
    for text in (answers.WHEN, answers.SCHEMA["description"]):
        lower = text.lower()
        for keyword in ("a2ui", "form", "inputs", "choices", "wing", "wing:interactive-answer"):
            assert keyword in lower, f"Missing {keyword!r} in {text!r}"


def test_model_can_discover_guidance_and_hooks(monkeypatch):
    path = ROOT / "__init__.py"
    spec = importlib.util.spec_from_file_location("wing_skill_registration", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    skills = []
    sections = []
    hooks = []
    current_client = {"name": "wing", "version": "1.6.0"}
    ctx = SimpleNamespace(
        register_system_prompt_section=lambda name, render, **kwargs: sections.append(
            (name, render, kwargs)
        ),
        register_hook=lambda event, handler: hooks.append((event, handler)),
        register_skill=lambda name, path, **meta: skills.append((name, path, meta)),
        register_tool=lambda **tool: None,
        post_card=lambda *args, **kwargs: {},
        turn_client=lambda: current_client,
    )
    module.register(ctx)
    [(sec_name, guidance, sec_kwargs)] = sections
    assert sec_name == "wing.interactive-answers"
    assert sec_kwargs["max_chars"] == 1800

    assert guidance({"client": "desktop", "client_version": "4.0.0"}) == ""
    assert guidance({"client": "wing", "client_version": "1.4.2"}) == ""
    for version in ("1.4.9-dev", "1.5.0-unknown"):
        assert guidance({"client": "wing", "client_version": version}) == ""

    for version in ("1.5.0", "1.5.0-dev", "1.5.0-perfqa"):
        v1_text = guidance({"client": "wing", "client_version": version})
        assert len(v1_text) <= 1800
        assert "wing_present_ui" in v1_text
        assert "Wing Android app" in v1_text
        assert "::preview" in v1_text
        assert "window.hermes.send" in v1_text
        assert "MEDIA:/absolute/path" in v1_text
        assert "ONLY `ChoicePicker`, `Text`, and `Column`" in v1_text

    for version in ("1.6.0", "1.6.0-dev", "1.6.1-perfqa"):
        v2_text = guidance({"client": "wing", "client_version": version})
        assert len(v2_text) <= 1800
        assert "wing_present_ui" in v2_text
        assert "Wing Android app" in v2_text
        assert "::preview" in v2_text
        assert "wing_email_draft" in v2_text
        assert "tool_search" in v2_text
        for comp in (
            "TextField",
            "ChoicePicker",
            "CheckBox",
            "Slider",
            "DateTimeInput",
            "Button",
            "Tabs",
            "Modal",
            "AudioPlayer",
            "Video",
        ):
            assert comp in v2_text

    # Verify pre_llm_call hook registration and behavior
    hooks_by_name = dict(hooks)
    assert "pre_llm_call" in hooks_by_name
    turn_hook = hooks_by_name["pre_llm_call"]

    # Desktop / CLI / unsupported -> None
    current_client = {"name": "desktop", "version": "4.0.0"}
    assert turn_hook(user_message="show me an A2UI form") is None
    current_client = {"name": "wing", "version": "1.4.2"}
    assert turn_hook(user_message="show me an A2UI form") is None
    # Broken ctx without turn_client -> None
    assert answers.turn_guidance(ctx=SimpleNamespace(), user_message="A2UI") is None

    # Mock hermes_cli.plugin_session.session_client()
    session_state = {"client": {"name": "wing", "version": "1.6.0"}}
    hermes_cli_mod = ModuleType("hermes_cli")
    plugin_session_mod = ModuleType("hermes_cli.plugin_session")
    plugin_session_mod.session_client = lambda: session_state["client"]
    monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli_mod)
    monkeypatch.setitem(sys.modules, "hermes_cli.plugin_session", plugin_session_mod)

    # Normal Wing 1.6 session + ordinary message -> silent (None)
    current_client = {"name": "wing", "version": "1.6.0"}
    assert turn_hook(user_message="What is the capital of Japan?") is None

    # Same Wing 1.6 session + message mentioning A2UI / interactive form / ::preview -> context reminder
    for prompt in (
        "Build an A2UI card",
        "Give me an interactive form",
        "Don't use ::preview",
        "In Wing please",
    ):
        res = turn_hook(user_message=prompt)
        assert isinstance(res, dict) and "context" in res
        assert "TextField" in res["context"] and "::preview" in res["context"]

    # Resumed session created on Desktop or unknown (None) -> context reminder even on ordinary message
    for creator in (
        None,
        {"name": "desktop", "version": "4.0.0"},
        {"name": "wing", "version": "1.5.0"},
    ):
        session_state["client"] = creator
        res = turn_hook(user_message="Help me log my weight")
        assert isinstance(res, dict) and "TextField" in res["context"]

    # Wing 1.5 turn on Desktop-created session -> v1 choice-only reminder
    current_client = {"name": "wing", "version": "1.5.1"}
    session_state["client"] = {"name": "desktop", "version": "4.0.0"}
    res_v1 = turn_hook(user_message="Help me pick dinner")
    assert isinstance(res_v1, dict) and "ONLY ChoicePicker, Text, and Column" in res_v1["context"]

    by_name = {name: (skill_path, meta) for name, skill_path, meta in skills}
    assert set(by_name) == {"interactive-answer", "async"}
    skill_path, meta = by_name["interactive-answer"]
    assert meta["description"] == answers.WHEN
    assert meta["frontmatter"]["metadata"]["hermes"]["requires_tools"] == ["wing_present_ui"]
    assert answers.WHEN in skill_path.read_text()


def test_packaged_skill_matches_the_google_sdk_catalog_generator():
    spec = importlib.util.spec_from_file_location(
        "wing_catalog_build", ROOT / "scripts/build_interactive_skill.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    content = answers.SKILL.read_text()
    assert content == mod.generate()
    # Verify YAML frontmatter is valid and all JSON examples compile + validate
    fm = yaml.safe_load(re.match(r"^---\n(.*?)\n---\n", content, re.S).group(1))
    assert fm["name"] == "interactive-answer"
    assert fm["description"] == answers.WHEN
    examples = re.findall(r"```json\n(.*?)\n```", content, re.S)
    assert len(examples) >= 2
    for idx, raw in enumerate(examples):
        payload = json.loads(raw)
        nodes, fields = answers.compile_answer(payload["components"], catalog_version=2)
        _assert_basic_catalog_v1_valid(nodes)
        _AGENT_ADAPTER.validate_python(
            {
                "version": "1.0",
                "createSurface": {
                    "surfaceId": f"ui_skill_ex_{idx}",
                    "catalogId": answers.V2_CATALOG_ID,
                    "components": nodes,
                    "dataModel": {"answers": answers._initial_answers(fields)},
                },
            }
        )


@pytest.mark.parametrize("bad_children", [["scope", "scope"], ["missing"], ["root"], []])
def test_form_tree_must_reach_each_field_once(bad_children):
    nodes = [{"id": "root", "component": "Column", "children": bad_children}, EXAMPLE[1]]
    with pytest.raises(answers.AnswerError):
        answers.compile_answer(nodes)


def test_v2_action_accepts_catalog_id_emitted_by_a2ui_flutter(api, tmp_path, monkeypatch):
    _wire_db(api, tmp_path, monkeypatch)
    ctx = _ctx("1.6.0")
    components = [
        {"id": "root", "component": "Column", "children": ["note", "go"]},
        {"id": "note", "component": "TextField", "label": "Note"},
        {
            "id": "go",
            "component": "Button",
            "child": "goLabel",
            "action": {"event": {"name": "submit"}},
        },
        {"id": "goLabel", "component": "Text", "text": "Send"},
    ]
    key = json.loads(
        answers.present(
            {"summary": "Send note", "components": components}, ctx=ctx, session_id="s1"
        )
    )["surface_id"]
    client = TestClient(make_app(api))
    path = f"/api/plugins/wing/answers/v1/s1/{key}"
    ev = {
        "version": "1.0",
        "action": {
            "surfaceId": key,
            "name": "submit",
            "timestamp": "2026-12-12T09:00:00Z",
            "sourceComponentId": "go",
            "catalogId": answers.V2_CATALOG_ID,
            "context": {"answers": {"note": "70.5"}},
        },
    }
    ok = client.post(path + "/action", json=ev)
    assert ok.status_code == 200, ok.text
    assert ok.json()["text"] == "Note: 70.5"
    bad = dict(ev, action={**ev["action"], "catalogId": "https://evil.example/cat"})
    assert client.post(path + "/action", json=bad).status_code == 422


def test_text_heading_variants_normalize_to_spec_valid_markdown():
    components = [
        {"id": "root", "component": "Column", "children": ["t1", "t2", "t3", "t4", "t5", "t6"]},
        {"id": "t1", "component": "Text", "variant": "h1", "text": "Title"},
        {"id": "t2", "component": "Text", "variant": "h3", "text": "Corner measurements"},
        {"id": "t3", "component": "Text", "variant": "h2", "text": "## Already prefixed"},
        {"id": "t4", "component": "Text", "variant": "h4", "text": "Line 1\nLine 2"},
        {"id": "t5", "component": "Text", "variant": "body", "text": "Body text"},
        {"id": "t6", "component": "Text", "variant": "caption", "text": "Caption text"},
    ]
    nodes, _ = answers.compile_answer(components, catalog_version=2)
    _assert_basic_catalog_v1_valid(nodes)
    by_id = {n["id"]: n for n in nodes}
    assert by_id["t1"] == {"id": "t1", "component": "Text", "text": "# Title"}
    assert by_id["t2"] == {"id": "t2", "component": "Text", "text": "### Corner measurements"}
    assert by_id["t3"] == {"id": "t3", "component": "Text", "text": "## Already prefixed"}
    assert by_id["t4"] == {"id": "t4", "component": "Text", "text": "Line 1\nLine 2"}
    assert by_id["t5"]["variant"] == "body"
    assert by_id["t6"]["variant"] == "caption"

    with pytest.raises(answers.AnswerError):
        answers.compile_answer(
            [
                {"id": "root", "component": "Column", "children": ["bad"]},
                {"id": "bad", "component": "Text", "variant": "h6", "text": "Nope"},
            ],
            catalog_version=2,
        )


def test_all_18_v2_components_pass_basic_catalog_v1_schema():
    components = [
        {
            "id": "root",
            "component": "Tabs",
            "tabs": [
                {"title": "Inputs", "child": "inputsCol"},
                {"title": "Display", "child": "displayCard"},
            ],
        },
        {
            "id": "inputsCol",
            "component": "Column",
            "children": ["heading", "row1", "chk", "sld", "dt", "pick", "submitBtn"],
        },
        {"id": "heading", "component": "Text", "text": "### Measurements"},
        {"id": "row1", "component": "Row", "children": ["w", "h"]},
        {"id": "w", "component": "TextField", "label": "Width", "variant": "number", "weight": 1},
        {"id": "h", "component": "TextField", "label": "Height", "variant": "number", "weight": 1},
        {"id": "chk", "component": "CheckBox", "label": "Photo taken", "value": False},
        {"id": "sld", "component": "Slider", "label": "Score", "min": 1, "max": 5, "steps": 4},
        {"id": "dt", "component": "DateTimeInput", "label": "Visit date", "enableDate": True},
        {
            "id": "pick",
            "component": "ChoicePicker",
            "label": "Room",
            "displayStyle": "chips",
            "options": [{"label": "Corner", "value": "corner"}, {"label": "Cab", "value": "cab"}],
        },
        {
            "id": "submitBtn",
            "component": "Button",
            "variant": "primary",
            "child": "submitLbl",
            "action": {"event": {"name": "submit"}},
        },
        {"id": "submitLbl", "component": "Text", "text": "Send"},
        {"id": "displayCard", "component": "Card", "child": "displayList"},
        {
            "id": "displayList",
            "component": "List",
            "children": ["ico", "div", "img", "aud", "vid", "mod"],
        },
        {"id": "ico", "component": "Icon", "name": "camera"},
        {"id": "div", "component": "Divider", "axis": "horizontal"},
        {"id": "img", "component": "Image", "url": "https://example.com/pic.png"},
        {"id": "aud", "component": "AudioPlayer", "url": "https://example.com/a.mp3"},
        {"id": "vid", "component": "Video", "url": "https://example.com/v.mp4"},
        {"id": "mod", "component": "Modal", "trigger": "modTrig", "content": "modBody"},
        {"id": "modTrig", "component": "Text", "text": "Open"},
        {"id": "modBody", "component": "Text", "variant": "caption", "text": "Details"},
    ]
    nodes, _ = answers.compile_answer(components, catalog_version=2)
    _assert_basic_catalog_v1_valid(nodes)


def test_compacted_session_lineage_resolves_read_action_and_receipt(api, tmp_path, monkeypatch):
    _wire_db(api, tmp_path, monkeypatch)
    ctx = _ctx("1.6.0")
    key = json.loads(
        answers.present(
            {
                "summary": "Curtain measurements",
                "components": [
                    {"id": "root", "component": "Column", "children": ["w"]},
                    {"id": "w", "component": "TextField", "label": "Width", "variant": "number"},
                ],
            },
            ctx=ctx,
            session_id="seg2",
        )
    )["surface_id"]

    lineages = {
        "seg1": ["seg1", "seg2", "seg3"],
        "seg2": ["seg1", "seg2", "seg3"],
        "seg3": ["seg1", "seg2", "seg3"],
        "fork1": ["fork1"],
        "other": ["other"],
    }

    class FakeSessionDB:
        def __init__(self, *, read_only=False):
            assert read_only is True
            self.closed = False

        def get_compression_lineage(self, sid):
            return lineages.get(sid, [sid])

        def close(self):
            self.closed = True

    hermes_state_mod = ModuleType("hermes_state")
    hermes_state_mod.SessionDB = FakeSessionDB
    monkeypatch.setitem(sys.modules, "hermes_state", hermes_state_mod)

    client = TestClient(make_app(api))
    # Original logical session ID (seg1) and later compacted tip (seg3) can read the seg2 card.
    assert client.get(f"/api/plugins/wing/answers/v1/seg1/{key}").status_code == 200
    assert client.get(f"/api/plugins/wing/answers/v1/seg3/{key}").status_code == 200
    # Unrelated or forked sessions remain isolated (404).
    assert client.get(f"/api/plugins/wing/answers/v1/other/{key}").status_code == 404
    assert client.get(f"/api/plugins/wing/answers/v1/fork1/{key}").status_code == 404

    ev = {
        "version": "1.0",
        "action": {
            "surfaceId": key,
            "name": "submit",
            "timestamp": "2026-12-13T08:15:00Z",
            "sourceComponentId": "root",
            "context": {"answers": {"w": "245"}},
        },
    }
    # Action and receipt succeed via seg1 (pre-compaction ID) or seg3 (post-compaction tip).
    res = client.post(f"/api/plugins/wing/answers/v1/seg1/{key}/action", json=ev)
    assert res.status_code == 200, res.text
    assert res.json()["text"] == "Width: 245"
    rec = client.post(
        f"/api/plugins/wing/answers/v1/seg3/{key}/receipt", json={"admission_id": "adm-9"}
    )
    assert rec.status_code == 200, rec.text
    assert rec.json() == {"admission_id": "adm-9"}
    assert (
        client.post(f"/api/plugins/wing/answers/v1/other/{key}/action", json=ev).status_code == 404
    )

    # Fails closed when SessionDB cannot be imported or raises.
    monkeypatch.delitem(sys.modules, "hermes_state")
    assert client.get(f"/api/plugins/wing/answers/v1/seg1/{key}").status_code == 404
    assert client.get(f"/api/plugins/wing/answers/v1/seg2/{key}").status_code == 200
