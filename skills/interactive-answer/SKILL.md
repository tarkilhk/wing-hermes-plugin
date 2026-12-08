---
name: interactive-answer
description: Offer interactive choices in Wing when someone needs to pick among concrete options or adjust several related preferences. Answer facts, explanations, requests for your recommendation, and text-only requests directly.
metadata:
  hermes:
    requires_tools: [wing_present_ui]
---

# Interactive answers in Wing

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

---BEGIN A2UI JSON SCHEMA---

### Catalog Schema:
{"$schema":"https://json-schema.org/draft/2020-12/schema","$id":"https://tarkilhk.github.io/Wing/catalogs/answers/v1","protocolVersion":"1.0","title":"Wing answers","description":"Private chat decisions","catalogId":"https://tarkilhk.github.io/Wing/catalogs/answers/v1","instructions":"","components":{"Column":{"type":"object","properties":{"component":{"const":"Column"},"id":{"type":"string","minLength":1,"maxLength":48},"children":{"type":"array","items":{"type":"string","minLength":1,"maxLength":48},"minItems":1,"maxItems":47}},"required":["component","id","children"],"additionalProperties":false},"Text":{"type":"object","properties":{"component":{"const":"Text"},"id":{"type":"string","minLength":1,"maxLength":48},"text":{"type":"string","minLength":1,"maxLength":1200}},"required":["component","id","text"],"additionalProperties":false},"ChoicePicker":{"type":"object","properties":{"component":{"const":"ChoicePicker"},"id":{"type":"string","minLength":1,"maxLength":48},"label":{"type":"string","minLength":1,"maxLength":180},"variant":{"type":"string","enum":["mutuallyExclusive","multipleSelection"]},"options":{"type":"array","minItems":2,"maxItems":24,"items":{"type":"object","properties":{"label":{"type":"string","minLength":1,"maxLength":200},"value":{"type":"string","minLength":1,"maxLength":80}},"required":["label","value"],"additionalProperties":false}}},"required":["component","id","label","options"],"additionalProperties":false}},"functions":{},"$defs":{}}

---END A2UI JSON SCHEMA---
