"""Generate immutable A2UI surfaces and bind their replies to the originating chat."""

from __future__ import annotations

import hashlib
import json
import math
import re
from contextlib import closing
from datetime import date, datetime, time
from pathlib import Path
from urllib.parse import urlsplit

V1_CATALOG_ID = "https://tarkilhk.github.io/Wing/catalogs/answers/v1"
CATALOG_ID = V1_CATALOG_ID
V2_CATALOG_ID = "https://tarkilhk.github.io/Wing/catalogs/answers/v2"
SKILL = Path(__file__).parent / "skills/interactive-answer/SKILL.md"
WHEN = (
    "Present a native Wing A2UI form, structured inputs, choices, or rich interactive card "
    "when the user wants to enter inputs, pick among concrete options, adjust preferences, "
    "or interact with structured UI in Wing. Load wing:interactive-answer for schema and "
    "examples. Answer facts, explanations, requests for your recommendation, and text-only "
    "requests directly."
)

_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,47}")
_ISO_DATETIME_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)?"
    r"|\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?"
)
_TURN_HINT_RE = re.compile(
    r"\ba2ui\b|\bwing\b|\binteractive\s+(?:form|ui|card|answer)s?\b|::preview\b",
    re.IGNORECASE,
)
_UNAVAILABLE = object()

JUSTIFY_VALUES = (
    "start",
    "center",
    "end",
    "spaceBetween",
    "spaceAround",
    "spaceEvenly",
    "stretch",
)
ALIGN_VALUES = ("start", "center", "end", "stretch")
TEXT_VARIANTS = ("body", "caption")
_LEGACY_TEXT_HEADING_PREFIXES = {
    "h1": "#",
    "h2": "##",
    "h3": "###",
    "h4": "####",
    "h5": "#####",
}
TEXT_FIELD_VARIANTS = ("shortText", "longText", "number", "obscured")
BUTTON_VARIANTS = ("default", "primary", "borderless")
IMAGE_FITS = ("contain", "cover", "fill", "none", "scaleDown")
IMAGE_VARIANTS = ("icon", "avatar", "smallFeature", "mediumFeature", "largeFeature", "header")
CHECK_FUNCTIONS = ("required", "regex", "length", "numeric", "email", "and", "or", "not")
V2_ROOT_CONTAINERS = ("Column", "Row", "List", "Card", "Tabs")
ICON_NAMES = (
    "accountCircle",
    "add",
    "arrowBack",
    "arrowForward",
    "attachFile",
    "calendarToday",
    "call",
    "camera",
    "check",
    "close",
    "delete",
    "download",
    "edit",
    "event",
    "error",
    "fastForward",
    "favorite",
    "favoriteOff",
    "folder",
    "help",
    "home",
    "info",
    "locationOn",
    "lock",
    "lockOpen",
    "mail",
    "menu",
    "moreVert",
    "moreHoriz",
    "notificationsOff",
    "notifications",
    "pause",
    "payment",
    "person",
    "phone",
    "photo",
    "play",
    "print",
    "refresh",
    "rewind",
    "search",
    "send",
    "settings",
    "share",
    "shoppingCart",
    "skipNext",
    "skipPrevious",
    "star",
    "starHalf",
    "starOff",
    "stop",
    "upload",
    "visibility",
    "visibilityOff",
    "volumeDown",
    "volumeMute",
    "volumeOff",
    "volumeUp",
    "warning",
)


def _object(properties, required):
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _string(limit, *, min_length=1):
    return {"type": "string", "minLength": min_length, "maxLength": limit}


def _component(kind, properties, required):
    return _object(
        {"component": {"const": kind}, "id": _string(48), **properties},
        ["component", "id", *required],
    )


_WEIGHT_SCHEMA = {"type": "number", "exclusiveMinimum": 0}
_CHECKS_SCHEMA = {
    "type": "array",
    "minItems": 1,
    "maxItems": 10,
    "items": _object(
        {
            "condition": {
                "anyOf": [
                    _object({"@path": _string(200)}, ["@path"]),
                    {
                        "type": "object",
                        "properties": {
                            "@call": {"type": "string", "enum": list(CHECK_FUNCTIONS)},
                            "args": {"type": "object"},
                        },
                        "required": ["@call"],
                        "additionalProperties": False,
                    },
                ]
            },
            "message": _string(240),
        },
        ["condition"],
    ),
}
_CHILD_LIST_SCHEMA = {
    "anyOf": [
        {"type": "array", "items": _string(48), "minItems": 1, "maxItems": 127},
        _object({"componentId": _string(48), "path": _string(200)}, ["componentId", "path"]),
    ]
}
_ACTION_SCHEMA = {
    "anyOf": [
        _object(
            {
                "event": _object(
                    {
                        "name": _string(80),
                        "userMessage": _string(300),
                        "context": {"type": "object"},
                    },
                    ["name"],
                )
            },
            ["event"],
        ),
        _object(
            {
                "functionCall": _object(
                    {
                        "@call": {"const": "openUrl"},
                        "args": _object({"url": _string(2048)}, ["url"]),
                    },
                    ["@call", "args"],
                )
            },
            ["functionCall"],
        ),
    ]
}

V1_COMPONENTS = {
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

V2_COMPONENTS = {
    "Column": _component(
        "Column",
        {
            "children": _CHILD_LIST_SCHEMA,
            "justify": {"type": "string", "enum": list(JUSTIFY_VALUES)},
            "align": {"type": "string", "enum": list(ALIGN_VALUES)},
            "weight": _WEIGHT_SCHEMA,
        },
        ["children"],
    ),
    "Row": _component(
        "Row",
        {
            "children": _CHILD_LIST_SCHEMA,
            "justify": {"type": "string", "enum": list(JUSTIFY_VALUES)},
            "align": {"type": "string", "enum": list(ALIGN_VALUES)},
            "weight": _WEIGHT_SCHEMA,
        },
        ["children"],
    ),
    "List": _component(
        "List",
        {
            "children": _CHILD_LIST_SCHEMA,
            "direction": {"type": "string", "enum": ["vertical", "horizontal"]},
            "align": {"type": "string", "enum": list(ALIGN_VALUES)},
            "weight": _WEIGHT_SCHEMA,
        },
        ["children"],
    ),
    "Card": _component("Card", {"child": _string(48), "weight": _WEIGHT_SCHEMA}, ["child"]),
    "Tabs": _component(
        "Tabs",
        {
            "tabs": {
                "type": "array",
                "minItems": 1,
                "maxItems": 12,
                "items": _object({"title": _string(80), "child": _string(48)}, ["title", "child"]),
            },
            "weight": _WEIGHT_SCHEMA,
        },
        ["tabs"],
    ),
    "Modal": _component(
        "Modal",
        {"trigger": _string(48), "content": _string(48), "weight": _WEIGHT_SCHEMA},
        ["trigger", "content"],
    ),
    "Text": _component(
        "Text",
        {
            "text": _string(4000),
            "variant": {"type": "string", "enum": list(TEXT_VARIANTS)},
            "weight": _WEIGHT_SCHEMA,
        },
        ["text"],
    ),
    "Divider": _component(
        "Divider",
        {
            "axis": {"type": "string", "enum": ["horizontal", "vertical"]},
            "weight": _WEIGHT_SCHEMA,
        },
        [],
    ),
    "Icon": _component(
        "Icon",
        {
            "name": {
                "anyOf": [
                    {"type": "string", "enum": list(ICON_NAMES)},
                    _object({"svgPath": _string(2048)}, ["svgPath"]),
                ]
            },
            "weight": _WEIGHT_SCHEMA,
        },
        ["name"],
    ),
    "Image": _component(
        "Image",
        {
            "url": _string(2048),
            "description": _string(300),
            "fit": {"type": "string", "enum": list(IMAGE_FITS)},
            "variant": {"type": "string", "enum": list(IMAGE_VARIANTS)},
            "weight": _WEIGHT_SCHEMA,
        },
        ["url"],
    ),
    "AudioPlayer": _component(
        "AudioPlayer",
        {"url": _string(2048), "description": _string(300), "weight": _WEIGHT_SCHEMA},
        ["url"],
    ),
    "Video": _component(
        "Video",
        {"url": _string(2048), "posterUrl": _string(2048), "weight": _WEIGHT_SCHEMA},
        ["url"],
    ),
    "Button": _component(
        "Button",
        {
            "child": _string(48),
            "variant": {"type": "string", "enum": list(BUTTON_VARIANTS)},
            "action": _ACTION_SCHEMA,
            "weight": _WEIGHT_SCHEMA,
            "@checks": _CHECKS_SCHEMA,
        },
        ["child", "action"],
    ),
    "ChoicePicker": _component(
        "ChoicePicker",
        {
            "label": _string(180),
            "variant": {"type": "string", "enum": ["mutuallyExclusive", "multipleSelection"]},
            "displayStyle": {"type": "string", "enum": ["checkbox", "chips"]},
            "filterable": {"type": "boolean"},
            "options": {
                "type": "array",
                "minItems": 2,
                "maxItems": 24,
                "items": _object({"label": _string(200), "value": _string(80)}, ["label", "value"]),
            },
            "value": {"type": "array", "items": _string(80), "maxItems": 24},
            "required": {"type": "boolean"},
            "weight": _WEIGHT_SCHEMA,
            "@checks": _CHECKS_SCHEMA,
        },
        ["label", "options"],
    ),
    "TextField": _component(
        "TextField",
        {
            "label": _string(180),
            "placeholder": _string(200),
            "variant": {"type": "string", "enum": list(TEXT_FIELD_VARIANTS)},
            "value": {"anyOf": [_string(4000, min_length=0), {"type": "number"}]},
            "required": {"type": "boolean"},
            "weight": _WEIGHT_SCHEMA,
            "@checks": _CHECKS_SCHEMA,
        },
        ["label"],
    ),
    "CheckBox": _component(
        "CheckBox",
        {
            "label": _string(180),
            "value": {"type": "boolean"},
            "required": {"type": "boolean"},
            "weight": _WEIGHT_SCHEMA,
            "@checks": _CHECKS_SCHEMA,
        },
        ["label"],
    ),
    "Slider": _component(
        "Slider",
        {
            "label": _string(180),
            "min": {"type": "number"},
            "max": {"type": "number"},
            "steps": {"type": "integer", "minimum": 1},
            "value": {"type": "number"},
            "weight": _WEIGHT_SCHEMA,
            "@checks": _CHECKS_SCHEMA,
        },
        ["max"],
    ),
    "DateTimeInput": _component(
        "DateTimeInput",
        {
            "label": _string(180),
            "enableDate": {"type": "boolean"},
            "enableTime": {"type": "boolean"},
            "min": _string(64),
            "max": _string(64),
            "value": _string(64, min_length=0),
            "required": {"type": "boolean"},
            "weight": _WEIGHT_SCHEMA,
            "@checks": _CHECKS_SCHEMA,
        },
        [],
    ),
}

COMPONENTS = V2_COMPONENTS


def _parse_version(version):
    # Flutter's Android debug and profile builds retain the release catalog.
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-(?:dev|perfqa))?", str(version))
    return tuple(map(int, match.groups())) if match is not None else None


def supports_client(name, version):
    parsed = _parse_version(version)
    return name == "wing" and parsed is not None and parsed >= (1, 5, 0)


def supports_v2_client(name, version):
    parsed = _parse_version(version)
    return name == "wing" and parsed is not None and parsed >= (1, 6, 0)


def _client_pair(info):
    if not isinstance(info, dict):
        return None, None
    return (
        info.get("name") or info.get("client"),
        info.get("version") or info.get("client_version"),
    )


def presentation_guidance(info):
    name, version = _client_pair(info)
    if not supports_client(name, version):
        return ""
    if supports_v2_client(name, version):
        catalog_note = (
            "- Interactive A2UI v1.0 forms and rich UI cards via `wing_present_ui` "
            "(load skill `wing:interactive-answer` for examples and schema). Supported "
            "components on this Wing client: inputs `TextField` (`shortText`, `longText`, "
            "`number`, `obscured`), `ChoicePicker`, `CheckBox`, `Slider`, `DateTimeInput`, "
            "`Button`; layout `Column`, `Row`, `List`, `Card`, `Tabs`, `Modal`, `Divider`; "
            "display/media `Text`, `Icon`, `Image`, `AudioPlayer`, `Video`."
        )
        routing_target = "a form, structured inputs, concrete choices, or a rich A2UI card"
    else:
        catalog_note = (
            "- Interactive A2UI v1.0 choice forms via `wing_present_ui` (load skill "
            "`wing:interactive-answer` for examples and schema). This Wing 1.5.x client "
            "supports ONLY `ChoicePicker`, `Text`, and `Column` (no free-text or number "
            "inputs on 1.5.x)."
        )
        routing_target = "to pick from concrete choices"
    return (
        "Client surface: the user is chatting from the Wing Android app, NOT Hermes Desktop.\n"
        'Wing does NOT render Desktop `::preview{file="..."}` inline HTML widgets and does NOT '
        "support `window.hermes.send(...)` or `data-hermes-send`. Never emit `::preview` for Wing; "
        "deliver standalone files via `MEDIA:/absolute/path`.\n\n"
        "Wing native plugin capabilities:\n"
        f"{catalog_note}\n"
        "- Email draft cards via `wing_email_draft` and `wing_email_draft_read`.\n\n"
        'If a Wing tool is deferred, find it with `tool_search` (e.g. "wing_present_ui" or '
        '"A2UI"), then invoke it with `tool_call`.\n'
        f"Routing: call `wing_present_ui` when the user wants {routing_target}—even if they also "
        "ask to use or summarize the answers afterward. Use `clarify` for a single missing "
        "prerequisite mid-task. Answer facts, explanations, requested recommendations, and "
        "explicit text-only requests directly in chat. If the form cannot be delivered, continue "
        "in chat."
    )


def _session_client():
    try:
        from hermes_cli.plugin_session import session_client
    except Exception:
        return _UNAVAILABLE
    try:
        return session_client()
    except Exception:
        return None


def turn_guidance(*args, ctx, user_message=None, **_):
    try:
        turn_client = ctx.turn_client()
    except (AttributeError, TypeError):
        return None
    name, version = _client_pair(turn_client)
    if not supports_client(name, version):
        return None
    if user_message is None and args:
        first = args[0]
        if isinstance(first, dict):
            user_message = first.get("user_message") or first.get("message") or ""
        elif isinstance(first, str):
            user_message = first
    message_text = user_message if isinstance(user_message, str) else ""

    is_v2 = supports_v2_client(name, version)
    creator = _session_client()
    if creator is _UNAVAILABLE:
        session_missed = False
    else:
        c_name, c_version = _client_pair(creator)
        session_missed = not supports_client(c_name, c_version) or (
            is_v2 and not supports_v2_client(c_name, c_version)
        )

    if not session_missed and not _TURN_HINT_RE.search(message_text):
        return None

    if is_v2:
        catalog_summary = (
            "Supports all 18 A2UI v1.0 BasicCatalog components: TextField "
            "(shortText/longText/number/obscured), ChoicePicker, CheckBox, Slider, "
            "DateTimeInput, Button, Column, Row, List, Card, Tabs, Modal, Divider, "
            "Text, Icon, Image, AudioPlayer, Video."
        )
    else:
        catalog_summary = (
            "This Wing 1.5.x client supports ONLY ChoicePicker, Text, and Column "
            "(no free-text or number inputs)."
        )
    return {
        "context": (
            "Active client: Wing Android app (NOT Hermes Desktop). Never emit Desktop "
            '`::preview{file="..."}` widgets or `window.hermes.send(...)`; send standalone '
            "files via `MEDIA:/absolute/path`. For native interactive UI, forms, inputs, or "
            "choices, call `wing_present_ui` (if deferred, run `tool_search` for "
            '"wing_present_ui" or "A2UI" then `tool_call`; load `wing:interactive-answer` '
            f"for examples). {catalog_summary}"
        )
    }


SCHEMA = {
    "name": "wing_present_ui",
    "description": WHEN
    + " Wing binds form inputs and choices to /answers/<id> and submits their values.",
    "parameters": _object(
        {
            "summary": _string(360),
            "components": {
                "type": "array",
                "minItems": 2,
                "maxItems": 128,
                "description": (
                    "A2UI v1.0 components in a tree rooted at id 'root' "
                    "(Column, Row, List, Card, or Tabs on Wing >= 1.6.0; Column on Wing 1.5.x)."
                ),
                "items": {"anyOf": list(V2_COMPONENTS.values())},
            },
            "data": {
                "type": "object",
                "description": (
                    "Optional extra JSON data merged into the A2UI dataModel alongside answers."
                ),
            },
        },
        ["summary", "components"],
    ),
}


class AnswerError(ValueError):
    pass


def _text(value, limit):
    return isinstance(value, str) and 0 < len(value.strip()) <= limit and len(value) <= limit


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _safe_url(value):
    if not _text(value, 2048) or "${" in value:
        return False
    parsed = urlsplit(value.strip())
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _is_iso_datetime(value):
    if not isinstance(value, str) or not _ISO_DATETIME_RE.fullmatch(value):
        return False
    normalized = value.replace("Z", "+00:00")
    for parser in (date.fromisoformat, time.fromisoformat, datetime.fromisoformat):
        try:
            parser(normalized)
            return True
        except ValueError:
            continue
    return False


def _validate_json_value(value, *, depth=0):
    if depth > 6:
        raise AnswerError("Nested values in actions or checks are too deep.")
    if value is None or isinstance(value, (bool, str)):
        return
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise AnswerError("Numeric values must be finite.")
        return
    if isinstance(value, list):
        if len(value) > 64:
            raise AnswerError("Lists inside actions or checks are too long.")
        for item in value:
            _validate_json_value(item, depth=depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > 32:
            raise AnswerError("Objects inside actions or checks have too many keys.")
        for k, v in value.items():
            if not isinstance(k, str) or len(k) > 80:
                raise AnswerError("Object keys inside actions or checks must be short strings.")
            _validate_json_value(v, depth=depth + 1)
        return
    raise AnswerError("Actions and checks must use plain JSON values.")


def _validate_weight(node, key):
    if "weight" not in node:
        return None
    weight = node["weight"]
    if not _is_number(weight) or weight <= 0:
        raise AnswerError(f"{key} weight must be a positive number.")
    return weight


def _validate_check_condition(cond, key, *, depth=0):
    if depth > 6 or not isinstance(cond, dict):
        raise AnswerError(f"{key} has an invalid @checks condition.")
    if cond.keys() == {"@path"}:
        if not _text(cond["@path"], 200):
            raise AnswerError(f"{key} has an invalid @path in @checks.")
        return {"@path": cond["@path"]}
    if "@call" in cond and set(cond) <= {"@call", "args"}:
        fn = cond["@call"]
        if fn not in CHECK_FUNCTIONS:
            raise AnswerError(f"{key} uses unsupported check function '{fn}'.")
        out = {"@call": fn}
        if "args" in cond:
            args = cond["args"]
            if not isinstance(args, dict):
                raise AnswerError(f"{key} @checks args must be an object.")
            _validate_json_value(args, depth=depth + 1)
            if fn in ("and", "or"):
                vals = args.get("values")
                if not isinstance(vals, list) or len(vals) < 2:
                    raise AnswerError(f"{key} '{fn}' check requires at least 2 values.")
                for item in vals:
                    if isinstance(item, dict):
                        _validate_check_condition(item, key, depth=depth + 1)
            elif fn == "not":
                if isinstance(args.get("value"), dict):
                    _validate_check_condition(args["value"], key, depth=depth + 1)
            out["args"] = args
        return out
    raise AnswerError(f"{key} @checks condition must be a @path or supported @call.")


def _validate_checks(node, key):
    if "@checks" not in node:
        return None
    checks = node["@checks"]
    if not isinstance(checks, list) or not 1 <= len(checks) <= 10:
        raise AnswerError(f"{key} @checks must contain 1 to 10 rules.")
    cleaned = []
    for rule in checks:
        if not isinstance(rule, dict) or not {"condition"} <= set(rule) <= {"condition", "message"}:
            raise AnswerError(f"{key} @checks rules need a condition and optional message.")
        entry = {"condition": _validate_check_condition(rule["condition"], key)}
        if "message" in rule:
            if not _text(rule["message"], 240):
                raise AnswerError(f"{key} @checks message must be a short non-empty string.")
            entry["message"] = rule["message"]
        cleaned.append(entry)
    return cleaned


def _has_required_check(checks):
    if not checks:
        return False
    return any(
        isinstance(rule.get("condition"), dict) and rule["condition"].get("@call") == "required"
        for rule in checks
    )


def _validate_children(children, key, *, max_children, allow_template):
    if isinstance(children, list):
        if not 1 <= len(children) <= max_children or any(not _text(c, 48) for c in children):
            raise AnswerError(f"{key} must contain between 1 and {max_children} children.")
        return list(children)
    if allow_template and isinstance(children, dict):
        if set(children) != {"componentId", "path"}:
            raise AnswerError(f"{key} template children need componentId and path.")
        if not _text(children["componentId"], 48) or not _text(children["path"], 200):
            raise AnswerError(f"{key} template children need valid componentId and path.")
        return {"componentId": children["componentId"], "path": children["path"]}
    raise AnswerError(f"{key} needs a valid children list.")


def _validate_button_action(action, key):
    if not isinstance(action, dict):
        raise AnswerError(f"{key} action must be an object.")
    if set(action) == {"event"}:
        event = action["event"]
        if (
            not isinstance(event, dict)
            or "name" not in event
            or not set(event) <= {"name", "userMessage", "context"}
        ):
            raise AnswerError(f"{key} event action needs a name and optional userMessage/context.")
        if not _text(event["name"], 80) or "${" in event["name"]:
            raise AnswerError(f"{key} event action needs a valid name.")
        cleaned = {"name": event["name"].strip()}
        if "userMessage" in event:
            if not _text(event["userMessage"], 300) or "${" in event["userMessage"]:
                raise AnswerError(f"{key} event userMessage must be a short literal string.")
            cleaned["userMessage"] = event["userMessage"]
        if "context" in event:
            if not isinstance(event["context"], dict):
                raise AnswerError(f"{key} event context must be an object.")
            _validate_json_value(event["context"])
            cleaned["context"] = event["context"]
        return {"event": cleaned}
    if set(action) == {"functionCall"}:
        call = action["functionCall"]
        if (
            not isinstance(call, dict)
            or set(call) != {"@call", "args"}
            or call["@call"] != "openUrl"
            or not isinstance(call["args"], dict)
            or set(call["args"]) != {"url"}
            or not _safe_url(call["args"]["url"])
        ):
            raise AnswerError(f"{key} functionCall only supports openUrl with an http/https URL.")
        return {"functionCall": {"@call": "openUrl", "args": {"url": call["args"]["url"].strip()}}}
    raise AnswerError(f"{key} action must specify either event or functionCall.")


def _child_ids(node):
    kind = node["component"]
    if kind in ("Column", "Row", "List"):
        children = node["children"]
        if isinstance(children, list):
            return list(children)
        if isinstance(children, dict):
            return [children["componentId"]]
    elif kind in ("Card", "Button"):
        return [node["child"]]
    elif kind == "Tabs":
        return [tab["child"] for tab in node["tabs"]]
    elif kind == "Modal":
        return [node["trigger"], node["content"]]
    return []


def _apply_optional(out, **kwargs):
    for k, v in kwargs.items():
        if v is not None:
            out[k] = v
    return out


def compile_answer(components, *, catalog_version=2):
    if catalog_version not in (1, 2):
        raise AnswerError("Unsupported catalog version.")
    max_components = 48 if catalog_version == 1 else 128
    max_chars = 24000 if catalog_version == 1 else 48000
    allowed_schemas = V1_COMPONENTS if catalog_version == 1 else V2_COMPONENTS

    if not isinstance(components, list) or not 2 <= len(components) <= max_components:
        raise AnswerError(f"Supply 2 to {max_components} components.")
    if len(_json(components)) > max_chars:
        raise AnswerError(f"Shorten the form to {max_chars} characters.")

    raw_nodes = []
    for component in components:
        if not isinstance(component, dict):
            raise AnswerError("Each component must be an object.")
        kind = component.get("component")
        if not isinstance(kind, str):
            raise AnswerError("Each component needs a component type.")
        schema = allowed_schemas.get(kind)
        if (
            not schema
            or not set(component) <= schema["properties"].keys()
            or not set(schema["required"]) <= set(component)
        ):
            if catalog_version == 1:
                raise AnswerError(
                    "Use the documented properties for Column, Text and ChoicePicker."
                )
            raise AnswerError(
                f"Component '{kind}' is unsupported or uses invalid properties for A2UI v1.0."
            )
        raw_nodes.append(dict(component))

    nodes = []
    fields = {}
    for raw in raw_nodes:
        kind, key = raw["component"], raw["id"]
        if not isinstance(key, str) or not _ID_RE.fullmatch(key):
            raise AnswerError(
                "Use short, distinct alphanumeric component IDs starting with a letter."
            )
        weight = _validate_weight(raw, key) if catalog_version >= 2 else None
        checks = _validate_checks(raw, key) if catalog_version >= 2 else None

        if kind == "ChoicePicker":
            if not _text(raw.get("label"), 180) or "${" in raw["label"]:
                raise AnswerError(f"{key} needs a short question in label.")
            options = raw.get("options")
            if not isinstance(options, list) or not 2 <= len(options) <= 24:
                raise AnswerError(f"{key} needs between 2 and 24 options.")
            if raw.get("variant", "mutuallyExclusive") not in (
                "multipleSelection",
                "mutuallyExclusive",
            ):
                raise AnswerError(f"{key} has an unknown selection variant.")
            labels = {}
            clean_options = []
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
                clean_options.append({"label": label, "value": val})
            multiple = raw.get("variant") == "multipleSelection"
            required = raw.get("required", True)
            if not isinstance(required, bool):
                raise AnswerError(f"{key} required must be a boolean.")
            initial = []
            if "value" in raw:
                prefill = raw["value"]
                if (
                    not isinstance(prefill, list)
                    or any(not isinstance(v, str) or v not in labels for v in prefill)
                    or len(set(prefill)) != len(prefill)
                    or (not multiple and len(prefill) > 1)
                ):
                    raise AnswerError(f"{key} prefilled value must match its options.")
                initial = list(prefill)
            display_style = raw.get("displayStyle")
            if display_style is not None and display_style not in ("checkbox", "chips"):
                raise AnswerError(f"{key} displayStyle must be checkbox or chips.")
            filterable = raw.get("filterable")
            if filterable is not None and not isinstance(filterable, bool):
                raise AnswerError(f"{key} filterable must be a boolean.")
            field_meta = {
                "label": raw["label"],
                "multiple": multiple,
                "options": labels,
            }
            if catalog_version >= 2:
                field_meta.update(type="ChoicePicker", required=required, initial=initial)
            fields[key] = field_meta
            node = {
                "id": key,
                "component": kind,
                "label": raw["label"],
                "options": clean_options,
                "value": {"@path": f"/answers/{key}"},
                "variant": "multipleSelection" if multiple else "mutuallyExclusive",
            }
            if catalog_version >= 2:
                _apply_optional(
                    node,
                    displayStyle=display_style,
                    filterable=filterable,
                    weight=weight,
                )
                if checks is not None:
                    node["@checks"] = checks
            nodes.append(node)

        elif kind == "TextField":
            if not _text(raw.get("label"), 180) or "${" in raw["label"]:
                raise AnswerError(f"{key} needs a short label.")
            variant = raw.get("variant", "shortText")
            if variant not in TEXT_FIELD_VARIANTS:
                raise AnswerError(f"{key} has an unknown TextField variant.")
            placeholder = raw.get("placeholder")
            if placeholder is not None and (not _text(placeholder, 200) or "${" in placeholder):
                raise AnswerError(f"{key} placeholder must be a short literal string.")
            required = raw.get("required")
            if required is None:
                required = _has_required_check(checks)
            elif not isinstance(required, bool):
                raise AnswerError(f"{key} required must be a boolean.")
            initial = ""
            if "value" in raw:
                prefill = raw["value"]
                if variant == "number" and _is_number(prefill):
                    initial = str(prefill)
                elif isinstance(prefill, str) and len(prefill) <= 4000 and "${" not in prefill:
                    if variant == "number" and prefill.strip():
                        try:
                            parsed_num = float(prefill.strip())
                            if not math.isfinite(parsed_num):
                                raise ValueError
                        except ValueError:
                            raise AnswerError(
                                f"{key} prefilled value must be a valid number."
                            ) from None
                    initial = prefill
                else:
                    raise AnswerError(f"{key} has an invalid prefilled value.")
            fields[key] = {
                "type": "TextField",
                "label": raw["label"],
                "variant": variant,
                "required": required,
                "initial": initial,
            }
            node = {
                "id": key,
                "component": kind,
                "label": raw["label"],
                "value": {"@path": f"/answers/{key}"},
            }
            _apply_optional(
                node,
                placeholder=placeholder,
                variant=variant if "variant" in raw else None,
                weight=weight,
            )
            if checks is not None:
                node["@checks"] = checks
            nodes.append(node)

        elif kind == "CheckBox":
            if not _text(raw.get("label"), 180) or "${" in raw["label"]:
                raise AnswerError(f"{key} needs a short label.")
            required = raw.get("required")
            if required is None:
                required = _has_required_check(checks)
            elif not isinstance(required, bool):
                raise AnswerError(f"{key} required must be a boolean.")
            initial = raw.get("value", False)
            if not isinstance(initial, bool):
                raise AnswerError(f"{key} prefilled value must be a boolean.")
            fields[key] = {
                "type": "CheckBox",
                "label": raw["label"],
                "required": required,
                "initial": initial,
            }
            node = {
                "id": key,
                "component": kind,
                "label": raw["label"],
                "value": {"@path": f"/answers/{key}"},
            }
            _apply_optional(node, weight=weight)
            if checks is not None:
                node["@checks"] = checks
            nodes.append(node)

        elif kind == "Slider":
            label = raw.get("label")
            if label is not None and (not _text(label, 180) or "${" in label):
                raise AnswerError(f"{key} label must be a short literal string.")
            min_val = raw.get("min", 0)
            max_val = raw.get("max")
            if not _is_number(min_val) or not _is_number(max_val) or max_val <= min_val:
                raise AnswerError(f"{key} needs finite min and max with max > min.")
            steps = raw.get("steps")
            if steps is not None and (
                not isinstance(steps, int) or isinstance(steps, bool) or steps < 1
            ):
                raise AnswerError(f"{key} steps must be a positive integer.")
            initial = raw.get("value", min_val)
            if not _is_number(initial) or not (min_val <= initial <= max_val):
                raise AnswerError(f"{key} prefilled value must be between min and max.")
            fields[key] = {
                "type": "Slider",
                "label": label or key,
                "min": min_val,
                "max": max_val,
                "required": False,
                "initial": initial,
            }
            node = {
                "id": key,
                "component": kind,
                "min": min_val,
                "max": max_val,
                "value": {"@path": f"/answers/{key}"},
            }
            _apply_optional(node, label=label, steps=steps, weight=weight)
            if checks is not None:
                node["@checks"] = checks
            nodes.append(node)

        elif kind == "DateTimeInput":
            label = raw.get("label")
            if label is not None and (not _text(label, 180) or "${" in label):
                raise AnswerError(f"{key} label must be a short literal string.")
            enable_date = raw.get("enableDate")
            enable_time = raw.get("enableTime")
            if enable_date is not None and not isinstance(enable_date, bool):
                raise AnswerError(f"{key} enableDate must be a boolean.")
            if enable_time is not None and not isinstance(enable_time, bool):
                raise AnswerError(f"{key} enableTime must be a boolean.")
            if enable_date is None and enable_time is None:
                enable_date = True
            elif enable_date is False and not enable_time:
                raise AnswerError(f"{key} must enable date, time, or both.")
            min_dt = raw.get("min")
            max_dt = raw.get("max")
            if min_dt is not None and not _is_iso_datetime(min_dt):
                raise AnswerError(f"{key} min must be an ISO 8601 date/time.")
            if max_dt is not None and not _is_iso_datetime(max_dt):
                raise AnswerError(f"{key} max must be an ISO 8601 date/time.")
            required = raw.get("required")
            if required is None:
                required = _has_required_check(checks)
            elif not isinstance(required, bool):
                raise AnswerError(f"{key} required must be a boolean.")
            initial = raw.get("value", "")
            if not isinstance(initial, str) or (initial and not _is_iso_datetime(initial)):
                raise AnswerError(f"{key} prefilled value must be empty or ISO 8601 date/time.")
            fields[key] = {
                "type": "DateTimeInput",
                "label": label or key,
                "required": required,
                "initial": initial,
            }
            node = {
                "id": key,
                "component": kind,
                "value": {"@path": f"/answers/{key}"},
            }
            _apply_optional(
                node,
                label=label,
                enableDate=enable_date,
                enableTime=enable_time,
                min=min_dt,
                max=max_dt,
                weight=weight,
            )
            if checks is not None:
                node["@checks"] = checks
            nodes.append(node)

        elif kind == "Button":
            child = raw.get("child")
            if not _text(child, 48):
                raise AnswerError(f"{key} needs a child component ID.")
            variant = raw.get("variant")
            if variant is not None and variant not in BUTTON_VARIANTS:
                raise AnswerError(f"{key} has an unknown Button variant.")
            action = _validate_button_action(raw.get("action"), key)
            node = {"id": key, "component": kind, "child": child, "action": action}
            _apply_optional(node, variant=variant, weight=weight)
            if checks is not None:
                node["@checks"] = checks
            nodes.append(node)

        elif kind == "Text":
            limit = 1200 if catalog_version == 1 else 4000
            if not _text(raw.get("text"), limit):
                raise AnswerError(f"{key} needs non-empty text.")
            value = raw["text"]
            if "${" in value:
                raise AnswerError("Use literal text without expressions.")
            variant = raw.get("variant")
            if variant in _LEGACY_TEXT_HEADING_PREFIXES:
                # A2UI v1.0 BasicCatalog only allows variant 'body' or 'caption' and
                # renders headings from single-line Markdown '#' prefixes in text.
                hashes = _LEGACY_TEXT_HEADING_PREFIXES[variant]
                if "\n" not in value and not value.lstrip().startswith("#"):
                    prefixed = f"{hashes} {value}"
                    if len(prefixed) <= limit:
                        value = prefixed
                variant = None
            elif variant is not None and variant not in TEXT_VARIANTS:
                raise AnswerError(f"{key} has an unknown Text variant.")
            node = {"id": key, "component": kind, "text": value}
            if catalog_version >= 2:
                _apply_optional(node, variant=variant, weight=weight)
            nodes.append(node)

        elif kind in ("Column", "Row"):
            max_ch = 47 if catalog_version == 1 else 127
            children = _validate_children(
                raw.get("children"),
                key,
                max_children=max_ch,
                allow_template=catalog_version >= 2,
            )
            justify = raw.get("justify")
            align = raw.get("align")
            if justify is not None and justify not in JUSTIFY_VALUES:
                raise AnswerError(f"{key} has an unknown justify value.")
            if align is not None and align not in ALIGN_VALUES:
                raise AnswerError(f"{key} has an unknown align value.")
            node = {"id": key, "component": kind, "children": children}
            if catalog_version >= 2:
                _apply_optional(node, justify=justify, align=align, weight=weight)
            nodes.append(node)

        elif kind == "List":
            children = _validate_children(
                raw.get("children"), key, max_children=127, allow_template=True
            )
            direction = raw.get("direction")
            align = raw.get("align")
            if direction is not None and direction not in ("vertical", "horizontal"):
                raise AnswerError(f"{key} direction must be vertical or horizontal.")
            if align is not None and align not in ALIGN_VALUES:
                raise AnswerError(f"{key} has an unknown align value.")
            node = {"id": key, "component": kind, "children": children}
            _apply_optional(node, direction=direction, align=align, weight=weight)
            nodes.append(node)

        elif kind == "Card":
            child = raw.get("child")
            if not _text(child, 48):
                raise AnswerError(f"{key} needs a child component ID.")
            node = {"id": key, "component": kind, "child": child}
            _apply_optional(node, weight=weight)
            nodes.append(node)

        elif kind == "Tabs":
            tabs = raw.get("tabs")
            if not isinstance(tabs, list) or not 1 <= len(tabs) <= 12:
                raise AnswerError(f"{key} needs 1 to 12 tabs.")
            clean_tabs = []
            for tab in tabs:
                if not isinstance(tab, dict) or set(tab) != {"title", "child"}:
                    raise AnswerError(f"{key} tabs need title and child.")
                if (
                    not _text(tab["title"], 80)
                    or "${" in tab["title"]
                    or not _text(tab["child"], 48)
                ):
                    raise AnswerError(f"{key} tabs need valid title and child ID.")
                clean_tabs.append({"title": tab["title"], "child": tab["child"]})
            node = {"id": key, "component": kind, "tabs": clean_tabs}
            _apply_optional(node, weight=weight)
            nodes.append(node)

        elif kind == "Modal":
            trigger, content = raw.get("trigger"), raw.get("content")
            if not _text(trigger, 48) or not _text(content, 48):
                raise AnswerError(f"{key} needs trigger and content component IDs.")
            node = {"id": key, "component": kind, "trigger": trigger, "content": content}
            _apply_optional(node, weight=weight)
            nodes.append(node)

        elif kind == "Divider":
            axis = raw.get("axis")
            if axis is not None and axis not in ("horizontal", "vertical"):
                raise AnswerError(f"{key} axis must be horizontal or vertical.")
            node = {"id": key, "component": kind}
            _apply_optional(node, axis=axis, weight=weight)
            nodes.append(node)

        elif kind == "Icon":
            icon_name = raw.get("name")
            if isinstance(icon_name, str):
                if icon_name not in ICON_NAMES:
                    raise AnswerError(f"{key} uses an unknown Icon name.")
                clean_name = icon_name
            elif isinstance(icon_name, dict) and set(icon_name) == {"svgPath"}:
                if not _text(icon_name["svgPath"], 2048) or "${" in icon_name["svgPath"]:
                    raise AnswerError(f"{key} svgPath must be a non-empty SVG path string.")
                clean_name = {"svgPath": icon_name["svgPath"]}
            else:
                raise AnswerError(f"{key} needs a standard Icon name or svgPath.")
            node = {"id": key, "component": kind, "name": clean_name}
            _apply_optional(node, weight=weight)
            nodes.append(node)

        elif kind == "Image":
            if not _safe_url(raw.get("url")):
                raise AnswerError(f"{key} url must be an http:// or https:// URL.")
            description = raw.get("description")
            if description is not None and (not _text(description, 300) or "${" in description):
                raise AnswerError(f"{key} description must be a short literal string.")
            fit = raw.get("fit")
            if fit is not None and fit not in IMAGE_FITS:
                raise AnswerError(f"{key} has an unknown Image fit.")
            variant = raw.get("variant")
            if variant is not None and variant not in IMAGE_VARIANTS:
                raise AnswerError(f"{key} has an unknown Image variant.")
            node = {"id": key, "component": kind, "url": raw["url"].strip()}
            _apply_optional(node, description=description, fit=fit, variant=variant, weight=weight)
            nodes.append(node)

        elif kind == "AudioPlayer":
            if not _safe_url(raw.get("url")):
                raise AnswerError(f"{key} url must be an http:// or https:// URL.")
            description = raw.get("description")
            if description is not None and (not _text(description, 300) or "${" in description):
                raise AnswerError(f"{key} description must be a short literal string.")
            node = {"id": key, "component": kind, "url": raw["url"].strip()}
            _apply_optional(node, description=description, weight=weight)
            nodes.append(node)

        elif kind == "Video":
            if not _safe_url(raw.get("url")):
                raise AnswerError(f"{key} url must be an http:// or https:// URL.")
            poster = raw.get("posterUrl")
            if poster is not None and not _safe_url(poster):
                raise AnswerError(f"{key} posterUrl must be an http:// or https:// URL.")
            node = {"id": key, "component": kind, "url": raw["url"].strip()}
            _apply_optional(node, posterUrl=poster.strip() if poster else None, weight=weight)
            nodes.append(node)

        else:
            raise AnswerError(f"{key} uses an unsupported component type.")

    by_id = {node["id"]: node for node in nodes}
    root_kind = by_id.get("root", {}).get("component")
    valid_roots = ("Column",) if catalog_version == 1 else V2_ROOT_CONTAINERS
    if len(by_id) != len(nodes) or root_kind not in valid_roots:
        if catalog_version == 1:
            raise AnswerError("Use distinct component IDs and a root Column.")
        raise AnswerError(
            "Use distinct component IDs and a root container (Column, Row, List, Card, or Tabs)."
        )

    visited = set()
    pending = ["root"]
    while pending:
        key = pending.pop()
        if not isinstance(key, str) or key not in by_id or key in visited:
            raise AnswerError("Each component must appear exactly once under root.")
        visited.add(key)
        pending.extend(_child_ids(by_id[key]))
    if len(visited) != len(nodes):
        raise AnswerError("Each component must be reachable from root.")
    if catalog_version == 1 and not fields:
        raise AnswerError("Include a ChoicePicker for the decision.")
    return nodes, fields


def _initial_answers(fields):
    return {name: field.get("initial", []) for name, field in fields.items()}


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
    name, version = _client_pair(client)
    if not supports_client(name, version) or not session_id:
        return _json({"error": "This turn has no Wing renderer. Answer the user in chat."})
    if not _text(args.get("summary"), 360):
        return _json({"error": "Supply a short summary of the decision."})
    is_v2 = supports_v2_client(name, version)
    catalog_version = 2 if is_v2 else 1
    raw_data = args.get("data")
    if raw_data is not None:
        if not is_v2:
            return _json({"error": "Extra dataModel data requires Wing 1.6.0 or newer."})
        if not isinstance(raw_data, dict) or "answers" in raw_data:
            return _json({"error": "Supply data as a JSON object without an answers key."})
        try:
            _validate_json_value(raw_data)
        except AnswerError as exc:
            return _json({"error": str(exc)[:1000]})
        if len(_json(raw_data)) > 24000:
            return _json({"error": "Shorten data to 24000 characters."})
    try:
        nodes, fields = compile_answer(args.get("components"), catalog_version=catalog_version)
    except (ValueError, TypeError, KeyError) as exc:
        return _json({"error": str(exc)[:1000]})
    data_model = {**(raw_data or {}), "answers": _initial_answers(fields)}
    identity_parts = [session_id, args["summary"], nodes]
    if is_v2:
        identity_parts.extend([V2_CATALOG_ID, data_model])
    key = "ui_" + hashlib.sha256(_json(identity_parts).encode()).hexdigest()[:40]
    document = {
        "version": "1.0",
        "createSurface": {
            "surfaceId": key,
            "catalogId": V2_CATALOG_ID if is_v2 else V1_CATALOG_ID,
            "components": nodes,
            "dataModel": data_model,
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


def _same_compression_lineage(requested_session_id, stored_session_id):
    if requested_session_id == stored_session_id:
        return True
    try:
        from hermes_state import SessionDB
    except Exception:
        return False
    session_db = None
    try:
        session_db = SessionDB(read_only=True)
        if stored_session_id in session_db.get_compression_lineage(requested_session_id):
            return True
        return requested_session_id in session_db.get_compression_lineage(stored_session_id)
    except Exception:
        return False
    finally:
        if session_db is not None:
            try:
                session_db.close()
            except Exception:
                pass


def _find_answer_row(db, columns, key, session_id):
    row = db.execute(
        f"SELECT session_id,{columns} FROM answers WHERE id=?",
        (key,),
    ).fetchone()
    if not row:
        return None
    if row[0] != session_id and not _same_compression_lineage(session_id, row[0]):
        return None
    return row[1:]


def read_answer(session_id, key):
    with closing(_database()) as db:
        row = _find_answer_row(db, "document,response", key, session_id)
    if not row:
        raise LookupError("Interactive answer unavailable in this chat.")
    return {"document": json.loads(row[0]), "response": json.loads(row[1]) if row[1] else None}


def _ordered_fields(document, fields):
    ordered = []
    seen = set()
    for node in document.get("createSurface", {}).get("components") or []:
        cid = node.get("id") if isinstance(node, dict) else None
        if cid in fields and cid not in seen:
            ordered.append((cid, fields[cid]))
            seen.add(cid)
    for cid, field in fields.items():
        if cid not in seen:
            ordered.append((cid, field))
    return ordered


def _declared_buttons(document):
    components = document.get("createSurface", {}).get("components") or []
    by_id = {c["id"]: c for c in components if isinstance(c, dict) and "id" in c}
    buttons = {}
    for node in components:
        if node.get("component") != "Button":
            continue
        event = (node.get("action") or {}).get("event")
        if not isinstance(event, dict) or not isinstance(event.get("name"), str):
            continue
        child = by_id.get(node.get("child"), {})
        label = child.get("text") if child.get("component") == "Text" else None
        buttons[node["id"]] = {
            "name": event["name"],
            "label": label,
            "userMessage": event.get("userMessage"),
        }
    return buttons


def _validate_and_format_field(field, value, *, enforce_required=True):
    kind = field.get("type", "ChoicePicker")
    label = field["label"]
    required = field.get("required", kind == "ChoicePicker") and enforce_required

    if kind == "ChoicePicker":
        if (
            not isinstance(value, list)
            or len(value) > len(field["options"])
            or any(not isinstance(v, str) or v not in field["options"] for v in value)
            or len(set(value)) != len(value)
        ):
            raise AnswerError(f"Check the selection for {label}")
        if not value:
            if required:
                raise AnswerError(f"Check the selection for {label}")
            return None
        if not field["multiple"] and len(value) != 1:
            raise AnswerError(f"Check the selection for {label}")
        return f"{label}: " + ", ".join(field["options"][v] for v in value)

    if kind == "TextField":
        variant = field.get("variant", "shortText")
        if variant == "number" and _is_number(value):
            text_val = str(value)
        elif isinstance(value, str):
            if len(value) > 8000:
                raise AnswerError(f"Shorten the response for {label}")
            text_val = value.strip()
        else:
            raise AnswerError(f"Enter text for {label}")
        if not text_val:
            if required:
                raise AnswerError(f"Enter a value for {label}")
            return None
        if variant == "number":
            try:
                parsed = float(text_val)
                if not math.isfinite(parsed):
                    raise ValueError
            except ValueError:
                raise AnswerError(f"Enter a valid number for {label}") from None
        return f"{label}: {text_val}"

    if kind == "CheckBox":
        if not isinstance(value, bool):
            raise AnswerError(f"Check the value for {label}")
        if required and not value:
            raise AnswerError(f"{label} must be checked.")
        return f"{label}: {'Yes' if value else 'No'}"

    if kind == "Slider":
        if not _is_number(value):
            raise AnswerError(f"Enter a valid number for {label}")
        if not (field["min"] <= value <= field["max"]):
            raise AnswerError(f"{label} must be between {field['min']} and {field['max']}.")
        formatted = (
            str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
        )
        return f"{label}: {formatted}"

    if kind == "DateTimeInput":
        if not isinstance(value, str) or len(value) > 64:
            raise AnswerError(f"Enter a valid date/time for {label}")
        text_val = value.strip()
        if not text_val:
            if required:
                raise AnswerError(f"Choose a date/time for {label}")
            return None
        if not _is_iso_datetime(text_val):
            raise AnswerError(f"Enter an ISO 8601 date or time for {label}")
        return f"{label}: {text_val}"

    raise AnswerError(f"Unsupported field type for {label}.")


def record_action(session_id, key, message):
    if not isinstance(message, dict):
        raise AnswerError("The submission does not belong to this interactive answer.")
    action = message.get("action")
    if (
        message.keys() != {"version", "action"}
        or message.get("version") != "1.0"
        or not isinstance(action, dict)
        or not {"name", "surfaceId", "sourceComponentId", "timestamp", "context"} <= action.keys()
        or not action.keys()
        <= {
            "name",
            "surfaceId",
            "sourceComponentId",
            "timestamp",
            "context",
            "userMessage",
            "catalogId",
            "metadata",
        }
        or action.get("surfaceId") != key
        or not _text(action.get("name"), 80)
        or not _text(action.get("sourceComponentId"), 48)
        or not isinstance(action.get("context"), dict)
    ):
        raise AnswerError("The submission does not belong to this interactive answer.")
    if "catalogId" in action and action["catalogId"] is not None:
        if action["catalogId"] not in (V1_CATALOG_ID, V2_CATALOG_ID):
            raise AnswerError("Invalid catalogId on action.")
    if "userMessage" in action and action["userMessage"] is not None:
        if not isinstance(action["userMessage"], str) or len(action["userMessage"]) > 500:
            raise AnswerError("Invalid userMessage on action.")
    try:
        timestamp = datetime.fromisoformat(action["timestamp"].replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise AnswerError("Supply the time of the action with a time zone.") from None

    action_name = action["name"]
    source_id = action["sourceComponentId"]
    context = action["context"]

    with closing(_database()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = _find_answer_row(db, "document,fields,response", key, session_id)
        if not row:
            raise LookupError("Interactive answer unavailable in this chat.")
        document = json.loads(row[0])
        fields = json.loads(row[1])
        is_v2 = document.get("createSurface", {}).get("catalogId") == V2_CATALOG_ID
        buttons = _declared_buttons(document) if is_v2 else {}

        ordered_fields = _ordered_fields(document, fields)
        if not is_v2:
            if action_name != "submit" or source_id != "root" or context.keys() != {"answers"}:
                raise AnswerError("The submission does not belong to this interactive answer.")
            answers = context.get("answers")
            if not isinstance(answers, dict) or answers.keys() != fields.keys():
                raise AnswerError("Choose an answer for every question.")
            lines = [
                _validate_and_format_field(field, answers[name], enforce_required=True)
                for name, field in ordered_fields
            ]
        else:
            button = buttons.get(source_id)
            is_submit = action_name == "submit" and (
                source_id == "root" or (button is not None and button["name"] == "submit")
            )
            is_custom_button = (
                not is_submit and button is not None and button["name"] == action_name
            )
            if not is_submit and not is_custom_button:
                raise AnswerError("The submission does not belong to this interactive answer.")

            lines = []
            if is_custom_button:
                custom_msg = action.get("userMessage") or button.get("userMessage")
                btn_label = button.get("label")
                if custom_msg:
                    lines.append(f"Action: {custom_msg}")
                elif btn_label and btn_label.lower() != action_name.lower():
                    lines.append(f"Action: {btn_label} ({action_name})")
                else:
                    lines.append(f"Action: {btn_label or action_name}")

            answers = context.get("answers")
            if is_submit:
                if fields:
                    if not isinstance(answers, dict) or not set(answers) <= set(fields):
                        raise AnswerError("Check the submitted form answers.")
                    for name, field in ordered_fields:
                        if name not in answers:
                            if field.get(
                                "required", field.get("type", "ChoicePicker") == "ChoicePicker"
                            ):
                                raise AnswerError(f"Provide a value for {field['label']}")
                            continue
                        line = _validate_and_format_field(
                            field, answers[name], enforce_required=True
                        )
                        if line is not None:
                            lines.append(line)
                elif answers is not None and not isinstance(answers, dict):
                    raise AnswerError("Check the submitted form answers.")
                if not lines:
                    lines.append("Submitted")
            else:
                if answers is not None:
                    if not isinstance(answers, dict) or not set(answers) <= set(fields):
                        raise AnswerError("Check the submitted form answers.")
                    for name, field in ordered_fields:
                        if name not in answers:
                            continue
                        line = _validate_and_format_field(
                            field, answers[name], enforce_required=False
                        )
                        if line is not None:
                            lines.append(line)
                for ctx_key, ctx_val in context.items():
                    if ctx_key == "answers":
                        continue
                    if isinstance(ctx_val, (str, int, float, bool)):
                        lines.append(f"{ctx_key}: {ctx_val}")

        if row[2]:
            recorded = json.loads(row[2])
            prev_action = recorded["event"]["action"]
            if (
                prev_action["name"] != action_name
                or prev_action["sourceComponentId"] != source_id
                or prev_action["context"] != context
            ):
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
        row = _find_answer_row(db, "response", key, session_id)
        if not row or not row[0]:
            raise LookupError("Submitted choices unavailable.")
        response = json.loads(row[0])
        if response.get("admission_id", admission_id) != admission_id:
            raise AnswerError("This answer already has another admission.")
        response["admission_id"] = admission_id
        db.execute("UPDATE answers SET response=? WHERE id=?", (_json(response), key))
    return {"admission_id": admission_id}
