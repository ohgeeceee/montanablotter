# Session: Paywall warrant scope and source-PDF gate

- **Date:** 2026-11-30
- **Agent:** kimi-code
- **Scope:** subscription plan resolution, Stripe provisioning, source-PDF previews, pricing/checkout routes, queued patch safety

## Goal
Apply the owner-approved paywall fixes locally on a focused branch, add route/provisioning regression coverage, and verify the real routes without deploying.

## Done
- Kept `warrant_access` as a standalone warrants-only plan; Plus no longer receives warrant access, Pro retains it.
- Added source-PDF preview enforcement and legacy checkout redirects; removed the duplicate app-level `/pricing` route and corrected the subscription banner.
- Fixed the queued patch script so legacy checkout replacement is idempotent and cannot consume success/cancel/tier routes on reruns.
- Added coverage for plan scope, webhook persistence, allowed/exhausted/missing source routes, and Plus versus warrant-only pricing banners.
- Verification: 61 targeted tests passed; syntax and pristine patch reapply checks passed; real container HTTP preview returned pricing 200, legacy Pro annual redirect 302, source statuses 200/200/200/302, and missing source 404.
- Full suite: 1353 passed, 2 failed. Failures were the live Lewis and Clark warrant count (zero rows) and `/sources` missing `jail_booking_sources`; neither failure is in the changed paywall logic.
- Documented the Windows/Docker and patch-boundary lessons in the project skill and `memory-bank/gotchas.md`.

## Not done / blockers
- No merge, push, production deploy, or production migration. The approved vm2778 deployment and legacy-buyer migration still require the production workflow.
- Full-suite follow-up remains for the live warrant parser and the `/sources` schema/order failure. Lightweight isolation attempts stopped after missing `openai` and `pdfplumber`; the full pinned-manifest run did include all dependencies.

## State changes
- Local branch `agent/paywall-warrant-scope`; no production state changed.
- Created an ignored project-local WSL `.venv`; Docker test containers and their `/tmp` preview databases were removed automatically.

## Handoff notes
- Review and merge this branch before running the production queue/migration workflow. The patch script is now safe to reapply.
- Next reliability task: reproduce and fix `/sources` schema initialization under the complete suite, then triage the live Lewis and Clark warrant source returning no rows.
