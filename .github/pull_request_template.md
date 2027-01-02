<!-- Link any related issue. Delete this comment before submitting. -->

## Summary

<!-- What changed, and why. Keep this focused. -->

## Type

- [ ] Feature
- [ ] Bug fix
- [ ] Refactor
- [ ] Documentation
- [ ] CI / ops
- [ ] Dependency / security

## Changes

- 

## Test plan

- [ ] Backend: `MB_REQUIRE_SIGNIN=false MB_DB_PATH=/tmp/mb-pr.db MB_PAGE_VIEWS_DB_PATH=/tmp/mb-pr-pageviews.db MB_TURSO_ENABLED=false python -m pytest tests/ --forked --tb=short -q`
- [ ] Mobile: `cd mobile && npm ci && npm run ci:verify`
- [ ] Secret scan / gitleaks
- [ ] Manual smoke test: 
- [ ] No production DB writes outside the ingestion pipeline. If this changes schema, the migration is non-destructive/additive and a fresh backup exists.

## Deployment / rollback

- Merging to `main` auto-deploys through `scripts/ops/git_sync.sh` in about two minutes. There is no staging environment.
- The VPS deploy requires a clean working tree; uncommitted changes block auto-deploy.
- Rollback: revert/revert the merge; `git_sync.sh` auto-rolls back if the post-restart health check fails. For data/schema changes, use non-destructive migrations and rely on the pre-deploy backup.

## Screenshots / notes

<!-- UI changes: before/after. Anything a reviewer should know. -->