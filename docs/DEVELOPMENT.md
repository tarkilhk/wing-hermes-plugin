# Development and publication

For features and installation, see the [README](../README.md).
Run the commands below from the plugin repository root.

## Development and release

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest
.venv/bin/python -m ruff check a2a dashboard tests scripts __init__.py drafts.py interactive_answers.py quota_history.py wing_sessions.py
.venv/bin/python -m ruff format --check a2a dashboard tests scripts __init__.py drafts.py interactive_answers.py quota_history.py wing_sessions.py
.venv/bin/python scripts/package.py
```

The package command creates a deterministic `dist/wing-<version>.zip` containing only
the installable plugin, documentation and license notices, plus a SHA-256 file.
CI runs the same checks and builds the archive. The package is not a PyPI wheel.
CI also checks the real Hermes plugin loader and profile storage contract at commit
`a4658c5285d668723c8bb39c496a420f779ab61a`. To run that check locally, set
`HERMES_SOURCE_ROOT` to a checkout of that commit before running pytest. Without
that variable, the native-contract tests skip.

## Publication and updates

Every push/PR runs lint, tests, package checks and Hermes's official plugin validator (`check.yml`). Pushing to `main` never cuts a release or opens an upstream PR on its own.

Cutting a release and submitting the upstream Hermes catalog PR are explicit manual actions in `release.yml` (runnable from the GitHub UI or CLI/agent):

```sh
# 1. Publish the GitHub release (tag, ZIP, SHA-256, catalog entry) from main:
gh workflow run release.yml --repo tarkilhk/wing-hermes-plugin --ref main

# 2. Publish (or reuse the existing release for plugin.yaml's version) AND open/update the upstream Hermes catalog PR:
gh workflow run release.yml --repo tarkilhk/wing-hermes-plugin --ref main -f submit_catalog=true
```

Bump `version` in `plugin.yaml` before cutting a new release. Re-running `release.yml` can finish a draft release or submit the catalog PR for an already-published version; published tags/assets never move, and a same-version run does not repin an existing tag.

The catalog job maintains one open Wing PR from `tarkilhk/hermes-agent` to
`NousResearch/hermes-agent`, advancing it to the latest published release while
review is pending. It checks the author, fork, base branch, plugin identity and
changed files before updating the existing branch and PR. Published release pins
remain immutable. Once that review is closed or merged, a later release uses a
fresh version branch and PR; a rejected version is not resubmitted automatically.
Hermes maintainers review each pin; publishing on GitHub does not wait for their
review. The same submission command is available
locally: `python scripts/catalog.py submit --source <release-checkout> --sha <release-commit>`,
with GitHub CLI authenticated. Run the tooling from current main and provide a
separate checkout at the published release commit. The source path is required;
its manifest, catalog metadata and Git HEAD determine the submitted version and
pin. CI uses the same two checkouts, so submission tooling can be repaired without
changing a published plugin release. A closed submission requires maintainer
follow-up; CI does not reopen it. GitHub API failures remain failed jobs, including
when the account cannot create a fresh upstream PR.

Unattended catalog submissions require the repository Actions secret
`CATALOG_TOKEN`: a dedicated GitHub token allowed to write the owner's public fork
and open pull requests upstream. For a personal account contributing to an
unaffiliated public repository, use a classic PAT with `public_repo` and `workflow`
scopes. `public_repo` authorizes the public-fork changes and upstream PR. This
workflow creates its submission branch from current Hermes main; when that commit
introduces GitHub Actions files absent from the fork, GitHub also requires the
`workflow` scope to create the reference. This is permission for the fork branch,
not for publishing Wing releases; releases use the repository's built-in token.
Private-repository access (`repo`) is not requested. Set the token through GitHub's
Actions secrets UI or
`gh secret set CATALOG_TOKEN --repo tarkilhk/wing-hermes-plugin`; never commit it.
Without it, release publication still works and CI reports the missing catalog
credential. After adding it, re-run the workflow to submit the published version.
