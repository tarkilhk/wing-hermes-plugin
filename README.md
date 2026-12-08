# Wing plugin for Hermes

Add extra features to the [Wing Android app](https://github.com/tarkilhk/Wing)
through your Hermes backend.

## Features

- **Interactive answers.** Wing 1.5 can show native single- and multiple-choice
  forms when a decision belongs to you. Enable the profile’s `wing_answers`
  toolset and grant `conversation.cards` in Hermes. Submitting a form sends
  your selections back to the same conversation.
- **GPT Live voice:** talk using your ChatGPT subscription, with
  context from the selected Hermes profile. Hermes handles credentials and tools;
  Wing handles audio on your phone.
- **Email draft cards:** ask Hermes to draft an email, then open the card in your
  chosen email app with recipients, subject and body filled in. Edit and send
  there. Email drafts need no OpenAI account or mail account access.

![Email draft card in Wing using fictional example.com addresses](docs/email-draft-preview.png)

## Install

Use current upstream Hermes (at least 0.23.6) with its dashboard/gateway available
to Wing, plus a matching Wing app build.

```sh
hermes plugins install https://github.com/tarkilhk/wing-hermes-plugin
hermes plugins enable wing
```

Install and enable the plugin in each Hermes profile where you want these
features. For a named profile, use the profile selector, for example:

```sh
hermes --profile work plugins install https://github.com/tarkilhk/wing-hermes-plugin
hermes --profile work plugins enable wing
```

Restart the serving Hermes process if its plugin-loading workflow requires it.

GPT-Live uses your ChatGPT subscription. Sign in to OpenAI Codex with voice
access in that Hermes profile.
In Wing’s **App settings → Voice → GPT-Live voice**, choose the voice for the next call.
The plugin passes the selection without changing the Hermes profile configuration.
Subscription supports the nine standard ChatGPT voices.
Spoken exchanges are not yet saved as complete Hermes conversation turns.

Fresh voice context requires the conversation's working directory to match the
selected Hermes profile's configured `terminal.cwd`. Other directories are rejected
before inspection. An existing native prompt snapshot needs no fresh inspection.

For email cards, grant Wing the `conversation.cards` capability when Hermes
prompts for consent, enable the `wing_email` toolset, and ask Hermes to draft an
email in a private chat. The standard in-process gateway posts the card after
the turn. Drafts stay in the selected profile, and earlier cards retain their
original text after revisions. The plugin never sends email.

## Credits

GPT Live voice builds on [Synero's hermes-live-voice](https://github.com/Synero/hermes-live-voice).
Email draft cards adapt the structured draft/version design from
[arsiktech/hermes-draft-cards](https://github.com/arsiktech/hermes-draft-cards).
Both projects are MIT-licensed; their attribution is preserved in
[NOTICE](NOTICE.md) and [LICENSE](LICENSE).

See the [plugin reference](docs/PLUGIN_REFERENCE.md) for data handling, API details
and limitations, or [development and publication](docs/DEVELOPMENT.md) for tests,
release automation and catalog submission.

## Interactive answers

Wing 1.5 and later can show an interactive answer from an enabled `wing_answers`
toolset in a private chat. Grant the plugin the Hermes `conversation.cards`
capability. The submitting model can load `wing:interactive-answer` and present
choices when the user needs to make a decision. The form appears after the turn.
Sending choices records a version 1.0 A2UI action in this profile and sends its
readable values back to the same chat. The originating chat owns the stored
surface and reply. Rendering a saved form never submits it.
