import sqlite3
import unittest

from services.persons.sex_offender_map import (
    fetch_map_features,
    is_mappable,
    tier_label,
    type_label,
)


SCHEMA = """
CREATE TABLE sex_offenders (
    registry_id TEXT PRIMARY KEY,
    full_name TEXT,
    offender_type TEXT,
    tier TEXT,
    address_street TEXT,
    address_city TEXT,
    address_county TEXT,
    lat REAL,
    lon REAL,
    source_url TEXT,
    status TEXT
);
"""


def _conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    rows = [
        ("MT001", "Doe, Jane", "SEXUAL", "1", "100 MAIN ST, BILLINGS", "BILLINGS", "YELLOWSTONE", 45.78, -108.50, "https://example.test/MT001", "active"),
        ("MT002", "Roe, John", "VIOLENT", "VIOLENT", "200 MAIN ST, BILLINGS", "BILLINGS", "YELLOWSTONE", 45.79, -108.51, "https://example.test/MT002", "active"),
        ("MT003", "Smith, Ann", "SEXUAL", "1", "[No Known Address], BILLINGS", "BILLINGS", "YELLOWSTONE", 45.80, -108.52, "https://example.test/MT003", "active"),
        ("MT004", "Jones, Bob", "VIOLENT", "VIOLENT", "YELLOWSTONE CO JAIL, 123 MAIN ST, BILLINGS", "BILLINGS", "YELLOWSTONE", 45.81, -108.53, "https://example.test/MT004", "active"),
        ("MT005", "Brown, Sue", "SEXUAL/VIOLENT", "2", "300 MAIN ST, BUTTE", "BUTTE", "SILVER BOW", 46.00, -109.45, "https://example.test/MT005", "active"),
        ("MT006", "Removed, Ray", "SEXUAL", "1", "400 MAIN ST, BILLINGS", "BILLINGS", "YELLOWSTONE", 45.82, -108.54, "https://example.test/MT006", "removed"),
    ]
    conn.executemany(
        "INSERT INTO sex_offenders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    return conn


class MapServiceTests(unittest.TestCase):
    def test_excludes_non_residential_and_removed(self):
        conn = _conn()
        payload = fetch_map_features(conn)
        self.assertEqual(payload["meta"]["shown"], 3)
        self.assertEqual(payload["meta"]["excluded_non_residential"], 2)
        ids = {f["properties"]["id"] for f in payload["features"]}
        self.assertEqual(ids, {"MT001", "MT002", "MT005"})
        conn.close()

    def test_public_properties_leave_out_street_risk_and_photo(self):
        conn = _conn()
        payload = fetch_map_features(conn)
        props = next(f["properties"] for f in payload["features"] if f["properties"]["id"] == "MT001")
        self.assertNotIn("address", props)
        self.assertNotIn("risk_level", props)
        self.assertNotIn("photo_url", props)
        self.assertEqual(props["city"], "BILLINGS")
        self.assertEqual(props["county"], "YELLOWSTONE")
        self.assertTrue(props["source_url"].startswith("https://"))
        conn.close()

    def test_type_filters(self):
        conn = _conn()
        sexual = fetch_map_features(conn, type_filter="sexual")
        violent = fetch_map_features(conn, type_filter="violent")
        combined = fetch_map_features(conn, type_filter="sexual/violent")
        self.assertEqual({f["properties"]["id"] for f in sexual["features"]}, {"MT001", "MT005"})
        self.assertEqual({f["properties"]["id"] for f in violent["features"]}, {"MT002", "MT005"})
        self.assertEqual({f["properties"]["id"] for f in combined["features"]}, {"MT005"})
        conn.close()

    def test_county_filter(self):
        conn = _conn()
        payload = fetch_map_features(conn, county="Yellowstone")
        self.assertEqual(payload["meta"]["shown"], 2)
        self.assertEqual({f["properties"]["id"] for f in payload["features"]}, {"MT001", "MT002"})
        conn.close()

    def test_counties_meta(self):
        conn = _conn()
        payload = fetch_map_features(conn)
        counties = {item["county"]: item["count"] for item in payload["meta"]["counties"]}
        self.assertEqual(counties["YELLOWSTONE"], 2)
        self.assertEqual(counties["SILVER BOW"], 1)
        conn.close()

    def test_type_and_tier_labels(self):
        self.assertEqual(type_label("SEXUAL/VIOLENT"), "Sexual/Violent")
        self.assertEqual(type_label("SEXUAL"), "Sexual")
        self.assertEqual(type_label("VIOLENT"), "Violent")
        self.assertEqual(tier_label("VIOLENT"), "Violent")
        self.assertEqual(tier_label("2"), "Tier 2")
        self.assertEqual(tier_label(""), "Unclassified")

    def test_non_residential_patterns(self):
        self.assertTrue(is_mappable("100 MAIN ST, BILLINGS"))
        self.assertTrue(is_mappable("12 HOTEL RD, BILLINGS"))
        self.assertFalse(is_mappable("[No Known Address], BILLINGS"))
        self.assertFalse(is_mappable("CURRENT ADDRESS UNKNOWN"))
        self.assertFalse(is_mappable("YELLOWSTONE CO JAIL, 123 MAIN ST"))
        self.assertFalse(is_mappable("PRE-RELEASE CENTER, 1019 15TH ST N"))
        self.assertFalse(is_mappable(""))


if __name__ == "__main__":
    unittest.main()