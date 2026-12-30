# Changelog

User-facing changes for Wing Companion (`wing`). Published archives and catalog
entries are attached to [GitHub Releases](https://github.com/tarkilhk/wing-hermes-plugin/releases).

## [0.7.2] - 2026-12-31

### Documentation and release metadata

- Added **Async A2A remote agents** documentation across [README](README.md)
  and the [plugin reference](docs/PLUGIN_REFERENCE.md), covering host broker
  setup, dashboard API routes, `delegate_async` admission rules, signed
  callbacks, write-only `.env` secrets, and Hermes Desktop UI parity.
- Added this changelog and included it in the packaged release archive.
- Updated [development instructions](docs/DEVELOPMENT.md) to match CI lint
  targets (`a2a` and `quota_history.py`).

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
