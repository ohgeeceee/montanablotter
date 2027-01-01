"""The batched provenance/dedupe path must match the old per-post cards.

The homepage builds a confidence card per post and per ticker record. The old
code ran ~11 statements per card (ingestion job, pipeline events, a neighbour
lookup, and up to 8 neighbour record queries). Cards are now built from one
bulk load per batch, so this test pins the rendered values against a verbatim
copy of the previous implementation and asserts the statement count no longer
scales with the number of cards.

Fixtures deliberately exercise the edges the batching had to preserve: a twelve
post same-day group (so the 8-neighbour window and self-exclusion matter),
posts with no records, a NULL incident date, an unknown county, a post with no
source document, retrying ingestion jobs, flagged audits, skipped-duplicate
counts, and an orphan record with no post.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest

import app as app_module
import config
import init_db


LEGACY_OVERLAP_SQL = '''
    SELECT id, title, blotter_id
    FROM posts
    WHERE county = ? AND incident_date = ? AND id != ?
    ORDER BY created_at DESC
    LIMIT 8
'''


def legacy_overlap(conn, post, records):
    """Verbatim copy of the previous per-post overlap calculation."""
    keys = app_module.incident_key_set(records, county=post['county'])
    if not keys or not post['incident_date'] or not post['county']:
        return {'label': 'Not enough data',
                'detail': 'This post does not have enough structured data for overlap scoring.'}

    candidates = conn.execute(LEGACY_OVERLAP_SQL,
                              (post['county'], post['incident_date'], post['id'])).fetchall()
    best_match, best_overlap = None, 0.0
    for candidate in candidates:
        sibling_records = conn.execute(
            '''
            SELECT cfs_number, date, time,
                   COALESCE(incident_type, incident, '') AS incident_type,
                   COALESCE(location, '') AS location,
                   COALESCE(details, '') AS details,
                   county
            FROM records WHERE blotter_id = ?
            ''',
            (candidate['blotter_id'],),
        ).fetchall()
        sibling_keys = app_module.incident_key_set(sibling_records, county=post['county'])
        if not sibling_keys:
            continue
        overlap = len(keys & sibling_keys) / max(len(keys), 1)
        if overlap > best_overlap:
            best_overlap, best_match = overlap, candidate

    if best_overlap >= 0.7 and best_match:
        return {'label': 'Potential overlap',
                'detail': f"About {round(best_overlap * 100)}% of this incident set overlaps with post #{best_match['id']}.",
                'status': 'warn', 'matched_post_id': best_match['id']}
    if best_overlap >= 0.3 and best_match:
        return {'label': 'Low overlap',
                'detail': f"Some incident signatures overlap with post #{best_match['id']}, but not enough to treat it as a duplicate.",
                'status': 'ok', 'matched_post_id': best_match['id']}
    return {'label': 'Passed',
            'detail': 'No materially similar public post was found for the same county and incident date.',
            'status': 'ok'}


def legacy_card(conn, post, records):
    """Verbatim copy of the previous per-post provenance card builder."""
    source_meta = app_module._source_channel_meta(post)
    ingestion_job, event_map = None, {}
    if post['source_document_id']:
        ingestion_job = conn.execute(
            '''SELECT id, status, retry_count, last_error, started_at, finished_at
               FROM ingestion_jobs WHERE source_document_id = ?''',
            (post['source_document_id'],),
        ).fetchone()
        if ingestion_job:
            for event in conn.execute(
                '''SELECT stage, status, details_json, created_at FROM pipeline_events
                   WHERE ingestion_job_id = ? ORDER BY id''',
                (ingestion_job['id'],),
            ).fetchall():
                event_map[event['stage']] = {
                    'status': event['status'],
                    'details': app_module._safe_json_loads(event['details_json'], {}),
                    'created_at': event['created_at'],
                }

    parse_quality = app_module._parse_quality(records, post['county'], source_meta['extraction_method'])
    summary_meta = app_module._infer_summary_method(post, event_map.get('summary_method', {}).get('details'))
    duplicate_meta = legacy_overlap(conn, post, records)

    skipped = event_map.get('normalize', {}).get('details', {}).get('duplicate_incidents_skipped')
    if skipped is not None and duplicate_meta.get('status') != 'warn':
        duplicate_meta = {
            'label': 'Passed',
            'detail': (f"{skipped} incident(s) matched earlier records and were skipped before publication."
                       if skipped
                       else 'No incoming incidents matched an earlier source record during publication.'),
            'status': 'ok',
        }
    flagged = int(event_map.get('audit', {}).get('details', {}).get('flagged', 0) or 0)

    score = parse_quality['score']
    key = source_meta['key']
    if key in ('imap_pdf', 'local_pdf', 'crimemapping'):
        score += 8
    elif key in ('imap_text', 'text'):
        score += 2
    if flagged == 0:
        score += 5
    if duplicate_meta.get('status') == 'warn':
        score -= 20
    if ingestion_job and ingestion_job['retry_count']:
        score -= min(10, ingestion_job['retry_count'] * 3)
    if (post['county'] or '').strip().lower() == 'unknown':
        score -= 10
    score = max(0, min(100, score))
    label = ('High confidence' if score >= 82 else 'Medium confidence' if score >= 60 else 'Limited confidence')

    return {
        'confidence_label': label,
        'confidence_score': score,
        'source': source_meta,
        'parse_quality': parse_quality,
        'duplicate_checks': duplicate_meta,
        'summary_method': summary_meta,
        'audit_flagged_count': flagged,
        'ingestion_status': ingestion_job['status'] if ingestion_job else 'published',
        'retry_count': ingestion_job['retry_count'] if ingestion_job else 0,
        'last_error': ingestion_job['last_error'] if ingestion_job else None,
        'stages': event_map,
    }


POST_DETAILS_SQL = '''
    SELECT posts.*, blotters.filename AS blotter_filename, blotters.file_path,
           blotters.upload_date, blotters.incident_count,
           blotters.source_type AS blotter_source_type, blotters.source_document_id,
           source_documents.source_type, source_documents.source_sender,
           source_documents.source_subject, source_documents.source_received_at,
           source_documents.filename AS source_filename,
           source_documents.extraction_method, source_documents.extraction_warnings
    FROM posts
    JOIN blotters ON posts.blotter_id = blotters.id
    LEFT JOIN source_documents ON source_documents.id = blotters.source_document_id
    WHERE posts.id IN (%s)
'''

RECORD_DETAILS_SQL = '''
    SELECT records.id, records.blotter_id, records.county, records.date, records.time,
           blotters.filename AS blotter_filename, blotters.upload_date,
           blotters.source_type AS blotter_source_type, blotters.source_document_id,
           posts.id AS post_id, posts.title AS post_title, posts.incident_date,
           source_documents.source_type, source_documents.source_sender,
           source_documents.source_subject, source_documents.source_received_at,
           source_documents.filename AS source_filename,
           source_documents.extraction_method, source_documents.extraction_warnings
    FROM records
    LEFT JOIN blotters ON blotters.id = records.blotter_id
    LEFT JOIN posts ON posts.blotter_id = records.blotter_id
    LEFT JOIN source_documents ON source_documents.id = blotters.source_document_id
    WHERE records.id IN (%s)
'''

BLOTTER_RECORDS_SQL = '''
    SELECT blotter_id, id, cfs_number, date, time,
           COALESCE(incident_type, incident, '') AS incident_type,
           COALESCE(location, '') AS location,
           COALESCE(details, '') AS details,
           county
    FROM records
    WHERE blotter_id IN (%s)
    ORDER BY date, time, id
'''


def legacy_record_card(conn, detail, blotter_records):
    context = {
        'id': detail['post_id'] or detail['id'],
        'county': detail['county'],
        'incident_date': detail['incident_date'] or detail['date'],
        'summary': None,
        'source_type': detail['source_type'],
        'blotter_source_type': detail['blotter_source_type'],
        'source_sender': detail['source_sender'],
        'source_subject': detail['source_subject'],
        'source_received_at': detail['source_received_at'],
        'source_filename': detail['source_filename'],
        'blotter_filename': detail['blotter_filename'],
        'upload_date': detail['upload_date'],
        'source_document_id': detail['source_document_id'],
        'extraction_method': detail['extraction_method'],
        'extraction_warnings': detail['extraction_warnings'],
    }
    card = legacy_card(conn, context, blotter_records)
    if detail['post_title']:
        card['summary_method']['detail'] += f" Linked report: {detail['post_title']}."
    return card


def fingerprint(card):
    return json.dumps(card, sort_keys=True, default=str)


class ProvenanceBatchingTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix='mb-provenance-batching-', suffix='.db')
        os.close(fd)
        os.remove(self.db_path)  # let init_db create it cleanly (no backup copy)
        self.previous = (config.DB_PATH, init_db.DB_PATH, app_module.config.DB_PATH)
        config.DB_PATH = self.db_path
        init_db.DB_PATH = self.db_path
        app_module.config.DB_PATH = self.db_path
        app_module.app.config['TESTING'] = True

        init_db.init_database()
        init_db.migrate()

        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self._seq = 0
        self._seed()

    def tearDown(self) -> None:
        self.conn.close()
        config.DB_PATH, init_db.DB_PATH, app_module.config.DB_PATH = self.previous
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    # -- fixtures ---------------------------------------------------------
    def _add_blotter(self, records, *, with_job=False, retry=0, flagged=0, skipped=None,
                    county='Test County', source_type='imap_pdf'):
        self._seq += 1
        cur = self.conn.execute(
            'INSERT INTO blotters (filename, county, source_type) VALUES (?, ?, ?)',
            (f'blotter-{self._seq}.pdf', county, source_type),
        )
        blotter_id = cur.lastrowid
        document_id = None
        if with_job:
            self._seq += 1
            cur = self.conn.execute(
                '''INSERT INTO source_documents
                   (source_type, content_sha256, filename, extraction_method)
                   VALUES (?, ?, ?, ?)''',
                (source_type, f'sha-{self._seq}', f'src-{self._seq}.pdf', 'pdf'),
            )
            document_id = cur.lastrowid
            self.conn.execute('UPDATE blotters SET source_document_id = ? WHERE id = ?',
                              (document_id, blotter_id))
            cur = self.conn.execute(
                'INSERT INTO ingestion_jobs (source_document_id, status, retry_count) VALUES (?, ?, ?)',
                (document_id, 'completed', retry),
            )
            events = [
                ('normalize', 'completed', json.dumps({'duplicate_incidents_skipped': skipped})
                 if skipped is not None else '{}'),
                ('audit', 'completed', json.dumps({'flagged': flagged})),
                ('summary_method', 'completed',
                 json.dumps({'method': 'llm_generated', 'provider': 'openai'})),
            ]
            for stage, status, details in events:
                self.conn.execute(
                    '''INSERT INTO pipeline_events (ingestion_job_id, stage, status, details_json)
                       VALUES (?, ?, ?, ?)''',
                    (cur.lastrowid, stage, status, details),
                )
        for record in records:
            self.conn.execute(
                '''INSERT INTO records
                   (blotter_id, cfs_number, date, time, incident_type, location, details, county)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                (blotter_id, *record),
            )
        return blotter_id, document_id

    def _add_post(self, blotter_id, *, county='Test County', incident_date='01/15/26',
                  title='Test post', created_at='2026-03-01 00:00:00', summary='A test summary.'):
        cur = self.conn.execute(
            '''INSERT INTO posts
               (blotter_id, title, summary, county, incident_date, created_at, audit_status)
               VALUES (?, ?, ?, ?, ?, ?, 'clean')''',
            (blotter_id, title, summary, county, incident_date, created_at),
        )
        return cur.lastrowid

    def _seed(self) -> None:
        county = 'Test County'
        date = '01/15/26'

        # Twelve near-identical posts in one county/day: every card should name
        # the newest *other* post, and the 8-neighbour window must not drop it.
        self.group1 = []
        for i in range(1, 13):
            blotter_id, _ = self._add_blotter(
                [(f'CFS-{i:03d}', date, '10:00', 'THEATRE', 'MAIN ST', f'Details {i}', county)],
                with_job=(i % 4 == 0),
                retry=(2 if i == 3 else 0),
                flagged=(1 if i == 5 else 0),
                skipped=(3 if i == 6 else None),
            )
            self.group1.append(self._add_post(
                blotter_id, county=county, incident_date=date,
                title=f'Group1 post {i}', created_at=f'2026-03-01 00:00:{i:02d}',
            ))

        # Partial overlap, plus the edge cases.
        blotter_id, _ = self._add_blotter(
            [('CFS-900', date, '10:00', 'THEATRE', 'MAIN ST', 'Details 900', county)],
            with_job=True,
        )
        self.partial_post = self._add_post(blotter_id, county=county, incident_date=date,
                                          title='Group2 post', created_at='2026-03-02 00:00:00')

        blotter_id, _ = self._add_blotter(
            [('CFS-901', date, '10:00', 'THEATRE', 'SECOND ST', 'Details 901', county)],
        )
        self.partial_post_b = self._add_post(blotter_id, county=county, incident_date=date,
                                            title='Group2 post B', created_at='2026-03-02 01:00:00')

        blotter_id, _ = self._add_blotter([], with_job=True)
        self.no_records_post = self._add_post(blotter_id, county=county, incident_date=date,
                                             title='No records post', created_at='2026-03-02 02:00:00')

        blotter_id, _ = self._add_blotter(
            [('CFS-902', '', '', 'THEATRE', 'MAIN ST', 'No date details', county)],
            with_job=True,
        )
        self.no_date_post = self._add_post(blotter_id, county=county, incident_date=None,
                                          title='No incident date post', created_at='2026-03-02 03:00:00')

        blotter_id, _ = self._add_blotter(
            [('CFS-903', date, '10:00', 'THEATRE', 'MAIN ST', 'Details 903', 'Unknown')],
            with_job=True,
        )
        self.unknown_county_post = self._add_post(blotter_id, county='Unknown', incident_date=date,
                                                 title='Unknown county post', created_at='2026-03-02 04:00:00')

        # No source document at all: no ingestion job, no pipeline events.
        blotter_id, _ = self._add_blotter(
            [('CFS-910', date, '12:00', 'ASSAULT', 'LINE 3', 'No source doc', county)],
            with_job=False,
        )
        self.no_source_post = self._add_post(blotter_id, county=county, incident_date=date,
                                            title='No source document post',
                                            created_at='2026-03-03 00:00:00')

        # An orphan record (no post at all) for the ticker path.
        orphan_blotter, _ = self._add_blotter(
            [('CFS-950', date, '09:00', 'THEATRE', 'ORPHAN ST', 'Orphan record', county)],
            with_job=True,
        )
        cur = self.conn.execute(
            '''INSERT INTO posts (blotter_id, title, summary, county, incident_date, created_at, audit_status)
               VALUES (?, ?, ?, ?, ?, ?, 'clean')''',
            (orphan_blotter, 'Orphan post', 'x', county, date, '2026-03-04 00:00:00'),
        )
        orphan_post_id = cur.lastrowid
        self.orphan_record_id = self.conn.execute(
            'SELECT id FROM records WHERE cfs_number = ?', ('CFS-950',)
        ).fetchone()[0]
        self.conn.execute(
            'UPDATE records SET blotter_id = (SELECT blotter_id FROM posts WHERE id = ?) WHERE id = ?',
            (orphan_post_id, self.orphan_record_id),
        )
        unlinked_blotter, _ = self._add_blotter(
            [('CFS-952', date, '09:07', 'THEATRE', 'ORPHAN ST', 'No post at all', county)],
            with_job=True,
        )
        self.true_orphan_record_id = self.conn.execute(
            'SELECT id FROM records WHERE cfs_number = ?', ('CFS-952',)
        ).fetchone()[0]
        self.conn.commit()

        self.post_ids = self.group1 + [
            self.partial_post, self.partial_post_b, self.no_records_post,
            self.no_date_post, self.unknown_county_post, self.no_source_post,
        ]

    # -- helpers -----------------------------------------------------------
    def _post_rows(self, post_ids):
        placeholders = ','.join('?' for _ in post_ids)
        rows = self.conn.execute(POST_DETAILS_SQL % placeholders, post_ids).fetchall()
        return {int(row['id']): row for row in rows}

    def _record_rows(self, record_ids):
        placeholders = ','.join('?' for _ in record_ids)
        rows = self.conn.execute(RECORD_DETAILS_SQL % placeholders, record_ids).fetchall()
        return {int(row['id']): row for row in rows}

    def _new_post_card(self, post_id):
        row = self._post_rows([post_id])[post_id]
        entry = app_module._post_entry_from_row(row)
        ctx = app_module._load_provenance_context(self.conn, [entry])
        return app_module._provenance_card(
            entry,
            ctx['records_by_blotter'].get(int(entry['blotter_id']), []),
            ctx,
        )

    def _legacy_post_card(self, post_id):
        return legacy_card(self.conn, self._post_rows([post_id])[post_id],
                           self._blotter_records_for_post(post_id))

    def _blotter_records_for_post(self, post_id):
        row = self._post_rows([post_id])[post_id]
        return self._blotter_records(int(row['blotter_id']))

    def _blotter_records(self, blotter_id):
        return self.conn.execute(
            BLOTTER_RECORDS_SQL % '?', (int(blotter_id),)
        ).fetchall()

    # -- tests -------------------------------------------------------------
    def test_batched_cards_match_legacy_cards(self):
        mismatches = []
        for post_id in self.post_ids:
            old = legacy_card(self.conn, self._post_rows([post_id])[post_id],
                              self._blotter_records_for_post(post_id))
            new = self._new_post_card(post_id)
            if fingerprint(old) != fingerprint(new):
                mismatches.append(post_id)
                for key in sorted(set(old) | set(new)):
                    if old.get(key) != new.get(key):
                        print(f'  post {post_id} key {key}:\n   old={old.get(key)}\n   new={new.get(key)}')
        self.assertEqual(mismatches, [], 'batched cards differ from the per-post implementation')

        # The 12-post group must actually exercise the neighbour window: the
        # newest post has 11 peers but only the newest 8 are candidates, and
        # no card may name itself.
        newest = max(self.group1, key=lambda pid: self._post_rows([pid])[pid]['created_at'])
        newest_card = self._new_post_card(newest)
        self.assertNotEqual(newest_card['duplicate_checks'].get('matched_post_id'), newest)
        self.assertIn(newest_card['duplicate_checks']['label'], ('Low overlap', 'Potential overlap'))

    def test_batched_record_cards_match_legacy_cards(self):
        record_ids = [self.orphan_record_id, self.true_orphan_record_id]
        for post_id in self.post_ids[:6]:
            row = self._post_rows([post_id])[post_id]
            record_id = self.conn.execute(
                'SELECT id FROM records WHERE blotter_id = ? ORDER BY date, time, id DESC LIMIT 1',
                (int(row['blotter_id']),),
            ).fetchone()[0]
            record_ids.append(record_id)

        entries = self._record_rows(record_ids)
        enriched = {int(item['id']): item for item in app_module._annotate_recent_records(
            self.conn, [dict(id=record_id) for record_id in record_ids]
        )}
        self.assertEqual(len(enriched), len(record_ids))

        for record_id in record_ids:
            detail = entries[record_id]
            old = app_module._confidence_badge_meta(
                legacy_record_card(self.conn, detail, self._blotter_records(detail['blotter_id']))
            )
            new = enriched[record_id]['confidence_badge']
            self.assertEqual(fingerprint(old), fingerprint(new), f'record {record_id} card changed')

    def test_query_count_is_constant_in_batch_size(self):
        def statement_count(post_ids):
            conn = app_module.get_db()
            statements = []
            conn.set_trace_callback(statements.append)
            try:
                app_module._annotate_posts_with_confidence(conn, [dict(id=pid) for pid in post_ids])
            finally:
                conn.set_trace_callback(None)
                conn.close()
            return len(statements)

        small = self.post_ids[:3]
        large = self.post_ids[:12]
        small_count = statement_count(small)
        large_count = statement_count(large)
        # The old implementation ran ~11 statements per card; the batched path
        # should spend the same handful regardless of batch size.
        self.assertLessEqual(large_count, small_count + 2,
                            f'batch queries scaled: 3 posts={small_count}, 12 posts={large_count}')
        self.assertLess(large_count, 40, f'expected a handful of queries, got {large_count}')

    def test_homepage_annotation_matches_legacy_for_seed(self):
        posts = [dict(id=post_id) for post_id in self.post_ids]
        enriched = app_module._annotate_posts_with_confidence(self.conn, posts)
        by_id = {int(item['id']): item for item in enriched}
        for post_id in self.post_ids:
            old = app_module._confidence_badge_meta(
                legacy_card(self.conn, self._post_rows([post_id])[post_id],
                            self._blotter_records_for_post(post_id))
            )
            self.assertEqual(fingerprint(old), fingerprint(by_id[post_id]['confidence_badge']),
                             f'homepage annotation mismatch for post {post_id}')
    def test_card_cache_is_stable_and_invalidated_on_write(self):
        """The provenance card cache must not change values and must expire on write.

        Two passes over the same posts with no writes must produce identical
        badges (the second is served from the cache), and a commit that changes
        a source record must invalidate the entry and rebuild the card.
        """
        posts = [dict(id=post_id) for post_id in self.post_ids[:3]]

        def badges():
            return [
                json.dumps(item['confidence_badge'], sort_keys=True, default=str)
                for item in app_module._annotate_posts_with_confidence(self.conn, posts)
            ]

        first = badges()
        second = badges()
        self.assertEqual(first, second, 'cached badges differ from the fresh pass')

        blotter_id = int(self._post_rows([self.post_ids[0]])[self.post_ids[0]]['blotter_id'])
        row = self.conn.execute(
            "SELECT id FROM records WHERE blotter_id = ? AND COALESCE(location, '') != '' "
            'ORDER BY id LIMIT 1',
            (blotter_id,),
        ).fetchone()
        self.assertIsNotNone(row, 'fixture needs a record with a location to invalidate on')
        self.conn.execute('UPDATE records SET location = ? WHERE id = ?', ('', row['id']))
        self.conn.commit()

        third = badges()
        self.assertNotEqual(first, third, 'source write did not invalidate the provenance card cache')
        # The rebuilt value must still match the legacy implementation for the
        # edited post, not merely differ from the cache.
        edited = app_module._annotate_posts_with_confidence(
            self.conn, [dict(id=self.post_ids[0])]
        )[0]['confidence_badge']
        legacy = app_module._confidence_badge_meta(
            legacy_card(
                self.conn,
                self._post_rows([self.post_ids[0]])[self.post_ids[0]],
                self._blotter_records_for_post(self.post_ids[0]),
            )
        )
        self.assertEqual(fingerprint(legacy), fingerprint(edited))
