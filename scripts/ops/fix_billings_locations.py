"""One-off: rewrite Billings blotter locations to city/district level, rebuild posts.

The first Billings ingestions stored exact street addresses (then block-level),
both of which trip the blotter PII auditor. Public feeds only select
audit_status='clean', so the rows were visible in the DB but the digest posts
were not published. Rewrite locations to "<district> area, Billings, MT"
(district parsed out of the stored details) and regenerate the digests.
"""

import re
import sqlite3
import sys

sys.path.insert(0, "/opt/montanablotter")

from services.ingestion.fetchers.billings import _public_location  # noqa: E402

conn = sqlite3.connect("/opt/montanablotter/blotter.db")
conn.execute("PRAGMA busy_timeout = 30000")

rows = conn.execute(
    "SELECT id, location, COALESCE(details,'') FROM records WHERE county = 'Yellowstone'"
).fetchall()
print(f"records to rewrite: {len(rows)}")

changed = 0
for rid, location, details in rows:
    match = re.search(r"District:\s*([^;]+)", details)
    district = match.group(1).strip() if match else ""
    new = _public_location("", district)
    if new != location:
        conn.execute("UPDATE records SET location = ? WHERE id = ?", (new, rid))
        changed += 1
conn.commit()
print(f"updated: {changed}")
for r in conn.execute(
    "SELECT location, COUNT(*) FROM records WHERE county='Yellowstone' GROUP BY 1 ORDER BY 2 DESC LIMIT 6"
):
    print("  ", r)

deleted = conn.execute("DELETE FROM posts WHERE county='Yellowstone'")
print(f"\ndeleted yellowstone posts: {deleted.rowcount}")
conn.commit()

import services.summarizer.engine as summarizer  # noqa: E402
import services.blotter.auditor as blotter_auditor  # noqa: E402

for blotter_id in (133, 134):
    try:
        n = summarizer.generate_posts(blotter_id, ingestion_job_id=None)
        print(f"blotter {blotter_id}: generated {n} post(s)")
        for r in blotter_auditor.audit_blotter_posts(blotter_id):
            print(f"   post {r.post_id} audit_passed={r.audit_passed} flags={len(r.pii_flags)}")
    except Exception as exc:
        print(f"blotter {blotter_id} failed: {exc}")

print("\naudit_status now:", conn.execute("SELECT audit_status, COUNT(*) FROM posts GROUP BY 1").fetchall())
conn.close()
