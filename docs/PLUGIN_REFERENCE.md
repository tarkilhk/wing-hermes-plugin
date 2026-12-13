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
installation. `requires_auth: [openai-codex]` declares permission for subscription
voice's signer only; draft tools never call it. Hermes owns dashboard plugin authentication, profile routing and plugin-host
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

## Voice context and responsibilities

Hermes supplies both the profile prompt and its normal voice policy. The plugin
transports the profile prompt as a developer `initial_items` message for Codex
subscription voice. It specifies
delegation to Hermes. A startup handoff tells the live speaker to adopt the
profile’s identity from its first reply, including a voice name recorded in native
memory. The handoff adds no identity facts. Because GPT-Live has no tools and
delegates all actions to Hermes, the plugin always strips backend-only Hermes
tool-use, skill-catalog, coding-agent and desktop/Wing UI guidance from the
voice startup prompt — keeping SOUL/identity, memory and runtime context — and
caps combined `initial_items` below Codex’s token ceiling so ChatGPT’s realtime
endpoint never silently drops startup context on HTTP 201. Recent chat is
separate input data.

The fresh-profile inspector uses profile defaults, with a separate temporary
session identity. It initializes configured memory extensions; it does not run a
model turn or save chat messages. Session-specific overrides and query-time memory
prefetch are not reproduced. Ask Hermes through delegation when deeper or current
memory is required. Existing snapshots may reflect an earlier turn's settings.
For fresh inspection, the request's `cwd` must resolve to the profile's configured
`terminal.cwd`; a different directory returns 403 before the inspector starts.
Only the resolved configured path is sent to the inspector. Missing or invalid
directory configuration returns 424. This restriction controls fresh filesystem
discovery; it does not attest the contents of a client-supplied prompt snapshot.

Tasks, tools, memory retrieval, approvals and history remain Hermes-owned. The
plugin does not read SOUL or memory files, implement general tool execution, start a Codex
subprocess, hold a credential store, or maintain a second conversation database.
It contains no desktop UI or dependency on another voice plugin.

## Voice HTTP contract

Hermes authenticates requests and binds the `profile` query to its request scope.
The plugin does not accept a profile, model, URL, headers or credentials in the
request body.

| Request | Meaning |
| --- | --- |
| `GET /api/plugins/wing/voice/v3/status?profile=work` | Read transport availability, supported subscription voices and integration capabilities. |
| `POST /api/plugins/wing/voice/v3/session?profile=work` | Exchange SDP once using Hermes's signed-in provider API. Body `{"offer":"<SDP>","system_prompt":null,"cwd":"/workspace","history":"quoted recent chat","voice":"cove"}`. |

Status reports `contractVersion: 3` and `authOwner: hermes-profile` without a provider call.
Successful negotiation returns `ok`, `contractVersion: 3`, `answer` (SDP),
`protocol: codex-live-v3`, `handoff: client`, model and voice.
Errors preserve authorization/rate-limit status without exposing provider bodies.
A status success does not prove sign-in or account voice access. No provider
request is retried automatically. Use a matching Wing app build for this contract.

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

## Data and trust

The plugin sends SDP, the native profile prompt, recent chat and voice policy to
the selected provider endpoint. Profile context can include saved personal memory. Hermes attaches the credential;
plugin responses contain no credential or account headers. Audio travels over
Wing's negotiated WebRTC connection. Email draft fields are stored in the active profile’s `plugin-data/wing/email-drafts.db`.
They remain until that profile data is removed; plugin updates do not erase them.
The authenticated profile can read any draft ID in its store. Drafts are not tied
to a mail account or restricted to one conversation. Provider quota snapshots
(provider slug, window percent, reset timestamp, and credit balance) are stored
in the active profile's `plugin-data/wing/quota_history.db` and pruned to 30 days.
This plugin stores no audio, transcripts, or credentials. It must run inside the
authenticated Hermes host, not as a separately exposed unauthenticated FastAPI service.

Subscription negotiation uses a provider-specific contract that can change.
The plugin does not resolve raw API keys or perform an API-key SDP exchange.
Tests with mocked network responses
do not establish subscription access or audible quality on a phone.
