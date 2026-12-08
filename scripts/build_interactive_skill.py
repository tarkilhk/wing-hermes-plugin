"""Generate the model-facing skill from the same catalog used for validation."""

import sys
from pathlib import Path

from a2ui.skill import SkillGenerator

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from interactive_answers import SKILL, WHEN, processor  # noqa: E402

GUIDE = """# Interactive answers in Wing

Offer a form when the next decision belongs to the person and choosing between
concrete alternatives or adjusting related preferences would save them typing.
For factual questions, explanations, a request for your own recommendation, or
an explicit request for prose, answer directly. For a simple conversational
clarification, use the existing clarification flow.

For example, “Which migration plan is cheapest?” deserves a direct answer.
“Help me choose a rollout and rollback plan” can use two related pickers.
Keep option IDs and values grounded in the conversation or a tool result.
Use a single short summary and call wing_present_ui once with the Express
source as its surface argument. The example below is the argument content.
Keep all A2UI syntax inside the tool call. Wing supplies the submit control.

```
root = Column([rollout, rollback])
rollout = ChoicePicker(label="Rollout", options=[{"value":"canary","label":"Canary"},{"value":"phased","label":"Phased"}], value=$/answers/rollout)
rollback = ChoicePicker(label="Rollback triggers", variant="multipleSelection", options=[{"value":"errors","label":"Error rate"},{"value":"latency","label":"Latency"}], value=$/answers/rollback)
```

Use root Column, literal Text, and one or more labeled ChoicePickers with static
options. For each picker bind value to $/answers/ followed by its component ID.
Use additional Column groups when they clarify the decision. Correct a field
error using the tool's explanation. A queued or duplicate delivery receipt
means the card will appear after this turn. Keep the final chat reply brief.
A missing renderer or refused delivery calls for answering the underlying task
in chat. After an A2UI action arrives, use the selected values to continue
the user's original request. A choice does not authorize unrelated actions.
"""


def generate():
    skill = SkillGenerator(processor().format).generate_catalog_skill()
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
