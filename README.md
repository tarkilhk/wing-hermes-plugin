# Wing Companion for Hermes

Install Wing Companion on your Hermes server to add four features to
[Wing for Android](https://github.com/tarkilhk/Wing) and Hermes Desktop. You
can chat and make GPT Live calls without the plugin.

- **Interactive cards (A2UI).** Pick travel dates and a budget, compare hotels,
  or edit a dinner invitation. Submit your answers in the same private chat.
  [See all three examples](https://tarkilhk.github.io/Wing/#a2ui-examples).
- **Email drafts.** Ask Hermes to draft a reply. Review the recipients, subject
  and message in Wing, then open your Android mail app to edit and send.
  Hermes needs no access to your mailbox.
- **Seven days of quota history.** Open Account usage in Wing to see how your
  remaining quota and credits changed for supported providers. The plugin
  collects samples separately for each profile.
- **Async A2A remote agents.** Delegate long-running tasks from allowed
  profiles to trusted external A2A v1.0 (or v0.3) agents and receive reports
  back in the originating chat. Unified with Hermes's native `a2a_agents`
  config, working out of the box via bounded `GetTask` polling (or optional
  instant push callbacks) and managed from **Bots → Remote** in Wing or
  **Settings → Plugins → Wing Companion** in Hermes Desktop.

![Email draft card in Wing using fictional example.com addresses](docs/email-draft-preview.png)

## Install

Use current upstream Hermes (at least 0.23.6; Hermes 1.1.2+ for async A2A
remote agents and Desktop settings UI) with the gateway Webapp reachable from
Wing. Enable Companion in each profile that needs it.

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

## Delegate to a remote A2A agent

Async remote agents are opt-in, unified with Hermes's native `a2a_agents`
config, and coordinated by a single supervised broker on the `default` profile:

1. Add trusted A2A v1.0 (or v0.3) agents from **Bots → Remote** in Wing (or
   **Settings → Plugins → Wing Companion** in Hermes Desktop). Test each
   agent's Agent Card and `GetTask` capability probe before saving, set an
   optional write-only bearer token (stored in `default`'s `.env`;
   unauthenticated/loopback peers need no token), and choose which local
   profiles may delegate to it.
2. **Works out of the box with polling — optional instant push:** Delegations
   complete automatically via bounded `GetTask` polling (with on-demand manual
   **Check now** and `CancelTask`). To enable **Instant push** callbacks for
   push-capable peers, configure the optional **Callback base URL** once on
   `default` and route `/a2a/notifications` to the local listener
   (`127.0.0.1:8644` by default, or `HERMES_A2A_BIND` / `HERMES_A2A_PORT`).
3. Enable the `wing_a2a` toolset in each allowed profile. In a direct chat,
   Hermes uses `delegate_async` (guided by `wing:async`) to send the task and
   returns immediately; completed reports arrive automatically in that same
   chat, and agents can be renamed atomically from their detail screen.

<p align="center">
  <img src="docs/remote-agents-preview.png" width="44%" alt="Bots Remote tab in Wing showing Receiver ready and configured external A2A agents">
  <img src="docs/remote-report-preview.png" width="44%" alt="In-chat signed Remote Agent report bubble in Wing with Needs input, Copy, and Follow-up controls">
</p>

## How it works

Wing renders all 18 A2UI v1.0 BasicCatalog components. Hermes can load
`wing:interactive-answer` to build forms, comparisons and media cards, and
`wing:async` to coordinate asynchronous A2A delegations.

Companion also indexes sessions created in Wing so the app can identify them.
The [plugin reference](docs/PLUGIN_REFERENCE.md) covers A2UI cards, email
drafts, the session index, quota sampling, async A2A remote agents, API routes,
and storage limits. See [CHANGELOG.md](CHANGELOG.md) for release history and
[development and publication](docs/DEVELOPMENT.md) for tests, release
automation, and catalog submission.

## Credits

Email draft cards adapt the structured draft and version history from
[arsiktech/hermes-draft-cards](https://github.com/arsiktech/hermes-draft-cards).
See [NOTICE](NOTICE.md) and the [MIT license](LICENSE) for attribution.
