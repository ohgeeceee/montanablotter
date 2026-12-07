#!/usr/bin/env python3
"""Read-only per-county jail roster freshness audit.
Joins jail_booking_sources to jail_bookings counts / last_seen.
Prints age buckets and writes JSON to reports/jail_freshness.json.
"""
import sqlite3, json, os
from datetime import datetime, timezone

DB = "/opt/montanablotter/blotter.db"
OUT = "/opt/montanablotter/reports/jail_freshness.json"

def parse_dt(s):
    if not s:
        return None
    try:
        # sqlite CURRENT_TIMESTAMP is UTC 'YYYY-MM-DD HH:MM:SS'
        return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except Exception:
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None

def main():
    now = datetime.now(timezone.utc)
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row

    # jail_bookings columns for reference
    jb_cols = [r[1] for r in con.execute("PRAGMA table_info(jail_bookings)")]
    print("jail_bookings cols:", jb_cols)

    # per-county booking counts if county_slug / source_id present
    counts = {}
    # try a few shapes
    try:
        rows = con.execute("""
            SELECT county_slug, COUNT(*) c, MAX(last_seen_at) ls, MAX(created_at) ca
            FROM jail_bookings GROUP BY county_slug
        """).fetchall()
        for r in rows:
            counts[r["county_slug"]] = dict(count=r["c"], last_seen=r["ls"], max_created=r["ca"])
    except Exception as e:
        print("count by county_slug failed:", e)
        try:
            rows = con.execute("""
                SELECT source_id, COUNT(*) c, MAX(last_seen_at) ls
                FROM jail_bookings GROUP BY source_id
            """).fetchall()
            for r in rows:
                counts[str(r["source_id"])] = dict(count=r["c"], last_seen=r["ls"])
        except Exception as e2:
            print("count by source_id failed:", e2)

    sources = con.execute("""
        SELECT id, county_slug, county_name, roster_url, source_type, coverage_tier,
               is_enabled, last_checked_at, last_success_at, latest_error
        FROM jail_booking_sources ORDER BY county_name
    """).fetchall()

    print(f"\n{'county':<22} {'en':<3} {'age_h':>8} {'checked_h':>9} {'bookings':>9}  last_success / error")
    print("-" * 140)
    out = []
    buckets = {"fresh<=2h":0,"fresh<=24h":0,"stale1-7d":0,"stale>7d":0,"never_enabledok":0,"never_disabled":0,"total":0}
    for s in sources:
        slug = s["county_slug"]
        succ = parse_dt(s["last_success_at"])
        chk = parse_dt(s["last_checked_at"])
        age_h = round((now - succ).total_seconds()/3600, 1) if succ else None
        chk_h = round((now - chk).total_seconds()/3600, 1) if chk else None
        c = counts.get(slug) or counts.get(str(s["id"])) or {}
        err = (s["latest_error"] or "")[:90].replace("\n"," ")
        print(f"{(s['county_name'] or slug):<22} {s['is_enabled']!s:<3} {str(age_h):>8} {str(chk_h):>9} {c.get('count',0):>9}  {s['last_success_at']}  {err}")
        out.append(dict(county_slug=slug, county_name=s["county_name"], is_enabled=s["is_enabled"],
                        roster_url=s["roster_url"], source_type=s["source_type"], coverage_tier=s["coverage_tier"],
                        last_success_at=s["last_success_at"], last_checked_at=s["last_checked_at"],
                        latest_error=s["latest_error"], age_hours=age_h, bookings=c.get("count",0),
                        last_seen=c.get("last_seen"), max_created=c.get("max_created")))
        buckets["total"] += 1
        if age_h is None:
            buckets["never_enabledok" if s["is_enabled"] else "never_disabled"] += 1
        elif age_h <= 2:
            buckets["fresh<=2h"] += 1
        elif age_h <= 24:
            buckets["fresh<=24h"] += 1
        elif age_h <= 24*7:
            buckets["stale1-7d"] += 1
        else:
            buckets["stale>7d"] += 1

    enabled = [o for o in out if o["is_enabled"]]
    print("\nBUCKETS (all sources):", buckets)
    print(f"enabled: {len(enabled)}/{len(out)}  enabled_with_bookings>0: {sum(1 for o in enabled if o['bookings']>0)}  enabled_fresh<=24h: {sum(1 for o in enabled if o['age_hours'] is not None and o['age_hours']<=24)}")
    print(f"total_bookings: {sum(o['bookings'] for o in out)}")

    # scheduled_job_state for jail jobs
    print("\nSCHEDULED JAIL JOBS:")
    try:
        for r in con.execute("SELECT job_name,last_status,last_exit_code,last_started_at,last_finished_at,last_duration_seconds FROM scheduled_job_state WHERE job_name LIKE '%jail%' ORDER BY job_name"):
            print(dict(r))
    except Exception as e:
        print(e)

    # recent runs per source (last run)
    print("\nLAST RUN PER SOURCE (recent 10 runs overall):")
    try:
        for r in con.execute("SELECT source_id,status,fetched_count,new_count,started_at,completed_at FROM jail_booking_runs ORDER BY started_at DESC LIMIT 15"):
            print(dict(r))
    except Exception as e:
        print(e)

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w") as f:
        json.dump({"generated_at": now.isoformat(), "buckets": buckets, "sources": out}, f, indent=2, default=str)
    print("\nwrote", OUT)

if __name__ == "__main__":
    main()
