# GitHub workflow

This repository deploys `mtblotter.com` from `main` via `scripts/ops/git_sync.sh` on the
VPS. There is no staging environment. The goal of this workflow is: short-lived branches,
pull requests, required checks, review/conversation cleanup, squash merge, then an
auto-deploy that can roll back.

## Day-to-day flow

1. Start from a clean `main`:

   ```bash
   git fetch origin
   git switch main
   git pull --ff-only origin main
   git switch -c feat/short-description
   ```

2. Make the change. Use a branch name that says what it is:
   `feat/...`, `fix/...`, `refactor/...`, `docs/...`, `ci/...`, `chore/...`.
   Keep the PR small and reviewable.

3. Commit with Conventional Commits:
   `feat: ...`, `fix: ...`, `docs: ...`, `ci: ...`, `chore: ...`, `test: ...`,
   `refactor: ...`, `perf: ...`.

4. Run the relevant local checks before pushing:

   ```bash
   # Backend (uses disposable temp DBs, never production)
   MB_REQUIRE_SIGNIN=false \
   MB_DB_PATH=/tmp/mb-pr.db \
   MB_PAGE_VIEWS_DB_PATH=/tmp/mb-pr-pageviews.db \
   MB_TURSO_ENABLED=false \
   python -m pytest tests/ --forked --tb=short -q

   # Mobile
   cd mobile
   npm ci
   npm run ci:verify
   cd ..

   # Secret scan (optional locally; CI runs it on every PR)
   gitleaks git --redact
   ```

5. Push and open a PR against `main` using `.github/pull_request_template.md`.
   Use a draft while the work is incomplete. Do not merge your own PR if a human
   reviewer is required and unavailable; the ruleset can require approval or not
   depending on the team setup.

6. CI must be green:
   - `Backend CI / Run backend tests`
   - `Mobile CI / Verify mobile app`
   - `Secret Scan / Scan for committed secrets`

   These workflows now run on every pull request, including docs-only changes, so a
   required check never stays permanently "Expected".

7. Resolve all review conversations. Squash merge by default, then delete the branch.
   A squash merge keeps `main` linear and makes revert/revert-PR straightforward.

## Ruleset / branch protection

The repository has an active ruleset named `main` (id `18101355`). It currently
requires a pull request but has no required status checks, no required approval,
and allows merge/squash/rebase. A clean setup should:

- Target only the default branch (`main`), not every branch.
- Require a pull request.
- Require the three checks above.
- Dismiss stale approvals on new pushes.
- Require conversation resolution.
- Allow squash merges only (and require linear history).
- Block deletion and force-pushes.
- Use 1 required approval if a second reviewer exists. If this is a solo repo,
  GitHub does not count the author's own approval; use 0 approvals plus required
  checks rather than a permanently blocked 1-approval rule.

`docs/ruleset-main.json` is a desired-state starting point. Apply it in
**Settings → Rules → Rulesets → main**, or with an admin token via
`PATCH /repos/ohgeeceee/montanablotter/rulesets/18101355`. If the API rejects a
field, use the GitHub UI; the UI is authoritative.

Do not add a bypass actor for the deploy box. The deploy box should only
fast-forward `main` after a PR merge.

## Auto-deploy and the VPS working tree

`scripts/ops/git_sync.sh` runs every two minutes from the VPS crontab. It fetches
`origin/main`, fast-forwards when the VPS is behind, installs dependencies when
`requirements.txt` changes, restarts `mtblotter`, checks port 5000, and auto-rolls
back if the health check fails.

It must **not** push local VPS commits to `main`: that bypasses PR checks and the
ruleset. The updated script logs local-ahead and exits instead. Push changes from a
branch/PR.

The VPS working tree must be clean for a deploy after a PR merge. The current VPS
has uncommitted changes (including `app.py`, mobile files, reports, templates, and
tests). Those are not part of this PR and must be committed to a branch, stashed, or
otherwise resolved by their owner; otherwise `git_sync.sh` will refuse to deploy
after the merge. Do not stash or commit other people's work without their owner's
say-so.

There is no staging environment. The PR checks plus a manual smoke test are the
gate. If a change touches ingestion, PII/privacy, payments, or schema, add a
specific manual check to the PR template and take a fresh backup before merging.