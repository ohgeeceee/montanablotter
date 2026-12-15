# LEARNINGS — Montana Blotter

One dated line per task/session: what worked, what went wrong, what to do differently.
Read this first at the start of every session, then load the matching skill from `.claude/skills/`.

## 2026-12-15 — Skill system setup
- Built `county-source-onboarding`, `ingestion-debug`, and `record-normalization` from repo evidence: since Sep, 129 commits are 50 fixes / 27 features, and most fixes are parser, staleness, or idempotency bugs — lead with a reproducible test and a narrow diff.
- The auto-generated `.claude/skills/montanablotter/SKILL.md` (ECC Tools, 2026-08-08) is generic and stale; treat `CLAUDE.md`, `MISSION.md`, and `memory-bank/session-log/` as authoritative.
- The checkout is dirty with many unrelated untracked backups/docs; never commit or stash without asking, and never assume a clean tree.
- Full pytest is slow and has pre-existing failures/errors (2026-11-30: 1,322 passed, 10 failed, 15 errors); run scoped tests first and record the baseline instead of chasing unrelated failures.
- `/tmp` is a 3.9G tmpfs and fills with Chromium snapshots; use `/var/tmp` for large temp files and clear `/tmp/snap-private-tmp` when writes fail with disk quota.
- Deployment, restarts, `git pull`, and production DB writes are Red-tier per `MISSION.md`; prepare drafts under `agent-queue/` and wait for approval.
- `.claude/` is gitignored, so the new skills are local-only; force-add or unignore them only if they need to live in the public repo.

## 2026-11-30 — Public dialog accessibility
- A test that failed before the fix caught four unnamed dialogs; accessibility/behavior regressions are cheap to guard when the test asserts the relationship, not just that the page renders.

## 2026-12-12 — MTIBRS/MCA crosswalk
- The crosswalk version travels with the code; normalizing with an older or different crosswalk silently changes charge mappings, so pin the version and test a known sample.