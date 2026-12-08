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

## Positional Component Signatures

Use these exact positional signatures to instantiate components. Do not output property keys:
• ChoicePicker(label?, variant? (static), options (static), value, displayStyle? (static), filterable? (static), weight? (static), checks? (static))
  - Description: A component that allows selecting one or more options from a list.
  - label: The label for the group of options.
  - variant: A hint for how the choice picker should be displayed and behave. Must be one of: 'multipleSelection', 'mutuallyExclusive'
  - options: The list of available options to choose from.
    List of maps keys:
    * label - The text to display for this option.
    * value - The stable value associated with this option.
  - value: The list of currently selected values. This should be bound to a string array in the data model.
  - displayStyle: The display style of the component. Must be one of: 'checkbox', 'chips'
  - filterable: If true, displays a search input to filter the options.
  - weight: The relative weight of this component within a Row or Column. This is similar to the CSS 'flex-grow' property. Note: this may ONLY be set when the component is a direct descendant of a Row or Column.
• Column(children, justify? (static), align? (static), weight? (static))
  - Description: A layout component that arranges its children vertically. To create a grid layout, nest Rows within this Column.
  - children: Defines the children. Use an array of strings for a fixed set of children, or a template object to generate children from a data list. Children cannot be defined inline, they must be referred to by ID.
  - justify: Defines the arrangement of children along the main axis (vertically). Use 'spaceBetween' to push items to the edges (e.g. header at top, footer at bottom), or 'start'/'end'/'center' to pack them together. Must be one of: 'center', 'end', 'spaceAround', 'spaceBetween', 'spaceEvenly', 'start', 'stretch'
  - align: Defines the alignment of children along the cross axis (horizontally). This is similar to the CSS 'align-items' property. Must be one of: 'start', 'center', 'end', 'stretch'
  - weight: The relative weight of this component within a Row or Column. This is similar to the CSS 'flex-grow' property. Note: this may ONLY be set when the component is a direct descendant of a Row or Column.
• Text(text, variant? (static), weight? (static))
  - text: The text content to display. While simple Markdown formatting is supported (i.e. without HTML, images, or links), utilizing dedicated UI components is generally preferred for a richer and more structured presentation.
  - variant: A hint for the base text style. Must be one of: 'caption', 'body'
  - weight: The relative weight of this component within a Row or Column. This is similar to the CSS 'flex-grow' property. Note: this may ONLY be set when the component is a direct descendant of a Row or Column.

## Positional Function Signatures

Use these exact positional signatures to instantiate check rules or logic functions:
