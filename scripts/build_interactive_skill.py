"""Generate the model-facing skill from the same catalog used for validation."""

import sys
from pathlib import Path

from a2ui.core.basic_catalog import BasicCatalog
from a2ui.core.schema import ProtocolVersion
from a2ui.inference_formats.direct_json import DirectJsonFormatFactory
from a2ui.processor.catalog_providers import InMemoryCatalogProvider
from a2ui.processor.processor import A2uiRequestProcessor
from a2ui.skill import SkillGenerator

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from interactive_answers import (  # noqa: E402
    CHECK_FUNCTIONS,
    SKILL,
    V2_CATALOG_ID,
    V2_COMPONENTS,
    WHEN,
)

GUIDE = """# Interactive UI and forms in Wing (A2UI v1.0)

Use `wing_present_ui` when the user is chatting from the **Wing Android app** and
wants a native interactive form, structured inputs, concrete choices, or a rich
A2UI card. Never emit Desktop `::preview{file="..."}` HTML widgets or
`window.hermes.send(...)` for Wing; use `wing_present_ui` for interactive UI and
`MEDIA:/absolute/path` for standalone files.

For factual questions, explanations, requests for your own recommendation, or an
explicit request for text only, answer directly in chat. For a single missing
prerequisite mid-task, use `clarify`.

## How `wing_present_ui` works

Call `wing_present_ui` once with a short `summary`, a `components` array rooted
at `"id": "root"`, and optional `data` merged into `dataModel`.

- **Wing 1.6.0+ (v2 catalog):** supports all 18 A2UI v1.0 BasicCatalog
  components:
  - **Inputs:** `TextField` (`shortText`, `longText`, `number`, `obscured`),
    `ChoicePicker` (`mutuallyExclusive` / `multipleSelection`, `checkbox` / `chips`,
    `filterable`), `CheckBox`, `Slider`, `DateTimeInput`
  - **Action:** `Button` (`event` or `openUrl` with `http://`/`https://`)
  - **Layout:** `Column`, `Row`, `List`, `Card`, `Tabs`, `Modal`, `Divider`
  - **Display & media:** `Text` (`body`, `caption`; use single-line Markdown `#`–`#####`
    prefixes in `text` for headings), `Icon`, `Image`, `AudioPlayer`, `Video` (all media
    URLs must be `http://` or `https://`)
- **Wing 1.5.x (v1 catalog):** supports ONLY `Column` (as `root`), `Text`, and
  `ChoicePicker` (no free-text or number fields).
- **Bindings & submission:** Wing automatically binds every input component's
  `value` to `{"@path": "/answers/<id>"}`, moves any prefilled literal `value`
  into `dataModel.answers`, strips optional `required` flags into server-side
  validation metadata, and supplies a submit action (or dispatches any declared
  `Button` event).

## Example 1: Numeric measurement form (`TextField` + `DateTimeInput` + `CheckBox`)

```json
{"summary":"Log your latest body measurements","components":[
  {"id":"root","component":"Column","children":["title","row1","waist","measuredOn","fasted","notes"]},
  {"id":"title","component":"Text","text":"### Enter any measurements you took today"},
  {"id":"row1","component":"Row","children":["weight","bodyFat"]},
  {"id":"weight","component":"TextField","label":"Weight (kg)","placeholder":"e.g. 70.5","variant":"number","required":true,"weight":1},
  {"id":"bodyFat","component":"TextField","label":"Body fat (%)","placeholder":"e.g. 16.2","variant":"number","weight":1},
  {"id":"waist","component":"TextField","label":"Waist (cm)","placeholder":"Optional","variant":"number"},
  {"id":"measuredOn","component":"DateTimeInput","label":"Date","enableDate":true,"value":"2026-12-12"},
  {"id":"fasted","component":"CheckBox","label":"Measured fasted","value":false},
  {"id":"notes","component":"TextField","label":"Notes","variant":"longText","placeholder":"Sleep, training, or anything notable"}
]}
```

## Example 2: Concrete choices (`ChoicePicker` + `Slider`)

```json
{"summary":"Choose a rollout plan and alert threshold","components":[
  {"id":"root","component":"Column","children":["rollout","signals","threshold"]},
  {"id":"rollout","component":"ChoicePicker","label":"Rollout strategy","displayStyle":"chips","options":[{"value":"canary","label":"Canary"},{"value":"phased","label":"Phased"}]},
  {"id":"signals","component":"ChoicePicker","label":"Monitoring signals","variant":"multipleSelection","options":[{"value":"errors","label":"Error rate"},{"value":"latency","label":"Latency"},{"value":"saturation","label":"Saturation"}]},
  {"id":"threshold","component":"Slider","label":"Error budget (%)","min":1,"max":10,"steps":9,"value":2}
]}
```

## Example 3: Rich card with a custom `Button` action

```json
{"summary":"Confirm hotel booking details","components":[
  {"id":"root","component":"Card","child":"body"},
  {"id":"body","component":"Column","children":["header","details","divider","actions"]},
  {"id":"header","component":"Row","align":"center","children":["icon","heading"]},
  {"id":"icon","component":"Icon","name":"event"},
  {"id":"heading","component":"Text","text":"### Kyoto Ryokan · Dec 18–20"},
  {"id":"details","component":"Text","variant":"body","text":"2 nights, breakfast included, free cancellation until Dec 15."},
  {"id":"divider","component":"Divider"},
  {"id":"actions","component":"Row","justify":"end","children":["confirmBtn","linkBtn"]},
  {"id":"confirmBtn","component":"Button","variant":"primary","child":"confirmLbl","action":{"event":{"name":"confirm_booking","userMessage":"Confirmed Kyoto Ryokan booking"}}},
  {"id":"confirmLbl","component":"Text","text":"Confirm"},
  {"id":"linkBtn","component":"Button","variant":"borderless","child":"linkLbl","action":{"functionCall":{"@call":"openUrl","args":{"url":"https://example.com/booking"}}}},
  {"id":"linkLbl","component":"Text","text":"View policy"}
]}
```

## Delivery & follow-up

Correct any validation error using the tool's message. A queued or duplicate
delivery receipt means the card will appear after this turn; keep your final chat
reply brief. If the tool reports no Wing renderer or refused delivery, fulfill
the request directly in chat. When the user's A2UI action arrives in a follow-up
turn, use the submitted values to finish their original request without taking
unrelated actions.
"""


def generate():
    catalog = BasicCatalog(ProtocolVersion.V1_0).to_json()
    allowed_functions = set(CHECK_FUNCTIONS) | {"openUrl"}
    catalog.update(
        {
            "$id": V2_CATALOG_ID,
            "catalogId": V2_CATALOG_ID,
            "title": "Wing interactive UI",
            "description": "Private chat forms, inputs, choices, and rich A2UI cards",
            "instructions": "",
            "$defs": {},
            "components": V2_COMPONENTS,
            "functions": {
                k: v for k, v in catalog.get("functions", {}).items() if k in allowed_functions
            },
        }
    )
    fmt = A2uiRequestProcessor(
        [InMemoryCatalogProvider(catalog).load()], format_factory=DirectJsonFormatFactory()
    ).format
    skill = SkillGenerator(fmt).generate_catalog_skill(include_examples=False)
    return (
        "---\nname: interactive-answer\ndescription: "
        + WHEN
        + "\nmetadata:\n  hermes:\n    requires_tools: [wing_present_ui]\n---\n\n"
        + GUIDE
        + "\n"
        + skill.content
    )


if __name__ == "__main__":
    SKILL.parent.mkdir(parents=True, exist_ok=True)
    SKILL.write_text(generate())
