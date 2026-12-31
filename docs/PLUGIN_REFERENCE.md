# Plugin reference

This document describes the features of the [Wing plugin](../README.md).

## Interactive UI and forms contract (A2UI v1.0)

The model discovers `wing:interactive-answer` in the skill index when the
`wing_present_ui` tool is available. A fact, explanation, recommendation or
request for prose calls for a text answer. A form, structured input, choice
decision, or rich interactive card uses `wing_present_ui`. Wing sessions inject
surface guidance (up to 1,800 characters in the system prompt, plus a
lightweight `pre_llm_call` turn reminder when a Wing turn resumes a session
created elsewhere or explicitly asks for Wing/A2UI interactive UI) telling
Hermes that the client is Wing rather than Hermes Desktop, never to emit
Desktop `::preview` widgets, and to use `clarify` for a single missing
prerequisite mid-task.

The plugin negotiates the catalog version from `ctx.turn_client()`:

- **Wing 1.6.0+ (`https://tarkilhk.github.io/Wing/catalogs/answers/v2`):**
  validates a bounded tree of up to 128 components (48,000 JSON characters)
  using all 18 A2UI v1.0 BasicCatalog components (`TextField`, `ChoicePicker`,
  `CheckBox`, `Slider`, `DateTimeInput`, `Button`, `Column`, `Row`, `List`,
  `Card`, `Tabs`, `Modal`, `Divider`, `Text`, `Icon`, `Image`, `AudioPlayer`,
  `Video`), rooted at `Column`, `Row`, `List`, `Card`, or `Tabs`. Media URLs
  and `openUrl` actions are restricted to `http://` and `https://`. Input
  components bind to `{"@path": "/answers/<id>"}`, lift any prefilled literal
  `value` into `dataModel.answers`, and strip plugin-only `required` flags into
  validation metadata. Optional `data` objects can be merged alongside
  `answers` in `dataModel`.
- **Wing 1.5.x (`https://tarkilhk.github.io/Wing/catalogs/answers/v1`):**
  retains the backward-compatible v1 catalog (up to 48 components, 24,000 JSON
  characters, root `Column`, `Text`, and `ChoicePicker`).

Each call stores an immutable A2UI 1.0 document in the owning Hermes profile. A
native `wing-interactive-answer` card carries its ID. The profile-scoped
dashboard routes under
`/api/plugins/wing/answers/v1/{session_id}/{surface_id}` read the document with
GET, record a versioned A2UI event with POST to `/action`, and acknowledge the
resulting Hermes chat admission with POST to `/receipt`. Submissions accept
`action.name == "submit"` (from `"root"` or a declared submit `Button`) as well
as custom declared `Button` events, validate every submitted field against its
stored type, bounds, and `required` flag, and format human-readable lines for
the follow-up message in the originating chat. A retry reuses the same
submission ID. The plugin rejects invalid field values, undeclared actions, and
conflicting second submissions.

The skill generator and contract tests use Google's Python Agent SDK. The
installed plugin uses the Python standard library for its A2UI schema and
storage. Rendering uses the corresponding Wing Android release.

## Email draft card contract

Ask Hermes to draft an email. With `wing` enabled and the `wing_email` toolset
available, `wing_email_draft` stores a draft and posts its card to the private
conversation through the Hermes gateway. Wing displays recipient, cc/bcc, subject and body.
Tap the envelope-arrow icon to choose an email app; edit and send there.
Opening the chooser never sends email or marks a draft as sent.

Email drafts need no OpenAI sign-in, API key, Gmail access or separate draft-cards
installation. Hermes owns dashboard plugin authentication, profile routing and plugin-host
isolation; the plugin does not expose its own server.

The tool takes complete `to`, `cc`, `bcc` arrays of plain email addresses and
`subject`, `body` strings. Unknown recipients may be empty. To revise, pass
`draft_id` and the latest `base_version`; stale edits fail. Each successful revision
creates a new immutable version. `wing_email_draft_read` reads a specified version.
No automatic expiry, approval or delivery state is added. Fields are rejected,
never clipped: up to 50 addresses per field (320 characters each), subject up to
4,096 UTF-8 bytes and body up to 65,536 UTF-8 bytes.

The native card has a `wing-email-draft` directive with the saved ID and version.
Its display text is generic. Wing fetches exactly that version from
`GET /api/plugins/wing/drafts/v1/{id}/versions/{version}?profile=work`.
The endpoint is authenticated by Hermes and uses its selected profile; missing
versions return 404. Old cards keep their old text after a revision. The full
payload is handed off without truncation, though each email app controls its own
compose behavior. The tool response reports whether Hermes queued the card. If
delivery fails or is uncertain, the saved version can still be read with
`wing_email_draft_read`. A retry of draft creation can create another version
or another draft.

Card delivery requires a running in-process Hermes gateway and the
`conversation.cards` grant in the profile. For an existing installation,
run `hermes plugins enable wing` interactively in that profile to review its
grants. The isolated plugin host refuses card posting. Other clients can display
the card's generic text. Older Wing cards still read the version they reference.

## Wing-created session index

The plugin registers `on_session_open` and `on_session_delete` hooks to maintain
a profile-local SQLite index (`plugin-data/wing/sessions.db`) of Hermes session
IDs whose frozen session creator (`session_client()`) has `name == "wing"`.
Sessions created by other clients (such as Desktop or CLI) are not added even
when opened later from Wing, and deleted sessions are removed automatically.

The authenticated, profile-scoped dashboard route
`GET /api/plugins/wing/sessions/v1?profile=work` returns
`{"session_ids": [...]}` sorted lexicographically.

## Provider quota history

The plugin records provider quota windows and prepaid credit balances in a
profile-local SQLite store (`plugin-data/wing/quota_history.db`), automatically
pruned to a 30-day rolling window:

- Passively snapshots Hermes's in-memory `account_usage_cache` on
  `post_llm_call` and `on_session_end` (zero extra provider requests, deduplicated
  within 5 minutes unless utilization moves by at least 1%, credits move by at
  least $0.01, or `resets_at_ms` changes).
- Runs a lightweight read-only background poller every 30 minutes per active
  profile (`WING_QUOTA_POLL_INTERVAL_S`, set `0` to disable polling) so window
  resets and external usage are captured continuously.

The authenticated, profile-scoped dashboard route
`GET /api/plugins/wing/quota-history/v1?profile=work&days=7` returns
`{"contractVersion": 1, "days": 7, "pollIntervalSeconds": 1800, "retentionDays": 30, "series": [...]}`.
No credentials, headers, or prompts are stored.

## Asynchronous A2A remote agents

Wing Companion includes an opt-in **Remote agents** module (`wing_a2a` toolset,
`delegate_async` tool, and `wing:async` skill) that extends Hermes's built-in
A2A v1.0 support (`plugins/platforms/a2a` and `a2a_agents`) with durable
non-blocking asynchronous delegation, push/polling completion, and first-class
Wing Android and Hermes Desktop UI.

### Unified peer registry, host broker, and async completion

- Remote peers are unified with Hermes's native `a2a_agents` map in `default`'s
  `config.yaml` (with Wing-specific `allowed_profiles` and `appearance` stored
  under `plugins.entries.wing.settings.a2a`). Optional bearer tokens are stored
  strictly in `default`'s `.env` under deterministic `<AGENT>_A2A_BEARER` keys
  and referenced from `a2a_agents.<name>.auth.token` so Hermes's native
  `a2a_call`/`a2a_orchestrate` and Wing's **Bots → Remote** share the same peer
  list. Unauthenticated/loopback A2A peers are supported without a token.
- A single supervised broker starts automatically when Wing Companion runs on
  the **`default`** profile, exposing a `0600` local Unix socket
  (`plugin-data/wing/a2a/broker.sock`, authenticated with `SO_PEERCRED`) for
  cross-profile dispatch and an optional local HTTP push receiver (default
  `127.0.0.1:8644`, configurable via `HERMES_A2A_BIND` and `HERMES_A2A_PORT`)
  at `/a2a/notifications`.
- **Standard A2A v1.0 (with v0.3 fallback):** Discovery fetches
  `/.well-known/agent-card.json` (falling back to `/.well-known/agent.json`),
  honors Hermes's JWKS Agent Card signature policy when configured, and
  dispatches standard `SendMessage` (`returnImmediately: true`, with
  `message/send` fallback).
  - Push-capable peers receive `taskPushNotificationConfig` (`url` + per-task
    `token`) when a **Callback base URL** is configured, authenticating
    inbound webhooks via `X-A2A-Notification-Token` or Hermes's
    `X-A2A-Signature` HMAC-SHA256.
  - Peers without push support — or hosts without a **Callback base URL** —
    complete automatically via durable `GetTask` (`tasks/get`) polling or
    background execution for synchronous A2A servers (including stock Hermes
    `plugins/platforms/a2a`).
  - Completed `Task`/`Message` results (`artifacts` + `status.message.parts`)
    are projected into Wing's bounded report envelope and delivered back to the
    originating profile and session via `hermes gateway attach --json`.

### Tool contract and admission (`delegate_async`)

- Calling `delegate_async` with no arguments lists the remote agents permitted
  for the current profile.
- Calling `delegate_async(agent, task)` dispatches work asynchronously and
  returns immediately once accepted. Use `follow_up_to` on a delivered request
  ID in the same chat to reuse the peer's A2A `contextId` (and `taskId` when
  answering `TASK_STATE_INPUT_REQUIRED`), `retry_id` (omitting `task`) to retry
  an uncertain send, or `cancel_id` to send A2A `CancelTask` and stop waiting.
- Admission allows verified direct local gateway chats (including Wing Android
  and Hermes Desktop `gui` sessions) and rejects non-gateway contexts, cron
  runs, forks, delegated children, kanban tasks, and hosted group rooms before
  broker I/O. Outbound task text is screened for common secret/token patterns.

### Dashboard API and Desktop UI

All routes are authenticated by Hermes under `/api/plugins/wing/a2a/v1`:

- `GET /a2a/v1/config` and `PUT /a2a/v1/config`: read or update the optional
  Callback base URL, unified remote agent definitions (`a2a_agents` + URL,
  appearance, per-profile access lists), and write-only optional bearer token
  updates (`token` / `clear_token`).
- `POST /a2a/v1/agents/test`: fetch and validate a remote peer's A2A Agent Card
  and run a zero-cost `GetTask` capability probe (protocol version, push vs
  polling vs sync-only support, skills) before saving.
- `POST /a2a/v1/agents/{agent}/rename`: atomically rename a configured remote
  agent (with CAS `revision`), migrating its `.env` bearer token (or preserving
  a custom native auth reference), cached Agent Card, custom avatar, and
  delegation ledger history.
- `GET /a2a/v1/requests`: inspect active and recent asynchronous delegation
  records (including `delivery_mode`, `poll_state`, `last_checked_at`,
  `poll_error`, `can_check`, and live interim `status_text`) across allowed
  profiles.
- `POST /a2a/v1/requests/{request_id}/check`: run one immediate on-demand A2A
  `GetTask` pull for an active or auto-check-paused delegation (optionally
  restarting a fresh bounded auto-check window with `{"resume_polling": true}`).
- `POST /a2a/v1/requests/{request_id}/cancel`: cancel an active delegation and
  request A2A `CancelTask` on the remote peer.
- `GET`, `PUT`, and `DELETE /a2a/v1/agents/{agent}/avatar`: read, upload, or
  remove cached agent avatars.

Hermes Desktop loads `desktop/plugin.js` under **Settings → Plugins → Wing
Companion** to manage the Callback base URL, remote agents, Agent Card tests,
and per-profile access with parity alongside Wing Android's **Bots → Remote**.

## Data and trust

Email draft fields are stored in the active profile’s `plugin-data/wing/email-drafts.db`.
They remain until that profile data is removed; plugin updates do not erase them.
The authenticated profile can read any draft ID in its store. Drafts are not tied
to a mail account or restricted to one conversation. Provider quota snapshots
(provider slug, window percent, reset timestamp, and credit balance) are stored
in the active profile's `plugin-data/wing/quota_history.db` and pruned to 30 days.
When async A2A remote agents are configured on the `default` profile, remote
agent metadata, sanitized Agent Cards, resized avatars, and delegation ledger
records are stored under `default`'s `plugin-data/wing/a2a/`, and per-agent
shared secrets are written write-only into `default`'s `.env` (never returned
by API reads or stored in `config.yaml`).
This plugin stores no audio, transcripts, or provider credentials. It must run inside the
authenticated Hermes host, not as a separately exposed unauthenticated FastAPI service.
