"""Generate immutable A2UI answers and bind their replies to the originating chat."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import closing
from datetime import datetime
from pathlib import Path

CATALOG_ID = "https://tarkilhk.github.io/Wing/catalogs/answers/v1"
SKILL = Path(__file__).parent / "skills/interactive-answer/SKILL.md"
WHEN = (
    "Offer interactive choices in Wing when someone needs to pick among concrete options "
    "or adjust several related preferences. Answer facts, explanations, requests for your "
    "recommendation, and text-only requests directly."
)


def _object(properties, required):
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _string(limit):
    return {"type": "string", "minLength": 1, "maxLength": limit}


def _component(kind, properties, required):
    return _object(
        {"component": {"const": kind}, "id": _string(48), **properties},
        ["component", "id", *required],
    )


COMPONENTS = {
    "Column": _component(
        "Column",
        {"children": {"type": "array", "items": _string(48), "minItems": 1, "maxItems": 47}},
        ["children"],
    ),
    "Text": _component("Text", {"text": _string(1200)}, ["text"]),
    "ChoicePicker": _component(
        "ChoicePicker",
        {
            "label": _string(180),
            "variant": {"type": "string", "enum": ["mutuallyExclusive", "multipleSelection"]},
            "options": {
                "type": "array",
                "minItems": 2,
                "maxItems": 24,
                "items": _object({"label": _string(200), "value": _string(80)}, ["label", "value"]),
            },
        },
        ["label", "options"],
    ),
}


def supports_client(name, version):
    # Flutter's Android debug and profile builds retain the release catalog.
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-(?:dev|perfqa))?", str(version))
    return name == "wing" and match is not None and tuple(map(int, match.groups())) >= (1, 5, 0)


def presentation_guidance(info):
    if not supports_client(info.get("client"), info.get("client_version")):
        return ""
    return (
        "When the user asks to pick from concrete options, first call wing_present_ui. "
        "A request to use or summarize their choices afterward still starts with a saved "
        "form. For example, choosing a train fare and optional extras belongs in one form. "
        "If the tool is deferred, find wing_present_ui with tool_search, then invoke it "
        "with tool_call. The wing:interactive-answer skill describes how to compose the form. "
        "Use clarify for a missing prerequisite to work already underway. Answer facts, "
        "explanations, requested recommendations and explicit text-only requests in chat. "
        "If the form cannot be delivered, continue in chat."
    )


SCHEMA = {
    "name": "wing_present_ui",
    "description": WHEN
    + " Load wing:interactive-answer for examples. Wing binds the pickers and submits their values.",
    "parameters": _object(
        {
            "summary": _string(360),
            "components": {
                "type": "array",
                "minItems": 2,
                "maxItems": 48,
                "description": "A2UI components in a tree with a Column named root.",
                "items": {"anyOf": list(COMPONENTS.values())},
            },
        },
        ["summary", "components"],
    ),
}


class AnswerError(ValueError):
    pass


def _text(value, limit):
    return isinstance(value, str) and 0 < len(value.strip()) <= limit and len(value) <= limit


def compile_answer(components):
    if not isinstance(components, list) or not 2 <= len(components) <= 48:
        raise AnswerError("Supply 2 to 48 components.")
    if len(_json(components)) > 24000:
        raise AnswerError("Shorten the form to 24000 characters.")
    nodes = []
    for component in components:
        if not isinstance(component, dict):
            raise AnswerError("Each component must be an object.")
        kind = component.get("component")
        if not isinstance(kind, str):
            raise AnswerError("Each component needs a component type.")
        schema = COMPONENTS.get(kind)
        if (
            not schema
            or not set(component) <= schema["properties"].keys()
            or not set(schema["required"]) <= set(component)
        ):
            raise AnswerError("Use the documented properties for Column, Text and ChoicePicker.")
        nodes.append(dict(component))
    fields = {}
    for node in nodes:
        kind, key = node["component"], node["id"]
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,47}", key):
            raise AnswerError(
                "Use short, distinct alphanumeric component IDs starting with a letter."
            )
        if kind == "ChoicePicker":
            if not _text(node.get("label"), 180) or "${" in node["label"]:
                raise AnswerError(f"{key} needs a short question in label.")
            options = node.get("options")
            if not isinstance(options, list) or not 2 <= len(options) <= 24:
                raise AnswerError(f"{key} needs between 2 and 24 options.")
            labels = {}
            if node.get("variant", "mutuallyExclusive") not in (
                "multipleSelection",
                "mutuallyExclusive",
            ):
                raise AnswerError(f"{key} has an unknown selection variant.")
            for option in options:
                if not isinstance(option, dict) or option.keys() != {"label", "value"}:
                    raise AnswerError(f"{key} options need a label and value.")
                val, label = option.get("value"), option.get("label")
                if (
                    not _text(val, 80)
                    or not _text(label, 200)
                    or val in labels
                    or "${" in label
                    or "${" in val
                ):
                    raise AnswerError(f"{key} needs distinct option values and readable labels.")
                labels[val] = label
            multiple = node.get("variant") == "multipleSelection"
            fields[key] = {"label": node["label"], "multiple": multiple, "options": labels}
            node.clear()
            node.update(
                id=key,
                component=kind,
                label=fields[key]["label"],
                options=options,
                value={"@path": f"/answers/{key}"},
                variant="multipleSelection" if multiple else "mutuallyExclusive",
            )
        elif kind == "Text" and _text(node.get("text"), 1200):
            value = node["text"]
            if "${" in value:
                raise AnswerError("Use literal text without expressions.")
            node.clear()
            node.update(id=key, component=kind, text=value)
        elif kind == "Column" and isinstance(node.get("children"), list):
            children = node["children"]
            if not 1 <= len(children) <= 47:
                raise AnswerError(f"{key} must contain between 1 and 47 children.")
            node.clear()
            node.update(id=key, component=kind, children=children)
        else:
            raise AnswerError(f"{key} must be a Text, Column or ChoicePicker.")
    by_id = {node["id"]: node for node in nodes}
    if len(by_id) != len(nodes) or by_id.get("root", {}).get("component") != "Column":
        raise AnswerError("Use distinct component IDs and a root Column.")
    visited = set()
    pending = ["root"]
    while pending:
        key = pending.pop()
        if not isinstance(key, str) or key not in by_id or key in visited:
            raise AnswerError("Each component must appear exactly once under root.")
        visited.add(key)
        pending.extend(by_id[key].get("children", []))
    if len(visited) != len(nodes):
        raise AnswerError("Each component must be reachable from root.")
    if not fields:
        raise AnswerError("Include a ChoicePicker for the decision.")
    # The client owns the submit control and emits one standard A2UI action.
    # Every new document opens with the user's choices unset.
    return nodes, fields


def _database():
    from plugins.plugin_storage import plugin_db

    db = plugin_db("wing", "interactive-answers.db")
    db.execute("""CREATE TABLE IF NOT EXISTS answers (
        id TEXT PRIMARY KEY, session_id TEXT NOT NULL, document TEXT NOT NULL,
        fields TEXT NOT NULL, response TEXT)""")
    return db


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def present(args, *, ctx, session_id=None, session_key=None, **_):
    client = ctx.turn_client() or {}
    if not supports_client(client.get("name"), client.get("version")) or not session_id:
        return _json({"error": "This turn has no Wing renderer. Answer the user in chat."})
    if not _text(args.get("summary"), 360):
        return _json({"error": "Supply a short summary of the decision."})
    try:
        nodes, fields = compile_answer(args.get("components"))
    except (ValueError, TypeError, KeyError) as exc:
        return _json({"error": str(exc)[:1000]})
    identity = _json([session_id, args["summary"], nodes])
    key = "ui_" + hashlib.sha256(identity.encode()).hexdigest()[:40]
    document = {
        "version": "1.0",
        "createSurface": {
            "surfaceId": key,
            "catalogId": CATALOG_ID,
            "components": nodes,
            "dataModel": {"answers": {name: [] for name in fields}},
        },
    }
    with closing(_database()) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO answers(id,session_id,document,fields) VALUES(?,?,?,?)",
            (key, session_id, _json(document), _json(fields)),
        )
    card = {
        "id": key,
        "text": args["summary"],
        "directive": {"name": "wing-interactive-answer", "attrs": {"id": key}},
    }
    receipt = ctx.post_card(card, **({"session_key": session_key} if session_key else {}))
    return _json({"surface_id": key, "delivery": receipt})


def read_answer(session_id, key):
    with closing(_database()) as db:
        row = db.execute(
            "SELECT document,response FROM answers WHERE id=? AND session_id=?", (key, session_id)
        ).fetchone()
    if not row:
        raise LookupError("Interactive answer unavailable in this chat.")
    return {"document": json.loads(row[0]), "response": json.loads(row[1]) if row[1] else None}


def record_action(session_id, key, message):
    action = message.get("action")
    if (
        message.keys() != {"version", "action"}
        or message.get("version") != "1.0"
        or not isinstance(action, dict)
        or not {"name", "surfaceId", "sourceComponentId", "timestamp", "context"} <= action.keys()
        or action.get("surfaceId") != key
        or action.get("name") != "submit"
        or action.get("sourceComponentId") != "root"
        or not isinstance(action.get("context"), dict)
        or action["context"].keys() != {"answers"}
    ):
        raise AnswerError("The submission does not belong to this interactive answer.")
    try:
        timestamp = datetime.fromisoformat(action["timestamp"].replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise AnswerError("Supply the time of the action with a time zone.") from None
    answers = action.get("context", {}).get("answers")
    with closing(_database()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT fields,response FROM answers WHERE id=? AND session_id=?", (key, session_id)
        ).fetchone()
        if not row:
            raise LookupError("Interactive answer unavailable in this chat.")
        fields = json.loads(row[0])
        if not isinstance(answers, dict) or answers.keys() != fields.keys():
            raise AnswerError("Choose an answer for every question.")
        lines = []
        for name, field in fields.items():
            values = answers[name]
            if (
                not isinstance(values, list)
                or not values
                or len(values) > len(field["options"])
                or any(not isinstance(v, str) or v not in field["options"] for v in values)
                or len(set(values)) != len(values)
                or (not field["multiple"] and len(values) != 1)
            ):
                raise AnswerError(f"Check the selection for {field['label']}")
            lines.append(f"{field['label']}: " + ", ".join(field["options"][v] for v in values))
        if row[1]:
            recorded = json.loads(row[1])
            if recorded["event"]["action"]["context"] != action["context"]:
                raise AnswerError("This answer already has a different submission.")
            return recorded
        response = {"event": message, "text": "\n".join(lines), "submission_id": key}
        db.execute("UPDATE answers SET response=? WHERE id=?", (_json(response), key))
        return response


def confirm_delivery(session_id, key, admission_id):
    if not _text(admission_id, 256):
        raise AnswerError("Expected a Hermes admission receipt.")
    with closing(_database()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT response FROM answers WHERE id=? AND session_id=?", (key, session_id)
        ).fetchone()
        if not row or not row[0]:
            raise LookupError("Submitted choices unavailable.")
        response = json.loads(row[0])
        if response.get("admission_id", admission_id) != admission_id:
            raise AnswerError("This answer already has another admission.")
        response["admission_id"] = admission_id
        db.execute("UPDATE answers SET response=? WHERE id=?", (_json(response), key))
    return {"admission_id": admission_id}
