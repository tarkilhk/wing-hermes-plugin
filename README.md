# Wing Companion for Hermes

Install Wing Companion on your Hermes server to add three features to
[Wing 2.0 for Android](https://github.com/tarkilhk/Wing). You can chat and
make GPT Live calls without the plugin.

- **Interactive cards (A2UI).** Pick travel dates and a budget, compare hotels,
  or edit a dinner invitation. Submit your answers in the same private chat.
  [See all three examples](https://tarkilhk.github.io/Wing/#a2ui-examples).
- **Email drafts.** Ask Hermes to draft a reply. Review the recipients, subject
  and message in Wing, then open your Android mail app to edit and send.
  Hermes needs no access to your mailbox.
- **Seven days of quota history.** Open Account usage in Wing to see how your
  remaining quota and credits changed for supported providers. The plugin
  collects samples separately for each profile.

![Email draft card in Wing using fictional example.com addresses](docs/email-draft-preview.png)

## Install

Use current upstream Hermes (at least 0.23.6) with the gateway Webapp reachable
from Wing. Enable Companion in each profile that needs it.

**From Wing**, open **Hermes administration → Agent plugins**, find **Wing
Companion**, and select the profiles to update.
[Follow the installation guide](https://github.com/tarkilhk/Wing/blob/main/docs/WING_PLUGIN.md).

**From the server**, run these commands for the default profile.

```sh
hermes plugins install https://github.com/tarkilhk/wing-hermes-plugin
hermes plugins enable wing
```

For a named profile such as `work`, include the profile selector.

```sh
hermes --profile work plugins install https://github.com/tarkilhk/wing-hermes-plugin
hermes --profile work plugins enable wing
```

Restart the serving Hermes process if its plugin-loading workflow requires it.

## Try a card

Grant Companion the `conversation.cards` capability in Hermes. In a private
chat, try one of these prompts after enabling the corresponding toolset.

| Toolset | Prompt |
| --- | --- |
| `wing_a2ui` | “Make an interactive form for a weekend trip. Ask for my dates, budget and preferred activities.” |
| `wing_email` | “Draft an email to the hotel asking for a quiet room and a late check-in.” |

The card appears when Hermes finishes its reply. Submitting a form sends
readable answers back to that chat. Reopening a saved card never submits it.
Revising a draft keeps earlier versions intact. Only your mail app sends email.

## How it works

Wing 2.0 renders all 18 A2UI v1.0 BasicCatalog components. Hermes can load
`wing:interactive-answer` to build forms, comparisons and media cards.

Companion also indexes sessions created in Wing so the app can identify
them. The [plugin reference](docs/PLUGIN_REFERENCE.md) covers the session
index, quota sampling and storage, card formats, API routes and limits.
See [development and publication](docs/DEVELOPMENT.md) for tests, release
automation and catalog submission.

## Credits

Email draft cards adapt the structured draft and version history from
[arsiktech/hermes-draft-cards](https://github.com/arsiktech/hermes-draft-cards).
See [NOTICE](NOTICE.md) and the [MIT license](LICENSE) for attribution.
