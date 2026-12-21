# Session Log — 2026-11-28 — Kimi: Blog post server-error repair

**Agent:** Kimi Code CLI
**Scope:** Restore published `/blog/<slug>` pages on mtblotter.com.

## Root cause and fix

Every sampled published post returned HTTP 500. Gunicorn showed `IndexError: No item with that key` at `post['primary_category']`; the production `blog_posts` table has only the base columns and no `primary_category`. The blog index already handled older schemas, but the detail route and related-post queries did not.

The route now detects the optional column from the fetched row. When absent, it skips same-category matching and selects `NULL AS primary_category` for related posts so the existing template still works. No database or post content changed. A regression test seeds two posts under the production-style schema and checks the detail page and related-post fallback.

## Verification and deployment

- The new test reproduced the original `IndexError` before the fix and passed afterward.
- `tests/test_public_detail_routes.py` plus `tests/test_public_api.py`: 20 passed.
- `git diff --check` passed for the scoped changes.
- Applied the same patch to `/opt/montanablotter`; no other production patches were altered.
- SIGHUP was insufficient because Gunicorn preloads the app. A full systemd-managed restart loaded the fix.
- All 44 URLs in `sitemap-blog.xml` returned HTTP 200 with zero failures; no error-level application entries appeared after the restart.

The patch and handoff are in `agent-queue/dev/2026-11-28-blog-post-schema-fallback/`. No git commit or push was performed. The working tree already contained unrelated changes, and auto-sync currently skips deployment while tracked files are dirty.

## Operations note

GNU patch initially failed with `EDQUOT` while writing its temporary file in `/tmp`; using `TMPDIR=/var/tmp` resolved that tooling issue. The host filesystem itself had ample space and inodes.
