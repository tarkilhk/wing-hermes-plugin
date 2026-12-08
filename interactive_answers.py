"""Generate immutable A2UI answers and bind their replies to the originating chat."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import closing
from functools import lru_cache
from pathlib import Path

CATALOG_ID = "https://tarkilhk.github.io/Wing/catalogs/answers/v1"
SKILL = Path(__file__).parent / "skills/interactive-answer/SKILL.md"
WHEN = (
    "Offer interactive choices in Wing when someone needs to pick among concrete options "
    "or adjust several related preferences. Answer facts, explanations, requests for your "
    "recommendation, and text-only requests directly."
)
SCHEMA = {
    "name": "wing_present_ui",
    "description": WHEN
    + " Load wing:interactive-answer for the layout syntax. Only use for a real decision.",
    "parameters": {
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": "Short readable description of the decision.",
            },
            "surface": {"type": "string", "description": "One Wing A2UI Express composition."},
        },
        "required": ["summary", "surface"],
        "additionalProperties": False,
    },
}


class AnswerError(ValueError):
    pass


@lru_cache(maxsize=1)
def processor():
    from a2ui.core.basic_catalog import BasicCatalog
    from a2ui.core.schema import ProtocolVersion
    from a2ui.processor.catalog_providers import InMemoryCatalogProvider
    from a2ui.processor.processor import A2uiRequestProcessor

    document = BasicCatalog(ProtocolVersion.V1_0).to_json()
    document.update(
        {
            "$id": CATALOG_ID,
            "catalogId": CATALOG_ID,
            "title": "Wing answers",
            "description": "Decisions in a private Wing chat.",
            "instructions": "",
            "functions": {},
        }
    )
    document["components"] = {
        key: document["components"][key] for key in ("Column", "Text", "ChoicePicker")
    }
    return A2uiRequestProcessor(catalogs=[InMemoryCatalogProvider(document).load()])


def _text(value, limit):
    return isinstance(value, str) and 0 < len(value.strip()) <= limit and len(value) <= limit


def compile_answer(source):
    from a2ui.parser.messages import to_message_dicts

    if not _text(source, 16000):
        raise AnswerError("Supply a complete surface under 16000 characters.")
    parts = processor().parse_response(source.strip(), wrapped=source.strip().startswith("<a2ui>"))
    if len(parts) != 1 or not hasattr(parts[0], "a2ui"):
        raise AnswerError("Supply exactly one A2UI Express block.")
    messages = to_message_dicts(parts[0].a2ui)
    if len(messages) != 1 or "createSurface" not in messages[0]:
        raise AnswerError("Create one complete surface.")
    body = messages[0]["createSurface"]
    nodes = body.get("components", [])
    if not 2 <= len(nodes) <= 48:
        raise AnswerError(
            "Supply a group containing at least one picker, using at most 48 components."
        )
    fields = {}
    for node in nodes:
        kind, key = node["component"], node["id"]
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,47}", key) or key.startswith("wingReserved"):
            raise AnswerError(
                "Use short, distinct alphanumeric component IDs starting with a letter."
            )
        if kind == "ChoicePicker":
            if not _text(node.get("label"), 180):
                raise AnswerError(f"{key} needs a short question in label.")
            options = node.get("options")
            if not isinstance(options, list) or not 2 <= len(options) <= 24:
                raise AnswerError(f"{key} needs between 2 and 24 options.")
            labels = {}
            for option in options:
                val, label = option.get("value"), option.get("label")
                if not _text(val, 80) or not _text(label, 200) or val in labels:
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
    version = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", str(client.get("version", "")))
    if (
        client.get("name") != "wing"
        or not version
        or tuple(map(int, version.groups())) < (1, 5, 0)
        or not session_id
    ):
        return _json({"error": "This turn has no Wing renderer. Answer the user in chat."})
    if not _text(args.get("summary"), 360):
        return _json({"error": "Supply a short summary of the decision."})
    try:
        nodes, fields = compile_answer(args.get("surface"))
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
    from a2ui.core.schema import RendererToAgentMessage

    # Check the whole v1.0 wire envelope before looking up application fields.
    from pydantic import TypeAdapter

    TypeAdapter(RendererToAgentMessage).validate_python(message)
    action = message.get("action", {})
    if (
        message.get("version") != "1.0"
        or action.get("surfaceId") != key
        or action.get("name") != "submit"
        or action.get("sourceComponentId") != "root"
    ):
        raise AnswerError("The submission does not belong to this interactive answer.")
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
