# Changelog

User-facing changes for Wing Companion (`wing`). Published archives and catalog
entries are attached to [GitHub Releases](https://github.com/tarkilhk/wing-hermes-plugin/releases).

## [0.9.0] - 2027-01-01

### Added

- **Cross-device custom connection icons (`/connection-icons/v1`).** Adds a host-scoped custom icon store under `<default_hermes_root>/plugin-data/wing/connection-icons/` with `GET /connection-icons/v1` (manifest + SHA-256 hashes), `GET /connection-icons/v1/{slug}` (ETag/`304 Not Modified` caching), `PUT /connection-icons/v1/{slug}` (bounded streaming raw binary or base64 JSON upload with strict PNG/JPEG/WebP header and `<= 256×256` / `<= 45 KB` validation and atomic `0o600` writes), and `DELETE /connection-icons/v1/{slug}`. Enables Wing clients across devices to upload, sync, and reset custom artwork for services without a bundled icon while remaining fully optional on vanilla Hermes hosts.

## [0.8.3] - 2027-01-01

### Fixed

- **Specific follow-up and retry rejection messages.** `Ledger.prepare` now names why a `follow_up_to` or `retry_id` call was rejected (request not found, wrong agent in the same chat, different chat, still `accepted`/`pending`/`uncertain`, already `canceled`/`rejected`/`expired`, or modified retry payload) instead of returning a generic validation string.
- **Persist rejection reasons and expose remote task IDs.** `Ledger.sent` saves `error_summary` onto rejected ledger rows (for both discovery and peer rejections), retry rejections record `poll_error` and return `error_detail`, and `list_requests` includes `remote_task_id`.
- **Unconditional failure diagnostics on failed A2A reports.** `project_a2a_result` now attaches A2A state, delivery source, remote task ID, last progress, last poll error, and deterministic duration on all failed tasks—not only when the remote peer returned an empty error message.

## [0.8.2] - 2027-01-01

### Fixed

- **Eliminated false `Settings changed. Reload before saving.` (409) conflicts on Remote Agent edits and renames.** Scoped the A2A HTTP `revision` hash to A2A settings, native `a2a_agents`, secret fingerprints, and avatar hashes instead of the whole-file `config.yaml` stat version, so unrelated Hermes config writes (such as upgrading Wing Companion or switching models) no longer invalidate Remote Agent revisions while file-level CAS writes remain atomic under `config_lock`.

## [0.8.1] - 2027-01-01

### Fixed

- **Richer remote A2A failure reasons and diagnostics.** Extracts failure
  details from plain-string `status.message`, structured `data` error objects,
  `status`/`task` error and `metadata` fields, and `task.history` agent
  messages; distinguishes empty `FAILED`, `CANCELED`, and `REJECTED` states;
  attaches safe, secret-scrubbed diagnostics (A2A state, delivery path, remote
  task ID, last progress, last poll error, and duration) to failed reports;
  preserves HTTP 4xx/5xx and JSON-RPC error details on dispatch/polling; and
  logs failed task summaries and payload key shapes to the gateway log.
- **In-place plugin upgrade hot-reload safety.** Evicts stale synthetic
  `_wing_a2a_pkg_*` sibling modules in `a2a/api.py` when `dashboard/plugin_api.py`
  is reloaded standalone, preventing `AttributeError` failures (such as
  `rename_card_unlocked` missing after upgrading from 0.7.x to 0.8.x) without
  requiring a manual gateway restart.

## [0.8.0] - 2026-12-31

### Added

- **Atomic remote agent rename (`POST /a2a/v1/agents/{agent}/rename`).**
  Atomically renames a configured remote agent using CAS `revision`, migrating
  its `.env` bearer token (or preserving a custom native auth reference),
  cached Agent Card, custom avatar, and delegation ledger history.
- Updated [README](README.md), [catalog.yaml](catalog.yaml), and
  [PLUGIN_REFERENCE.md](docs/PLUGIN_REFERENCE.md) for unified `a2a_agents`,
  standard A2A v1.0 + v0.3 fallback, zero-setup bounded polling, manual check,
  `CancelTask`, and atomic rename.

## [0.7.2] - 2026-12-31

### Added

- **Standard A2A v1.0 with v0.3 fallback, unified `a2a_agents`, bounded polling,
  manual check, and cancellation.** Unified Wing's remote peer registry with
  Hermes's native `a2a_agents` config, supported optional bearer tokens
  (including unauthenticated/loopback peers), added bounded `GetTask`
  auto-check polling so remote agents work without configuring a Callback base
  URL, added zero-cost `GetTask` capability probes on `/a2a/v1/agents/test`,
  and added `POST /a2a/v1/requests/{request_id}/check` and
  `POST /a2a/v1/requests/{request_id}/cancel` (`CancelTask`).
- Added Remote A2A agent documentation, previews, and this changelog across
  [README](README.md), [PLUGIN_REFERENCE.md](docs/PLUGIN_REFERENCE.md),
  [DEVELOPMENT.md](docs/DEVELOPMENT.md), and the packaged release archive.

## [0.7.1] - 2026-12-30

### Fixed

- Admitted verified local Hermes gateway `gui` chats (Wing Android and Hermes
  Desktop) in `delegate_async` listing and dispatch, while continuing to reject
  bare/unverified `gui` labels, non-gateway contexts, cron runs, forks,
  delegated children, kanban tasks, and hosted group rooms.

## [0.7.0] - 2026-12-30

### Added

- **Asynchronous A2A remote agents (`wing_a2a` toolset and `wing:async` skill).**
  Delegate long-running tasks from allowed profiles to trusted external A2A
  v1.0 push agents and receive signed replies back in the originating chat.
- **Supervised `default`-profile host broker.** Runs a single local HTTP
  callback receiver (default `127.0.0.1:8644`, configurable via
  `HERMES_A2A_BIND` / `HERMES_A2A_PORT`) and a `0600` Unix socket
  (`plugin-data/wing/a2a/broker.sock` with `SO_PEERCRED`), delivering signed
  callbacks to the originating profile session via `hermes gateway attach --json`.
- **Dashboard API and Hermes Desktop UI.** Added authenticated routes under
  `/api/plugins/wing/a2a/v1/` (`config`, `agents/test`, `requests`, and
  `agents/{agent}/avatar`) plus a Hermes Desktop settings view in
  `desktop/plugin.js` for configuring the Callback base URL, remote agents,
  per-profile permissions, and Agent Card tests.
- **Write-only secrets and avatar caching.** Stores per-agent shared secrets
  write-only in `default`'s `.env` and caches sanitized Agent Card metadata and
  resized agent avatars under `default`'s `plugin-data/wing/a2a/`.

## [0.6.3] - 2026-12-27

### Changed

- Removed the superseded GPT-Live voice broker and OpenAI Codex auth
  requirement now that Wing uses stock Hermes GPT-Live directly.
- Collected on-demand Google AI Ultra quota history, shared poller state, and
  fixed quota downsampling caps.
- Updated README for Wing 2.0.

## [0.6.2] - 2026-12-14

### Changed

- Renamed display title to **Wing Companion** and renamed the interactive UI
  toolset from `wing_answers` to `wing_a2ui`.

## [0.6.1] - 2026-12-13

### Fixed

- Normalized A2UI `Text` headings and resolved compacted session lineage for
  interactive answer submissions.
- Added provider quota history collector and `/quota-history/v1` route.

## [0.6.0] - 2026-12-13

### Added

- Upgraded A2UI interactive surfaces to all 18 v1.0 BasicCatalog components,
  added Wing surface guidance, and added the Wing-created session index
  (`wing_sessions.py`).
- Declared registered hooks in `plugin.yaml` and separated manual release and
  upstream catalog PR submission workflows from push CI.

## [0.5.0] - 2026-12-09

### Added

- Added interactive A2UI answer forms (`wing_present_ui` and
  `wing:interactive-answer`) alongside email draft cards.

## [0.4.0] - 2026-11-12

### Changed

- Migrated Wing email draft cards and voice helpers to updated Hermes plugin
  contracts.

## [0.3.4] - 2026-11-10

### Added

- Initial Hermes catalog submission, email draft cards (`wing_email_draft`,
  `wing_email_draft_read`), and deterministic release packaging.
