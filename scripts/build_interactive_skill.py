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
from interactive_answers import CATALOG_ID, COMPONENTS, SKILL, WHEN  # noqa: E402

GUIDE = """# Interactive answers in Wing

Offer a form when the next decision belongs to the person and choosing between
concrete alternatives or adjusting related preferences would save them typing.
For factual questions, explanations, a request for your own recommendation, or
an explicit request for prose, answer directly. For a simple conversational
clarification, use the existing clarification flow.

For example, “Which migration plan is cheapest?” deserves a direct answer.
“Help me choose a rollout and rollback plan” can use two related pickers.
Keep option IDs and values grounded in the conversation or a tool result.
Call wing_present_ui once with a short summary and an array of component objects.
Wing binds each picker to its answers and supplies the submit action. For example:

```json
{"summary":"Choose a rollout and monitoring signals","components":[
  {"id":"root","component":"Column","children":["rollout","signals"]},
  {"id":"rollout","component":"ChoicePicker","label":"Rollout","options":[{"value":"canary","label":"Canary"},{"value":"phased","label":"Phased"}]},
  {"id":"signals","component":"ChoicePicker","label":"Monitoring signals","variant":"multipleSelection","options":[{"value":"errors","label":"Error rate"},{"value":"latency","label":"Latency"}]}
]}
```

Use additional Column groups when they clarify the decision. Correct a field
error using the tool's explanation. A queued or duplicate delivery receipt
means the card will appear after this turn. Keep the final chat reply brief.
A missing renderer or refused delivery calls for answering the underlying task
in chat. After an A2UI action arrives, use the selected values to continue
the user's original request. A choice does not authorize unrelated actions.
"""


def generate():
    catalog = BasicCatalog(ProtocolVersion.V1_0).to_json()
    catalog.update(
        {
            "$id": CATALOG_ID,
            "catalogId": CATALOG_ID,
            "title": "Wing answers",
            "description": "Private chat decisions",
            "instructions": "",
            "$defs": {},
            "components": COMPONENTS,
            "functions": {},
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
