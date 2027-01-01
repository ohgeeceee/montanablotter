"""
Montana Blotter - Public browse, subscriber tools, and admin operations.
"""

import os
import sqlite3
import hashlib
import json
import copy
import csv
import io
import hmac
import secrets
import smtplib
import threading
import time as _time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from functools import wraps
from html import escape
from html.parser import HTMLParser
from queue import Full, Queue
from email.mime.text import MIMEText
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, send_from_directory, Response, session, abort, g, has_request_context, current_app
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from flask_bcrypt import Bcrypt
from werkzeug.utils import secure_filename
from datetime import datetime, timedelta, timezone
from core.agency_normalization import normalize_agency_identity
from services.blotter.auditor import get_pii_spans
from services.seo.jsonld import (
    dataset_ld,
    government_organization_ld,
    item_page_ld,
    news_article_ld,
)
import config
from services.api.auth import after_api_request
from blueprints.api import register_api_blueprint
from blueprints.auth import register_auth_blueprint
from blueprints.payments import register_payments_blueprint
from blueprints.black_friday import register_black_friday_blueprint
from blueprints.detention import register_detention_blueprint
from blueprints.datacenter import register_datacenter_blueprint
from blueprints.code_violations import register_code_violations_blueprint
from blueprints.license_sanctions import register_license_sanctions_blueprint
from blueprints.sex_offender import register_sex_offender_blueprint
from blueprints.public_salaries import register_public_salaries_blueprint
from blueprints.government_spending import register_government_spending_blueprint
from blueprints.crime_trends import register_crime_trends_blueprint
from blueprints.crime_database import register_crime_database_blueprint
from blueprints.case_lifecycles import register_case_lifecycles_blueprint
from blueprints.watchdog import register_watchdog_blueprint
from blueprints.api_lea import register_api_lea
from blueprints.lea_panel import register_lea_panel
from blueprints.lea_portal import register_lea_portal
from blueprints.lea_connect import register_lea_connect
from blueprints.recovery_ads import recovery_ads_bp
from blueprints.attorney_ads import attorney_ads_bp
from blueprints.attorney_checkout import attorney_checkout_bp
from blueprints.lawyer_ads import lawyer_ads_bp
from blueprints.bail_bond_ads import bail_bond_ads_bp
from blueprints.bail_bond_ads import (
    _normalize_bail_county,
    _bail_ad_checkout_ready,
    _bail_ad_public_packages,
    _bail_lead_routing_targets,
    _ensure_bail_consumer_lead_schema,
    _active_bail_ad_listings,
    _bail_county_sections,
    _bail_help_contact,
    _all_bail_counties,
    _bail_ad_public_placements,
)
from blueprints.threedhub import threedhub_bp
from blueprints.chat_agent import chat_agent_bp
from blueprints.sitemap import sitemap_bp
from services.court.tracker import (
    court_admin_context,
    court_case_detail,
    court_directory_context,
    court_hearing_feed_context,
    criminal_cases_context,
    ensure_court_tracker_schema,
)
from services.consumer.protection import (
    consumer_protection_context,
    ensure_consumer_source_schema,
    license_public_ready_clause,
    license_public_ready_condition,
)
from services.disposition.lookup import lookup_disposition
from db import connect_db, connect_page_views, get_db, is_lock_error, write_with_retry
from init_db import ensure_lawyer_ad_schema, ensure_treatment_center_schema
from services.alerts.engine import get_recent_alerts_for_user
from core.dedupe import incident_key_set
from core.record_dates import format_display_date
from core.record_times import format_display_time
from services.publishing.morning_briefing import (
    build_html as build_morning_briefing_html,
    get_posts_for_date as get_morning_briefing_posts,
    send_email as send_morning_briefing_email,
)
from services.publishing.front_page_photo import front_page_context
from services.persons.missing import (
    get_missing_person_by_slug,
    missing_person_detail_context,
    missing_person_homepage_context,
    missing_person_public_context,
)
from services.persons.warrants_public import (
    warrant_city_context,
    warrant_county_context,
    warrant_detail_context,
    warrant_homepage_context,
    warrant_public_context,
)
from services.meetings.public import (
    _effective_meeting_status_sql,
    ensure_public_meeting_schema,
    meeting_admin_context,
)
from facebook_publisher import (
    load_facebook_settings,
    mask_token,
    publish_queue_item,
    queue_post,
    queue_recent_posts,
    run_facebook_queue,
    save_facebook_settings,
)
from services.monetization.bondsman import register_bondsman_command_center
from services.monetization.paywall import preview_allowed, user_has_warrant_access
from services.agents.dashboard import register_agent_dashboard, build_agent_dashboard_payload

try:
    import stripe
except Exception:
    stripe = None

app = Flask(__name__)
app.secret_key = config.SECRET_KEY
BASE_URL = config.BASE_URL
SITEMAP_URL_LIMIT = 50000

# Drift sentinel: log the absolute path of app.py at import time. If we ever
# see nginx serving 5000 but the gunicorn process loaded a different app.py
# (e.g. someone started gunicorn by hand from another checkout), this line in
# logs/gunicorn.log will make it obvious. Written to stderr directly because
# Python's logging module is unconfigured by gunicorn's preload_app=True and
# the systemd unit captures stderr into logs/gunicorn.log.
import sys as _sys
print(
    f"[montanablotter.boot] app.py={__file__} cwd={os.getcwd()} "
    f"db={getattr(config, 'DB_PATH', '<unset>')}",
    file=_sys.stderr,
    flush=True,
)

# Server-side response cache for expensive read-only API endpoints.
from flask_caching import Cache
cache_config = {
    'CACHE_TYPE': config.CACHE_TYPE,
    'CACHE_DEFAULT_TIMEOUT': config.CACHE_DEFAULT_TIMEOUT,
}
if config.CACHE_REDIS_URL:
    cache_config['CACHE_REDIS_URL'] = config.CACHE_REDIS_URL
api_cache = Cache(app, config=cache_config)
WINTER_STORM_SUPPORT_BANNER_DEFAULTS = {
    'enabled': False,
    'label': 'Public Safety Alert',
    'headline': 'Help fund Montana winter storm coverage',
    'body': 'Support dispatch monitoring, county emergency follow-up, and fast public-records coverage during severe weather.',
    'donate_href': '/donate?source=winter_storm_banner&campaign=winter_storm',
    'donate_label': 'Support Coverage',
    'subscribe_href': '/subscribe?source=winter_storm_banner',
    'subscribe_label': 'Get Alerts',
}
app.config.update(
    SESSION_COOKIE_NAME=config.SESSION_COOKIE_NAME,
    SESSION_COOKIE_DOMAIN=(config.SESSION_COOKIE_DOMAIN or None),
    SESSION_COOKIE_HTTPONLY=config.SESSION_COOKIE_HTTPONLY,
    SESSION_COOKIE_SAMESITE=config.SESSION_COOKIE_SAMESITE,
    SESSION_COOKIE_SECURE=config.SESSION_COOKIE_SECURE,
)
if os.environ.get('PYTEST_CURRENT_TEST'):
    app.config.update(
        SESSION_COOKIE_DOMAIN=None,
        SESSION_COOKIE_SECURE=False,
    )


def _redact_public_pii(value):
    if value is None:
        return value
    text = str(value)
    spans = [
        span for span in get_pii_spans(text)
        if span.get('severity') in {'high', 'medium'}
    ]
    for span in reversed(spans):
        pii_type = str(span.get('pii_type') or 'pii').replace('_', ' ')
        text = text[:span['start']] + f'[redacted {pii_type}]' + text[span['end']:]
    return text


def _public_record_dict(row):
    data = dict(row)
    for key in ('location', 'details', 'officer'):
        if key in data:
            data[key] = _redact_public_pii(data[key])
    return data


def _public_log_dict(row):
    data = dict(row)
    for key in ('officer', 'entry'):
        if key in data:
            data[key] = _redact_public_pii(data[key])
    return data

OFFICIAL_SOURCE_COVERAGE = [
    {
        'agency': 'Whitefish Police Department',
        'category': 'covered',
        'source_type': 'whitefish_pdf',
        'source_url': 'https://www.cityofwhitefish.gov/688/Police-Blotter',
        'notes': 'Official posted blotter. Active ingester.',
        'stale_after_hours': 72,
    },
    {
        'agency': 'Bozeman Police Department',
        'category': 'covered',
        'source_type': 'bozeman_calls_for_service',
        'source_url': 'https://www.bozeman.net/departments/police/crime-information/police-call-logs/30-day-call-log',
        'notes': 'Official calls-for-service dashboard. Active ingester.',
        'stale_after_hours': 24,
    },
    {
        'agency': 'Bozeman Police Department',
        'category': 'covered',
        'source_type': 'bozeman_daily_case_reports',
        'source_url': 'https://bozeman.maps.arcgis.com/apps/dashboards/38247556995340e6b796a9e53c15ae1f',
        'notes': 'Official city-linked crime dashboard. Active ingester.',
        'stale_after_hours': 72,
    },
    {
        'agency': 'Missoula County public report feed',
        'category': 'covered',
        'source_type': 'missoula_public_report',
        'source_url': 'https://webapps.missoulacounty.us/dailypublicreport/',
        'notes': 'Official daily public report feed. Active ingester.',
        'stale_after_hours': 24,
    },
    {
        'agency': "Big Horn County Sheriff's Office",
        'category': 'candidate',
        'source_type': None,
        'source_url': 'https://www.bighorncountymt.gov/176/Sheriff',
        'notes': 'Official sheriff page links to CitizenRIMS, but public incident and case features are disabled.',
        'stale_after_hours': None,
    },
    {
        'agency': 'Billings Police Department',
        'category': 'candidate',
        'source_type': None,
        'source_url': 'https://billingsmt.gov/1773/Crime-Statistics',
        'notes': 'Official dashboard exists, but it appears stale rather than a current rolling feed.',
        'stale_after_hours': None,
    },
    {
        'agency': 'Great Falls Police Department',
        'category': 'candidate',
        'source_type': None,
        'source_url': 'https://greatfallsmt.net/police/welcome-gfpd-message-chief',
        'notes': 'Official site references statistics, but no qualifying public blotter or call-log page is confirmed.',
        'stale_after_hours': None,
    },
    {
        'agency': 'Helena Police Department',
        'category': 'no_source',
        'source_type': None,
        'source_url': 'https://www.helenamt.gov/Departments/Police-Department/Support-Services-Records',
        'notes': 'Records are available by request, but no posted public blotter or crime-log page was found.',
        'stale_after_hours': None,
    },
    {
        'agency': 'Kalispell Police Department',
        'category': 'no_source',
        'source_type': None,
        'source_url': 'https://www.kalispell.com/260/Police',
        'notes': 'No qualifying public blotter or call-log page found.',
        'stale_after_hours': None,
    },
    {
        'agency': 'Belgrade Police Department',
        'category': 'no_source',
        'source_type': None,
        'source_url': 'https://www.belgrademt.gov/158/Police',
        'notes': 'No qualifying public blotter or call-log page found.',
        'stale_after_hours': None,
    },
    {
        'agency': 'Laurel Police Department',
        'category': 'no_source',
        'source_type': None,
        'source_url': 'https://cityoflaurelmontana.com/police/custom-contact-page/police-contact-information',
        'notes': 'No qualifying public blotter or call-log page found.',
        'stale_after_hours': None,
    },
    {
        'agency': "Yellowstone County Sheriff's Office",
        'category': 'no_source',
        'source_type': None,
        'source_url': 'https://www.yellowstonecountymt.gov/Sheriff/',
        'notes': 'No qualifying public sheriff blotter or crime-log page found.',
        'stale_after_hours': None,
    },
    {
        'agency': "Cascade County Sheriff's Office",
        'category': 'no_source',
        'source_type': None,
        'source_url': 'https://www.cascadecountymt.gov/283/Sheriffs-Office',
        'notes': 'No qualifying public sheriff blotter or crime-log page found.',
        'stale_after_hours': None,
    },
    {
        'agency': "Flathead County Sheriff's Office",
        'category': 'no_source',
        'source_type': None,
        'source_url': 'https://flatheadcounty.gov/department-directory/sheriffs-office',
        'notes': 'No qualifying public sheriff blotter or crime-log page found.',
        'stale_after_hours': None,
    },
    {
        'agency': "Gallatin County Sheriff's Office",
        'category': 'no_source',
        'source_type': None,
        'source_url': 'https://www.gallatinmt.gov/patrol-division/links/crime-reporting',
        'notes': 'Reporting page only; no posted public blotter or call-log page was found.',
        'stale_after_hours': None,
    },
    {
        'agency': "Missoula County Sheriff's Office",
        'category': 'no_source',
        'source_type': None,
        'source_url': 'https://www.missoulacounty.gov/departments/sheriffs-office/',
        'notes': 'No separate posted sheriff blotter or crime-log page was found.',
        'stale_after_hours': None,
    },
]


def _slugify_key(value):
    import re as _re
    return _re.sub(r'[^a-z0-9]+', '-', (value or '').strip().lower()).strip('-')


def _parse_admin_timestamp(value):
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, IndexError):
        return None


def _format_admin_age(delta):
    hours = int(delta.total_seconds() // 3600)
    if hours < 24:
        return f'{hours}h ago'
    days = hours // 24
    return f'{days}d ago'


def _build_source_coverage_dashboard(conn):
    latest_rows = conn.execute(
        """
        SELECT sd.source_type,
               sd.source_received_at,
               ij.status,
               ij.finished_at
        FROM source_documents sd
        LEFT JOIN ingestion_jobs ij ON ij.source_document_id = sd.id
        INNER JOIN (
            SELECT source_type, MAX(id) AS max_id
            FROM source_documents
            GROUP BY source_type
        ) latest ON latest.max_id = sd.id
        """
    ).fetchall()
    latest_by_type = {row['source_type']: row for row in latest_rows}

    now = datetime.now(timezone.utc)
    items = []
    summary = {'covered': 0, 'live': 0, 'stale': 0, 'candidate': 0, 'no_source': 0}

    for item in OFFICIAL_SOURCE_COVERAGE:
        row = latest_by_type.get(item['source_type']) if item.get('source_type') else None
        latest_seen_at = _parse_admin_timestamp(row['source_received_at']) if row else None
        freshness = None
        freshness_tone = 'slate'
        if item['category'] == 'covered':
            summary['covered'] += 1
            if latest_seen_at is None:
                freshness = 'No ingest yet'
                freshness_tone = 'red'
                summary['stale'] += 1
            else:
                age = now - latest_seen_at
                freshness = _format_admin_age(age)
                if item['stale_after_hours'] is not None and age.total_seconds() > item['stale_after_hours'] * 3600:
                    freshness_tone = 'amber'
                    summary['stale'] += 1
                else:
                    freshness_tone = 'green'
                    summary['live'] += 1
        elif item['category'] == 'candidate':
            summary['candidate'] += 1
        else:
            summary['no_source'] += 1

        items.append({
            **item,
            'latest_seen_at': latest_seen_at.strftime('%Y-%m-%d %H:%M UTC') if latest_seen_at else None,
            'latest_job_status': row['status'] if row else None,
            'freshness': freshness,
            'freshness_tone': freshness_tone,
        })

    return {
        'summary': summary,
        'entries': items,
    }


def _humanize_source_type(source_type):
    if not source_type:
        return 'Unknown source'
    return source_type.replace('_', ' ').strip().title()


def _build_ingestion_health_dashboard(conn):
    source_coverage = _build_source_coverage_dashboard(conn)
    coverage_by_type = {
        item['source_type']: item
        for item in source_coverage['entries']
        if item.get('source_type')
    }
    internal_source_meta = {
        'imap_pdf': {
            'label': 'Email inbox PDF attachments',
            'notes': 'Attachments fetched by email worker and passed into the PDF parser pipeline.',
            'source_url': None,
            'stale_after_hours': None,
        },
        'imap_text': {
            'label': 'Email inbox text blotters',
            'notes': 'Plain-text blotters fetched from email and published through the text pipeline.',
            'source_url': None,
            'stale_after_hours': None,
        },
    }

    aggregate_rows = conn.execute(
        """
        SELECT
            sd.source_type,
            COUNT(*) AS document_count,
            COUNT(ij.id) AS job_count,
            SUM(CASE WHEN ij.status = 'published' THEN 1 ELSE 0 END) AS published_count,
            SUM(CASE WHEN ij.status = 'failed' THEN 1 ELSE 0 END) AS failed_count,
            SUM(CASE WHEN ij.status NOT IN ('published', 'failed', 'skipped') THEN 1 ELSE 0 END) AS active_count,
            MAX(COALESCE(sd.source_received_at, sd.created_at)) AS latest_received_at
        FROM source_documents sd
        LEFT JOIN ingestion_jobs ij ON ij.source_document_id = sd.id
        GROUP BY sd.source_type
        ORDER BY sd.source_type
        """
    ).fetchall()
    latest_rows = conn.execute(
        """
        SELECT
            sd.source_type,
            sd.id AS source_document_id,
            sd.filename,
            sd.source_subject,
            sd.source_received_at,
            ij.id AS job_id,
            ij.status,
            ij.retry_count,
            ij.last_error,
            ij.started_at,
            ij.finished_at,
            (
                SELECT pe.stage
                FROM pipeline_events pe
                WHERE pe.ingestion_job_id = ij.id
                ORDER BY pe.id DESC
                LIMIT 1
            ) AS latest_stage,
            (
                SELECT pe.status
                FROM pipeline_events pe
                WHERE pe.ingestion_job_id = ij.id
                ORDER BY pe.id DESC
                LIMIT 1
            ) AS latest_stage_status
        FROM source_documents sd
        LEFT JOIN ingestion_jobs ij ON ij.source_document_id = sd.id
        INNER JOIN (
            SELECT source_type, MAX(id) AS max_id
            FROM source_documents
            GROUP BY source_type
        ) latest ON latest.max_id = sd.id
        """
    ).fetchall()
    latest_by_type = {row['source_type']: row for row in latest_rows}

    jobs_24h = conn.execute(
        """
        SELECT COUNT(*)
        FROM ingestion_jobs
        WHERE COALESCE(finished_at, started_at) >= datetime('now', '-1 day')
        """
    ).fetchone()[0]
    failed_7d = conn.execute(
        """
        SELECT COUNT(*)
        FROM ingestion_jobs
        WHERE status = 'failed'
          AND COALESCE(finished_at, started_at) >= datetime('now', '-7 days')
        """
    ).fetchone()[0]
    published_24h = conn.execute(
        """
        SELECT COUNT(*)
        FROM ingestion_jobs
        WHERE status = 'published'
          AND COALESCE(finished_at, started_at) >= datetime('now', '-1 day')
        """
    ).fetchone()[0]
    stuck_rows = conn.execute(
        """
        SELECT
            ij.id,
            ij.status,
            ij.started_at,
            sd.source_type,
            sd.filename,
            sd.source_subject
        FROM ingestion_jobs ij
        JOIN source_documents sd ON sd.id = ij.source_document_id
        WHERE ij.status NOT IN ('published', 'failed', 'skipped')
          AND ij.finished_at IS NULL
          AND ij.started_at <= datetime('now', '-2 hours')
        ORDER BY ij.started_at ASC
        """
    ).fetchall()

    now = datetime.now(timezone.utc)
    source_rows = []
    stale_sources = 0
    failing_sources = 0
    healthy_sources = 0
    active_sources = 0

    for row in aggregate_rows:
        source_type = row['source_type']
        latest = latest_by_type.get(source_type)
        coverage_item = coverage_by_type.get(source_type)
        internal_meta = internal_source_meta.get(source_type, {})
        latest_received_dt = _parse_admin_timestamp(row['latest_received_at'])
        latest_started_dt = _parse_admin_timestamp(latest['started_at']) if latest else None
        stale_after_hours = (
            coverage_item['stale_after_hours']
            if coverage_item
            else internal_meta.get('stale_after_hours')
        )
        freshness = 'No source document'
        freshness_tone = 'slate'
        is_stale = False
        if latest_received_dt:
            age = now - latest_received_dt
            freshness = _format_admin_age(age)
            freshness_tone = 'green'
            if stale_after_hours is not None and age.total_seconds() > stale_after_hours * 3600:
                freshness_tone = 'amber'
                is_stale = True

        latest_status = latest['status'] if latest else None
        health_label = 'Healthy'
        health_tone = 'green'
        if latest_status == 'failed':
            health_label = 'Failing'
            health_tone = 'red'
            failing_sources += 1
        elif latest_status == 'skipped':
            health_label = 'Ignored'
            health_tone = 'slate'
        elif is_stale:
            health_label = 'Stale'
            health_tone = 'amber'
            stale_sources += 1
        elif row['active_count']:
            health_label = 'Active'
            health_tone = 'blue'
            active_sources += 1
        elif latest_status == 'published':
            healthy_sources += 1
        else:
            health_label = 'Unknown'
            health_tone = 'slate'

        if health_label == 'Healthy' and latest_status != 'published':
            health_label = 'Ready'
            health_tone = 'slate'

        display_name = (
            coverage_item['agency']
            if coverage_item
            else internal_meta.get('label', _humanize_source_type(source_type))
        )
        visibility = 'official' if coverage_item else 'internal'
        latest_activity_dt = _parse_admin_timestamp(latest['finished_at']) if latest and latest['finished_at'] else latest_started_dt
        source_rows.append({
            'source_type': source_type,
            'display_name': display_name,
            'visibility': visibility,
            'source_url': (coverage_item['source_url'] if coverage_item else internal_meta.get('source_url')),
            'notes': (coverage_item['notes'] if coverage_item else internal_meta.get('notes', 'No notes recorded.')),
            'document_count': row['document_count'] or 0,
            'job_count': row['job_count'] or 0,
            'published_count': row['published_count'] or 0,
            'failed_count': row['failed_count'] or 0,
            'active_count': row['active_count'] or 0,
            'latest_status': latest_status,
            'latest_stage': latest['latest_stage'] if latest else None,
            'latest_stage_status': latest['latest_stage_status'] if latest else None,
            'latest_error': latest['last_error'] if latest else None,
            'latest_document_name': (latest['filename'] or latest['source_subject']) if latest else None,
            'latest_received_at': latest_received_dt.strftime('%Y-%m-%d %H:%M UTC') if latest_received_dt else None,
            'latest_activity_at': latest_activity_dt.strftime('%Y-%m-%d %H:%M UTC') if latest_activity_dt else None,
            'freshness': freshness,
            'freshness_tone': freshness_tone,
            'health_label': health_label,
            'health_tone': health_tone,
        })

    def _source_sort_key(item):
        tone_rank = {'red': 0, 'amber': 1, 'blue': 2, 'green': 3, 'slate': 4}.get(item['health_tone'], 5)
        visibility_rank = 0 if item['visibility'] == 'official' else 1
        latest_activity = item['latest_activity_at'] or ''
        return (tone_rank, visibility_rank, latest_activity)

    source_rows.sort(key=_source_sort_key)

    official_rows = []
    for item in source_coverage['entries']:
        stats = next((row for row in source_rows if row['source_type'] == item.get('source_type')), None)
        official_rows.append({
            **item,
            'job_count': stats['job_count'] if stats else 0,
            'published_count': stats['published_count'] if stats else 0,
            'failed_count': stats['failed_count'] if stats else 0,
            'active_count': stats['active_count'] if stats else 0,
            'latest_stage': stats['latest_stage'] if stats else None,
            'latest_error': stats['latest_error'] if stats else None,
        })

    return {
        'summary': {
            'source_types': len(source_rows),
            'healthy_sources': healthy_sources,
            'stale_sources': stale_sources,
            'failing_sources': failing_sources,
            'active_sources': active_sources,
            'jobs_24h': jobs_24h or 0,
            'published_24h': published_24h or 0,
            'failed_7d': failed_7d or 0,
            'stuck_jobs': len(stuck_rows),
            'official_live': source_coverage['summary']['live'],
            'official_stale': source_coverage['summary']['stale'],
        },
        'official_sources': official_rows,
        'all_sources': source_rows,
        'stuck_jobs': [
            {
                'id': row['id'],
                'status': row['status'],
                'source_type': row['source_type'],
                'source_name': coverage_by_type[row['source_type']]['agency']
                if row['source_type'] in coverage_by_type
                else internal_source_meta.get(row['source_type'], {}).get('label', _humanize_source_type(row['source_type'])),
                'started_at': row['started_at'],
                'document_name': row['filename'] or row['source_subject'] or 'Untitled source document',
            }
            for row in stuck_rows
        ],
    }


COUNTY_DIRECTORY = {
    'beaverhead': {'name': 'Beaverhead', 'roster_url': 'https://beaverheadcountymt.gov/departments/sheriff/', 'phone': '406-683-3700', 'has_online_roster': True},
    'big-horn': {'name': 'Big Horn', 'roster_url': 'https://www.bighorncountymt.gov/239/Detention', 'phone': '406-665-9780', 'has_online_roster': True},
    'blaine': {'name': 'Blaine', 'roster_url': None, 'phone': '406-357-3260', 'has_online_roster': False},
    'broadwater': {'name': 'Broadwater', 'roster_url': 'https://www.broadwatercountysheriff.org/roster.php', 'phone': '406-266-3445', 'has_online_roster': True},
    'carbon': {'name': 'Carbon', 'roster_url': 'https://carbonmt.gov/sheriff/', 'phone': '406-446-1234', 'has_online_roster': True},
    'carter': {'name': 'Carter', 'roster_url': None, 'phone': '406-775-8741', 'has_online_roster': False, 'roster_note': 'No online roster. cartercountysheriff.us is Carter County, Oklahoma (Ardmore), not Carter County, Montana (Ekalaka).'},
    'cascade': {'name': 'Cascade', 'roster_url': 'https://www.cascadecountymt.gov/314/Inmate-Roster', 'phone': '406-454-6840', 'has_online_roster': True},
    'chouteau': {'name': 'Chouteau', 'roster_url': 'https://chouteaucountysheriff.com/', 'phone': '406-622-3660', 'has_online_roster': True},
    'custer': {'name': 'Custer', 'roster_url': 'https://custercountymt.gov/emergency-enforcement/sheriff/', 'phone': '406-874-3300', 'has_online_roster': True},
    'daniels': {'name': 'Daniels', 'roster_url': None, 'phone': '406-487-2691', 'has_online_roster': False},
    'dawson': {'name': 'Dawson', 'roster_url': 'https://www.dawsoncountymontana.com/sheriff', 'phone': '406-377-7600', 'has_online_roster': True},
    'deer-lodge': {'name': 'Deer Lodge', 'roster_url': 'https://www.adlc.us/DocumentCenter/View/248/Jail-Roster-08292025-PDF', 'phone': '406-563-5421', 'has_online_roster': True},
    'fallon': {'name': 'Fallon', 'roster_url': 'https://falloncountymt.gov/sheriff', 'phone': '406-778-2879', 'has_online_roster': True},
    'fergus': {'name': 'Fergus', 'roster_url': 'https://fergusmt.gov/detention-center-roster', 'phone': '406-535-3860', 'has_online_roster': True},
    'flathead': {'name': 'Flathead', 'roster_url': 'https://apps.flathead.mt.gov/jailroster/', 'phone': '406-758-5610', 'has_online_roster': True},
    'gallatin': {'name': 'Gallatin', 'roster_url': 'https://portal-mt-gallatin-so.centralsquarecloudgov.com/inmates', 'phone': '406-582-2100', 'has_online_roster': True},
    'garfield': {'name': 'Garfield', 'roster_url': None, 'phone': '406-557-2540', 'has_online_roster': False, 'roster_note': 'No online roster and no county jail. garcosheriff.com is Garfield County, Colorado (Glenwood Springs), not Garfield County, Montana (Jordan).'},
    'glacier': {'name': 'Glacier', 'roster_url': 'https://glaciercountymt.gov/category/jail-roster/', 'phone': '406-873-4600', 'has_online_roster': True},
    'golden-valley': {'name': 'Golden Valley', 'roster_url': None, 'phone': '406-568-2321', 'has_online_roster': False},
    'granite': {'name': 'Granite', 'roster_url': 'https://granitecountyjail.org/', 'phone': '406-859-3771', 'has_online_roster': True},
    'hill': {'name': 'Hill', 'roster_url': None, 'phone': '406-265-5481', 'has_online_roster': False},
    'jefferson': {'name': 'Jefferson', 'roster_url': 'https://jefferson-so-mt.zuercherportal.com/#/inmates', 'phone': '406-225-4075', 'has_online_roster': True},
    'judith-basin': {'name': 'Judith Basin', 'roster_url': None, 'phone': '406-535-3860', 'has_online_roster': False},
    'lake': {'name': 'Lake', 'roster_url': 'https://www.lakemt.gov/DocumentCenter/View/816/Jail_Roster-?bidId=', 'phone': '406-883-7301', 'has_online_roster': True},
    'lewis-and-clark': {'name': 'Lewis and Clark', 'roster_url': 'https://www.lccountymt.gov/Sheriff/Detention-Center', 'phone': '406-447-8270', 'has_online_roster': True},
    'liberty': {'name': 'Liberty', 'roster_url': None, 'phone': '406-759-5171', 'has_online_roster': False},
    'lincoln': {'name': 'Lincoln', 'roster_url': 'https://portal-mt-lincoln-so.centralsquarecloud.com/inmates', 'phone': '406-293-0242', 'has_online_roster': True},
    'madison': {'name': 'Madison', 'roster_url': None, 'phone': '406-843-5351', 'has_online_roster': False},
    'mccone': {'name': 'McCone', 'roster_url': None, 'phone': '406-485-3405', 'has_online_roster': False},
    'meagher': {'name': 'Meagher', 'roster_url': None, 'phone': '406-547-3397', 'has_online_roster': False},
    'mineral': {'name': 'Mineral', 'roster_url': 'https://co.mineral.mt.us/departments/sheriff/', 'phone': '406-822-3534', 'has_online_roster': True},
    'missoula': {'name': 'Missoula', 'roster_url': 'https://webapps.missoulacounty.us/jailroster/Inmates', 'phone': '406-258-4780', 'has_online_roster': True},
    'musselshell': {'name': 'Musselshell', 'roster_url': None, 'phone': '406-323-1122', 'has_online_roster': False},
    'park': {'name': 'Park', 'roster_url': 'https://www.parkcountymt.gov/Government-Departments/Sheriff-s-Office/Inmates-Housed/', 'phone': '406-222-4172', 'has_online_roster': True},
    'petroleum': {'name': 'Petroleum', 'roster_url': None, 'phone': '406-429-6551', 'has_online_roster': False},
    'phillips': {'name': 'Phillips', 'roster_url': None, 'phone': '406-654-2020', 'has_online_roster': False, 'roster_note': 'No online roster; the jail is a 72-hour holding facility. phillipscosheriff.com is Phillips County, Kansas (Phillipsburg), not Phillips County, Montana (Malta).'},
    'pondera': {'name': 'Pondera', 'roster_url': 'https://ponderacountyjail.org/inmate-search/', 'phone': '406-271-4100', 'has_online_roster': True},
    'powder-river': {'name': 'Powder River', 'roster_url': None, 'phone': '406-436-2260', 'has_online_roster': False},
    'powell': {'name': 'Powell', 'roster_url': 'https://www.powellcountymt.gov/sheriff/page/detention-facility', 'phone': '406-846-2711', 'has_online_roster': True},
    'prairie': {'name': 'Prairie', 'roster_url': None, 'phone': '406-635-5738', 'has_online_roster': False, 'roster_note': 'No online roster. myr2m.com/PrairieCoRoster is Prairie County, Arkansas (De Valls Bluff), not Prairie County, Montana (Terry).'},
    'ravalli': {'name': 'Ravalli', 'roster_url': 'https://ravallicounty.gov/239/Adult-Detention-Center', 'phone': '406-375-4060', 'has_online_roster': True},
    'richland': {'name': 'Richland', 'roster_url': None, 'phone': '406-433-2919', 'has_online_roster': False},
    'roosevelt': {'name': 'Roosevelt', 'roster_url': 'https://www.rooseveltcountymt.gov/sheriff-coroner/', 'phone': '406-653-6230', 'has_online_roster': True},
    'rosebud': {'name': 'Rosebud', 'roster_url': 'https://rosebudcountymt.gov/departments/sheriff/', 'phone': '406-346-2715', 'has_online_roster': True},
    'sanders': {'name': 'Sanders', 'roster_url': 'https://sanders-mt.publiclogs.com/', 'phone': '406-827-3584', 'has_online_roster': True},
    'sheridan': {'name': 'Sheridan', 'roster_url': None, 'phone': '406-765-1200', 'has_online_roster': False},
    'silver-bow': {'name': 'Silver Bow', 'roster_url': 'https://co.silverbow.mt.us/3274/Detention-Center', 'phone': '406-497-1120', 'has_online_roster': True},
    'stillwater': {'name': 'Stillwater', 'roster_url': None, 'phone': '406-322-5326', 'has_online_roster': False},
    'sweet-grass': {'name': 'Sweet Grass', 'roster_url': None, 'phone': '406-932-5143', 'has_online_roster': False},
    'teton': {'name': 'Teton', 'roster_url': None, 'phone': '406-466-5781', 'has_online_roster': False},
    'toole': {'name': 'Toole', 'roster_url': None, 'phone': '406-434-5585', 'has_online_roster': False},
    'treasure': {'name': 'Treasure', 'roster_url': None, 'phone': '406-342-5211', 'has_online_roster': False},
    'valley': {'name': 'Valley', 'roster_url': 'https://www.valleycountymt.gov/1288/Jail-Roster', 'phone': '406-228-9355', 'has_online_roster': True},
    'wheatland': {'name': 'Wheatland', 'roster_url': 'https://wheatlandcomt.gov/departments/sheriffs-office/', 'phone': '406-632-4311', 'has_online_roster': True},
    'wibaux': {'name': 'Wibaux', 'roster_url': None, 'phone': '406-796-2415', 'has_online_roster': False},
    'yellowstone': {'name': 'Yellowstone', 'roster_url': 'https://www.yellowstonecountymt.gov/sheriff/detention/dcsearch.asp', 'phone': '406-256-2929', 'has_online_roster': True},
}

MAJOR_JAIL_BOOKING_COUNTIES = (
    'yellowstone',
    'missoula',
    'gallatin',
    'flathead',
    'hill',        # Havre Police Department daily roster
    'jefferson',   # ADDED: visible on /jail-bookings page
    'sanders',     # ADDED: visible on /jail-bookings page
)
JAIL_BOOKING_STATUS_LABELS = {
    'current': 'Current',
    'released': 'Released',
    'transferred': 'Transferred',
    'archived': 'Archived',
}

NEW_CITY_SLUGS = (
    'laurel',
    'hardin',
    'belgrade',
    'manhattan',
    'whitefish',
    'columbia-falls',
    'east-helena',
    'anaconda',
    'red-lodge',
    'livingston',
)

PATTERN_DEFINITIONS = {
    'dui-activity': {
        'slug': 'dui-activity',
        'label': 'DUI Activity',
        'short_label': 'DUI',
        'hero_label': 'Montana DUI Pattern Page',
        'description': 'Track DUI-related incident activity, repeat locations, and recent public records tied to impaired driving enforcement.',
        'title_statewide': 'Montana DUI Activity and Arrest Records',
        'title_county': '{county} County DUI Activity and Arrest Records',
        'meta_statewide': 'Track Montana DUI activity, impaired-driving arrests, and related blotter records with county-level entry pages and recent linked incidents.',
        'meta_county': 'Track DUI activity in {county} County with recent records, arrest-related coverage, and direct links into county-level Montana public safety pages.',
        'intro': 'These pages surface DUI-related public records so readers can quickly move from a broad pattern into the exact county records behind it.',
        'terms': ['dui', 'driving under the influence', 'impaired driving'],
        'search_targets': ['dui arrests', 'dui blotter', 'impaired driving reports', 'dui activity'],
        'source_note': 'These pages group visible DUI-related public records into a cleaner archive so readers can skip broad county feeds and move directly into impaired-driving activity.',
        'faq_name': 'What does the DUI activity page track?',
        'faq_answer': 'It tracks visible Montana Blotter records that reference DUI or driving-under-the-influence activity in the indexed archive.',
    },
    'warrant-related-arrests': {
        'slug': 'warrant-related-arrests',
        'label': 'Warrant-Related Arrests',
        'short_label': 'Warrants',
        'hero_label': 'Montana Warrant Pattern Page',
        'description': 'Find recent records that reference warrant service, warrant arrests, or active warrant activity in county-level public records.',
        'title_statewide': 'Montana Warrant-Related Arrests and Records',
        'title_county': '{county} County Warrant-Related Arrests and Records',
        'meta_statewide': 'Browse Montana warrant-related arrest records with top counties, recent entries, and direct links into county warrant, jail, and arrest resources.',
        'meta_county': 'Browse warrant-related arrests in {county} County with recent records, county warrant resources, and linked public safety coverage.',
        'intro': 'These pages are built for readers who want a narrower path into warrant-linked activity than a general arrest log provides.',
        'terms': ['warrant', 'warrant arrest', 'arrest warrant', 'bench warrant', 'served warrant'],
        'search_targets': ['warrant arrests', 'bench warrant arrests', 'served warrant records', 'warrant-related arrests'],
        'source_note': 'This pattern page is a bridge between arrest coverage and official warrant resources. It highlights visible records that mention warrant activity but does not replace a county warrant list or court search.',
        'faq_name': 'Does a warrant-related arrest page replace the official warrant list?',
        'faq_answer': 'No. It summarizes visible public records that mention warrant activity. Official county warrant lists and court records remain the final source.',
    },
    'domestic-disturbance': {
        'slug': 'domestic-disturbance',
        'label': 'Domestic Disturbance',
        'short_label': 'Domestic',
        'hero_label': 'Montana Domestic Disturbance Pattern Page',
        'description': 'Follow domestic disturbance and partner-or-family-violence related records across Montana counties and local archives.',
        'title_statewide': 'Montana Domestic Disturbance Activity and Records',
        'title_county': '{county} County Domestic Disturbance Activity and Records',
        'meta_statewide': 'Track domestic disturbance-related public records in Montana with top counties, recent entries, and linked county archive pages.',
        'meta_county': 'Track domestic disturbance activity in {county} County with recent records, related reports, and direct links into county-level archives.',
        'intro': 'These pages group domestic-disturbance-related records into a dedicated local archive for readers following recurring family or household call patterns.',
        'terms': ['domestic', 'domestic violence', 'partner/family', 'partner family', 'family member assault', 'pfma'],
        'search_targets': ['domestic disturbance reports', 'domestic violence blotter', 'pfma records', 'family disturbance calls'],
        'source_note': 'These pages cluster domestic-disturbance-related records into a narrower archive view so users can find family-violence and household-disturbance references without searching every county page manually.',
        'faq_name': 'What counts as domestic disturbance activity here?',
        'faq_answer': 'It includes visible records that reference domestic disturbances, domestic violence, partner or family-related assault language, or PFMA-related terminology in the indexed archive.',
    },
    'theft-and-burglary': {
        'slug': 'theft-and-burglary',
        'label': 'Theft & Burglary',
        'short_label': 'Theft',
        'hero_label': 'Montana Theft & Burglary Pattern Page',
        'description': 'Browse theft, burglary, and shoplifting-related public records from Montana law enforcement agencies.',
        'title_statewide': 'Montana Theft and Burglary Records',
        'title_county': '{county} County Theft and Burglary Records',
        'meta_statewide': 'Browse Montana theft and burglary public records with top counties, recent entries, and direct links into county-level property crime archives.',
        'meta_county': 'Browse theft and burglary records in {county} County with recent incidents, related coverage, and links to county-level Montana public safety pages.',
        'intro': 'These pages collect theft, burglary, and property-crime-related records into a focused archive for readers tracking property crime trends across Montana counties.',
        'terms': ['theft', 'burglary', 'shoplifting', 'robbery', 'larceny', 'stolen', 'burglary of a vehicle'],
        'search_targets': ['theft arrests', 'burglary reports', 'shoplifting blotter', 'property crime records', 'robbery blotter'],
        'source_note': 'These pages surface property-crime-related records from the indexed archive. They do not replace official court records or law enforcement case files.',
        'faq_name': 'What types of property crimes appear on this page?',
        'faq_answer': 'It includes visible records referencing theft, burglary, shoplifting, robbery, larceny, or vehicle burglary in the indexed archive.',
    },
    'drug-charges': {
        'slug': 'drug-charges',
        'label': 'Drug Charges',
        'short_label': 'Drugs',
        'hero_label': 'Montana Drug Charges Pattern Page',
        'description': 'Track drug possession, distribution, and paraphernalia-related enforcement records across Montana counties.',
        'title_statewide': 'Montana Drug Charge Records and Enforcement Activity',
        'title_county': '{county} County Drug Charge Records and Enforcement Activity',
        'meta_statewide': 'Track Montana drug charge records including possession, distribution, and paraphernalia cases with county-level pages and recent linked incidents.',
        'meta_county': 'Track drug charge records in {county} County with recent incidents, enforcement activity, and direct links into county-level Montana public safety archives.',
        'intro': 'These pages group drug-related enforcement records into a focused archive so readers can follow controlled-substance activity without searching the full county blotter.',
        'terms': ['drug', 'possession', 'controlled substance', 'paraphernalia', 'meth', 'methamphetamine', 'heroin', 'fentanyl', 'marijuana', 'distribution of'],
        'search_targets': ['drug arrests', 'drug possession blotter', 'controlled substance records', 'drug enforcement activity'],
        'source_note': 'These pages index drug-related records visible in the public archive. Charges are not convictions and records reflect law enforcement activity only.',
        'faq_name': 'What drug-related records appear on this page?',
        'faq_answer': 'It includes visible records referencing drug possession, controlled substances, paraphernalia, or distribution-related charges in the indexed archive.',
    },
    'weapons-charges': {
        'slug': 'weapons-charges',
        'label': 'Weapons Charges',
        'short_label': 'Weapons',
        'hero_label': 'Montana Weapons Charges Pattern Page',
        'description': 'Find weapons-related enforcement records including unlawful possession, carry violations, and firearm-related incidents across Montana.',
        'title_statewide': 'Montana Weapons Charge Records and Firearm Incidents',
        'title_county': '{county} County Weapons Charge Records and Firearm Incidents',
        'meta_statewide': 'Browse Montana weapons charge records including firearm possession, unlawful carry, and weapons-related incidents with county archive pages.',
        'meta_county': 'Browse weapons charge records in {county} County with recent incidents, firearm-related activity, and links to county-level Montana public safety pages.',
        'intro': 'These pages bring together weapons-related enforcement records from across Montana, making it easier to track firearm and weapons charge activity at the county level.',
        'terms': ['weapon', 'firearm', 'unlawful possession of a weapon', 'carrying concealed', 'felon in possession', 'gun', 'rifle', 'shotgun', 'knife'],
        'search_targets': ['weapons charges', 'firearm arrests', 'unlawful weapon possession', 'gun charges blotter'],
        'source_note': 'These pages index weapons-related records visible in the public archive. Charges are not convictions and records reflect law enforcement activity only.',
        'faq_name': 'What weapons records appear on this page?',
        'faq_answer': 'It includes visible records referencing weapons charges, firearm possession, unlawful carry, or weapons-related incidents in the indexed archive.',
    },
    'assault': {
        'slug': 'assault',
        'label': 'Assault',
        'short_label': 'Assault',
        'hero_label': 'Montana Assault Pattern Page',
        'description': 'Track assault and battery-related public records from Montana law enforcement agencies and county blotters.',
        'title_statewide': 'Montana Assault Records and Incident Activity',
        'title_county': '{county} County Assault Records and Incident Activity',
        'meta_statewide': 'Track Montana assault records including simple assault, aggravated assault, and battery incidents with county-level pages and recent linked blotter entries.',
        'meta_county': 'Track assault records in {county} County with recent incidents, related blotter entries, and direct links to county-level Montana public safety archives.',
        'intro': 'These pages collect assault-related records into a focused archive so readers can follow violent-incident trends without searching the full county blotter feed.',
        'terms': ['assault', 'battery', 'aggravated assault', 'simple assault', 'strangulation', 'intimidation'],
        'search_targets': ['assault arrests', 'assault blotter', 'aggravated assault records', 'battery charges Montana'],
        'source_note': 'These pages index assault-related records visible in the public archive. Charges are not convictions and records reflect law enforcement activity only.',
        'faq_name': 'What assault records appear on this page?',
        'faq_answer': 'It includes visible records referencing assault, battery, aggravated assault, or related violent-incident charges in the indexed archive.',
    },
    'traffic-violations': {
        'slug': 'traffic-violations',
        'label': 'Traffic Violations',
        'short_label': 'Traffic',
        'hero_label': 'Montana Traffic Violations Pattern Page',
        'description': 'Follow traffic stop, reckless driving, and moving violation records from Montana law enforcement agencies.',
        'title_statewide': 'Montana Traffic Violation Records and Enforcement Activity',
        'title_county': '{county} County Traffic Violation Records and Enforcement Activity',
        'meta_statewide': 'Browse Montana traffic violation records including reckless driving, speeding, and suspended license cases with county pages and recent blotter entries.',
        'meta_county': 'Browse traffic violation records in {county} County with recent incidents, enforcement activity, and links to county-level Montana public safety archives.',
        'intro': 'These pages group traffic-enforcement records into a focused archive for readers following road safety and traffic stop activity across Montana counties.',
        'terms': ['reckless driving', 'reckless endangerment', 'speeding', 'suspended license', 'no insurance', 'traffic stop', 'careless driving', 'hit and run', 'fleeing'],
        'search_targets': ['reckless driving blotter', 'traffic violation records', 'suspended license arrests', 'traffic stop activity Montana'],
        'source_note': 'These pages surface traffic-enforcement records from the indexed archive. They do not replace official court records or DMV data.',
        'faq_name': 'What traffic records appear on this page?',
        'faq_answer': 'It includes visible records referencing reckless driving, speeding, suspended license, hit and run, or other traffic enforcement activity in the indexed archive.',
    },
}

# Database migrations are handled by maintenance and test setup.
# Running them during web startup can block gunicorn worker boot on SQLite
# lock contention and surface as a 502 behind nginx.
if os.getenv('MB_RUN_STARTUP_MIGRATIONS', '').strip().lower() in {'1', 'true', 'yes', 'on'}:
    from init_db import migrate as _migrate

    try:
        _migrate()
    except Exception as exc:
        print(f"⚠️ Startup migration failed: {exc}", flush=True)
bcrypt = Bcrypt(app)
login_manager = LoginManager(app)
login_manager.login_view = 'admin.admin_login'

from utils.auth_constants import (  # moved to utils/auth_constants.py
    ADMIN_ACCESS_ROLES,
    ADMIN_MANAGEMENT_ROLES,
    EMAIL_OPS_SEND_ROLES,
    OPERATIONS_ROLES,
    CONTENT_REVIEW_ROLES,
    AUDIENCE_MANAGEMENT_ROLES,
    ROLE_LABELS,
)
APP_SETTING_SPECS = {
    'admin_login_max_attempts': {
        'label': 'Max failed logins',
        'type': 'int',
        'section': 'authentication',
        'default': config.ADMIN_LOGIN_MAX_ATTEMPTS,
        'min': 1,
        'max': 20,
        'help': 'How many failed login attempts are allowed before a lockout starts.',
    },
    'admin_login_window_minutes': {
        'label': 'Failure window (minutes)',
        'type': 'int',
        'section': 'authentication',
        'default': config.ADMIN_LOGIN_WINDOW_MINUTES,
        'min': 1,
        'max': 240,
        'help': 'How far back failed login attempts are counted.',
    },
    'admin_login_lockout_minutes': {
        'label': 'Lockout length (minutes)',
        'type': 'int',
        'section': 'authentication',
        'default': config.ADMIN_LOGIN_LOCKOUT_MINUTES,
        'min': 1,
        'max': 240,
        'help': 'How long a locked-out admin must wait before trying again.',
    },
    'max_upload_mb': {
        'label': 'Max upload size (MB)',
        'type': 'int',
        'section': 'ingestion',
        'default': config.MAX_UPLOAD_MB,
        'min': 1,
        'max': 100,
        'help': 'Maximum accepted file size for manual admin uploads.',
    },
    'ingest_alert_repeat_hours': {
        'label': 'Alert reminder interval (hours)',
        'type': 'int',
        'section': 'ingestion',
        'default': config.INGEST_ALERT_REPEAT_HOURS,
        'min': 1,
        'max': 168,
        'help': 'How often unresolved ingestion alerts should repeat.',
    },
    'donations_enabled': {
        'label': 'Enable public donations',
        'type': 'bool',
        'section': 'revenue',
        'default': bool(config.DONATIONS_ENABLED),
        'help': 'Controls whether the public donation flow is available.',
    },
    'winter_storm_banner_enabled': {
        'label': 'Enable winter storm banner',
        'type': 'bool',
        'section': 'revenue',
        'default': bool(WINTER_STORM_SUPPORT_BANNER_DEFAULTS['enabled']),
        'help': 'Controls whether the storm support strip appears beside the official banner.',
    },
    'winter_storm_banner_headline': {
        'label': 'Storm banner headline',
        'type': 'text',
        'section': 'revenue',
        'default': WINTER_STORM_SUPPORT_BANNER_DEFAULTS['headline'],
        'max_length': 140,
        'help': 'Short top-line message shown in the storm support strip.',
    },
    'winter_storm_banner_body': {
        'label': 'Storm banner detail copy',
        'type': 'text',
        'section': 'revenue',
        'default': WINTER_STORM_SUPPORT_BANNER_DEFAULTS['body'],
        'max_length': 280,
        'help': 'Expanded explanation shown when visitors open the official banner detail.',
    },
}

# File upload configuration
ALLOWED_EXTENSIONS = {'pdf'}
app.config['UPLOAD_FOLDER'] = config.UPLOAD_DIR
app.config['MAX_CONTENT_LENGTH'] = config.MAX_UPLOAD_MB * 1024 * 1024

_ADMIN_CSRF_METHODS = {'POST', 'PUT', 'PATCH', 'DELETE'}
_CSRF_PROTECTED_PATHS = (
    '/advertise/lawyers/checkout',
    '/advertise/recovery/checkout',
    '/advertise/bail-bonds/checkout',
    '/checkout/warrant-access',
    '/checkout/plus',
    '/checkout/pro',
    '/lawyer-control-panel/',
)
_SAFE_URL_SCHEMES = {'http', 'https', 'mailto', 'tel'}
_ALLOWED_MARKDOWN_TAGS = {
    'a', 'p', 'br', 'hr',
    'strong', 'em', 'blockquote',
    'ul', 'ol', 'li',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
    'code', 'pre',
}
_ALLOWED_MARKDOWN_ATTRS = {
    'a': {'href', 'title', 'target', 'rel'},
    'code': {'class'},
    'pre': {'class'},
}


def _csrf_token():
    token = session.get('_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token
    return token


class _SafeHTMLSanitizer(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.parts = []

    def _append_start_tag(self, tag: str, attrs):
        allowed = _ALLOWED_MARKDOWN_ATTRS.get(tag, set())
        cleaned = {}
        for key, value in attrs:
            if key not in allowed or value is None:
                continue
            attr_val = value.strip()
            if key == 'href':
                parsed = urlparse(attr_val)
                scheme = parsed.scheme.lower()
                if scheme and scheme not in _SAFE_URL_SCHEMES:
                    continue
                if attr_val.lower().startswith(('javascript:', 'data:', 'vbscript:')):
                    continue
            if key == 'target' and attr_val not in {'_blank', '_self'}:
                continue
            cleaned[key] = attr_val

        if tag == 'a' and cleaned.get('target') == '_blank':
            rel_tokens = set((cleaned.get('rel') or '').split())
            rel_tokens.update({'noopener', 'noreferrer'})
            cleaned['rel'] = ' '.join(sorted(rel_tokens))

        attrs_html = ''.join(
            f' {name}="{escape(val, quote=True)}"'
            for name, val in cleaned.items()
        )
        self.parts.append(f'<{tag}{attrs_html}>')

    def handle_starttag(self, tag, attrs):
        if tag in _ALLOWED_MARKDOWN_TAGS:
            self._append_start_tag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in _ALLOWED_MARKDOWN_TAGS and tag != 'br' and tag != 'hr':
            self.parts.append(f'</{tag}>')

    def handle_data(self, data):
        self.parts.append(escape(data))

    def handle_entityref(self, name):
        self.parts.append(f'&{name};')

    def handle_charref(self, name):
        self.parts.append(f'&#{name};')

    def get_html(self):
        return ''.join(self.parts)


def _sanitize_html(html_text: str) -> str:
    sanitizer = _SafeHTMLSanitizer()
    sanitizer.feed(html_text or '')
    sanitizer.close()
    return sanitizer.get_html()


@app.before_request
def enforce_billing_csrf():
    """Reject POSTs to advertising-checkout and advertiser-control-panel routes without a valid CSRF token.

    These endpoints are anonymous (no admin login required), so they sit
    outside the admin CSRF guard. They all either create a paid Stripe
    checkout session or mutate an advertiser's listing. Both need the same
    same-origin protection that admin forms already get.
    """
    if request.method not in _ADMIN_CSRF_METHODS:
        return
    if not any(request.path == prefix or request.path.startswith(prefix) for prefix in _CSRF_PROTECTED_PATHS):
        return

    session_token = session.get('_csrf_token')
    submitted_token = request.form.get('csrf_token') or request.headers.get('X-CSRF-Token')
    if not session_token or not submitted_token or not hmac.compare_digest(session_token, submitted_token):
        # These endpoints are programmatic checkout / control-panel mutations.
        # Return 400 with a machine-readable error so a real browser shows the
        # flash and an attacker hitting it from another site gets nothing
        # useful.
        if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'ok': False, 'error': 'csrf_validation_failed'}), 400

        flash('Security token validation failed. Refresh the page and try again.', 'error')
        if request.referrer and request.referrer.startswith(request.host_url):
            return redirect(request.referrer), 400
        if request.path.startswith('/lawyer-control-panel/'):
            return redirect(url_for('lawyer_ads.lawyers_directory')), 400
        # Default: send the buyer back to the listing package page.
        return redirect(url_for('lawyer_ads.advertise_lawyers')), 400


@app.before_request
def enforce_admin_csrf():
    if request.method not in _ADMIN_CSRF_METHODS:
        return
    if not request.path.startswith('/admin'):
        return
    if (
        request.path == '/admin/api/mission-control/heartbeat'
        and (request.headers.get('X-Internal-Mission-Control') or '').strip() == 'local'
    ):
        return

    session_token = session.get('_csrf_token')
    submitted_token = request.form.get('csrf_token') or request.headers.get('X-CSRF-Token')
    if not session_token or not submitted_token or not hmac.compare_digest(session_token, submitted_token):
        wants_json = bool(
            request.is_json
            or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            or request.accept_mimetypes.best == 'application/json'
        )
        if wants_json:
            return jsonify({'ok': False, 'error': 'csrf_validation_failed'}), 400

        flash('Security token validation failed. Refresh the page and try again.', 'error')
        if current_user.is_authenticated:
            return redirect(request.referrer or url_for('admin.admin_dashboard'))
        return redirect(url_for('admin.admin_login'))


@app.before_request
def enforce_admin_access():
    if not request.path.startswith('/admin'):
        return
    if request.path == '/admin/login':
        return
    if not current_user.is_authenticated:
        if request.path.startswith('/admin/api/'):
            return jsonify({'ok': False, 'error': 'authentication_required'}), 401
        return
    if getattr(current_user, 'can_access_admin', False):
        return

    logout_user()
    session.clear()
    flash('Your account is not authorized for the admin panel.', 'error')
    return redirect(url_for('admin.admin_login'))


@app.before_request
def enforce_maintenance_mode():
    """Public maintenance window with a hard expiry (set in /admin/system/site).

    Admin, API, static, auth, and health routes stay reachable so the site can
    be brought back up without shell access. The window auto-expires at the
    stored end time; if no end time exists it self-closes after 24 hours.
    """
    if request.method not in ('GET', 'HEAD'):
        return None
    path = request.path or '/'
    if path.startswith(('/static/', '/admin/', '/api/', '/health', '/login', '/status', '/webhooks/', '/register', '/signup', '/logout')):
        return None
    try:
        from blueprints.admin import site_controls

        if not site_controls.maintenance_window_active():
            return None
    except Exception:  # noqa: BLE001 — never take the site down over a settings error
        current_app.logger.exception('maintenance check failed')
        return None

    if current_user.is_authenticated and getattr(current_user, 'can_access_admin', False):
        return None

    response = current_app.make_response(render_template('maintenance.html', retry_after=300))
    response.status_code = 503
    response.headers['Retry-After'] = '300'
    response.headers['Cache-Control'] = 'no-store'
    return response


# Paths that anonymous visitors may access even when the sign-in wall is on.
# Sign-in wall policy: keep every public data surface open — listings, search
# pages, and detail pages — along with the machine consumers (feeds, service
# workers, sitemaps, robots) that cannot authenticate. Warrant content stays
# gated: /wanted routes bypass this wall only to reach their own subscribe
# flow, and account/dashboard/commercial pages remain behind login.
_SIGNIN_WALL_EXEMPT_PREFIXES = (
    # Machine consumers & crawlers (cannot log in)
    '/sitemap-',
    '/static/',
    # Auth flows
    '/login',
    '/register',
    '/signup',
    '/logout',
    '/forgot-password',
    '/reset-password',
    # Infra & ops
    '/api/',
    '/admin/',
    '/status',  # public system-status page (mirrors garageroute.com/status)
    '/health',
    '/ping',
    '/webhooks/',
    # Editorial pages
    '/post',
    '/post/',
    '/blog/',
    '/learn/',
    '/guides/',
    '/laws/',
    # Public signup flows — must never sit behind the sign-in wall. These are
    # the top-of-funnel CTAs (18 links point at /subscribe) and blocking them
    # made every anonymous visitor bounce to /login before they could sign up.
    '/subscribe',
    '/newsletter',
    '/alerts/subscribe',
    '/alerts/verify/',
    '/alerts/unsubscribe/',
    # Record listings & detail pages. Organic search is the main acquisition
    # channel for a public-records site, and a login page cannot be indexed.
    # Paid depth (charges, warrant detail, salaries, the API) stays gated.
    '/blotter',
    '/county',  # county blotter listing
    '/city/',
    '/incident/',
    '/record/',
    '/court-case/',
    '/court-wire',
    '/case-journeys/',
    '/charge/',
    '/charges/',
    '/person/',
    '/people',
    '/patterns/',
    '/annual-roundups/',
    '/missing-persons',
    '/sex-offender-updates',
    '/jail-bookings',
    '/jail-wire',
    '/booking/',
    '/jail-rosters',
    '/arrests',
    '/fwp-violations',
    '/code-violations/',
    '/property/',
    '/license-sanctions/',
    '/consumer-protection',
    '/data-sources',
    '/daily-brief',
    '/employee/',
    '/government-spending',
    '/datacenter/',
    '/datasets/',
    '/embed/',
    # Already-open commercial funnels
    '/supporter/',
    '/donate/',
    '/checkout/',
    '/advertise/',
    '/jail-bookings/',
    '/jail-rosters/',
    '/bail-bonds',
    '/bail-bonds/',
    '/lawyers',
    '/lawyers/',
    '/advertise/lawyers/',  # checkout, success, cancel, intake, control panel
    '/lawyer-control-panel/',  # token-gated, noindex; reach stays open when wall is on
    # Warrants bypass the general wall only to reach the paid subscribe flow
    '/wanted',
    '/wanted/',
    '/wanted/subscribe',
    '/wanted/notify-when-cleared',
    '/remove-my-name',
    '/remove-my-name/',
    '/arrests/',
    '/county/',
    '/landing/',  # campaign landing pages are anonymous entry points
    # Public index / search surface
    '/crime-map',
    '/safety-scorecards',
    '/crime-trends',
    '/montana-observatory',
    '/pro',
    '/business',
    '/referral',
    # Public humor feed, read-only + PII-scrubbed
    '/funniest',
    '/funniest.json',
    '/carousel',  # unlinked preview page, noindex
)
_SIGNIN_WALL_EXEMPT_EXACT = {
    '/',
    # Machine consumers & crawlers (cannot log in)
    '/favicon.ico',
    '/robots.txt',
    '/sitemap.xml',
    '/sitemap-seo.xml',
    '/manifest.json',
    '/manifest.webmanifest',
    '/ads.txt',
    '/sw.js',
    '/admin-sw.js',
    '/offline',
    '/feed.xml',
    '/crime-wire.json',
    '/api/subscribe-event',
    # Editorial & reference pages
    '/advertise',
    '/careers',
    '/sources',
    '/lawyers',
    '/advertise/lawyers',  # landing page for the paid directory
    '/learn',
    '/blog',
    '/guides',
    '/annual-roundups',
    '/how-to-use',
    '/pricing',
    '/plans',
    '/resources',
    '/laws',
    '/corrections',
    '/standards',
    '/privacy',
    '/sensitive-data',
    '/terms',
    '/terms-of-use',
    '/transparency',
    '/about',
    '/support',
    '/submit-a-tip',
    '/funniest',
    '/developers/api',
    # Public data listings & search pages
    '/blotter',
    '/blotters',
    '/records',
    '/counties',
    '/cities',
    '/courts',
    '/court-hearings',
    '/court-search',
    '/criminal-cases',
    '/case-status',
    '/court-sources',
    '/charges',
    '/charge/',
    '/person',
    '/patterns',
    '/opinions',
    '/case-journeys',
    '/jail-roster-search',
    '/detention',
    '/fwp-violations',
    '/eviction-records',
    '/code-violations',
    '/license-sanctions',
    '/public-salaries',
    '/government-spending',
    '/datacenter',
    '/datasets',
    '/meetings',
    '/public-meetings',
    '/crime-atlas',
    '/crime-data',
    '/crime-database',
    '/county-coverage',
    '/trends',
    '/dui',
    '/crashes',
    '/mhp-records',
    '/leaderboard',
    '/wanted/subscribe',
    '/wanted/notify-when-cleared',
    '/black-friday',
}


def _is_signin_exempt_path(path: str) -> bool:
    if path in _SIGNIN_WALL_EXEMPT_EXACT:
        return True
    for prefix in _SIGNIN_WALL_EXEMPT_PREFIXES:
        if path.startswith(prefix):
            return True
    return False


def _is_signin_wall_enabled() -> bool:
    """Check the runtime sign-in-wall toggle.

    The environment variable takes precedence so that tests can reliably
    disable the wall via ``MB_REQUIRE_SIGNIN=false`` even when import-order
    quirks leave the app holding a different ``config`` module object.
    """
    env_value = os.environ.get('MB_REQUIRE_SIGNIN', '')
    if env_value:
        return env_value.lower() in {'1', 'true', 'yes', 'on'}
    return getattr(config, 'REQUIRE_SIGNIN_WALL', False)


@app.before_request
def enforce_signin_wall():
    """Redirect anonymous visitors to login for every page except the homepage and exempt flows."""
    if not _is_signin_wall_enabled():
        return
    if current_user.is_authenticated:
        return
    if session.get('public_user_id'):
        return
    if _is_signin_exempt_path(request.path):
        return
    # Allow only GET on the homepage.
    if request.path == '/' and request.method == 'GET':
        return
    flash('Please sign in or create a free account to continue.', 'info')
    # Cap next= to 300 chars to prevent bots from building infinite redirect loops
    next_path = request.path[:300] if request.path else '/'
    return redirect(url_for('auth.public_login', next=next_path))


@app.after_request
def apply_security_headers(response):
    if request.path.startswith('/admin'):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Pragma'] = 'no-cache'

    if request.method in {'GET', 'HEAD'} and response.status_code == 200:
        if request.path.startswith(('/county/', '/jail-bookings', '/jail-rosters', '/wanted')):
            response.headers.setdefault('Cache-Control', 'public, max-age=300, s-maxage=1800')

    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', config.X_FRAME_OPTIONS)
    response.headers.setdefault('Referrer-Policy', config.REFERRER_POLICY)
    if getattr(config, 'PERMISSIONS_POLICY', ''):
        response.headers.setdefault('Permissions-Policy', config.PERMISSIONS_POLICY)
    if config.CONTENT_SECURITY_POLICY:
        response.headers.setdefault('Content-Security-Policy', config.CONTENT_SECURITY_POLICY)
    # Prefer setting HSTS at the edge proxy. This is a safe fallback when the
    # app is behind TLS termination (X-Forwarded-Proto: https).
    if getattr(config, 'STRICT_TRANSPORT_SECURITY', ''):
        is_https = bool(request.is_secure or (request.headers.get('X-Forwarded-Proto', '') or '').lower() == 'https')
        if is_https:
            response.headers.setdefault('Strict-Transport-Security', config.STRICT_TRANSPORT_SECURITY)
    if request.path.startswith('/api/') and request.method in {'GET', 'HEAD', 'OPTIONS'}:
        allow_origin_raw = (getattr(config, 'API_CORS_ALLOW_ORIGIN', '') or '').strip()
        allowed_origins = [origin.strip() for origin in allow_origin_raw.split(',') if origin.strip()]
        request_origin = (request.headers.get('Origin') or '').strip()

        if '*' in allowed_origins:
            response.headers.setdefault('Access-Control-Allow-Origin', '*')
        elif request_origin and request_origin in allowed_origins:
            response.headers.setdefault('Access-Control-Allow-Origin', request_origin)
            vary = response.headers.get('Vary', '')
            response.headers['Vary'] = 'Origin' if not vary else f'{vary}, Origin'
        elif not request_origin and len(allowed_origins) == 1:
            response.headers.setdefault('Access-Control-Allow-Origin', allowed_origins[0])

        response.headers.setdefault('Access-Control-Allow-Methods', 'GET, HEAD, OPTIONS')
        response.headers.setdefault('Access-Control-Allow-Headers', 'Content-Type')
    return response


@app.context_processor
def inject_csrf_token():
    return {
        'csrf_token': _csrf_token,
        'recaptcha_site_key': config.RECAPTCHA_SITE_KEY if config.RECAPTCHA_ENABLED else '',
        # Keep Facebook auth hidden in the UI while the integration is disabled.
        'facebook_login_enabled': False,
    }


def _newspaper_stats() -> dict:
    """Live counts + edition metadata for the newspaper masthead/OTBAR.

    Failures are swallowed so a missing table never breaks every public page.
    Adds itself to every template via the context processor below.
    """
    out = {
        'np_records': 0,
        'np_blotters': 0,
        'np_jails': 0,
        'np_missing': 0,
        'np_warrants': 0,
        'np_courts': 0,
        'np_sanctions': 0,
        'np_offenders': 0,
        'np_counties': 56,
        'np_edition_date': '',
        'np_vol': '',
        'np_no': '',
        'np_weather_temp': '—°F',
        'np_weather_sky': 'Clear',
        'np_sunrise': '',
        'np_sunset': '',
    }
    try:
        conn = get_db()
    except Exception:
        return out
    try:
        def _safe_count(sql):
            try:
                return int(conn.execute(sql).fetchone()[0] or 0)
            except Exception:
                return 0
        out['np_records']   = _safe_count("SELECT COUNT(*) FROM records")
        out['np_blotters']  = _safe_count("SELECT COUNT(*) FROM blotters")
        out['np_jails']     = _safe_count("SELECT COUNT(*) FROM jail_bookings")
        out['np_missing']   = _safe_count("SELECT COUNT(*) FROM missing_persons WHERE status = 'missing'")
        try:
            out['np_warrants']  = _safe_count("SELECT COUNT(*) FROM warrants WHERE status = 'active'")
        except Exception:
            out['np_warrants'] = _safe_count("SELECT COUNT(*) FROM warrants WHERE COALESCE(status, 'active') = 'active'")
        try:
            out['np_courts']    = _safe_count("SELECT COUNT(*) FROM court_events")
        except Exception:
            out['np_courts']    = _safe_count("SELECT COUNT(*) FROM court_cases")
        try:
            out['np_sanctions'] = _safe_count("SELECT COUNT(*) FROM license_sanctions WHERE COALESCE(is_active, 1) = 1")
        except Exception:
            pass
        try:
            out['np_offenders'] = _safe_count("SELECT COUNT(*) FROM sex_offenders WHERE status = 'active'")
        except Exception:
            pass
        try:
            record_columns = {col[1] for col in conn.execute("PRAGMA table_info(records)")}
            if 'upload_date' in record_columns:
                row = conn.execute(
                    "SELECT MIN(date(upload_date)), MAX(date(upload_date)) FROM records"
                ).fetchone()
            else:
                # The live `records` table has no upload_date column, so this
                # is the created_at path. created_at is stored canonically
                # ('YYYY-MM-DD HH:MM:SS'); raw MIN/MAX skips the per-row
                # date() call that made the old form ~2x slower.
                row = conn.execute(
                    "SELECT MIN(created_at), MAX(created_at) FROM records"
                ).fetchone()
        except Exception:
            row = None
        if row:
            try:
                import datetime as _dt
                start, _ = row
                if start:
                    d = _dt.datetime.strptime(start[:10], '%Y-%m-%d')
                    days = max(1, (_dt.datetime.utcnow().date() - d.date()).days)
                    weeks = max(1, days // 7)
                    out['np_vol'] = f"VOL. III"
                    out['np_no']  = f"NO. {500 + weeks % 700}"
            except Exception:
                out['np_vol'] = 'VOL. III'
                out['np_no']  = 'NO. 514'
        else:
            out['np_vol'] = 'VOL. III'
            out['np_no']  = 'NO. 514'
        # Edition date label — uppercase, weekday + month + day + year
        import datetime as _dt2
        now = _dt2.datetime.utcnow()
        out['np_edition_date'] = now.strftime('%A, %B %-d, %Y').upper()
        out['np_edition_date_iso'] = now.strftime('%Y-%m-%d')
        # Live Helena weather (Lewis & Clark County seat). The masthead panel is
        # injected on every public page; the fetch is cached and failure-safe so a
        # flaky upstream can never break the front page.
        _w = _helena_weather()
        if _w:
            out.update(_w)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return out


# Helena / Lewis & Clark County seat coordinates.
_HELENA_LAT = 46.5897
_HELENA_LON = -112.0411
# Front-page weather lives in the site-wide stats payload rendered by every
# public page; 30 minutes keeps the panel accurate without hammering the API
# or adding a network hop to every request.
_WEATHER_TTL_SECONDS = 1800
_WEATHER_CACHE = {'fetched_at': 0.0, 'payload': None}

# WMO weather-code -> human-readable label, matching Open-Meteo's own table.
_WMO_SKY_LABELS = {
    0: 'Clear', 1: 'Mostly Clear', 2: 'Partly Cloudy', 3: 'Overcast',
    45: 'Foggy', 48: 'Rime Fog',
    51: 'Light Drizzle', 53: 'Drizzle', 55: 'Heavy Drizzle',
    56: 'Freezing Drizzle', 57: 'Freezing Drizzle',
    61: 'Light Rain', 63: 'Rain', 65: 'Heavy Rain',
    66: 'Freezing Rain', 67: 'Freezing Rain',
    71: 'Light Snow', 73: 'Snow', 75: 'Heavy Snow',
    77: 'Snow Grains',
    80: 'Light Showers', 81: 'Showers', 82: 'Heavy Showers',
    85: 'Snow Showers', 86: 'Snow Showers',
    95: 'Thunderstorms', 96: 'T-storms w/ Hail', 99: 'T-storms w/ Hail',
}


def _helena_weather():
    """Current Helena conditions + sunrise/sunset for the front-page panel.

    Returns {'np_weather_temp': '<int>°F', 'np_weather_sky': <label>,
             'np_sunrise': '<h>:<mm>', 'np_sunset': '<h>:<mm>'} or {} on any
    failure. Cached in-process for _WEATHER_TTL_SECONDS.
    """
    try:
        import time as _time
        now_ts = _time.time()
        cached = _WEATHER_CACHE.get('payload')
        fetched_at = _WEATHER_CACHE.get('fetched_at') or 0.0
        if cached and (now_ts - fetched_at) < _WEATHER_TTL_SECONDS:
            return cached

        # Current conditions + today's sun times from Open-Meteo's free,
        # keyless API (no sign-up required).
        url = (
            'https://api.open-meteo.com/v1/forecast'
            f'?latitude={_HELENA_LAT}&longitude={_HELENA_LON}'
            '&current=temperature_2m,weather_code'
            '&daily=sunrise,sunset'
            '&temperature_unit=fahrenheit&timezone=America%2FDenver'
            '&forecast_days=1'
        )
        req = urllib.request.Request(url, headers={'User-Agent': 'MontanaBlotter/1.0'})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode('utf-8'))

        current = data.get('current') or {}
        temp_f = current.get('temperature_2m')
        sky_code = current.get('weather_code')
        if temp_f is None:
            return {}
        sky = _WMO_SKY_LABELS.get(sky_code, 'Unknown')

        daily = data.get('daily') or {}
        out = {
            'np_weather_temp': f"{round(float(temp_f))}°F",
            'np_weather_sky': sky,
            'np_sunrise': _iso_hour_minute((daily.get('sunrise') or [None])[0]),
            'np_sunset': _iso_hour_minute((daily.get('sunset') or [None])[0]),
        }
        _WEATHER_CACHE['payload'] = out
        _WEATHER_CACHE['fetched_at'] = _time.time()
        return out
    except Exception:
        return {}


def _iso_hour_minute(value):
    """Extract a local HH:MM from an Open-Meteo ISO timestamp ('2026-11-16T07:12')."""
    try:
        if not value or 'T' not in str(value):
            return ''
        hhmm = str(value).split('T', 1)[1][:5]
        hour = int(hhmm[:2])
        suffix = 'AM' if hour < 12 else 'PM'
        hour12 = hour % 12 or 12
        return f'{hour12}:{hhmm[3:]} {suffix}'
    except Exception:
        return ''


@app.context_processor
def inject_newspaper_stats():
    return _newspaper_stats()


def _admin_financial_pulse() -> dict:
    """Compute MRR and lifetime revenue for the admin 'Financial Pulse' widget.

    Pulls active subscription amounts from every monetization source (ad orders,
    donor subscriptions, public-user plans) and lifetime revenue from succeeded
    donations plus paid ad orders. Each source is isolated in its own try/except so a
    missing table never breaks admin page rendering. Returns dollar floats.
    """
    mrr_cents = 0
    total_rev_cents = 0

    try:
        conn = get_db()
    except Exception:
        return {'mrr': 0.0, 'total_rev': 0.0}

    def _safe(sql, params=()):
        try:
            return conn.execute(sql, params).fetchall()
        except Exception:
            return []

    try:
        # --- Recurring ad orders (active = currently paying) ---
        bail_pkg = {}
        try:
            from blueprints.admin import bail_ads as _bail_mod
            bail_pkg = _bail_mod._bail_ad_package_lookup()
        except Exception:
            try:
                bail_pkg = _bail_ad_package_lookup()
            except Exception:
                bail_pkg = {}
        for row in _safe(
            "SELECT package_id, billing_cycle, amount_cents FROM bail_ad_orders WHERE status = 'active'"
        ):
            cycle = (row['billing_cycle'] or 'monthly').lower()
            pkg = bail_pkg.get(row['package_id']) or {}
            amt = int(row['amount_cents'] or 0) or (pkg.get('price_monthly_cents') or 0)
            if cycle == 'annual':
                mrr_cents += amt // 12
            else:
                mrr_cents += amt
                total_rev_cents += amt

        rec_pkg = {}
        try:
            from blueprints import recovery_ads as _rec_mod
            rec_pkg = _rec_mod._recovery_ad_package_lookup()
        except Exception:
            rec_pkg = {}
        for row in _safe(
            "SELECT package_id, billing_cycle FROM recovery_ad_orders WHERE status = 'active'"
        ):
            cycle = (row['billing_cycle'] or 'monthly').lower()
            pkg = rec_pkg.get(row['package_id']) or {}
            monthly = pkg.get('price_monthly_cents') or 0
            annual = pkg.get('price_annual_cents') or 0
            if cycle == 'annual':
                mrr_cents += annual // 12
            else:
                mrr_cents += monthly
                total_rev_cents += monthly

        law_pkg = {}
        try:
            from blueprints import lawyer_ads as _law_mod
            law_pkg = _law_mod._package_lookup()
        except Exception:
            law_pkg = {}
        for row in _safe(
            "SELECT package_id, billing_cycle, amount_cents FROM lawyer_ad_orders WHERE status = 'active'"
        ):
            cycle = (row['billing_cycle'] or 'monthly').lower()
            pkg = law_pkg.get(row['package_id']) or {}
            monthly = int(row['amount_cents'] or 0) or (pkg.get('price_monthly_cents') or 0)
            annual = pkg.get('price_annual_cents') or 0
            if cycle == 'annual':
                mrr_cents += annual // 12
            else:
                mrr_cents += monthly
                total_rev_cents += monthly

        att_pkg = {}
        try:
            from blueprints import attorney_checkout as _att_mod
            att_pkg = _att_mod._attorney_package_lookup()
        except Exception:
            att_pkg = {}
        for row in _safe(
            "SELECT package_id, billing_cycle FROM attorney_checkout_orders WHERE status = 'active'"
        ):
            cycle = (row['billing_cycle'] or 'monthly').lower()
            pkg = att_pkg.get(row['package_id']) or {}
            monthly = pkg.get('price_monthly_cents') or 0
            annual = pkg.get('price_annual_cents') or 0
            if cycle == 'annual':
                mrr_cents += annual // 12
            else:
                mrr_cents += monthly
                total_rev_cents += monthly

        # --- Donor subscriptions (recurring donations) ---
        for row in _safe(
            "SELECT amount_cents FROM donations WHERE mode = 'monthly' AND status = 'succeeded'"
        ):
            mrr_cents += int(row['amount_cents'] or 0)

        # --- Public-user plan subscriptions (plus / pro) ---
        plan_monthly = {'plus': 599, 'pro': 1999, 'blotter_plus': 599, 'blotter_pro': 1999}
        for plan, cents in plan_monthly.items():
            try:
                n = conn.execute(
                    "SELECT COUNT(*) FROM public_users WHERE is_active = 1 AND subscriber_plan = ?",
                    (plan,),
                ).fetchone()[0]
                mrr_cents += int(n) * cents
            except Exception:
                pass

        # --- Lifetime revenue: all-time succeeded donations ---
        rev_row = conn.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) FROM donations WHERE status = 'succeeded'"
        ).fetchone()
        total_rev_cents += int(rev_row[0]) if rev_row else 0
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass

    return {'mrr': round(mrr_cents / 100.0, 2), 'total_rev': round(total_rev_cents / 100.0, 2)}


@app.context_processor
def inject_admin_financial_pulse():
    ctx = _admin_financial_pulse()
    ctx['name_removal_amount_label'] = config.NAME_SUPPRESS_AMOUNT_LABEL
    return ctx


@app.context_processor
def inject_ad_inventory():
    """Ad inventory stats and slot configurations for public templates."""
    try:
        from db import get_db
        conn = get_db()
        
        # Get slot configurations
        slots = conn.execute("""
            SELECT slot_name, slot_description, slot_size, slot_position, priority, is_active
            FROM ad_inventory_stats 
            WHERE is_active = 1
            ORDER BY priority ASC
        """).fetchall()
        
        # Get impression counts for each slot
        slot_stats = {}
        for slot in slots:
            name = slot[0]
            stats = conn.execute("""
                SELECT COALESCE(SUM(impressions), 0) as total_impressions,
                       COALESCE(SUM(clicks), 0) as total_clicks,
                       COALESCE(SUM(CASE WHEN date = date('now') THEN impressions END), 0) as daily_impressions,
                       COALESCE(SUM(CASE WHEN date = date('now') THEN clicks END), 0) as daily_clicks
                FROM ad_inventory_stats 
                WHERE slot_name = ?
                GROUP BY slot_name
            """, (name,)).fetchone()
            slot_stats[name] = {
                'total_impressions': stats[0],
                'total_clicks': stats[1],
                'daily_impressions': stats[2],
                'daily_clicks': stats[3],
            }
        
        conn.close()
        
        return {
            'ad_slots': {slot[0]: {
                'description': slot[1],
                'size': slot[2],
                'position': slot[3],
                'priority': slot[4],
                **slot_stats.get(slot[0], {
                    'total_impressions': 0,
                    'total_clicks': 0,
                    'daily_impressions': 0,
                    'daily_clicks': 0,
                })
            } for slot in slots},
        }
    except Exception:
        # Return empty defaults on error so templates never break
        return {
            'ad_slots': {},
        }

@app.context_processor
def inject_adsense():
    """Expose the AdSense client ID and configured slot IDs to templates.

    Templates render nothing unless both the client ID and the specific slot ID
    are set, so an unconfigured slot degrades to no markup instead of a broken
    ad tag.
    """
    slots = {
        'header': getattr(config, 'ADSENSE_SLOT_HEADER', ''),
        'sidebar': getattr(config, 'ADSENSE_SLOT_SIDEBAR', ''),
        'incontent': getattr(config, 'ADSENSE_SLOT_INCONTENT', ''),
        'footer': getattr(config, 'ADSENSE_SLOT_FOOTER', ''),
        'article': getattr(config, 'ADSENSE_SLOT_ARTICLE', ''),
    }
    return {
        'adsense_enabled': bool(getattr(config, 'ADSENSE_ENABLED', True)),
        'adsense_client_id': getattr(config, 'ADSENSE_CLIENT_ID', ''),
        'adsense_slots': slots,
    }


@app.template_global()
def offender_registry_style(offender_type):
    """Jinja global: label/heading/CSS for a registry offender_type.

    Templates must go through this instead of hardcoding "sex offender"
    strings -- the registry covers violent offenders too.
    """
    from services.persons.offender_labels import registry_style

    return registry_style(offender_type)


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

@app.template_filter('to_iso_date')
def to_iso_date(date_str):
    """Convert MM/DD/YY or MM/DD/YYYY to YYYY-MM-DD for share URLs."""
    for fmt in ('%m/%d/%y', '%Y-%m-%d', '%m/%d/%Y'):
        try:
            return datetime.strptime(date_str or '', fmt).strftime('%Y-%m-%d')
        except (ValueError, TypeError):
            pass
    return date_str or ''


@app.template_filter('display_record_date')
def display_record_date_filter(value, status=None):
    """Format a record date for humans; ambiguous/invalid values stay verbatim."""
    return format_display_date(value, status)


@app.template_filter('display_record_time')
def display_record_time_filter(value, status=None):
    """Format a record time for humans; ambiguous/invalid values stay verbatim."""
    return format_display_time(value, status)


PUBLIC_USER_SESSION_KEY = 'public_user_id'
PUBLIC_COMMENT_TYPES = {
    'record': 'Incident record',
    'case_journey': 'Case journey',
    'blog_post': 'Blog post',
    'daily_post': 'Daily report',
}
PUBLIC_COMMENT_STATUSES = {'pending', 'approved', 'rejected', 'spam'}


class PublicUser:
    def __init__(
        self,
        id,
        email,
        display_name,
        subscribe_digest=False,
        subscription_counties='',
        is_subscribed=False,
        subscriber_plan='free',
        stripe_subscription_id='',
        subscription_status='',
        subscription_activated_at=None,
        subscription_canceled_at=None,
        is_active=True,
        last_login_at=None,
        created_at=None,
    ):
        self.id = id
        self.email = email or ''
        self.display_name = display_name or ''
        self.subscribe_digest = bool(subscribe_digest)
        self.subscription_counties = subscription_counties or ''
        self.is_subscribed = bool(is_subscribed)
        self.subscriber_plan = (subscriber_plan or 'free').strip() or 'free'
        self.stripe_subscription_id = stripe_subscription_id or ''
        self.subscription_status = (subscription_status or '').strip()
        self.subscription_activated_at = subscription_activated_at
        self.subscription_canceled_at = subscription_canceled_at
        self.is_active = bool(is_active)
        self.last_login_at = last_login_at
        self.created_at = created_at

    @property
    def county_list(self):
        return [item.strip() for item in (self.subscription_counties or '').split(',') if item.strip()]

    @classmethod
    def from_row(cls, row):
        return cls(
            row['id'],
            row['email'],
            row['display_name'],
            subscribe_digest=bool(row['subscribe_digest']) if 'subscribe_digest' in row.keys() else False,
            subscription_counties=row['subscription_counties'] if 'subscription_counties' in row.keys() else '',
            is_subscribed=bool(row['is_subscribed']) if 'is_subscribed' in row.keys() else False,
            subscriber_plan=row['subscriber_plan'] if 'subscriber_plan' in row.keys() else 'free',
            stripe_subscription_id=row['stripe_subscription_id'] if 'stripe_subscription_id' in row.keys() else '',
            subscription_status=row['subscription_status'] if 'subscription_status' in row.keys() else '',
            subscription_activated_at=row['subscription_activated_at'] if 'subscription_activated_at' in row.keys() else None,
            subscription_canceled_at=row['subscription_canceled_at'] if 'subscription_canceled_at' in row.keys() else None,
            is_active=bool(row['is_active']) if 'is_active' in row.keys() else True,
            last_login_at=row['last_login_at'] if 'last_login_at' in row.keys() else None,
            created_at=row['created_at'] if 'created_at' in row.keys() else None,
        )


def verify_recaptcha(token: str, action: str = '') -> bool:
    """Verify a reCAPTCHA v3 token.  Returns True when verification passes or reCAPTCHA is disabled."""
    if not config.RECAPTCHA_ENABLED:
        return True
    if not token:
        return False
    try:
        payload = urllib.parse.urlencode({
            'secret': config.RECAPTCHA_SECRET_KEY,
            'response': token,
        }).encode()
        req = urllib.request.Request(
            'https://www.google.com/recaptcha/api/siteverify',
            data=payload,
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            result = json.loads(resp.read().decode())
        if not result.get('success'):
            app.logger.warning('reCAPTCHA verification failed: %s', result.get('error-codes'))
            return False
        score = result.get('score', 0)
        if score < config.RECAPTCHA_SCORE_THRESHOLD:
            app.logger.info('reCAPTCHA score %.2f below threshold %.2f (action=%s)',
                            score, config.RECAPTCHA_SCORE_THRESHOLD, action)
            return False
        if action and result.get('action') != action:
            app.logger.warning('reCAPTCHA action mismatch: expected=%s got=%s', action, result.get('action'))
            return False
        return True
    except Exception as e:
        app.logger.error('reCAPTCHA verification error: %s', e)
        # Fail open — don't block users if Google is unreachable
        return True


def _safe_next_url(raw_value, fallback='/'):
    from urllib.parse import unquote
    target = (raw_value or '').strip()
    if not target:
        return fallback
    # Reject excessively long values before any parsing
    if len(target) > 300:
        return fallback
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc:
        return fallback
    if not target.startswith('/'):
        return fallback
    # Never send users back to auth or admin pages
    path_lower = parsed.path.lower().rstrip('/')
    if path_lower in ('/login', '/register', '/admin', '/admin/login'):
        return fallback
    # Reject nested next= — check raw and two rounds of URL-decoding so
    # bots recycling next%3D or next%253D chains are also caught
    raw_query = (parsed.query or '').lower()
    decoded_query = unquote(unquote(raw_query))
    if 'next=' in raw_query or 'next=' in decoded_query:
        return fallback
    return target


def _all_subscription_counties(conn):
    counties = [
        row['county']
        for row in conn.execute(
            '''
            SELECT county
            FROM (
                SELECT DISTINCT county AS county FROM posts WHERE county IS NOT NULL AND county != ''
                UNION
                SELECT DISTINCT county AS county FROM records WHERE county IS NOT NULL AND county != ''
            )
            ORDER BY county
            '''
        ).fetchall()
    ]
    return counties


def _selected_counties_from_form():
    selected = []
    for county in request.form.getlist('counties'):
        value = (county or '').strip()
        if value and value not in selected:
            selected.append(value)
    return selected


def _upsert_digest_subscription(conn, email, counties, source='public_account'):
    _ensure_subscriber_schema(conn)
    normalized_email = (email or '').strip().lower()
    if not normalized_email:
        return

    counties_str = ','.join(counties or [])
    token = secrets.token_urlsafe(32)
    existing = conn.execute(
        'SELECT id, token FROM subscribers WHERE email = ?',
        (normalized_email,),
    ).fetchone()
    if existing:
        conn.execute(
            '''
            UPDATE subscribers
            SET counties = ?, active = 1, source = ?, updated_at = datetime('now')
            WHERE id = ?
            ''',
            (counties_str, (source or 'public_account')[:80], existing['id']),
        )
    else:
        conn.execute(
            '''
            INSERT INTO subscribers (email, counties, token, source, updated_at)
            VALUES (?, ?, ?, ?, datetime('now'))
            ''',
            (normalized_email, counties_str, token, (source or 'public_account')[:80]),
        )


import secrets


def _public_user_digest_status(conn, public_user_id=None, email=None):
    """Return the digest-list status for a public user/email.

    Status is one of: subscribed (active list row), pending (inactive row with
    a confirmation token), unsubscribed (inactive row without a token), or
    none (no list row).
    """
    if email is None:
        user_row = conn.execute(
            'SELECT email FROM public_users WHERE id = ?',
            (int(public_user_id),),
        ).fetchone()
        if not user_row:
            return {'status': 'none', 'subscribed': False, 'pending': False,
                    'unsubscribed': False, 'counties': '', 'confirmed_at': None,
                    'source': '', 'user_id': None, 'email': ''}
        email = user_row['email']
    email = (email or '').strip().lower()
    row = conn.execute(
        '''SELECT id, active, counties, confirm_token, confirmed_at, source,
                  user_id, consent_source
           FROM subscribers WHERE email = ?''',
        (email,),
    ).fetchone()
    if row is None:
        return {'status': 'none', 'subscribed': False, 'pending': False,
                'unsubscribed': False, 'counties': '', 'confirmed_at': None,
                'source': '', 'user_id': None, 'email': email}
    if row['active']:
        status = 'subscribed'
    elif row['confirm_token']:
        status = 'pending'
    else:
        status = 'unsubscribed'
    return {
        'status': status,
        'subscribed': status == 'subscribed',
        'pending': status == 'pending',
        'unsubscribed': status == 'unsubscribed',
        'counties': row['counties'] or '',
        'confirmed_at': row['confirmed_at'],
        'source': row['source'] or '',
        'user_id': row['user_id'],
        'email': email,
    }


def _sync_public_user_digest_counties(conn, public_user_id, counties):
    """Mirror account county choices onto the email list without changing opt-in."""
    user_row = conn.execute(
        'SELECT email, subscribe_digest FROM public_users WHERE id = ?',
        (int(public_user_id),),
    ).fetchone()
    if not user_row:
        return
    email = (user_row['email'] or '').strip().lower()
    counties_str = ','.join(dict.fromkeys(
        part.strip() for part in (counties or []) if part and part.strip()
    ))
    row = conn.execute(
        'SELECT id, active, confirm_token FROM subscribers WHERE email = ?',
        (email,),
    ).fetchone()
    if row is None:
        if user_row['subscribe_digest']:
            # The account opted in but the list row is missing (e.g. admin
            # cleanup); re-create it as an active subscriber.
            token = secrets.token_urlsafe(32)
            conn.execute(
                '''
                INSERT INTO subscribers
                    (email, counties, token, active, source, user_id,
                     consent_source, consent_at, updated_at)
                VALUES (?, ?, ?, 1, ?, ?, ?, datetime('now'), datetime('now'))
                ''',
                (email, counties_str, token, 'account', int(public_user_id), 'account'),
            )
        return
    if user_row['subscribe_digest']:
        # Preserve active/pending state; the explicit opt-in/opt-out route
        # controls delivery, while this only updates preferences.
        conn.execute(
            'UPDATE subscribers SET counties = ?, updated_at = datetime(\'now\') WHERE id = ?',
            (counties_str, row['id']),
        )
    else:
        conn.execute(
            '''UPDATE subscribers
               SET counties = ?, active = 0, confirm_token = NULL,
                   updated_at = datetime('now')
               WHERE id = ?''',
            (counties_str, row['id']),
        )


def _send_subscription_confirmation(conn, email, counties, confirm_token,
                                   source='subscribe_page', user_id=None):
    """Email a single-use confirmation link for a pending digest subscription."""
    link = url_for('subscribe_confirm', token=confirm_token, _external=True)
    county_text = ', '.join(counties) if counties else 'All counties'
    html = f"""
    <html><body style="font-family:Georgia,serif;max-width:560px;margin:0 auto;padding:24px;color:#1E1B18;background:#fff;">
      <div style="border-bottom:3px solid #1E1B18;padding-bottom:12px;margin-bottom:20px;">
        <p style="font-family:'Courier New',monospace;font-size:11px;font-weight:bold;text-transform:uppercase;letter-spacing:0.15em;color:#888;margin:0;">Montana Blotter &middot; Daily Digest</p>
        <h1 style="font-size:22px;font-weight:bold;margin:8px 0 0;">Confirm your digest subscription</h1>
      </div>
      <p>Hi there,</p>
      <p>Please confirm your email address so we can start sending the Montana Blotter
      daily digest to <strong>{escape(email)}</strong>.</p>
      <p><strong>Counties:</strong> {escape(county_text)}</p>
      <p style="margin:24px 0;">
        <a href="{link}" style="display:inline-block;background:#1E1B18;color:#fff;padding:12px 24px;text-decoration:none;font-weight:bold;font-size:14px;border-radius:6px;">
          Confirm my subscription &rarr;
        </a>
      </p>
      <p style="font-size:13px;line-height:1.6;color:#555;">
        If you did not request this, you can ignore this email; you will not be added
        to the digest until you confirm.
      </p>
      <hr style="border:none;border-top:1px solid #eee;margin:24px 0;">
      <p style="font-size:11px;color:#aaa;font-family:'Courier New',monospace;">
        Montana Blotter &middot; <a href="{url_for('privacy', _external=True)}">Privacy Policy</a>
      </p>
    </body></html>
    """.strip()
    try:
        send_morning_briefing_email(email, 'Confirm your Montana Blotter digest subscription', html)
        _record_subscribe_event('subscribe_confirmation_sent', source=source,
                               page_path=request.path, email=email, conn=conn)
        return True
    except Exception:
        logging.getLogger(__name__).exception('Failed to send digest confirmation to %s', email)
        _record_subscribe_event('subscribe_confirmation_failed', source=source,
                               page_path=request.path, email=email, conn=conn)
        return False


def _start_digest_subscription(conn, email, counties, source='subscribe_page',
                              user_id=None, send_confirmation=True):
    """Create/reactivate a pending (unconfirmed) digest subscription."""
    email = (email or '').strip().lower()
    if not email or '@' not in email:
        return {'status': 'invalid', 'sent': False}
    counties_list = [part.strip() for part in (counties or []) if part and part.strip()]
    counties_str = ','.join(dict.fromkeys(counties_list))
    row = conn.execute(
        'SELECT id, active FROM subscribers WHERE email = ?',
        (email,),
    ).fetchone()
    confirm_token = secrets.token_urlsafe(32)
    if row is None:
        token = secrets.token_urlsafe(32)
        conn.execute(
            '''
            INSERT INTO subscribers
                (email, counties, token, confirm_token, active, source, user_id,
                 consent_source, consent_at, updated_at)
            VALUES (?, ?, ?, ?, 0, ?, ?, ?, datetime('now'), datetime('now'))
            ''',
            (email, counties_str, token, confirm_token, source[:80], user_id, 'subscribe_page'),
        )
        subscriber_id = conn.execute(
            'SELECT id FROM subscribers WHERE email = ?', (email,)
        ).fetchone()['id']
    else:
        conn.execute(
            '''
            UPDATE subscribers
               SET counties = ?, active = 0, confirm_token = ?, source = ?,
                   user_id = COALESCE(?, user_id), consent_source = 'subscribe_page',
                   consent_at = datetime('now'), updated_at = datetime('now')
             WHERE id = ?
            ''',
            (counties_str, confirm_token, source[:80], user_id, row['id']),
        )
        subscriber_id = row['id']
    sent = (_send_subscription_confirmation(conn, email, counties_list, confirm_token,
                                           source=source, user_id=user_id)
            if send_confirmation else False)
    return {'status': 'pending', 'sent': sent, 'subscriber_id': subscriber_id}


def _set_public_user_digest(conn, public_user_id, enabled, counties=None,
                           send_confirmation=True):
    """Toggle a public user's free digest subscription with confirmation."""
    user_row = conn.execute(
        'SELECT email, subscription_counties FROM public_users WHERE id = ?',
        (int(public_user_id),),
    ).fetchone()
    if not user_row:
        return {'status': 'none', 'sent': False}
    email = (user_row['email'] or '').strip().lower()
    if counties is None:
        counties = [part.strip() for part in (user_row['subscription_counties'] or '').split(',') if part.strip()]
    counties = [part.strip() for part in counties if part and part.strip()]
    counties_str = ','.join(dict.fromkeys(counties))
    row = conn.execute(
        'SELECT id, active FROM subscribers WHERE email = ?',
        (email,),
    ).fetchone()
    if enabled:
        if row is not None and row['active']:
            conn.execute('UPDATE public_users SET subscribe_digest = 1 WHERE id = ?',
                         (int(public_user_id),))
            return {'status': 'subscribed', 'sent': False}
        confirm_token = secrets.token_urlsafe(32)
        if row is None:
            token = secrets.token_urlsafe(32)
            conn.execute(
                '''
                INSERT INTO subscribers
                    (email, counties, token, confirm_token, active, source, user_id,
                     consent_source, consent_at, updated_at)
                VALUES (?, ?, ?, ?, 0, 'account', ?, ?, datetime('now'), datetime('now'))
                ''',
                (email, counties_str, token, confirm_token, int(public_user_id), 'account'),
            )
        else:
            conn.execute(
                '''
                UPDATE subscribers
                   SET counties = ?, active = 0, confirm_token = ?,
                       source = COALESCE(NULLIF(source, ''), 'account'),
                       user_id = ?, consent_source = 'account',
                       consent_at = datetime('now'), updated_at = datetime('now')
                 WHERE id = ?
                ''',
                (counties_str, confirm_token, int(public_user_id), row['id']),
            )
        sent = (_send_subscription_confirmation(conn, email, counties, confirm_token,
                                               source='account',
                                               user_id=int(public_user_id))
                if send_confirmation else False)
        conn.execute('UPDATE public_users SET subscribe_digest = 1 WHERE id = ?',
                     (int(public_user_id),))
        return {'status': 'pending', 'sent': sent}
    conn.execute('UPDATE public_users SET subscribe_digest = 0 WHERE id = ?',
                 (int(public_user_id),))
    if row is not None:
        conn.execute(
            '''UPDATE subscribers
                  SET active = 0, confirm_token = NULL, updated_at = datetime('now')
                WHERE id = ?''',
            (row['id'],),
        )
    return {'status': 'unsubscribed', 'sent': False}


def _load_public_user(user_id, conn=None):
    if not user_id:
        return None
    own_conn = conn is None
    if own_conn:
        conn = get_db()
    try:
        row = conn.execute(
            'SELECT * FROM public_users WHERE id = ? AND COALESCE(is_active, 1) = 1',
            (user_id,),
        ).fetchone()
        return PublicUser.from_row(row) if row else None
    finally:
        if own_conn:
            conn.close()


def _get_public_user():
    cached = getattr(g, 'public_user', None)
    if cached is not None:
        return cached
    user_id = session.get(PUBLIC_USER_SESSION_KEY)
    user = _load_public_user(user_id)
    g.public_user = user
    return user


def _set_public_user_session(user_id):
    session[PUBLIC_USER_SESSION_KEY] = int(user_id)
    g.public_user = None


def _clear_public_user_session():
    session.pop(PUBLIC_USER_SESSION_KEY, None)
    g.public_user = None


register_bondsman_command_center(
    app,
    get_db=get_db,
    get_public_user=_get_public_user,
    base_url=BASE_URL,
)

register_agent_dashboard(
    app,
    get_db=get_db,
    base_url=BASE_URL,
)


def _public_comment_target_exists(conn, content_type, content_id):
    normalized_type = (content_type or '').strip()
    normalized_id = str(content_id or '').strip()
    if not normalized_id or normalized_type not in PUBLIC_COMMENT_TYPES:
        return False

    if normalized_type == 'record':
        row = conn.execute('SELECT 1 FROM records WHERE id = ?', (normalized_id,)).fetchone()
    elif normalized_type == 'case_journey':
        row = conn.execute(
            'SELECT 1 FROM case_journeys WHERE id = ? AND is_published = 1',
            (normalized_id,),
        ).fetchone()
    elif normalized_type == 'blog_post':
        row = conn.execute(
            'SELECT 1 FROM blog_posts WHERE id = ? AND published = 1',
            (normalized_id,),
        ).fetchone()
    elif normalized_type == 'daily_post':
        row = conn.execute('SELECT 1 FROM posts WHERE id = ?', (normalized_id,)).fetchone()
    else:
        row = None
    return bool(row)


def _public_comments_context(conn, content_type, content_id):
    rows = conn.execute(
        '''
        SELECT
            public_comments.*,
            public_users.display_name,
            public_users.email
        FROM public_comments
        JOIN public_users ON public_users.id = public_comments.public_user_id
        WHERE public_comments.content_type = ?
          AND public_comments.content_id = ?
          AND public_comments.status = 'approved'
        ORDER BY public_comments.created_at ASC, public_comments.id ASC
        ''',
        ((content_type or '').strip(), str(content_id)),
    ).fetchall()

    comments = []
    for row in rows:
        comments.append(
            {
                'id': row['id'],
                'display_name': row['display_name'],
                'created_at': row['created_at'],
                'body': row['body'],
            }
        )

    return {
        'content_type': (content_type or '').strip(),
        'content_id': str(content_id),
        'comments': comments,
        'comment_count': len(comments),
    }


def _public_comment_target_path(conn, content_type, content_id):
    normalized_type = (content_type or '').strip()
    normalized_id = str(content_id or '').strip()
    if normalized_type == 'record':
        return f'/record/{normalized_id}'
    if normalized_type == 'daily_post':
        return f'/post/{normalized_id}'
    if normalized_type == 'blog_post':
        row = conn.execute('SELECT slug FROM blog_posts WHERE id = ?', (normalized_id,)).fetchone()
        if row and row['slug']:
            return f"/blog/{row['slug']}"
    if normalized_type == 'case_journey':
        row = conn.execute('SELECT slug FROM case_journeys WHERE id = ?', (normalized_id,)).fetchone()
        if row and row['slug']:
            return f"/case-journeys/{row['slug']}"
    return '/'


def _request_host_name():
    return (request.host or '').split(':', 1)[0].strip().lower()


def _is_agendas_host():
    host = _request_host_name()
    configured = (getattr(config, 'AGENDAS_HOST', '') or '').split(':', 1)[0].strip().lower()
    if configured:
        return host == configured
    return host.startswith('agendas.')


def _is_jail_host():
    host = _request_host_name()
    return host == 'jail.mtblotter.com' or host.startswith('jail.')


def _public_meetings_href():
    if _is_agendas_host():
        return '/'
    external = (getattr(config, 'AGENDAS_BASE_URL', '') or '').strip()
    return external or '/meetings'


def _client_ip():
    # Cloudflare sets CF-Connecting-IP to the real visitor IP
    cf_ip = request.headers.get('CF-Connecting-IP', '').strip()
    if cf_ip:
        return cf_ip
    forwarded = request.headers.get('X-Forwarded-For', '')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return (request.remote_addr or '').strip()


def _parse_sqlite_timestamp(value):
    if not value:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M:%S.%f'):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _login_rate_limited(conn, username: str, ip_address: str):
    window_minutes = _admin_login_window_minutes(conn=conn)
    max_attempts = _admin_login_max_attempts(conn=conn)
    lockout_minutes = _admin_login_lockout_minutes(conn=conn)
    window = f'-{window_minutes} minutes'
    row = conn.execute(
        '''
        SELECT COUNT(*) AS failures, MAX(created_at) AS last_failure
        FROM auth_login_attempts
        WHERE success = 0
          AND created_at >= datetime('now', ?)
          AND (username = ? OR ip_address = ?)
        ''',
        (window, username, ip_address),
    ).fetchone()

    failures = int(row['failures'] or 0)
    if failures < max_attempts:
        return False, 0

    last_failure = _parse_sqlite_timestamp(row['last_failure'])
    if not last_failure:
        return True, lockout_minutes * 60

    unlock_time = last_failure + timedelta(minutes=lockout_minutes)
    remaining = int((unlock_time - datetime.utcnow()).total_seconds())
    if remaining > 0:
        return True, remaining
    return False, 0


def _record_login_attempt(conn, username: str, ip_address: str, success: bool):
    conn.execute(
        '''
        INSERT INTO auth_login_attempts (username, ip_address, success)
        VALUES (?, ?, ?)
        ''',
        (username, ip_address, 1 if success else 0),
    )
    conn.commit()


def _county_slug_for_name(name):
    if not name:
        return None
    target = name.strip().lower()
    for slug, county in COUNTY_DATA.items():
        if county['name'].strip().lower() == target:
            return slug
    return None


def _city_slug_for_name(name):
    if not name:
        return None
    target = name.strip().lower()
    for slug, city in CITY_DATA.items():
        if city['name'].strip().lower() == target:
            return slug
    return None


def _summary_lines(summary):
    return [line.strip() for line in (summary or '').split('\n') if line.strip()]


def _detail_source_pdf_name(row):
    if not row:
        return None
    file_path = (row['file_path'] or '').strip() if 'file_path' in row.keys() else ''
    if file_path:
        return os.path.basename(file_path)

    filename = ''
    for key in ('source_filename', 'blotter_filename'):
        if key in row.keys() and (row[key] or '').strip():
            filename = row[key].strip()
            break
    return os.path.basename(filename) if filename else None


def _charge_explainer_slug_map(conn, records):
    incident_types = []
    for record in records or []:
        incident_type = (record['incident_type'] or '').strip()
        if incident_type and incident_type not in incident_types:
            incident_types.append(incident_type)
    if not incident_types:
        return {}

    placeholders = ','.join('?' for _ in incident_types)
    rows = conn.execute(
        f'''
        SELECT incident_type, slug
        FROM charge_explainers
        WHERE published = 1
          AND incident_type IN ({placeholders})
        ''',
        incident_types,
    ).fetchall()
    return {row['incident_type']: row['slug'] for row in rows}


def _safe_json_loads(value, default):
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


from utils.app_settings import (  # moved to utils/app_settings.py
    _app_setting_raw,
    _app_setting_bool,
    _app_setting_int,
    _app_setting_text,
    _save_app_setting,
)


def _admin_login_max_attempts(conn=None) -> int:
    spec = APP_SETTING_SPECS['admin_login_max_attempts']
    return _app_setting_int('admin_login_max_attempts', spec['default'], spec['min'], spec['max'], conn=conn)


def _admin_login_window_minutes(conn=None) -> int:
    spec = APP_SETTING_SPECS['admin_login_window_minutes']
    return _app_setting_int('admin_login_window_minutes', spec['default'], spec['min'], spec['max'], conn=conn)


def _admin_login_lockout_minutes(conn=None) -> int:
    spec = APP_SETTING_SPECS['admin_login_lockout_minutes']
    return _app_setting_int('admin_login_lockout_minutes', spec['default'], spec['min'], spec['max'], conn=conn)


def _max_upload_mb(conn=None) -> int:
    spec = APP_SETTING_SPECS['max_upload_mb']
    return _app_setting_int('max_upload_mb', spec['default'], spec['min'], spec['max'], conn=conn)


def _ingest_alert_repeat_hours(conn=None) -> int:
    spec = APP_SETTING_SPECS['ingest_alert_repeat_hours']
    return _app_setting_int('ingest_alert_repeat_hours', spec['default'], spec['min'], spec['max'], conn=conn)


def _donations_enabled(conn=None):
    return _app_setting_bool('donations_enabled', bool(getattr(config, 'DONATIONS_ENABLED', False)), conn=conn)


def _winter_storm_banner_config(conn=None):
    banner = dict(WINTER_STORM_SUPPORT_BANNER_DEFAULTS)
    banner['enabled'] = _app_setting_bool(
        'winter_storm_banner_enabled',
        bool(WINTER_STORM_SUPPORT_BANNER_DEFAULTS['enabled']),
        conn=conn,
    )
    banner['headline'] = _app_setting_text(
        'winter_storm_banner_headline',
        WINTER_STORM_SUPPORT_BANNER_DEFAULTS['headline'],
        max_length=APP_SETTING_SPECS['winter_storm_banner_headline']['max_length'],
        conn=conn,
    )
    banner['body'] = _app_setting_text(
        'winter_storm_banner_body',
        WINTER_STORM_SUPPORT_BANNER_DEFAULTS['body'],
        max_length=APP_SETTING_SPECS['winter_storm_banner_body']['max_length'],
        conn=conn,
    )
    return banner


def _apply_runtime_app_settings(conn=None) -> None:
    app.config['MAX_CONTENT_LENGTH'] = _max_upload_mb(conn=conn) * 1024 * 1024


def _settings_form_values(conn):
    values = {}
    for key, spec in APP_SETTING_SPECS.items():
        if spec['type'] == 'bool':
            values[key] = _app_setting_bool(key, spec['default'], conn=conn)
        elif spec['type'] == 'int':
            values[key] = _app_setting_int(key, spec['default'], spec.get('min'), spec.get('max'), conn=conn)
        elif spec['type'] == 'text':
            values[key] = _app_setting_text(key, spec['default'], spec.get('max_length'), conn=conn)
    return values


def _coerce_setting_value(key: str, raw_value):
    spec = APP_SETTING_SPECS[key]
    if spec['type'] == 'bool':
        return str(raw_value or '').strip().lower() in {'1', 'true', 'yes', 'on'}
    if spec['type'] == 'int':
        try:
            value = int(str(raw_value or '').strip())
        except (TypeError, ValueError):
            raise ValueError(f"{spec['label']} must be a whole number.")
        if spec.get('min') is not None and value < spec['min']:
            raise ValueError(f"{spec['label']} must be at least {spec['min']}.")
        if spec.get('max') is not None and value > spec['max']:
            raise ValueError(f"{spec['label']} must be at most {spec['max']}.")
        return value
    if spec['type'] == 'text':
        value = str(raw_value or '').strip()
        if spec.get('max_length') is not None and len(value) > spec['max_length']:
            raise ValueError(f"{spec['label']} must be {spec['max_length']} characters or fewer.")
        return value
    raise ValueError('Unsupported setting type.')


_apply_runtime_app_settings()


def _donation_currency():
    return (getattr(config, 'DONATION_CURRENCY', 'usd') or 'usd').strip().lower() or 'usd'


def _donation_min_cents():
    try:
        value = int(getattr(config, 'DONATION_MIN_CENTS', 500))
    except (TypeError, ValueError):
        value = 500
    return max(100, value)


def _donation_max_cents():
    return max(_donation_min_cents(), 500000)


def _allowed_donation_amounts():
    raw = getattr(config, 'DONATION_SUGGESTED_AMOUNTS_CENTS', (500, 1500, 2500, 5000))
    amounts = []
    for value in raw:
        try:
            amount = int(value)
        except (TypeError, ValueError):
            continue
        if _donation_min_cents() <= amount <= _donation_max_cents():
            amounts.append(amount)
    if not amounts:
        amounts = [amount for amount in (500, 1500, 2500, 5000) if amount >= _donation_min_cents()]
    return tuple(sorted(set(amounts)))


def _donation_campaign_context(raw_campaign=''):
    campaign = (raw_campaign or '').strip().lower()
    if campaign == 'bondsman_command_center':
        return {
            'key': 'bondsman_command_center',
            'badge': 'Bondsman Pro',
            'headline': 'Unlock the Bondsman Command Center',
            'description': 'Activate the subscriber-only bondsman workspace for defendant watchlists, booking alerts, lead claiming, and client check-ins.',
            'funds': [
                'Live defendant watchlist matching against fresh jail bookings',
                'Private lead claiming and active case management',
                'Hosted client check-in links with selfie and GPS collection',
            ],
        }
    if campaign == 'winter_storm':
        return {
            'key': 'winter_storm',
            'badge': 'Winter Storm Response',
            'headline': 'Fund Montana winter storm reporting and emergency follow-up',
            'description': 'Direct support helps Montana Blotter keep storm-related dispatch coverage, county emergency updates, and public-records follow-up visible statewide.',
            'funds': [
                'Dispatch and county emergency monitoring during severe weather',
                'Storm-related county, road-closure, and response coverage',
                'Infrastructure costs to keep public pages online during traffic spikes',
            ],
        }
    return {
        'key': '',
        'badge': 'Support',
        'headline': 'Support Independent Montana Public Safety Coverage',
        'description': 'Your donation helps keep Montana Blotter free, searchable, and available to the public every day.',
        'funds': [
            'Daily data ingestion and archive maintenance',
            'Public search and county-level reporting pages',
            'Reliability, hosting, and operations costs',
        ],
    }


def _stripe_keys():
    return {
        'secret_key': (getattr(config, 'STRIPE_SECRET_KEY', '') or '').strip(),
        'publishable_key': (getattr(config, 'STRIPE_PUBLISHABLE_KEY', '') or '').strip(),
        'webhook_secret': (getattr(config, 'STRIPE_WEBHOOK_SECRET', '') or '').strip(),
    }


def _stripe_ready_for_checkout():
    keys = _stripe_keys()
    return bool(stripe and keys['secret_key'] and keys['publishable_key'])


def _stripe_ready_for_webhooks():
    keys = _stripe_keys()
    return bool(stripe and keys['secret_key'] and keys['webhook_secret'])


def _monthly_subscription_link():
    return (
        (getattr(config, 'STRIPE_MONTHLY_SUBSCRIPTION_LINK', '') or '').strip()
        or 'https://buy.stripe.com/28E14nfDS4O0gUa9KB8EM04'
    )


def _donation_email_hash(email):
    normalized = (email or '').strip().lower()
    if not normalized:
        return ''
    return hashlib.sha256(normalized.encode()).hexdigest()[:16]


def _is_bondsman_subscription_source(source):
    normalized = (source or '').strip().lower()
    return normalized in {
        'bondsman_command_center',
        'bondsman_account',
        'bondsman_upgrade',
    }


def _set_public_user_subscription_state(
    conn,
    *,
    public_user_id=None,
    email='',
    is_subscribed=False,
    subscriber_plan='free',
    stripe_subscription_id='',
    subscription_status='',
):
    target_user_id = int(public_user_id) if public_user_id else None
    normalized_email = (email or '').strip().lower()
    if target_user_id is None and normalized_email:
        row = conn.execute(
            'SELECT id FROM public_users WHERE email = ?',
            (normalized_email,),
        ).fetchone()
        if row:
            target_user_id = int(row['id'])
    if target_user_id is None:
        return

    conn.execute(
        '''
        UPDATE public_users
        SET is_subscribed = ?,
            subscriber_plan = ?,
            stripe_subscription_id = CASE
                WHEN ? != '' THEN ?
                WHEN ? = 0 THEN ''
                ELSE stripe_subscription_id
            END,
            subscription_status = ?,
            subscription_activated_at = CASE
                WHEN ? = 1 THEN COALESCE(subscription_activated_at, datetime('now'))
                ELSE subscription_activated_at
            END,
            subscription_canceled_at = CASE
                WHEN ? = 0 THEN datetime('now')
                ELSE NULL
            END
        WHERE id = ?
        ''',
        (
            1 if is_subscribed else 0,
            (subscriber_plan or 'free').strip() or 'free',
            (stripe_subscription_id or '').strip(),
            (stripe_subscription_id or '').strip(),
            1 if is_subscribed else 0,
            (subscription_status or '').strip()[:40],
            1 if is_subscribed else 0,
            1 if is_subscribed else 0,
            target_user_id,
        ),
    )


def _sync_public_user_subscription_from_donations(conn, public_user_id, email):
    email_hash = _donation_email_hash(email)
    if not email_hash:
        return
    row = conn.execute(
        '''
        SELECT provider_subscription_id, status, source
        FROM donations
        WHERE email_hash = ?
          AND mode = 'monthly'
          AND status = 'succeeded'
        ORDER BY datetime(updated_at) DESC, datetime(created_at) DESC
        LIMIT 1
        ''',
        (email_hash,),
    ).fetchone()
    if row and _is_bondsman_subscription_source(row['source']):
        _set_public_user_subscription_state(
            conn,
            public_user_id=public_user_id,
            email=email,
            is_subscribed=True,
            subscriber_plan='bondsman_pro',
            stripe_subscription_id=row['provider_subscription_id'] or '',
            subscription_status=row['status'] or 'active',
        )


    snapshot = {
        'schema_ready': True,
        'donations_enabled': _donations_enabled(),
        'stripe_checkout_ready': _stripe_ready_for_checkout(),
        'stripe_webhook_ready': _stripe_ready_for_webhooks(),
        'webhook_events_24h': 0,
        'webhook_errors_24h': 0,
        'stale_webhook_events_10m': 0,
        'last_webhook_received_at': None,
        'last_webhook_processed_at': None,
        'launch_ready': False,
    }

    conn = get_db()
    try:
        conn.execute('SELECT 1 FROM donations LIMIT 1').fetchone()
        conn.execute('SELECT 1 FROM payment_webhook_events LIMIT 1').fetchone()

        row = conn.execute(
            '''
            SELECT
                COUNT(*) AS webhook_events_24h,
                COALESCE(SUM(CASE WHEN error IS NOT NULL AND error != '' THEN 1 ELSE 0 END), 0) AS webhook_errors_24h,
                COALESCE(SUM(CASE WHEN processed = 0 AND created_at <= datetime('now', '-10 minutes') THEN 1 ELSE 0 END), 0) AS stale_webhook_events_10m,
                MAX(created_at) AS last_webhook_received_at,
                MAX(CASE WHEN processed = 1 AND (error IS NULL OR error = '') THEN processed_at END) AS last_webhook_processed_at
            FROM payment_webhook_events
            WHERE created_at >= datetime('now', '-24 hours')
            '''
        ).fetchone()
        if row:
            snapshot.update(dict(row))
    except sqlite3.OperationalError:
        snapshot['schema_ready'] = False
    finally:
        conn.close()

    snapshot['launch_ready'] = bool(
        snapshot['schema_ready']
        and snapshot['donations_enabled']
        and snapshot['stripe_checkout_ready']
        and snapshot['stripe_webhook_ready']
        and int(snapshot['stale_webhook_events_10m'] or 0) == 0
    )
    return snapshot


def _apply_subscription_stripe_event(conn, event):
    """Handle Stripe webhook events for reader subscriptions (Insider / Professional)."""
    event_type = (event.get('type') or '').strip()
    data_object = (event.get('data') or {}).get('object') or {}
    metadata = data_object.get('metadata') or {}
    plan = (metadata.get('plan') or '').strip().lower()
    # Backward compat: map legacy plan names to new tiers.
    # warrant_access is NOT remapped (owner decision 2026-11-19): it is a
    # standalone warrants-only add-on plan and is stored as-is.
    if plan == 'insider':
        plan = 'plus'
    elif plan == 'professional':
        plan = 'pro'
    # If no plan in metadata (Payment Links), derive from subscription metadata later
    public_user_id = (metadata.get('public_user_id') or '').strip()
    subscription_id = ''
    customer_id = ''
    status = ''

    # For Payment Link fallback: client_reference_id carries the user ID
    if not public_user_id or not public_user_id.isdigit():
        public_user_id = (data_object.get('client_reference_id') or '').strip()

    if event_type in {'checkout.session.completed', 'checkout.session.async_payment_succeeded'}:
        subscription_id = (data_object.get('subscription') or '').strip()
        customer_id = (data_object.get('customer') or '').strip()
        if public_user_id.isdigit() and plan in {'plus', 'pro', 'warrant_access'}:
            try:
                from services.monetization.funnel import log_event
                log_event(
                    'checkout_completed',
                    source='stripe:checkout.completed',
                    page_path='/checkout',
                    plan=plan,
                )
            except Exception:
                pass
            conn.execute(
                '''
                UPDATE public_users
                SET is_subscribed = 1,
                    subscriber_plan = ?,
                    stripe_subscription_id = ?,
                    subscription_status = 'active',
                    subscription_activated_at = COALESCE(subscription_activated_at, datetime('now'))
                WHERE id = ?
                ''',
                (plan, subscription_id, int(public_user_id)),
            )
            conn.execute(
                '''
                INSERT INTO subscription_events (user_id, stripe_event_id, event_type, payload_json)
                VALUES (?, ?, ?, ?)
                ''',
                (int(public_user_id), event.get('id'), event_type, json.dumps(data_object)),
            )
            # Auto-provision a Pro API key
            if plan == 'pro':
                try:
                    from init_db import ensure_api_auth_schema
                    from services.api.auth import create_client
                    ensure_api_auth_schema(conn)
                    plaintext, client_id = create_client(
                        conn,
                        name=f'pro_user_{public_user_id}_auto',
                        tier='pro',
                    )
                    print(f"✅ Auto-provisioned Pro API key for user {public_user_id}")
                except Exception as exc:
                    print(f"⚠️ Failed to auto-provision API key for user {public_user_id}: {exc}")
    elif event_type == 'invoice.paid':
        subscription_id = (data_object.get('subscription') or '').strip()
        if subscription_id:
            conn.execute(
                '''
                UPDATE public_users
                SET subscription_status = 'active',
                    subscription_activated_at = COALESCE(subscription_activated_at, datetime('now'))
                WHERE stripe_subscription_id = ?
                ''',
                (subscription_id,),
            )
    elif event_type == 'invoice.payment_failed':
        subscription_id = (data_object.get('subscription') or '').strip()
        if subscription_id:
            conn.execute(
                '''
                UPDATE public_users
                SET subscription_status = 'past_due'
                WHERE stripe_subscription_id = ?
                ''',
                (subscription_id,),
            )
            try:
                from services.monetization.dunning import notify_payment_failed
                notify_payment_failed(
                    conn,
                    subscription_id,
                    data_object,
                    event_id=(event.get('id') or ''),
                )
            except Exception as exc:
                print(f"⚠️ dunning payment-failed notice failed for {subscription_id}: {exc}")
    elif event_type in {'customer.subscription.deleted', 'customer.subscription.updated'}:
        subscription_id = (data_object.get('id') or '').strip()
        status = (data_object.get('status') or '').strip().lower()
        if subscription_id:
            if status in {'active', 'trialing'}:
                conn.execute(
                    '''
                    UPDATE public_users
                    SET is_subscribed = 1,
                        subscription_status = ?
                    WHERE stripe_subscription_id = ?
                    ''',
                    (status, subscription_id),
                )
            elif status in {'past_due', 'unpaid', 'paused'}:
                # Non-terminal: Stripe is still retrying. Keep access and keep
                # stripe_subscription_id so a later invoice.paid can restore the
                # row; blanking it here orphaned subscribers permanently.
                conn.execute(
                    '''
                    UPDATE public_users
                    SET subscription_status = ?
                    WHERE stripe_subscription_id = ?
                    ''',
                    (status, subscription_id),
                )
            else:
                if event_type == 'customer.subscription.deleted':
                    try:
                        from services.monetization.dunning import notify_access_ended
                        notify_access_ended(
                            conn,
                            subscription_id,
                            plan=plan,
                            event_id=(event.get('id') or ''),
                        )
                    except Exception as exc:
                        print(f"⚠️ dunning access-ended notice failed for {subscription_id}: {exc}")
                conn.execute(
                    '''
                    UPDATE public_users
                    SET is_subscribed = 0,
                        subscriber_plan = 'free',
                        stripe_subscription_id = '',
                        subscription_status = ?,
                        subscription_canceled_at = datetime('now')
                    WHERE stripe_subscription_id = ?
                    ''',
                    (status or 'canceled', subscription_id),
                )



def _apply_disposition_api_stripe_event(conn, event):
    """Handle Stripe webhook events for disposition_api subscriptions.

    On checkout.session.completed: provision a new api_data_tokens row with
    tier='disposition' for the public_user, log the plaintext token in
    api_token_deliveries for email follow-up, and (best-effort) email it.

    On invoice.paid: refresh the token's is_active flag and rate limit.

    On customer.subscription.deleted/updated (non-active): deactivate the token.
    """
    event_type = (event.get('type') or '').strip()
    data_object = (event.get('data') or {}).get('object') or {}
    metadata = data_object.get('metadata') or {}

    public_user_id = (
        (data_object.get('client_reference_id') or '')
        or (metadata.get('public_user_id') or '')
    ).strip()
    customer_email = ''
    customer_details = data_object.get('customer_details') or {}
    if customer_details:
        customer_email = (customer_details.get('email') or '').strip().lower()
    if not customer_email:
        # Subscription objects carry customer email
        customer_email = (data_object.get('customer_email') or '').strip().lower()

    if event_type in {'checkout.session.completed', 'checkout.session.async_payment_succeeded'}:
        subscription_id = (data_object.get('subscription') or '').strip()
        # Resolve user
        user_row = None
        if public_user_id.isdigit():
            user_row = conn.execute(
                'SELECT id, email FROM public_users WHERE id = ?',
                (int(public_user_id),),
            ).fetchone()
        if not user_row and customer_email:
            user_row = conn.execute(
                'SELECT id, email FROM public_users WHERE LOWER(TRIM(email)) = ?',
                (customer_email,),
            ).fetchone()
        if not user_row:
            app.logger.warning('disposition_api webhook: no public_user matched for subscription=%s', subscription_id)
            return

        # If we already have an active disposition token for this subscription, refresh
        # its last_used_at so we don't issue duplicates.
        existing = None
        if subscription_id:
            existing = conn.execute(
                'SELECT id FROM api_data_tokens WHERE label = ? AND is_active = 1',
                (f'disposition:{subscription_id}',),
            ).fetchone()
        if existing:
            app.logger.info('disposition_api webhook: token already issued for subscription=%s', subscription_id)
            return

        plaintext = _new_api_token()
        token_hash = _hash_api_token(plaintext)
        token_prefix = plaintext[:12]  # 'mb_live_xxxx' — safe to display
        cur = conn.execute(
            '''
            INSERT INTO api_data_tokens
                (user_id, label, token_hash, token_prefix, tier,
                 rate_limit_per_minute, is_active)
            VALUES (?, ?, ?, ?, 'disposition', 30, 1)
            ''',
            (user_row['id'], f'disposition:{subscription_id}' if subscription_id else 'disposition',
             token_hash, token_prefix),
        )
        token_id = cur.lastrowid
        # Log the plaintext in the delivery table for email follow-up
        conn.execute(
            '''
            INSERT INTO api_token_deliveries
                (token_id, plaintext_token, public_user_id, email)
            VALUES (?, ?, ?, ?)
            ''',
            (token_id, plaintext, user_row['id'], user_row['email']),
        )
        conn.commit()
        app.logger.info(
            'disposition_api webhook: provisioned token id=%s prefix=%s for user=%s subscription=%s',
            token_id, token_prefix, user_row['id'], subscription_id,
        )
        # Best-effort email send
        try:
            from services.publishing.morning_briefing import send_email as _send_email
            _send_email(
                user_row['email'],
                'Your Montana Blotter Disposition API token',
                (
                    f'<p>Thanks for subscribing to the Montana Blotter Disposition API.</p>'
                    f'<p>Your API token is:</p>'
                    f'<pre style="background:#0f172a;color:#f1f5f9;padding:0.75rem;border-radius:6px;">{plaintext}</pre>'
                    f'<p>Pass it as <code>Authorization: Bearer &lt;token&gt;</code>. '
                    f'You get 500 lookups/day and full watchlist access. Cancel anytime from your billing receipt.</p>'
                    f'<p>Docs: <a href="https://mtblotter.com/disposition-api">/disposition-api</a></p>'
                ),
            )
            conn.execute(
                'UPDATE api_token_deliveries SET email_sent_at = datetime("now") WHERE token_id = ?',
                (token_id,),
            )
            conn.commit()
        except Exception as e:  # noqa: BLE001
            app.logger.exception('disposition_api webhook: email send failed for token id=%s: %s', token_id, e)
            try:
                conn.execute(
                    'UPDATE api_token_deliveries SET email_error = ? WHERE token_id = ?',
                    (str(e)[:500], token_id),
                )
                conn.commit()
            except Exception:
                pass
    elif event_type == 'invoice.paid':
        # Renewals — leave the token active (idempotent)
        app.logger.info('disposition_api webhook: invoice.paid (no-op for active tokens)')
    elif event_type in {'customer.subscription.deleted', 'customer.subscription.updated'}:
        subscription_id = (data_object.get('id') or '').strip()
        status = (data_object.get('status') or '').strip().lower()
        if subscription_id and status not in {'active', 'trialing'}:
            conn.execute(
                '''
                UPDATE api_data_tokens
                SET is_active = 0
                WHERE label = ? AND tier = 'disposition'
                ''',
                (f'disposition:{subscription_id}',),
            )
            conn.commit()
            app.logger.info(
                'disposition_api webhook: deactivated tokens for subscription=%s status=%s',
                subscription_id, status,
            )


def _apply_supporter_stripe_event(conn, event):
    """Handle Stripe webhook events for $1/month supporter subscriptions."""
    event_type = (event.get('type') or '').strip()
    data_object = (event.get('data') or {}).get('object') or {}
    metadata = data_object.get('metadata') or {}
    email = (metadata.get('email') or '').strip().lower()
    subscription_id = (data_object.get('subscription') or data_object.get('id') or '').strip()

    if not email:
        # Try to extract email from customer_details on checkout.session.completed
        customer_details = data_object.get('customer_details') or {}
        email = (customer_details.get('email') or '').strip().lower()

    if not email:
        return

    if event_type in {'checkout.session.completed', 'checkout.session.async_payment_succeeded'}:
        # Activate: insert or update subscriber as supporter
        conn.execute(
            '''
            UPDATE subscribers
            SET subscriber_plan = 'supporter',
                subscription_status = 'active',
                updated_at = datetime('now')
            WHERE email = ?
            ''',
            (email,),
        )
        conn.commit()
        app.logger.info('supporter webhook: activated for email=%s subscription=%s', email, subscription_id)

    elif event_type in {'customer.subscription.deleted', 'customer.subscription.updated'}:
        status = (data_object.get('status') or '').strip()
        if status in {'canceled', 'past_due', 'unpaid'}:
            conn.execute(
                '''
                UPDATE subscribers
                SET subscriber_plan = 'free',
                    subscription_status = 'cancelled',
                    updated_at = datetime('now')
                WHERE email = ? AND subscriber_plan = 'supporter'
                ''',
                (email,),
            )
            conn.commit()
            app.logger.info('supporter webhook: deactivated for email=%s status=%s', email, status)


def _apply_name_removal_stripe_event(conn, event):
    """Handle Stripe webhook events for paid name-removal requests.

    On a completed one-time payment, the linked name_suppression_requests row is
    marked 'paid' and the Stripe payment id is recorded. SUPPRESSION IS NOT
    AUTO-APPLIED — a human must review and approve in /admin/name-removals so the
    redaction matches the verified request (and complies with the removal policy).
    """
    event_type = (event.get('type') or '').strip()
    if event_type not in {'checkout.session.completed', 'checkout.session.async_payment_succeeded'}:
        return
    data_object = (event.get('data') or {}).get('object') or {}
    metadata = data_object.get('metadata') or {}
    if (metadata.get('flow') or '').strip() != 'name_removal':
        return
    request_id = (metadata.get('request_id') or '').strip()
    session_id = (data_object.get('id') or '').strip()
    payment_id = (data_object.get('payment_intent') or '').strip()
    if not request_id or not request_id.isdigit():
        # Fall back to client_reference_id (numeric request id)
        crid = (data_object.get('client_reference_id') or '').strip()
        if crid.isdigit():
            request_id = crid
    if not request_id or not request_id.isdigit():
        app.logger.warning('name_removal webhook: no request_id in event %s', event.get('id'))
        return
    conn.execute(
        '''UPDATE name_suppression_requests
           SET status = 'paid',
               stripe_session_id = COALESCE(?, stripe_session_id),
               stripe_payment_id = COALESCE(?, stripe_payment_id)
           WHERE id = ? AND status IN ('pending', 'paid')''',
        (session_id or None, payment_id or None, int(request_id)),
    )
    conn.commit()
    app.logger.info('name_removal webhook: request %s marked paid (review required)', request_id)


def _apply_stripe_event(conn, event, event_source='/webhooks/stripe', event_ip_hash='', event_referrer=''):
    event_type = (event.get('type') or '').strip()
    data_object = (event.get('data') or {}).get('object') or {}
    metadata = data_object.get('metadata') or {}
    if (metadata.get('flow') or '').strip() == 'bail_ad':
        return
    if (metadata.get('flow') or '').strip() == 'lawyer_ad':
        return

    if (metadata.get('flow') or '').strip() == 'sponsored_listing':
        from blueprints.sponsored_listings import apply_stripe_sponsored_event
        apply_stripe_sponsored_event(conn, event)
        return
    if (metadata.get('flow') or '').strip() == 'subscription':
        _apply_subscription_stripe_event(conn, event)
        return
    if (metadata.get('flow') or '').strip() == 'warrant_access':
        _apply_subscription_stripe_event(conn, event)
        return
    if (metadata.get('flow') or '').strip() == 'name_removal':
        _apply_name_removal_stripe_event(conn, event)
        return
    if (metadata.get('flow') or '').strip() == 'disposition_api':
        _apply_disposition_api_stripe_event(conn, event)
        return
    if (metadata.get('tier') or '').strip() == 'supporter':
        _apply_supporter_stripe_event(conn, event)
        return
    if not event_type:
        return

    # Fallback: detect Payment Link subscription checkouts that have no 'flow' metadata.
    # Stripe Payment Links don't auto-include custom metadata on checkout sessions unless
    # explicitly configured in the dashboard. Payment Links pass the user ID via
    # client_reference_id; programmatic subscription checkouts use metadata.public_user_id
    # instead, so a numeric client_reference_id + non-empty subscription field uniquely
    # identifies this flow.
    if event_type in {'checkout.session.completed', 'checkout.session.async_payment_succeeded'}:
        _cr = (data_object.get('client_reference_id') or '').strip()
        if _cr.isdigit() and (data_object.get('subscription') or '').strip():
            _apply_subscription_stripe_event(conn, event)
            return

    # Fallback: route subscription/invoice lifecycle events when those events lack flow
    # metadata (subscription objects don't carry checkout metadata).
    if event_type in {'customer.subscription.updated', 'customer.subscription.deleted', 'invoice.paid', 'invoice.payment_failed'}:
        _sub_id = (data_object.get('subscription') or data_object.get('id') or '').strip()
        if _sub_id:
            try:
                _plan_row = conn.execute(
                    "SELECT id, subscriber_plan FROM public_users WHERE stripe_subscription_id = ? AND subscriber_plan IN ('plus', 'pro', 'warrant_access')",
                    (_sub_id,),
                ).fetchone()
                if _plan_row:
                    _apply_subscription_stripe_event(conn, event)
                    return
            except Exception:
                pass

    if event_type in {'checkout.session.completed', 'checkout.session.async_payment_succeeded', 'checkout.session.expired', 'checkout.session.async_payment_failed'}:
        session_id = (data_object.get('id') or '').strip()
        if session_id:
            stripe_mode = (data_object.get('mode') or '').strip()
            mode = 'monthly' if stripe_mode == 'subscription' else 'one_time'
            mapped_status = {
                'checkout.session.completed': 'succeeded',
                'checkout.session.async_payment_succeeded': 'succeeded',
                'checkout.session.expired': 'canceled',
                'checkout.session.async_payment_failed': 'failed',
            }[event_type]
            amount_cents = int(data_object.get('amount_total') or 0)
            currency = (data_object.get('currency') or _donation_currency()).lower()
            metadata = data_object.get('metadata') or {}
            source = (metadata.get('source') or '').strip()[:80]
            donor_name = (metadata.get('donor_name') or '').strip()[:120]
            public_user_id = (metadata.get('public_user_id') or '').strip()
            customer_details = data_object.get('customer_details') or {}
            customer_email = (customer_details.get('email') or '').strip().lower()
            email_hash = _donation_email_hash(customer_details.get('email') or '')
            payment_intent_id = data_object.get('payment_intent')
            subscription_id = data_object.get('subscription')

            existing = conn.execute(
                'SELECT amount_cents FROM donations WHERE provider_session_id = ?',
                (session_id,),
            ).fetchone()
            if amount_cents <= 0 and existing:
                amount_cents = int(existing['amount_cents'] or 0)

            conn.execute(
                '''
                INSERT INTO donations (
                    provider, mode, status, amount_cents, currency, email_hash, donor_name, source,
                    provider_session_id, provider_payment_intent_id, provider_subscription_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider_session_id) DO UPDATE SET
                    mode = excluded.mode,
                    status = excluded.status,
                    amount_cents = CASE
                        WHEN excluded.amount_cents > 0 THEN excluded.amount_cents
                        ELSE donations.amount_cents
                    END,
                    currency = excluded.currency,
                    email_hash = CASE
                        WHEN excluded.email_hash != '' THEN excluded.email_hash
                        ELSE donations.email_hash
                    END,
                    donor_name = CASE
                        WHEN excluded.donor_name != '' THEN excluded.donor_name
                        ELSE donations.donor_name
                    END,
                    source = CASE
                        WHEN excluded.source != '' THEN excluded.source
                        ELSE donations.source
                    END,
                    provider_payment_intent_id = COALESCE(excluded.provider_payment_intent_id, donations.provider_payment_intent_id),
                    provider_subscription_id = COALESCE(excluded.provider_subscription_id, donations.provider_subscription_id),
                    updated_at = datetime('now')
                ''',
                (
                    'stripe',
                    mode,
                    mapped_status,
                    amount_cents,
                    currency,
                    email_hash,
                    donor_name,
                    source,
                    session_id,
                    payment_intent_id,
                    subscription_id,
                ),
            )

            if mode == 'monthly' and _is_bondsman_subscription_source(source):
                if mapped_status == 'succeeded':
                    _set_public_user_subscription_state(
                        conn,
                        public_user_id=int(public_user_id) if public_user_id.isdigit() else None,
                        email=customer_email,
                        is_subscribed=True,
                        subscriber_plan='bondsman_pro',
                        stripe_subscription_id=subscription_id or '',
                        subscription_status='active',
                    )
                elif mapped_status in {'failed', 'canceled'}:
                    _set_public_user_subscription_state(
                        conn,
                        public_user_id=int(public_user_id) if public_user_id.isdigit() else None,
                        email=customer_email,
                        is_subscribed=False,
                        subscriber_plan='free',
                        stripe_subscription_id='',
                        subscription_status=mapped_status,
                    )

            if mapped_status in {'succeeded', 'failed', 'canceled'}:
                conn.execute(
                    '''
                    INSERT INTO donation_events (
                        event_type, source, page_path, ip_hash, referrer, amount_cents
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ''',
                    (
                        'checkout_success' if mapped_status == 'succeeded' else 'checkout_cancel',
                        source,
                        (event_source or '/webhooks/stripe')[:255],
                        (event_ip_hash or '')[:64],
                        (event_referrer or '')[:500],
                        amount_cents if amount_cents > 0 else None,
                    ),
                )

    elif event_type in {'customer.subscription.updated', 'customer.subscription.deleted'}:
        subscription_id = (data_object.get('id') or '').strip()
        status = (data_object.get('status') or '').strip().lower()
        if subscription_id:
            mapped_status = 'succeeded' if status in {'active', 'trialing', 'past_due'} else 'canceled'
            conn.execute(
                '''
                UPDATE donations
                SET status = ?, updated_at = datetime('now')
                WHERE provider = 'stripe' AND provider_subscription_id = ?
                ''',
                (mapped_status, subscription_id),
            )
            if mapped_status == 'canceled':
                conn.execute(
                    '''
                    UPDATE public_users
                    SET is_subscribed = 0,
                        subscriber_plan = 'free',
                        stripe_subscription_id = '',
                        subscription_status = ?,
                        subscription_canceled_at = datetime('now')
                    WHERE stripe_subscription_id = ?
                    ''',
                    (status or 'canceled', subscription_id),
                )
            else:
                conn.execute(
                    '''
                    UPDATE public_users
                    SET is_subscribed = 1,
                        subscriber_plan = CASE
                            WHEN subscriber_plan IN ('warrant_access', 'insider', 'professional') THEN subscriber_plan
                            ELSE 'bondsman_pro'
                        END,
                        subscription_status = ?,
                        subscription_activated_at = COALESCE(subscription_activated_at, datetime('now'))
                    WHERE stripe_subscription_id = ?
                    ''',
                    (status or 'active', subscription_id),
                )

    elif event_type == 'charge.refunded':
        payment_intent_id = (data_object.get('payment_intent') or '').strip()
        if payment_intent_id:
            conn.execute(
                '''
                UPDATE donations
                SET status = 'refunded', updated_at = datetime('now')
                WHERE provider = 'stripe' AND provider_payment_intent_id = ?
                ''',
                (payment_intent_id,),
            )


def _iso_lastmod(value):
    if not value:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d', '%m/%d/%y'):
        try:
            return datetime.strptime(value[:19], fmt).strftime('%Y-%m-%d')
        except (ValueError, TypeError):
            continue
    return None


def _build_like_clause(columns, terms):
    clauses = []
    params = []
    for term in terms:
        like_value = f'%{term}%'
        clauses.append('(' + ' OR '.join(f'{column} LIKE ?' for column in columns) + ')')
        params.extend([like_value] * len(columns))
    return ' OR '.join(clauses), params


def _pattern_clause(pattern_slug: str, alias: str = 'records'):
    pattern = PATTERN_DEFINITIONS.get(pattern_slug)
    if not pattern:
        raise KeyError(pattern_slug)
    columns = [
        f'LOWER(COALESCE({alias}.incident_type, \'\'))',
        f'LOWER(COALESCE({alias}.incident, \'\'))',
        f'LOWER(COALESCE({alias}.details, \'\'))',
    ]
    clauses = []
    params = []
    for term in pattern['terms']:
        clauses.append('(' + ' OR '.join(f'{column} LIKE ?' for column in columns) + ')')
        params.extend([f'%{term.lower()}%'] * len(columns))
    return '(' + ' OR '.join(clauses) + ')', params


def _pattern_links_for_county(county_slug: str):
    return [
        {
            'label': pattern['label'],
            'short_label': pattern['short_label'],
            'href': f"/patterns/{pattern['slug']}/{county_slug}",
        }
        for pattern in PATTERN_DEFINITIONS.values()
    ]


def _annotate_posts_for_pattern(conn, posts):
    return _annotate_posts_with_confidence(conn, posts)


def _top_pattern_pages(conn, limit=6):
    candidates = []
    for pattern in PATTERN_DEFINITIONS.values():
        where_sql, params = _pattern_clause(pattern['slug'], 'records')
        rows = conn.execute(
            f'''
            SELECT records.county, COUNT(*) AS record_count, MAX(records.date) AS last_seen
            FROM records
            WHERE {where_sql}
              AND records.county IS NOT NULL
              AND records.county != ''
            GROUP BY records.county
            ORDER BY record_count DESC, records.county ASC
            LIMIT 4
            ''',
            params,
        ).fetchall()
        for row in rows:
            county_slug = _county_slug_for_name(row['county'])
            if not county_slug:
                continue
            candidates.append({
                'pattern_slug': pattern['slug'],
                'pattern_label': pattern['label'],
                'pattern_short_label': pattern['short_label'],
                'county': row['county'],
                'county_slug': county_slug,
                'record_count': row['record_count'],
                'last_seen': row['last_seen'],
                'href': f"/patterns/{pattern['slug']}/{county_slug}",
            })

    candidates.sort(
        key=lambda item: (-item['record_count'], item['pattern_label'], item['county'])
    )
    return candidates[:limit]


def _related_pattern_pages_for_post(records, county_slug=None):
    matched_pages = []
    for pattern in PATTERN_DEFINITIONS.values():
        hit_count = 0
        for record in records:
            haystack_parts = [
                record['incident_type'] if 'incident_type' in record.keys() else '',
                record['incident'] if 'incident' in record.keys() else '',
                record['details'] if 'details' in record.keys() else '',
            ]
            haystack = ' '.join(part for part in haystack_parts if part).lower()
            if any(term.lower() in haystack for term in pattern['terms']):
                hit_count += 1

        if hit_count == 0:
            continue

        href = (
            f"/patterns/{pattern['slug']}/{county_slug}"
            if county_slug else
            f"/patterns/{pattern['slug']}"
        )
        matched_pages.append({
            'label': pattern['label'],
            'short_label': pattern['short_label'],
            'description': pattern['description'],
            'hit_count': hit_count,
            'href': href,
        })

    matched_pages.sort(key=lambda item: (-item['hit_count'], item['label']))
    return matched_pages


def _pattern_target_meta(target_path):
    path = (target_path or '').strip()
    if not path:
        return None
    parsed = urlparse(path)
    clean_path = (parsed.path or path).strip()
    parts = [segment for segment in clean_path.split('/') if segment]
    if len(parts) < 2 or parts[0] != 'patterns':
        return None
    pattern_slug = parts[1]
    if pattern_slug not in PATTERN_DEFINITIONS:
        return None
    county_slug = parts[2] if len(parts) > 2 else None
    return {
        'pattern_slug': pattern_slug,
        'county_slug': county_slug,
        'target_path': clean_path,
    }


def _pattern_page_context(conn, pattern_slug: str, county=None):
    pattern = PATTERN_DEFINITIONS.get(pattern_slug)
    if not pattern:
        return None

    record_where, record_params = _pattern_clause(pattern_slug, 'records')
    where_clauses = [record_where]
    where_params = list(record_params)

    county_name = None
    county_slug = None
    if county:
        county_name = county['name']
        county_slug = county['slug']
        where_clauses.append('records.county = ?')
        where_params.append(county_name)

    where_sql = ' AND '.join(where_clauses)

    total_records = conn.execute(
        f'SELECT COUNT(*) FROM records WHERE {where_sql}',
        where_params,
    ).fetchone()[0]

    last_seen_row = conn.execute(
        f'SELECT MAX(date) AS last_seen FROM records WHERE {where_sql}',
        where_params,
    ).fetchone()
    last_seen = last_seen_row['last_seen'] if last_seen_row else None

    top_incidents = conn.execute(
        f'''
        SELECT COALESCE(NULLIF(records.incident_type, ''), NULLIF(records.incident, ''), 'Incident') AS incident_type,
               COUNT(*) AS count
        FROM records
        WHERE {where_sql}
        GROUP BY COALESCE(NULLIF(records.incident_type, ''), NULLIF(records.incident, ''), 'Incident')
        ORDER BY count DESC, incident_type ASC
        LIMIT 8
        ''',
        where_params,
    ).fetchall()

    top_counties = []
    if not county:
        top_counties = conn.execute(
            f'''
            SELECT records.county, COUNT(*) AS count
            FROM records
            WHERE {where_sql}
              AND records.county IS NOT NULL
              AND records.county != ''
            GROUP BY records.county
            ORDER BY count DESC, records.county ASC
            LIMIT 8
            ''',
            where_params,
        ).fetchall()

    recent_records = conn.execute(
        f'''
        SELECT
            records.id,
            records.date,
            records.time,
            COALESCE(NULLIF(records.incident_type, ''), NULLIF(records.incident, ''), 'Incident') AS incident_label,
            records.location,
            posts.id AS post_id
        FROM records
        LEFT JOIN posts ON posts.blotter_id = records.blotter_id
        WHERE {where_sql}
        ORDER BY records.date DESC, records.time DESC, records.id DESC
        LIMIT 12
        ''',
        where_params,
    ).fetchall()
    recent_records = _annotate_recent_records(conn, recent_records)

    post_params = list(record_params)
    post_sql = f'''
        SELECT DISTINCT posts.*, blotters.county AS blotter_county
        FROM posts
        JOIN records ON records.blotter_id = posts.blotter_id
        JOIN blotters ON blotters.id = posts.blotter_id
        WHERE {record_where}
    '''
    if county_name:
        post_sql += ' AND posts.county = ?'
        post_params.append(county_name)
    post_sql += ' ORDER BY posts.incident_date DESC, posts.created_at DESC LIMIT 8'
    related_posts = conn.execute(post_sql, post_params).fetchall()
    related_posts = _annotate_posts_for_pattern(conn, related_posts)

    source_method_sql = f'''
        SELECT COALESCE(NULLIF(blotters.source_type, ''), 'pdf') AS source_type,
               COUNT(DISTINCT posts.id) AS count
        FROM posts
        JOIN records ON records.blotter_id = posts.blotter_id
        JOIN blotters ON blotters.id = posts.blotter_id
        WHERE {record_where}
    '''
    source_method_params = list(record_params)
    if county_name:
        source_method_sql += ' AND posts.county = ?'
        source_method_params.append(county_name)
    source_method_sql += '''
        GROUP BY COALESCE(NULLIF(blotters.source_type, ''), 'pdf')
        ORDER BY count DESC, source_type ASC
        LIMIT 4
    '''
    source_method_rows = conn.execute(source_method_sql, source_method_params).fetchall()

    sample_counties = []
    if top_counties:
        for row in top_counties:
            slug = _county_slug_for_name(row['county'])
            if slug:
                sample_counties.append({
                    'name': row['county'],
                    'slug': slug,
                    'count': row['count'],
                })

    title = pattern['title_county'].format(county=county_name) if county_name else pattern['title_statewide']
    meta_description = pattern['meta_county'].format(county=county_name) if county_name else pattern['meta_statewide']
    canonical_url = (
        f'{BASE_URL}/patterns/{pattern_slug}/{county_slug}'
        if county_slug else
        f'{BASE_URL}/patterns/{pattern_slug}'
    )

    return {
        'pattern': pattern,
        'county': county,
        'county_name': county_name,
        'county_slug': county_slug,
        'title': title,
        'meta_description': meta_description,
        'canonical_url': canonical_url,
        'total_records': total_records,
        'last_seen': last_seen,
        'top_incidents': top_incidents,
        'top_counties': sample_counties,
        'recent_records': recent_records,
        'related_posts': related_posts,
        'source_methods': _source_method_rollup(source_method_rows),
        'page_last_updated': last_seen,
        'pattern_links': _pattern_links_for_county(county_slug) if county_slug else [],
    }


def _source_method_label(source_key):
    labels = {
        'imap_pdf': 'Email PDF',
        'imap_text': 'Email Body',
        'local_pdf': 'Manual Upload',
        'crimemapping': 'CrimeMapping',
        'pdf': 'Imported PDF',
        'text': 'Text Blotter',
    }
    normalized = (source_key or 'pdf').strip() or 'pdf'
    return labels.get(normalized, 'Imported Source')


def _source_method_rollup(rows):
    methods = []
    for row in rows:
        key = row['source_type'] if hasattr(row, 'keys') else row[0]
        count = row['count'] if hasattr(row, 'keys') else row[1]
        methods.append({
            'key': key or 'pdf',
            'label': _source_method_label(key),
            'count': count,
        })
    return methods


def _ranked_county_cards(conn, limit=8, require_online_roster=False):
    post_stats = {
        row['county']: row
        for row in conn.execute(
            '''
            SELECT county, COUNT(*) AS post_count, MAX(incident_date) AS last_report
            FROM posts
            WHERE county IS NOT NULL AND county != ''
            GROUP BY county
            '''
        ).fetchall()
    }
    record_stats = {
        row['county']: row['record_count']
        for row in conn.execute(
            '''
            SELECT county, COUNT(*) AS record_count
            FROM records
            WHERE county IS NOT NULL AND county != ''
            GROUP BY county
            '''
        ).fetchall()
    }

    county_cards = []
    for county_data in COUNTY_DATA.values():
        if require_online_roster and not county_data.get('roster_url'):
            continue
        stats = post_stats.get(county_data['name'])
        record_count = record_stats.get(county_data['name'], 0)
        post_count = stats['post_count'] if stats else 0
        if not record_count and not post_count:
            continue
        county_cards.append({
            **county_data,
            'record_count': record_count,
            'post_count': post_count,
            'last_report': stats['last_report'] if stats else None,
        })

    county_cards.sort(key=lambda item: (-item['record_count'], -item['post_count'], item['name']))
    return county_cards[:limit]


RESOURCE_GUIDES = {
    'how-to-find-montana-police-blotters': {
        'title': 'How to Find Montana Police Blotters',
        'meta_description': 'Learn how to find Montana police blotters using county pages, city pages, sheriff logs, daily activity reports, and linked public-records resources.',
        'hero_label': 'Evergreen Guide',
        'intro': 'This guide is built for the readers who search for Montana police blotters first, then need the fastest path into county pages, city pages, arrests, warrants, and jail rosters without guessing where to click next.',
        'steps': [
            {
                'title': 'Start with the city page when the search is city-first',
                'body': 'Billings, Helena, Great Falls, Kalispell, Whitefish, Bozeman, and Missoula are all better handled through their city pages before branching into county records.',
            },
            {
                'title': 'Use the county page when the archive needs more depth',
                'body': 'County pages are the main archive hubs for blotter searches because they connect recent reports, arrests, warrants, jail rosters, and neighboring cities.',
            },
            {
                'title': 'Cross-check with warrant, arrest, and jail pages',
                'body': 'Blotter searches often turn into arrest, booking, or warrant follow-up. These linked pages make that move faster and keep the search local.',
            },
        ],
        'faq': [
            {
                'question': 'Are police blotters and daily activity reports the same thing?',
                'answer': 'Usually yes. Agencies use different labels, but both terms generally refer to the public incident log that records calls, arrests, and officer activity.',
            },
            {
                'question': 'Should I start with a city page or a county page?',
                'answer': 'Start with a city page if the search is clearly about Billings, Helena, Great Falls, Missoula, Bozeman, Kalispell, or Whitefish. Start with the county page when the search is broader or the city has limited direct publishing.',
            },
        ],
        'page_links': [
            {'href': '/cities', 'label': 'Browse Montana city pages', 'description': 'City-first blotter pages for the strongest local search terms.'},
            {'href': '/counties', 'label': 'Browse county archives', 'description': 'County-level blotter pages with deeper linked record paths.'},
            {'href': '/guides/montana-county-guides', 'label': 'Montana county guides', 'description': 'The strongest county hubs for blotter, arrest, warrant, and jail searches.'},
            {'href': '/arrests', 'label': 'Montana arrest log', 'description': 'Move from blotter searches into arrest-focused records.'},
        ],
    },
    'yellowstone-county-arrests-jail-roster-and-warrant-guide': {
        'title': 'Yellowstone County Arrests, Jail Roster, and Warrant Guide',
        'meta_description': 'A practical Yellowstone County guide for Billings-area arrests, jail roster lookups, warrants, police blotter pages, and the best county follow-up paths.',
        'hero_label': 'County Guide Asset',
        'intro': 'This guide is built for the strongest Yellowstone County searches: Billings police blotter, Yellowstone County arrests, jail roster checks, warrant lookup, and city-to-county follow-up.',
        'steps': [
            {
                'title': 'Start with Yellowstone County for the deepest archive',
                'body': 'Yellowstone County is one of the deepest public-safety archives on the site, so the county page is the best starting point for broad arrest, blotter, and jail-roster searches.',
            },
            {
                'title': 'Use Billings and Laurel when the search is city-first',
                'body': 'Billings and Laurel often deserve their own entry pages before you branch into county detention or warrant tools.',
            },
            {
                'title': 'Move into warrants and detention immediately',
                'body': 'When the search is practical instead of editorial, the Yellowstone County warrant page and detention roster are the next clicks that matter.',
            },
        ],
        'faq': [
            {
                'question': 'Should I start with Billings or Yellowstone County?',
                'answer': 'Start with Billings if the search is clearly city-specific. Start with Yellowstone County if you need the deeper archive, county arrests, jail roster access, or countywide warrant links.',
            },
            {
                'question': 'What makes Yellowstone County one of the best county pages on the site?',
                'answer': 'It combines deep archive coverage with clear city intent around Billings and Laurel plus direct paths into county detention and warrant systems.',
            },
        ],
        'page_links': [
            {'href': '/county/yellowstone', 'label': 'Yellowstone County page', 'description': 'Main county hub for arrests, blotter coverage, jail roster links, and local record search.'},
            {'href': '/city/billings', 'label': 'Billings police blotter', 'description': 'City-first entry page for Yellowstone County search traffic.'},
            {'href': '/city/laurel', 'label': 'Laurel police blotter', 'description': 'Secondary city page inside the Yellowstone County cluster.'},
            {'href': '/warrants/yellowstone', 'label': 'Yellowstone County warrants', 'description': 'County warrant guide with Billings-focused search intent.'},
        ],
        'featured_counties': ['yellowstone', 'carbon', 'stillwater', 'big-horn'],
    },
    'montana-county-guides': {
        'title': 'Montana County Guides for Police Blotters, Arrests, Warrants, and Jail Rosters',
        'meta_description': 'Browse the strongest Montana county guides for police blotters, arrest records, warrant lookup pages, jail rosters, and local public safety resources.',
        'hero_label': 'County Guide Asset',
        'intro': 'This guide collects the county pages most likely to help readers looking for police blotters, jail rosters, arrests, and warrant resources without forcing them to start from a raw statewide directory.',
        'steps': [
            {
                'title': 'Start with the county page',
                'body': 'County pages are the best first stop when the search intent is broad: blotter, arrests, jail roster, recent police activity, or warrant lookup.',
            },
            {
                'title': 'Use the related city page when local intent is narrower',
                'body': 'If the search is really about Billings, Helena, Great Falls, Kalispell, Whitefish, or Bozeman, move from the county guide into the matching city page.',
            },
            {
                'title': 'Branch into warrants, arrests, and jail rosters',
                'body': 'Each county guide should be treated as a hub that routes readers into the legal and detention pages they actually need next.',
            },
        ],
        'faq': [
            {
                'question': 'Why use a county guide instead of a raw search?',
                'answer': 'County guides connect multiple public-records paths in one place: police blotters, arrest coverage, jail rosters, warrant lookup pages, and matching city pages.',
            },
            {
                'question': 'Which county guides should I start with?',
                'answer': 'Start with the counties that already have the deepest visible archives and the strongest supporting warrant, jail, and city pages.',
            },
        ],
        'page_links': [
            {'href': '/counties', 'label': 'Browse all county pages', 'description': 'Open the statewide county directory.'},
            {'href': '/warrants', 'label': 'Open warrant pages', 'description': 'Jump into county-specific warrant lookup resources.'},
            {'href': '/jail-rosters', 'label': 'See jail rosters', 'description': 'Find county detention and inmate lookup pages.'},
        ],
    },
    'flathead-county-police-blotter-warrant-and-jail-guide': {
        'title': 'Flathead County Police Blotter, Warrant, and Jail Guide',
        'meta_description': 'A practical Flathead County guide for Kalispell, Whitefish, and Columbia Falls blotter searches, county warrants, jail roster checks, and local follow-up links.',
        'hero_label': 'County Guide Asset',
        'intro': 'This guide is built for Flathead Valley search traffic that crosses city and county lines: Kalispell police blotter, Whitefish arrests, Flathead warrants, jail roster lookups, and county archive pages.',
        'steps': [
            {
                'title': 'Use Flathead County as the main archive hub',
                'body': 'Flathead County is one of the strongest county pages on the site because warrant, jail, arrest, and blotter intent overlap heavily across the valley.',
            },
            {
                'title': 'Break out into Kalispell, Whitefish, and Columbia Falls',
                'body': 'City pages help when the search is narrower than the county archive, especially for tourism-heavy and neighborhood-specific search behavior.',
            },
            {
                'title': 'Lean on the county warrant and jail tools',
                'body': 'Flathead is one of the better counties for practical follow-up because the county publishes both a warrant list and a jail roster.',
            },
        ],
        'faq': [
            {
                'question': 'Why is Flathead County valuable for search?',
                'answer': 'Flathead County combines strong countywide demand with city-specific interest around Kalispell and Whitefish, which makes the hub stronger than a typical county-only page.',
            },
            {
                'question': 'Should I search Flathead County or Whitefish first?',
                'answer': 'Use Whitefish or Kalispell first when the search is clearly about that city. Use Flathead County first when you need jail, warrants, arrests, or a broader valley-wide archive.',
            },
        ],
        'page_links': [
            {'href': '/county/flathead', 'label': 'Flathead County page', 'description': 'County hub for blotter coverage, arrests, jail roster access, and Flathead Valley search intent.'},
            {'href': '/city/kalispell', 'label': 'Kalispell police blotter', 'description': 'City-first page for Kalispell activity, warrants, and Flathead detention links.'},
            {'href': '/city/whitefish', 'label': 'Whitefish police blotter', 'description': 'Tourism-heavy city page tied into Flathead County follow-up tools.'},
            {'href': '/warrants/flathead', 'label': 'Flathead County warrants', 'description': 'County warrant guide with Kalispell and Whitefish search demand built in.'},
        ],
        'featured_counties': ['flathead', 'lake', 'lincoln', 'sanders'],
    },
    'lewis-and-clark-county-blotter-warrant-and-jail-guide': {
        'title': 'Lewis and Clark County Blotter, Warrant, and Jail Guide',
        'meta_description': 'A practical Lewis and Clark County guide for Helena and East Helena police blotter searches, county warrants, jail resources, and capital-region follow-up paths.',
        'hero_label': 'County Guide Asset',
        'intro': 'This guide is built for capital-region search traffic that overlaps across Helena, East Helena, Lewis and Clark County warrants, jail lookups, and county arrest coverage.',
        'steps': [
            {
                'title': 'Start with Lewis and Clark County for the broad archive',
                'body': 'The county page is the best starting point when the search is not limited to one city and you need county arrests, detention links, and a broader records view.',
            },
            {
                'title': 'Use Helena and East Helena when the search is city-first',
                'body': 'Capital-region search traffic often begins with Helena or East Helena rather than the county name, so city pages need to be part of the workflow immediately.',
            },
            {
                'title': 'Keep the warrant page close',
                'body': 'Lewis and Clark is one of the stronger warrant-follow-up markets because Helena has practical warrant intent and a clear detention path nearby.',
            },
        ],
        'faq': [
            {
                'question': 'Should I start with Helena or Lewis and Clark County?',
                'answer': 'Start with Helena when the search is clearly city-specific. Start with Lewis and Clark County when you need broader arrest coverage, jail links, or countywide public-record follow-up.',
            },
            {
                'question': 'Why is this a strong capital-region guide?',
                'answer': 'It combines city-first searches around Helena with county-level warrant and detention follow-up, which makes it more useful than a raw directory page.',
            },
        ],
        'page_links': [
            {'href': '/county/lewis-and-clark', 'label': 'Lewis and Clark County page', 'description': 'Main county hub for arrests, blotter coverage, jail resources, and capital-region follow-up.'},
            {'href': '/city/helena', 'label': 'Helena police blotter', 'description': 'City-first entry page for the strongest capital-region search term.'},
            {'href': '/city/east-helena', 'label': 'East Helena police blotter', 'description': 'Secondary city page for readers searching outside Helena proper.'},
            {'href': '/warrants/lewis-and-clark', 'label': 'Lewis and Clark warrants', 'description': 'County warrant guide connected to Helena and detention follow-up.'},
        ],
        'featured_counties': ['lewis-and-clark', 'jefferson', 'broadwater', 'meagher'],
    },
    'how-to-find-montana-warrants': {
        'title': 'How to Find Montana Warrants',
        'meta_description': 'Learn how to find active warrants in Montana using county warrant lists, the Montana court portal, and sheriff resources.',
        'hero_label': 'Evergreen Guide',
        'intro': 'This guide is built for the exact searches people make when they need to check active warrants in Montana, whether the search starts with a county, a city, or the statewide court system.',
        'steps': [
            {
                'title': 'Check the county warrant page first',
                'body': 'If the county publishes a warrant list, that is usually the fastest path into active local warrant information.',
            },
            {
                'title': 'Use the Montana Judicial Branch portal',
                'body': 'For counties without a live warrant list, the court portal is the statewide fallback for warrant lookup and case follow-up.',
            },
            {
                'title': 'Confirm detention and arrest context',
                'body': 'Use the jail roster and county arrest pages to understand whether a warrant has already resulted in booking activity or related records.',
            },
        ],
        'faq': [
            {
                'question': 'Does this guide replace an official county warrant list?',
                'answer': 'No. It is a routing guide into the official county and statewide systems that handle warrant publication and court records.',
            },
            {
                'question': 'What is the best starting point if I only know the county?',
                'answer': 'Start with the county warrant page, then move into the statewide court portal if that county does not publish a live list.',
            },
        ],
        'page_links': [
            {'href': '/warrants', 'label': 'Montana warrant search hub', 'description': 'Statewide warrant guide plus county pages.'},
            {'href': '/warrants/yellowstone', 'label': 'Yellowstone County warrants', 'description': 'One of the strongest county warrant entry pages.'},
            {'href': '/warrants/flathead', 'label': 'Flathead County warrants', 'description': 'Strong county-plus-city warrant demand.'},
            {'href': '/warrants/lewis-and-clark', 'label': 'Lewis and Clark warrants', 'description': 'Helena-area warrant searches and county links.'},
        ],
    },
    'how-to-find-montana-arrest-records': {
        'title': 'How to Find Montana Arrest Records',
        'meta_description': 'Learn how to find Montana arrest records using county pages, arrest coverage, jail rosters, court records, and local police blotter archives.',
        'hero_label': 'Evergreen Guide',
        'intro': 'This guide is meant to be a practical starting point for people looking for Montana arrest records, whether they begin with a county, a city, a jail lookup, or a broader arrest search.',
        'steps': [
            {
                'title': 'Start with local arrest coverage',
                'body': 'County and city pages surface the fastest route into recent arrest-related records and linked incident summaries.',
            },
            {
                'title': 'Use the arrest log for broader searches',
                'body': 'When the county or city is not obvious, the statewide arrest log is the best way to search across the archive for arrest-related language.',
            },
            {
                'title': 'Verify with jail and court systems',
                'body': 'Detention and court systems are the next step when you need inmate status, formal case tracking, or more complete booking context.',
            },
        ],
        'faq': [
            {
                'question': 'Are Montana arrest records the same as jail rosters?',
                'answer': 'No. Arrest-related records and jail rosters overlap, but jail rosters focus on current detention status while arrest coverage can include calls, bookings, and linked report summaries.',
            },
            {
                'question': 'What should I use if I only know the city?',
                'answer': 'Start with the city page, then move into the related county arrest, jail, and warrant pages from there.',
            },
        ],
        'page_links': [
            {'href': '/arrests', 'label': 'Montana arrest log', 'description': 'Search arrest-related records across the archive.'},
            {'href': '/county/yellowstone', 'label': 'Yellowstone County guide', 'description': 'Strong county arrests, jail, and warrant hub.'},
            {'href': '/city/billings', 'label': 'Billings police blotter', 'description': 'City-first path into arrest-related local records.'},
            {'href': '/jail-rosters', 'label': 'Montana jail rosters', 'description': 'Official detention links for all counties.'},
        ],
    },
    'how-to-find-montana-jail-rosters': {
        'title': 'How to Find Montana Jail Rosters',
        'meta_description': 'Learn how to find Montana jail rosters, inmate lookup pages, and detention resources using county roster pages and local public-records guides.',
        'hero_label': 'Evergreen Guide',
        'intro': 'This guide turns a simple jail-roster query into a usable workflow by linking official detention tools with the county, warrant, and arrest pages that help readers understand what they are seeing.',
        'steps': [
            {
                'title': 'Use the statewide jail roster directory',
                'body': 'The roster directory is the fastest way to jump into an official county detention or inmate search page.',
            },
            {
                'title': 'Use the matching county guide for context',
                'body': 'Once you know the county, the county page helps connect roster checks to arrests, warrants, and recent report coverage.',
            },
            {
                'title': 'Cross-check city and warrant pages',
                'body': 'For higher-intent searches, city and warrant pages often provide the missing context around why a booking or detention lookup matters.',
            },
        ],
        'faq': [
            {
                'question': 'Do all Montana counties have online jail rosters?',
                'answer': 'No. Some counties publish live inmate tools while others require phone confirmation or rely on statewide notification systems.',
            },
            {
                'question': 'Why pair a jail roster with a county guide?',
                'answer': 'Because roster lookups are stronger when they are connected to county arrests, recent police activity, and warrant resources in the same local area.',
            },
        ],
        'page_links': [
            {'href': '/jail-rosters', 'label': 'Montana jail rosters', 'description': 'Official roster and inmate search links for all 56 counties.'},
            {'href': '/county/flathead', 'label': 'Flathead County guide', 'description': 'Strong roster, warrant, and city-page support.'},
            {'href': '/county/yellowstone', 'label': 'Yellowstone County guide', 'description': 'Billings-area detention and public-records hub.'},
            {'href': '/county/lewis-and-clark', 'label': 'Lewis and Clark County guide', 'description': 'Helena-area detention, warrant, and police activity paths.'},
        ],
    },
}


def _source_channel_meta(post):
    source_key = post['source_type'] or post['blotter_source_type'] or 'pdf'
    labels = {
        'imap_pdf': ('Email PDF', 'Delivered to support@mtblotter.com as a PDF attachment.'),
        'imap_text': ('Email Body', 'Delivered to support@mtblotter.com as text in the email body.'),
        'local_pdf': ('Manual Upload', 'Uploaded manually through the Montana Blotter admin panel.'),
        'crimemapping': ('CrimeMapping', 'Imported from a public CrimeMapping incident feed.'),
        'pdf': ('Imported PDF', 'Imported from a PDF batch in the blotter pipeline.'),
        'text': ('Text Blotter', 'Imported from a plain-text blotter body.'),
    }
    label, description = labels.get(source_key, ('Imported Source', 'Imported into the blotter pipeline.'))
    return {
        'key': source_key,
        'label': label,
        'description': description,
        'received_at': post['source_received_at'] or post['upload_date'],
        'sender': post['source_sender'],
        'subject': post['source_subject'],
        'filename': post['source_filename'] or post['blotter_filename'],
        'extraction_method': post['extraction_method'],
        'warnings': _safe_json_loads(post['extraction_warnings'], []),
    }


def _parse_quality(records, county, extraction_method=None):
    total = len(records)
    if total == 0:
        return {
            'label': 'Unavailable',
            'score': 0,
            'detail': 'No source records were available for this post.',
        }

    unknown_incident = sum(
        1 for record in records
        if not (record['incident_type'] or '').strip()
        or (record['incident_type'] or '').strip().lower() == 'unknown'
    )
    unknown_location = sum(
        1 for record in records
        if not (record['location'] or '').strip()
        or (record['location'] or '').strip().lower() == 'unknown'
    )
    missing_time = sum(1 for record in records if not (record['time'] or '').strip())

    score = 100
    score -= round((unknown_incident / total) * 38)
    score -= round((unknown_location / total) * 28)
    score -= round((missing_time / total) * 14)
    if (county or '').strip().lower() == 'unknown':
        score -= 18
    if extraction_method == 'email_html':
        score -= 10
    score = max(0, min(100, score))

    if score >= 82:
        label = 'High'
    elif score >= 60:
        label = 'Medium'
    else:
        label = 'Low'

    return {
        'label': label,
        'score': score,
        'detail': (
            f"{total - unknown_incident}/{total} incident labels, "
            f"{total - unknown_location}/{total} locations, and "
            f"{total - missing_time}/{total} timestamps parsed cleanly."
        ),
    }


def _infer_summary_method(post, event_details=None):
    details = event_details or {}
    method = details.get('method')
    provider = details.get('provider')
    if method == 'ai_generated':
        provider_label = 'OpenAI' if provider == 'openai' else 'Anthropic' if provider == 'anthropic' else 'LLM'
        return {
            'label': f'{provider_label} summary',
            'detail': 'The summary text was generated from the indexed incidents using the publishing model pipeline.',
        }
    if method == 'skipped_duplicate_post':
        overlap_ratio = details.get('overlap_ratio')
        overlap_pct = f"{round(float(overlap_ratio) * 100)}%" if overlap_ratio is not None else 'high'
        return {
            'label': 'Duplicate post suppressed',
            'detail': f'A near-identical post already existed for this incident set ({overlap_pct} overlap).',
        }

    summary = (post['summary'] or '').strip().lower()
    if 'responded to the following incidents:' in summary:
        return {
            'label': 'Fallback digest',
            'detail': 'Published from the built-in incident formatter without an LLM rewrite.',
        }

    return {
        'label': 'AI-generated summary',
        'detail': 'Published from the structured summarizer path.',
    }


def _overlap_card(entry, records, ctx, *, limit=8):
    """Cross-source overlap for one post against a bulk-loaded neighbour index.

    Same candidate list and same overlap arithmetic as the old per-post query
    (same county + incident date, newest first, self excluded, capped at
    `limit`), but sibling key sets are computed once per (blotter, county)
    instead of once per post.
    """
    keys = incident_key_set(records, county=entry['county'])
    if not keys or not entry['incident_date'] or not entry['county']:
        return {'label': 'Not enough data', 'detail': 'This post does not have enough structured data for overlap scoring.'}

    best_match = None
    best_overlap = 0.0
    key_cache = ctx.setdefault('_sibling_key_cache', {})
    neighbours = [
        candidate for candidate in ctx['candidates_by_post'].get(int(entry['id']), [])
        if int(candidate['id']) != int(entry['id'])
    ][:limit]
    for candidate in neighbours:
        blotter_id = int(candidate['blotter_id'])
        cache_key = (blotter_id, entry['county'])
        sibling_keys = key_cache.get(cache_key)
        if sibling_keys is None:
            sibling_keys = incident_key_set(ctx['records_by_blotter'].get(blotter_id, []), county=entry['county'])
            key_cache[cache_key] = sibling_keys
        if not sibling_keys:
            continue
        overlap = len(keys & sibling_keys) / max(len(keys), 1)
        if overlap > best_overlap:
            best_overlap = overlap
            best_match = candidate
        # 1.0 is the maximum achievable overlap, so no later candidate can
        # improve the result. The original kept the first candidate that hit
        # the maximum (it only replaced a better match on a strict increase),
        # so stopping here yields the same card and skips the remaining
        # neighbours' key-set work.
        if best_overlap >= 1.0:
            break

    if best_overlap >= 0.7 and best_match is not None:
        return {
            'label': 'Potential overlap',
            'detail': f"About {round(best_overlap * 100)}% of this incident set overlaps with post #{best_match['id']}.",
            'status': 'warn',
            'matched_post_id': best_match['id'],
        }
    if best_overlap >= 0.3 and best_match is not None:
        return {
            'label': 'Low overlap',
            'detail': f"Some incident signatures overlap with post #{best_match['id']}, but not enough to treat it as a duplicate.",
            'status': 'ok',
            'matched_post_id': best_match['id'],
        }
    return {
        'label': 'Passed',
        'detail': 'No materially similar public post was found for the same county and incident date.',
        'status': 'ok',
    }


def _cross_source_overlap(conn, post, records):
    """Single-post wrapper kept for non-bulk call sites."""
    entry = _post_entry_from_row(post)
    ctx = _load_provenance_context(
        conn,
        [entry],
        records_by_blotter={int(entry['blotter_id']): records},
    )
    return _overlap_card(entry, records, ctx)


def _event_map_from_rows(rows):
    """Collapse pipeline_events rows into the stage -> event map cards consume."""
    event_map = {}
    for event in rows:
        event_map[event['stage']] = {
            'status': event['status'],
            'details': _safe_json_loads(event['details_json'], {}),
            'created_at': event['created_at'],
        }
    return event_map


def _load_records_for_blotters(conn, blotter_ids):
    """All records for the given blotters, ordered as the old per-post query did."""
    if not blotter_ids:
        return {}
    placeholders = ','.join('?' for _ in blotter_ids)
    rows = conn.execute(
        f'''
        SELECT blotter_id,
               id,
               cfs_number, date, time,
               COALESCE(incident_type, incident, '') AS incident_type,
               COALESCE(location, '') AS location,
               COALESCE(details, '') AS details,
               county
        FROM records
        WHERE blotter_id IN ({placeholders})
        ORDER BY date, time, id
        ''',
        blotter_ids,
    ).fetchall()
    grouped = {}
    for row in rows:
        grouped.setdefault(int(row['blotter_id']), []).append(row)
    return grouped


def _load_ingestion_jobs(conn, document_ids):
    """One ingestion job per source document, in the old fetchone order."""
    if not document_ids:
        return {}
    placeholders = ','.join('?' for _ in document_ids)
    rows = conn.execute(
        f'''
        SELECT id, source_document_id, status, retry_count, last_error, started_at, finished_at
        FROM ingestion_jobs
        WHERE source_document_id IN ({placeholders})
        ORDER BY rowid
        ''',
        document_ids,
    ).fetchall()
    jobs = {}
    for row in rows:
        jobs.setdefault(int(row['source_document_id']), row)
    return jobs


def _load_pipeline_events(conn, job_ids):
    """All pipeline events for the given jobs, ordered by id as before."""
    if not job_ids:
        return {}
    placeholders = ','.join('?' for _ in job_ids)
    rows = conn.execute(
        f'''
        SELECT ingestion_job_id, stage, status, details_json, created_at
        FROM pipeline_events
        WHERE ingestion_job_id IN ({placeholders})
        ORDER BY id
        ''',
        job_ids,
    ).fetchall()
    grouped = {}
    for row in rows:
        grouped.setdefault(int(row['ingestion_job_id']), []).append(row)
    return {job_id: _event_map_from_rows(events) for job_id, events in grouped.items()}


def _load_overlap_candidates(conn, entries, *, limit=8):
    """Neighbours for many posts in one statement instead of one per post.

    Ranks every post within its (county, incident_date) partition and returns
    the top `limit + 1` rows; each entry then drops itself and keeps the first
    `limit`. That reproduces the old `LIMIT 8 ... ORDER BY created_at DESC`
    result, including for entries that rank inside the window.
    """
    if not entries:
        return {}
    candidates = {}
    by_partition = {}
    chunk_size = 150
    for start in range(0, len(entries), chunk_size):
        chunk = entries[start:start + chunk_size]
        pairs = sorted({
            (entry['county'], entry['incident_date'])
            for entry in chunk
            if entry.get('county') and entry.get('incident_date')
        })
        if not pairs:
            continue
        counties = sorted({pair[0] for pair in pairs})
        dates = sorted({pair[1] for pair in pairs})
        sql = '''
            WITH ranked AS (
                SELECT id, blotter_id, county, incident_date,
                       ROW_NUMBER() OVER (
                           PARTITION BY county, incident_date ORDER BY created_at DESC
                       ) AS rn
                FROM posts
                WHERE county IN ({counties}) AND incident_date IN ({dates})
            )
            SELECT id, blotter_id, county, incident_date, rn
            FROM ranked
            WHERE rn <= ?
            ORDER BY county, incident_date, rn
        '''.format(
            counties=','.join('?' for _ in counties),
            dates=','.join('?' for _ in dates),
        )
        try:
            rows = conn.execute(sql, [*counties, *dates, limit + 1]).fetchall()
        except sqlite3.OperationalError:
            # Engines without window functions: fall back to the original
            # per-post lookup for this chunk (correct, just not batched).
            for entry in chunk:
                if not (entry.get('county') and entry.get('incident_date')):
                    continue
                rows = conn.execute(
                    '''
                    SELECT id, title, blotter_id
                    FROM posts
                    WHERE county = ? AND incident_date = ? AND id != ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    ''',
                    (entry['county'], entry['incident_date'], entry['id'], limit),
                ).fetchall()
                candidates[int(entry['id'])] = rows
            continue
        for row in rows:
            by_partition.setdefault((row['county'], row['incident_date']), []).append(row)

    # Key by entry, not by candidate: a partition can serve several entries and
    # each must see the same neighbour list with itself removed.
    for entry in entries:
        partition = by_partition.get((entry.get('county'), entry.get('incident_date')))
        if not partition:
            continue
        candidates[int(entry['id'])] = [
            row for row in partition
            if int(row['id']) != int(entry['id'])
        ][:limit]
    return candidates


def _load_provenance_context(conn, entries, *, records_by_blotter=None):
    """Bulk-load every value a provenance card needs, for any batch size.

    Replaces the ~11 statements per card (ingestion job, pipeline events,
    neighbour lookup, up to 8 neighbour record queries). A batch costs a
    constant handful of statements, so the homepage's 10 cards cost the same
    as a single card.
    """
    entries = list(entries)
    if not entries:
        return {
            'records_by_blotter': {},
            'jobs_by_document': {},
            'events_by_job': {},
            'candidates_by_post': {},
        }

    if records_by_blotter is None:
        blotter_ids = sorted({
            int(entry['blotter_id'])
            for entry in entries
            if entry.get('blotter_id') is not None
        })
        records_by_blotter = _load_records_for_blotters(conn, blotter_ids)

    candidates_by_post = _load_overlap_candidates(conn, entries)

    needed_blotters = set(records_by_blotter)
    for rows in candidates_by_post.values():
        for row in rows:
            needed_blotters.add(int(row['blotter_id']))
    missing_blotters = sorted(needed_blotters - set(records_by_blotter))
    if missing_blotters:
        records_by_blotter = dict(records_by_blotter)
        records_by_blotter.update(_load_records_for_blotters(conn, missing_blotters))

    document_ids = sorted({
        int(entry['source_document_id'])
        for entry in entries
        if entry.get('source_document_id') is not None
    })
    jobs_by_document = _load_ingestion_jobs(conn, document_ids)
    events_by_job = _load_pipeline_events(
        conn,
        sorted({int(job['id']) for job in jobs_by_document.values()}),
    )

    return {
        'records_by_blotter': records_by_blotter,
        'jobs_by_document': jobs_by_document,
        'events_by_job': events_by_job,
        'candidates_by_post': candidates_by_post,
    }


def _provenance_context_cached(conn, entries):
    """Bulk-load provenance inputs, memoised per request.

    The homepage renders two card lists (latest posts and the record ticker)
    that usually share blotters, so the second list reuses the first one's
    bulk load instead of paying for it again. Falls back to an uncached load
    outside a request/app context.
    """
    entries = list(entries)
    if not entries:
        return {
            'records_by_blotter': {},
            'jobs_by_document': {},
            'events_by_job': {},
            'candidates_by_post': {},
        }
    try:
        from flask import g

        cache = getattr(g, '_provenance_ctx_cache', None)
        if cache is None:
            cache = g._provenance_ctx_cache = {}
        signatures = {
            (entry.get('kind'), int(entry['id'])) for entry in entries
        }
        for cached_ids, ctx in cache.items():
            if cached_ids >= signatures:
                return ctx
        ctx = _load_provenance_context(conn, entries)
        cache[frozenset(signatures)] = ctx
        return ctx
    except Exception:
        return _load_provenance_context(conn, entries)


def _post_entry_from_row(row):
    """Normalize a posts+blotters+source_documents row into card inputs."""
    return {
        'kind': 'post',
        'id': int(row['id']),
        'county': row['county'],
        'incident_date': row['incident_date'],
        'source_document_id': row['source_document_id'],
        'blotter_id': row['blotter_id'],
        'summary': row['summary'],
        'source_type': row['source_type'],
        'blotter_source_type': row['blotter_source_type'],
        'source_sender': row['source_sender'],
        'source_subject': row['source_subject'],
        'source_received_at': row['source_received_at'],
        'source_filename': row['source_filename'],
        'blotter_filename': row['blotter_filename'],
        'upload_date': row['upload_date'],
        'extraction_method': row['extraction_method'],
        'extraction_warnings': row['extraction_warnings'],
    }


def _record_entry_from_row(row):
    """Normalize a records+blotters+posts+source_documents row into card inputs.

    Mirrors _build_record_provenance_card's record context exactly, including
    the post_id fallback and the incident_date fallback to the record date.
    """
    return {
        'kind': 'record',
        'id': int(row['post_id'] or row['id']),
        'county': row['county'],
        'incident_date': row['incident_date'] or row['date'],
        'source_document_id': row['source_document_id'],
        'blotter_id': row['blotter_id'],
        'summary': None,
        'source_type': row['source_type'],
        'blotter_source_type': row['blotter_source_type'],
        'source_sender': row['source_sender'],
        'source_subject': row['source_subject'],
        'source_received_at': row['source_received_at'],
        'source_filename': row['source_filename'],
        'blotter_filename': row['blotter_filename'],
        'upload_date': row['upload_date'],
        'extraction_method': row['extraction_method'],
        'extraction_warnings': row['extraction_warnings'],
    }


def _provenance_card(entry, records, ctx):
    ingestion_job = None
    event_map = {}

    if entry['source_document_id']:
        ingestion_job = ctx['jobs_by_document'].get(int(entry['source_document_id']))
        if ingestion_job is not None:
            event_map = ctx['events_by_job'].get(int(ingestion_job['id']), {})

    parse_quality = _parse_quality(records, entry['county'], entry['extraction_method'])
    summary_meta = _infer_summary_method(entry, event_map.get('summary_method', {}).get('details'))
    duplicate_meta = _overlap_card(entry, records, ctx)

    normalize_details = event_map.get('normalize', {}).get('details', {})
    skipped_duplicates = normalize_details.get('duplicate_incidents_skipped')
    if skipped_duplicates is not None and duplicate_meta.get('status') != 'warn':
        duplicate_meta = {
            'label': 'Passed',
            'detail': (
                f"{skipped_duplicates} incident(s) matched earlier records and were skipped before publication."
                if skipped_duplicates
                else 'No incoming incidents matched an earlier source record during publication.'
            ),
            'status': 'ok',
        }

    audit_details = event_map.get('audit', {}).get('details', {})
    flagged_count = int(audit_details.get('flagged', 0) or 0)

    confidence_score = parse_quality['score']
    source_meta = _source_channel_meta(entry)
    source_key = source_meta['key']
    if source_key in ('imap_pdf', 'local_pdf', 'crimemapping'):
        confidence_score += 8
    elif source_key in ('imap_text', 'text'):
        confidence_score += 2
    if flagged_count == 0:
        confidence_score += 5
    if duplicate_meta.get('status') == 'warn':
        confidence_score -= 20
    if ingestion_job and ingestion_job['retry_count']:
        confidence_score -= min(10, ingestion_job['retry_count'] * 3)
    if (entry['county'] or '').strip().lower() == 'unknown':
        confidence_score -= 10
    confidence_score = max(0, min(100, confidence_score))

    if confidence_score >= 82:
        confidence_label = 'High confidence'
    elif confidence_score >= 60:
        confidence_label = 'Medium confidence'
    else:
        confidence_label = 'Limited confidence'

    return {
        'confidence_label': confidence_label,
        'confidence_score': confidence_score,
        'source': source_meta,
        'parse_quality': parse_quality,
        'duplicate_checks': duplicate_meta,
        'summary_method': summary_meta,
        'audit_flagged_count': flagged_count,
        'ingestion_status': ingestion_job['status'] if ingestion_job else 'published',
        'retry_count': ingestion_job['retry_count'] if ingestion_job else 0,
        'last_error': ingestion_job['last_error'] if ingestion_job else None,
        'stages': event_map,
    }


# ---------------------------------------------------------------------------
# Provenance card cache
# ---------------------------------------------------------------------------
# A card is pure derived data (posts/records/blotters/ingestion_jobs/
# pipeline_events), and rebuilding one costs a few ms of Python on top of the
# overlap key scoring. The fingerprint is the (mtime, size) of the sqlite file
# and its WAL/shm siblings: any ingest commit lands in the WAL and bumps it, so
# entries are invalidated by writes rather than by a timer. The TTL is a
# backstop for a stat that somehow fails to move and bounds staleness if it
# does. Each consumer gets a deep copy because the record path appends
# " Linked report: ..." to the card in place and would otherwise corrupt the
# cached post card.

_PROVENANCE_CACHE_TTL_SECONDS = 30.0
_PROVENANCE_CACHE_MAX_ENTRIES = 512
_provenance_card_cache: dict[tuple, tuple[str, float, dict]] = {}
_provenance_card_cache_lock = threading.Lock()


def _provenance_data_version() -> str:
    """Cheap, connection-free fingerprint of the main database file.

    The -shm sibling is deliberately excluded: it is the WAL index and readers
    touch it, which would invalidate on every single read. The main file and the
    WAL only move on writes (a checkpoint moves the main file), so this stays
    stable across reads and still invalidates on any ingest commit. The path is
    part of the value so switching databases cannot hit a stale entry.
    """
    parts = [config.DB_PATH]
    for suffix in ('', '-wal'):
        try:
            st = os.stat(config.DB_PATH + suffix)
        except OSError:
            parts.append('missing')
            continue
        parts.append(f'{st.st_mtime_ns}:{st.st_size}')
    return '|'.join(parts)


def _provenance_card_cached(entry, records, ctx):
    key = (entry['kind'], int(entry['id']))
    try:
        version = getattr(g, '_provenance_data_version', None)
        if version is None:
            version = _provenance_data_version()
            g._provenance_data_version = version
    except Exception:
        version = _provenance_data_version()

    hit = _provenance_card_cache.get(key)
    if hit is not None and hit[0] == version:
        if (_time.monotonic() - hit[1]) < _PROVENANCE_CACHE_TTL_SECONDS:
            return copy.deepcopy(hit[2])
        with _provenance_card_cache_lock:
            _provenance_card_cache.pop(key, None)

    card = _provenance_card(entry, records, ctx)
    now = _time.monotonic()
    with _provenance_card_cache_lock:
        if len(_provenance_card_cache) >= _PROVENANCE_CACHE_MAX_ENTRIES:
            _provenance_card_cache.clear()
        _provenance_card_cache[key] = (version, now, card)
    return copy.deepcopy(card)


def _build_provenance_card(conn, post, records, ctx=None):
    """Single-card entry point; bulk callers pass a shared context instead."""
    entry = _post_entry_from_row(post)
    if ctx is None:
        ctx = _load_provenance_context(conn, [entry])
        records = ctx['records_by_blotter'].get(int(entry['blotter_id']), records)
    elif int(entry['blotter_id']) not in ctx['records_by_blotter']:
        ctx = _load_provenance_context(
            conn,
            [entry],
            records_by_blotter=ctx['records_by_blotter'],
        )
    return _provenance_card(entry, records, ctx)


def _build_record_provenance_card(conn, record, blotter_records):
    entry = _record_entry_from_row(record)
    ctx = _load_provenance_context(
        conn,
        [entry],
        records_by_blotter={int(entry['blotter_id']): blotter_records},
    )
    card = _provenance_card(entry, blotter_records, ctx)
    if record['post_title']:
        card['summary_method']['detail'] += f" Linked report: {record['post_title']}."
    return card


def _confidence_badge_meta(card):
    score = card['confidence_score']
    if score >= 82:
        tone = 'high'
        bg_class = 'bg-emerald-100'
        text_class = 'text-emerald-700'
    elif score >= 60:
        tone = 'medium'
        bg_class = 'bg-amber-100'
        text_class = 'text-amber-700'
    else:
        tone = 'limited'
        bg_class = 'bg-rose-100'
        text_class = 'text-rose-700'
    return {
        'tone': tone,
        'label': card['confidence_label'],
        'score': score,
        'source_label': card['source']['label'],
        'bg_class': bg_class,
        'text_class': text_class,
    }


def _annotate_recent_records(conn, recent_records):
    if not recent_records:
        return []

    record_ids = [int(record['id']) for record in recent_records]
    placeholders = ','.join('?' for _ in record_ids)
    detail_rows = conn.execute(
        f'''
        SELECT records.id,
               records.blotter_id,
               records.county,
               records.date,
               records.time,
               blotters.filename AS blotter_filename,
               blotters.upload_date,
               blotters.source_type AS blotter_source_type,
               blotters.source_document_id,
               posts.id AS post_id,
               posts.title AS post_title,
               posts.incident_date,
               source_documents.source_type,
               source_documents.source_sender,
               source_documents.source_subject,
               source_documents.source_received_at,
               source_documents.filename AS source_filename,
               source_documents.extraction_method,
               source_documents.extraction_warnings
        FROM records
        LEFT JOIN blotters ON blotters.id = records.blotter_id
        LEFT JOIN posts ON posts.blotter_id = records.blotter_id
        LEFT JOIN source_documents ON source_documents.id = blotters.source_document_id
        WHERE records.id IN ({placeholders})
        ''',
        record_ids,
    ).fetchall()
    detail_map = {int(row['id']): row for row in detail_rows}
    entries_by_id = {int(row['id']): _record_entry_from_row(row) for row in detail_rows}
    ctx = _provenance_context_cached(conn, list(entries_by_id.values()))

    enriched = []
    for record in recent_records:
        item = dict(record)
        for key in ('location', 'details'):
            if key in item:
                item[key] = _redact_public_pii(item[key])
        entry = entries_by_id.get(int(record['id']))
        if entry is not None:
            card = _provenance_card_cached(
                entry,
                ctx['records_by_blotter'].get(int(entry['blotter_id']), []),
                ctx,
            )
            # _build_record_provenance_card appends the linked report title;
            # keep that behaviour without rebuilding the card per record.
            if detail_map[int(record['id'])]['post_title']:
                card['summary_method']['detail'] += (
                    f" Linked report: {detail_map[int(record['id'])]['post_title']}."
                )
            item['confidence_badge'] = _confidence_badge_meta(card)
        else:
            item['confidence_badge'] = {
                'tone': 'limited',
                'label': 'Limited confidence',
                'score': 0,
                'source_label': 'Unknown source',
                'bg_class': 'bg-rose-100',
                'text_class': 'text-rose-700',
            }
        enriched.append(item)
    return enriched


def _case_journey_status_label(status):
    return {
        'open': 'Open follow-up',
        'arrested': 'Arrest-related follow-up',
        'monitoring': 'Active timeline',
        'resolved': 'Resolved',
    }.get((status or '').strip().lower(), 'Public timeline')


def _case_journey_rows(conn, *, featured_only=False, limit=None):
    sql = '''
        SELECT cj.*,
               records.location,
               records.cfs_number,
               records.date AS record_date,
               COALESCE(records.incident_type, records.incident, cj.title) AS incident_type,
               posts.id AS post_id,
               posts.title AS post_title,
               COUNT(cje.id) AS event_count
        FROM case_journeys cj
        LEFT JOIN records ON records.id = cj.primary_record_id
        LEFT JOIN posts ON posts.id = cj.primary_post_id
        LEFT JOIN case_journey_events cje ON cje.journey_id = cj.id AND cje.is_public = 1
        WHERE cj.is_published = 1
    '''
    params = []
    if featured_only:
        sql += ' AND cj.is_featured_homepage = 1'
    sql += '''
        GROUP BY cj.id, records.location, records.cfs_number, records.date,
                 records.incident_type, records.incident, posts.id, posts.title
        ORDER BY cj.last_event_at DESC, event_count DESC, cj.id DESC
    '''
    if limit:
        sql += ' LIMIT ?'
        params.append(limit)
    rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
    if not rows:
        return []

    record_rows = []
    record_ids = []
    for row in rows:
        row['status_label'] = _case_journey_status_label(row.get('current_status'))
        row['county_slug'] = _county_slug_for_name(row.get('county'))
        row['timeline_step_count'] = int(row.get('event_count') or 0)
        if row.get('primary_record_id'):
            record_rows.append({'id': row['primary_record_id']})
            record_ids.append(int(row['primary_record_id']))

    confidence_map = {}
    if record_ids:
        confidence_items = _annotate_recent_records(conn, record_rows)
        confidence_map = {
            int(item['id']): item['confidence_badge']
            for item in confidence_items
            if item.get('confidence_badge')
        }
    for row in rows:
        row['confidence_badge'] = confidence_map.get(int(row['primary_record_id'])) if row.get('primary_record_id') else None
    return rows


def _featured_case_journeys(conn, limit=3):
    return _case_journey_rows(conn, featured_only=True, limit=limit)


def _case_journey_detail(conn, slug):
    rows = _case_journey_rows(conn, featured_only=False)
    journey = next((row for row in rows if row['slug'] == slug), None)
    if not journey:
        return None

    journey['events'] = [dict(row) for row in conn.execute(
        '''
        SELECT *
        FROM case_journey_events
        WHERE journey_id = ? AND is_public = 1
        ORDER BY sort_order, id
        ''',
        (journey['id'],)
    ).fetchall()]
    return journey


def _case_journey_for_record(conn, record_id):
    row = conn.execute(
        '''
        SELECT slug, title
        FROM case_journeys
        WHERE is_published = 1
          AND (
            primary_record_id = ?
            OR id IN (
                SELECT journey_id
                FROM case_journey_events
                WHERE source_table = 'records' AND source_row_id = ?
            )
          )
        ORDER BY is_featured_homepage DESC, last_event_at DESC
        LIMIT 1
        ''',
        (record_id, record_id),
    ).fetchone()
    return dict(row) if row else None


def _annotate_posts_with_confidence(conn, posts):
    if not posts:
        return []

    post_ids = [int(post['id']) for post in posts]
    placeholders = ','.join('?' for _ in post_ids)
    detail_rows = conn.execute(
        f'''
        SELECT posts.*,
               blotters.filename AS blotter_filename,
               blotters.file_path,
               blotters.upload_date,
               blotters.incident_count,
               blotters.source_type AS blotter_source_type,
               blotters.source_document_id,
               source_documents.source_type,
               source_documents.source_sender,
               source_documents.source_subject,
               source_documents.source_received_at,
               source_documents.filename AS source_filename,
               source_documents.extraction_method,
               source_documents.extraction_warnings
        FROM posts
        JOIN blotters ON posts.blotter_id = blotters.id
        LEFT JOIN source_documents ON source_documents.id = blotters.source_document_id
        WHERE posts.id IN ({placeholders})
        ''',
        post_ids,
    ).fetchall()
    entries_by_id = {int(row['id']): _post_entry_from_row(row) for row in detail_rows}
    ctx = _provenance_context_cached(conn, list(entries_by_id.values()))

    enriched = []
    for post in posts:
        item = dict(post)
        entry = entries_by_id.get(int(post['id']))
        blotter_records = ctx['records_by_blotter'].get(int(entry['blotter_id']), []) if entry else []
        if blotter_records:
            lead_record = dict(blotter_records[-1])
            item['lead_record'] = {
                'id': lead_record.get('id'),
                'date': lead_record.get('date'),
                'time': lead_record.get('time'),
                'incident_label': (lead_record.get('incident_type') or '').strip() or 'Incident',
                'location': (lead_record.get('location') or '').strip(),
                'cfs_number': lead_record.get('cfs_number'),
            }
            item['record_count'] = len(blotter_records)
        else:
            item['lead_record'] = None
            item['record_count'] = 0
        if entry is not None:
            card = _provenance_card_cached(entry, blotter_records, ctx)
            item['confidence_badge'] = _confidence_badge_meta(card)
        else:
            item['confidence_badge'] = {
                'tone': 'limited',
                'label': 'Limited confidence',
                'score': 0,
                'source_label': 'Unknown source',
                'bg_class': 'bg-rose-100',
                'text_class': 'text-rose-700',
            }
        enriched.append(item)
    return enriched


def _latest_weekly_digest(conn):
    return conn.execute(
        """
        SELECT id, title, slug, excerpt, author, created_at
        FROM blog_posts
        WHERE published = 1
          AND slug LIKE 'montana-weekly-county-digest-%'
        ORDER BY created_at DESC
        LIMIT 1
        """
    ).fetchone()


def _city_directory_listing(conn):
    cities = []
    for city in CITY_DATA.values():
        where_sql, params = _build_like_clause(
            ['posts.city', 'posts.agency_name'],
            city['search_terms'],
        )
        rec_where_sql, rec_params = _build_like_clause(
            ['records.location'],
            city['search_terms'],
        )

        post_count = conn.execute(
            f'SELECT COUNT(*) FROM posts WHERE {where_sql}',
            params,
        ).fetchone()[0]
        last_row = conn.execute(
            f'SELECT incident_date FROM posts WHERE {where_sql} ORDER BY incident_date DESC LIMIT 1',
            params,
        ).fetchone()
        record_count = conn.execute(
            f'SELECT COUNT(*) FROM records WHERE {rec_where_sql}',
            rec_params,
        ).fetchone()[0]

        cities.append({
            **city,
            'post_count': post_count,
            'record_count': record_count,
            'last_report': last_row['incident_date'] if last_row else None,
        })

    cities.sort(key=lambda city: (-city['post_count'], city['name']))
    return cities


def _featured_city_pages(cities, limit=None):
    city_lookup = {city['slug']: city for city in cities}
    featured = [
        city_lookup[slug]
        for slug in NEW_CITY_SLUGS
        if slug in city_lookup
    ]
    featured.sort(
        key=lambda city: (-city['record_count'], -city['post_count'], city['name'])
    )
    if limit is not None:
        return featured[:limit]
    return featured


def _titleize_slug(value):
    parts = [part for part in (value or '').replace('_', '-').split('-') if part]
    return ' '.join(part.capitalize() for part in parts)


def _homepage_recent_records(
    conn,
    *,
    county='',
    city='',
    agency_type='',
    agency='',
    search_query='',
    date_sql_val='',
    status_filter='',
    limit=10,
):
    record_date_sql = _record_roundup_date_sql('records.date')
    # Pick the newest clean post per blotter once with a grouped query, then
    # LEFT JOIN records to it. Bare JOIN on blotter_id would let a single
    # blotter (e.g. one Missoula public-report post covering ~97 records)
    # monopolize the ticker; the per-record query then surfaces 6 records
    # that all link to the same covering post. The dedupe in Python below
    # is the second layer of defense: two records from the same post can
    # still appear in the result set, so we collapse by post_id.
    # Older/local schemas may predate the agency column; fall back to the
    # blotter agency so the ticker query never 500s on a minimal schema.
    record_columns = {row[1] for row in conn.execute("PRAGMA table_info(records)")}
    record_agency_expr = "records.agency_name" if "agency_name" in record_columns else "''"
    sql = f"""
        SELECT
            records.id,
            records.date,
            records.time,
            records.county,
            COALESCE(NULLIF(records.incident_type, ''), NULLIF(records.incident, ''), 'Incident') AS incident_label,
            COALESCE(NULLIF(records.location, ''), '') AS location,
            COALESCE(records.details, '') AS details,
            {record_agency_expr} AS record_agency_name,
            records.mca_section,
            records.mca_statute,
            records.nibrs_code,
            records.nibrs_category,
            records.normalization_status,
            latest_post.id AS post_id,
            latest_post.title AS post_title,
            COALESCE(NULLIF({record_agency_expr}, ''), NULLIF(latest_post.agency_name, ''), 'Unknown agency') AS agency_name,
            COALESCE(NULLIF(latest_post.city, ''), '') AS city,
            COALESCE(latest_post.case_status, 'pending') AS case_status
        FROM records
        LEFT JOIN (
            SELECT p.id, p.blotter_id, p.title, p.summary, p.agency_name, p.city,
                   p.agency_type, p.case_status, p.audit_status
            FROM posts p
            JOIN (
                SELECT blotter_id, MAX(id) AS id
                FROM posts
                WHERE COALESCE(audit_status, 'pending') = 'clean'
                GROUP BY blotter_id
            ) newest_clean ON newest_clean.id = p.id
        ) latest_post ON latest_post.blotter_id = records.blotter_id
        WHERE COALESCE(latest_post.audit_status, 'pending') = 'clean'
    """
    params = []

    if county:
        sql += " AND records.county = ?"
        params.append(county)
    if city:
        sql += " AND COALESCE(latest_post.city, '') LIKE ?"
        params.append(f'%{city}%')
    if agency_type:
        sql += " AND COALESCE(latest_post.agency_type, '') = ?"
        params.append(agency_type)
    if agency:
        sql += " AND COALESCE(latest_post.agency_name, '') = ?"
        params.append(agency)
    if search_query:
        st = f'%{search_query}%'
        sql += """
            AND (
                COALESCE(records.incident_type, '') LIKE ?
                OR COALESCE(records.incident, '') LIKE ?
                OR COALESCE(records.details, '') LIKE ?
                OR COALESCE(records.location, '') LIKE ?
                OR COALESCE(latest_post.title, '') LIKE ?
                OR COALESCE(latest_post.summary, '') LIKE ?
            )
        """
        params.extend([st, st, st, st, st, st])
    if date_sql_val:
        sql += " AND records.date = ?"
        params.append(date_sql_val)
    if status_filter in ('active', 'pending', 'resolved'):
        sql += " AND COALESCE(latest_post.case_status, 'pending') = ?"
        params.append(status_filter)

    sql += f"""
        ORDER BY
            CASE COALESCE(latest_post.case_status, 'pending')
                WHEN 'active' THEN 0
                WHEN 'pending' THEN 1
                ELSE 2
            END,
            -- date_sort is the stored normalization of records.date and is equal to
            -- the CASE below for every row; reading the column instead of
            -- re-evaluating the GLOB/substr CASE per row avoids that work in
            -- the sort (idx_records_date_sort covers the column).
            {'records.date_sort' if 'date_sort' in record_columns else record_date_sql.strip()} DESC,
            COALESCE(records.time, '') DESC,
            records.id DESC
        LIMIT ?
    """
    # Fetch more than `limit` so the post_id dedupe below still has enough
    # distinct posts to surface after duplicates are collapsed.
    FETCH_MULTIPLIER = 3
    params.append(limit * FETCH_MULTIPLIER)

    return _homepage_recent_records_dedupe(
        conn,
        conn.execute(sql, params).fetchall(),
        limit=limit,
    )


def _homepage_recent_records_dedupe(conn, rows, *, limit: int):
    """Collapse duplicate posts from the ticker feed, then annotate.

    The SQL already picks the newest clean post per blotter, but two
    distinct records from the same post can still appear in the result
    set. This helper keeps the first occurrence of each post_id and
    caps the final list at `limit`, so a single post never saturates
    the ticker.
    """
    seen_posts: set[int] = set()
    deduped: list = []
    for row in rows:
        post_id = row['post_id']
        if post_id is None or post_id in seen_posts:
            continue
        seen_posts.add(post_id)
        deduped.append(row)
        if len(deduped) >= limit:
            break
    return _annotate_recent_records(conn, deduped)


def _homepage_most_viewed_pages(conn, limit=5):
    try:
        pv_conn = connect_page_views()
        path_rows = pv_conn.execute(
            """
            SELECT path, COUNT(*) AS view_count, MAX(created_at) AS last_viewed_at
            FROM page_views
            WHERE created_at >= datetime('now', '-7 days')
              AND path IS NOT NULL
              AND TRIM(path) != ''
              AND path != '/'
              AND path NOT LIKE '/admin%'
              AND path NOT LIKE '/api/%'
              AND path NOT LIKE '/static/%'
              AND path NOT LIKE '/uploads/%'
              AND path NOT LIKE '/manifest.json%'
              AND path NOT LIKE '/sw.js%'
              AND path NOT LIKE '/feed.xml%'
            GROUP BY path
            ORDER BY view_count DESC, last_viewed_at DESC
            LIMIT ?
            """,
            (limit * 3,),
        ).fetchall()
        pv_conn.close()
    except (sqlite3.Error, Exception):
        return []

    if not path_rows:
        return []

    post_ids = []
    record_ids = []
    for row in path_rows:
        path = (row['path'] or '').strip()
        if path.startswith('/post/'):
            tail = path.split('/post/', 1)[1].split('/', 1)[0]
            if tail.isdigit():
                post_ids.append(int(tail))
        elif path.startswith('/record/'):
            tail = path.split('/record/', 1)[1].split('/', 1)[0]
            if tail.isdigit():
                record_ids.append(int(tail))

    post_map = {}
    if post_ids:
        placeholders = ','.join('?' for _ in post_ids)
        post_rows = conn.execute(
            f"SELECT id, title, county FROM posts WHERE id IN ({placeholders})",
            post_ids,
        ).fetchall()
        post_map = {
            int(row['id']): {
                'label': row['title'] or f"Report {row['id']}",
                'meta': row['county'] or 'Report',
                'kind': 'Report',
            }
            for row in post_rows
        }

    record_map = {}
    if record_ids:
        placeholders = ','.join('?' for _ in record_ids)
        record_rows = conn.execute(
            f"""
            SELECT
                id,
                county,
                COALESCE(NULLIF(incident_type, ''), NULLIF(incident, ''), 'Incident') AS incident_label
            FROM records
            WHERE id IN ({placeholders})
            """,
            record_ids,
        ).fetchall()
        record_map = {
            int(row['id']): {
                'label': row['incident_label'],
                'meta': row['county'] or 'Record',
                'kind': 'Record',
            }
            for row in record_rows
        }

    generic_labels = {
        '/counties': ('Jurisdiction Directory', 'Statewide coverage', 'Directory'),
        '/cities': ('City Coverage', 'Jurisdiction coverage', 'Directory'),
        '/trends': ('Statewide Trends', '7-day movement', 'Trend'),
        '/arrests': ('Arrest Records', 'Recent arrest-linked entries', 'Desk'),
        '/support': ('Support Hub', 'Sponsorships and partnerships', 'Support'),
        '/jail-rosters': ('Jail Rosters', 'County detention lookup', 'Lookup'),
        '/detention': ('Detention Hub', 'County detention lookup', 'Lookup'),
        '/warrants': ('Warrant Resources', 'Court and county warrant access', 'Lookup'),
        '/courts': ('Montana Court Tracker', 'Hearings and public case pages', 'Courts'),
        '/case-status': ('Case Status Lookup', 'Free public case status search', 'Courts'),
        '/newsletter': ('Daily Digest Newsletter', 'Free daily email digest', 'Subscribe'),
    }

    viewed_pages = []
    for row in path_rows:
        path = (row['path'] or '').strip()
        label = None
        meta = None
        kind = 'Page'

        if path in generic_labels:
            label, meta, kind = generic_labels[path]
        elif path.startswith('/post/'):
            tail = path.split('/post/', 1)[1].split('/', 1)[0]
            if tail.isdigit():
                info = post_map.get(int(tail))
                if info:
                    label = info['label']
                    meta = info['meta']
                    kind = info['kind']
        elif path.startswith('/record/'):
            tail = path.split('/record/', 1)[1].split('/', 1)[0]
            if tail.isdigit():
                info = record_map.get(int(tail))
                if info:
                    label = info['label']
                    meta = info['meta']
                    kind = info['kind']
        elif path.startswith('/county/'):
            slug = path.split('/county/', 1)[1].split('/', 1)[0]
            county_page = COUNTY_DATA.get(slug)
            if county_page:
                label = f"{county_page['name']} County"
                meta = 'County desk'
                kind = 'Jurisdiction'
        elif path.startswith('/city/'):
            slug = path.split('/city/', 1)[1].split('/', 1)[0]
            city_page = CITY_DATA.get(slug)
            if city_page:
                label = city_page['name']
                meta = city_page.get('county_name') or 'City desk'
                kind = 'Jurisdiction'
        elif path.startswith('/laws/charge/'):
            slug = path.split('/laws/charge/', 1)[1].split('/', 1)[0]
            label = _titleize_slug(slug)
            meta = 'Charge explainer'
            kind = 'Reference'
        elif path.startswith('/case-journeys/'):
            slug = path.split('/case-journeys/', 1)[1].split('/', 1)[0]
            label = _titleize_slug(slug)
            meta = 'Case journey'
            kind = 'Timeline'

        if not label:
            clean_path = path.strip('/') or 'home'
            label = _titleize_slug(clean_path)
            meta = 'Public page'

        viewed_pages.append({
            'href': path,
            'label': label,
            'meta': meta,
            'kind': kind,
            'view_count': row['view_count'],
        })
        if len(viewed_pages) >= limit:
            break

    return viewed_pages


def _homepage_newsroom_context(
    conn,
    *,
    county='',
    city='',
    agency_type='',
    agency='',
    search_query='',
    date_sql_val='',
    status_filter='',
):
    recent_records = _homepage_recent_records(
        conn,
        county=county,
        city=city,
        agency_type=agency_type,
        agency=agency,
        search_query=search_query,
        date_sql_val=date_sql_val,
        status_filter=status_filter,
        limit=10,
    )
    return {
        'featured_records': recent_records[:3],
        'live_activity': recent_records[:8],
        'ticker_records': recent_records[:6],
        # The weekly ranking query groups over a very large page_views table and
        # can dominate homepage latency. Keep the sidebar in its empty state
        # until this is replaced with pre-aggregated analytics.
        'most_viewed_pages': [],
    }


def _parse_record_date(value):
    value = str(value or '').strip()
    if not value:
        return None
    for fmt in ('%m/%d/%y', '%m/%d/%Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def _weekly_snapshot(conn, window_days=7):
    raw_dates = {}
    for row in conn.execute(
        """
        SELECT DISTINCT date
        FROM records
        WHERE date IS NOT NULL AND TRIM(date) != ''
        """
    ).fetchall():
        normalized = _parse_record_date(row['date'])
        if normalized is None:
            continue
        raw_dates.setdefault(normalized, set()).add(row['date'])

    if not raw_dates:
        return None

    end_date = max(raw_dates)
    start_date = end_date - timedelta(days=window_days - 1)
    window_raw_dates = sorted(
        raw
        for normalized, originals in raw_dates.items()
        if start_date <= normalized <= end_date
        for raw in originals
    )
    if not window_raw_dates:
        return None

    placeholders = ','.join('?' for _ in window_raw_dates)
    total_records = conn.execute(
        f'SELECT COUNT(*) FROM records WHERE date IN ({placeholders})',
        window_raw_dates,
    ).fetchone()[0]

    top_counties = []
    for row in conn.execute(
        f"""
        SELECT COALESCE(NULLIF(county, ''), 'Unknown') AS county, COUNT(*) AS count
        FROM records
        WHERE date IN ({placeholders})
        GROUP BY COALESCE(NULLIF(county, ''), 'Unknown')
        ORDER BY count DESC, county ASC
        LIMIT 5
        """,
        window_raw_dates,
    ).fetchall():
        top_counties.append({
            'name': row['county'],
            'count': row['count'],
            'slug': _county_slug_for_name(row['county']),
        })

    top_incidents = [
        {'name': row['incident_type'] or 'Incident', 'count': row['count']}
        for row in conn.execute(
            f"""
            SELECT COALESCE(NULLIF(incident_type, ''), NULLIF(incident, ''), 'Incident') AS incident_type,
                   COUNT(*) AS count
            FROM records
            WHERE date IN ({placeholders})
            GROUP BY COALESCE(NULLIF(incident_type, ''), NULLIF(incident, ''), 'Incident')
            ORDER BY count DESC, incident_type ASC
            LIMIT 6
            """,
            window_raw_dates,
        ).fetchall()
    ]

    return {
        'start_date': start_date.strftime('%Y-%m-%d'),
        'end_date': end_date.strftime('%Y-%m-%d'),
        'total_records': total_records,
        'top_counties': top_counties,
        'top_incidents': top_incidents,
    }


def _human_join(items):
    values = [item for item in items if item]
    if not values:
        return ''
    if len(values) == 1:
        return values[0]
    if len(values) == 2:
        return f'{values[0]} and {values[1]}'
    return ', '.join(values[:-1]) + f', and {values[-1]}'


def _pretty_iso_date(value):
    try:
        parsed = datetime.strptime(value, '%Y-%m-%d')
    except (TypeError, ValueError):
        return value or ''
    return f"{parsed.strftime('%B')} {parsed.day}, {parsed.year}"


def _weekly_digest_workflow_defaults(conn):
    snapshot = _weekly_snapshot(conn)
    if not snapshot:
        return None

    top_counties = snapshot['top_counties'][:3]
    top_incidents = snapshot['top_incidents'][:3]
    county_names = [item['name'] for item in top_counties]
    county_phrase = _human_join(county_names) or 'Montana counties'
    start_label = _pretty_iso_date(snapshot['start_date'])
    end_label = _pretty_iso_date(snapshot['end_date'])
    lead_incident = top_incidents[0]['name'] if top_incidents else 'incident activity'

    title = (
        f"Montana Weekly Crime Roundup: {county_phrase} Led Activity Through {end_label}"
    )
    slug = f"montana-weekly-county-digest-{snapshot['end_date']}"
    excerpt = (
        f"Montana Blotter reviewed {snapshot['total_records']} public safety records "
        f"from {start_label} through {end_label}. {county_phrase} generated the most "
        f"visible county-level activity this week, with {lead_incident.lower()} appearing often."
    )

    county_lines = []
    for index, county in enumerate(top_counties, start=1):
        if county.get('slug'):
            county_lines.append(
                f"{index}. **[{county['name']} County](/county/{county['slug']})** led with "
                f"**{county['count']}** visible records."
            )
        else:
            county_lines.append(
                f"{index}. **{county['name']} County** led with **{county['count']}** visible records."
            )

    incident_lines = []
    for item in top_incidents:
        incident_lines.append(f"- **{item['name']}:** {item['count']} visible records")

    county_sections = []
    for county in top_counties:
        county_sections.append(
            "\n".join(
                [
                    f"### {county['name']} County",
                    "",
                    f"[Add 2-3 sentences on why {county['name']} County moved this week, "
                    f"what the archive showed, and the best next click for readers.]",
                    "",
                ]
            )
        )

    body_parts = [
        "## What stood out this week",
        "",
        (
            f"Montana Blotter reviewed **{snapshot['total_records']}** public safety records "
            f"indexed between **{start_label}** and **{end_label}**. "
            f"{county_phrase} generated the strongest county-level activity in this archive window."
        ),
        "",
        "## Top counties this week",
        "",
        *county_lines,
        "",
        "## Incident patterns that stood out",
        "",
        *incident_lines,
        "",
        "## County-by-county notes",
        "",
        "\n".join(county_sections) if county_sections else "[Add county notes here]",
        "",
        "## Best next clicks",
        "",
        "- [How to find Montana police blotters](/guides/how-to-find-montana-police-blotters)",
        "- [Yellowstone County arrests, jail roster, and warrant guide](/guides/yellowstone-county-arrests-jail-roster-and-warrant-guide)",
        "- [Montana county guides](/guides/montana-county-guides)",
        "- [Flathead County police blotter, warrant, and jail guide](/guides/flathead-county-police-blotter-warrant-and-jail-guide)",
        "- [How to find Montana warrants](/guides/how-to-find-montana-warrants)",
        "- [How to find Montana arrest records](/guides/how-to-find-montana-arrest-records)",
        "- [How to find Montana jail rosters](/guides/how-to-find-montana-jail-rosters)",
        "- [Montana annual roundups](/annual-roundups)",
        "",
        "## Methodology",
        "",
        (
            f"This roundup summarizes records indexed by Montana Blotter between "
            f"**{start_label}** and **{end_label}**. Counts reflect visible public records "
            f"in the archive during that window and may change as additional reports are ingested "
            f"or source data is corrected."
        ),
    ]

    title_options = [
        title,
        f"{county_phrase} Drove Montana Blotter Activity Through {end_label}",
        f"Montana Public Safety Roundup: {county_phrase} and {lead_incident} Through {end_label}",
    ]

    return {
        'title': title,
        'slug': slug,
        'excerpt': excerpt,
        'body': '\n'.join(body_parts).strip(),
        'author': 'Montana Blotter',
        'published': 0,
        'snapshot': snapshot,
        'top_counties': top_counties,
        'top_incidents': top_incidents,
        'title_options': title_options,
        'start_label': start_label,
        'end_label': end_label,
    }


def _search_console_header_key(value):
    return ' '.join((value or '').strip().lower().replace('_', ' ').split())


def _search_console_cell(row, aliases):
    for key, value in row.items():
        if _search_console_header_key(key) in aliases:
            return (value or '').strip()
    return ''


def _search_console_float(value):
    raw = (value or '').strip().replace(',', '')
    if not raw:
        return 0.0
    if raw.endswith('%'):
        raw = raw[:-1].strip()
    try:
        return float(raw)
    except ValueError:
        return 0.0


def _normalize_search_console_page(value):
    raw = (value or '').strip()
    if not raw:
        return ''
    parsed = urlparse(raw)
    path = parsed.path if (parsed.scheme or parsed.netloc) else raw
    if not path.startswith('/'):
        path = '/' + path
    if len(path) > 1 and path.endswith('/'):
        path = path[:-1]
    return path or '/'


def _parse_search_console_csv(file_storage):
    payload = file_storage.read()
    if not payload:
        raise ValueError('The uploaded Search Console CSV is empty.')

    text = None
    for encoding in ('utf-8-sig', 'utf-8', 'utf-16'):
        try:
            text = payload.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError('The Search Console CSV could not be decoded as UTF-8 or UTF-16.')

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError('The Search Console CSV is missing headers.')

    query_aliases = {'query', 'queries', 'top query', 'top queries', 'search query', 'search queries'}
    page_aliases = {'page', 'pages', 'top page', 'top pages', 'landing page', 'landing pages'}
    clicks_aliases = {'clicks'}
    impressions_aliases = {'impressions'}
    ctr_aliases = {'ctr'}
    position_aliases = {'position', 'avg position', 'average position'}

    rows = []
    for row in reader:
        query = _search_console_cell(row, query_aliases)
        page = _normalize_search_console_page(_search_console_cell(row, page_aliases))
        if not query and not page:
            continue
        rows.append({
            'query': query,
            'page': page,
            'clicks': _search_console_float(_search_console_cell(row, clicks_aliases)),
            'impressions': _search_console_float(_search_console_cell(row, impressions_aliases)),
            'ctr': _search_console_float(_search_console_cell(row, ctr_aliases)),
            'position': _search_console_float(_search_console_cell(row, position_aliases)),
        })

    if not rows:
        raise ValueError('The Search Console CSV did not contain any query or page rows.')

    has_queries = any(row['query'] for row in rows)
    has_pages = any(row['page'] for row in rows)
    if has_queries and has_pages:
        source_kind = 'mixed'
    elif has_queries:
        source_kind = 'queries'
    elif has_pages:
        source_kind = 'pages'
    else:
        source_kind = 'unknown'

    return source_kind, rows


def _store_search_console_import(conn, source_filename, source_kind, rows):
    cursor = conn.execute(
        'INSERT INTO search_console_imports (source_filename, source_kind, row_count) VALUES (?, ?, ?)',
        (source_filename, source_kind, len(rows)),
    )
    import_id = cursor.lastrowid
    conn.executemany(
        '''
        INSERT INTO search_console_rows (import_id, query, page, clicks, impressions, ctr, position)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ''',
        [
            (
                import_id,
                row['query'],
                row['page'],
                row['clicks'],
                row['impressions'],
                row['ctr'],
                row['position'],
            )
            for row in rows
        ],
    )
    return import_id


def _latest_search_console_import(conn, kind=None):
    if kind == 'queries':
        kinds = ('queries', 'mixed')
    elif kind == 'pages':
        kinds = ('pages', 'mixed')
    else:
        kinds = None

    if kinds:
        placeholders = ','.join('?' for _ in kinds)
        return conn.execute(
            f'''
            SELECT id, source_filename, source_kind, row_count, created_at
            FROM search_console_imports
            WHERE source_kind IN ({placeholders})
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            ''',
            kinds,
        ).fetchone()

    return conn.execute(
        '''
        SELECT id, source_filename, source_kind, row_count, created_at
        FROM search_console_imports
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        '''
    ).fetchone()


def _search_console_rows_for_import(conn, import_id):
    return conn.execute(
        '''
        SELECT query, page, clicks, impressions, ctr, position
        FROM search_console_rows
        WHERE import_id = ?
        ORDER BY impressions DESC, clicks DESC, position ASC, id ASC
        ''',
        (import_id,),
    ).fetchall()


def _search_console_query_intents(rows):
    buckets = []
    for row in rows:
        query = (row['query'] or '').lower()
        impressions = float(row['impressions'] or 0)
        if 'warrant' in query:
            buckets.append(('Warrant Search', impressions))
        if 'jail' in query or 'roster' in query or 'inmate' in query:
            buckets.append(('Jail Roster', impressions))
        if 'arrest' in query or 'booking' in query or 'bookings' in query:
            buckets.append(('Arrests', impressions))
        if 'blotter' in query or 'police' in query or 'daily activity' in query:
            buckets.append(('Police Blotter', impressions))

    ranked = {}
    for label, impressions in buckets:
        ranked[label] = ranked.get(label, 0.0) + impressions

    ordered = sorted(ranked.items(), key=lambda item: (-item[1], item[0]))
    return [label for label, _score in ordered]


def _search_console_match_queries(path, rows):
    path = _normalize_search_console_page(path)
    direct = [
        row for row in rows
        if row['query'] and _normalize_search_console_page(row['page']) == path
    ]
    if direct:
        return direct

    fallback = []
    if path == '/':
        fallback = [row for row in rows if row['query']]
    elif path.startswith('/county/'):
        slug = path.split('/')[-1]
        county = COUNTY_DATA.get(slug)
        if county:
            terms = [county['name'].lower()]
            if county.get('seat'):
                terms.append(county['seat'].lower())
            fallback = [
                row for row in rows
                if row['query'] and any(term in row['query'].lower() for term in terms)
            ]
    elif path.startswith('/city/'):
        slug = path.split('/')[-1]
        city = CITY_DATA.get(slug)
        if city:
            terms = [city['name'].lower(), city['county'].lower()]
            fallback = [
                row for row in rows
                if row['query'] and any(term in row['query'].lower() for term in terms)
            ]
    elif path.startswith('/warrants/'):
        slug = path.split('/')[-1]
        county = COUNTY_DATA.get(slug)
        if county:
            terms = [county['name'].lower()]
            if county.get('seat'):
                terms.append(county['seat'].lower())
            fallback = [
                row for row in rows
                if row['query']
                and 'warrant' in row['query'].lower()
                and any(term in row['query'].lower() for term in terms)
            ]

    return fallback


def _search_console_suggest_snippet(path, matched_queries):
    intents = _search_console_query_intents(matched_queries)
    top_queries = [row['query'] for row in matched_queries[:3] if row['query']]

    if path == '/':
        title = 'Montana Police Blotter, Jail Rosters, Warrants, and Arrest Records'
        meta = (
            'Search Montana police blotter pages, jail rosters, warrant guides, and arrest records '
            'using county and city pages built around the queries readers actually use.'
        )
        return title, meta, top_queries

    if path.startswith('/county/'):
        slug = path.split('/')[-1]
        county = COUNTY_DATA.get(slug)
        if county:
            labels = intents[:3] or ['Arrests', 'Jail Roster', 'Police Blotter']
            title = f"{county['name']} County " + _human_join(labels)
            meta = (
                f"Search {county['name']} County public safety pages for "
                f"{', '.join(label.lower() for label in labels[:2])}"
                f"{', and ' + labels[2].lower() if len(labels) > 2 else ''}. "
                f"Built from live query demand and linked into local county resources."
            )
            return title, meta, top_queries

    if path.startswith('/city/'):
        slug = path.split('/')[-1]
        city = CITY_DATA.get(slug)
        if city:
            labels = intents[:3] or ['Police Blotter', 'Arrests', 'Warrant Links']
            title = f"{city['name']} " + _human_join(labels)
            meta = (
                f"Search {city['name']} police blotter coverage, {city['county']} County arrest resources, "
                f"and follow-up warrant or jail links aligned to the searches bringing readers to this page."
            )
            return title, meta, top_queries

    if path.startswith('/warrants/'):
        slug = path.split('/')[-1]
        county = COUNTY_DATA.get(slug)
        if county:
            title = f"{county['name']} County Warrant Search, Jail Roster, and Arrest Links"
            meta = (
                f"Search {county['name']} County warrants with county jail roster links, arrest follow-up paths, "
                f"and search-intent language pulled from recent Search Console exports."
            )
            return title, meta, top_queries

    return '', '', top_queries


def _search_console_workflow_context(conn):
    latest_query_import = _latest_search_console_import(conn, kind='queries')
    latest_page_import = _latest_search_console_import(conn, kind='pages')
    import_history = conn.execute(
        '''
        SELECT id, source_filename, source_kind, row_count, created_at
        FROM search_console_imports
        ORDER BY created_at DESC, id DESC
        LIMIT 6
        '''
    ).fetchall()

    query_rows = _search_console_rows_for_import(conn, latest_query_import['id']) if latest_query_import else []
    page_rows = _search_console_rows_for_import(conn, latest_page_import['id']) if latest_page_import else []

    top_queries = [dict(row) for row in query_rows[:10]]

    aggregated_pages = {}
    for row in page_rows:
        path = _normalize_search_console_page(row['page'])
        if not path:
            continue
        entry = aggregated_pages.setdefault(path, {
            'path': path,
            'clicks': 0.0,
            'impressions': 0.0,
            'ctr': 0.0,
            'position_weight': 0.0,
            'position_impressions': 0.0,
        })
        entry['clicks'] += float(row['clicks'] or 0)
        entry['impressions'] += float(row['impressions'] or 0)
        entry['ctr'] += float(row['ctr'] or 0)
        entry['position_weight'] += float(row['position'] or 0) * max(float(row['impressions'] or 0), 1.0)
        entry['position_impressions'] += max(float(row['impressions'] or 0), 1.0)

    page_opportunities = []
    for entry in sorted(aggregated_pages.values(), key=lambda item: (-item['impressions'], -item['clicks'], item['path']))[:10]:
        matched_queries = _search_console_match_queries(entry['path'], query_rows)[:5]
        suggested_title, suggested_meta, supporting_queries = _search_console_suggest_snippet(entry['path'], matched_queries)
        avg_position = (
            entry['position_weight'] / entry['position_impressions']
            if entry['position_impressions'] else 0.0
        )
        page_opportunities.append({
            'path': entry['path'],
            'clicks': round(entry['clicks'], 2),
            'impressions': round(entry['impressions'], 2),
            'avg_position': round(avg_position, 2),
            'suggested_title': suggested_title,
            'suggested_meta': suggested_meta,
            'supporting_queries': supporting_queries,
        })

    return {
        'latest_query_import': latest_query_import,
        'latest_page_import': latest_page_import,
        'import_history': import_history,
        'top_queries': top_queries,
        'page_opportunities': page_opportunities,
    }


def _meeting_documents_map(conn, meeting_ids):
    documents = defaultdict(list)
    if not meeting_ids:
        return documents

    placeholders = ','.join('?' for _ in meeting_ids)
    rows = conn.execute(
        f'''
        SELECT meeting_id, label, document_type, url, target_type
        FROM meeting_documents
        WHERE meeting_id IN ({placeholders})
        ORDER BY
            CASE document_type
                WHEN 'agenda' THEN 0
                WHEN 'packet' THEN 1
                WHEN 'minutes' THEN 2
                ELSE 3
            END,
            id
        ''',
        list(meeting_ids),
    ).fetchall()
    for row in rows:
        documents[row['meeting_id']].append(dict(row))
    return documents


def _public_meetings_dashboard_context():
    q = (request.args.get('q') or '').strip()
    county = (request.args.get('county') or '').strip()
    city = (request.args.get('city') or '').strip()
    conn = get_db()
    ensure_public_meeting_schema(conn)
    effective_status_sql = _effective_meeting_status_sql()

    sql = f'''
        SELECT
            public_meetings.*,
            {effective_status_sql} AS effective_status,
            meeting_sources.name AS source_name,
            meeting_sources.source_url AS source_listing_url,
            meeting_sources.last_success_at AS source_last_success_at,
            meeting_sources.last_scraped_at AS source_last_scraped_at,
            meeting_locations.display_name AS location_display_name,
            meeting_locations.location_type,
            meeting_locations.county_name,
            meeting_locations.city_name
        FROM public_meetings
        JOIN meeting_sources ON meeting_sources.id = public_meetings.source_id
        LEFT JOIN meeting_locations ON meeting_locations.id = public_meetings.location_id
        WHERE public_meetings.is_current = 1
          AND {effective_status_sql} = 'upcoming'
    '''
    params = []
    if q:
        token = f'%{q}%'
        sql += '''
          AND (
              public_meetings.title LIKE ?
              OR COALESCE(public_meetings.body_name, '') LIKE ?
              OR COALESCE(public_meetings.location_name, '') LIKE ?
              OR COALESCE(meeting_locations.county_name, '') LIKE ?
              OR COALESCE(meeting_locations.city_name, '') LIKE ?
          )
        '''
        params.extend([token, token, token, token, token])
    if county:
        sql += ' AND COALESCE(meeting_locations.county_name, "") = ?'
        params.append(county)
    if city:
        sql += ' AND COALESCE(meeting_locations.city_name, "") = ?'
        params.append(city)

    sql += '''
        ORDER BY
            CASE WHEN COALESCE(public_meetings.meeting_date, '') = '' THEN 1 ELSE 0 END,
            public_meetings.meeting_date ASC,
            public_meetings.meeting_time ASC,
            public_meetings.title ASC
        LIMIT 150
    '''
    meetings = conn.execute(sql, params).fetchall()
    documents_map = _meeting_documents_map(conn, [row['id'] for row in meetings])
    latest_sync_row = conn.execute(
        '''
        SELECT MAX(last_success_at) AS last_success_at
        FROM meeting_sources
        WHERE is_active = 1
        '''
    ).fetchone()
    counties = [
        row['county_name']
        for row in conn.execute(
            '''
            SELECT DISTINCT county_name
            FROM meeting_locations
            WHERE county_name IS NOT NULL AND county_name != ''
            ORDER BY county_name
            '''
        ).fetchall()
    ]
    cities = [
        row['city_name']
        for row in conn.execute(
            '''
            SELECT DISTINCT city_name
            FROM meeting_locations
            WHERE city_name IS NOT NULL AND city_name != ''
            ORDER BY city_name
            '''
        ).fetchall()
    ]
    source_count = conn.execute(
        'SELECT COUNT(*) AS cnt FROM meeting_sources WHERE is_active = 1'
    ).fetchone()['cnt']
    conn.close()

    meeting_cards = []
    for row in meetings:
        documents = documents_map.get(row['id'], [])
        primary_agenda = next((document for document in documents if document['document_type'] == 'agenda'), None)
        meeting_cards.append(
            {
                **dict(row),
                'documents': documents,
                'primary_agenda': primary_agenda,
                'has_documents': bool(documents),
            }
        )

    canonical_url = (getattr(config, 'AGENDAS_BASE_URL', '') or '').strip()
    if not canonical_url:
        canonical_url = f'{BASE_URL}/meetings'

    return {
        'meetings': meeting_cards,
        'meeting_count': len(meeting_cards),
        'counties': counties,
        'cities': cities,
        'selected_county': county,
        'selected_city': city,
        'q': q,
        'source_count': source_count,
        'latest_sync_at': latest_sync_row['last_success_at'] if latest_sync_row else None,
        'page_title': 'Public Meetings Dashboard',
        'meta_description': 'Search Montana city council and county commission agendas, minutes, packets, and upcoming public meeting schedules in one statewide dashboard.',
        'canonical_url': canonical_url.rstrip('/'),
        'og_title': 'Montana Public Meetings Dashboard',
        'og_description': 'Centralized Montana meeting agendas, minutes, and schedules for cities and counties across the state.',
        'active_nav': 'meetings',
    }


def _safe_public_status():
    """Build a defensive status payload for footer rendering.

    Returns a baseline of {'ok': True, 'uptime_ratio': None, ...}
    if the UptimeRobot call or import fails for any reason, so the
    footer template never raises during render.
    """
    try:
        from services.ops import status as _status
        return _status.summarize(local_ok=True)
    except Exception:
        return {
            'ok': True,
            'uptime_ratio': None,
            'monitored_by': 'none',
            'monitored_at': '',
            'source': 'self',
        }


def _header_stats():
    """Live counts for the newspaper masthead stats hub.

    Failures are swallowed so a missing table never breaks every public page.
    """
    try:
        conn = get_db()
    except Exception:
        return {}
    try:
        stats = {
            'courts': conn.execute("SELECT COUNT(*) FROM court_events").fetchone()[0],
            'jails': conn.execute("SELECT COUNT(*) FROM jail_bookings WHERE COALESCE(is_current, 1) = 1").fetchone()[0],
            'missing': conn.execute("SELECT COUNT(*) FROM missing_persons WHERE status = 'missing'").fetchone()[0],
            'warrants': conn.execute("SELECT COUNT(*) FROM warrants WHERE status = 'active'").fetchone()[0],
            'sanctions': conn.execute("SELECT COUNT(*) FROM license_sanctions WHERE COALESCE(is_active, 1) = 1").fetchone()[0],
            'offenders': conn.execute("SELECT COUNT(*) FROM sex_offenders WHERE status = 'active'").fetchone()[0],
            'blotters': conn.execute("SELECT COUNT(*) FROM blotters").fetchone()[0],
            'records': conn.execute("SELECT COUNT(*) FROM records").fetchone()[0],
        }
    except Exception:
        stats = {}
    finally:
        conn.close()
    return stats


@app.context_processor
def inject_public_nav():
    home_href = BASE_URL if _is_agendas_host() else '/'
    public_user = _get_public_user()
    subscribe_variant = 'subscribe'
    try:
        seed = f"{_client_ip()}|{request.headers.get('User-Agent', '')}"
        subscribe_variant = 'alerts' if (int(hashlib.sha256(seed.encode()).hexdigest(), 16) % 2) else 'subscribe'
    except Exception:
        subscribe_variant = 'subscribe'
    subscribe_nav_label = 'Get Alerts' if subscribe_variant == 'alerts' else 'Subscribe'
    public_primary_nav_items = [
        {'id': 'home', 'href': home_href, 'label': 'Home'},
        {'id': 'arrests', 'href': '/arrests', 'label': 'Arrests'},
        {'id': 'courts', 'href': '/courts', 'label': 'Courts'},
        {'id': 'counties', 'href': '/counties', 'label': 'Counties'},
        {'id': 'sex_offender_updates', 'href': '/sex-offender-updates', 'label': 'Sexual & Violent Registry'},
                {'id': 'sex_offender_map', 'href': '/sex-offender-map', 'label': 'SVOR Map'},
    ]
    public_more_nav_groups = [
        {
            'title': 'Find records',
            'items': [
                {'id': 'jail_bookings', 'href': '/jail-bookings', 'label': 'Jail Bookings'},
                {'id': 'wanted', 'href': '/wanted', 'label': 'Active Warrants'},
                {'id': 'case_journeys', 'href': '/case-journeys', 'label': 'Case Tracking'},
                {'id': 'meetings', 'href': _public_meetings_href(), 'label': 'Public Meetings'},
            ],
        },
        {
            'title': 'Maps & data',
            'items': [
                {'id': 'crime_atlas', 'href': '/crime-atlas', 'label': 'Crime Map'},
                {'id': 'crime_data', 'href': '/crime-data', 'label': 'Crime Data'},
                {'id': 'crime_database', 'href': '/crime-database', 'label': 'Crime Database'},
                {'id': 'crime_observatory', 'href': '/montana-observatory', 'label': 'Crime Observatory'},
                {'id': 'crashes', 'href': '/crashes', 'label': 'Highway Crashes'},
                {'id': 'mhp_records', 'href': '/mhp-records', 'label': 'MHP Records'},
                {'id': 'crime_trends', 'href': '/crime-trends', 'label': 'Crime Trends'},
                {'id': 'case_lifecycles', 'href': '/case-lifecycles', 'label': 'Case Lifecycles'},
                {'id': 'data_center', 'href': '/datacenter', 'label': 'Data Center'},
                {'id': 'county-coverage', 'href': '/county-coverage', 'label': 'Coverage'},
                {'id': 'leaderboard', 'href': '/leaderboard', 'label': 'Leaderboard'},
            ],
        },
        {
            'title': 'Safety & services',
            'items': [
                {'id': 'missing_persons', 'href': '/missing-persons', 'label': 'Missing Persons'},
                {'id': 'code_violations', 'href': '/code-violations', 'label': 'Code Violations'},
                {'id': 'license_sanctions', 'href': '/license-sanctions', 'label': 'License Sanctions'},
                {'id': 'bail_bonds', 'href': '/bail-bonds', 'label': 'Bail Bonds'},
            ],
        },
        {
            'title': 'News & help',
            'items': [
                {'id': 'blog', 'href': '/blog', 'label': 'Blog'},
                {'id': 'learn', 'href': '/learn', 'label': 'Know Your Rights'},
                {'id': 'support', 'href': '/support', 'label': 'Help & Support'},
            ],
        },
    ]
    if public_user and getattr(public_user, 'is_subscribed', False):
        public_more_nav_groups.append(
            {
                'title': 'Your account',
                'items': [
                    {
                        'id': 'bondsman_portal',
                        'href': '/bondsman/command-center',
                        'label': 'Bondsman Portal',
                    },
                ],
            }
        )
    public_secondary_nav_items = []
    all_public_nav_items = public_primary_nav_items + [
        item for group in public_more_nav_groups for item in group['items']
    ]
    nav_items_by_id = {item['id']: item for item in all_public_nav_items}
    public_nav_menu_labels_by_href = {item['href']: item['label'] for item in all_public_nav_items}
    public_nav_full_labels_by_href = {item['href']: item['label'] for item in all_public_nav_items}
    public_mobile_short_label_legend = ''
    public_action_labels = {
        'subscribe': subscribe_nav_label,
        'subscribe_full': 'Subscribe',
        'account': 'Account',
        'sign_in': 'Sign In',
        'join': 'Join',
        'sign_out': 'Sign Out',
        'terms': 'Terms',
        'more': 'More',
    }
    public_footer_items = [
        {'href': home_href, 'label': 'Home'},
        {'href': _public_meetings_href(), 'label': 'Meetings'},
        {'href': '/courts', 'label': 'Courts'},
        {'href': '/case-status', 'label': 'Case Status Lookup'},
        {'href': '/court-sources', 'label': 'Court Data Sources'},
        {'href': '/sources', 'label': 'Sources by County'},
        {'href': '/case-journeys', 'label': 'Case Journeys'},
        {'href': '/missing-persons', 'label': 'Missing Persons'},
        {'href': '/wanted', 'label': 'Active Warrants'},
        {'href': '/arrests', 'label': 'Arrests'},
        {'href': '/counties', 'label': 'Counties'},
        {'href': '/jail-bookings', 'label': 'Jail Bookings'},
        {'href': '/bail-bonds', 'label': 'Bail Bonds'},
        {'href': '/bondsman/command-center', 'label': 'Bondsman Portal'} if public_user and getattr(public_user, 'is_subscribed', False) else None,
        {'href': '/learn', 'label': 'Know Your Rights'},
        {'href': '/support', 'label': 'Support'},
        {'href': '/advertise/bail-bonds', 'label': 'Advertise'},
        {'href': '/sponsored-digest', 'label': 'Sponsor a Digest'},
        {'href': '/recovery-centers', 'label': 'Recovery Centers'},
        {'href': '/code-violations', 'label': 'Code Violations'},
        {'href': '/license-sanctions', 'label': 'License Sanctions'},
        {'href': '/sex-offender-updates', 'label': 'Sexual & Violent Registry'},
        {'href': '/subscribe', 'label': 'Subscribe'},
        {'href': '/newsletter', 'label': 'Daily Digest'},
        {'href': '#modal-standards', 'label': 'Standards'},
        {'href': '#modal-corrections', 'label': 'Corrections'},
        {'href': '/transparency', 'label': 'PII Transparency'},
        {'href': '/terms-of-use', 'label': 'Terms'},
        {'href': '/privacy', 'label': 'Privacy'},
    ]
    footer_featured_city_items = []
    return {
        'public_primary_nav_items': public_primary_nav_items,
        'public_more_nav_groups': public_more_nav_groups,
        'public_secondary_nav_items': public_secondary_nav_items,
        'public_nav_menu_labels_by_href': public_nav_menu_labels_by_href,
        'public_nav_full_labels_by_href': public_nav_full_labels_by_href,
        'public_mobile_short_label_legend': public_mobile_short_label_legend,
        'public_action_labels': public_action_labels,
        'public_nav_experiment': {'subscribe_variant': subscribe_variant},
        'public_footer_items': [item for item in public_footer_items if item],
        'footer_featured_city_items': footer_featured_city_items,
        # Live status payload for the footer badge. Fetches UptimeRobot
        # via services.ops.status (cached 60s in-process). If the call
        # fails for any reason, fall back to a "self only" payload so
        # the footer never crashes a page render.
        'public_status': _safe_public_status(),
        'current_year': datetime.now().year,
        'today': datetime.now().strftime('%A, %B %d, %Y'),
        'public_user': public_user,
        'winter_storm_banner': _winter_storm_banner_config(),
        'header_stats': _header_stats(),
    }

class User(UserMixin):
    def __init__(self, id, username, role='super_admin', email=None, account_active=True, last_login_at=None, mfa_enabled=False):
        self.id = id
        self.username = username
        self.role = (role or 'super_admin').strip() or 'super_admin'
        self.email = email or ''
        self.account_active = bool(account_active)
        self.last_login_at = last_login_at
        self.mfa_enabled = bool(mfa_enabled)

    @property
    def is_active(self):
        return self.account_active

    @property
    def role_label(self):
        return ROLE_LABELS.get(self.role, self.role.replace('_', ' ').title())

    @property
    def can_access_admin(self):
        return self.account_active and self.role in ADMIN_ACCESS_ROLES

    @classmethod
    def from_row(cls, row):
        return cls(
            row['id'],
            row['username'],
            role=row['role'] if 'role' in row.keys() else 'super_admin',
            email=row['email'] if 'email' in row.keys() else None,
            account_active=bool(row['is_active']) if 'is_active' in row.keys() else True,
            last_login_at=row['last_login_at'] if 'last_login_at' in row.keys() else None,
            mfa_enabled=bool(row['mfa_enabled']) if 'mfa_enabled' in row.keys() else False,
        )

@login_manager.user_loader
def load_user(user_id):
    conn = get_db()
    res = conn.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
    conn.close()
    if res and bool(res['is_active']) and (res['role'] or '').strip() in ADMIN_ACCESS_ROLES:
        return User.from_row(res)
    return None


def _log_admin_action(action: str, target_type: str = '', target_id=None, metadata=None, user_id=None, conn=None):
    own_conn = conn is None
    if own_conn:
        conn = get_db()

    try:
        actor_id = user_id
        if actor_id is None and getattr(current_user, 'is_authenticated', False):
            actor_id = current_user.id
        conn.execute(
            '''
            INSERT INTO audit_logs (user_id, action, target_type, target_id, ip_address, metadata_json)
            VALUES (?, ?, ?, ?, ?, ?)
            ''',
            (
                actor_id,
                (action or '').strip()[:120],
                (target_type or '').strip()[:80] or None,
                str(target_id)[:120] if target_id is not None else None,
                _client_ip()[:128] if has_request_context() else None,
                json.dumps(metadata or {}, sort_keys=True)[:4000] if metadata is not None else None,
            ),
        )
        if own_conn:
            conn.commit()
    finally:
        if own_conn:
            conn.close()


# ==========================================
# PAGE VIEW TRACKING
# ==========================================

@app.before_request
def track_page_view():
    """Log public page views for visitor analytics (admin routes and static files excluded)."""
    if request.path.startswith('/admin') or request.path.startswith('/static'):
        return
    if request.path in (
        '/api/pattern-click',
        '/api/subscribe-event',
        '/api/funnel/event',
        '/api/donate-event',
        '/api/donate/create-checkout-session',
        '/webhooks/stripe',
        '/favicon.ico',
        '/feed.xml',
        '/robots.txt',
        '/sitemap.xml',
        '/sitemap-static.xml',
        '/sitemap-locations.xml',
        '/sitemap-posts.xml',
        '/sitemap-blog.xml',
        '/sitemap-charges.xml',
        '/sitemap-sex-offenders.xml',
    ):
        return
    ip_hash = hashlib.sha256((_client_ip() or '').encode()).hexdigest()[:16]
    referrer = (request.referrer or '')[:500]
    conn = None
    try:
        # page_views lives in a separate local SQLite database to avoid
        # bloating the Turso-synced main database.
        conn = connect_page_views(row_factory=None)
        conn.execute(
            'INSERT INTO page_views (path, ip_hash, referrer) VALUES (?, ?, ?)',
            (request.path, ip_hash, referrer)
        )
        conn.commit()
    except (sqlite3.Error, Exception):
        pass  # Never break the site for analytics
    finally:
        if conn is not None:
            try:
                conn.close()
            except (sqlite3.Error, Exception):
                pass


def _record_subscribe_event(event_type, source='', page_path='', email='', conn=None):
    event_type = (event_type or '').strip()[:40]
    if not event_type:
        return
    safe_source = (source or '').strip()[:80]
    safe_path = (page_path or request.path or '')[:255]
    referrer = (request.referrer or '')[:500]
    ip_hash = hashlib.sha256((_client_ip() or '').encode()).hexdigest()[:16]
    email_hash = ''
    if email:
        email_hash = hashlib.sha256(email.strip().lower().encode()).hexdigest()[:16]

    event = {
        'event_type': event_type,
        'source': safe_source,
        'page_path': safe_path,
        'ip_hash': ip_hash,
        'referrer': referrer,
        'email_hash': email_hash,
    }

    if has_request_context() and getattr(current_app, 'testing', False):
        # Tests write inline (no background writer), but a caller that already
        # holds an open write transaction on `conn` must share it — a second
        # connection would deadlock on SQLite's writer lock.
        _write_subscribe_event(event, conn=conn)
        return

    _enqueue_subscribe_event(event)


_SUBSCRIBE_EVENT_QUEUE: Queue[dict[str, str]] = Queue(maxsize=2048)
_SUBSCRIBE_EVENT_WRITER_STARTED = False
_SUBSCRIBE_EVENT_WRITER_LOCK = threading.Lock()


def _write_subscribe_event(event: dict[str, str], conn=None) -> None:
    import logging
    own_conn = None
    try:
        if conn is None:
            own_conn = get_db()
            conn = own_conn
        conn.execute(
            '''
            INSERT INTO subscribe_events (
                event_type, source, page_path, ip_hash, referrer, email_hash
            ) VALUES (?, ?, ?, ?, ?, ?)
            ''',
            (
                event['event_type'],
                event['source'],
                event['page_path'],
                event['ip_hash'],
                event['referrer'],
                event['email_hash'],
            ),
        )
        if own_conn is not None:
            own_conn.commit()
    except Exception:
        logging.getLogger(__name__).exception('Failed to write subscribe_event %s', event.get('event_type'))
    finally:
        if own_conn is not None:
            try:
                own_conn.close()
            except Exception:
                pass


def _subscribe_event_writer() -> None:
    while True:
        event = _SUBSCRIBE_EVENT_QUEUE.get()
        try:
            _write_subscribe_event(event)
        finally:
            _SUBSCRIBE_EVENT_QUEUE.task_done()


def _ensure_subscribe_event_writer() -> None:
    global _SUBSCRIBE_EVENT_WRITER_STARTED
    if _SUBSCRIBE_EVENT_WRITER_STARTED:
        return
    with _SUBSCRIBE_EVENT_WRITER_LOCK:
        if _SUBSCRIBE_EVENT_WRITER_STARTED:
            return
        threading.Thread(
            target=_subscribe_event_writer,
            name='subscribe-event-writer',
            daemon=True,
        ).start()
        _SUBSCRIBE_EVENT_WRITER_STARTED = True


def _enqueue_subscribe_event(event: dict[str, str]) -> None:
    _ensure_subscribe_event_writer()
    try:
        _SUBSCRIBE_EVENT_QUEUE.put_nowait(event)
    except Full:
        # Analytics should never block the request path.
        pass


def _subscriber_email_hash(email):
    normalized = (email or '').strip().lower()
    if not normalized:
        return ''
    return hashlib.sha256(normalized.encode()).hexdigest()[:16]


def _table_columns(conn, table_name):
    try:
        return {row[1] for row in conn.execute(f'PRAGMA table_info({table_name})').fetchall()}
    except sqlite3.OperationalError:
        return set()


_SUBSCRIBER_SCHEMA_READY = False
_SUBSCRIBER_SCHEMA_LOCK = threading.Lock()


from core.schema_guard import schema_bootstrap_once
@schema_bootstrap_once
def _ensure_subscriber_schema(conn):
    """Bootstrap the subscriber tables.

    The DDL below takes a SQLite write lock, so calling it on every request
    made /subscribe and /newsletter throw "database is locked" (HTTP 500)
    whenever a cron writer held the DB -- anonymous visitors could not sign up.
    Bootstrap once per process instead.
    """
    global _SUBSCRIBER_SCHEMA_READY
    if _SUBSCRIBER_SCHEMA_READY:
        return
    with _SUBSCRIBER_SCHEMA_LOCK:
        if _SUBSCRIBER_SCHEMA_READY:
            return
        # Cheap read-only check first: in steady state both tables already
        # exist, so the request path never has to take a write lock at all.
        try:
            present = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('subscribers', 'subscribe_events')"
                ).fetchall()
            }
        except sqlite3.Error:
            present = set()
        if {'subscribers', 'subscribe_events'} <= present:
            try:
                columns = _table_columns(conn, 'subscribers')
                missing = {
                    'confirm_token', 'confirmed_at', 'user_id',
                    'consent_source', 'consent_at',
                } - set(columns)
            except sqlite3.Error:
                missing = set({})
            if not missing:
                _SUBSCRIBER_SCHEMA_READY = True
                return
            _bootstrap_subscriber_schema(conn)
            _SUBSCRIBER_SCHEMA_READY = True
            return
        _bootstrap_subscriber_schema(conn)
        _SUBSCRIBER_SCHEMA_READY = True


def _bootstrap_subscriber_schema(conn):
    conn.execute(
        '''
        CREATE TABLE IF NOT EXISTS subscribers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            counties TEXT DEFAULT '',
            token TEXT NOT NULL,
            active INTEGER DEFAULT 1,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now')),
            source TEXT,
            notes TEXT
        )
        '''
    )
    conn.execute('CREATE INDEX IF NOT EXISTS idx_subscribers_active ON subscribers(active)')
    existing_columns = _table_columns(conn, 'subscribers')
    for col, definition in [
        ('updated_at', 'TEXT'),
        ('source', 'TEXT'),
        ('notes', 'TEXT'),
        ('phone', 'TEXT'),
        ('agency_name', "TEXT NOT NULL DEFAULT ''"),
        ('phone_number_sms', "TEXT NOT NULL DEFAULT ''"),
        ('counties_of_interest', "TEXT NOT NULL DEFAULT '[]'"),
        ('charge_types_of_interest', "TEXT NOT NULL DEFAULT '[\"all\"]'"),
        ('subscription_status', "TEXT NOT NULL DEFAULT 'active'"),
        ('subscriber_plan', "TEXT NOT NULL DEFAULT 'free'"),
        ('wants_notifications', 'INTEGER NOT NULL DEFAULT 0'),
        ('notification_channels', "TEXT NOT NULL DEFAULT 'email'"),
        ('confirm_token', 'TEXT'),
        ('confirmed_at', 'TEXT'),
        ('user_id', 'INTEGER'),
        ('consent_source', 'TEXT'),
        ('consent_at', 'TEXT'),
    ]:
        if col not in existing_columns:
            conn.execute(f'ALTER TABLE subscribers ADD COLUMN {col} {definition}')
            existing_columns.add(col)
    if 'updated_at' in existing_columns:
        conn.execute(
            '''
            UPDATE subscribers
            SET updated_at = COALESCE(NULLIF(updated_at, ''), created_at, datetime('now'))
            WHERE updated_at IS NULL OR updated_at = ''
            '''
        )
    # Existing confirmed subscribers predate double opt-in; backfill their
    # confirmation timestamp so they are not treated as pending.
    conn.execute(
        '''
        UPDATE subscribers
        SET confirmed_at = COALESCE(NULLIF(confirmed_at, ''), created_at, datetime('now'))
        WHERE active = 1 AND (confirmed_at IS NULL OR confirmed_at = '')
        '''
    )

    conn.execute(
        '''
        CREATE TABLE IF NOT EXISTS subscribe_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            source TEXT,
            page_path TEXT,
            ip_hash TEXT,
            referrer TEXT,
            email_hash TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        )
        '''
    )
    conn.execute(
        '''
        CREATE INDEX IF NOT EXISTS idx_subscribers_bail_bonds_active
        ON subscribers(subscription_status, active)
        '''
    )
    conn.execute('CREATE INDEX IF NOT EXISTS idx_subscribe_events_created ON subscribe_events(created_at)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_subscribe_events_type ON subscribe_events(event_type)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_subscribe_events_source ON subscribe_events(source)')


def _digest_target_date(raw_value=''):
    raw_value = (raw_value or '').strip()
    if not raw_value:
        return (datetime.now() - timedelta(days=1)).strftime('%Y-%m-%d')
    try:
        return datetime.strptime(raw_value, '%Y-%m-%d').strftime('%Y-%m-%d')
    except ValueError as exc:
        raise ValueError('Choose a valid digest date in YYYY-MM-DD format.') from exc


def _digest_support_email():
    for candidate in (
        getattr(current_user, 'email', ''),
        getattr(config, 'SMTP_USER', ''),
        getattr(config, 'EMAIL_USER', ''),
    ):
        email = _normalize_email_ops_recipient(candidate)
        if email:
            return email
    return ''


def _normalize_email_ops_recipient(raw_value):
    email = (raw_value or '').strip().lower()
    if email and '@' in email:
        return email[:160]
    return ''


def _record_digest_run(
    conn,
    *,
    kind,
    target_date,
    audience,
    status,
    subject,
    preview_posts=0,
    preview_subscribers=0,
    initiated_by='',
    notes='',
    created_by_user_id=None,
):
    cursor = conn.execute(
        '''
        INSERT INTO digest_runs (
            kind, target_date, audience, status, subject,
            preview_posts, preview_subscribers, initiated_by, notes,
            created_by_user_id, started_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        ''',
        (
            (kind or '').strip()[:40] or 'morning_briefing',
            target_date,
            (audience or '').strip()[:40] or 'subscribers',
            (status or '').strip()[:40] or 'pending',
            (subject or '').strip()[:255],
            int(preview_posts or 0),
            int(preview_subscribers or 0),
            (initiated_by or '').strip()[:120] or None,
            (notes or '').strip()[:500] or None,
            created_by_user_id,
        ),
    )
    return cursor.lastrowid


def _record_digest_run_recipient(conn, run_id, recipient_email, counties, status, post_count=0, error_message=''):
    conn.execute(
        '''
        INSERT INTO digest_run_recipients (
            run_id, recipient_email, counties, status, post_count, error_message
        ) VALUES (?, ?, ?, ?, ?, ?)
        ''',
        (
            run_id,
            (recipient_email or '').strip().lower(),
            (counties or '').strip()[:255],
            (status or '').strip()[:40] or 'pending',
            int(post_count or 0),
            (error_message or '').strip()[:500] or None,
        ),
    )


def _finish_digest_run(conn, run_id, *, status, sent_count=0, skipped_count=0, failed_count=0, notes=''):
    conn.execute(
        '''
        UPDATE digest_runs
        SET status = ?,
            sent_count = ?,
            skipped_count = ?,
            failed_count = ?,
            notes = ?,
            finished_at = datetime('now')
        WHERE id = ?
        ''',
        (
            (status or '').strip()[:40] or 'completed',
            int(sent_count or 0),
            int(skipped_count or 0),
            int(failed_count or 0),
            (notes or '').strip()[:500] or None,
            run_id,
        ),
    )


def _subscriber_counties_list(raw_value):
    return [part.strip() for part in (raw_value or '').split(',') if part.strip()]


def _subscriber_counties_label(raw_value):
    counties = _subscriber_counties_list(raw_value)
    return ', '.join(counties) if counties else 'All counties'


def _digest_subject_for_date(target_date):
    try:
        display = datetime.strptime(target_date, '%Y-%m-%d').strftime('%b %d, %Y')
    except ValueError:
        display = target_date
    return f'Montana Blotter Briefing - {display}'


def _build_email_ops_preview(target_date, selected_run_id=None):
    all_posts = get_morning_briefing_posts(target_date)
    preview_html = build_morning_briefing_html(all_posts, target_date) if all_posts else ''

    conn = get_db()
    _ensure_subscriber_schema(conn)
    subscribers = conn.execute(
        '''
        SELECT id, email, counties, created_at
        FROM subscribers
        WHERE active = 1
        ORDER BY datetime(created_at) DESC, email ASC
        '''
    ).fetchall()

    preview_rows = []
    matching_subscribers = 0
    skipped_subscribers = 0
    posts_cache = {'': all_posts}
    for subscriber in subscribers:
        counties_raw = subscriber['counties'] or ''
        if counties_raw not in posts_cache:
            posts_cache[counties_raw] = get_morning_briefing_posts(
                target_date,
                _subscriber_counties_list(counties_raw) or None,
            )
        post_count = len(posts_cache[counties_raw])
        if post_count:
            matching_subscribers += 1
        else:
            skipped_subscribers += 1
        preview_rows.append({
            'id': subscriber['id'],
            'email': subscriber['email'],
            'counties': counties_raw,
            'counties_label': _subscriber_counties_label(counties_raw),
            'post_count': post_count,
            'created_at': subscriber['created_at'],
        })

    stats = {
        'active_subscribers': conn.execute(
            'SELECT COUNT(*) AS total FROM subscribers WHERE active = 1'
        ).fetchone()['total'],
        'new_subscribers_7d': conn.execute(
            "SELECT COUNT(*) AS total FROM subscribers WHERE datetime(created_at) >= datetime('now', '-7 days')"
        ).fetchone()['total'],
        'unsubscribe_events_30d': conn.execute(
            "SELECT COUNT(*) AS total FROM subscribe_events WHERE event_type = 'unsubscribe' AND datetime(created_at) >= datetime('now', '-30 days')"
        ).fetchone()['total'],
        'subscription_events_30d': conn.execute(
            "SELECT COUNT(*) AS total FROM subscribe_events WHERE event_type IN ('subscribe_success', 'subscribe_update') AND datetime(created_at) >= datetime('now', '-30 days')"
        ).fetchone()['total'],
        'failed_deliveries_30d': conn.execute(
            "SELECT COUNT(*) AS total FROM digest_run_recipients WHERE status = 'failed' AND datetime(created_at) >= datetime('now', '-30 days')"
        ).fetchone()['total'],
    }
    recent_runs = conn.execute(
        '''
        SELECT
            dr.id,
            dr.kind,
            dr.target_date,
            dr.audience,
            dr.status,
            dr.subject,
            dr.preview_posts,
            dr.preview_subscribers,
            dr.sent_count,
            dr.skipped_count,
            dr.failed_count,
            dr.initiated_by,
            dr.created_at,
            u.username AS created_by_username
        FROM digest_runs dr
        LEFT JOIN users u ON u.id = dr.created_by_user_id
        ORDER BY datetime(dr.created_at) DESC, dr.id DESC
        LIMIT 20
        '''
    ).fetchall()
    recent_events = conn.execute(
        '''
        SELECT event_type, source, page_path, created_at
        FROM subscribe_events
        ORDER BY datetime(created_at) DESC, id DESC
        LIMIT 30
        '''
    ).fetchall()
    selected_run = None
    selected_run_recipients = []
    if selected_run_id:
        selected_run = conn.execute(
            '''
            SELECT
                dr.id,
                dr.kind,
                dr.target_date,
                dr.audience,
                dr.status,
                dr.subject,
                dr.preview_posts,
                dr.preview_subscribers,
                dr.sent_count,
                dr.skipped_count,
                dr.failed_count,
                dr.initiated_by,
                dr.notes,
                dr.started_at,
                dr.finished_at,
                dr.created_at,
                u.username AS created_by_username
            FROM digest_runs dr
            LEFT JOIN users u ON u.id = dr.created_by_user_id
            WHERE dr.id = ?
            ''',
            (int(selected_run_id),),
        ).fetchone()
        if selected_run:
            selected_run_recipients = conn.execute(
                '''
                SELECT recipient_email, counties, status, post_count, error_message, created_at
                FROM digest_run_recipients
                WHERE run_id = ?
                ORDER BY
                    CASE status
                        WHEN 'failed' THEN 0
                        WHEN 'skipped' THEN 1
                        ELSE 2
                    END,
                    datetime(created_at) DESC,
                    id DESC
                LIMIT 150
                ''',
                (int(selected_run_id),),
            ).fetchall()
    recent_failures = conn.execute(
        '''
        SELECT
            drr.run_id,
            drr.recipient_email,
            drr.counties,
            drr.post_count,
            drr.error_message,
            drr.created_at,
            dr.target_date,
            dr.audience,
            dr.status AS run_status
        FROM digest_run_recipients drr
        JOIN digest_runs dr ON dr.id = drr.run_id
        WHERE drr.status = 'failed'
        ORDER BY datetime(drr.created_at) DESC, drr.id DESC
        LIMIT 40
        '''
    ).fetchall()
    conn.close()

    unsubscribe_rate = 0.0
    if stats['subscription_events_30d']:
        unsubscribe_rate = (
            stats['unsubscribe_events_30d'] / stats['subscription_events_30d'] * 100.0
        )

    return {
        'target_date': target_date,
        'subject': _digest_subject_for_date(target_date),
        'all_posts': all_posts,
        'preview_html': preview_html,
        'preview_rows': preview_rows[:30],
        'matching_subscribers': matching_subscribers,
        'skipped_subscribers': skipped_subscribers,
        'stats': stats,
        'unsubscribe_rate_30d': unsubscribe_rate,
        'recent_runs': recent_runs,
        'recent_events': recent_events,
        'selected_run': selected_run,
        'selected_run_recipients': selected_run_recipients,
        'recent_failures': recent_failures,
    }


def _subscriber_admin_context(conn, q='', status_filter='active', county_filter='', source_filter=''):
    _ensure_subscriber_schema(conn)
    q = (q or '').strip()[:120]
    status_filter = (status_filter or 'active').strip().lower()
    if status_filter not in {'active', 'inactive', 'all'}:
        status_filter = 'active'
    county_filter = (county_filter or '').strip()[:80]
    source_filter = (source_filter or '').strip()[:80]

    subscriber_rows = conn.execute(
        '''
        SELECT
            s.id,
            s.email,
            s.counties,
            COALESCE(s.active, 1) AS active,
            s.created_at,
            COALESCE(s.updated_at, s.created_at) AS updated_at,
            COALESCE(NULLIF(s.source, ''), '(unknown)') AS source,
            COALESCE(s.notes, '') AS notes
        FROM subscribers s
        ORDER BY datetime(COALESCE(s.updated_at, s.created_at)) DESC, s.email ASC
        '''
    ).fetchall()

    rows = []
    counties_seen = set()
    sources_seen = set()
    for subscriber in subscriber_rows:
        email_hash = _subscriber_email_hash(subscriber['email'])
        last_event = conn.execute(
            '''
            SELECT event_type, source, created_at
            FROM subscribe_events
            WHERE email_hash = ?
            ORDER BY datetime(created_at) DESC, id DESC
            LIMIT 1
            ''',
            (email_hash,),
        ).fetchone()
        item = dict(subscriber)
        item['last_event_type'] = last_event['event_type'] if last_event else None
        item['last_event_source'] = last_event['source'] if last_event else None
        item['last_event_at'] = last_event['created_at'] if last_event else None
        item['counties_label'] = _subscriber_counties_label(item['counties'])
        item['county_list'] = _subscriber_counties_list(item['counties'])
        rows.append(item)
        for county in item['county_list']:
            counties_seen.add(county)
        sources_seen.add(item['source'])

    filtered = []
    for row in rows:
        if q:
            haystack = ' '.join([
                row['email'] or '',
                row['source'] or '',
                row['last_event_type'] or '',
                row['last_event_source'] or '',
                row['counties_label'] or '',
                row['notes'] or '',
            ]).lower()
            if q.lower() not in haystack:
                continue
        if status_filter == 'active' and not row['active']:
            continue
        if status_filter == 'inactive' and row['active']:
            continue
        if county_filter:
            if row['county_list'] and county_filter not in row['county_list']:
                continue
        if source_filter and row['source'] != source_filter:
            continue
        filtered.append(row)

    summary = {
        'total': len(rows),
        'active': sum(1 for row in rows if row['active']),
        'inactive': sum(1 for row in rows if not row['active']),
        'all_counties': sum(1 for row in rows if not row['counties']),
    }
    return {
        'rows': filtered,
        'summary': summary,
        'counties': sorted(counties_seen),
        'sources': sorted(source for source in sources_seen if source),
        'q': q,
        'status_filter': status_filter,
        'county_filter': county_filter,
        'source_filter': source_filter,
    }


def _analytics_hub_context(conn, date_from='', date_to='', path_prefix=''):
    import logging
    log = logging.getLogger(__name__)

    date_from = (date_from or '').strip()
    date_to = (date_to or '').strip()
    path_prefix = (path_prefix or '').strip()[:120]

    # --- Build WHERE clauses ---
    # Use raw created_at comparisons (no date() wrapper) so indexes work.
    # Default to 7 days for page_views (table is very large) and 30 days for records.
    date_where = []
    date_params = []
    if date_from:
        date_where.append("created_at >= ?")
        date_params.append(date_from)
    if date_to:
        date_where.append("created_at < date(?, '+1 day')")
        date_params.append(date_to)

    record_where_sql = f"WHERE {' AND '.join(date_where)}" if date_where else "WHERE created_at >= date('now', '-30 days')"
    page_view_where = list(date_where)
    page_view_params = list(date_params)
    if not date_where:
        page_view_where.append("created_at >= date('now', '-7 days')")
    if path_prefix:
        page_view_where.append("path LIKE ?")
        page_view_params.append(f'{path_prefix}%')
    page_view_where_sql = f"WHERE {' AND '.join(page_view_where)}"

    # --- Content queries (records/posts/blotters — small tables, always safe) ---
    daily_rows = conn.execute(
        f'''
        SELECT date(created_at) AS day, COUNT(*) AS cnt
        FROM records
        {record_where_sql}
        GROUP BY day ORDER BY day
        ''',
        date_params,
    ).fetchall()
    type_rows = conn.execute(
        f'''
        SELECT COALESCE(NULLIF(incident_type, ''), 'Unknown') AS itype, COUNT(*) AS cnt
        FROM records
        {record_where_sql}
        GROUP BY itype ORDER BY cnt DESC LIMIT 10
        ''',
        date_params,
    ).fetchall()
    agency_rows = conn.execute(
        '''
        SELECT COALESCE(NULLIF(agency_type, ''), 'Other') AS atype, COUNT(*) AS cnt
        FROM posts
        GROUP BY atype
        ORDER BY cnt DESC, atype ASC
        ''',
    ).fetchall()
    blotter_rows = conn.execute(
        '''
        SELECT strftime('%Y-%m', upload_date) AS mo, COUNT(*) AS cnt
        FROM blotters
        GROUP BY mo
        ORDER BY mo DESC
        LIMIT 12
        '''
    ).fetchall()

    # --- Traffic queries (page_views — large table, wrapped in try/except) ---
    page_daily_rows = []
    top_pages = []
    top_referrers = []
    total_page_views = 0
    unique_visitors = 0
    try:
        pv_conn = connect_page_views()
        total_page_views = pv_conn.execute(
            f'SELECT COUNT(*) FROM page_views {page_view_where_sql}',
            page_view_params,
        ).fetchone()[0]
        page_daily_rows = pv_conn.execute(
            f'''
            SELECT date(created_at) AS day, COUNT(*) AS cnt
            FROM page_views
            {page_view_where_sql}
            GROUP BY day ORDER BY day
            ''',
            page_view_params,
        ).fetchall()
        top_pages = pv_conn.execute(
            f'''
            SELECT path, COUNT(*) AS cnt
            FROM page_views INDEXED BY idx_page_views_created_path
            {page_view_where_sql}
            GROUP BY path ORDER BY cnt DESC, path ASC LIMIT 12
            ''',
            page_view_params,
        ).fetchall()
        top_referrers = pv_conn.execute(
            f'''
            SELECT referrer, COUNT(*) AS cnt
            FROM page_views INDEXED BY idx_page_views_created_referrer
            {page_view_where_sql} AND referrer != ''
            GROUP BY referrer ORDER BY cnt DESC, referrer ASC LIMIT 12
            ''',
            page_view_params,
        ).fetchall()
        unique_visitors = pv_conn.execute(
            f"SELECT COUNT(DISTINCT ip_hash) FROM page_views INDEXED BY idx_page_views_created_ip {page_view_where_sql}",
            page_view_params,
        ).fetchone()[0]
        pv_conn.close()
    except Exception as e:
        log.error("Analytics traffic query failed: %s", e)

    # --- Pattern queries ---
    pattern_rows = conn.execute(
        '''
        SELECT placement, COUNT(*) AS cnt
        FROM pattern_clicks
        WHERE created_at >= date('now', '-30 days')
        GROUP BY placement
        ORDER BY cnt DESC, placement ASC
        ''',
    ).fetchall()
    try:
        pv_conn2 = connect_page_views()
        homepage_page_views_30d = pv_conn2.execute(
            "SELECT COUNT(*) FROM page_views WHERE path = '/' AND created_at >= date('now', '-7 days')"
        ).fetchone()[0]
        pv_conn2.close()
    except Exception:
        homepage_page_views_30d = 0
    homepage_pattern_clicks_30d = conn.execute(
        "SELECT COUNT(*) FROM pattern_clicks WHERE placement = 'homepage_pattern_promos' AND created_at >= date('now', '-7 days')"
    ).fetchone()[0]

    # --- Signup source breakdown (30 days, unaffected by date filter) ---
    signup_source_rows = conn.execute(
        """
        SELECT COALESCE(NULLIF(source,''),'(direct)') AS src, COUNT(*) AS cnt
        FROM subscribe_events
        WHERE event_type = 'subscribe_success'
          AND created_at >= date('now', '-30 days')
        GROUP BY src
        ORDER BY cnt DESC
        LIMIT 10
        """
    ).fetchall()
    signup_total_30d = sum(r['cnt'] for r in signup_source_rows)

    return {
        'filters': {
            'date_from': date_from,
            'date_to': date_to,
            'path_prefix': path_prefix,
        },
        'signups': {
            'total_30d': signup_total_30d,
            'source_rows': [{'label': r['src'], 'count': r['cnt']} for r in signup_source_rows],
        },
        'traffic': {
            'total_page_views': total_page_views,
            'unique_visitors': unique_visitors,
            'daily_labels': [row['day'] for row in page_daily_rows],
            'daily_counts': [row['cnt'] for row in page_daily_rows],
            'top_pages': top_pages,
            'top_referrers': top_referrers,
        },
        'content': {
            'daily_labels': [row['day'] for row in daily_rows],
            'daily_counts': [row['cnt'] for row in daily_rows],
            'type_labels': [row['itype'] for row in type_rows],
            'type_counts': [row['cnt'] for row in type_rows],
            'type_rows': [{'label': row['itype'], 'count': row['cnt']} for row in type_rows],
            'agency_labels': [row['atype'].title() for row in agency_rows],
            'agency_counts': [row['cnt'] for row in agency_rows],
            'agency_rows': [{'label': row['atype'].title(), 'count': row['cnt']} for row in agency_rows],
            'blotter_labels': [row['mo'] for row in reversed(blotter_rows)],
            'blotter_counts': [row['cnt'] for row in reversed(blotter_rows)],
            'blotter_rows': [{'label': row['mo'], 'count': row['cnt']} for row in reversed(blotter_rows)],
        },
        'patterns': {
            'labels': [row['placement'].replace('_', ' ').title() for row in pattern_rows],
            'counts': [row['cnt'] for row in pattern_rows],
            'rows': [{'label': row['placement'].replace('_', ' ').title(), 'count': row['cnt']} for row in pattern_rows],
            'homepage_ctr': (homepage_pattern_clicks_30d / homepage_page_views_30d * 100.0) if homepage_page_views_30d else 0.0,
            'homepage_clicks_30d': homepage_pattern_clicks_30d,
            'homepage_views_30d': homepage_page_views_30d,
        },
    }


def _send_test_digest(target_date, recipient_email, initiated_by):
    if not recipient_email:
        raise ValueError('No valid test recipient email is configured for this admin account.')

    preview = _build_email_ops_preview(target_date)
    if not preview['all_posts']:
        raise ValueError(f'No posts are available for {target_date}.')

    conn = get_db()
    run_id = _record_digest_run(
        conn,
        kind='morning_briefing',
        target_date=target_date,
        audience='test',
        status='running',
        subject=f"[TEST] {preview['subject']}",
        preview_posts=len(preview['all_posts']),
        preview_subscribers=1,
        initiated_by=initiated_by,
        notes='Manual test send from admin email ops.',
        created_by_user_id=current_user.id if current_user.is_authenticated else None,
    )
    conn.commit()
    try:
        send_morning_briefing_email(
            recipient_email,
            f"[TEST] {preview['subject']}",
            preview['preview_html'],
        )
        _record_digest_run_recipient(
            conn,
            run_id,
            recipient_email,
            '',
            'sent',
            post_count=len(preview['all_posts']),
        )
        _finish_digest_run(conn, run_id, status='completed', sent_count=1)
        _log_admin_action(
            'email_ops.test_sent',
            target_type='digest_run',
            target_id=run_id,
            metadata={'target_date': target_date, 'recipient': recipient_email},
            conn=conn,
        )
        conn.commit()
    except Exception as exc:
        _record_digest_run_recipient(
            conn,
            run_id,
            recipient_email,
            '',
            'failed',
            post_count=len(preview['all_posts']),
            error_message=str(exc),
        )
        _finish_digest_run(conn, run_id, status='failed', failed_count=1, notes=str(exc))
        conn.commit()
        conn.close()
        raise
    conn.close()


def _send_digest_to_active_subscribers(target_date, initiated_by):
    preview = _build_email_ops_preview(target_date)
    if not preview['all_posts']:
        raise ValueError(f'No posts are available for {target_date}.')

    conn = get_db()
    subscribers = conn.execute(
        '''
        SELECT email, counties, token
        FROM subscribers
        WHERE active = 1
        ORDER BY datetime(created_at) DESC, email ASC
        '''
    ).fetchall()
    run_id = _record_digest_run(
        conn,
        kind='morning_briefing',
        target_date=target_date,
        audience='subscribers',
        status='running',
        subject=preview['subject'],
        preview_posts=len(preview['all_posts']),
        preview_subscribers=len(subscribers),
        initiated_by=initiated_by,
        notes='Manual subscriber send from admin email ops.',
        created_by_user_id=current_user.id if current_user.is_authenticated else None,
    )
    conn.commit()

    sent_count = 0
    skipped_count = 0
    failed_count = 0
    posts_cache = {'': preview['all_posts']}
    try:
        for subscriber in subscribers:
            counties_raw = subscriber['counties'] or ''
            if counties_raw not in posts_cache:
                posts_cache[counties_raw] = get_morning_briefing_posts(
                    target_date,
                    _subscriber_counties_list(counties_raw) or None,
                )
            subscriber_posts = posts_cache[counties_raw]
            if not subscriber_posts:
                skipped_count += 1
                _record_digest_run_recipient(
                    conn,
                    run_id,
                    subscriber['email'],
                    counties_raw,
                    'skipped',
                    post_count=0,
                    error_message='No matching posts for subscriber counties.',
                )
                continue

            unsubscribe_url = f"{BASE_URL}/unsubscribe?token={subscriber['token']}"
            open_tracking_url = f"{BASE_URL}/email/open?t={subscriber['token']}&d={target_date}"
            html = build_morning_briefing_html(
                subscriber_posts,
                target_date,
                unsubscribe_url=unsubscribe_url,
                open_tracking_url=open_tracking_url,
            )
            try:
                send_morning_briefing_email(subscriber['email'], preview['subject'], html)
                sent_count += 1
                _record_digest_run_recipient(
                    conn,
                    run_id,
                    subscriber['email'],
                    counties_raw,
                    'sent',
                    post_count=len(subscriber_posts),
                )
            except Exception as exc:
                failed_count += 1
                _record_digest_run_recipient(
                    conn,
                    run_id,
                    subscriber['email'],
                    counties_raw,
                    'failed',
                    post_count=len(subscriber_posts),
                    error_message=str(exc),
                )

        final_status = 'completed'
        if failed_count and sent_count:
            final_status = 'completed_with_errors'
        elif failed_count and not sent_count:
            final_status = 'failed'
        _finish_digest_run(
            conn,
            run_id,
            status=final_status,
            sent_count=sent_count,
            skipped_count=skipped_count,
            failed_count=failed_count,
        )
        _log_admin_action(
            'email_ops.send_now',
            target_type='digest_run',
            target_id=run_id,
            metadata={
                'target_date': target_date,
                'sent_count': sent_count,
                'skipped_count': skipped_count,
                'failed_count': failed_count,
            },
            conn=conn,
        )
        conn.commit()
    except Exception:
        _finish_digest_run(conn, run_id, status='failed', failed_count=failed_count, notes='Unexpected send error.')
        conn.commit()
        conn.close()
        raise
    conn.close()
    return {'sent_count': sent_count, 'skipped_count': skipped_count, 'failed_count': failed_count}


def _retry_failed_digest_recipients(original_run_id, initiated_by):
    conn = get_db()
    original_run = conn.execute(
        '''
        SELECT id, target_date, subject, failed_count
        FROM digest_runs
        WHERE id = ?
        ''',
        (int(original_run_id),),
    ).fetchone()
    if not original_run:
        conn.close()
        raise ValueError('Digest run not found.')
    if int(original_run['failed_count'] or 0) <= 0:
        conn.close()
        raise ValueError('This digest run has no failed recipients to retry.')

    failed_rows = conn.execute(
        '''
        SELECT DISTINCT lower(recipient_email) AS recipient_email
        FROM digest_run_recipients
        WHERE run_id = ? AND status = 'failed'
        ORDER BY lower(recipient_email) ASC
        ''',
        (int(original_run_id),),
    ).fetchall()
    if not failed_rows:
        conn.close()
        raise ValueError('No failed recipients were recorded for this digest run.')

    preview = _build_email_ops_preview(original_run['target_date'])
    if not preview['all_posts']:
        conn.close()
        raise ValueError(f"No posts are available for {original_run['target_date']}.")

    target_emails = [row['recipient_email'] for row in failed_rows if row['recipient_email']]
    subscribers = []
    if target_emails:
        placeholders = ','.join('?' * len(target_emails))
        subscribers = conn.execute(
            f'''
            SELECT email, counties, token, active
            FROM subscribers
            WHERE lower(email) IN ({placeholders})
            ORDER BY datetime(created_at) DESC, email ASC
            ''',
            target_emails,
        ).fetchall()
    subscriber_map = {str(row['email']).strip().lower(): row for row in subscribers}

    actor_user_id = getattr(current_user, 'id', None) if getattr(current_user, 'is_authenticated', False) else None
    run_id = _record_digest_run(
        conn,
        kind='morning_briefing',
        target_date=original_run['target_date'],
        audience='retry_failed',
        status='running',
        subject=original_run['subject'],
        preview_posts=len(preview['all_posts']),
        preview_subscribers=len(target_emails),
        initiated_by=initiated_by,
        notes=f"Retry failed recipients from digest run #{int(original_run_id)}.",
        created_by_user_id=actor_user_id,
    )
    run_notes = f"Retry failed recipients from digest run #{int(original_run_id)}."
    conn.commit()

    sent_count = 0
    skipped_count = 0
    failed_count = 0
    posts_cache = {'': preview['all_posts']}
    try:
        for row in failed_rows:
            recipient_email = row['recipient_email']
            subscriber = subscriber_map.get(recipient_email)
            if not subscriber or not int(subscriber['active'] or 0):
                skipped_count += 1
                _record_digest_run_recipient(
                    conn,
                    run_id,
                    recipient_email,
                    '',
                    'skipped',
                    post_count=0,
                    error_message='Subscriber inactive or missing.',
                )
                continue

            counties_raw = subscriber['counties'] or ''
            if counties_raw not in posts_cache:
                posts_cache[counties_raw] = get_morning_briefing_posts(
                    original_run['target_date'],
                    _subscriber_counties_list(counties_raw) or None,
                )
            subscriber_posts = posts_cache[counties_raw]
            if not subscriber_posts:
                skipped_count += 1
                _record_digest_run_recipient(
                    conn,
                    run_id,
                    recipient_email,
                    counties_raw,
                    'skipped',
                    post_count=0,
                    error_message='No matching posts for subscriber counties.',
                )
                continue

            unsubscribe_url = f"{BASE_URL}/unsubscribe?token={subscriber['token']}"
            open_tracking_url = f"{BASE_URL}/email/open?t={subscriber['token']}&d={original_run['target_date']}"
            html = build_morning_briefing_html(
                subscriber_posts,
                original_run['target_date'],
                unsubscribe_url=unsubscribe_url,
                open_tracking_url=open_tracking_url,
            )
            try:
                send_morning_briefing_email(recipient_email, original_run['subject'], html)
                sent_count += 1
                _record_digest_run_recipient(
                    conn,
                    run_id,
                    recipient_email,
                    counties_raw,
                    'sent',
                    post_count=len(subscriber_posts),
                )
            except Exception as exc:
                failed_count += 1
                _record_digest_run_recipient(
                    conn,
                    run_id,
                    recipient_email,
                    counties_raw,
                    'failed',
                    post_count=len(subscriber_posts),
                    error_message=str(exc),
                )

        final_status = 'completed'
        if failed_count and sent_count:
            final_status = 'completed_with_errors'
        elif failed_count and not sent_count:
            final_status = 'failed'
        _finish_digest_run(
            conn,
            run_id,
            status=final_status,
            sent_count=sent_count,
            skipped_count=skipped_count,
            failed_count=failed_count,
            notes=run_notes,
        )
        _log_admin_action(
            'email_ops.retry_failed',
            target_type='digest_run',
            target_id=run_id,
            metadata={
                'original_run_id': int(original_run_id),
                'target_date': original_run['target_date'],
                'sent_count': sent_count,
                'skipped_count': skipped_count,
                'failed_count': failed_count,
            },
            conn=conn,
        )
        conn.commit()
    except Exception:
        _finish_digest_run(conn, run_id, status='failed', failed_count=failed_count, notes=run_notes)
        conn.commit()
        conn.close()
        raise
    conn.close()
    return {
        'run_id': run_id,
        'target_date': original_run['target_date'],
        'sent_count': sent_count,
        'skipped_count': skipped_count,
        'failed_count': failed_count,
    }


def _record_donation_event(event_type, source='', page_path='', amount_cents=None):
    event_type = (event_type or '').strip()[:40]
    if not event_type:
        return

    safe_source = (source or '').strip()[:80]
    safe_path = (page_path or request.path or '')[:255]
    referrer = (request.referrer or '')[:500]
    ip_hash = hashlib.sha256((_client_ip() or '').encode()).hexdigest()[:16]
    amount_value = None
    if amount_cents is not None:
        try:
            parsed = int(amount_cents)
            if 0 < parsed <= _donation_max_cents():
                amount_value = parsed
        except (TypeError, ValueError):
            amount_value = None

    try:
        conn = get_db()
        conn.execute(
            '''
            INSERT INTO donation_events (
                event_type, source, page_path, ip_hash, referrer, amount_cents
            ) VALUES (?, ?, ?, ?, ?, ?)
            ''',
            (event_type, safe_source, safe_path, ip_hash, referrer, amount_value),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


# ==========================================
# PUBLIC ROUTES (No Login Required)
# ==========================================


@app.route('/healthz')
def healthz():
    """Cheap liveness probe for nginx/systemd health checks."""
    return jsonify(status='ok')


@app.route('/health')
def health_alias():
    """Alias for /healthz for monitors that use the shorter path."""
    return jsonify(status='ok')


@app.route('/status')
def public_status_page():
    """Public status page — same data as the footer badge.

    Renders services/ops/status + a simple component list. No login,
    no admin nav. Mirrors the shape of garageroute's /status page.
    """
    from services.ops import status as _status
    payload = _status.summarize(local_ok=True)
    # Merge the full public-nav context so the parent template renders
    # without missing-variable errors. The status payload overrides
    # any conflicting key (none today).
    ctx = inject_public_nav()
    ctx.update({
        'status': payload,
        'page_title': 'System Status',
        'meta_description': 'Live operational status for Montana Blotter: site, ingestion, and email.',
        'canonical_url': 'https://mtblotter.com/status',
        'og_title': 'System Status — Montana Blotter',
        'og_description': 'Live operational status for Montana Blotter.',
        'og_type': 'website',
        'og_image': 'https://mtblotter.com/static/icons/og-default.png',
        'twitter_card': 'summary_large_image',
    })
    return render_template('public_status.html', **ctx), 200


@app.route('/api/status')
def api_status():
    """Combined status: local health + UptimeRobot uptime ratio.

    Public, unauthenticated, cached 30s at the edge. Powers the
    footer status badge on mtblotter.com and any 3rd-party
    status widget. Same shape as garageroute's /api/status so a
    single dashboard can poll both.
    """
    from services.ops import status as _status
    payload = _status.summarize(local_ok=True)
    resp = jsonify(payload)
    # CDN-friendly cache; UptimeRobot leg is already cached 60s in-process.
    resp.headers['Cache-Control'] = 'public, s-maxage=30, stale-while-revalidate=60'
    return resp, 200


@app.route('/health/freshness')
def health_freshness():
    """Data freshness for arrests, jail rosters, and the SVOR registry.

    Returns JSON. HTTP 200 even when status is "stale" — clients can
    read the `status` field. Use this to monitor whether the
    ingestion pipelines are keeping up.
    """
    from services.ops import freshness as _freshness
    payload = _freshness.summarize()
    return jsonify(payload), 200


@app.route('/office')
@app.route('/office/')
def office_redirect():
    """Public shorthand — the 3D office iframe was removed; bounce to the admin hub."""
    return redirect('/admin', code=302)


def _homepage_sponsors_context(conn):
    # Homepage sponsor unit — top paid bail-bond + lawyer placements
    homepage_sponsors = []
    try:
        ensure_lawyer_ad_schema(conn)
        sponsor_rows = conn.execute(
            '''
            SELECT 'bail' AS sponsor_kind,
                   o.id AS order_id,
                   o.business_name AS name,
                   o.phone AS phone,
                   o.website_url AS website_url,
                   o.county_targets AS coverage,
                   o.package_id AS package_id,
                   c.headline AS headline,
                   c.body_copy AS body,
                   c.cta_text AS cta_text,
                   c.target_url AS target_url,
                   c.logo_path AS logo_path
            FROM bail_ad_orders o
            LEFT JOIN bail_ad_creatives c ON c.order_id = o.id
            WHERE o.status = 'active'
              AND (c.status = 'approved' OR c.status IS NULL)
            ORDER BY
                CASE o.package_id
                    WHEN 'gold_bond_bundle' THEN 0
                    WHEN 'state_power' THEN 1
                    WHEN 'gold_bond' THEN 2
                    WHEN 'featured_bondsman_banner' THEN 3
                    WHEN 'silver_link' THEN 4
                    WHEN 'exclusive_county_sponsorship' THEN 5
                    ELSE 6
                END,
                datetime(o.paid_at) DESC
            LIMIT 3
            '''
        ).fetchall()
        for row in sponsor_rows:
            county_list = _bail_ad_county_list(row['coverage']) if '_bail_ad_county_list' in dir() else []
            phone_value = (row['phone'] or '').strip()
            phone_token = _format_phone_for_tel(phone_value) if '_format_phone_for_tel' in dir() else phone_value
            homepage_sponsors.append({
                'kind': 'bail',
                'order_id': row['order_id'],
                'name': row['name'],
                'phone': phone_value,
                'phone_href': f'tel:{phone_token}' if phone_token else '',
                'website_url': row['website_url'] or '',
                'counties': county_list,
                'package_id': row['package_id'],
                'headline': row['headline'] or f"{row['name']} Bail Bonds",
                'body': row['body'] or 'Licensed local bail bond support available.',
                'cta_text': row['cta_text'] or 'Contact Now',
                'target_url': row['target_url'] or row['website_url'] or '',
                'logo_path': row['logo_path'] or '',
            })
    except Exception:
        pass

    try:
        lawyer_sponsor_rows = conn.execute(
            '''
            SELECT
                o.id AS order_id,
                o.firm_name AS name,
                o.phone AS phone,
                o.website AS website_url,
                o.counties_served AS coverage,
                o.package_id AS package_id,
                l.tagline AS tagline,
                l.description AS body,
                l.headline AS headline,
                l.cta_text AS cta_text,
                l.target_url AS target_url,
                l.logo_path AS logo_path
            FROM lawyer_ad_orders o
            JOIN lawyer_ad_listings l ON l.order_id = o.id
            WHERE o.status = 'active' AND l.is_active = 1
            ORDER BY
                CASE o.package_id WHEN 'gold' THEN 0 WHEN 'silver' THEN 1 ELSE 2 END,
                datetime(o.paid_at) ASC
            LIMIT 3
            '''
        ).fetchall()
        for row in lawyer_sponsor_rows:
            coverage_list = [c.strip() for c in (row['coverage'] or '').split(',') if c.strip()]
            homepage_sponsors.append({
                'kind': 'lawyer',
                'order_id': row['order_id'],
                'name': row['name'],
                'phone': (row['phone'] or '').strip(),
                'phone_href': f"tel:{(row['phone'] or '').replace(' ', '').replace('(', '').replace(')', '').replace('-', '')}" if row['phone'] else '',
                'website_url': row['website_url'] or '',
                'counties': coverage_list,
                'package_id': row['package_id'],
                'headline': row['headline'] or row['tagline'] or row['name'],
                'body': row['body'] or '',
                'cta_text': row['cta_text'] or 'Visit Website',
                'target_url': row['target_url'] or row['website_url'] or '',
                'logo_path': row['logo_path'] or '',
            })
    except Exception:
        pass

    return homepage_sponsors

@app.route('/')
def index():
    """Public homepage — daily activity reports with calendar filter"""
    if _is_jail_host():
        return redirect(url_for('detention.jail_bookings'), code=302)

    if _is_agendas_host():
        return render_template('public_meetings.html', **_public_meetings_dashboard_context())

    county       = request.args.get('county', '')
    city         = request.args.get('city', '')
    agency_type  = request.args.get('agency_type', '')
    agency       = request.args.get('agency', '')   # specific agency_name
    search_query = request.args.get('q', '')
    date_filter  = request.args.get('date', '')     # expects YYYY-MM-DD
    status_filter = request.args.get('status', '')  # active | pending | resolved
    page         = max(1, request.args.get('page', 1, type=int))
    per_page     = 10

    conn = get_db()

    # Convert YYYY-MM-DD date_filter → MM/DD/YY for DB match
    date_sql_val = ''
    if date_filter:
        try:
            dt = datetime.strptime(date_filter, '%Y-%m-%d')
            date_sql_val = dt.strftime('%m/%d/%y')
        except ValueError:
            date_filter = ''

    sql = """
        SELECT posts.*, blotters.county AS blotter_county, blotters.file_path AS file_path
        FROM posts
        JOIN blotters ON posts.blotter_id = blotters.id
        WHERE COALESCE(posts.audit_status, 'pending') = 'clean'
    """
    params = []

    if county:
        sql += " AND posts.county = ?"
        params.append(county)
    if city:
        sql += " AND posts.city LIKE ?"
        params.append(f'%{city}%')
    if agency_type:
        sql += " AND posts.agency_type = ?"
        params.append(agency_type)
    if agency:
        sql += " AND posts.agency_name = ?"
        params.append(agency)
    if search_query:
        st = f'%{search_query}%'
        sql += " AND (posts.title LIKE ? OR posts.summary LIKE ?)"
        params.extend([st, st])
    if date_sql_val:
        sql += " AND posts.incident_date = ?"
        params.append(date_sql_val)
    if status_filter in ('active', 'pending', 'resolved'):
        sql += " AND COALESCE(posts.case_status, 'pending') = ?"
        params.append(status_filter)

    count_sql = f"SELECT COUNT(*) FROM ({sql}) AS post_listing"
    total = conn.execute(count_sql, params).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)

    sql += " ORDER BY posts.incident_date DESC, posts.created_at DESC LIMIT ? OFFSET ?"
    params.extend([per_page, (page - 1) * per_page])
    posts = conn.execute(sql, params).fetchall()
    posts = _annotate_posts_with_confidence(conn, posts)

    # Filter dropdowns
    county_names_for_filter = [r['county'] for r in conn.execute(
        "SELECT DISTINCT county FROM posts WHERE COALESCE(audit_status, 'pending') = 'clean' ORDER BY county").fetchall()]
    cities = [r['city'] for r in conn.execute(
        "SELECT DISTINCT city FROM posts WHERE city != '' AND COALESCE(audit_status, 'pending') = 'clean' ORDER BY city").fetchall()]

    # Build counties list for homepage grid (Kimi template expects: slug, name, records_today, last_updated)
    # One scan over the last 14 days feeds both the sidebar county grid (records
    # today / last update) and the leaderboard (this week vs last week). The
    # old code ran three separate scans over `records`; grouping is unchanged,
    # with null/empty counties excluded from the "today" counts but kept as
    # 'Unknown' for the leaderboard.
    today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).strftime('%Y-%m-%d %H:%M:%S')
    county_week_rows = conn.execute("""
        WITH agg AS (
            SELECT COALESCE(county, 'Unknown') AS county,
                   SUM(CASE WHEN county IS NOT NULL AND county != '' AND created_at >= ?
                            THEN 1 ELSE 0 END) AS records_today,
                   MAX(CASE WHEN county IS NOT NULL AND county != '' AND created_at >= ?
                            THEN created_at END) AS last_updated,
                   SUM(CASE WHEN created_at >= datetime('now', '-7 days')
                            THEN 1 ELSE 0 END) AS cnt,
                   SUM(CASE WHEN created_at >= datetime('now', '-14 days')
                             AND created_at < datetime('now', '-7 days')
                            THEN 1 ELSE 0 END) AS prev_cnt
            FROM records
            WHERE created_at >= datetime('now', '-14 days')
            GROUP BY county
        ),
        ranked AS (
            SELECT *, ROW_NUMBER() OVER (ORDER BY cnt DESC) AS week_rank
            FROM agg
        )
        SELECT county, records_today, last_updated, cnt, prev_cnt, week_rank
        FROM ranked
        ORDER BY week_rank
    """, [today_start, today_start]).fetchall()

    county_metrics_map = {
        row['county']: {
            'records_today': row['records_today'],
            'last_updated': row['last_updated'],
        }
        for row in county_week_rows
        # Match the old map's shape: only counties with at least one record
        # today were present; absent counties defaulted to 0/None downstream.
        if row['county'] != 'Unknown' and row['records_today'] > 0
    }

    counties = []
    for county_data in COUNTY_DATA.values():
        metrics = county_metrics_map.get(county_data['name'], {})
        counties.append({
            'slug': county_data['slug'],
            'name': county_data['name'],
            'records_today': metrics.get('records_today', 0),
            'last_updated': metrics.get('last_updated', None)
        })
    counties.sort(key=lambda c: c['name'])

    # Agency directory: each agency with last report date and count
    agency_rows = conn.execute("""
        SELECT agency_name, agency_type, MAX(county) AS county,
               MAX(incident_date) AS last_report,
               COUNT(*) AS report_count
        FROM posts
        WHERE agency_name IS NOT NULL AND agency_name != ''
          AND COALESCE(audit_status, 'pending') = 'clean'
        GROUP BY agency_name
        ORDER BY last_report DESC
    """).fetchall()
    agencies = []
    agency_map = {}
    for row in agency_rows:
        normalized_name, normalized_type = normalize_agency_identity(
            row['agency_name'],
            row['agency_type'],
            county=row['county'],
        )
        display_name = normalized_name or row['agency_name']
        display_type = normalized_type or row['agency_type'] or 'other'
        key = (display_name, display_type)
        if key not in agency_map:
            agency_map[key] = {
                'agency_name': display_name,
                'agency_type': display_type,
                'last_report': row['last_report'],
                'report_count': row['report_count'],
            }
            agencies.append(agency_map[key])
            continue
        agency_map[key]['report_count'] += row['report_count']

    total_records = conn.execute('SELECT COUNT(*) FROM records').fetchone()[0]
    blotter_count = conn.execute('SELECT COUNT(*) FROM blotters').fetchone()[0]

    post_stats = {
        row['county']: row
        for row in conn.execute(
            '''
            SELECT county, COUNT(*) AS post_count, MAX(incident_date) AS last_report
            FROM posts
            WHERE county IS NOT NULL AND county != ''
              AND COALESCE(audit_status, 'pending') = 'clean'
            GROUP BY county
            '''
        ).fetchall()
    }
    record_stats = {
        row['county']: row['record_count']
        for row in conn.execute(
            '''
            SELECT county, COUNT(*) AS record_count
            FROM records
            WHERE county IS NOT NULL AND county != ''
            GROUP BY county
            '''
        ).fetchall()
    }
    top_counties = []
    for county_data in COUNTY_DATA.values():
        stats = post_stats.get(county_data['name'])
        record_count = record_stats.get(county_data['name'], 0)
        post_count = stats['post_count'] if stats else 0
        if not record_count and not post_count:
            continue
        top_counties.append({
            **county_data,
            'record_count': record_count,
            'post_count': post_count,
            'last_report': stats['last_report'] if stats else None,
        })
    top_counties.sort(
        key=lambda item: (-item['record_count'], -item['post_count'], item['name'])
    )
    top_counties = top_counties[:5]
    featured_new_cities = []
    weekly_snapshot = _weekly_snapshot(conn)
    missing_persons_alert = missing_person_homepage_context(conn, limit=3)
    has_warrant_access = user_has_warrant_access()
    wanted_spotlight = warrant_homepage_context(conn, limit=6, has_access=has_warrant_access)
    newsroom_context = _homepage_newsroom_context(
        conn,
        county=county,
        city=city,
        agency_type=agency_type,
        agency=agency,
        search_query=search_query,
        date_sql_val=date_sql_val,
        status_filter=status_filter,
    )

    # Leaderboard: most active agencies this week vs last week (same scan
    # as the sidebar county grid; top 6 with any activity this week).
    this_week_rows = [row for row in county_week_rows if row['cnt'] > 0][:6]
    prev_week_map = {
        row['county']: row['prev_cnt']
        for row in county_week_rows
        if row['prev_cnt'] > 0
    }
    leaderboard = []
    for r in this_week_rows:
        prev = prev_week_map.get(r['county'], 0)
        trend = 'up' if r['cnt'] > prev else ('down' if r['cnt'] < prev else 'same')
        slug = _county_slug_for_name(r['county'])
        delta = r['cnt'] - prev
        county_stats = post_stats.get(r['county'])
        leaderboard.append({
            'county': r['county'],
            'slug': slug,
            'count': r['cnt'],
            'prev': prev,
            'delta': delta,
            'trend': trend,
            'trend_label': 'New this week' if prev == 0 else (
                'Up from last week' if delta > 0 else (
                    'Down from last week' if delta < 0 else 'Steady week over week'
                )
            ),
            'last_report': county_stats['last_report'] if county_stats else None,
        })

    # Recent data previews for homepage sidebar
    featured_case_journeys = _featured_case_journeys(conn, limit=3)
    upcoming_court_hearings = conn.execute("""
        SELECT ce.event_date, ce.event_time, ce.event_title, ce.event_type,
               cc.caption AS case_caption, cc.case_number, cc.slug AS name_slug,
               c.name AS court_name, c.county, c.city
        FROM court_events ce
        JOIN court_cases cc ON ce.case_id = cc.id
        JOIN courts c ON c.id = cc.court_id
        WHERE ce.event_date != '' AND ce.event_date >= date('now')
        ORDER BY ce.event_date ASC, ce.event_time ASC
        LIMIT 6
    """).fetchall()

    recent_license_sanctions = conn.execute("""
        SELECT name, name_slug, board, action_taken, effective_date
        FROM license_sanctions
        WHERE is_active = 1
        ORDER BY effective_date DESC, id DESC
        LIMIT 5
    """).fetchall()

    # Surface one freshest row per county so the homepage reflects *new*
    # bookings from every Montana county, not whichever county just
    # refreshed a currently-held roster snapshot. Counties that publish
    # a per-inmate booking timestamp (Yellowstone, Missoula, Silver Bow,
    # Ravalli, Lewis & Clark, Beaverhead, Jefferson, etc.) are preferred
    # first; counties whose roster is a "currently held" snapshot only
    # (Hill County / Havre DOCX, Flathead, Lincoln, Sanders, Park — none
    # of which carry a per-inmate booking timestamp) fall back to
    # last_seen_at so a fresh roster arrival still surfaces.
    # `county_slug` collapses hyphen/underscore variants (e.g. silver-bow vs
    # silver_bow, lewis-and-clark vs lewis_clark) — under one canonical
    # bucket per county — so duplicate-slug rows don't get surfaced twice.
    # The outer SELECT dedupes on person_name so the same inmate never
    # appears in two rows even when they're rostered under different slugs.
    recent_jail_bookings = conn.execute("""
        WITH ranked AS (
            SELECT person_name, county_name, booking_at, charges_summary,
                   county_slug,
                   COALESCE(booking_at, last_seen_at) AS freshness_ts,
                   ROW_NUMBER() OVER (
                       PARTITION BY LOWER(REPLACE(REPLACE(county_slug, '_', ''), '-', ''))
                       ORDER BY
                           CASE WHEN booking_at IS NOT NULL THEN 0 ELSE 1 END,
                           COALESCE(booking_at, last_seen_at) DESC
                   ) AS rn
            FROM jail_bookings
            WHERE is_current = 1
        ),
        dedup AS (
            SELECT person_name, county_name, booking_at, charges_summary,
                   freshness_ts,
                   ROW_NUMBER() OVER (
                       PARTITION BY LOWER(person_name)
                       ORDER BY freshness_ts DESC
                   ) AS person_rn
            FROM ranked
            WHERE rn = 1
        )
        SELECT person_name, county_name, booking_at, charges_summary
        FROM dedup
        WHERE person_rn = 1
        ORDER BY
            CASE WHEN booking_at IS NOT NULL THEN 0 ELSE 1 END,
            freshness_ts DESC
        LIMIT 5
    """).fetchall()

    havre_current_count = conn.execute("""
        SELECT COUNT(*) FROM jail_bookings
        WHERE county_slug = 'hill' AND COALESCE(is_current, 1) = 1
    """).fetchone()[0]

    recent_blog_posts = conn.execute("""
        SELECT title, slug, excerpt, created_at
        FROM blog_posts
        WHERE published = 1
        ORDER BY created_at DESC
        LIMIT 3
    """).fetchall()

    # Data hub counts
    hub_counts = {
        'courts': conn.execute("SELECT COUNT(*) FROM court_events").fetchone()[0],
        'jails': conn.execute("SELECT COUNT(*) FROM jail_bookings WHERE is_current = 1").fetchone()[0],
        'sanctions': conn.execute("SELECT COUNT(*) FROM license_sanctions WHERE is_active = 1").fetchone()[0],
        'sex_offenders': conn.execute("SELECT COUNT(*) FROM sex_offenders WHERE status = 'active'").fetchone()[0],
        'missing_persons': conn.execute("SELECT COUNT(*) FROM missing_persons WHERE status = 'missing'").fetchone()[0],
        'warrants_active': conn.execute("SELECT COUNT(*) FROM warrants WHERE status = 'active'").fetchone()[0],
        'blog': conn.execute("SELECT COUNT(*) FROM blog_posts WHERE published = 1").fetchone()[0],
    }

    public_user = _get_public_user()
    recent_alerts = get_recent_alerts_for_user(public_user.id, limit=5) if public_user else None

    homepage_sponsors = _homepage_sponsors_context(conn)

    front_page_photo = front_page_context(conn)
    conn.close()

    _homepage_template = 'index.html'
    return render_template(_homepage_template,
                           posts=posts,
                           total=total,
                           total_pages=total_pages,
                           page=page,
                           counties=counties,
                           county_names_for_filter=county_names_for_filter,
                           cities=cities,
                           agencies=agencies,
                           county=county,
                           city=city,
                           agency_type=agency_type,
                           agency=agency,
                           q=search_query,
                           date_filter=date_filter,
                           status_filter=status_filter,
                           total_records=total_records,
                           blotter_count=blotter_count,
                           top_counties=top_counties,
                           featured_new_cities=featured_new_cities,
                           weekly_snapshot=weekly_snapshot,
                           missing_persons_alert=missing_persons_alert,
                           wanted_spotlight=wanted_spotlight,
                           has_warrant_access=has_warrant_access,
                           leaderboard=leaderboard,
                           featured_case_journeys=featured_case_journeys,
                           upcoming_court_hearings=upcoming_court_hearings,
                           recent_license_sanctions=recent_license_sanctions,
                           recent_jail_bookings=recent_jail_bookings,
                           havre_current_count=havre_current_count,
                           recent_blog_posts=recent_blog_posts,
                           hub_counts=hub_counts,
                           recent_alerts=recent_alerts,
                           homepage_sponsors=homepage_sponsors,
                           front_page_photo=front_page_photo,
                           now_dt=datetime.utcnow().strftime('%A, %B %d, %Y').replace(' 0', ' '),
                           page_title='Real-Time Public Record Reporting',
                           meta_description='Real-time Montana public record reporting with recent incident cards, jurisdiction directories, and statewide trend visibility.',
                           canonical_url=f'{BASE_URL}/',
                           og_title='Montana Blotter | Real-Time Public Record Reporting',
                           og_description='Track recent Montana incident records, browse jurisdictions, and follow statewide public record trends in one newsroom-style homepage.',
                           active_nav='home',
                           **newsroom_context,
                           current_year=datetime.now().year)


@app.route('/blotters')
def blotters_redirect():
    """Legacy plural alias → canonical /blotter."""
    return redirect(url_for('blotter'), code=301)


@app.route('/records')
def records_redirect():
    """Legacy /records alias → canonical /blotter."""
    return redirect(url_for('blotter'), code=301)


@app.route('/blotter')
def blotter():
    """Public blotter feed — individual records with type/county filters."""
    county = request.args.get('county', '')
    q = request.args.get('q', '')
    tab = request.args.get('type', 'all')
    if tab == 'bookings':
        return redirect(url_for('detention.jail_bookings'), code=301)
    page = max(1, request.args.get('page', 1, type=int))
    per_page = 20

    conn = get_db()
    homepage_sponsors = _homepage_sponsors_context(conn)
    where = ['1=1']
    params = []
    if county:
        where.append('county = ?')
        params.append(county)
    if q:
        where.append('(incident_type LIKE ? OR incident LIKE ? OR location LIKE ? OR details LIKE ?)')
        like = f'%{q}%'
        params.extend([like, like, like, like])

    type_filter = ''
    if tab == 'bookings':
        type_filter = " AND (LOWER(COALESCE(incident_type,'')) LIKE '%book%' OR LOWER(incident) LIKE '%book%')"
    elif tab == 'missing':
        type_filter = " AND (LOWER(COALESCE(incident_type,'')) LIKE '%missing%' OR LOWER(incident) LIKE '%missing%')"
    elif tab == 'warrants':
        type_filter = " AND (LOWER(COALESCE(incident_type,'')) LIKE '%warrant%' OR LOWER(incident) LIKE '%warrant%')"
    elif tab == 'blotter':
        type_filter = (
            " AND NOT (LOWER(COALESCE(incident_type,'')) LIKE '%book%' OR LOWER(COALESCE(incident_type,'')) LIKE '%missing%' OR LOWER(COALESCE(incident_type,'')) LIKE '%warrant%')"
            " AND NOT (LOWER(incident) LIKE '%book%' OR LOWER(incident) LIKE '%missing%' OR LOWER(incident) LIKE '%warrant%')"
        )

    count_sql_all = f"SELECT COUNT(*) FROM records WHERE {' AND '.join(where)}"
    all_total = conn.execute(count_sql_all, list(params[:len(params)])).fetchone()[0]
    count_sql = f"SELECT COUNT(*) FROM records WHERE {' AND '.join(where)} {type_filter}"
    total = conn.execute(count_sql, params).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)

    sql = (
        f"SELECT id, incident, incident_type, date, date_sort, date_parse_status, "
        f"time_sort, time_parse_status, time, "
        f"location, details, county, cfs_number, officer "
        f"FROM records WHERE {' AND '.join(where)} {type_filter} "
        # date_sort/time_sort are canonical keys; ambiguous/invalid rows have NULL
        # and sort last instead of interleaving with raw text.
        f"ORDER BY date_sort IS NULL, date_sort DESC, "
        f"time_sort IS NULL, time_sort DESC, id DESC "
        f"LIMIT ? OFFSET ?"
    )
    params.extend([per_page, (page - 1) * per_page])
    rows = conn.execute(sql, params).fetchall()

    counties = [r['county'] for r in conn.execute(
        "SELECT DISTINCT county FROM records WHERE county IS NOT NULL AND county != '' ORDER BY county"
    ).fetchall()]
    conn.close()

    return render_template(
        'blotter.html',
        rows=rows,
        total=total,
        all_total=all_total,
        page=page,
        total_pages=total_pages,
        county=county,
        q=q,
        tab=tab,
        counties=counties,
        homepage_sponsors=homepage_sponsors,
        active_nav='blotter',
        page_title='The Daily Blotter',
        meta_description='Public records from law-enforcement agencies statewide, updated hourly.',
        canonical_url=f'{BASE_URL}/blotter',
    )


@app.route('/posts')
def legacy_posts_redirect():
    query_string = request.query_string.decode().strip()
    target = url_for('index')
    if query_string:
        target = f'{target}?{query_string}'
    return redirect(target, code=302)


@app.route('/landing')
def legacy_landing_redirect():
    return redirect(url_for('index'), code=301)


@app.route('/meetings')
def public_meetings_dashboard():
    return render_template('public_meetings.html', **_public_meetings_dashboard_context())


@app.route('/public-meetings')
def legacy_public_meetings_redirect():
    return redirect(url_for('public_meetings_dashboard'), code=301)


@app.route('/api/meetings/geojson')
def meetings_geojson():
    """GeoJSON of upcoming meetings grouped by location — used by the Leaflet map."""
    import json as _json
    conn = get_db()
    ensure_public_meeting_schema(conn)
    rows = conn.execute(
        '''
        SELECT ml.slug, ml.display_name, ml.lat, ml.lon, ml.county_name, ml.city_name,
               COUNT(pm.id) AS meeting_count,
               MIN(pm.meeting_date) AS next_date
        FROM meeting_locations ml
        JOIN meeting_sources ms ON ms.location_id = ml.id
        JOIN public_meetings pm ON pm.source_id = ms.id
        WHERE ml.lat IS NOT NULL AND ml.lon IS NOT NULL
          AND pm.is_current = 1
          AND pm.meeting_date >= date("now")
        GROUP BY ml.id
        ORDER BY ml.display_name
        '''
    ).fetchall()
    conn.close()
    features = []
    for r in rows:
        features.append({
            'type': 'Feature',
            'geometry': {'type': 'Point', 'coordinates': [r['lon'], r['lat']]},
            'properties': {
                'name': r['display_name'],
                'county': r['county_name'] or '',
                'city': r['city_name'] or '',
                'meeting_count': r['meeting_count'],
                'next_date': r['next_date'] or '',
                'filter_url': f"/meetings?city={r['city_name']}" if r['city_name'] else f"/meetings?county={r['county_name']}",
            },
        })
    return app.response_class(
        _json.dumps({'type': 'FeatureCollection', 'features': features}),
        mimetype='application/json',
    )


@app.route('/county-coverage')
def public_county_coverage():
    """Public page showing coverage status for all 56 Montana counties."""
    conn = get_db()
    from services.ops.county_inventory_persistence import refresh_county_inventory
    refresh_county_inventory(conn)
    ci_rows = conn.execute(
        "SELECT * FROM county_inventory ORDER BY population_rank, county"
    ).fetchall()
    rows = [dict(r) for r in ci_rows]

    def _county_key(value: Any) -> str:
        return str(value or "").strip().upper().replace("LEWIS & CLARK", "LEWIS AND CLARK")

    def _count_counts(table: str, county_column: str) -> dict[str, int]:
        result: dict[str, int] = {}
        for row in conn.execute(f"SELECT {county_column}, COUNT(*) AS n FROM {table} GROUP BY {county_column}"):
            key = _county_key(row[0])
            if key:
                result[key] = result.get(key, 0) + int(row[1])
        return result

    blotter_counts = _count_counts("records", "county")
    crash_counts = _count_counts("crash_incidents", "county")
    jail_counts = _count_counts("jail_bookings", "county_name")
    warrant_counts = _count_counts("warrants", "county")

    for row in rows:
        key = _county_key(row["county"])
        row["blotter_records"] = blotter_counts.get(key, 0)
        row["crash_incidents"] = crash_counts.get(key, 0)
        row["jail_bookings"] = jail_counts.get(key, 0)
        row["warrants"] = warrant_counts.get(key, 0)

    coverage_totals = {
        "blotter_records": sum(row["blotter_records"] for row in rows),
        "crash_incidents": sum(row["crash_incidents"] for row in rows),
        "jail_bookings": sum(row["jail_bookings"] for row in rows),
        "warrants": sum(row["warrants"] for row in rows),
    }
    status_counts = {}
    for s in ["active", "partial", "configured", "not_covered"]:
        status_counts[s] = sum(1 for r in rows if r["status"] == s)
    conn.close()
    return render_template(
        'county_coverage.html',
        rows=rows,
        status_counts=status_counts,
        coverage_totals=coverage_totals,
    )


@app.route('/courts')
def public_courts_directory():
    conn = get_db()
    ensure_court_tracker_schema(conn)
    context = court_directory_context(
        conn,
        q=request.args.get('q'),
        county=request.args.get('county'),
        court_type=request.args.get('court_type'),
    )
    conn.close()
    return render_template(
        'courts_index.html',
        **context,
        page_title='Montana Court Tracker',
        meta_description='Search Montana courts, upcoming hearings, and public case pages in one statewide court tracker.',
        canonical_url=f'{BASE_URL}/courts',
        og_title='Montana Court Tracker',
        og_description='Search Montana courts, upcoming hearings, and public case pages in one statewide court tracker.',
        active_nav='courts',
        current_year=datetime.now().year,
    )


@app.route('/court-hearings')
@app.route('/court-search')
def public_court_hearings():
    search_mode = request.path == '/court-search'
    conn = get_db()
    ensure_court_tracker_schema(conn)
    context = court_hearing_feed_context(
        conn,
        q=request.args.get('q'),
        county=request.args.get('county'),
        court_type=request.args.get('court_type'),
        hearing_date=request.args.get('hearing_date'),
        include_past=search_mode or request.args.get('include_past') in {'1', 'true', 'yes'},
    )
    conn.close()
    page_title = 'Montana Court Search' if search_mode else 'Upcoming Montana Court Hearings'
    meta_description = (
        'Search Montana court records, hearings, and opinion filings across official court feeds.'
        if search_mode
        else 'Track upcoming public Montana court hearings by county, court type, and case.'
    )
    return render_template(
        'court_hearing_feed.html',
        **context,
        search_mode=search_mode,
        page_title=page_title,
        meta_description=meta_description,
        canonical_url=f"{BASE_URL}{'/court-search' if search_mode else '/court-hearings'}",
        og_title=page_title,
        og_description=meta_description,
        active_nav='courts',
        current_year=datetime.now().year,
    )


@app.route('/criminal-cases')
def public_criminal_cases():
    conn = get_db()
    ensure_court_tracker_schema(conn)
    try:
        page = max(1, int(request.args.get('page', 1)))
    except (ValueError, TypeError):
        page = 1
    context = criminal_cases_context(
        conn,
        disposition=request.args.get('disposition', ''),
        charges=request.args.get('charges', ''),
        page=page,
    )
    conn.close()
    return render_template(
        'criminal_cases.html',
        **context,
        page_title='Montana Criminal Case Outcomes | Supreme Court Appeals',
        meta_description='Track Montana Supreme Court criminal case outcomes — convictions upheld, reversed, and remanded across DUI, homicide, assault, and drug cases.',
        canonical_url=f'{BASE_URL}/criminal-cases',
        og_title='Montana Criminal Case Outcomes',
        og_description='Montana Supreme Court criminal appeals — convictions upheld, reversed, and remanded.',
        active_nav='courts',
        current_year=datetime.now().year,
    )


# ---------------------------------------------------------------------------
# /case-status — free public case status lookup
# Anyone can search by case number to see a public snapshot of the case
# (status, court, filed date, parties, and — for criminal appellate cases —
# the outcome). Rate-limited per IP to prevent scraping.
# ---------------------------------------------------------------------------
_CASE_STATUS_HOURLY_LIMIT = 30  # free lookups per IP per hour


def _case_status_rate_limited(conn, ip: str) -> bool:
    """Returns True if the IP has exceeded the per-hour free lookup cap."""
    row = conn.execute(
        """
        SELECT COUNT(*) AS n FROM case_status_searches
        WHERE ip_address = ? AND created_at >= datetime('now', '-1 hour')
        """,
        (ip,),
    ).fetchone()
    return bool(row and row['n'] >= _CASE_STATUS_HOURLY_LIMIT)


def _case_status_log_search(conn, ip: str, query: str, county: str, results: int) -> None:
    conn.execute(
        """
        INSERT INTO case_status_searches
          (ip_address, query_text, county, results_count, user_agent)
        VALUES (?, ?, ?, ?, ?)
        """,
        (ip, (query or '')[:200], (county or '')[:80] or None, int(results or 0),
         (request.headers.get('User-Agent') or '')[:500]),
    )
    conn.commit()


@app.route('/case-status', methods=['GET', 'POST'])
def case_status_lookup():
    ensure_court_tracker_schema(get_db())
    conn = get_db()
    ip = _client_ip() if has_request_context() else '0.0.0.0'

    results: list = []
    error: str | None = None
    q = ''
    county = ''
    rate_limited = False

    if request.method == 'POST':
        if _case_status_rate_limited(conn, ip):
            rate_limited = True
        else:
            q = (request.form.get('q') or '').strip()[:120]
            county = (request.form.get('county') or '').strip()[:60]
            if len(q) < 2:
                error = 'Enter at least 2 characters of a case number.'
            else:
                pattern = f'%{q}%'
                where = [
                    '(cc.case_number LIKE ? OR cc.original_case_number LIKE ? OR cc.caption LIKE ?)'
                ]
                params: list = [pattern, pattern, pattern]
                if county:
                    where.append('c.county = ?'); params.append(county)
                where_sql = 'WHERE ' + ' AND '.join(where)
                rows = conn.execute(
                    f'''
                    SELECT cc.id, cc.case_number, cc.original_case_number, cc.caption,
                           cc.status, cc.case_type, cc.filed_date, cc.last_seen_at,
                           cc.is_criminal, cc.defendant_name, cc.charges_text,
                           cc.plea, cc.disposition, cc.sentence_text, cc.sentence_date,
                           cc.sentencing_judge,
                           c.name AS court_name, c.court_type, c.county, c.slug AS court_slug
                    FROM court_cases cc
                    JOIN courts c ON c.id = cc.court_id
                    {where_sql}
                    ORDER BY
                        CASE WHEN cc.case_number = ? THEN 0
                             WHEN cc.case_number LIKE ? THEN 1
                             ELSE 2 END,
                        cc.filed_date DESC
                    LIMIT 12
                    ''',
                    params + [q, f'{q}%'],
                ).fetchall()
                results = [dict(r) for r in rows]
                _case_status_log_search(conn, ip, q, county, len(results))

    # County list for the dropdown
    counties = [
        r['county'] for r in conn.execute(
            "SELECT DISTINCT county FROM courts WHERE county IS NOT NULL AND county != '' "
            "ORDER BY county"
        ).fetchall()
    ]
    conn.close()

    return render_template(
        'case_status.html',
        results=results,
        error=error,
        q=q,
        county=county,
        counties=counties,
        rate_limited=rate_limited,
        hourly_limit=_CASE_STATUS_HOURLY_LIMIT,
        page_title='Case Status Lookup | Montana Court Tracker',
        meta_description=(
            'Free public lookup for Montana court cases. Search by case number to see status, '
            'court, filed date, parties, and — for criminal appellate cases — the outcome.'
        ),
        canonical_url=f'{BASE_URL}/case-status',
        og_title='Case Status Lookup | Montana Court Tracker',
        og_description=(
            'Search Montana court cases by case number for free. Public status, court, '
            'filed date, parties, and criminal appellate outcomes.'
        ),
        active_nav='courts',
        current_year=datetime.now().year,
    )


# ---------------------------------------------------------------------------
# /court-sources — public transparency page listing every court data source
# we ingest from, when it last synced, and where it's currently blocked.
# This is the public counterpart to admin_sources.html — readers can see
# the *exact* same data state the editors see, so an IP block or stale
# sync is disclosed rather than hidden.
# ---------------------------------------------------------------------------
@app.route('/court-sources')
def public_court_sources():
    conn = get_db()
    ensure_court_tracker_schema(conn)

    source_rows = conn.execute(
        '''
        SELECT id, slug, name, provider_type, source_url, status,
               last_scraped_at, last_success_at, last_error,
               created_at, updated_at
        FROM court_sources
        ORDER BY
            CASE status WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END,
            name ASC
        '''
    ).fetchall()
    sources = [dict(r) for r in source_rows]

    # Court counts per source
    court_counts = {}
    for r in conn.execute(
        'SELECT source_id, COUNT(*) AS n FROM courts '
        'WHERE source_id IS NOT NULL GROUP BY source_id'
    ).fetchall():
        court_counts[int(r['source_id'])] = int(r['n'])

    # Case counts per source (joins through courts)
    case_counts = {}
    for r in conn.execute(
        'SELECT c.source_id, COUNT(*) AS n FROM court_cases cc '
        'JOIN courts c ON c.id = cc.court_id '
        'WHERE c.source_id IS NOT NULL GROUP BY c.source_id'
    ).fetchall():
        case_counts[int(r['source_id'])] = int(r['n'])

    # Treat "stale" as >7 days since last success
    from datetime import datetime, timedelta
    now = datetime.utcnow()
    for s in sources:
        s['court_count'] = court_counts.get(int(s['id']), 0)
        s['case_count'] = case_counts.get(int(s['id']), 0)
        last_success = s.get('last_success_at') or ''
        if last_success:
            try:
                last_dt = datetime.strptime(last_success[:19], '%Y-%m-%d %H:%M:%S')
                s['days_since_success'] = (now - last_dt).days
            except ValueError:
                s['days_since_success'] = None
        else:
            s['days_since_success'] = None
        s['is_blocked'] = bool(
            s.get('last_error') and (
                'block' in (s.get('last_error') or '').lower()
                or '522' in (s.get('last_error') or '')
                or 'connection reset' in (s.get('last_error') or '').lower()
                or 'forbidden' in (s.get('last_error') or '').lower()
            )
        )

    working = [s for s in sources if s['status'] == 'active' and not s.get('is_blocked') and (s.get('days_since_success') or 999) <= 14]
    blocked = [s for s in sources if s.get('is_blocked') or s.get('status') == 'paused']
    stale = [
        s for s in sources
        if s not in working and s not in blocked
        and s.get('days_since_success') is not None
        and s['days_since_success'] > 14
    ]
    conn.close()

    return render_template(
        'court_sources.html',
        sources=sources,
        working=working,
        blocked=blocked,
        stale=stale,
        page_title='Court Data Sources | Montana Court Tracker',
        meta_description=(
            'Where Montana Blotter pulls court data from, when each source last '
            'synced, and which sources are currently blocked or paused.'
        ),
        canonical_url=f'{BASE_URL}/court-sources',
        og_title='Court Data Sources',
        og_description=(
            'Public transparency page listing every court data source we ingest '
            'from, with sync status and any active blocks.'
        ),
        active_nav='courts',
        current_year=datetime.now().year,
    )


@app.route('/jail-wire')
def public_jail_wire():
    conn = get_db()
    try:
        context = _jail_wire_context(conn)
    finally:
        conn.close()
    return render_template(
        'jail_wire.html',
        **context,
        page_title='Montana Jail Wire',
        meta_description=(
            'Latest Montana jail additions and releases, county coverage, '
            'and source status from public booking feeds.'
        ),
        canonical_url=f'{BASE_URL}/jail-wire',
        og_title='Montana Jail Wire | Montana Blotter',
        og_description=(
            'Track the latest Montana jail additions and releases by county, '
            'with source freshness and official roster links.'
        ),
        active_nav='jail_bookings',
        current_year=datetime.now().year,
    )


@app.route('/court-wire')
def public_court_wire():
    conn = get_db()
    try:
        context = _court_wire_context(conn)
    finally:
        conn.close()
    return render_template(
        'court_wire.html',
        **context,
        page_title='Montana Court Wire',
        meta_description=(
            'Upcoming and recent Montana court hearings, indexed case activity, '
            'and source coverage in one wire.'
        ),
        canonical_url=f'{BASE_URL}/court-wire',
        og_title='Montana Court Wire | Montana Blotter',
        og_description=(
            'Track upcoming and recent Montana court hearings and indexed case activity.'
        ),
        active_nav='courts',
        current_year=datetime.now().year,
    )


@app.route('/data-sources')
def public_data_sources():
    conn = get_db()
    try:
        context = _data_sources_context(conn)
    finally:
        conn.close()
    return render_template(
        'data_sources.html',
        **context,
        page_title='Data Sources & Sync Status | Montana Blotter',
        meta_description=(
            'Every jail, court, and consumer-protection source behind Montana '
            'Blotter, with coverage counts, last-sync times, and disclosed gaps.'
        ),
        canonical_url=f'{BASE_URL}/data-sources',
        og_title='Data Sources & Sync Status | Montana Blotter',
        og_description=(
            'Transparent source coverage and sync status for Montana Blotter records.'
        ),
        current_year=datetime.now().year,
    )


@app.route('/consumer-protection')
def public_consumer_protection():
    conn = get_db()
    try:
        context = consumer_protection_context(conn)
        data_sources = _data_sources_context(conn)
    finally:
        conn.close()
    return render_template(
        'consumer_protection.html',
        **context,
        data_sources=data_sources,
        page_title='Consumer Protection | Montana Blotter',
        meta_description=(
            'Verified Montana consumer-protection actions: code violations, '
            'license sanctions, and food inspections, with source and data-quality notes.'
        ),
        canonical_url=f'{BASE_URL}/consumer-protection',
        og_title='Consumer Protection | Montana Blotter',
        og_description=(
            'Verified consumer-protection records and transparent source status.'
        ),
        active_nav='resources',
        current_year=datetime.now().year,
    )


@app.route('/daily-brief')
def public_daily_brief():
    conn = get_db()
    try:
        context = _daily_brief_context(conn)
    finally:
        conn.close()
    return render_template(
        'daily_brief.html',
        **context,
        page_title='Montana Daily Brief',
        meta_description=(
            'The daily Montana Blotter brief: new jail additions, releases, '
            'court hearings, and verified consumer-protection activity.'
        ),
        canonical_url=f'{BASE_URL}/daily-brief',
        og_title='Montana Daily Brief | Montana Blotter',
        og_description=(
            'A daily snapshot of Montana jail activity, court hearings, and consumer-protection records.'
        ),
        active_nav='frontpage',
        current_year=datetime.now().year,
    )


@app.route('/daily-brief.rss')
def daily_brief_rss():
    conn = get_db()
    try:
        context = _daily_brief_context(conn)
    finally:
        conn.close()
    title = 'Montana Blotter — Daily Brief'
    desc = (
        f"Daily brief for {context['date']}: "
        f"{context['jail']['stats']['new_24h']} new jail additions, "
        f"{context['jail']['stats']['released_24h']} releases, and "
        f"{context['court']['stats']['upcoming']} upcoming court events."
    )
    link = f'{BASE_URL}/daily-brief'
    item = (
        '<item>'
        f'<title>{escape(title)}</title>'
        f'<link>{escape(link)}</link>'
        f'<guid>{escape(link)}</guid>'
        f'<pubDate>{escape(context["generated_at"].strftime("%a, %d %b %Y %H:%M:%S +0000"))}</pubDate>'
        f'<description>{escape(desc)}</description>'
        '</item>'
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0">'
        '<channel>'
        f'<title>{escape(title)}</title>'
        '<link>https://mtblotter.com/</link>'
        f'<description>{escape(desc)}</description>'
        f'<lastBuildDate>{escape(context["generated_at"].strftime("%a, %d %b %Y %H:%M:%S +0000"))}</lastBuildDate>'
        f'{item}'
        '</channel>'
        '</rss>'
    )
    return Response(xml, mimetype='application/rss+xml')


@app.route('/court-case/<slug>')
def public_court_case_detail(slug):
    conn = get_db()
    ensure_court_tracker_schema(conn)
    case = court_case_detail(conn, slug)
    conn.close()
    if not case:
        return render_template('404.html'), 404

    if case.get('is_criminal') and case.get('defendant_name'):
        defendant = case['defendant_name']
        charges = case.get('charges_text') or case.get('case_type') or 'criminal charges'
        county = case.get('county') or 'Montana'
        disposition = case.get('disposition') or ''
        outcome_label = {
            'affirmed': 'Conviction Upheld',
            'reversed': 'Conviction Reversed',
            'reversed_and_remanded': 'Reversed & Remanded',
            'remanded': 'Remanded for Resentencing',
        }.get(disposition, 'Criminal Case')
        page_title = f"{defendant} — {charges} | {outcome_label} | Montana Blotter"
        sentence_snippet = f" Sentenced: {case['sentence_text'][:80]}." if case.get('sentence_text') else ""
        meta_description = (
            f"{defendant} faced {charges} in {county} County, Montana. "
            f"Appellate outcome: {outcome_label}.{sentence_snippet} "
            f"Case {case['case_number']} — {case['court_name']}."
        )[:160]
    else:
        page_title = f"{case['caption']} | Montana Court Tracker"
        meta_description = f"{case['case_number']} in {case['court_name']} — hearings, filings, and public docket context."

    return render_template(
        'court_case_detail.html',
        case=case,
        page_title=page_title,
        meta_description=meta_description,
        canonical_url=f"{BASE_URL}/court-case/{case['slug']}",
        og_title=page_title,
        og_description=meta_description,
        active_nav='courts',
        name_removal_amount_label=config.NAME_SUPPRESS_AMOUNT_LABEL,
        current_year=datetime.now().year,
    )


@app.route('/people')
def public_people_directory():
    from services.persons.profiles import person_listing_context
    conn = get_db()
    try:
        page = max(1, int(request.args.get('page', 1)))
    except (ValueError, TypeError):
        page = 1
    context = person_listing_context(
        conn,
        q=request.args.get('q', ''),
        county=request.args.get('county', ''),
        page=page,
    )
    conn.close()
    return render_template(
        'people_directory.html',
        **context,
        page_title='Montana Arrest Records — People',
        meta_description=f'Search {context["total_bookings"]} Montana jail booking records by name. Find arrest history, charges, and court case outcomes.',
        canonical_url=f'{BASE_URL}/people',
        og_title='Montana Arrest Records — People Directory',
        og_description='Search Montana jail booking records by name across all counties.',
        active_nav='arrests',
        current_year=datetime.now().year,
    )


@app.route('/person/<name_slug>')
def public_person_profile(name_slug):
    from services.persons.profiles import person_profile_context
    conn = get_db()
    context = person_profile_context(conn, name_slug)
    conn.close()
    if not context:
        return render_template('404.html'), 404
    context['name_removal_amount_label'] = config.NAME_SUPPRESS_AMOUNT_LABEL
    name = context['display_name']
    counties_str = ', '.join(context['counties'])
    return render_template(
        'person_profile.html',
        **context,
        page_title=f'{name} — Montana Arrest Record',
        meta_description=f'{name} has {context["booking_count"]} jail booking record{"s" if context["booking_count"] != 1 else ""} in Montana{(" (" + counties_str + ")") if counties_str else ""}.',
        canonical_url=f'{BASE_URL}/person/{name_slug}',
        og_title=f'{name} | Montana Arrest Record',
        og_description=f'{context["booking_count"]} booking record{"s" if context["booking_count"] != 1 else ""} in Montana.',
        active_nav='arrests',
        current_year=datetime.now().year,
    )


@app.route('/charges')
def public_charges_index():
    conn = get_db()
    categories = conn.execute(
        '''SELECT charge_category,
               COUNT(*) AS incident_count,
               MAX(date) AS latest_date
           FROM records
           WHERE charge_category IS NOT NULL AND charge_category != ''
           GROUP BY charge_category
           ORDER BY incident_count DESC'''
    ).fetchall()
    court_charges = conn.execute(
        '''SELECT charges_text,
               COUNT(*) AS case_count,
               SUM(CASE WHEN disposition='affirmed' THEN 1 ELSE 0 END) AS affirmed,
               SUM(CASE WHEN disposition LIKE 'reversed%' THEN 1 ELSE 0 END) AS reversed
           FROM court_cases
           WHERE is_criminal=1 AND charges_text IS NOT NULL AND charges_text != ''
           GROUP BY charges_text ORDER BY case_count DESC'''
    ).fetchall()
    conn.close()
    return render_template(
        'charges_index.html',
        categories=[dict(r) for r in categories],
        court_charges=[dict(r) for r in court_charges],
        page_title='Montana Criminal Charges — Arrest & Court Records by Charge Type',
        meta_description='Browse Montana arrest records and court case outcomes organized by criminal charge type — DUI, drug offenses, violent crime, property crime, and more.',
        canonical_url=f'{BASE_URL}/charges',
        og_title='Montana Criminal Charges',
        og_description='Browse Montana arrest records and court outcomes by charge type.',
        active_nav='courts',
        current_year=datetime.now().year,
    )


@app.route('/charges/<charge_slug>')
def public_charge_detail(charge_slug):
    conn = get_db()
    # Map slug back to charge_category
    slug = (charge_slug or '').strip().lower().replace('-', '_')
    label_map = {
        'public_order': 'Public Order', 'traffic': 'Traffic', 'property': 'Property',
        'welfare': 'Welfare', 'violent': 'Violent', 'drug': 'Drug', 'dui': 'DUI',
        'domestic': 'Domestic', 'weapons': 'Weapons', 'other': 'Other',
        'emergency': 'Emergency', 'criminal': 'Criminal',
    }
    label = label_map.get(slug, slug.replace('_', ' ').title())
    incidents = conn.execute(
        '''SELECT date, location, incident_type, county, details
           FROM records
           WHERE lower(charge_category) = ?
           ORDER BY date DESC LIMIT 50''',
        (slug,),
    ).fetchall()
    # Court cases with matching charges_text
    court_cases = conn.execute(
        '''SELECT cc.slug, cc.case_number, cc.defendant_name, cc.charges_text,
                  cc.disposition, cc.sentencing_judge, c.name AS court_name
           FROM court_cases cc JOIN courts c ON c.id = cc.court_id
           WHERE cc.is_criminal=1
             AND lower(cc.charges_text) LIKE ?
           ORDER BY cc.filed_date DESC NULLS LAST
           LIMIT 20''',
        (f'%{slug.replace("_", " ")}%',),
    ).fetchall()
    stats = conn.execute(
        '''SELECT COUNT(*) AS total,
               COUNT(DISTINCT county) AS county_count,
               MAX(date) AS latest
           FROM records WHERE lower(charge_category) = ?''',
        (slug,),
    ).fetchone()
    conn.close()
    return render_template(
        'charge_detail.html',
        charge_slug=charge_slug,
        charge_label=label,
        incidents=[dict(r) for r in incidents],
        court_cases=[dict(r) for r in court_cases],
        stats=dict(stats) if stats else {},
        page_title=f'Montana {label} Charges — Arrests & Court Cases',
        meta_description=f'Browse Montana {label.lower()} arrest records and court case outcomes by county.',
        canonical_url=f'{BASE_URL}/charges/{charge_slug}',
        og_title=f'Montana {label} Charges',
        og_description=f'Montana {label.lower()} arrest records and court case outcomes.',
        active_nav='courts',
        current_year=datetime.now().year,
    )


@app.route('/opinions')
def public_opinions_index():
    conn = get_db()
    try:
        page = max(1, int(request.args.get('page', 1)))
    except (ValueError, TypeError):
        page = 1
    per_page = 30
    outcome_filter = request.args.get('outcome', '').strip().lower()

    sql = '''
        SELECT DISTINCT
            cc.slug, cc.case_number, cc.caption, cc.defendant_name,
            cc.charges_text, cc.disposition, cc.sentencing_judge,
            cc.filed_date, cc.is_criminal,
            cf.filing_title, cf.filing_date, cf.source_url AS opinion_pdf,
            c.name AS court_name
        FROM court_filings cf
        JOIN court_cases cc ON cc.id = cf.case_id
        JOIN courts c ON c.id = cc.court_id
        WHERE lower(cf.filing_title) LIKE '%opinion%'
    '''
    params: list = []
    if outcome_filter:
        sql += ' AND lower(cc.disposition) = ?'
        params.append(outcome_filter)
    sql += ' ORDER BY cf.filing_date DESC NULLS LAST'

    all_rows = conn.execute(sql, params).fetchall()
    total = len(all_rows)
    offset = (page - 1) * per_page
    opinions = [dict(r) for r in all_rows[offset: offset + per_page]]
    conn.close()

    return render_template(
        'opinions_index.html',
        opinions=opinions,
        total=total,
        page=page,
        per_page=per_page,
        total_pages=max(1, (total + per_page - 1) // per_page),
        outcome_filter=outcome_filter,
        page_title='Montana Supreme Court Opinions — Criminal Cases',
        meta_description='Browse published Montana Supreme Court opinions in criminal cases — DUI, homicide, assault, drug offenses. Rulings, reversals, and affirmations.',
        canonical_url=f'{BASE_URL}/opinions',
        og_title='Montana Supreme Court Opinions',
        og_description='Published Montana Supreme Court opinions in criminal cases.',
        active_nav='courts',
        current_year=datetime.now().year,
    )


@app.route('/case-journeys')
def public_case_journey_index():
    conn = get_db()
    journeys = _case_journey_rows(conn)
    conn.close()
    return render_template(
        'case_journey_index.html',
        journeys=journeys,
        page_title='Case Journeys',
        meta_description='Follow Montana incident timelines with command-log updates, source confidence, and direct links back to public records.',
        canonical_url=f'{BASE_URL}/case-journeys',
        og_title='Case Journeys | Montana Blotter',
        og_description='Follow Montana incident timelines with command-log updates, source confidence, and direct links back to public records.',
        active_nav='case_journeys',
        current_year=datetime.now().year,
    )


@app.route('/case-journeys/<slug>')
def public_case_journey_detail(slug):
    conn = get_db()
    journey = _case_journey_detail(conn, slug)
    conn.close()
    if not journey:
        return render_template('404.html'), 404
    return render_template(
        'case_journey_detail.html',
        journey=journey,
        page_title=journey['title'],
        meta_description=journey.get('summary') or f"Public case journey for {journey['county']} County, Montana.",
        canonical_url=f"{BASE_URL}/case-journeys/{journey['slug']}",
        og_title=f"{journey['title']} | Case Journey | Montana Blotter",
        og_description=journey.get('summary') or f"Public case journey for {journey['county']} County, Montana.",
        active_nav='case_journeys',
        name_removal_amount_label=config.NAME_SUPPRESS_AMOUNT_LABEL,
        current_year=datetime.now().year,
    )


@app.route('/missing-persons')
def missing_persons_index():
    conn = get_db()
    homepage_sponsors = _homepage_sponsors_context(conn)
    context = missing_person_public_context(
        conn,
        status_filter=request.args.get('status'),
        q=request.args.get('q'),
        county=request.args.get('county'),
        sort=request.args.get('sort'),
    )
    conn.close()
    return render_template(
        'missing_persons.html',
        active_nav='missing_persons',
        page_title='Montana Missing Persons Database',
        meta_description='Statewide missing-person alerts and recent located updates for Montana communities, with last-seen details and contact guidance.',
        canonical_url=f'{BASE_URL}/missing-persons',
        og_title='Montana Missing Persons Database',
        og_description='Track active missing-person alerts and recently located cases across Montana.',
        homepage_sponsors=homepage_sponsors,
        **context,
        current_year=datetime.now().year,
    )


@app.route('/missing-persons/<slug>')
def missing_person_detail(slug):
    conn = get_db()
    context = missing_person_detail_context(conn, slug)
    conn.close()
    if not context:
        return render_template('404.html'), 404
    person = context['person']
    return render_template(
        'missing_person_detail.html',
        active_nav='missing_persons',
        page_title=person['full_name'],
        meta_description=f"Missing-person record for {person['full_name']} with last-seen details, contact guidance, and Montana public alert context.",
        canonical_url=f"{BASE_URL}{person['public_href']}",
        og_title=f"{person['full_name']} | Montana Missing Persons",
        og_description=person['summary'],
        **context,
        name_removal_amount_label=config.NAME_SUPPRESS_AMOUNT_LABEL,
        current_year=datetime.now().year,
    )




@app.route('/wanted')
def wanted_index():
    has_access = bool(user_has_warrant_access())
    if not has_access:
        return redirect(url_for('bail_bond_ads.wanted_subscribe', next=request.path))
    conn = get_db()
    try:
        offset = max(int(request.args.get('offset') or 0), 0)
    except (TypeError, ValueError):
        offset = 0
    context = warrant_public_context(
        conn,
        status_filter=request.args.get('status'),
        q=request.args.get('q'),
        county=request.args.get('county'),
        sort=request.args.get('sort'),
        offset=offset,
        limit=50,
        has_access=has_access,
        public_preview_limit=5,
    )
    conn.close()
    if not has_access and offset > 0:
        return redirect(url_for('bail_bond_ads.wanted_subscribe', next=request.path))
    return render_template(
        'wanted_index.html',
        active_nav='wanted',
        page_title='Montana Active Warrants',
        meta_description='Search active warrants posted by Montana sheriff offices, with county filters and charge details.',
        canonical_url=f'{BASE_URL}/wanted',
        og_title='Montana Active Warrants',
        og_description='Search active warrants from participating Montana counties.',
        warrant_access=has_access,
        **context,
        current_year=datetime.now().year,
    )


@app.route('/wanted/<slug>')
def wanted_detail(slug):
    if not user_has_warrant_access():
        return redirect(f'/wanted/subscribe?next=/wanted/{slug}')
    conn = get_db()
    context = warrant_detail_context(conn, slug)
    conn.close()
    if not context:
        return render_template('404.html'), 404
    record = context['record']
    attorneys = _pick_attorneys_for_county(record['county'], limit=1)
    return render_template(
        'wanted_detail.html',
        active_nav='wanted',
        page_title=f"{record['person_name']} — Active Warrant",
        meta_description=f"Active warrant record for {record['person_name']} in {record['county']} County, Montana.",
        canonical_url=f"{BASE_URL}{record['public_href']}",
        og_title=f"{record['person_name']} | Montana Active Warrants",
        og_description=record['charges_text'] or f"Active warrant in {record['county']} County, Montana.",
        attorneys=attorneys,
        **context,
        name_removal_amount_label=config.NAME_SUPPRESS_AMOUNT_LABEL,
        current_year=datetime.now().year,
    )


@app.route('/wanted/counties')
def wanted_counties():
    if not user_has_warrant_access():
        return redirect(url_for('bail_bond_ads.wanted_subscribe', next=request.path))
    from services.ingestion.warrants.source_registry import COUNTY_SOURCES
    conn = get_db()
    counts = {
        row['county']: row['cnt']
        for row in conn.execute(
            "SELECT county, COUNT(*) AS cnt FROM warrants WHERE status='active' GROUP BY county"
        ).fetchall()
    }
    conn.close()
    counties = [
        {
            'slug': slug,
            'name': info['county'],
            'active': counts.get(info['county'], 0),
            'has_source': bool(info.get('url')),
        }
        for slug, info in sorted(COUNTY_SOURCES.items(), key=lambda x: x[1]['county'])
    ]
    return render_template(
        'wanted_counties.html',
        active_nav='wanted',
        page_title='Montana Warrant Search by County — All 56 Counties',
        meta_description='Browse active warrants by Montana county. Direct links to all 56 county warrant pages, updated daily.',
        canonical_url=f'{BASE_URL}/wanted/counties',
        og_title='Montana Warrant Search by County',
        og_description='Active warrant records organized by county for all 56 Montana counties.',
        counties=counties,
        total_with_data=sum(1 for c in counties if c['active'] > 0),
        current_year=datetime.now().year,
        warrant_access=user_has_warrant_access(),
    )


@app.route('/wanted/county/<slug>')
def wanted_county(slug):
    if not user_has_warrant_access():
        return redirect(url_for('bail_bond_ads.wanted_subscribe', next=request.path))
    has_access = True
    conn = get_db()
    context = warrant_county_context(conn, slug, has_access=has_access)
    conn.close()
    if not context:
        return render_template('404.html'), 404
    county_name = context['county_name']
    active_count = context['active_count']
    title = f"{county_name} County Active Warrants — Montana"
    meta = (
        f"{active_count} active warrant{'s' if active_count != 1 else ''} posted by {county_name} County, Montana. "
        f"Browse the official warrant list updated daily."
    ) if active_count else (
        f"{county_name} County, Montana warrant lookup. Check active warrants and public safety records."
    )
    return render_template(
        'wanted_county.html',
        active_nav='wanted',
        page_title=title,
        meta_description=meta[:160],
        canonical_url=f"{BASE_URL}/wanted/county/{slug}",
        og_title=title,
        og_description=meta[:200],
        warrant_access=has_access,
        **context,
        current_year=datetime.now().year,
    )


def _send_warrant_clear_notifications(warrant_id: int):
    """Background helper: when a warrant is resolved, email all pending
    warrant_clear_requests that match by warrant_id or (person_name + dob).

    Returns the number of emails queued. Safe to call from any code path
    that flips a warrant to 'cleared'/'resolved' — wraps its own conn.
    """
    if not warrant_id:
        return 0
    conn = get_db()
    warrant = conn.execute(
        'SELECT id, person_name, dob, county, status FROM warrants WHERE id = ?',
        (warrant_id,),
    ).fetchone()
    if not warrant or warrant['status'] not in ('cleared', 'resolved'):
        conn.close()
        return 0

    pending = conn.execute(
        '''
        SELECT id, email, person_name, warrant_id
        FROM warrant_clear_requests
        WHERE status = 'pending'
          AND (warrant_id = ? OR (person_name = ? AND dob = ? AND dob != ''))
        ''',
        (warrant_id, warrant['person_name'], warrant['dob'] or ''),
    ).fetchall()
    if not pending:
        conn.close()
        return 0

    queued = 0
    for req in pending:
        try:
            from services.publishing.morning_briefing import send_email
            send_email(
                req['email'],
                f"Warrant cleared: {warrant['person_name']} ({warrant['county']} County)",
                (
                    f"<p>Montana Blotter warrant-clear notification</p>"
                    f"<p>The warrant for <strong>{warrant['person_name']}</strong> in "
                    f"<strong>{warrant['county']} County</strong> has been marked as "
                    f"<strong>{warrant['status']}</strong> on our records.</p>"
                    f"<p>Verify directly: "
                    f"<a href=\"{BASE_URL}/wanted\">{BASE_URL}/wanted</a></p>"
                    f"<p><small>You are receiving this because you submitted a "
                    f"warrant-clear request. This is a one-time notification; no "
                    f"further email will be sent.</small></p>"
                ),
            )
            conn.execute(
                "UPDATE warrant_clear_requests SET status='notified', notified_at=datetime('now') WHERE id = ?",
                (req['id'],),
            )
            queued += 1
        except Exception as e:
            current_app.logger.warning('warrant_clear email failed: %s', e)
    conn.commit()
    conn.close()
    return queued


@app.route('/wanted/notify-when-cleared', methods=['GET', 'POST'])
def wanted_notify_when_cleared():
    """Register to be emailed when a warrant is cleared.

    Requires warrant access. When the matching warrant moves to 'cleared'
    or 'resolved' status, an email is queued.
    """
    if not user_has_warrant_access():
        return redirect(url_for('bail_bond_ads.wanted_subscribe', next=request.path))
    if request.method == 'POST':
        person_name = (request.form.get('person_name') or '').strip()[:120]
        dob = (request.form.get('dob') or '').strip()[:20]
        county = (request.form.get('county') or '').strip()[:60]
        email = (request.form.get('email') or '').strip()[:160].lower()
        warrant_id = (request.form.get('warrant_id') or '').strip()[:20]
        notes = (request.form.get('notes') or '').strip()[:500]

        errors = []
        if len(person_name) < 2:
            errors.append('Name is required.')
        if '@' not in email or '.' not in email:
            errors.append('Valid email is required.')
        # Best-effort warrant id parse
        wid_int = None
        if warrant_id.isdigit():
            wid_int = int(warrant_id)

        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template(
                'wanted_notify_cleared.html',
                active_nav='wanted',
                page_title='Notify Me When a Warrant is Cleared',
                meta_description=(
                    'Free public service: get an email when a specific Montana '
                    'warrant is marked as cleared or resolved.'
                ),
                canonical_url=f'{BASE_URL}/wanted/notify-when-cleared',
                form_data={
                    'person_name': person_name, 'dob': dob, 'county': county,
                    'email': email, 'warrant_id': warrant_id, 'notes': notes,
                },
                current_year=datetime.now().year,
            )

        # Verify the warrant if id was given
        conn = get_db()
        if wid_int is not None:
            w = conn.execute('SELECT id FROM warrants WHERE id = ?', (wid_int,)).fetchone()
            if not w:
                wid_int = None  # silently drop a bad id rather than reject
        ip = request.headers.get('X-Forwarded-For', '').split(',')[0].strip() or (
            request.remote_addr or ''
        )[:128]
        conn.execute(
            '''
            INSERT INTO warrant_clear_requests
              (warrant_id, person_name, dob, county, email, status, ip_address, notes)
            VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
            ''',
            (wid_int, person_name, dob or None, county or None, email, ip or None, notes or None),
        )
        conn.commit()
        conn.close()
        flash(
            f"You're on the list. We'll email {email} the moment a warrant matching "
            f"{person_name}{' (DOB ' + dob + ')' if dob else ''} is cleared.",
            'success',
        )
        return redirect(url_for('wanted_notify_when_cleared'))

    # GET — empty form, pre-fill from query params
    prefill = {
        'person_name': (request.args.get('name') or '').strip()[:120],
        'dob': (request.args.get('dob') or '').strip()[:20],
        'county': (request.args.get('county') or '').strip()[:60],
        'warrant_id': (request.args.get('warrant_id') or '').strip()[:20],
    }
    return render_template(
        'wanted_notify_cleared.html',
        active_nav='wanted',
        page_title='Notify Me When a Warrant is Cleared',
        meta_description=(
            'Free public service: get an email when a specific Montana '
            'warrant is marked as cleared or resolved.'
        ),
        canonical_url=f'{BASE_URL}/wanted/notify-when-cleared',
        form_data=prefill,
        current_year=datetime.now().year,
    )


@app.route('/crime-wire.json')
def crime_wire_json():
    """JSON feed of the latest ~12 public-safety records for the Crime Wire
    ticker. Mirrors the homepage ticker server-side, as JSON so a future
    JS auto-refresh (or external widget embed) can poll without re-rendering.

    Output shape:
      {"updated_at": "...", "count": N,
       "items": [{"time","incident_label","location","county",
                  "agency_name","case_status","post_id","record_id","href"}, ...]}
    """
    try:
        limit = max(4, min(int(request.args.get('limit', 12)), 50))
    except (TypeError, ValueError):
        limit = 12
    conn = get_db()
    rows = _homepage_recent_records(conn, limit=limit)
    items = []
    for r in rows:
        post_id = r.get('post_id')
        record_id = r.get('id')
        items.append({
            'time': r.get('time') or '',
            'incident_label': r.get('incident_label') or '',
            'location': r.get('location') or '',
            'county': r.get('county') or '',
            'agency_name': r.get('agency_name') or '',
            'mca_section': r.get('mca_section') or '',
            'mca_statute': r.get('mca_statute') or '',
            'nibrs_code': r.get('nibrs_code') or '',
            'nibrs_category': r.get('nibrs_category') or '',
            'normalization_status': r.get('normalization_status') or '',
            'case_status': r.get('case_status') or 'pending',
            'post_id': post_id,
            'record_id': record_id,
            'href': (
                f'/post/{post_id}' if post_id
                else (f'/record/{record_id}' if record_id else '/blotter')
            ),
        })
    payload = {
        'updated_at': datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
        'count': len(items),
        'items': items,
    }
    return Response(
        json.dumps(payload, default=str),
        status=200,
        mimetype='application/json',
        headers={
            'Cache-Control': 'public, max-age=60',
            'Access-Control-Allow-Origin': '*',
        },
    )


@app.route('/feed.xml')
def rss_feed():
    """Atom feed of the 20 most recent daily activity reports."""
    conn = get_db()
    posts = conn.execute("""
        SELECT posts.*, blotters.county AS blotter_county
        FROM posts
        JOIN blotters ON posts.blotter_id = blotters.id
        WHERE COALESCE(posts.audit_status, 'pending') = 'clean'
        ORDER BY posts.incident_date DESC, posts.created_at DESC
        LIMIT 20
    """).fetchall()
    conn.close()

    # Build RFC-3339 timestamps
    def to_rfc3339(date_str, created_at):
        for fmt in ('%m/%d/%y', '%Y-%m-%d'):
            try:
                return datetime.strptime(date_str, fmt).strftime('%Y-%m-%dT00:00:00Z')
            except (ValueError, TypeError):
                pass
        try:
            return datetime.strptime(created_at[:19], '%Y-%m-%d %H:%M:%S').strftime('%Y-%m-%dT%H:%M:%SZ')
        except (ValueError, TypeError):
            pass
        return datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')

    items = []
    for p in posts:
        pub = to_rfc3339(p['incident_date'], p['created_at'])
        summary_snippet = (p['summary'] or '')[:300].replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        title = (p['title'] or 'Daily Activity Report').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        agency = (p['agency_name'] or 'Montana Blotter').replace('&', '&amp;')
        link = f"{BASE_URL}/post/{p['id']}"
        items.append(f"""  <entry>
    <title>{title}</title>
    <link href="{link}"/>
    <id>{link}</id>
    <updated>{pub}</updated>
    <author><name>{agency}</name></author>
    <summary type="text">{summary_snippet}</summary>
  </entry>""")

    updated = to_rfc3339(posts[0]['incident_date'], posts[0]['created_at']) if posts else datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')
    xml = f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Montana Blotter — Daily Activity Reports</title>
  <subtitle>AI-summarized police blotters from Montana law enforcement agencies</subtitle>
  <link href="{BASE_URL}/feed.xml" rel="self"/>
  <link href="{BASE_URL}/"/>
  <id>{BASE_URL}/feed.xml</id>
  <updated>{updated}</updated>
{chr(10).join(items)}
</feed>"""

    return Response(xml, mimetype='application/atom+xml')


def _render_urlset(urls):
    xml_items = []
    for loc, lastmod in urls:
        if lastmod:
            xml_items.append(
                f"<url><loc>{escape(loc)}</loc><lastmod>{lastmod}</lastmod></url>"
            )
        else:
            xml_items.append(f"<url><loc>{escape(loc)}</loc></url>")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + ''.join(xml_items) +
        '</urlset>'
    )
    return Response(xml, mimetype='application/xml')


def _sitemap_static_urls():
    return [
        (f'{BASE_URL}/', None),
        (f'{BASE_URL}/guides', None),
        (f'{BASE_URL}/guides/how-to-find-montana-police-blotters', None),
        (f'{BASE_URL}/guides/yellowstone-county-arrests-jail-roster-and-warrant-guide', None),
        (f'{BASE_URL}/guides/montana-county-guides', None),
        (f'{BASE_URL}/guides/flathead-county-police-blotter-warrant-and-jail-guide', None),
        (f'{BASE_URL}/guides/lewis-and-clark-county-blotter-warrant-and-jail-guide', None),
        (f'{BASE_URL}/guides/how-to-find-montana-warrants', None),
        (f'{BASE_URL}/guides/how-to-find-montana-arrest-records', None),
        (f'{BASE_URL}/guides/how-to-find-montana-jail-rosters', None),
        (f'{BASE_URL}/annual-roundups', None),
        (f'{BASE_URL}/case-journeys', None),
        (f'{BASE_URL}/meetings', None),
        (f'{BASE_URL}/courts', None),
        (f'{BASE_URL}/court-hearings', None),
        (f'{BASE_URL}/court-search', None),
        (f'{BASE_URL}/criminal-cases', None),
        (f'{BASE_URL}/people', None),
        (f'{BASE_URL}/charges', None),
        (f'{BASE_URL}/opinions', None),
        (f'{BASE_URL}/counties', None),
        (f'{BASE_URL}/cities', None),
        (f'{BASE_URL}/patterns', None),
        (f'{BASE_URL}/trends', None),
        (f'{BASE_URL}/arrests', None),
        (f'{BASE_URL}/jail-bookings', None),
        (f'{BASE_URL}/jail-wire', None),
        (f'{BASE_URL}/court-wire', None),
        (f'{BASE_URL}/consumer-protection', None),
        (f'{BASE_URL}/data-sources', None),
        (f'{BASE_URL}/daily-brief', None),
        (f'{BASE_URL}/bail-bonds', None),
        (f'{BASE_URL}/donate', None),
        (f'{BASE_URL}/advertise/bail-bonds', None),
        (f'{BASE_URL}/subscribe', None),
        (f'{BASE_URL}/terms-of-use', None),
        (f'{BASE_URL}/privacy', None),
        (f'{BASE_URL}/sensitive-data', None),
        (f'{BASE_URL}/developers/api', None),
        (f'{BASE_URL}/laws', None),
        (f'{BASE_URL}/alerts', None),
        (f'{BASE_URL}/blog', None),
        (f'{BASE_URL}/warrants', None),
        (f'{BASE_URL}/license-sanctions', None),
        (f'{BASE_URL}/crime-data', None),
        (f'{BASE_URL}/crime-database', None),
        (f'{BASE_URL}/montana-observatory', None),
        (f'{BASE_URL}/pricing', None),
        (f'{BASE_URL}/pro', None),
        (f'{BASE_URL}/business', None),
        (f'{BASE_URL}/referral', None),
        (f'{BASE_URL}/feed.xml', None),
    ]


@app.route('/manifest.json')
def manifest_json():
    manifest_path = os.path.join(current_app.static_folder, 'manifest.json')
    try:
        with open(manifest_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        abort(404)
    response = jsonify(data)
    response.headers['Content-Type'] = 'application/manifest+json'
    response.headers['Cache-Control'] = 'public, max-age=86400'
    return response


@app.route('/offline')
def offline_page():
    return render_template('offline.html',
        page_title='Offline',
        meta_description='You are offline.',
        canonical_url=None,
    ), 200


@app.route('/sw.js')
def service_worker():
    response = send_from_directory(app.static_folder, 'sw.js')
    response.headers['Content-Type'] = 'application/javascript'
    response.headers['Service-Worker-Allowed'] = '/'
    response.headers['Cache-Control'] = 'no-cache'
    return response


# ---------------------------------------------------------------------------
# Admin PWA manifest + service worker
# ---------------------------------------------------------------------------
# The public site already serves /sw.js (with push handlers) and /manifest.json.
# The admin shell gets its own PWA install surface: a dedicated manifest at
# /manifest.webmanifest and a dedicated SW at /admin-sw.js scoped to /admin/.
# Keeping these on separate URLs means the public SW (with its push handlers)
# is untouched, and the admin SW only ever sees /admin/* requests.

@app.route('/manifest.webmanifest')
def admin_manifest():
    response = send_from_directory(app.static_folder, 'manifest.webmanifest')
    response.headers['Content-Type'] = 'application/manifest+json'
    response.headers['Cache-Control'] = 'public, max-age=3600'
    return response


@app.route('/admin-sw.js')
def admin_service_worker():
    response = send_from_directory(app.static_folder, 'admin-sw.js')
    response.headers['Content-Type'] = 'application/javascript'
    response.headers['Service-Worker-Allowed'] = '/'
    response.headers['Cache-Control'] = 'no-cache'
    return response


@app.route('/robots.txt')
def robots_txt():
    body = "\n".join([
        "User-agent: *",
        "Allow: /",
        "Disallow: /admin/",
        "Disallow: /login",
        "Disallow: /register",
        "User-agent: GPTBot",
        "Disallow: /login",
        "Disallow: /register",
        "Disallow: /admin/",
        f"Sitemap: {BASE_URL}/sitemap.xml",
        "",
    ])
    return Response(body, mimetype='text/plain')


@app.route('/sitemap.xml')
def sitemap_index():
    """Sitemap index for public archive sections."""
    conn = get_db()
    post_lastmod_row = conn.execute(
        "SELECT MAX(created_at) AS lastmod FROM posts WHERE COALESCE(audit_status, 'pending') = 'clean'"
    ).fetchone()
    record_lastmod_row = conn.execute(
        """
        SELECT MAX(records.created_at) AS lastmod
        FROM records
        JOIN posts ON posts.blotter_id = records.blotter_id
        WHERE COALESCE(posts.audit_status, 'pending') = 'clean'
        """
    ).fetchone()
    record_count_row = conn.execute(
        """
        SELECT COUNT(*) AS count
        FROM records
        JOIN posts ON posts.blotter_id = records.blotter_id
        WHERE COALESCE(posts.audit_status, 'pending') = 'clean'
        """
    ).fetchone()
    journey_lastmod_row = conn.execute(
        'SELECT MAX(COALESCE(updated_at, created_at)) AS lastmod FROM case_journeys WHERE is_published = 1'
    ).fetchone()
    blog_lastmod_row = conn.execute(
        'SELECT MAX(COALESCE(updated_at, created_at)) AS lastmod FROM blog_posts WHERE published = 1'
    ).fetchone()
    charges_lastmod_row = conn.execute(
        'SELECT MAX(COALESCE(updated_at, created_at)) AS lastmod FROM charge_explainers WHERE published = 1'
    ).fetchone()
    journey_count_row = conn.execute(
        'SELECT COUNT(*) AS count FROM case_journeys WHERE is_published = 1'
    ).fetchone()
    charge_count_row = conn.execute(
        'SELECT COUNT(*) AS count FROM charge_explainers WHERE published = 1'
    ).fetchone()
    booking_lastmod_row = conn.execute(
        'SELECT MAX(COALESCE(last_seen_at, first_seen_at, created_at)) AS lastmod FROM jail_bookings WHERE person_name IS NOT NULL AND person_name != \'\''
    ).fetchone()
    booking_count_row = conn.execute(
        "SELECT COUNT(*) AS count FROM jail_bookings WHERE person_name IS NOT NULL AND person_name != ''"
    ).fetchone()
    so_lastmod_row = conn.execute(
        'SELECT MAX(COALESCE(updated_at, last_seen_at, first_seen_at)) AS lastmod FROM sex_offenders WHERE status = \'active\''
    ).fetchone()
    conn.close()

    record_sitemap_pages = max(1, ((record_count_row['count'] or 0) + SITEMAP_URL_LIMIT - 1) // SITEMAP_URL_LIMIT)
    booking_sitemap_pages = max(1, ((booking_count_row['count'] or 0) + SITEMAP_URL_LIMIT - 1) // SITEMAP_URL_LIMIT)
    record_sections = [
        ('records' if page == 1 else f'records-{page}', _iso_lastmod(record_lastmod_row['lastmod']) if record_lastmod_row else None)
        for page in range(1, record_sitemap_pages + 1)
    ]
    booking_sections = [
        ('bookings' if page == 1 else f'bookings-{page}', _iso_lastmod(booking_lastmod_row['lastmod']) if booking_lastmod_row else None)
        for page in range(1, booking_sitemap_pages + 1)
    ]

    sections = [
        ('static', None),
        ('locations', None),
        ('patterns', None),
        ('posts', _iso_lastmod(post_lastmod_row['lastmod']) if post_lastmod_row else None),
    ]
    # Only list a section in the index when it has published URLs; an empty
    # urlset is valid XML but wastes crawl budget and signals broken content.
    if journey_count_row and journey_count_row['count']:
        sections.append(('case-journeys', _iso_lastmod(journey_lastmod_row['lastmod']) if journey_lastmod_row else None))
    sections.extend(record_sections)
    sections.append(('blog', _iso_lastmod(blog_lastmod_row['lastmod']) if blog_lastmod_row else None))
    if charge_count_row and charge_count_row['count']:
        sections.append(('charges', _iso_lastmod(charges_lastmod_row['lastmod']) if charges_lastmod_row else None))
    sections.extend([
        ('license-sanctions', None),
        *booking_sections,
        ('images', None),
        ('sex-offenders', _iso_lastmod(so_lastmod_row['lastmod']) if so_lastmod_row else None),
        ('criminal-cases', None),
    ])
    items = []
    for name, lastmod in sections:
        loc = f'{BASE_URL}/sitemap-{name}.xml'
        if lastmod:
            items.append(f"<sitemap><loc>{escape(loc)}</loc><lastmod>{lastmod}</lastmod></sitemap>")
        else:
            items.append(f"<sitemap><loc>{escape(loc)}</loc></sitemap>")

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + ''.join(items) +
        '</sitemapindex>'
    )
    return Response(xml, mimetype='application/xml')


@app.route('/sitemap-static.xml')
def sitemap_static():
    return _render_urlset(_sitemap_static_urls())


@app.route('/sitemap-locations.xml')
def sitemap_locations():
    urls = []
    for county in COUNTY_DATA.values():
        urls.append((f"{BASE_URL}/county/{county['slug']}", None))
    for county_name in _all_bail_counties():
        urls.append((f"{BASE_URL}/bail-bonds/{_slugify_key(county_name)}", None))
    for city in CITY_DATA.values():
        urls.append((f"{BASE_URL}/city/{city['slug']}", None))
    for county in COUNTY_DATA.values():
        urls.append((f"{BASE_URL}/warrants/{county['slug']}", None))
    return _render_urlset(urls)


@app.route('/sitemap-posts.xml')
def sitemap_posts():
    conn = get_db()
    rows = conn.execute(
        "SELECT id, seo_slug, created_at FROM posts WHERE COALESCE(audit_status, 'pending') = 'clean' ORDER BY created_at DESC"
    ).fetchall()
    conn.close()
    urls = [
        (f"{BASE_URL}/post/{row['seo_slug'] or row['id']}", _iso_lastmod(row['created_at']))
        for row in rows
    ]
    return _render_urlset(urls)


def _sitemap_records_page(page):
    if page < 1:
        abort(404)
    conn = get_db()
    rows = conn.execute(
        """
        SELECT records.id, records.created_at
        FROM records
        JOIN posts ON posts.blotter_id = records.blotter_id
        WHERE COALESCE(posts.audit_status, 'pending') = 'clean'
        ORDER BY records.created_at DESC
        LIMIT ? OFFSET ?
        """,
        (SITEMAP_URL_LIMIT, (page - 1) * SITEMAP_URL_LIMIT),
    ).fetchall()
    conn.close()
    if page > 1 and not rows:
        abort(404)
    urls = [(f"{BASE_URL}/record/{row['id']}", _iso_lastmod(row['created_at'])) for row in rows]
    return _render_urlset(urls)


@app.route('/sitemap-records.xml')
def sitemap_records():
    return _sitemap_records_page(1)


@app.route('/sitemap-records-<int:page>.xml')
def sitemap_records_shard(page):
    return _sitemap_records_page(page)


def _sitemap_bookings_page(page):
    if page < 1:
        abort(404)
    conn = get_db()
    rows = conn.execute(
        """
        SELECT id, COALESCE(last_seen_at, first_seen_at, created_at) AS updated_at
        FROM jail_bookings
        WHERE person_name IS NOT NULL AND person_name != ''
        ORDER BY COALESCE(last_seen_at, first_seen_at, created_at) DESC
        LIMIT ? OFFSET ?
        """,
        (SITEMAP_URL_LIMIT, (page - 1) * SITEMAP_URL_LIMIT),
    ).fetchall()
    conn.close()
    if page > 1 and not rows:
        abort(404)
    urls = [(f"{BASE_URL}/booking/{row['id']}", _iso_lastmod(row['updated_at'])) for row in rows]
    return _render_urlset(urls)


@app.route('/sitemap-bookings.xml')
def sitemap_bookings():
    return _sitemap_bookings_page(1)


@app.route('/sitemap-bookings-<int:page>.xml')
def sitemap_bookings_shard(page):
    return _sitemap_bookings_page(page)


@app.route('/sitemap-images.xml')
def sitemap_images():
    """Image sitemap for booking photos that are actually stored.

    Each entry points at the booking page that displays the image, with the
    photo URL in the Google image extension.
    """
    conn = get_db()
    try:
        rows = conn.execute(
            '''
            SELECT jb.id, p.sha256
            FROM jail_bookings jb
            JOIN jail_booking_photos p ON p.booking_id = jb.id
            WHERE jb.person_name IS NOT NULL AND jb.person_name != ''
            ORDER BY jb.id DESC
            LIMIT ?
            ''',
            (SITEMAP_URL_LIMIT,),
        ).fetchall()
    finally:
        conn.close()
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"',
        ' xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">',
    ]
    for row in rows:
        page = escape(f"{BASE_URL}/booking/{row['id']}")
        image = escape(
            f"{BASE_URL}/booking/{row['id']}/photo/{row['sha256']}.jpg"
        )
        parts.append('<url>')
        parts.append(f'<loc>{page}</loc>')
        parts.append('<image:image>')
        parts.append(f'<image:loc>{image}</image:loc>')
        parts.append('<image:title>Jail booking photo</image:title>')
        parts.append('</image:image>')
        parts.append('</url>')
    parts.append('</urlset>')
    return Response(''.join(parts), mimetype='application/xml')


@app.route('/sitemap-case-journeys.xml')
def sitemap_case_journeys():
    conn = get_db()
    rows = conn.execute(
        'SELECT slug, COALESCE(updated_at, created_at) AS updated_at FROM case_journeys WHERE is_published = 1 ORDER BY COALESCE(updated_at, created_at) DESC'
    ).fetchall()
    conn.close()
    urls = [(f"{BASE_URL}/case-journeys/{row['slug']}", _iso_lastmod(row['updated_at'])) for row in rows]
    return _render_urlset(urls)


@app.route('/sitemap-patterns.xml')
def sitemap_patterns():
    conn = get_db()
    urls = []
    for pattern in PATTERN_DEFINITIONS.values():
        urls.append((f"{BASE_URL}/patterns/{pattern['slug']}", None))
        clause, params = _pattern_clause(pattern['slug'], 'records')
        rows = conn.execute(
            f'''
            SELECT records.county, COUNT(*) AS count
            FROM records
            WHERE {clause}
              AND records.county IS NOT NULL
              AND records.county != ''
            GROUP BY records.county
            ORDER BY count DESC, records.county ASC
            ''',
            params,
        ).fetchall()
        for row in rows:
            county_slug = _county_slug_for_name(row['county'])
            if county_slug:
                urls.append((f"{BASE_URL}/patterns/{pattern['slug']}/{county_slug}", None))
    conn.close()
    return _render_urlset(urls)


@app.route('/sitemap-blog.xml')
def sitemap_blog():
    conn = get_db()
    rows = conn.execute(
        'SELECT slug, COALESCE(updated_at, created_at) AS updated_at FROM blog_posts WHERE published = 1 ORDER BY COALESCE(updated_at, created_at) DESC'
    ).fetchall()
    conn.close()
    urls = [(f"{BASE_URL}/blog/{row['slug']}", _iso_lastmod(row['updated_at'])) for row in rows]
    return _render_urlset(urls)


@app.route('/sitemap-charges.xml')
def sitemap_charges():
    conn = get_db()
    rows = conn.execute(
        'SELECT slug, COALESCE(updated_at, created_at) AS updated_at FROM charge_explainers WHERE published = 1 ORDER BY view_count DESC, updated_at DESC'
    ).fetchall()
    conn.close()
    urls = [(f"{BASE_URL}/laws/charge/{row['slug']}", _iso_lastmod(row['updated_at'])) for row in rows]
    return _render_urlset(urls)


@app.route('/sitemap-license-sanctions.xml')
def sitemap_license_sanctions():
    conn = get_db()
    rows = conn.execute(
        f"""
        SELECT name_slug, MAX(COALESCE(updated_at, created_at)) AS updated_at
        FROM license_sanctions
        WHERE is_active = 1
          AND {license_public_ready_condition()}
        GROUP BY name_slug
        """
    ).fetchall()
    conn.close()
    urls = []
    for row in rows:
        if row['name_slug']:
            urls.append((f"{BASE_URL}/license-sanctions/{row['name_slug']}", _iso_lastmod(row['updated_at'])))
    return _render_urlset(urls)


@app.route('/sitemap-sex-offenders.xml')
def sitemap_sex_offenders():
    conn = get_db()
    rows = conn.execute(
        "SELECT address_county, MAX(COALESCE(updated_at, last_seen_at, first_seen_at)) AS updated_at FROM sex_offenders WHERE status = 'active' GROUP BY address_county"
    ).fetchall()
    conn.close()
    urls = []
    for row in rows:
        county_slug = row['address_county'].lower().replace(' ', '-') if row['address_county'] else ''
        if county_slug:
            urls.append((f"{BASE_URL}/sex-offender-updates/{county_slug}", _iso_lastmod(row['updated_at'])))
    urls.append((f"{BASE_URL}/sex-offender-updates", None))
    urls.append((f"{BASE_URL}/sex-offender-alerts", None))
    return _render_urlset(urls)


@app.route('/sitemap-criminal-cases.xml')
def sitemap_criminal_cases():
    conn = get_db()
    rows = conn.execute(
        '''
        SELECT slug, COALESCE(outcome_scraped_at, updated_at) AS lastmod
        FROM court_cases
        WHERE is_criminal = 1
          AND slug IS NOT NULL
          AND slug != ''
        ORDER BY lastmod DESC
        LIMIT 5000
        '''
    ).fetchall()
    conn.close()
    urls = [(f"{BASE_URL}/court-case/{row['slug']}", _iso_lastmod(row['lastmod'])) for row in rows]
    return _render_urlset(urls)


@app.route('/sex-offender-updates')
def sex_offender_updates():
    """Paginated list of registry changes — new registrations, address changes, removals."""
    county_filter = request.args.get('county', '').strip().upper()
    type_filter = request.args.get('type', '').strip()
    page = max(1, request.args.get('page', 1, type=int))
    per_page = 50

    conn = get_db()
    counties = [r['address_county'] for r in conn.execute(
        "SELECT DISTINCT address_county FROM sex_offenders WHERE address_county IS NOT NULL AND address_county != '' ORDER BY address_county"
    ).fetchall()]
    change_types = [r['change_type'] for r in conn.execute(
        'SELECT DISTINCT change_type FROM sex_offender_changes ORDER BY change_type'
    ).fetchall()]

    where = []
    params = []
    if county_filter:
        where.append('so.address_county = ?')
        params.append(county_filter)
    if type_filter:
        where.append('soc.change_type = ?')
        params.append(type_filter)
    where_sql = ('WHERE ' + ' AND '.join(where)) if where else ''

    base_sql = f'''
        FROM sex_offender_changes soc
        JOIN sex_offenders so ON soc.offender_id = so.id
        {where_sql}
    '''
    total = conn.execute(f'SELECT COUNT(*) {base_sql}', params).fetchone()[0]
    rows = conn.execute(
        f'''SELECT soc.change_type, soc.change_note, soc.created_at,
                   so.full_name, so.offender_type, so.address_county
            {base_sql}
            ORDER BY soc.created_at DESC
            LIMIT ? OFFSET ?''',
        params + [per_page, (page - 1) * per_page],
    ).fetchall()
    conn.close()

    pages = max(1, (total + per_page - 1) // per_page)
    return render_template('sex_offender_updates.html',
                           rows=rows, counties=counties, change_types=change_types,
                           county_filter=county_filter, type_filter=type_filter,
                           page=page, pages=pages, total=total,
                           active_nav='sex_offender_updates',
                           current_year=datetime.now().year)


@app.route('/sex-offender-updates/<county_slug>')
def sex_offender_county(county_slug):
    """Per-county registrant listing with Leaflet map."""
    county = county_slug.upper().replace('-', ' ')
    conn = get_db()
    offenders = conn.execute(
        """SELECT full_name, offender_type, address_street, address_city,
                  tier, risk_level, offense_description, lat, lon
           FROM sex_offenders
           WHERE status = 'active' AND UPPER(address_county) = ?
           ORDER BY full_name""",
        (county,),
    ).fetchall()
    cities = sorted({o['address_city'] for o in offenders if o['address_city']})
    conn.close()
    return render_template('sex_offender_county.html',
                           county=county.title(), offenders=offenders, cities=cities,
                           active_nav='sex_offender_updates',
                           current_year=datetime.now().year)


@app.route('/api/push/vapid-public-key')
def push_vapid_public_key():
    return jsonify({"publicKey": config.VAPID_PUBLIC_KEY})


@app.route('/api/push/subscribe', methods=['POST'])
def push_subscribe():
    data = request.get_json(silent=True) or {}
    endpoint = (data.get('endpoint') or '').strip()
    p256dh = (data.get('p256dh') or '').strip()
    auth = (data.get('auth') or '').strip()
    county_filter = (data.get('county') or '').strip().lower()
    if not endpoint or not p256dh or not auth:
        return jsonify({"error": "endpoint, p256dh and auth are required"}), 400
    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO push_subscriptions (endpoint, p256dh, auth, county_filter, active)
            VALUES (?, ?, ?, ?, 1)
            ON CONFLICT(endpoint) DO UPDATE SET
                p256dh = excluded.p256dh,
                auth = excluded.auth,
                county_filter = excluded.county_filter,
                active = 1
            """,
            (endpoint, p256dh, auth, county_filter),
        )
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True}), 201


@app.route('/api/push/unsubscribe', methods=['POST'])
def push_unsubscribe():
    data = request.get_json(silent=True) or {}
    endpoint = (data.get('endpoint') or '').strip()
    if not endpoint:
        return jsonify({"error": "endpoint required"}), 400
    conn = get_db()
    try:
        conn.execute("UPDATE push_subscriptions SET active = 0 WHERE endpoint = ?", (endpoint,))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.route('/api/sex-offenders/geojson')
def sex_offenders_geojson():
    """GeoJSON endpoint for the county map — used by Leaflet."""
    county = request.args.get('county', '').strip().upper().replace('-', ' ')
    conn = get_db()
    where = "WHERE status = 'active' AND lat IS NOT NULL AND lon IS NOT NULL"
    params = []
    if county:
        where += ' AND UPPER(address_county) = ?'
        params.append(county)
    rows = conn.execute(
        f'''SELECT full_name, offender_type, address_street, address_city,
                   tier, risk_level, offense_description, lat, lon
            FROM sex_offenders {where}''',
        params,
    ).fetchall()
    conn.close()
    features = []
    for r in rows:
        addr = ', '.join(filter(None, [r['address_street'], r['address_city'], 'MT']))
        features.append({
            'type': 'Feature',
            'geometry': {'type': 'Point', 'coordinates': [r['lon'], r['lat']]},
            'properties': {
                'name': r['full_name'] or '—',
                'address': addr,
                'offender_type': r['offender_type'] or '—',
                'tier': r['tier'] or '—',
                'risk_level': r['risk_level'] or '—',
                'offense': r['offense_description'] or '',
            },
        })
    import json as _json
    return app.response_class(
        _json.dumps({'type': 'FeatureCollection', 'features': features}),
        mimetype='application/json',
    )


@app.route('/arrests')
def arrests():
    """Arrest log — blotter records + live jail bookings combined."""
    county = request.args.get('county', '')
    search_query = request.args.get('q', '')
    page = max(1, request.args.get('page', 1, type=int))
    per_page = 25

    conn = get_db()

    # Unified source: blotter records containing "arrest" + active/recent jail bookings
    union_sql = """
        SELECT
            r.id,
            r.date,
            r.county,
            LOWER(REPLACE(COALESCE(r.county, ''), ' ', '-')) AS county_slug,
            COALESCE(r.incident_type, r.incident, 'Arrest') AS title,
            COALESCE(r.details, '') AS details,
            COALESCE(r.location, '') AS location,
            'record' AS source_type,
            r.id AS link_id,
            r.created_at AS sort_key
        FROM records r
        WHERE (LOWER(COALESCE(r.details, ''))       LIKE '%arrest%'
            OR LOWER(COALESCE(r.incident_type, '')) LIKE '%arrest%'
            OR LOWER(COALESCE(r.incident, ''))      LIKE '%arrest%')

        UNION ALL

        SELECT
            b.id,
            COALESCE(DATE(b.booking_at), DATE(b.first_seen_at)) AS date,
            b.county_name AS county,
            b.county_slug,
            b.person_name AS title,
            COALESCE(b.charges_summary, '') AS details,
            b.facility_name AS location,
            'booking' AS source_type,
            b.id AS link_id,
            b.first_seen_at AS sort_key
        FROM jail_bookings b
        WHERE b.is_current = 1
           OR b.first_seen_at > datetime('now', '-30 days')
    """

    where_clauses = []
    params = []

    if county:
        where_clauses.append("county = ?")
        params.append(county)
    if search_query:
        st = f'%{search_query}%'
        where_clauses.append("(title LIKE ? OR details LIKE ? OR location LIKE ?)")
        params.extend([st, st, st])

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    total = conn.execute(
        f"SELECT COUNT(*) FROM ({union_sql}) {where_sql}", params
    ).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)

    rows = conn.execute(
        f"SELECT * FROM ({union_sql}) {where_sql} ORDER BY sort_key DESC LIMIT ? OFFSET ?",
        params + [per_page, (page - 1) * per_page]
    ).fetchall()

    counties = [r[0] for r in conn.execute("""
        SELECT DISTINCT county FROM (
            SELECT county FROM records
            UNION
            SELECT county_name AS county FROM jail_bookings
        ) ORDER BY county
    """).fetchall()]

    attorneys = _pick_attorneys_for_county(county, limit=2) if county else []

    conn.close()
    return render_template('arrests.html',
                           records=rows, total=total,
                           total_pages=total_pages, page=page,
                           counties=counties, county=county,
                           q=search_query,
                           attorneys=attorneys,
                           current_year=datetime.now().year)


@app.route('/crashes')
def crashes():
    """MHP CAD crash/incident log, with DUI and county/type filters."""
    conn = get_db()
    county = request.args.get('county', '').strip()
    incident_type = request.args.get('type', '').strip()
    q = request.args.get('q', '').strip()
    dui = request.args.get('dui', '') in ('1', 'true', 'yes')
    page = max(1, request.args.get('page', 1, type=int))
    per_page = 50
    if incident_type not in ('crash', 'complaint'):
        incident_type = ''

    where = ["source = 'mhp_cad'"]
    params: list[str] = []
    if county:
        where.append("county = ?")
        params.append(county)
    if incident_type:
        where.append("incident_type = ?")
        params.append(incident_type)
    if dui:
        where.append("dui = 1")
    if q:
        like = f"%{q}%"
        where.append(
            "(title LIKE ? OR description LIKE ? OR location LIKE ? OR highway LIKE ? OR county LIKE ?)"
        )
        params.extend([like] * 5)
    where_sql = "WHERE " + " AND ".join(where)

    total = conn.execute(
        f"SELECT COUNT(*) FROM crash_incidents {where_sql}", params
    ).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)

    rows = conn.execute(
        f"SELECT * FROM crash_incidents {where_sql} "
        "ORDER BY occurred_at DESC, id DESC LIMIT ? OFFSET ?",
        params + [per_page, (page - 1) * per_page],
    ).fetchall()

    counties = [
        r[0]
        for r in conn.execute(
            """
            SELECT DISTINCT county FROM crash_incidents
            WHERE source = 'mhp_cad' AND county IS NOT NULL AND county != ''
            ORDER BY county
            """
        )
    ]
    types = [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT incident_type FROM crash_incidents "
            "WHERE source = 'mhp_cad' ORDER BY incident_type"
        )
    ]
    stats_row = conn.execute(
        """
        SELECT COUNT(*) AS total,
               COALESCE(SUM(dui), 0) AS dui,
               COALESCE(SUM(severity IN ('fatal', 'serious')), 0) AS serious,
               MAX(occurred_at) AS latest
        FROM crash_incidents
        WHERE source = 'mhp_cad'
        """
    ).fetchone()
    conn.close()

    return render_template(
        'crashes.html',
        records=[dict(r) for r in rows],
        total=total,
        total_pages=total_pages,
        page=page,
        per_page=per_page,
        counties=counties,
        types=types,
        county=county,
        incident_type=incident_type,
        q=q,
        dui=dui,
        stats=dict(stats_row) if stats_row else None,
    )


def _mhp_records_payload(conn: sqlite3.Connection) -> dict:
    """Aggregate CAD crash/incident data for the MHP records page.

    The CAD historical view is a 30-day operational log, not a crash-report
    archive.  This helper intentionally separates fatal/serious incident flags
    from DUI disposition codes and returns an empty payload if the table or a
    CAD column is missing, so the public page never 500s on an older DB.
    """
    empty = {
        "available": False,
        "total": 0,
        "fatal": 0,
        "serious": 0,
        "dui": 0,
        "latest": None,
        "fatal_rows": [],
        "dui_rows": [],
    }
    try:
        base = "FROM crash_incidents WHERE source = 'mhp_cad'"
        total = conn.execute(f"SELECT COUNT(*) {base}").fetchone()[0]
        fatal = conn.execute(
            f"SELECT COUNT(*) {base} AND severity = 'fatal'"
        ).fetchone()[0]
        serious = conn.execute(
            f"SELECT COUNT(*) {base} AND severity = 'serious'"
        ).fetchone()[0]
        dui = conn.execute(
            f"SELECT COUNT(*) {base} AND COALESCE(dui, 0) = 1"
        ).fetchone()[0]
        latest = conn.execute(
            f"SELECT MAX(occurred_at) {base}"
        ).fetchone()[0]
        fatal_rows = [
            dict(r) for r in conn.execute(
                f"""
                SELECT id, external_id, title, incident_type, severity, occurred_at,
                       county, highway, mile_marker, location, cross_street, dui, cad_codes, source_url
                {base} AND severity = 'fatal'
                ORDER BY occurred_at DESC, id DESC LIMIT 50
                """
            )
        ]
        dui_rows = [
            dict(r) for r in conn.execute(
                f"""
                SELECT id, external_id, title, incident_type, severity, occurred_at,
                       county, highway, mile_marker, location, cross_street, dui, cad_codes, source_url
                {base} AND COALESCE(dui, 0) = 1
                ORDER BY occurred_at DESC, id DESC LIMIT 50
                """
            )
        ]
        return {
            "available": True,
            "total": total,
            "fatal": fatal,
            "serious": serious,
            "dui": dui,
            "latest": latest,
            "fatal_rows": fatal_rows,
            "dui_rows": dui_rows,
        }
    except sqlite3.OperationalError:
        return empty


@app.route('/mhp-records')
def mhp_records():
    """MHP crash/fatality records hub: CAD incidents, fatality flags, and the
    official confidential crash-request process."""
    conn = get_db()
    try:
        data = _mhp_records_payload(conn)
    finally:
        conn.close()
    return render_template('mhp_records.html', mhp=data)


@app.route('/fwp-violations')
def fwp_violations():
    """Dedicated FWP violations log."""
    county = request.args.get('county', '')
    search_query = request.args.get('q', '')
    page = max(1, request.args.get('page', 1, type=int))
    per_page = 25

    conn = get_db()

    fwp_filter = "records.officer = 'MT FWP'"

    sql = f"""
        SELECT records.*,
               COALESCE(blotters.filename, '') AS filename
        FROM records
        LEFT JOIN blotters ON records.blotter_id = blotters.id
        WHERE {fwp_filter}
    """
    params = []

    if county:
        sql += " AND records.county = ?"
        params.append(county)
    if search_query:
        st = f'%{search_query}%'
        sql += " AND (records.incident_type LIKE ? OR records.details LIKE ? OR records.location LIKE ?)"
        params.extend([st, st, st])

    total = conn.execute(
        sql.replace("SELECT records.*,\n               COALESCE(blotters.filename, '') AS filename", "SELECT COUNT(*)"),
        params).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)

    sql += " ORDER BY records.created_at DESC LIMIT ? OFFSET ?"
    params.extend([per_page, (page - 1) * per_page])
    records = conn.execute(sql, params).fetchall()

    counties = [r['county'] for r in conn.execute(
        "SELECT DISTINCT county FROM records WHERE officer = 'MT FWP' ORDER BY county").fetchall()]

    conn.close()
    return render_template('fwp_violations.html',
                           records=records, total=total,
                           total_pages=total_pages, page=page,
                           counties=counties, county=county,
                           q=search_query,
                           current_year=datetime.now().year)

@app.route('/comments', methods=['POST'])
def create_public_comment():
    public_user = _get_public_user()
    content_type = (request.form.get('content_type') or '').strip()
    content_id = str(request.form.get('content_id') or '').strip()
    next_url = _safe_next_url(request.form.get('next') or request.referrer, fallback='/')

    if not public_user:
        flash('Create an account or log in to comment.', 'error')
        return redirect(url_for('auth.public_login', next=next_url))

    body = (request.form.get('body') or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    if len(body) < 3:
        flash('Comments must be at least 3 characters long.', 'error')
        return redirect(next_url)
    if len(body) > 5000:
        flash('Comments must be 5,000 characters or fewer.', 'error')
        return redirect(next_url)

    conn = get_db()
    if not _public_comment_target_exists(conn, content_type, content_id):
        conn.close()
        flash('That comment target is no longer available.', 'error')
        return redirect(next_url)

    conn.execute(
        '''
        INSERT INTO public_comments (public_user_id, content_type, content_id, body, status, updated_at)
        VALUES (?, ?, ?, ?, 'pending', datetime('now'))
        ''',
        (public_user.id, content_type, content_id, body),
    )
    conn.commit()
    conn.close()
    flash('Comment submitted for review.', 'success')
    return redirect(next_url)


@app.route('/subscribe', methods=['GET', 'POST'])
def subscribe():
    """Public email digest subscription."""
    import secrets

    conn = get_db()
    _ensure_subscriber_schema(conn)
    all_counties = [r['county'] for r in conn.execute(
        'SELECT DISTINCT county FROM posts ORDER BY county').fetchall()]
    source = (request.values.get('source') or '').strip()[:80]
    source = source or 'subscribe_page'

    if request.method == 'POST':
        # reCAPTCHA v3 verification
        recaptcha_token = request.form.get('g-recaptcha-response', '')
        if not verify_recaptcha(recaptcha_token, action='subscribe'):
            conn.close()
            return render_template('subscribe.html', counties=all_counties,
                                   source=source,
                                   error='Security verification failed. Please try again.',
                                   current_year=datetime.now().year)

        email = request.form.get('email', '').strip().lower()
        selected = request.form.getlist('counties')  # empty list = all counties
        _record_subscribe_event('form_submit', source=source, page_path=request.path, email=email)

        if not email or '@' not in email:
            _record_subscribe_event('invalid_email', source=source, page_path=request.path, email=email)
            conn.close()
            return render_template('subscribe.html', counties=all_counties,
                                   source=source,
                                   error='Please enter a valid email address.',
                                   current_year=datetime.now().year)

        counties_str = ','.join(dict.fromkeys(
            part.strip() for part in selected if part and part.strip()
        ))

        # Close any read snapshot left over from the county list before writing,
        # then retry transient lock contention from cron writers.
        try:
            conn.commit()
        except sqlite3.Error:
            pass

        # Resend flow: keep the existing counties and issue a fresh token.
        if request.form.get('resend') == '1':
            try:
                existing = conn.execute(
                    'SELECT id, active, counties FROM subscribers WHERE email = ?',
                    (email,),
                ).fetchone()
                if existing is not None and not existing['active']:
                    confirm_token = secrets.token_urlsafe(32)
                    conn.execute(
                        'UPDATE subscribers SET confirm_token = ?, '
                        "updated_at = datetime('now') WHERE id = ?",
                        (confirm_token, existing['id']),
                    )
                    sent = _send_subscription_confirmation(
                        conn, email,
                        [part.strip() for part in (existing['counties'] or '').split(',') if part.strip()],
                        confirm_token, source=source, user_id=None,
                    )
                    _record_subscribe_event('subscribe_pending', source=source,
                                           page_path=request.path, email=email, conn=conn)
                    conn.commit()
                    conn.close()
                    return render_template('subscribe.html', counties=all_counties,
                                           source=source, pending=True, email=email,
                                           send_error=not sent,
                                           current_year=datetime.now().year)
                if existing is not None and existing['active']:
                    conn.close()
                    return render_template('subscribe.html', counties=all_counties,
                                           source=source, success=True, email=email,
                                           updated=True, current_year=datetime.now().year)
                # No row (or invalid) — fall through to a normal signup.
            except sqlite3.Error:
                pass

        try:
            existing = conn.execute(
                'SELECT id, active FROM subscribers WHERE email = ?',
                (email,),
            ).fetchone()
            if existing is not None and existing['active']:
                # Already confirmed: update preferences and keep the subscription.
                conn.execute(
                    '''UPDATE subscribers
                          SET counties = ?, active = 1, source = ?,
                              updated_at = datetime('now')
                        WHERE id = ?''',
                    (counties_str, source[:80], existing['id']),
                )
                _record_subscribe_event('subscribe_update', source=source,
                                       page_path=request.path, email=email, conn=conn)
                conn.commit()
                conn.close()
                return render_template('subscribe.html', counties=all_counties,
                                       source=source, success=True, email=email,
                                       updated=True, current_year=datetime.now().year)

            # New or unsubscribed: create a pending row and email a confirmation.
            result = _start_digest_subscription(
                conn, email, selected, source=source, user_id=None, send_confirmation=True,
            )
            _record_subscribe_event('subscribe_pending', source=source,
                                   page_path=request.path, email=email, conn=conn)
            conn.commit()
            conn.close()
            return render_template('subscribe.html', counties=all_counties,
                                   source=source, pending=True, email=email,
                                   send_error=not result['sent'],
                                   current_year=datetime.now().year)
        except sqlite3.IntegrityError:
            # A concurrent signup won the race; re-read and treat it as existing.
            try:
                existing = conn.execute(
                    'SELECT id, active FROM subscribers WHERE email = ?',
                    (email,),
                ).fetchone()
                if existing is not None and existing['active']:
                    conn.execute(
                        '''UPDATE subscribers
                              SET counties = ?, active = 1, source = ?,
                                  updated_at = datetime('now')
                            WHERE id = ?''',
                        (counties_str, source[:80], existing['id']),
                    )
                    _record_subscribe_event('subscribe_update', source=source,
                                           page_path=request.path, email=email, conn=conn)
                    conn.commit()
                    conn.close()
                    return render_template('subscribe.html', counties=all_counties,
                                           source=source, success=True, email=email,
                                           updated=True, current_year=datetime.now().year)
                result = _start_digest_subscription(
                    conn, email, selected, source=source, user_id=None, send_confirmation=True,
                )
                _record_subscribe_event('subscribe_pending', source=source,
                                       page_path=request.path, email=email, conn=conn)
                conn.commit()
                conn.close()
                return render_template('subscribe.html', counties=all_counties,
                                       source=source, pending=True, email=email,
                                       send_error=not result['sent'],
                                       current_year=datetime.now().year)
            except sqlite3.Error:
                conn.close()
                return render_template('subscribe.html', counties=all_counties,
                                       source=source,
                                       error='We could not save that subscription. Please try again.',
                                       current_year=datetime.now().year)
        except sqlite3.OperationalError as exc:
            if not is_lock_error(exc):
                raise
            conn.close()
            return render_template('subscribe.html', counties=all_counties,
                                   source=source,
                                   error='The site is busy right now — please try again in a moment.',
                                   current_year=datetime.now().year)

    subscriber_count = 0
    try:
        count_conn = get_db()
        subscriber_count = count_conn.execute(
            'SELECT COUNT(*) FROM subscribers WHERE active=1'
        ).fetchone()[0]
        count_conn.close()
    except Exception:
        pass
    return render_template('subscribe.html', counties=all_counties,
                           source=source,
                           subscriber_count=subscriber_count,
                           confirmed=request.args.get('confirmed') == '1',
                           current_year=datetime.now().year)


# ---------------------------------------------------------------------------
# /newsletter — marketing landing page for the digest
# Pulls recent published posts as samples so visitors can see what they'd get
# before subscribing. The actual signup form lives at /subscribe.
# ---------------------------------------------------------------------------
@app.route('/newsletter')
def public_newsletter():
    conn = get_db()
    _ensure_subscriber_schema(conn)

    # Sample posts: most recent 4 with clean audit status
    sample_rows = conn.execute(
        '''
        SELECT id, title, summary, seo_slug, county, agency_type,
               incident_date, created_at, meta_description
        FROM posts
        WHERE COALESCE(audit_status, 'pending') = 'clean'
          AND title IS NOT NULL AND title != ''
        ORDER BY created_at DESC, id DESC
        LIMIT 4
        '''
    ).fetchall()
    samples = [dict(r) for r in sample_rows]

    # County selection list (top 20 by subscriber count + alphabetical)
    county_rows = conn.execute(
        '''
        SELECT c.county, COUNT(s.id) AS subs
        FROM (
            SELECT DISTINCT county FROM posts
            WHERE county IS NOT NULL AND county != ''
        ) c
        LEFT JOIN subscribers s
          ON (',' || s.counties || ',') LIKE ('%,' || c.county || ',%')
        GROUP BY c.county
        ORDER BY subs DESC, c.county ASC
        LIMIT 24
        '''
    ).fetchall()
    top_counties = [r['county'] for r in county_rows]

    # Subscriber count
    sub_count = conn.execute(
        'SELECT COUNT(*) AS n FROM subscribers WHERE active = 1'
    ).fetchone()['n']

    # Post count for stats
    post_count = conn.execute(
        "SELECT COUNT(*) AS n FROM posts WHERE COALESCE(audit_status, 'pending') = 'clean'"
    ).fetchone()['n']
    conn.close()

    return render_template(
        'newsletter.html',
        samples=samples,
        top_counties=top_counties,
        sub_count=sub_count,
        post_count=post_count,
        page_title='Daily Montana Blotter Digest | Newsletter',
        meta_description=(
            'A free daily email digest of Montana public-safety incidents, '
            'AI-summarized, county-filtered, and PII-screened. '
            'Subscribe to get the morning briefing in your inbox at 7am MT.'
        ),
        canonical_url=f'{BASE_URL}/newsletter',
        og_title='Daily Montana Blotter Digest',
        og_description=(
            'Free daily email digest of Montana public-safety incidents, '
            'AI-summarized and PII-screened. 7am MT each morning.'
        ),
        active_nav='subscribe',
        current_year=datetime.now().year,
    )


# ---------------------------------------------------------------------------
# /sponsored-digest — public recruiting landing for paid county sponsors
# Shows what the sponsor gets, pricing, and an inquiry form. Admin handles
# the actual sign-up via /admin/sponsored-digests.
# ---------------------------------------------------------------------------
@app.route('/sponsored-digest', methods=['GET', 'POST'])
def public_sponsored_digest():
    if request.method == 'POST':
        county = (request.form.get('county') or '').strip()[:80]
        business = (request.form.get('business') or '').strip()[:120]
        contact = (request.form.get('contact') or '').strip()[:120]
        email_addr = (request.form.get('email') or '').strip()[:160].lower()
        message = (request.form.get('message') or '').strip()[:600]
        if not county or not business or not email_addr or '@' not in email_addr:
            return render_template(
                'sponsored_digest.html',
                page_title='Sponsor a County Digest',
                meta_description=(
                    'Be the presenting sponsor of a Montana county digest. '
                    'Reach the local subscribers who care most about public safety.'
                ),
                canonical_url=f'{BASE_URL}/sponsored-digest',
                og_title='Sponsor a County Digest',
                active_nav='sponsor',
                current_year=datetime.now().year,
                error='County, business name, and a valid email are required.',
                submitted={'county': county, 'business': business, 'contact': contact,
                           'email': email_addr, 'message': message},
            ), 200
        # Persist the inquiry so the admin can see it
        conn = get_db()
        try:
            conn.execute(
                '''
                INSERT INTO sponsored_digests
                  (county, sponsor_name, sponsor_pitch, contact_email,
                   monthly_rate_cents, is_active, notes)
                VALUES (?, ?, ?, ?, 0, 0, ?)
                ''',
                (county, business, message or 'INQUIRY — pending contact', email_addr,
                 f'INQUIRY contact={contact or "—"}'),
            )
            conn.commit()
        except Exception:
            pass
        finally:
            conn.close()
        return render_template(
            'sponsored_digest.html',
            page_title='Sponsor a County Digest',
            meta_description=(
                'Be the presenting sponsor of a Montana county digest. '
                'Reach the local subscribers who care most about public safety.'
            ),
            canonical_url=f'{BASE_URL}/sponsored-digest',
            og_title='Sponsor a County Digest',
            active_nav='sponsor',
            current_year=datetime.now().year,
            success=True,
        )

    return render_template(
        'sponsored_digest.html',
        page_title='Sponsor a County Digest',
        meta_description=(
            'Be the presenting sponsor of a Montana county digest. '
            'Reach the local subscribers who care most about public safety.'
        ),
        canonical_url=f'{BASE_URL}/sponsored-digest',
        og_title='Sponsor a County Digest',
        og_description=(
            'Sponsor a Montana county digest and reach the local subscribers '
            'who care most about public safety.'
        ),
        active_nav='sponsor',
        current_year=datetime.now().year,
    )


_TRACKING_PIXEL = bytes([
    0x47,0x49,0x46,0x38,0x39,0x61,0x01,0x00,0x01,0x00,0x80,0x00,0x00,
    0xFF,0xFF,0xFF,0x00,0x00,0x00,0x21,0xF9,0x04,0x00,0x00,0x00,0x00,
    0x00,0x2C,0x00,0x00,0x00,0x00,0x01,0x00,0x01,0x00,0x00,0x02,0x02,
    0x44,0x01,0x00,0x3B,
])


@app.route('/email/open')
def email_open_track():
    """1×1 GIF open-tracking beacon embedded in digest emails."""
    token = (request.args.get('t') or '').strip()[:128]
    date_str = (request.args.get('d') or '').strip()[:20]
    if token:
        try:
            conn = get_db()
            row = conn.execute(
                'SELECT id FROM subscribers WHERE token = ? AND active = 1', (token,)
            ).fetchone()
            conn.close()
            if row:
                _record_subscribe_event(
                    'email_open',
                    source=f'digest_{date_str}' if date_str else 'digest',
                    page_path='/email/open',
                )
        except Exception:
            pass
    from flask import Response as _Response
    resp = _Response(_TRACKING_PIXEL, mimetype='image/gif')
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    return resp


@app.route('/unsubscribe')
def unsubscribe():
    """Unsubscribe via token link in digest emails."""
    token = request.args.get('token', '')
    conn = get_db()
    _ensure_subscriber_schema(conn)
    row = conn.execute('SELECT email FROM subscribers WHERE token=?', (token,)).fetchone()
    if row:
        conn.execute('UPDATE subscribers SET active=0, updated_at=datetime(\'now\') WHERE token=?', (token,))
        conn.commit()
        email = row['email']
        _record_subscribe_event('unsubscribe', source='digest_link', page_path=request.path, email=email)
        conn.close()
        return render_template('subscribe.html', counties=[], unsubscribed=True, email=email,
                               current_year=datetime.now().year)
    conn.close()
    return render_template('subscribe.html', counties=[],
                           error='Invalid or expired unsubscribe link.',
                           current_year=datetime.now().year)


@app.route('/subscribe/confirm/<token>')
def subscribe_confirm(token):
    """Activate a digest subscription after the emailed confirmation link."""
    token = (token or '').strip()
    if not token:
        return render_template('subscribe.html', counties=[],
                               error='This confirmation link is invalid.',
                               current_year=datetime.now().year)
    conn = get_db()
    _ensure_subscriber_schema(conn)
    try:
        row = conn.execute(
            'SELECT id, email, active FROM subscribers WHERE confirm_token = ?',
            (token,),
        ).fetchone()
        if row is None:
            conn.close()
            return render_template('subscribe.html', counties=[],
                                   error='This confirmation link is invalid or has expired.',
                                   current_year=datetime.now().year)
        if row['active']:
            conn.execute(
                '''UPDATE subscribers
                      SET confirm_token = NULL,
                          confirmed_at = COALESCE(NULLIF(confirmed_at, ''), datetime('now')),
                          updated_at = datetime('now')
                    WHERE id = ?''',
                (row['id'],),
            )
            conn.commit()
            conn.close()
            return redirect('/subscribe?confirmed=1')
        conn.execute(
            '''UPDATE subscribers
                  SET active = 1, confirm_token = NULL,
                      confirmed_at = datetime('now'), updated_at = datetime('now')
                WHERE id = ?''',
            (row['id'],),
        )
        _record_subscribe_event('subscribe_confirmed', source='confirmation_link',
                               page_path=request.path, email=row['email'], conn=conn)
        conn.commit()
        conn.close()
        return redirect('/subscribe?confirmed=1')
    except sqlite3.Error:
        conn.close()
        return render_template('subscribe.html', counties=[],
                               error='We could not confirm that subscription. Please try again.',
                               current_year=datetime.now().year)


# ==========================================
# SEX OFFENDER PROXIMITY ALERTS
# ==========================================

@app.route('/sex-offender-alerts', methods=['GET', 'POST'])
def sex_offender_alerts_signup():
    """Community sign-up for proximity alerts from the MT DOJ sex/violent offender registry."""
    import secrets as _secrets
    from services.geo.zip_geocode import zip_to_latlon

    recaptcha_site_key = config.RECAPTCHA_SITE_KEY if getattr(config, 'RECAPTCHA_ENABLED', False) else ''

    if request.method == 'POST':
        recaptcha_token = request.form.get('g-recaptcha-response', '')
        if getattr(config, 'RECAPTCHA_ENABLED', False) and not verify_recaptcha(recaptcha_token, action='sex_offender_alert'):
            return render_template('sex_offender_alerts.html',
                                   error='Security verification failed. Please try again.',
                                   recaptcha_site_key=recaptcha_site_key,
                                   current_year=datetime.now().year)

        email = request.form.get('email', '').strip().lower()
        zip_code = request.form.get('zip_code', '').strip()
        try:
            radius = float(request.form.get('radius', '5'))
            if radius not in (1, 3, 5, 10, 25):
                radius = 5.0
        except (ValueError, TypeError):
            radius = 5.0

        if not email or '@' not in email:
            return render_template('sex_offender_alerts.html',
                                   error='Please enter a valid email address.',
                                   zip_code=zip_code,
                                   recaptcha_site_key=recaptcha_site_key,
                                   current_year=datetime.now().year)

        if len(zip_code) != 5 or not zip_code.isdigit():
            return render_template('sex_offender_alerts.html',
                                   error='Please enter a valid 5-digit Montana zip code.',
                                   email=email,
                                   recaptcha_site_key=recaptcha_site_key,
                                   current_year=datetime.now().year)

        coords = zip_to_latlon(zip_code)
        if coords is None:
            return render_template('sex_offender_alerts.html',
                                   error='That zip code was not found in Montana. Please check and try again.',
                                   email=email, zip_code=zip_code,
                                   recaptcha_site_key=recaptcha_site_key,
                                   current_year=datetime.now().year)

        lat, lon = coords
        token = _secrets.token_urlsafe(32)
        conn = get_db()
        try:
            existing = conn.execute(
                'SELECT id FROM sex_offender_alert_subscriptions WHERE email = ? AND zip_code = ?',
                (email, zip_code),
            ).fetchone()
            if existing:
                conn.execute(
                    '''UPDATE sex_offender_alert_subscriptions
                       SET lat=?, lon=?, radius_miles=?, is_active=1
                       WHERE id=?''',
                    (lat, lon, radius, existing['id']),
                )
                conn.commit()
                conn.close()
                return render_template('sex_offender_alerts.html', success=True, updated=True,
                                       email=email, zip_code=zip_code, radius=int(radius),
                                       recaptcha_site_key=recaptcha_site_key,
                                       current_year=datetime.now().year)
            conn.execute(
                '''INSERT INTO sex_offender_alert_subscriptions
                   (email, lat, lon, radius_miles, zip_code, unsubscribe_token, is_active)
                   VALUES (?, ?, ?, ?, ?, ?, 1)''',
                (email, lat, lon, radius, zip_code, token),
            )
            conn.commit()
        finally:
            conn.close()

        _record_subscribe_event('subscribe_success', source='sex_offender_alerts',
                                page_path=request.path, email=email)
        return render_template('sex_offender_alerts.html', success=True,
                               email=email, zip_code=zip_code, radius=int(radius),
                               recaptcha_site_key=recaptcha_site_key,
                               current_year=datetime.now().year)

    return render_template('sex_offender_alerts.html',
                           recaptcha_site_key=recaptcha_site_key,
                           current_year=datetime.now().year)


@app.route('/sex-offender-alerts/unsubscribe')
def sex_offender_alerts_unsubscribe():
    """Token-based unsubscribe from proximity alerts."""
    token = request.args.get('token', '')
    conn = get_db()
    row = conn.execute(
        'SELECT email, zip_code FROM sex_offender_alert_subscriptions WHERE unsubscribe_token = ?',
        (token,),
    ).fetchone()
    if row:
        conn.execute(
            'UPDATE sex_offender_alert_subscriptions SET is_active = 0 WHERE unsubscribe_token = ?',
            (token,),
        )
        conn.commit()
        conn.close()
        return render_template('sex_offender_alerts.html', unsubscribed=True,
                               recaptcha_site_key='',
                               current_year=datetime.now().year)
    conn.close()
    return render_template('sex_offender_alerts.html',
                           error='Invalid or expired unsubscribe link.',
                           recaptcha_site_key='',
                           current_year=datetime.now().year)


# ==========================================
# COUNTY ALERTS & NAME WATCH
# ==========================================

@app.route('/alerts', methods=['GET', 'POST'])
def alerts_signup():
    """County alert and Name Watch subscription page."""
    from services.alerts.dispatcher import subscribe_county_alert, subscribe_name_watch
    conn = get_db()
    counties = sorted({
        r['county'] for r in conn.execute(
            "SELECT DISTINCT county FROM records WHERE county NOT IN ('Unknown','','45','47') ORDER BY county"
        ).fetchall()
    })
    conn.close()

    source = (request.values.get('source') or 'alerts_page').strip()[:80]
    prefill_county = (request.args.get('county') or '').strip()
    success_type = None
    error = None

    if request.method == 'POST':
        form_type = request.form.get('form_type', 'county_alert')
        email = request.form.get('email', '').strip().lower()

        if not email or '@' not in email:
            error = 'Please enter a valid email address.'
        elif form_type == 'county_alert':
            county = request.form.get('county', '').strip()
            if not county:
                error = 'Please select a county.'
            else:
                raw_types = request.form.getlist('alert_types')
                alert_types = raw_types if raw_types else ['all']
                subscribe_county_alert(email, county, alert_types, source=source)
                success_type = 'county_alert'
                prefill_county = county
        elif form_type == 'name_watch':
            watch_name = request.form.get('watch_name', '').strip()
            county = request.form.get('watch_county', '').strip() or None
            if not watch_name:
                error = 'Please enter a name to watch.'
            elif len(watch_name) < 2:
                error = 'Name must be at least 2 characters.'
            else:
                subscribe_name_watch(email, watch_name, county)
                success_type = 'name_watch'

    return render_template(
        'alerts.html',
        counties=counties,
        prefill_county=prefill_county,
        success_type=success_type,
        error=error,
        source=source,
        current_year=datetime.now().year,
    )


@app.route('/alerts/unsubscribe')
def alerts_unsubscribe():
    from services.alerts.dispatcher import cancel_alert_subscription
    token = request.args.get('token', '')
    email = cancel_alert_subscription(token) if token else None
    return render_template(
        'alerts.html',
        counties=[],
        unsubscribed=True,
        unsubscribed_email=email,
        current_year=datetime.now().year,
    )


@app.route('/alerts/name-watch/cancel')
def name_watch_cancel():
    from services.alerts.dispatcher import cancel_name_watch
    token = request.args.get('token', '')
    email = cancel_name_watch(token) if token else None
    return render_template(
        'alerts.html',
        counties=[],
        watch_cancelled=True,
        unsubscribed_email=email,
        current_year=datetime.now().year,
    )


@app.route('/post/<slug>')
def public_post_detail_by_slug(slug):
    conn = get_db()
    row = conn.execute(
        "SELECT id FROM posts WHERE seo_slug = ? AND COALESCE(audit_status, 'pending') = 'clean' LIMIT 1",
        (slug,),
    ).fetchone()
    conn.close()
    if not row:
        return render_template('404.html'), 404
    return public_post_detail(row['id'])


@app.route('/post/<int:post_id>')
def public_post_detail(post_id):
    conn = get_db()
    post = conn.execute(
        '''
        SELECT posts.*,
               blotters.filename AS blotter_filename,
               blotters.file_path,
               blotters.upload_date,
               blotters.incident_count,
               blotters.source_type AS blotter_source_type,
               blotters.source_document_id,
               source_documents.source_type,
               source_documents.source_sender,
               source_documents.source_subject,
               source_documents.source_received_at,
               source_documents.filename AS source_filename,
               source_documents.extraction_method,
               source_documents.extraction_warnings
        FROM posts
        JOIN blotters ON posts.blotter_id = blotters.id
        LEFT JOIN source_documents ON source_documents.id = blotters.source_document_id
        WHERE posts.id = ?
          AND COALESCE(posts.audit_status, 'pending') = 'clean'
        LIMIT 1
        ''',
        (post_id,),
    ).fetchone()
    if not post:
        conn.close()
        return render_template('404.html'), 404

    # Paid privacy suppression: mask any suppressed person name embedded in the
    # post title/summary without altering the underlying public record.
    try:
        from services.monetization.name_suppression import redact_text
        post = dict(post)
        county = post.get('county') or None
        if post.get('title'):
            post['title'] = redact_text(post['title'], county)
        if post.get('summary'):
            post['summary'] = redact_text(post['summary'], county)
    except Exception:
        pass

    if post['seo_slug'] and request.endpoint == 'public_post_detail':
        conn.close()
        return redirect(f"{BASE_URL}/post/{post['seo_slug']}", 301)

    records = conn.execute(
        '''
        SELECT records.*
        FROM records
        WHERE records.blotter_id = ?
        ORDER BY records.date DESC, records.time DESC, records.id DESC
        ''',
        (post['blotter_id'],),
    ).fetchall()
    explainer_slugs = _charge_explainer_slug_map(conn, records)
    county_slug = _county_slug_for_name(post['county'])
    city_slug = _city_slug_for_name(post['city'])
    related_posts = conn.execute(
        '''
        SELECT id, title, incident_date, agency_name
        FROM posts
        WHERE county = ?
          AND id != ?
          AND COALESCE(audit_status, 'pending') = 'clean'
        ORDER BY incident_date DESC, created_at DESC
        LIMIT 5
        ''',
        (post['county'], post_id),
    ).fetchall()
    provenance_card = _build_provenance_card(conn, post, records)
    bail_ad_placements = _bail_ad_public_placements(conn, county=post['county'])
    try:
        represented_by = conn.execute(
            '''
            SELECT o.firm_name, o.website
            FROM lawyer_arrest_alert_deliveries d
            JOIN lawyer_ad_orders o ON o.id = d.order_id
            LEFT JOIN court_cases cc ON cc.id = d.court_case_id
            WHERE d.post_id = ?
              AND d.claimed_at IS NOT NULL
              AND cc.disposition IS NOT NULL AND cc.disposition != ''
            ORDER BY d.claimed_at ASC
            LIMIT 1
            ''',
            (post_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        # lawyer_arrest_alert_deliveries migration not yet applied to this DB.
        represented_by = None
    is_saved = False
    public_user = _get_public_user()
    if public_user:
        saved = conn.execute(
            'SELECT 1 FROM public_user_saved_posts WHERE public_user_id = ? AND post_id = ?',
            (public_user.id, int(post_id)),
        ).fetchone()
        is_saved = bool(saved)
    conn.close()

    public_records = [_public_record_dict(record) for record in records]
    summary_lines = _summary_lines(post['summary']) or ['No published summary was included for this report.']
    county_page = COUNTY_DATA.get(county_slug) if county_slug else None

    # SEO: canonical URL and OG image for post detail
    post_canonical = f"https://mtblotter.com/post/{post_id}"
    post_og_image = "https://mtblotter.com/static/icons/og-default.png"

    return render_template(
        'post_detail.html',
        post=post,
        county_slug=county_slug,
        city_slug=city_slug,
        records=public_records,
        total_incident_count=len(records),
        summary_lines=summary_lines,
        provenance_card=provenance_card,
        source_pdf_name=_detail_source_pdf_name(post),
        explainer_slugs=explainer_slugs,
        county_page=county_page,
        related_pattern_pages=_related_pattern_pages_for_post(records, county_slug=county_slug),
        related_posts=related_posts,
        bail_ad_placements=bail_ad_placements,
        represented_by=represented_by,
        is_saved=is_saved,
        current_year=datetime.now().year,
        canonical_url=post_canonical,
        og_image=post_og_image,
    )


@app.route('/record/<int:record_id>')

@app.route('/incident/<int:record_id>')
def public_incident_detail(record_id: int):
    return public_record_detail(record_id)


def _record_date_for_upgrade(record) -> str:
    """Best-effort date string for choosing Plus vs Pro on an incident."""
    if not isinstance(record, dict):
        record = dict(record)
    for key in ('date', 'created_at', 'time'):
        value = record.get(key)
        if value:
            return str(value)
    return ''


def _upgrade_plan_for_record(record: dict) -> str:
    """Recommend Pro for records older than 12 months; Plus for the rest."""
    raw = _record_date_for_upgrade(record)
    if not raw:
        return 'plus'
    try:
        text = raw.replace('Z', '+00:00')
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            parsed = datetime.strptime(raw[:10], '%Y-%m-%d')
    except (ValueError, TypeError):
        return 'plus'
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    if datetime.now() - parsed > timedelta(days=365):
        return 'pro'
    return 'plus'


def _upgrade_reason_for_record(record: dict) -> str:
    if _upgrade_plan_for_record(record) == 'pro':
        return ('This record is older than 12 months, so Plus is not enough. Pro keeps the full searchable archive, '
                'statewide alerts, watchlists, saved searches, CSV/PDF exports, and priority support.')
    return ('You reached the free preview limit. Plus keeps 12 months of searchable history, up to 5 counties, '
            'watchlists, saved searches, and PDF exports.')


def _upgrade_cta_for_record(record: dict) -> str:
    return f'/checkout/{_upgrade_plan_for_record(record)}?interval=monthly'


def public_record_detail(record_id: int):
    conn = get_db()
    record = conn.execute(
        '''
        SELECT records.*,
               blotters.filename AS blotter_filename,
               blotters.file_path,
               blotters.upload_date,
               blotters.source_type AS blotter_source_type,
               blotters.source_document_id,
               posts.id AS post_id,
               posts.title AS post_title,
               posts.seo_slug AS post_seo_slug,
               posts.incident_date,
               source_documents.source_type,
               source_documents.source_sender,
               source_documents.source_subject,
               source_documents.source_received_at,
               source_documents.filename AS source_filename,
               source_documents.extraction_method,
               source_documents.extraction_warnings
        FROM records
        LEFT JOIN blotters ON blotters.id = records.blotter_id
        LEFT JOIN posts ON posts.id = (
            SELECT p.id
            FROM posts p
            WHERE p.blotter_id = records.blotter_id
              AND COALESCE(p.audit_status, 'pending') = 'clean'
            ORDER BY p.created_at DESC, p.id DESC
            LIMIT 1
        )
        LEFT JOIN source_documents ON source_documents.id = blotters.source_document_id
        WHERE records.id = ?
        LIMIT 1
        ''',
        (record_id,),
    ).fetchone()
    if not record or record['post_id'] is None:
        conn.close()
        return render_template('404.html'), 404

    blotter_records = conn.execute(
        '''
        SELECT cfs_number,
               date,
               time,
               COALESCE(incident_type, incident, '') AS incident_type,
               COALESCE(location, '') AS location,
               COALESCE(details, '') AS details,
               county
        FROM records
        WHERE blotter_id = ?
        ORDER BY date DESC, time DESC, id DESC
        ''',
        (record['blotter_id'],),
    ).fetchall()
    logs = conn.execute(
        '''
        SELECT timestamp, officer, entry
        FROM command_logs
        WHERE record_id = ?
        ORDER BY COALESCE(timestamp, created_at) ASC, id ASC
        ''',
        (record_id,),
    ).fetchall()
    sibling_records = conn.execute(
        '''
        SELECT id,
               time,
               COALESCE(incident_type, incident, 'Incident') AS incident_type,
               location
        FROM records
        WHERE blotter_id = ?
          AND id != ?
        ORDER BY date DESC, time DESC, id DESC
        LIMIT 8
        ''',
        (record['blotter_id'], record_id),
    ).fetchall()
    linked_case_journey = _case_journey_for_record(conn, record_id)
    provenance_card = _build_record_provenance_card(conn, record, blotter_records)
    public_record = _public_record_dict(record)
    public_logs = [_public_log_dict(log) for log in logs]
    public_sibling_records = [_public_record_dict(row) for row in sibling_records]

    public_user = _get_public_user()
    is_saved = False
    if public_user and record['post_id']:
        saved = conn.execute(
            'SELECT 1 FROM public_user_saved_posts WHERE public_user_id = ? AND post_id = ?',
            (public_user.id, int(record['post_id'])),
        ).fetchone()
        is_saved = bool(saved)
    conn.close()

    paywall_allowed, paywall_counts = preview_allowed(resource_type='incident', resource_id=record_id)
    paywall_blocked = not paywall_allowed

    post_slug = record['post_seo_slug'] or record['post_id']
    parent_post_url = f"{BASE_URL}/post/{post_slug}" if post_slug else None

    # Schema.org structured data: ItemPage for raw records, NewsArticle
    # only when the record was actually republished as a blog post.
    record_for_jsonld = dict(public_record)
    record_for_jsonld['post_seo_slug'] = record['post_seo_slug']
    record_for_jsonld['post_id'] = record['post_id']
    record_for_jsonld['county_slug'] = _county_slug_for_name(record['county'])
    jsonld_item_page = item_page_ld(
        record_for_jsonld,
        county_name=record['county'],
    )
    # Only emit NewsArticle when there is a real post we can link to.
    jsonld_article = None
    if record['post_id'] and record['post_seo_slug']:
        jsonld_article = news_article_ld(
            record_for_jsonld,
            county_name=record['county'],
        )

    return render_template(
        'record_detail.html',
        record=public_record,
        county_slug=_county_slug_for_name(record['county']),
        logs=public_logs,
        provenance_card=provenance_card,
        source_pdf_name=_detail_source_pdf_name(record),
        linked_case_journey=linked_case_journey,
        sibling_records=public_sibling_records,
        current_year=datetime.now().year,
        paywall_blocked=paywall_blocked,
        paywall_counts=paywall_counts,
        upgrade_plan=_upgrade_plan_for_record(record),
        upgrade_reason=_upgrade_reason_for_record(record),
        upgrade_cta_url=_upgrade_cta_for_record(record),
        public_user=public_user,
        is_saved=is_saved,
        parent_post_url=parent_post_url,
        parent_post_title=record['post_title'],
        jsonld_item_page=jsonld_item_page,
        jsonld_article=jsonld_article,
        name_removal_amount_label=config.NAME_SUPPRESS_AMOUNT_LABEL,
    )


@app.route('/record/<int:record_id>/source')
def public_record_source(record_id):
    """Dedicated full-screen viewer for the original source PDF."""
    conn = get_db()
    record = conn.execute(
        '''
        SELECT records.*,
               blotters.filename AS blotter_filename,
               blotters.file_path,
               posts.id AS post_id,
               source_documents.filename AS source_filename
        FROM records
        LEFT JOIN blotters ON blotters.id = records.blotter_id
        LEFT JOIN posts ON posts.id = (
            SELECT p.id
            FROM posts p
            WHERE p.blotter_id = records.blotter_id
              AND COALESCE(p.audit_status, 'pending') = 'clean'
            ORDER BY p.created_at DESC, p.id DESC
            LIMIT 1
        )
        LEFT JOIN source_documents ON source_documents.id = blotters.source_document_id
        WHERE records.id = ?
        LIMIT 1
        ''',
        (record_id,),
    ).fetchone()
    source_pdf_name = _detail_source_pdf_name(record)
    conn.close()

    if not record or record['post_id'] is None:
        return render_template('404.html'), 404

    # Paywall: source PDFs are the pre-redaction originals — full-detail
    # content. Enforce the same preview gate as /record/<id> and bounce
    # exhausted viewers to the gated record page (audit 2026-11-19, bypass H2).
    paywall_allowed, _paywall_counts = preview_allowed(
        resource_type='source_pdf', resource_id=record_id,
    )
    if not paywall_allowed:
        flash('You have reached your free preview limit. Subscribe for full access.', 'info')
        return redirect(f'/record/{record_id}')

    record_title = record['incident_type'] or record['incident'] or 'Incident Record'
    pdf_url = f"/uploads/{source_pdf_name}" if source_pdf_name else None
    return render_template(
        'view_pdf.html',
        record_title=record_title,
        record_id=record_id,
        pdf_url=pdf_url,
        back_url=f"{BASE_URL}/record/{record_id}",
        current_year=datetime.now().year,
    )


@app.route('/bondsman/felony-alerts')
def bail_bonds_alerts_landing():
    county_key = (request.args.get('county') or 'cascade').strip().lower()
    county_cards = [
        {
            'slug': 'cascade',
            'county_name': 'Cascade',
            'city_name': 'Great Falls',
            'headline_county_name': 'Cascade',
            'launch_note': 'Built for Great Falls bail desks that need the first outbound call.',
            'source_note': 'Cascade County detention activity surfaces some of the highest-intent lead moments in central Montana.',
            'cta_note': "Ideal first outreach targets: Lisa's Family Bail Bonds and A-1 Bail Bonds.",
        },
        {
            'slug': 'missoula',
            'county_name': 'Missoula',
            'city_name': 'Missoula',
            'headline_county_name': 'Missoula',
            'launch_note': 'Built for Missoula agencies competing on responsiveness, not just ad spend.',
            'source_note': 'Missoula County bookings convert best when the agency reaches family members before the rest of the market reacts.',
            'cta_note': 'Ideal first outreach targets: AAA Bail Bonds and Central Montana Bail Bonds.',
        },
    ]
    county_map = {item['slug']: item for item in county_cards}
    selected_county = county_map.get(county_key, county_map['cascade'])
    help_contact = _bail_help_contact()
    support_email = (
        (getattr(config, 'SMTP_USER', '') or '').strip()
        or (getattr(config, 'EMAIL_USER', '') or '').strip()
        or 'support@mtblotter.com'
    )
    return render_template(
        'bail_bonds_alerts_landing.html',
        page_title=f"{selected_county['county_name']} County Felony Alerts",
        meta_description=(
            f"Instant felony booking SMS alerts for {selected_county['county_name']} County bail bondsmen. "
            "Get a four-hour speed-to-lead advantage in Great Falls and Missoula."
        ),
        canonical_url=f"{BASE_URL}/bondsman/felony-alerts?county={selected_county['slug']}",
        og_title=f"Instant Felony Alerts for {selected_county['county_name']} County",
        og_description="SMS the moment a felony booking lands. Built for Montana bail agencies that win on speed to lead.",
        active_nav='bondsman_command_center',
        county_cards=county_cards,
        selected_county=selected_county,
        help_contact=help_contact,
        support_email=support_email,
        pricing_amount='$30',
        pricing_term='month',
        current_year=datetime.now().year,
    )


# ==========================================
# BLOG — PUBLIC
# ==========================================

def _slugify(text):
    import re as _re
    text = text.lower().strip()
    text = _re.sub(r'[^\w\s-]', '', text)
    text = _re.sub(r'[\s_-]+', '-', text)
    return text[:80]


@app.template_filter('markdown')
def render_markdown(text):
    import markdown as _md
    # Escape raw HTML first, then sanitize generated Markdown HTML.
    safe_source = escape(text or '')
    rendered = _md.markdown(safe_source, extensions=['extra', 'nl2br'])
    return _sanitize_html(rendered)


def _coerce_jail_booking_datetime(value):
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None

    candidates = (
        '%Y-%m-%d %H:%M:%S',
        '%Y-%m-%d %H:%M',
        '%Y-%m-%dT%H:%M:%S',
        '%Y-%m-%dT%H:%M',
        '%m/%d/%Y %H:%M',
        '%m/%d/%Y %I:%M %p',
        '%m/%d/%y %H:%M',
        '%m/%d/%y %I:%M %p',
        '%Y-%m-%d',
    )
    for fmt in candidates:
        try:
            return datetime.strptime(raw, fmt)
        except (TypeError, ValueError):
            continue

    try:
        normalized = raw.replace('Z', '+00:00')
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed
    except ValueError:
        return None


def _normalize_jail_booking_datetime(value):
    parsed = _coerce_jail_booking_datetime(value)
    if not parsed:
        return None
    return parsed.strftime('%Y-%m-%d %H:%M:%S')


def _display_jail_booking_datetime(value):
    parsed = _coerce_jail_booking_datetime(value)
    if not parsed:
        return 'Unknown'
    label = parsed.strftime('%b %d, %Y %I:%M %p')
    return label.replace(' 0', ' ')


def _normalize_jail_booking_status(value):
    normalized = (value or 'current').strip().lower()
    if normalized not in JAIL_BOOKING_STATUS_LABELS:
        return 'current'
    return normalized


_jail_sources_synced = False


def _sync_jail_booking_sources(conn):
    global _jail_sources_synced
    if _jail_sources_synced:
        return
    _jail_sources_synced = True
    # Wait up to 8s for DB lock (email_worker may be writing)
    conn.execute("PRAGMA busy_timeout=8000")
    for county_slug, meta in COUNTY_DIRECTORY.items():
        if not meta.get('has_online_roster'):
            conn.execute(
                '''
                UPDATE jail_booking_sources
                SET roster_url = NULL,
                    phone = ?,
                    is_enabled = 0,
                    notes = CASE
                        WHEN COALESCE(notes, '') = '' OR notes = 'No automated county adapter has been added yet.'
                        THEN 'Online roster unavailable or unverified.'
                        ELSE notes
                    END,
                    updated_at = datetime('now')
                WHERE county_slug = ?
                ''',
                (meta.get('phone'), county_slug),
            )
            continue
        facility_name = f"{meta['name']} County Detention Center"
        coverage_tier = 'major' if county_slug in MAJOR_JAIL_BOOKING_COUNTIES else 'standard'
        is_featured = 1 if county_slug in MAJOR_JAIL_BOOKING_COUNTIES else 0
        conn.execute(
            '''
            INSERT OR IGNORE INTO jail_booking_sources (
                county_slug,
                county_name,
                facility_name,
                roster_url,
                phone,
                source_type,
                coverage_tier,
                is_enabled,
                is_featured,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, 'official_roster', ?, 1, ?, datetime('now'))
            ''',
            (
                county_slug,
                meta['name'],
                facility_name,
                meta.get('roster_url'),
                meta.get('phone'),
                coverage_tier,
                is_featured,
            ),
        )
        conn.execute(
            '''
            UPDATE jail_booking_sources
            SET county_name = ?,
                facility_name = ?,
                roster_url = ?,
                phone = ?,
                coverage_tier = ?,
                is_featured = ?
            WHERE county_slug = ?
              AND (
                COALESCE(county_name, '') != ?
                OR COALESCE(facility_name, '') != ?
                OR COALESCE(roster_url, '') != COALESCE(?, '')
                OR COALESCE(phone, '') != COALESCE(?, '')
                OR COALESCE(coverage_tier, '') != ?
                OR COALESCE(is_featured, 0) != ?
              )
            ''',
            (
                meta['name'],
                facility_name,
                meta.get('roster_url'),
                meta.get('phone'),
                coverage_tier,
                is_featured,
                county_slug,
                meta['name'],
                facility_name,
                meta.get('roster_url'),
                meta.get('phone'),
                coverage_tier,
                is_featured,
            ),
        )
    conn.commit()


def _load_suppression_index(conn):
    """Load suppression rules once per request instead of per row."""
    from services.monetization.name_suppression import load_suppression_index

    return load_suppression_index(conn)


def _decorate_jail_booking_row(row, suppression_index=None):
    item = dict(row)
    if item.get('photo_sha'):
        item['has_photo'] = True
        item['photo_url'] = f"/booking/{item['id']}/photo/{item['photo_sha']}.jpg"
        item['thumb_url'] = f"/booking/{item['id']}/thumb/{item['photo_sha']}.jpg"
    else:
        item['has_photo'] = False
        item['photo_url'] = None
        item['thumb_url'] = None
    booking_dt = _coerce_jail_booking_datetime(item.get('booking_at') or item.get('first_seen_at') or item.get('created_at'))
    first_seen_dt = _coerce_jail_booking_datetime(item.get('first_seen_at') or item.get('created_at'))
    # Paid privacy suppression: redact the person's name (and name within charges)
    # without deleting the underlying public record.
    try:
        from services.monetization.name_suppression import (
            WITHHELD_LABEL,
            is_name_suppressed_index,
            redact_person_name,
            redact_text,
        )
        if item.get('person_name'):
            county = item.get('county_name') or item.get('county_slug')
            if suppression_index is None:
                suppressed = redact_person_name(item['person_name'], county) != item['person_name']
            else:
                suppressed = is_name_suppressed_index(item['person_name'], county, suppression_index)
            if suppressed:
                item['person_name'] = WITHHELD_LABEL
                if item.get('charges_summary'):
                    item['charges_summary'] = redact_text(item['charges_summary'], county)
    except Exception:
        pass
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    event_dt = booking_dt or first_seen_dt
    item['booking_status'] = _normalize_jail_booking_status(item.get('booking_status'))
    item['booking_status_label'] = JAIL_BOOKING_STATUS_LABELS.get(item['booking_status'], 'Current')
    item['booking_at_label'] = _display_jail_booking_datetime(item.get('booking_at') or item.get('first_seen_at') or item.get('created_at'))
    item['first_seen_label'] = _display_jail_booking_datetime(item.get('first_seen_at') or item.get('created_at'))
    item['last_seen_label'] = _display_jail_booking_datetime(item.get('last_seen_at') or item.get('updated_at') or item.get('created_at'))
    item['is_new_24h'] = bool(event_dt and (now - event_dt) <= timedelta(hours=24))
    item['is_new_72h'] = bool(event_dt and (now - event_dt) <= timedelta(hours=72))
    item['charges_summary'] = (item.get('charges_summary') or '').strip()
    item['notes'] = (item.get('notes') or '').strip()
    return item


def _decorate_jail_booking_source_row(row):
    item = dict(row)
    last_checked = _coerce_jail_booking_datetime(item.get('last_checked_at'))
    last_success = _coerce_jail_booking_datetime(item.get('last_success_at'))
    item['last_checked_label'] = _display_jail_booking_datetime(item.get('last_checked_at'))
    item['last_success_label'] = _display_jail_booking_datetime(item.get('last_success_at'))
    item['public_href'] = f"/jail-bookings/{item['county_slug']}"
    if last_checked and not last_success:
        item['sync_state'] = 'attention'
        item['sync_state_label'] = 'Checked, no success yet'
    elif last_checked and last_success and last_checked > last_success:
        item['sync_state'] = 'attention'
        item['sync_state_label'] = 'Needs review'
    elif last_success:
        item['sync_state'] = 'healthy'
        item['sync_state_label'] = 'Healthy'
    else:
        item['sync_state'] = 'pending'
        item['sync_state_label'] = 'Pending'
    if last_success and int(item.get('current_count') or 0) > 0:
        item['coverage_label'] = 'Live feed'
    elif last_success:
        item['coverage_label'] = 'Live sync'
    elif last_checked:
        item['coverage_label'] = 'Checked source'
    else:
        item['coverage_label'] = 'Tracking setup'
    return item


def _decorate_jail_booking_run_row(row):
    item = dict(row)
    item['run_type_label'] = (item.get('run_type') or 'manual').replace('_', ' ').title()
    item['status_label'] = (item.get('status') or 'pending').title()
    item['started_label'] = _display_jail_booking_datetime(item.get('started_at'))
    item['completed_label'] = _display_jail_booking_datetime(item.get('completed_at'))
    return item


def _jail_booking_map_counties(conn):
    """Return all 56 counties with honest, freshness-aware booking coverage."""
    source_rows = conn.execute(
        '''
        SELECT
            s.*,
            (
                SELECT COUNT(*)
                FROM jail_bookings jb
                WHERE jb.source_id = s.id
                  AND COALESCE(jb.is_current, 1) = 1
            ) AS current_count,
            (
                SELECT COUNT(*)
                FROM jail_bookings jb
                WHERE jb.source_id = s.id
                  AND datetime(COALESCE(jb.booking_at, jb.first_seen_at, jb.created_at)) >= datetime('now', '-24 hours')
                  AND datetime(COALESCE(jb.booking_at, jb.first_seen_at, jb.created_at)) <= datetime('now', '+1 hour')
            ) AS new_24h_count
        FROM jail_booking_sources s
        ORDER BY s.county_name ASC
        '''
    )
    source_by_slug = {
        row['county_slug']: row
        for row in source_rows
        if row['county_slug'] in COUNTY_DIRECTORY
    }
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    counties = []
    for slug, meta in COUNTY_DIRECTORY.items():
        source = source_by_slug.get(slug)
        current_count = int(source['current_count'] or 0) if source else 0
        new_24h_count = int(source['new_24h_count'] or 0) if source else 0
        last_success = _coerce_jail_booking_datetime(source['last_success_at']) if source else None
        is_enabled = bool(source and source['is_enabled'])
        is_fresh = bool(last_success and timedelta(0) <= (now - last_success) <= timedelta(days=3))
        recently_active = bool(last_success and timedelta(0) <= (now - last_success) <= timedelta(days=7))
        is_available = False
        if not is_enabled:
            # A disabled roster source can still be the home of a current,
            # recently refreshed list (Hill's DOCX email pipeline, Lincoln's
            # portal snapshot). Show those as live instead of hiding inmates.
            if current_count > 0 and recently_active:
                state = 'live-archive'
                status_label = f'{current_count} currently listed · archive/email'
                is_available = True
            else:
                state = 'unavailable'
                status_label = 'Source disabled'
        elif is_fresh and new_24h_count:
            state = 'recent'
            status_label = f'{new_24h_count} added in 24 hours'
            is_available = True
        elif is_fresh and current_count:
            state = 'live'
            status_label = f'{current_count} currently listed'
            is_available = True
        elif is_fresh:
            state = 'live-empty'
            status_label = 'Feed current; no active listings'
            is_available = True
        elif source and last_success:
            state = 'stale'
            status_label = 'Feed needs an update'
        else:
            state = 'unavailable'
            status_label = 'No current booking feed'
        counties.append({
            'slug': slug,
            'name': meta['name'],
            'current_count': current_count,
            'new_24h_count': new_24h_count,
            'state': state,
            'status_label': status_label,
            'is_available': is_available,
            'is_enabled': is_enabled,
            'latest_error': (source['latest_error'] if source else '') or '',
            'href': f'/jail-bookings/{slug}?status=current' if is_available else None,
        })
    return sorted(counties, key=lambda item: item['name'])


def _jail_booking_recent_runs(conn, county_filter=''):
    """Return the 6 most recent ingest runs.

    The old query filtered with ``(? = '' OR s.county_slug = ?)`` and ordered
    by ``datetime(COALESCE(completed_at, started_at))``, which forced a scan
    and sort of all 90k+ ``jail_booking_runs`` rows on every page view.

    Runs are fetched from two index-backed buckets (completed and in-progress)
    and merged in Python, which keeps the exact "newest by completion time,
    falling back to start time for unfinished runs" ordering without a
    full-table sort.
    """
    join_clause = (
        'JOIN jail_booking_sources s ON s.id = r.source_id'
        if county_filter
        else 'LEFT JOIN jail_booking_sources s ON s.id = r.source_id'
    )

    def select_recent(completed_column: str, limit: int):
        where = [f'r.{completed_column} IS NOT NULL']
        params_local: list = []
        if county_filter:
            where.append('s.county_slug = ?')
            params_local.append(county_filter)
        sql = f'''
            SELECT
                r.*,
                s.county_name
            FROM jail_booking_runs r
            {join_clause}
            WHERE {' AND '.join(where)}
            ORDER BY datetime(r.{completed_column}) DESC, r.id DESC
            LIMIT ?
        '''
        return conn.execute(sql, params_local + [limit]).fetchall()

    completed = select_recent('completed_at', 6)

    incomplete_where = ['r.completed_at IS NULL']
    incomplete_params: list = []
    if county_filter:
        incomplete_where.append('s.county_slug = ?')
        incomplete_params.append(county_filter)
    incomplete = conn.execute(
        f'''
            SELECT
                r.*,
                s.county_name
            FROM jail_booking_runs r
            {join_clause}
            WHERE {' AND '.join(incomplete_where)}
            ORDER BY datetime(r.started_at) DESC, r.id DESC
            LIMIT ?
        ''',
        incomplete_params + [6],
    ).fetchall()

    recent = list(completed) + list(incomplete)
    recent.sort(
        key=lambda row: (str(row['completed_at'] or row['started_at'] or ''), row['id']),
        reverse=True,
    )
    return recent[:6]


def _jail_booking_public_context(
    conn,
    county_filter='',
    status_filter='current',
    q='',
    county_page=False,
    date_filter='',
    offset=0,
):
    _sync_jail_booking_sources(conn)
    county_filter = (county_filter or '').strip().lower()
    q = (q or '').strip()[:120]
    date_filter = (date_filter or '').strip()
    try:
        offset = max(0, int(offset))
    except (TypeError, ValueError):
        offset = 0
    if date_filter:
        try:
            datetime.strptime(date_filter, '%Y-%m-%d')
        except ValueError:
            date_filter = ''
    status_filter = (status_filter or 'current').strip().lower()
    if status_filter not in {'current', 'recent', 'released', 'all'}:
        status_filter = 'current'

    sources = conn.execute(
        '''
        SELECT
            s.*,
            (
                SELECT COUNT(*)
                FROM jail_bookings jb
                WHERE jb.source_id = s.id
                  AND COALESCE(jb.is_current, 1) = 1
            ) AS current_count,
            (
                SELECT COUNT(*)
                FROM jail_bookings jb
                WHERE jb.source_id = s.id
                  AND datetime(COALESCE(jb.booking_at, jb.first_seen_at, jb.created_at)) >= datetime('now', '-24 hours')
            ) AS new_24h_count
        FROM jail_booking_sources s
        WHERE COALESCE(s.is_enabled, 1) = 1
        ORDER BY COALESCE(s.is_featured, 0) DESC, s.county_name ASC
        '''
    ).fetchall()

    valid_counties = {row['county_slug'] for row in sources}
    if county_filter and county_filter not in valid_counties:
        # A county page may be intentionally configured but not featured.
        # Keep it addressable when its source exists in the directory.
        if county_page and county_filter in COUNTY_DIRECTORY:
            conn.execute(
                '''
                INSERT OR IGNORE INTO jail_booking_sources
                    (county_slug, county_name, facility_name, roster_url, phone, is_enabled, is_featured)
                VALUES (?, ?, ?, ?, ?, 1, 0)
                ''',
                (county_filter, COUNTY_DIRECTORY[county_filter]['name'],
                 f"{COUNTY_DIRECTORY[county_filter]['name']} County Detention Center",
                 COUNTY_DIRECTORY[county_filter].get('roster_url'), COUNTY_DIRECTORY[county_filter].get('phone')),
            )
            conn.commit()
            sources = conn.execute(
                '''SELECT s.*, (SELECT COUNT(*) FROM jail_bookings jb WHERE jb.source_id = s.id AND COALESCE(jb.is_current, 1) = 1) AS current_count,
                          (SELECT COUNT(*) FROM jail_bookings jb WHERE jb.source_id = s.id AND datetime(COALESCE(jb.booking_at, jb.first_seen_at, jb.created_at)) >= datetime('now', '-24 hours')) AS new_24h_count
                   FROM jail_booking_sources s WHERE COALESCE(s.is_enabled, 1) = 1 AND s.county_slug = ?''',
                (county_filter,),
            ).fetchall()
            valid_counties = {row['county_slug'] for row in sources}
        else:
            county_filter = ''

    where = ['1 = 1']
    params = []
    if county_filter:
        where.append('jb.county_slug = ?')
        params.append(county_filter)
    if status_filter == 'current':
        where.append('COALESCE(jb.is_current, 1) = 1')
    elif status_filter == 'recent':
        where.append("datetime(COALESCE(jb.booking_at, jb.first_seen_at, jb.created_at)) >= datetime('now', '-24 hours')")
    elif status_filter == 'released':
        where.append("(COALESCE(jb.is_current, 1) = 0 OR jb.booking_status = 'released')")
    if q:
        like = f'%{q}%'
        where.append(
            '('
            'jb.person_name LIKE ? OR '
            'COALESCE(jb.charges_summary, \'\') LIKE ? OR '
            'COALESCE(jb.booking_number, \'\') LIKE ? OR '
            'COALESCE(jb.arresting_agency, \'\') LIKE ? OR '
            'COALESCE(jb.county_name, \'\') LIKE ?'
            ')'
        )
        params.extend([like, like, like, like, like])
    if date_filter:
        where.append(
            "substr(COALESCE(jb.booking_at, jb.first_seen_at, jb.created_at), 1, 10) = ?"
        )
        params.append(date_filter)

    rows = conn.execute(
        f'''
        SELECT
            jb.*,
            s.roster_url AS roster_url,
            s.phone AS source_phone,
            s.last_success_at,
            s.is_featured,
            (SELECT p.sha256 FROM jail_booking_photos p WHERE p.booking_id = jb.id) AS photo_sha
        FROM jail_bookings jb
        LEFT JOIN jail_booking_sources s ON s.id = jb.source_id
        WHERE {' AND '.join(where)}
        ORDER BY datetime(COALESCE(jb.booking_at, jb.first_seen_at, jb.created_at)) DESC, jb.id DESC
        LIMIT 51 OFFSET ?
        ''',
        params + [offset],
    ).fetchall()
    has_more = len(rows) > 50
    rows = rows[:50]
    next_href = None
    if has_more:
        next_params = {'status': status_filter, 'offset': offset + 50}
        if q:
            next_params['q'] = q
        if date_filter:
            next_params['date'] = date_filter
        if county_filter:
            next_params['county'] = county_filter
        base = f'/jail-bookings/{county_filter}' if county_page and county_filter else '/jail-bookings'
        next_href = f'{base}?{urllib.parse.urlencode(next_params)}'

    selected_source = next((row for row in sources if row['county_slug'] == county_filter), None) if county_filter else None

    current_count_params = []
    current_count_sql = 'SELECT COUNT(*) FROM jail_bookings WHERE COALESCE(is_current, 1) = 1'
    if county_filter:
        current_count_sql += ' AND county_slug = ?'
        current_count_params.append(county_filter)
    current_count = conn.execute(current_count_sql, current_count_params).fetchone()[0]

    new_24h_params = []
    new_24h_sql = """
        SELECT COUNT(*)
        FROM jail_bookings
        WHERE datetime(COALESCE(booking_at, first_seen_at, created_at)) >= datetime('now', '-24 hours')
    """
    if county_filter:
        new_24h_sql += ' AND county_slug = ?'
        new_24h_params.append(county_filter)
    new_24h_count = conn.execute(new_24h_sql, new_24h_params).fetchone()[0]

    map_counties = _jail_booking_map_counties(conn)
    available_map_counties = [row for row in map_counties if row['is_available']]
    fresh_with_current = [row for row in map_counties if row['is_available'] and row['current_count'] > 0]
    stale_with_current = [row for row in map_counties if (not row['is_available']) and row['current_count'] > 0]
    feed_current = [row for row in map_counties if row['is_available'] and row['current_count'] == 0]
    no_feed = [row for row in map_counties if (not row['is_available']) and row['current_count'] == 0]
    coverage_summary = {
        'total': len(map_counties),
        'live': len(fresh_with_current),
        'with_current': len(fresh_with_current) + len(stale_with_current),
        'feed_current': len(feed_current),
        'stale': len(stale_with_current),
        'unavailable': len(no_feed),
        'current': sum(int(row['current_count']) for row in map_counties),
        'new_24h': sum(int(row['new_24h_count']) for row in map_counties),
    }
    tracked_counties = 1 if county_page and selected_source else len(available_map_counties)
    recent_runs = _jail_booking_recent_runs(conn, county_filter)
    suppression_index = _load_suppression_index(conn)
    decorated_sources = [_decorate_jail_booking_source_row(row) for row in sources]
    decorated_runs = [_decorate_jail_booking_run_row(row) for row in recent_runs]
    selected_source = next((row for row in decorated_sources if row['county_slug'] == county_filter), None) if county_filter else None
    page_title = "Montana Jail Bookings"
    meta_description = "Use the Montana county map to find current jail bookings, recent additions, and official county roster information."
    canonical_url = f"{BASE_URL}/jail-bookings"
    og_title = "Montana Jail Bookings | Montana Blotter"
    og_description = "One statewide hub for Montana jail bookings, organized by county."
    hero_kicker = "Statewide Booking Map"
    hero_title = "Montana jail bookings by county"
    hero_description = (
        "Choose a county on the map, review its recent and current bookings, then open an individual record for more information. "
        "A booking is not proof of guilt."
    )
    reset_href = "/jail-bookings"
    breadcrumb_label = "Jail Bookings"
    if county_page and selected_source:
        page_title = f"{selected_source['county_name']} County Jail Bookings"
        meta_description = (
            f"Track recent {selected_source['county_name']} County jail bookings with booking timestamps, source freshness, "
            "and links back to the official county roster."
        )
        canonical_url = f"{BASE_URL}/jail-bookings/{selected_source['county_slug']}"
        og_title = f"{selected_source['county_name']} County Jail Bookings | Montana Blotter"
        og_description = (
            f"Recent {selected_source['county_name']} County jail bookings with official roster links and source freshness."
        )
        hero_kicker = f"{selected_source['county_name']} County Monitor"
        hero_title = f"{selected_source['county_name']} County jail bookings"
        hero_description = (
            f"This county page tracks newly published jail roster entries from the {selected_source['facility_name']}. "
            "Booking status does not imply guilt or conviction."
        )
        reset_href = selected_source['public_href']
        breadcrumb_label = f"{selected_source['county_name']} County Jail Bookings"

    return {
        'rows': [_decorate_jail_booking_row(row, suppression_index) for row in rows],
        'has_more': has_more,
        'next_href': next_href,
        'offset': offset,
        'sources': decorated_sources,
        'featured_sources': [row for row in decorated_sources if row['county_slug'] in MAJOR_JAIL_BOOKING_COUNTIES],
        'map_counties': map_counties,
        'county_choices': available_map_counties,
        'recent_runs': decorated_runs,
        'selected_source': selected_source,
        'county_locked': bool(county_page and selected_source),
        'county_filter': county_filter,
        'status_filter': status_filter,
        'date_filter': date_filter,
        'q': q,
        'page_title': page_title,
        'meta_description': meta_description,
        'canonical_url': canonical_url,
        'og_title': og_title,
        'og_description': og_description,
        'hero_kicker': hero_kicker,
        'hero_title': hero_title,
        'hero_description': hero_description,
        'reset_href': reset_href,
        'breadcrumb_label': breadcrumb_label,
        'summary': {
            'tracked_counties': tracked_counties,
            'current_bookings': current_count,
            'new_24h': new_24h_count,
            'live_counties': coverage_summary['live'],
            'coverage': coverage_summary,
            'featured_sources': len([row for row in sources if row['county_slug'] in MAJOR_JAIL_BOOKING_COUNTIES]),
        },
        'coverage_summary': coverage_summary,
    }


def _jail_wire_context(conn):
    """Latest jail additions, releases, and county coverage for the wire page."""
    suppression_index = _load_suppression_index(conn)
    current_rows = conn.execute(
        '''
        SELECT jb.*, s.county_name AS source_county_name, s.phone AS source_phone
        FROM jail_bookings jb
        LEFT JOIN jail_booking_sources s ON s.id = jb.source_id
        WHERE COALESCE(jb.is_current, 1) = 1
        ORDER BY datetime(COALESCE(jb.booking_at, jb.first_seen_at, jb.created_at)) DESC,
                 jb.id DESC
        LIMIT 25
        '''
    ).fetchall()
    release_rows = conn.execute(
        '''
        SELECT jb.*, s.county_name AS source_county_name, s.phone AS source_phone
        FROM jail_bookings jb
        LEFT JOIN jail_booking_sources s ON s.id = jb.source_id
        WHERE COALESCE(jb.is_current, 1) = 0 OR jb.booking_status = 'released'
        ORDER BY datetime(COALESCE(jb.release_at, jb.first_seen_at, jb.created_at)) DESC,
                 jb.id DESC
        LIMIT 25
        '''
    ).fetchall()
    counties = _jail_booking_map_counties(conn)
    active_counties = [
        row for row in counties
        if row['is_available'] and int(row['current_count'] or 0) > 0
    ]
    top_counties = sorted(
        active_counties,
        key=lambda row: (int(row['current_count'] or 0), int(row['new_24h_count'] or 0)),
        reverse=True,
    )[:12]
    current_total = int(
        conn.execute(
            'SELECT COUNT(*) AS n FROM jail_bookings WHERE COALESCE(is_current, 1) = 1'
        ).fetchone()['n'] or 0
    )
    new_24h = int(
        conn.execute(
            '''
            SELECT COUNT(*) AS n FROM jail_bookings
            WHERE datetime(COALESCE(booking_at, first_seen_at, created_at))
                  >= datetime('now', '-24 hours')
            '''
        ).fetchone()['n'] or 0
    )
    released_24h = int(
        conn.execute(
            '''
            SELECT COUNT(*) AS n FROM jail_bookings
            WHERE (COALESCE(is_current, 1) = 0 OR booking_status = 'released')
              AND datetime(COALESCE(release_at, first_seen_at, created_at))
                  >= datetime('now', '-24 hours')
            '''
        ).fetchone()['n'] or 0
    )
    return {
        'latest': [
            _decorate_jail_booking_row(row, suppression_index) for row in current_rows
        ],
        'releases': [
            _decorate_jail_booking_row(row, suppression_index) for row in release_rows
        ],
        'top_counties': top_counties,
        'recent_runs': [_decorate_jail_booking_run_row(row) for row in _jail_booking_recent_runs(conn)],
        'stats': {
            'current': current_total,
            'new_24h': new_24h,
            'released_24h': released_24h,
            'counties_with_current': len(active_counties),
            'tracked_counties': len(counties),
        },
    }


def _court_wire_context(conn):
    """Upcoming and recent court events, plus directory counts."""
    ensure_court_tracker_schema(conn)
    base_sql = '''
        SELECT
            ce.*,
            cc.slug AS case_slug,
            cc.case_number,
            cc.caption,
            cc.case_type,
            c.name AS court_name,
            c.court_type,
            c.county,
            c.city
        FROM court_events ce
        JOIN court_cases cc ON cc.id = ce.case_id
        JOIN courts c ON c.id = cc.court_id
        WHERE substr(COALESCE(ce.event_date, ''), 1, 10) != ''
    '''
    upcoming_rows = conn.execute(
        base_sql
        + " AND substr(ce.event_date, 1, 10) >= date('now') "
        "ORDER BY ce.event_date, ce.event_time, ce.id LIMIT 25"
    ).fetchall()
    recent_rows = conn.execute(
        base_sql
        + " AND substr(ce.event_date, 1, 10) < date('now') "
        "ORDER BY ce.event_date DESC, ce.event_time DESC, ce.id DESC LIMIT 15"
    ).fetchall()
    court_count = int(
        conn.execute('SELECT COUNT(*) AS n FROM courts WHERE active = 1').fetchone()['n'] or 0
    )
    case_count = int(
        conn.execute('SELECT COUNT(*) AS n FROM court_cases').fetchone()['n'] or 0
    )
    event_count = int(
        conn.execute("SELECT COUNT(*) AS n FROM court_events WHERE substr(COALESCE(event_date, ''), 1, 10) != ''").fetchone()['n'] or 0
    )
    return {
        'upcoming': [dict(row) for row in upcoming_rows],
        'recent': [dict(row) for row in recent_rows],
        'stats': {
            'courts': court_count,
            'cases': case_count,
            'events': event_count,
            'upcoming': len(upcoming_rows),
        },
    }


def _data_sources_context(conn: sqlite3.Connection) -> dict:
    """Combine jail, court, and consumer source health for the transparency page."""
    ensure_consumer_source_schema(conn)
    jail_rows = conn.execute(
        '''
        SELECT
            s.*,
            (SELECT COUNT(*) FROM jail_bookings jb
             WHERE jb.source_id = s.id AND COALESCE(jb.is_current, 1) = 1) AS current_count
        FROM jail_booking_sources s
        ORDER BY s.is_featured DESC, s.county_name ASC
        '''
    ).fetchall()
    court_rows = conn.execute(
        '''
        SELECT
            cs.id,
            cs.name,
            cs.provider_type,
            cs.source_url,
            cs.status,
            cs.last_success_at,
            cs.last_error,
            COUNT(DISTINCT c.id) AS court_count,
            COUNT(DISTINCT cc.id) AS case_count,
            ROUND(
                julianday('now') - julianday(COALESCE(cs.last_success_at, 'now')),
                1
            ) AS days_since_success
        FROM court_sources cs
        LEFT JOIN courts c ON c.source_id = cs.id
        LEFT JOIN court_cases cc ON cc.court_id = c.id
        GROUP BY cs.id
        ORDER BY cs.status ASC, cs.name ASC
        '''
    ).fetchall()
    consumer_rows = [
        dict(row)
        for row in conn.execute(
            '''
            SELECT id, slug, name, category, provider, source_url,
                   access_status, last_sync_at, notes, is_active
            FROM consumer_data_sources
            WHERE is_active = 1
            ORDER BY category, name
            '''
        ).fetchall()
    ]
    return {
        'jail_sources': [dict(row) for row in jail_rows],
        'court_sources': [dict(row) for row in court_rows],
        'consumer_sources': consumer_rows,
    }


def _daily_brief_context(conn: sqlite3.Connection) -> dict:
    """Build the shared daily-brief payload for the page and RSS feed."""
    jail = _jail_wire_context(conn)
    court = _court_wire_context(conn)
    consumer = consumer_protection_context(conn)
    sources = _data_sources_context(conn)
    generated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    return {
        'date': generated_at.date().isoformat(),
        'generated_at': generated_at,
        'jail': jail,
        'court': court,
        'consumer': consumer,
        'sources': sources,
    }


def _jail_booking_admin_context(conn, county_filter='', status_filter='current', q=''):
    public_context = _jail_booking_public_context(
        conn,
        county_filter=county_filter,
        status_filter=status_filter,
        q=q,
    )
    sources = conn.execute(
        '''
        SELECT
            s.*,
            (
                SELECT COUNT(*)
                FROM jail_bookings jb
                WHERE jb.source_id = s.id
                  AND COALESCE(jb.is_current, 1) = 1
            ) AS current_count,
            (
                SELECT COUNT(*)
                FROM jail_bookings jb
                WHERE jb.source_id = s.id
                  AND datetime(COALESCE(jb.booking_at, jb.first_seen_at, jb.created_at)) >= datetime('now', '-24 hours')
            ) AS new_24h_count
        FROM jail_booking_sources s
        WHERE COALESCE(s.is_enabled, 1) = 1
          AND COALESCE(s.is_featured, 0) = 1
        ORDER BY COALESCE(s.is_featured, 0) DESC, s.county_name ASC
        '''
    ).fetchall()
    public_context['source_rows'] = [_decorate_jail_booking_source_row(row) for row in sources]
    return public_context


def _jail_roster_directory_cards():
    counties = []
    for slug, meta in COUNTY_DIRECTORY.items():
        roster_url = (meta.get('roster_url') or '').strip()
        counties.append({
            'slug': slug,
            'name': meta['name'],
            'roster_url': roster_url or None,
            'phone': meta.get('phone') or 'Call county detention center',
            'has_online_roster': bool(meta.get('has_online_roster')),
            'public_bookings_href': (
                url_for('detention.jail_bookings_county', county_slug=slug)
                if slug in MAJOR_JAIL_BOOKING_COUNTIES
                else None
            ),
        })
    counties.sort(key=lambda item: item['name'])
    online_count = sum(1 for item in counties if item['has_online_roster'])
    return {
        'counties': counties,
        'online_count': online_count,
        'phone_only_count': len(counties) - online_count,
    }


register_detention_blueprint(
    app,
    get_db=get_db,
    booking_context_loader=_jail_booking_public_context,
    roster_directory_loader=_jail_roster_directory_cards,
)


def _parse_roundup_date(value):
    if not value:
        return None
    raw = str(value).strip()
    for fmt in ('%Y-%m-%d', '%m/%d/%y', '%m/%d/%Y'):
        try:
            return datetime.strptime(raw, fmt).date()
        except (TypeError, ValueError):
            continue
    return None


def _record_roundup_date_sql(column_name: str) -> str:
    return f"""
        CASE
            WHEN {column_name} GLOB '[0-9][0-9]/[0-9][0-9]/[0-9][0-9]' THEN
                '20' || substr({column_name}, 7, 2) || '-' || substr({column_name}, 1, 2) || '-' || substr({column_name}, 4, 2)
            WHEN {column_name} GLOB '[0-9][0-9]/[0-9][0-9]/[0-9][0-9][0-9][0-9]' THEN
                substr({column_name}, 7, 4) || '-' || substr({column_name}, 1, 2) || '-' || substr({column_name}, 4, 2)
            WHEN {column_name} GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' THEN
                substr({column_name}, 1, 10)
            ELSE NULL
        END
    """


def _annual_roundup_years(conn):
    record_date_sql = _record_roundup_date_sql('date')
    rows = conn.execute(
        f"""
        SELECT DISTINCT substr(record_date, 1, 4) AS year
        FROM (
            SELECT {record_date_sql} AS record_date
            FROM records
        )
        WHERE record_date IS NOT NULL
          AND substr(record_date, 1, 4) GLOB '[0-9][0-9][0-9][0-9]'
        ORDER BY year DESC
        """
    ).fetchall()
    years = {int(row['year']) for row in rows if row['year']}

    for row in conn.execute(
        """
        SELECT incident_date
        FROM posts
        WHERE incident_date IS NOT NULL
          AND incident_date != ''
        """
    ).fetchall():
        parsed = _parse_roundup_date(row['incident_date'])
        if parsed:
            years.add(parsed.year)

    return sorted(years, reverse=True)


def _annual_roundup_context(conn, year: int):
    year_text = str(year)
    record_date_sql = _record_roundup_date_sql('date')

    post_dates = []
    for row in conn.execute(
        """
        SELECT incident_date
        FROM posts
        WHERE incident_date IS NOT NULL
          AND incident_date != ''
        """
    ).fetchall():
        parsed = _parse_roundup_date(row['incident_date'])
        if parsed and parsed.year == year:
            post_dates.append(parsed)
    post_count = len(post_dates)

    record_count = conn.execute(
        f"SELECT COUNT(*) FROM records WHERE substr({record_date_sql}, 1, 4) = ?",
        (year_text,),
    ).fetchone()[0]
    if not post_count and not record_count:
        return None

    range_row = conn.execute(
        f"""
        SELECT MIN(record_date) AS start_date,
               MAX(record_date) AS end_date
        FROM (
            SELECT {record_date_sql} AS record_date
            FROM records
        )
        WHERE substr(record_date, 1, 4) = ?
        """,
        (year_text,),
    ).fetchone()

    top_counties = []
    for row in conn.execute(
        f"""
        SELECT county, COUNT(*) AS count
        FROM records
        WHERE substr({record_date_sql}, 1, 4) = ?
          AND county IS NOT NULL
          AND county != ''
        GROUP BY county
        ORDER BY count DESC, county ASC
        LIMIT 8
        """,
        (year_text,),
    ).fetchall():
        slug = _county_slug_for_name(row['county'])
        top_counties.append({
            'name': row['county'],
            'slug': slug,
            'count': row['count'],
        })

    top_incidents = conn.execute(
        f"""
        SELECT COALESCE(NULLIF(incident_type, ''), NULLIF(incident, ''), 'Incident') AS name,
               COUNT(*) AS count
        FROM records
        WHERE substr({record_date_sql}, 1, 4) = ?
        GROUP BY COALESCE(NULLIF(incident_type, ''), NULLIF(incident, ''), 'Incident')
        ORDER BY count DESC, name ASC
        LIMIT 8
        """,
        (year_text,),
    ).fetchall()

    top_patterns = []
    for pattern in PATTERN_DEFINITIONS.values():
        clause, params = _pattern_clause(pattern['slug'], 'records')
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS count
            FROM records
            WHERE substr({record_date_sql}, 1, 4) = ?
              AND {clause}
            """,
            [year_text, *params],
        ).fetchone()
        count = row['count'] if row else 0
        if count:
            top_patterns.append({
                'label': pattern['label'],
                'slug': pattern['slug'],
                'count': count,
            })
    top_patterns.sort(key=lambda item: (-item['count'], item['label']))
    top_patterns = top_patterns[:6]

    related_posts = conn.execute(
        """
        SELECT slug, title, excerpt, created_at
        FROM blog_posts
        WHERE published = 1
          AND substr(created_at, 1, 4) = ?
        ORDER BY COALESCE(updated_at, created_at) DESC
        LIMIT 6
        """,
        (year_text,),
    ).fetchall()

    current_year = datetime.utcnow().year
    record_start_date = range_row['start_date'] if range_row and range_row['start_date'] else None
    record_end_date = range_row['end_date'] if range_row and range_row['end_date'] else None
    post_start_date = min(post_dates).isoformat() if post_dates else None
    post_end_date = max(post_dates).isoformat() if post_dates else None
    start_date = min(filter(None, [record_start_date, post_start_date]), default=None)
    end_date = max(filter(None, [record_end_date, post_end_date]), default=None)
    partial_label = f"Through {end_date}" if year == current_year and end_date else None

    return {
        'year': year,
        'title': f'Montana {year} Annual Crime and Public Safety Roundup',
        'meta_description': (
            f'Montana {year} annual roundup with top counties, public safety record totals, incident trends, and links into county, warrant, arrest, and pattern pages.'
        ),
        'canonical_url': f'{BASE_URL}/annual-roundups/{year}',
        'post_count': post_count,
        'record_count': record_count,
        'start_date': start_date,
        'end_date': end_date,
        'partial_label': partial_label,
        'top_counties': top_counties,
        'top_incidents': top_incidents,
        'top_patterns': top_patterns,
        'related_posts': related_posts,
    }


@app.route('/guides')
def guides_hub():
    conn = get_db()
    guide_cards = [
        {
            'href': f'/guides/{slug}',
            'label': guide['title'],
            'description': guide.get('meta_description') or guide.get('intro', ''),
        }
        for slug, guide in RESOURCE_GUIDES.items()
    ]
    featured_counties = _ranked_county_cards(conn, limit=6)
    annual_years = _annual_roundup_years(conn)
    conn.close()
    return render_template(
        'guides_hub.html',
        guide_cards=guide_cards,
        featured_counties=featured_counties,
        annual_years=annual_years,
        active_nav='blog',
        current_year=datetime.now().year,
    )


@app.route('/guides/<slug>')
def resource_guide(slug):
    guide = RESOURCE_GUIDES.get(slug)
    if not guide:
        return render_template('404.html'), 404

    conn = get_db()
    county_cards = []
    if guide.get('featured_counties'):
        county_cards = [COUNTY_DATA[county_slug] for county_slug in guide['featured_counties'] if county_slug in COUNTY_DATA]
    elif slug == 'montana-county-guides':
        county_cards = _ranked_county_cards(conn, limit=12)
    elif slug == 'how-to-find-montana-police-blotters':
        county_cards = _ranked_county_cards(conn, limit=10)
    elif slug == 'how-to-find-montana-warrants':
        county_cards = [COUNTY_DATA[s] for s in _WARRANT_COUNTIES if s in COUNTY_DATA]
    elif slug == 'how-to-find-montana-jail-rosters':
        county_cards = _ranked_county_cards(conn, limit=10, require_online_roster=True)
    else:
        county_cards = _ranked_county_cards(conn, limit=8)
    conn.close()

    return render_template(
        'resource_guide.html',
        guide=guide,
        slug=slug,
        county_cards=county_cards,
        active_nav='blog',
        current_year=datetime.now().year,
    )


@app.route('/annual-roundups')
def annual_roundups():
    conn = get_db()
    years = []
    for year in _annual_roundup_years(conn):
        context = _annual_roundup_context(conn, year)
        if context:
            years.append(context)
    conn.close()
    return render_template(
        'annual_roundups.html',
        years=years,
        active_nav='blog',
        current_year=datetime.now().year,
    )


@app.route('/annual-roundups/<int:year>')
def annual_roundup_year(year):
    conn = get_db()
    context = _annual_roundup_context(conn, year)
    conn.close()
    if context is None:
        return render_template('404.html'), 404
    return render_template(
        'annual_roundup_year.html',
        **context,
        active_nav='blog',
        current_year=datetime.now().year,
    )


@app.route('/counties')
def counties_directory():
    conn = get_db()
    homepage_sponsors = _homepage_sponsors_context(conn)
    post_stats = {
        row['county']: row
        for row in conn.execute(
            '''
            SELECT county, COUNT(*) AS post_count, MAX(incident_date) AS last_report
            FROM posts
            WHERE county IS NOT NULL AND county != ''
            GROUP BY county
            '''
        ).fetchall()
    }
    record_stats = {
        row['county']: row['record_count']
        for row in conn.execute(
            '''
            SELECT county, COUNT(*) AS record_count
            FROM records
            WHERE county IS NOT NULL AND county != ''
            GROUP BY county
            '''
        ).fetchall()
    }
    conn.close()

    counties = []
    for county in COUNTY_DATA.values():
        county_cities = [
            city for city in CITY_DATA.values()
            if city.get('county_slug') == county['slug']
        ]
        stats = post_stats.get(county['name'])
        counties.append({
            **county,
            'post_count': stats['post_count'] if stats else 0,
            'record_count': record_stats.get(county['name'], 0),
            'last_report': stats['last_report'] if stats else None,
            'city_count': len(county_cities),
            'county_cities': county_cities,
        })

    counties.sort(key=lambda county: (-county['post_count'], county['name']))
    return render_template(
        'counties.html',
        counties=counties,
        homepage_sponsors=homepage_sponsors,
        current_year=datetime.now().year,
    )


# ==========================================
# COUNTY PAGES
# ==========================================

COUNTY_DATA = {
    'yellowstone': {
        'slug': 'yellowstone',
        'name': 'Yellowstone',
        'seat': 'Billings',
        'phone': '406-256-2929',
        'roster_url': 'https://www.yellowstonecountymt.gov/sheriff/detention/dcsearch.asp',
        'warrant_url': 'https://www.yellowstonecountymt.gov/justicecourt/JCWarrants.asp',
        'seo_title': 'Yellowstone County Arrests, Jail Roster, and Billings Blotter',
        'og_title': 'Yellowstone County Arrests, Jail Roster, and Billings Blotter',
        'warrant_title': 'Yellowstone County Warrant Search, Billings Warrants, and Jail Roster',
        'warrant_og_title': 'Yellowstone County Warrant Search, Billings Warrants, and Jail Roster',
        'warrant_meta_description': 'Yellowstone County warrant search, Billings warrant lookup, active warrant list, and jail roster links for Yellowstone County, Montana.',
        'warrant_hero_summary': (
            "Yellowstone County warrant lookup, Billings warrant resources, active warrant list access, "
            "and jail roster links for the county's highest-intent legal searches."
        ),
        'warrant_search_targets': [
            'Yellowstone County warrants',
            'Billings warrants',
            'Yellowstone County warrant list',
            'Billings warrant lookup',
        ],
        'warrant_source_note_title': 'Billings-led warrant traffic with official county access',
        'warrant_source_note': (
            "This page is built for the searches people actually make around Billings and Yellowstone County warrants. It connects city-intent queries to the official county warrant list, detention roster, and broader Yellowstone County archive."
        ),
        'meta_description': 'Yellowstone County, Montana police blotter, arrest records, jail roster, and warrant resources for Billings, Laurel, and surrounding communities.',
        'og_description': 'Yellowstone County police blotter, arrest records, jail roster, and warrant lookup pages for Billings and the wider Yellowstone Valley.',
        'hero_summary': (
            "Billings-area police blotter coverage, Yellowstone County arrest records, jail roster links, "
            "warrant resources, and recent public safety reports for the county's busiest search market."
        ),
        'description': (
            "Yellowstone County is Montana's most populous county, home to Billings — the state's largest city. "
            "Law enforcement is handled by the Yellowstone County Sheriff's Office, the Billings Police Department, "
            "and the Laurel Police Department, among others. The county seat, Billings, sits at the junction of "
            "Interstate 90 and I-94, making it a key transit corridor that law enforcement monitors closely for "
            "drug trafficking and vehicle crime. The Yellowstone County Detention Facility is located in Billings "
            "and publishes a live inmate roster online. The county also operates a dedicated cold case unit."
        ),
        'seo_summary': [
            "This page is designed to answer the searches people actually make around Billings and Yellowstone County: police blotter, arrests, jail roster, warrants, and recent law-enforcement activity.",
            "Yellowstone is currently one of the deepest county archives on Montana Blotter, so this page can act as both a county landing page and the main internal hub for Billings, Laurel, county arrest coverage, and warrant-related searches.",
        ],
        'search_targets': [
            'Yellowstone County police blotter',
            'Billings police blotter',
            'Yellowstone County arrests',
            'Yellowstone County jail roster',
            'Yellowstone County warrants',
        ],
        'source_note_title': 'Billings-area reports plus county record links',
        'source_note': (
            "This page combines Montana Blotter archive coverage with direct links to Yellowstone County detention and warrant resources, making it the strongest local starting point for Billings and countywide record searches."
        ),
        'agencies': [
            {'name': 'Yellowstone County Sheriff\'s Office', 'type': 'sheriff', 'phone': '406-256-2929'},
            {'name': 'Billings Police Department', 'type': 'police', 'phone': '406-657-8460'},
            {'name': 'Laurel Police Department', 'type': 'police', 'phone': '406-628-4040'},
        ],
        'neighbors': [
            {'name': 'Carbon', 'slug': 'carbon'},
            {'name': 'Stillwater', 'slug': 'stillwater'},
            {'name': 'Golden Valley', 'slug': 'golden-valley'},
            {'name': 'Musselshell', 'slug': 'musselshell'},
            {'name': 'Treasure', 'slug': 'treasure'},
            {'name': 'Big Horn', 'slug': 'big-horn'},
        ],
    },
    'gallatin': {
        'slug': 'gallatin',
        'name': 'Gallatin',
        'seat': 'Bozeman',
        'phone': '406-582-2100',
        'roster_url': 'https://portal-mt-gallatin-so.centralsquarecloudgov.com/inmates',
        'warrant_url': None,
        'seo_title': 'Gallatin County Arrests, Bozeman Blotter, and Jail Roster',
        'og_title': 'Gallatin County Arrests, Bozeman Blotter, and Jail Roster',
        'warrant_title': 'Gallatin County Warrant Search, Bozeman Warrants, and Jail Roster',
        'warrant_og_title': 'Gallatin County Warrant Search, Bozeman Warrants, and Jail Roster',
        'warrant_meta_description': 'Gallatin County warrant search guide for Bozeman, Belgrade, and surrounding communities, with court portal and sheriff contact steps.',
        'warrant_hero_summary': (
            "Gallatin County warrant search guidance for Bozeman-area users, with the fastest path into "
            "state court lookup tools, sheriff contact, and detention follow-up resources."
        ),
        'warrant_search_targets': [
            'Gallatin County warrants',
            'Bozeman warrants',
            'Gallatin County warrant search',
            'Bozeman warrant lookup',
        ],
        'warrant_source_note_title': 'Bozeman-focused warrant guide without a county list',
        'warrant_source_note': (
            "Gallatin County does not currently publish a dedicated county warrant list, so this page is optimized as a step-by-step lookup guide for Bozeman and Gallatin County users who need the court portal, sheriff contact, and jail roster in one place."
        ),
        'meta_description': 'Gallatin County, Montana police blotter, arrest records, jail roster links, and public safety reports for Bozeman, Belgrade, and surrounding communities.',
        'og_description': 'Gallatin County police blotter, arrest records, and jail roster resources for Bozeman and the wider Gallatin Valley.',
        'hero_summary': (
            "Bozeman-area police blotter coverage, Gallatin County arrest records, jail roster links, "
            "and recent public safety reports for one of Montana's fastest-growing counties."
        ),
        'description': (
            "Gallatin County, home to Bozeman and Montana State University, is one of the fastest-growing counties "
            "in the United States. The Gallatin County Sheriff's Office patrols the unincorporated areas of the county, "
            "while the Bozeman Police Department covers the city. West Yellowstone, at the north entrance to Yellowstone "
            "National Park, is also in Gallatin County and sees significant seasonal traffic and related law enforcement "
            "activity. The county has seen a rise in property crime and traffic incidents in step with its rapid population "
            "growth, and drug enforcement has become an increasing priority as meth and fentanyl distribution networks "
            "have expanded into the Bozeman area."
        ),
        'seo_summary': [
            "Gallatin County serves overlapping search intent from users looking for Bozeman police activity, county arrest coverage, jail information, and broader public safety reporting tied to the county's rapid growth.",
            "This page is built to capture those county-level searches while pushing users into Bozeman, Belgrade, and other city pages when they need a narrower local record trail than the county archive alone can provide.",
        ],
        'search_targets': [
            'Gallatin County police blotter',
            'Bozeman police blotter',
            'Gallatin County arrests',
            'Gallatin County jail roster',
            'Belgrade police blotter',
        ],
        'source_note_title': 'Bozeman-led county coverage with detention links',
        'source_note': (
            "Montana Blotter uses Gallatin County report coverage as the main archive layer here, then routes readers into Bozeman-area city pages and the official county detention roster for current inmate checks."
        ),
        'agencies': [
            {'name': 'Gallatin County Sheriff\'s Office', 'type': 'sheriff', 'phone': '406-582-2100'},
            {'name': 'Bozeman Police Department', 'type': 'police', 'phone': '406-582-2000'},
            {'name': 'West Yellowstone Police Department', 'type': 'police', 'phone': '406-646-7600'},
        ],
        'neighbors': [
            {'name': 'Park', 'slug': 'park'},
            {'name': 'Meagher', 'slug': 'meagher'},
            {'name': 'Broadwater', 'slug': 'broadwater'},
            {'name': 'Jefferson', 'slug': 'jefferson'},
            {'name': 'Madison', 'slug': 'madison'},
        ],
    },
    'hill': {
        'slug': 'hill',
        'name': 'Hill',
        'seat': 'Havre',
        'phone': '406-265-5481',
        'roster_url': None,
        'warrant_url': None,
        'seo_title': 'Hill County Arrests, Havre Police Blotter, and Jail Roster',
        'og_title': 'Hill County Arrests, Havre Police Blotter, and Jail Roster',
        'warrant_title': 'Hill County Warrant Search, Havre Arrests, and Jail Lookup',
        'warrant_og_title': 'Hill County Warrant Search, Havre Arrests, and Jail Lookup',
        'warrant_meta_description': 'Hill County warrant search guide for Havre-area readers, with statewide court lookup, sheriff contact steps, and jail follow-up resources.',
        'warrant_hero_summary': (
            "Hill County warrant lookup guidance for Havre-area users, "
            "with the court portal, sheriff contact path, and detention follow-up links in one place."
        ),
        'warrant_search_targets': [
            'Hill County warrants',
            'Havre warrants',
            'Hill County warrant search',
            'Havre warrant lookup',
        ],
        'warrant_source_note_title': 'Hi-Line warrant guide tied to Havre search demand',
        'warrant_source_note': (
            "Hill County does not publish a dedicated live warrant list, so this page is built as a practical lookup path for Havre and Hi-Line readers who need court search steps and sheriff contact details."
        ),
        'meta_description': 'Hill County, Montana police blotter, Havre arrests, jail roster links, and public safety reports for Hi-Line readers.',
        'og_description': 'Hill County police blotter, Havre arrests, jail roster resources, and public safety reports for north-central Montana.',
        'hero_summary': (
            "Havre-led police blotter coverage, Hill County arrest records, jail roster links, "
            "and recent public safety reporting from Montana's Hi-Line."
        ),
        'description': (
            "Hill County sits along Montana's Hi-Line near the Canadian border and is anchored by Havre, the county "
            "seat and largest city. The Hill County Sheriff's Office works alongside the Havre Police Department to "
            "cover a large rural footprint, cross-border highway traffic, and the regional hub around Montana State "
            "University-Northern. Montana Blotter receives regular Havre Police activity, making Hill County one of "
            "the most visible county archives on the site today."
        ),
        'seo_summary': [
            "Hill County already has deeper archive coverage than most people would expect, especially because Havre activity feeds directly into the county story.",
            "This page is structured to capture Hi-Line searches around Havre police activity, Hill County arrests, and jail-roster lookups before routing readers into detention and warrant follow-up paths.",
        ],
        'search_targets': [
            'Hill County police blotter',
            'Havre police blotter',
            'Hill County arrests',
            'Hill County jail roster',
            'Havre arrests',
        ],
        'source_note_title': 'Hi-Line county archive with Havre-led local intent',
        'source_note': (
            "Montana Blotter uses Hill County as the county hub for Havre-driven report coverage, then routes readers into detention, warrants, and nearby city pages when they need a narrower follow-up path."
        ),
        'agencies': [
            {'name': 'Hill County Sheriff\'s Office', 'type': 'sheriff', 'phone': '406-265-5481'},
            {'name': 'Havre Police Department', 'type': 'police', 'phone': '406-265-4397'},
        ],
        'neighbors': [
            {'name': 'Liberty', 'slug': 'liberty'},
            {'name': 'Chouteau', 'slug': 'chouteau'},
            {'name': 'Blaine', 'slug': 'blaine'},
            {'name': 'Phillips', 'slug': 'phillips'},
        ],
        'jail_roster_href': '/jail-bookings/hill',
        'jail_roster_label': 'Havre Daily Roster',
    },
    'carbon': {
        'slug': 'carbon',
        'name': 'Carbon',
        'seat': 'Red Lodge',
        'phone': '406-446-1234',
        'roster_url': 'https://carbonmt.gov/sheriff/',
        'warrant_url': None,
        'seo_title': 'Carbon County Arrests, Red Lodge Blotter, and Jail Resources',
        'og_title': 'Carbon County Arrests, Red Lodge Blotter, and Jail Resources',
        'warrant_title': 'Carbon County Warrant Search, Red Lodge Arrests, and Jail Links',
        'warrant_og_title': 'Carbon County Warrant Search, Red Lodge Arrests, and Jail Links',
        'warrant_meta_description': 'Carbon County warrant search guide for Red Lodge and Bridger readers, with sheriff contact, statewide court lookup, and detention links.',
        'warrant_hero_summary': (
            "Carbon County warrant lookup guidance for Red Lodge-area readers, "
            "with the fastest path into sheriff contact, statewide court search, and jail follow-up."
        ),
        'warrant_search_targets': [
            'Carbon County warrants',
            'Red Lodge warrants',
            'Carbon County warrant search',
            'Red Lodge warrant lookup',
        ],
        'warrant_source_note_title': 'Mountain-corridor warrant guide with county follow-up paths',
        'warrant_source_note': (
            "Carbon County does not publish a dedicated live warrant list, so this page is built to catch Red Lodge and Carbon County warrant searches and route them into the sheriff office, court portal, and detention workflow."
        ),
        'meta_description': 'Carbon County, Montana police blotter, Red Lodge arrests, jail resources, and public safety pages for the Beartooth foothills.',
        'og_description': 'Carbon County police blotter, Red Lodge arrests, jail resources, and public safety pages for south-central Montana.',
        'hero_summary': (
            "Red Lodge-area blotter coverage, Carbon County arrest resources, jail links, "
            "and public safety reporting for the Beartooth foothills and surrounding communities."
        ),
        'description': (
            "Carbon County covers Red Lodge, Bridger, Joliet, and the Beartooth foothills in south-central Montana. "
            "The Carbon County Sheriff's Office works with Red Lodge Police and nearby local agencies across a region "
            "that blends rural highway traffic, tourism, and mountain recreation. Montana Blotter already carries a "
            "small amount of Carbon County activity through CrimeMapping-connected agency coverage, and this county "
            "page creates a stable landing point as that archive grows."
        ),
        'seo_summary': [
            "Carbon County is a strategic second-tier county because Red Lodge and the broader mountain corridor create strong branded search intent even before the archive gets deep.",
            "This page is built to answer Carbon County blotter, Red Lodge arrest, and jail-resource searches first, then grow into a larger county archive over time.",
        ],
        'search_targets': [
            'Carbon County police blotter',
            'Red Lodge police blotter',
            'Carbon County arrests',
            'Carbon County jail roster',
            'Red Lodge arrests',
        ],
        'source_note_title': 'Red Lodge-led county page with detention follow-up',
        'source_note': (
            "Montana Blotter uses this page as the Carbon County hub for Red Lodge and nearby communities, then routes readers into detention tools, neighboring county pages, and city-level follow-up where available."
        ),
        'agencies': [
            {'name': 'Carbon County Sheriff\'s Office', 'type': 'sheriff', 'phone': '406-446-1234'},
            {'name': 'Red Lodge Police Department', 'type': 'police', 'phone': '406-446-1234'},
            {'name': 'Bridger Police Department', 'type': 'police', 'phone': '406-662-3676'},
        ],
        'neighbors': [
            {'name': 'Yellowstone', 'slug': 'yellowstone'},
            {'name': 'Stillwater', 'slug': 'stillwater'},
            {'name': 'Big Horn', 'slug': 'big-horn'},
            {'name': 'Park', 'slug': 'park'},
            {'name': 'Sweet Grass', 'slug': 'sweet-grass'},
        ],
    },
    'missoula': {
        'slug': 'missoula',
        'name': 'Missoula',
        'seat': 'Missoula',
        'phone': '406-258-4780',
        'roster_url': 'https://webapps.missoulacounty.us/jailroster/Inmates',
        'warrant_url': None,
        'seo_title': 'Missoula County Arrests, Jail Roster, and Police Blotter',
        'og_title': 'Missoula County Arrests, Jail Roster, and Police Blotter',
        'warrant_title': 'Missoula County Warrant Search, Jail Roster, and Court Lookup',
        'warrant_og_title': 'Missoula County Warrant Search, Jail Roster, and Court Lookup',
        'warrant_meta_description': 'Missoula County warrant search guide with steps for Missoula warrant lookup, court portal searches, and jail roster follow-up.',
        'warrant_hero_summary': (
            "Missoula County warrant lookup guidance, Missoula-area court search steps, "
            "and detention follow-up resources for western Montana users."
        ),
        'warrant_search_targets': [
            'Missoula County warrants',
            'Missoula warrants',
            'Missoula County warrant search',
            'Missoula warrant lookup',
        ],
        'warrant_source_note_title': 'Missoula-first warrant guide with county detention follow-up',
        'warrant_source_note': (
            "Missoula County has strong warrant-related search demand even without a county-published list. This page is designed to capture those searches and route readers into the statewide court portal, Missoula County detention tools, and broader county coverage."
        ),
        'meta_description': 'Missoula County, Montana police blotter, arrest records, jail roster links, and recent public safety reports for Missoula and surrounding communities.',
        'og_description': 'Missoula County police blotter, arrest records, and jail roster resources for western Montana readers.',
        'hero_summary': (
            "Missoula police blotter coverage, Missoula County arrest records, jail roster links, "
            "and recent public safety reports for western Montana's largest urban center."
        ),
        'description': (
            "Missoula County is home to the University of Montana and the city of Missoula, western Montana's largest "
            "urban center. The Missoula County Sheriff's Office and Missoula Police Department are the primary law "
            "enforcement agencies. In 2024, the Missoula Police Department reported a 9.9% decrease in felony violent "
            "crime, including 36 robberies, 357 assaults, and 2 homicides — though theft and disorderly conduct "
            "increased. The county also has an active drug task force that seized nearly 40,000 dosage units of "
            "fentanyl in 2024. The Missoula County Detention Center publishes a real-time inmate roster updated "
            "throughout the day."
        ),
        'seo_summary': [
            "Missoula County has stronger brand and search demand than its current archive depth would suggest, so this page needs to answer the obvious practical searches first: police blotter, arrests, jail roster, and recent county activity.",
            "The goal here is to make Missoula County a durable search landing page now, then let the archive deepen underneath it over time as more local reporting and linked records are added.",
        ],
        'search_targets': [
            'Missoula police blotter',
            'Missoula County police blotter',
            'Missoula County arrests',
            'Missoula County jail roster',
            'Missoula recent arrests',
        ],
        'source_note_title': 'Missoula-centered archive with live detention links',
        'source_note': (
            "This page combines Montana Blotter's Missoula-area reporting with direct access to the Missoula County detention roster so readers can move from summaries into current inmate and court follow-up workflows."
        ),
        'agencies': [
            {'name': 'Missoula County Sheriff\'s Office', 'type': 'sheriff', 'phone': '406-258-4780'},
            {'name': 'Missoula Police Department', 'type': 'police', 'phone': '406-552-6300'},
        ],
        'neighbors': [
            {'name': 'Ravalli', 'slug': 'ravalli'},
            {'name': 'Mineral', 'slug': 'mineral'},
            {'name': 'Powell', 'slug': 'powell'},
            {'name': 'Lake', 'slug': 'lake'},
            {'name': 'Sanders', 'slug': 'sanders'},
            {'name': 'Granite', 'slug': 'granite'},
        ],
    },
    'cascade': {
        'slug': 'cascade',
        'name': 'Cascade',
        'seat': 'Great Falls',
        'phone': '406-454-6840',
        'roster_url': 'https://www.cascadecountymt.gov/314/Inmate-Roster',
        'warrant_url': 'https://greatfallsmt.net/municipalcourt/warrants-list',
        'seo_title': 'Cascade County Arrests, Great Falls Warrants, and Jail Roster',
        'og_title': 'Cascade County Arrests, Great Falls Warrants, and Jail Roster',
        'warrant_title': 'Cascade County Warrant Search, Great Falls Warrants, and Jail Roster',
        'warrant_og_title': 'Cascade County Warrant Search, Great Falls Warrants, and Jail Roster',
        'warrant_meta_description': 'Cascade County warrant search, Great Falls warrant list, active warrant lookup, and jail roster links for Cascade County, Montana.',
        'warrant_hero_summary': (
            "Cascade County warrant lookup, Great Falls warrant list access, "
            "and county jail roster links for north-central Montana legal searches."
        ),
        'warrant_search_targets': [
            'Cascade County warrants',
            'Great Falls warrants',
            'Cascade County warrant list',
            'Great Falls warrant lookup',
        ],
        'warrant_source_note_title': 'Great Falls warrant demand backed by a live city list',
        'warrant_source_note': (
            "This is one of the stronger warrant pages on the site because Great Falls has both clear city-level search demand and a live warrant resource. The page ties that into Cascade County detention and county archive links."
        ),
        'meta_description': 'Cascade County, Montana police blotter, arrest records, Great Falls warrant lookup, jail roster links, and recent public safety reports.',
        'og_description': 'Cascade County police blotter, arrest records, Great Falls warrant resources, and jail roster links for north-central Montana.',
        'hero_summary': (
            "Great Falls and Cascade County police blotter coverage, arrest records, jail roster links, "
            "and warrant resources for one of north-central Montana's highest-interest public safety markets."
        ),
        'description': (
            "Cascade County is home to Great Falls, Montana's third-largest city and the county seat. The county is "
            "served by the Cascade County Sheriff's Office and the Great Falls Police Department. Great Falls sits "
            "along the Missouri River and is a regional hub for north-central Montana. Malmstrom Air Force Base, "
            "located within the city, brings a substantial military population to the area. The Great Falls Municipal "
            "Court publishes an active warrant list online. Cascade County Detention Center maintains a public inmate "
            "roster with current bookings."
        ),
        'seo_summary': [
            "Cascade County captures a mix of county-level and Great Falls-specific search intent, so this page is built to serve both users looking for a county archive and users trying to find warrant, arrest, and jail information tied to Great Falls.",
            "Because Cascade has both active warrant and detention links plus a growing report archive, it is one of the better candidates on the site for ranking across multiple practical query types instead of just a single blotter term.",
        ],
        'search_targets': [
            'Cascade County police blotter',
            'Great Falls police blotter',
            'Cascade County arrests',
            'Cascade County jail roster',
            'Great Falls warrants',
        ],
        'source_note_title': 'Great Falls-centered coverage with official county links',
        'source_note': (
            "Montana Blotter surfaces recent Cascade County reporting and connects it to the official Cascade detention roster and Great Falls warrant list so readers can move from summaries into the underlying public-record systems."
        ),
        'agencies': [
            {'name': 'Cascade County Sheriff\'s Office', 'type': 'sheriff', 'phone': '406-454-6840'},
            {'name': 'Great Falls Police Department', 'type': 'police', 'phone': '406-455-8500'},
        ],
        'neighbors': [
            {'name': 'Chouteau', 'slug': 'chouteau'},
            {'name': 'Judith Basin', 'slug': 'judith-basin'},
            {'name': 'Meagher', 'slug': 'meagher'},
            {'name': 'Lewis and Clark', 'slug': 'lewis-and-clark'},
            {'name': 'Teton', 'slug': 'teton'},
        ],
    },
    'flathead': {
        'slug': 'flathead',
        'name': 'Flathead',
        'seat': 'Kalispell',
        'phone': '406-758-5610',
        'roster_url': 'https://apps.flathead.mt.gov/jailroster/',
        'warrant_url': 'https://apps.flathead.mt.gov/warrants/warrants_list.php',
        'seo_title': 'Flathead County Blotter, Warrants, Arrests, and Jail Roster',
        'og_title': 'Flathead County Blotter, Warrants, Arrests, and Jail Roster',
        'warrant_title': 'Flathead County Warrant Search, Kalispell Warrants, and Jail Roster',
        'warrant_og_title': 'Flathead County Warrant Search, Kalispell Warrants, and Jail Roster',
        'warrant_meta_description': 'Flathead County warrant search, Kalispell warrant lookup, active warrant list, and jail roster links for Whitefish, Kalispell, and the Flathead Valley.',
        'warrant_hero_summary': (
            "Flathead County warrant lookup, Kalispell-area warrant list access, "
            "and jail roster links for the broader Flathead Valley search market."
        ),
        'warrant_search_targets': [
            'Flathead County warrants',
            'Kalispell warrants',
            'Flathead County warrant list',
            'Whitefish warrants',
        ],
        'warrant_source_note_title': 'Flathead Valley warrant traffic with county list access',
        'warrant_source_note': (
            "Flathead County is one of the best warrant targets on the site because county-level and city-level searches overlap heavily across Kalispell, Whitefish, and Columbia Falls. This page is the county anchor for that traffic."
        ),
        'meta_description': 'Flathead County, Montana police blotter, arrest records, jail roster, and warrant resources for Kalispell, Whitefish, and Columbia Falls.',
        'og_description': 'Flathead County police blotter, arrest records, warrant lookup, and jail roster coverage for Kalispell, Whitefish, and the Flathead Valley.',
        'hero_summary': (
            "Flathead Valley police blotter coverage, arrest records, jail roster links, and warrant resources "
            "for Kalispell, Whitefish, Columbia Falls, and the wider northwest Montana search market."
        ),
        'description': (
            "Flathead County is located in northwest Montana and includes Kalispell, Whitefish, and Columbia Falls. "
            "It borders Glacier National Park to the east and Flathead Lake — the largest natural freshwater lake west "
            "of the Mississippi — to the south. The Flathead County Sheriff's Office and Kalispell Police Department "
            "are the primary agencies. The county's outdoor recreation economy and proximity to the Canadian border "
            "create unique law enforcement challenges. The Flathead Beacon newspaper publishes a detailed daily police "
            "blotter. Flathead County offers a public warrant list and live inmate roster online."
        ),
        'seo_summary': [
            "Flathead County supports some of the strongest local-intent queries in Montana because people often search at both the county and city level for Kalispell, Whitefish, and Columbia Falls police activity.",
            "This page is built as the main Flathead Valley records hub, with internal paths into city pages, county arrest coverage, the live jail roster, and the official county warrant list for users who need more than a headline summary.",
        ],
        'search_targets': [
            'Flathead County police blotter',
            'Kalispell police blotter',
            'Whitefish police blotter',
            'Flathead County jail roster',
            'Flathead County warrants',
        ],
        'source_note_title': 'Flathead Valley archive plus county warrant and roster links',
        'source_note': (
            "This page ties Montana Blotter coverage to Flathead County's official warrant and detention tools while also routing readers into Kalispell, Whitefish, and Columbia Falls pages for narrower local search intent."
        ),
        'agencies': [
            {'name': 'Flathead County Sheriff\'s Office', 'type': 'sheriff', 'phone': '406-758-5610'},
            {'name': 'Kalispell Police Department', 'type': 'police', 'phone': '406-758-7780'},
            {'name': 'Whitefish Police Department', 'type': 'police', 'phone': '406-863-2420'},
            {'name': 'Columbia Falls Police Department', 'type': 'police', 'phone': '406-892-2222'},
        ],
        'neighbors': [
            {'name': 'Lake', 'slug': 'lake'},
            {'name': 'Lincoln', 'slug': 'lincoln'},
            {'name': 'Sanders', 'slug': 'sanders'},
            {'name': 'Glacier', 'slug': 'glacier'},
            {'name': 'Pondera', 'slug': 'pondera'},
        ],
    },
    'lewis-and-clark': {
        'slug': 'lewis-and-clark',
        'name': 'Lewis and Clark',
        'seat': 'Helena',
        'phone': '406-447-8270',
        'roster_url': 'https://www.lccountymt.gov/Sheriff/Detention-Center',
        'warrant_url': 'https://www.helenamt.gov/Departments/Municipal-Court/Arrest-Warrants-Defendants-in-Custody',
        'seo_title': 'Lewis and Clark County Blotter, Helena Warrants, and Jail Roster',
        'og_title': 'Lewis and Clark County Blotter, Helena Warrants, and Jail Roster',
        'warrant_title': 'Lewis and Clark County Warrant Search, Helena Warrants, and Jail Roster',
        'warrant_og_title': 'Lewis and Clark County Warrant Search, Helena Warrants, and Jail Roster',
        'warrant_meta_description': 'Lewis and Clark County warrant search, Helena warrant lookup, active warrant list, and jail roster links for the capital region.',
        'warrant_hero_summary': (
            "Lewis and Clark County warrant lookup, Helena warrant list access, "
            "and jail roster links for one of Montana's strongest city-plus-county legal search markets."
        ),
        'warrant_search_targets': [
            'Lewis and Clark County warrants',
            'Helena warrants',
            'Helena warrant list',
            'Lewis and Clark warrant search',
        ],
        'warrant_source_note_title': 'Helena warrant traffic with county detention follow-up',
        'warrant_source_note': (
            "This page serves both Helena and Lewis and Clark County warrant searches, then routes readers into the county detention roster and Helena police coverage for broader follow-up context."
        ),
        'meta_description': 'Lewis and Clark County, Montana police blotter, arrest records, Helena warrant lookup, jail roster links, and recent public safety reports.',
        'og_description': 'Lewis and Clark County police blotter, Helena warrant resources, arrest records, and jail roster links.',
        'hero_summary': (
            "Helena-area police blotter coverage, Lewis and Clark County arrest records, jail roster links, "
            "and warrant resources for Montana's capital-region search traffic."
        ),
        'description': (
            "Lewis and Clark County is the home of Helena, Montana's state capital. As the seat of state government, "
            "the county hosts the Montana Legislature, the Governor's office, and numerous state agencies. The Lewis "
            "and Clark County Sheriff's Office and Helena Police Department are the primary law enforcement agencies. "
            "The Helena Municipal Court publishes a list of active arrest warrants and defendants in custody online. "
            "Montana Blotter currently receives daily activity reports directly from the Helena Police Department, "
            "making Lewis and Clark County one of our most consistently covered areas."
        ),
        'seo_summary': [
            "Lewis and Clark County is one of the site's more consistent archives, and it benefits from a clear overlap between county-level search intent and Helena-specific searches around police activity, warrants, and arrests.",
            "Because the county already has both detention and warrant resources online, this page can compete for more practical high-intent queries than a standard county blotter page that only summarizes reports.",
        ],
        'search_targets': [
            'Lewis and Clark County police blotter',
            'Helena police blotter',
            'Lewis and Clark County arrests',
            'Helena warrants',
            'Lewis and Clark County jail roster',
        ],
        'source_note_title': 'Helena report coverage plus warrant and jail resources',
        'source_note': (
            "Montana Blotter pairs Helena-area report coverage with the Lewis and Clark detention roster and Helena warrant resource so readers can move from daily activity into official follow-up sources."
        ),
        'agencies': [
            {'name': 'Lewis and Clark County Sheriff\'s Office', 'type': 'sheriff', 'phone': '406-447-8270'},
            {'name': 'Helena Police Department', 'type': 'police', 'phone': '406-442-3233'},
            {'name': 'East Helena Police Department', 'type': 'police', 'phone': '406-227-8222'},
        ],
        'neighbors': [
            {'name': 'Cascade', 'slug': 'cascade'},
            {'name': 'Meagher', 'slug': 'meagher'},
            {'name': 'Broadwater', 'slug': 'broadwater'},
            {'name': 'Jefferson', 'slug': 'jefferson'},
            {'name': 'Powell', 'slug': 'powell'},
            {'name': 'Teton', 'slug': 'teton'},
        ],
    },
    'silver-bow': {
        'slug': 'silver-bow',
        'name': 'Silver Bow',
        'seat': 'Butte',
        'phone': '406-497-1120',
        'roster_url': 'https://co.silverbow.mt.us/3274/Detention-Center',
        'warrant_url': None,
        'description': (
            "Silver Bow County is a consolidated city-county government — the City and County of Butte-Silver Bow — "
            "making it one of the few such unified governments in the western United States. Butte has a rich mining "
            "history and is home to the Berkeley Pit Superfund site. The Butte-Silver Bow Law Enforcement Division "
            "handles both municipal and county law enforcement functions. The Silver Bow County Detention Center "
            "maintains inmate booking information. Butte is located at the junction of I-90 and I-15, making it a "
            "significant node in Montana's highway network and a transit point for drug trafficking routes."
        ),
        'agencies': [
            {'name': 'Butte-Silver Bow Law Enforcement', 'type': 'police', 'phone': '406-497-1120'},
        ],
        'neighbors': [
            {'name': 'Deer Lodge', 'slug': 'deer-lodge'},
            {'name': 'Jefferson', 'slug': 'jefferson'},
            {'name': 'Beaverhead', 'slug': 'beaverhead'},
            {'name': 'Madison', 'slug': 'madison'},
            {'name': 'Granite', 'slug': 'granite'},
        ],
    },
}


def _ensure_county_shells():
    for county_name in config.MONTANA_COUNTIES:
        slug = _slugify_key(county_name)
        if slug in COUNTY_DATA:
            continue

        directory = COUNTY_DIRECTORY.get(slug, {})
        roster_url = directory.get('roster_url')
        phone = directory.get('phone')
        roster_sentence = (
            "The county publishes an online jail roster that readers can use as a starting point for inmate status checks."
            if roster_url else
            "The county does not appear to publish a public online jail roster, so readers may need to rely on VINELink or direct sheriff contact for detention information."
        )
        COUNTY_DATA[slug] = {
            'slug': slug,
            'name': county_name,
            'seat': None,
            'phone': phone,
            'roster_url': roster_url,
            'warrant_url': None,
            'description': (
                f"{county_name} County is part of Montana Blotter's statewide public records expansion. "
                f"This county landing page is designed to connect readers to local arrest coverage, jail roster resources, warrant guidance, and any agency reporting that becomes available over time. "
                f"{roster_sentence}"
            ),
            'agencies': [
                {
                    'name': f"{county_name} County Sheriff's Office",
                    'type': 'sheriff',
                    'phone': phone,
                },
            ],
            'neighbors': [],
        }


_ensure_county_shells()


LANDING_COUNTIES = {
    'yellowstone',
    'missoula',
    'flathead',
    'gallatin',
    'cascade',
    'hill',
    'lincoln',
    'lewis-and-clark',
    'silver-bow',
    'ravalli',
}
_LANDING_UTM_KEYS = ('utm_source', 'utm_medium', 'utm_campaign', 'utm_content', 'utm_term')


@app.route('/landing/<slug>')
def county_landing_page(slug):
    """Dedicated ad landing page for priority Montana counties.

    These pages are campaign entry points, not the full county archive: they
    lead to a free account and route readers to the complete county page.
    """
    county = COUNTY_DATA.get(slug)
    if not county or slug not in LANDING_COUNTIES:
        return render_template('404.html'), 404

    utm_params = {
        key: (request.args.get(key) or '').strip()[:120]
        for key in _LANDING_UTM_KEYS
    }
    if any(utm_params.values()):
        session['signup_utms'] = {**utm_params, 'landing_slug': slug}

    conn = get_db()
    try:
        post_count = conn.execute(
            'SELECT COUNT(*) FROM posts WHERE county = ?', (county['name'],)
        ).fetchone()[0]
        record_count = conn.execute(
            'SELECT COUNT(*) FROM records WHERE county = ?', (county['name'],)
        ).fetchone()[0]
        jail_total, jail_current = conn.execute(
            '''
            SELECT COUNT(*), COALESCE(SUM(is_current), 0)
            FROM jail_bookings
            WHERE county_name = ? OR county_slug = ?
            ''',
            (county['name'], slug),
        ).fetchone()
        warrant_count = conn.execute(
            'SELECT COUNT(*) FROM warrants WHERE county = ?', (county['name'],)
        ).fetchone()[0]
        last_post = conn.execute(
            "SELECT MAX(incident_date) FROM posts WHERE county = ?", (county['name'],)
        ).fetchone()[0]
        last_record = conn.execute(
            'SELECT MAX(date) FROM records WHERE county = ?', (county['name'],)
        ).fetchone()[0]
        recent_posts = conn.execute(
            '''
            SELECT id, title, agency_name, incident_date, summary, created_at
            FROM posts
            WHERE county = ?
            ORDER BY COALESCE(incident_date, '') DESC, created_at DESC
            LIMIT 4
            ''',
            (county['name'],),
        ).fetchall()
        recent_records = conn.execute(
            '''
            SELECT date, time,
                   COALESCE(NULLIF(incident_type, ''), NULLIF(incident, ''), 'Incident') AS incident_label,
                   location
            FROM records
            WHERE county = ?
            ORDER BY date DESC, time DESC, id DESC
            LIMIT 5
            ''',
            (county['name'],),
        ).fetchall()

        # Attribute logged-in readers to the first campaign that reached them.
        # Only fill empty attribution fields so a later campaign cannot overwrite
        # the original acquisition source.
        user_id = session.get('public_user_id')
        if user_id and any(utm_params.values()):
            try:
                conn.execute(
                    '''
                    UPDATE public_users
                    SET utm_source = COALESCE(NULLIF(utm_source, ''), ?),
                        utm_medium = COALESCE(NULLIF(utm_medium, ''), ?),
                        utm_campaign = COALESCE(NULLIF(utm_campaign, ''), ?),
                        utm_content = COALESCE(NULLIF(utm_content, ''), ?),
                        utm_term = COALESCE(NULLIF(utm_term, ''), ?),
                        landing_slug = COALESCE(NULLIF(landing_slug, ''), ?)
                    WHERE id = ? AND (utm_source IS NULL OR utm_source = '')
                    ''',
                    (
                        utm_params['utm_source'],
                        utm_params['utm_medium'],
                        utm_params['utm_campaign'],
                        utm_params['utm_content'],
                        utm_params['utm_term'],
                        slug,
                        user_id,
                    ),
                )
                conn.commit()
            except sqlite3.Error:
                conn.rollback()
                current_app.logger.warning(
                    'Could not attach landing UTMs to public_user %s', user_id
                )

        # Lightweight landing-page telemetry for campaign optimization. This is
        # deliberately cheap: one indexed insert per page view, with a hashed IP
        # rather than a raw address.
        try:
            conn.execute(
                '''
                INSERT INTO landing_page_views (
                    landing_slug, utm_source, utm_medium, utm_campaign,
                    utm_content, utm_term, referrer, user_agent, ip_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''',
                (
                    slug,
                    utm_params['utm_source'],
                    utm_params['utm_medium'],
                    utm_params['utm_campaign'],
                    utm_params['utm_content'],
                    utm_params['utm_term'],
                    (request.referrer or '')[:500],
                    (request.user_agent.string or '')[:300],
                    hashlib.sha256((_client_ip() or '').encode()).hexdigest()[:16],
                ),
            )
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            current_app.logger.warning('Could not record landing page view for %s', slug)
    finally:
        conn.close()

    last_activity = max(
        (value for value in (last_post, last_record) if value),
        default=None,
    )

    register_base = url_for('auth.public_register', next='/welcome')
    register_url = register_base + (
        '&' if '?' in register_base else '?'
    ) + urllib.parse.urlencode({**utm_params, 'landing_slug': slug})
    county_url = url_for('county_page', slug=slug)

    return render_template(
        'landing_page.html',
        county=county,
        post_count=post_count,
        record_count=record_count,
        jail_total=jail_total,
        jail_current=jail_current,
        warrant_count=warrant_count,
        last_activity=last_activity,
        recent_posts=recent_posts,
        recent_records=recent_records,
        register_url=register_url,
        county_url=county_url,
        current_year=datetime.now().year,
    )


@app.route('/county/<slug>')
def county_page(slug):
    county = COUNTY_DATA.get(slug)
    if not county:
        return render_template('404.html'), 404

    page = max(1, request.args.get('page', 1, type=int))
    per_page = 10

    conn = get_db()

    count_row = conn.execute(
        'SELECT COUNT(*) FROM posts WHERE county = ?', (county['name'],)
    ).fetchone()
    post_count = count_row[0] if count_row else 0
    total_pages = max(1, (post_count + per_page - 1) // per_page)

    posts = conn.execute(
        """SELECT posts.*, blotters.county AS blotter_county
           FROM posts
           JOIN blotters ON posts.blotter_id = blotters.id
           WHERE posts.county = ?
           ORDER BY posts.incident_date DESC, posts.created_at DESC
           LIMIT ? OFFSET ?""",
        (county['name'], per_page, (page - 1) * per_page)
    ).fetchall()

    record_count = conn.execute(
        'SELECT COUNT(*) FROM records WHERE county = ?', (county['name'],)
    ).fetchone()[0]

    top_incidents = conn.execute(
        """
        SELECT COALESCE(NULLIF(incident_type, ''), 'Other') AS incident_type,
               COUNT(*) AS count
        FROM records
        WHERE county = ?
        GROUP BY COALESCE(NULLIF(incident_type, ''), 'Other')
        ORDER BY count DESC, incident_type ASC
        LIMIT 8
        """,
        (county['name'],)
    ).fetchall()

    recent_records = conn.execute(
        """
        SELECT
            records.id,
            records.date,
            records.time,
            COALESCE(NULLIF(records.incident_type, ''), NULLIF(records.incident, ''), 'Incident') AS incident_label,
            records.location,
            posts.id AS post_id
        FROM records
        LEFT JOIN posts ON posts.blotter_id = records.blotter_id
        WHERE records.county = ?
        ORDER BY records.date DESC, records.time DESC, records.id DESC
        LIMIT 8
        """,
        (county['name'],)
    ).fetchall()
    recent_records = _annotate_recent_records(conn, recent_records)

    agency_coverage = conn.execute(
        """
        SELECT COALESCE(NULLIF(agency_name, ''), 'Unknown agency') AS agency_name,
               COUNT(*) AS report_count
        FROM posts
        WHERE county = ?
        GROUP BY COALESCE(NULLIF(agency_name, ''), 'Unknown agency')
        ORDER BY report_count DESC, agency_name ASC
        LIMIT 8
        """,
        (county['name'],)
    ).fetchall()

    source_method_rows = conn.execute(
        """
        SELECT COALESCE(NULLIF(blotters.source_type, ''), 'pdf') AS source_type,
               COUNT(*) AS count
        FROM posts
        JOIN blotters ON blotters.id = posts.blotter_id
        WHERE posts.county = ?
        GROUP BY COALESCE(NULLIF(blotters.source_type, ''), 'pdf')
        ORDER BY count DESC, source_type ASC
        LIMIT 4
        """,
        (county['name'],)
    ).fetchall()

    last_row = conn.execute(
        'SELECT incident_date FROM posts WHERE county = ? ORDER BY incident_date DESC LIMIT 1',
        (county['name'],)
    ).fetchone()
    last_report = last_row['incident_date'] if last_row else None
    latest_weekly_digest = _latest_weekly_digest(conn)
    bail_ad_placements = _bail_ad_public_placements(conn, county=county['name'])

    conn.close()

    county_cities = [
        city for city in CITY_DATA.values()
        if city.get('county_slug') == county['slug']
    ]
    linked_neighbors = [
        COUNTY_DATA[neighbor['slug']]
        for neighbor in county.get('neighbors', [])
        if neighbor.get('slug') in COUNTY_DATA
    ]

    # Build pagination rel links for SEO
    pagination_rels = []
    base_canonical = f"https://mtblotter.com/county/{slug}"
    if page > 1:
        pagination_rels.append({"rel": "prev", "href": f"{base_canonical}?page={page - 1}"})
    if page < total_pages:
        pagination_rels.append({"rel": "next", "href": f"{base_canonical}?page={page + 1}"})

    # Schema.org structured data (GovernmentOrganization + Dataset).
    jsonld_organization = government_organization_ld(
        county_name=county['name'],
        slug=county['slug'],
        county_data=county,
    )
    jsonld_dataset = dataset_ld({
        'name': f"{county['name']} County Public Records — Montana Blotter",
        'description': (
            f"Arrest records, police blotter reports, and incident logs for "
            f"{county['name']} County, Montana. Updated regularly from official public records."
        ),
        'url': base_canonical if page == 1 else f"{base_canonical}?page={page}",
        'county': county['name'],
        'record_count': record_count,
        'last_report': last_report,
        'keywords': [
            f"{county['name']} County arrests",
            f"{county['name']} police blotter",
            "Montana public records",
            f"{county['name']} jail bookings",
        ],
    })

    return render_template(
        'county_page.html',
        county=county,
        posts=posts,
        post_count=post_count,
        record_count=record_count,
        top_incidents=top_incidents,
        recent_records=recent_records,
        agency_coverage=agency_coverage,
        source_methods=_source_method_rollup(source_method_rows),
        county_cities=county_cities,
        pattern_links=_pattern_links_for_county(county['slug']),
        linked_neighbors=linked_neighbors,
        bail_ad_placements=bail_ad_placements,
        last_report=last_report,
        page_last_updated=last_report,
        latest_weekly_digest=latest_weekly_digest,
        page=page,
        total_pages=total_pages,
        current_year=datetime.now().year,
        canonical_url=base_canonical if page == 1 else f"{base_canonical}?page={page}",
        pagination_rels=pagination_rels,
        jsonld_organization=jsonld_organization,
        jsonld_dataset=jsonld_dataset,
    )


def _normalize_record_date_to_iso(date_str):
    """Convert mixed-format record dates to YYYY-MM-DD for URL/display.

    Records table stores dates as 'YYYY-MM-DD' (newer) or 'MM/DD/YY' (older).
    Returns None on unparseable input.
    """
    if not date_str:
        return None
    s = str(date_str).strip()
    for fmt in ('%Y-%m-%d', '%m/%d/%y', '%m/%d/%Y', '%Y/%m/%d'):
        try:
            return datetime.strptime(s, fmt).strftime('%Y-%m-%d')
        except (ValueError, TypeError):
            continue
    return None


def _iso_to_record_date_variants(iso_date):
    """Build SQL LIKE patterns that match both YYYY-MM-DD and MM/DD/YY storage."""
    try:
        dt = datetime.strptime(iso_date, '%Y-%m-%d')
    except (ValueError, TypeError):
        return [iso_date]
    yy = dt.strftime('%y')
    mm = dt.strftime('%m')
    dd = dt.strftime('%d')
    return [iso_date, f'{mm}/{dd}/{yy}', f'{mm}/{dd}/20{yy}']


@app.route('/county/<slug>/<date>/')
def county_day_page(slug, date):
    """Per-day county blotter — long-tail SEO play.

    Captures queries like 'Gallatin County arrests April 22 2026'.
    URL: /county/<slug>/YYYY-MM-DD/
    """
    county = COUNTY_DATA.get(slug)
    if not county:
        return render_template('404.html'), 404

    iso_date = _normalize_record_date_to_iso(date)
    if not iso_date:
        return render_template('404.html'), 404

    date_variants = _iso_to_record_date_variants(iso_date)
    placeholders = ','.join('?' * len(date_variants))

    conn = get_db()
    records = conn.execute(
        f'''
        SELECT id, date, time, location, details,
               COALESCE(NULLIF(incident_type, ''), NULLIF(incident, ''), 'Incident') AS incident_label,
               officer, cfs_number
        FROM records
        WHERE county = ? AND date IN ({placeholders})
        ORDER BY time DESC, id DESC
        ''',
        (county['name'], *date_variants),
    ).fetchall()

    incident_breakdown = conn.execute(
        f'''
        SELECT COALESCE(NULLIF(incident_type, ''), NULLIF(incident, ''), 'Other') AS label,
               COUNT(*) AS n
        FROM records
        WHERE county = ? AND date IN ({placeholders})
        GROUP BY label
        ORDER BY n DESC, label ASC
        ''',
        (county['name'], *date_variants),
    ).fetchall()

    total_for_county = conn.execute(
        'SELECT COUNT(*) FROM records WHERE county = ?', (county['name'],)
    ).fetchone()[0]

    posts_for_day = conn.execute(
        '''
        SELECT p.id, p.title, p.summary, p.incident_date, p.seo_slug
        FROM posts p
        JOIN blotters b ON b.id = p.blotter_id
        WHERE b.county = ? AND p.incident_date = ?
        ORDER BY p.created_at DESC
        LIMIT 5
        ''',
        (county['name'], iso_date),
    ).fetchall()

    conn.close()

    try:
        pretty_date = datetime.strptime(iso_date, '%Y-%m-%d').strftime('%B %d, %Y')
    except ValueError:
        pretty_date = iso_date
    dt_for_schema = datetime.strptime(iso_date, '%Y-%m-%d')

    page_title = f"{county['name']} County Police Blotter for {pretty_date}"
    meta_description = (
        f"Police blotter, arrests, and incident reports for {county['name']} County, Montana on {pretty_date}. "
        f"Free public records search from Montana Blotter."
    )
    canonical_url = f"https://mtblotter.com/county/{slug}/{iso_date}/"

    bail_ad_placements = []
    try:
        conn2 = get_db()
        bail_ad_placements = _bail_ad_public_placements(conn2, county=county['name'])
        conn2.close()
    except Exception:
        pass

    return render_template(
        'county_day.html',
        county=county,
        iso_date=iso_date,
        pretty_date=pretty_date,
        record_count=len(records),
        records=records,
        incident_breakdown=incident_breakdown,
        posts_for_day=posts_for_day,
        total_for_county=total_for_county,
        bail_ad_placements=bail_ad_placements,
        page_title=page_title,
        meta_description=meta_description,
        canonical_url=canonical_url,
        og_title=f"{county['name']} County blotter — {pretty_date}",
        og_description=meta_description,
        current_year=datetime.now().year,
        dt_iso=dt_for_schema.isoformat(),
    )


# ==========================================
# CITY PAGES
# ==========================================

CHARGE_TOPICS = {
    'dui': {
        'slug': 'dui',
        'label': 'DUI',
        'short_label': 'DUI',
        'long_label': 'Driving Under the Influence',
        'meta_description': 'DUI arrests, OWI charges, and impaired-driving incidents reported across Montana, broken down by county and month.',
        'charge_categories': ['dui'],
        'incident_type_patterns': ['%DUI%', '%OWI%', '%DRIVING UNDER%', '%IMPAIRED%'],
    },
    'theft': {
        'slug': 'theft',
        'label': 'Theft',
        'short_label': 'Theft',
        'long_label': 'Theft, Larceny, and Burglary',
        'meta_description': 'Theft, larceny, shoplifting, burglary, and robbery incidents across Montana, organized by county and date.',
        'charge_categories': ['property'],
        'incident_type_patterns': ['%THEFT%', '%LARCENY%', '%SHOPLIFT%', '%BURGLARY%', '%ROBBERY%', '%STOLEN%'],
    },
    'assault': {
        'slug': 'assault',
        'label': 'Assault',
        'short_label': 'Assault',
        'long_label': 'Assault and Battery',
        'meta_description': 'Assault, battery, and violent confrontations reported by Montana law enforcement, by county.',
        'charge_categories': ['violent'],
        'incident_type_patterns': ['%ASSAULT%', '%BATTERY%', '%FIGHT%'],
    },
    'drugs': {
        'slug': 'drugs',
        'label': 'Drug Offenses',
        'short_label': 'Drugs',
        'long_label': 'Drug and Narcotics Offenses',
        'meta_description': 'Drug arrests, narcotics incidents, and substance-related offenses reported across Montana, by county.',
        'charge_categories': ['drug'],
        'incident_type_patterns': ['%NARCOTIC%', '%DRUG%', '%METH%', '%MARIJUANA%', '%SUBSTANCE%', '%POSSESSION%'],
    },
    'domestic': {
        'slug': 'domestic',
        'label': 'Domestic',
        'short_label': 'Domestic',
        'long_label': 'Domestic Disturbances and Violence',
        'meta_description': 'Domestic disturbance, domestic violence, and family-related incidents reported in Montana.',
        'charge_categories': ['domestic'],
        'incident_type_patterns': ['%DOMESTIC%'],
    },
    'traffic': {
        'label': 'Traffic',
        'short_label': 'Traffic',
        'long_label': 'Traffic Stops and Traffic Hazards',
        'meta_description': 'Traffic stops, traffic hazards, and reckless driving incidents across Montana.',
        'charge_categories': ['traffic'],
        'incident_type_patterns': ['%TRAFFIC STOP%', '%TRAFFIC HAZARD%', '%RECKLESS%', '%SPEEDING%'],
    },
    'fraud': {
        'slug': 'fraud',
        'label': 'Fraud',
        'short_label': 'Fraud',
        'long_label': 'Fraud, Scams, and Identity Theft',
        'meta_description': 'Fraud, scams, identity theft, and financial crimes reported in Montana.',
        'charge_categories': [],
        'incident_type_patterns': ['%FRAUD%', '%SCAM%', '%IDENTITY%', '%FORGERY%', '%EMBEZZLE%'],
    },
    'vandalism': {
        'slug': 'vandalism',
        'label': 'Vandalism',
        'short_label': 'Vandalism',
        'long_label': 'Vandalism and Criminal Mischief',
        'meta_description': 'Vandalism, criminal mischief, and property damage incidents across Montana.',
        'charge_categories': [],
        'incident_type_patterns': ['%VANDALISM%', '%CRIMINAL MISCHIEF%', '%PROPERTY DAMAGE%'],
    },
    'weapons': {
        'slug': 'weapons',
        'label': 'Weapons',
        'short_label': 'Weapons',
        'long_label': 'Weapons and Firearms Offenses',
        'meta_description': 'Weapons, firearms, and concealed-carry incidents across Montana.',
        'charge_categories': ['weapons'],
        'incident_type_patterns': ['%WEAPON%', '%FIREARM%', '%GUN%', '%CONCEALED%'],
    },
    'welfare-check': {
        'slug': 'welfare-check',
        'label': 'Welfare Check',
        'short_label': 'Welfare Check',
        'long_label': 'Welfare Checks and Person-Needs-Assistance',
        'meta_description': 'Welfare checks, person-needs-assistance, and wellness calls reported by Montana law enforcement.',
        'charge_categories': ['welfare'],
        'incident_type_patterns': ['%WELFARE%', '%ASSISTANCE%', '%WELLNESS%'],
    },
}


def _build_charge_topic_where(topic, table_alias=''):
    """Return (where_sql, params) matching a charge topic across charge_category and incident_type."""
    prefix = f'{table_alias}.' if table_alias else ''
    clauses = []
    params = []
    if topic.get('charge_categories'):
        placeholders = ','.join('?' * len(topic['charge_categories']))
        clauses.append(f"LOWER({prefix}charge_category) IN ({placeholders})")
        for c in topic['charge_categories']:
            params.append(c.lower())
    for pat in topic.get('incident_type_patterns', []):
        clauses.append(f"LOWER({prefix}incident_type) LIKE ?")
        params.append(pat.lower())
    if not clauses:
        return ('1=0', [])
    return (' OR '.join(clauses), params)


# NOTE: Legacy /charges/<slug> URLs (registered earlier in this file) are
# intentionally preserved. The new /charge/<slug>/ URLs use stricter coverage
# (charge_category OR incident_type LIKE). To consolidate SEO, add a canonical
# link in the legacy charge_detail template pointing to /charge/<slug>/.


@app.route('/charge/')
def charge_index():
    """Index of all charge topic pages — internal link surface for crawlers."""
    conn = get_db()
    topic_stats = []
    for slug, topic in CHARGE_TOPICS.items():
        where_sql, params = _build_charge_topic_where(topic, 'r')
        row = conn.execute(
            f'SELECT COUNT(*) AS n FROM records r WHERE {where_sql}', params
        ).fetchone()
        topic_stats.append({
            'slug': slug,
            'label': topic['label'],
            'long_label': topic.get('long_label', topic['label']),
            'count': row['n'] if row else 0,
        })
    topic_stats.sort(key=lambda t: (-t['count'], t['label']))
    conn.close()
    return render_template(
        'charge_index.html',
        topic_stats=topic_stats,
        page_title='Montana Police Blotter by Charge Type',
        meta_description='Browse Montana arrest records, police blotters, and incident reports by charge type: DUI, theft, assault, drug offenses, and more.',
        canonical_url='https://mtblotter.com/charge/',
        current_year=datetime.now().year,
    )


@app.route('/charge/<slug>/')
def charge_topic(slug):
    """Single charge topic — captures 'Montana DUI arrests' / 'Gallatin thefts' long-tail SEO."""
    topic = CHARGE_TOPICS.get(slug)
    if not topic:
        return render_template('404.html'), 404

    page = max(1, request.args.get('page', 1, type=int))
    per_page = 25
    county_filter = request.args.get('county', '').strip()

    where_sql, params = _build_charge_topic_where(topic, 'r')
    if county_filter:
        where_sql = f'({where_sql}) AND r.county = ?'
        params.append(county_filter)

    conn = get_db()
    total = conn.execute(
        f'SELECT COUNT(*) AS n FROM records r WHERE {where_sql}', params
    ).fetchone()['n']
    total_pages = max(1, (total + per_page - 1) // per_page)

    records = conn.execute(
        f'''
        SELECT r.id, r.date, r.time, r.county, r.location,
               COALESCE(NULLIF(r.incident_type, ''), NULLIF(r.incident, ''), 'Incident') AS incident_label,
               r.cfs_number
        FROM records r
        WHERE {where_sql}
        ORDER BY r.date DESC, r.time DESC, r.id DESC
        LIMIT ? OFFSET ?
        ''',
        (*params, per_page, (page - 1) * per_page),
    ).fetchall()

    by_county = conn.execute(
        f'''
        SELECT r.county, COUNT(*) AS n
        FROM records r
        WHERE {where_sql}
        GROUP BY r.county
        ORDER BY n DESC, r.county ASC
        LIMIT 12
        ''',
        params,
    ).fetchall()

    conn.close()

    page_title = f"{topic['long_label']} in Montana — Police Blotter Records"
    canonical_url = (
        f"https://mtblotter.com/charge/{slug}/"
        + (f"?county={county_filter}" if county_filter else "")
    )
    pagination_rels = []
    if page > 1:
        prev_qs = f"page={page - 1}" + (f"&county={county_filter}" if county_filter else "")
        pagination_rels.append({"rel": "prev", "href": f"https://mtblotter.com/charge/{slug}/?{prev_qs}"})
    if page < total_pages:
        next_qs = f"page={page + 1}" + (f"&county={county_filter}" if county_filter else "")
        pagination_rels.append({"rel": "next", "href": f"https://mtblotter.com/charge/{slug}/?{next_qs}"})

    return render_template(
        'charge_topic.html',
        topic=topic,
        records=records,
        by_county=by_county,
        total=total,
        page=page,
        total_pages=total_pages,
        per_page=per_page,
        county_filter=county_filter,
        page_title=page_title,
        meta_description=topic['meta_description'],
        canonical_url=canonical_url,
        pagination_rels=pagination_rels,
        current_year=datetime.now().year,
    )


def log_post_correction(conn, *, post_id, field_name, old_value, new_value, reason, corrected_by=None, is_public=1):
    """Append a public correction record for a post. Idempotent at the call site."""
    if not reason or not str(reason).strip():
        raise ValueError('reason is required for a correction')
    conn.execute(
        '''
        INSERT INTO post_corrections (post_id, field_name, old_value, new_value, reason, corrected_by, is_public)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ''',
        (post_id, field_name, old_value, new_value, str(reason).strip(), corrected_by, int(bool(is_public))),
    )


CITY_DATA = {
    'billings': {
        'slug': 'billings',
        'name': 'Billings',
        'county': 'Yellowstone',
        'county_slug': 'yellowstone',
        'county_roster_url': 'https://www.yellowstonecountymt.gov/sheriff/detention/dcsearch.asp',
        'pd_name': 'Billings Police Department',
        'pd_phone': '406-657-8460',
        'pd_url': 'https://www.billingsmt.gov/2564/Police-Department',
        'pd_records_url': 'https://www.billingsmt.gov/2874/Warrants',
        'warrant_url': 'https://www.billingsmt.gov/2874/Warrants',
        'municipal_court_url': None,
        'search_terms': ['Billings', 'Billings Police'],
        'seo_title': 'Billings Police Blotter, Warrants, and Yellowstone Jail Roster',
        'og_title': 'Billings Police Blotter, Warrants, and Yellowstone Jail Roster',
        'meta_description': 'Billings, Montana police blotter, daily activity reports, arrest resources, and warrant links from the Billings Police Department and Yellowstone County.',
        'og_description': 'Billings police blotter, daily activity reports, warrant links, and Yellowstone County arrest resources.',
        'hero_summary': (
            "Billings police blotter coverage, recent activity reports, Yellowstone County arrest resources, "
            "and warrant links for Montana's largest city."
        ),
        'description': (
            "The Billings Police Department serves Montana's largest city, with a population of around 120,000. "
            "Billings sits at the crossroads of Interstate 90 and I-94 in Yellowstone County, making it a major "
            "commercial and transportation hub for the region. The department operates multiple divisions including "
            "patrol, investigations, traffic, and a dedicated drug task force that works alongside county and federal "
            "agencies to combat meth and fentanyl distribution in the Yellowstone Valley. The Billings Police "
            "Department publishes regular crime statistics and participates in the national Project Safe Neighborhoods "
            "initiative."
        ),
        'seo_summary': [
            "Billings is one of the clearest city-level search terms in the state, so this page needs to answer the obvious local queries directly: police blotter, arrests, warrants, and recent daily activity.",
            "The goal is to make this the main Billings entry page while still routing readers into Yellowstone County arrest coverage, the county jail roster, and city warrant tools when they need the next step beyond a summary.",
        ],
        'search_targets': [
            'Billings police blotter',
            'Billings police activity today',
            'Billings arrests',
            'Billings warrants',
            'Yellowstone County jail roster',
        ],
        'source_note_title': 'Billings Police coverage with Yellowstone County links',
        'source_note': (
            "This page combines Billings-focused report coverage with Yellowstone County jail resources and Billings warrant access so city-intent searches have a clear path into official follow-up tools."
        ),
        'nearby': [
            {'name': 'Laurel', 'slug': 'laurel'},
            {'name': 'Hardin', 'slug': 'hardin'},
        ],
    },
    'missoula': {
        'slug': 'missoula',
        'name': 'Missoula',
        'county': 'Missoula',
        'county_slug': 'missoula',
        'county_roster_url': 'https://webapps.missoulacounty.us/jailroster/Inmates',
        'pd_name': 'Missoula Police Department',
        'pd_phone': '406-552-6300',
        'pd_url': 'https://www.ci.missoula.mt.us/212/Police-Department',
        'pd_records_url': None,
        'warrant_url': None,
        'municipal_court_url': 'https://www.ci.missoula.mt.us/335/Crime-Activity',
        'search_terms': ['Missoula', 'Missoula Police'],
        'description': (
            "The Missoula Police Department serves a city of approximately 75,000 people in western Montana, home "
            "to the University of Montana. In 2024, the department reported a 9.9% decrease in felony violent crime, "
            "with 36 robberies, 357 assaults, and 2 homicides. Theft and disorderly conduct increased during the "
            "same period. The MPD's drug task force seized nearly 40,000 dosage units of fentanyl in 2024. The "
            "department releases an annual crime report and posts crime activity data online. Missoula Police "
            "work closely with the Missoula County Sheriff's Office and the University of Montana Police."
        ),
        'nearby': [
            {'name': 'Lolo', 'slug': 'lolo'},
        ],
    },
    'bozeman': {
        'slug': 'bozeman',
        'name': 'Bozeman',
        'county': 'Gallatin',
        'county_slug': 'gallatin',
        'county_roster_url': 'https://portal-mt-gallatin-so.centralsquarecloudgov.com/inmates',
        'pd_name': 'Bozeman Police Department',
        'pd_phone': '406-582-2000',
        'pd_url': 'https://www.bozeman.net/departments/police',
        'pd_records_url': None,
        'warrant_url': None,
        'municipal_court_url': 'https://www.bozeman.net/departments/municipal-court',
        'search_terms': ['Bozeman', 'Bozeman Police'],
        'seo_title': 'Bozeman Police Blotter, Arrests, and Gallatin Jail Roster',
        'og_title': 'Bozeman Police Blotter, Arrests, and Gallatin Jail Roster',
        'meta_description': 'Bozeman, Montana police blotter, daily activity reports, arrest resources, and Gallatin County jail information for the Bozeman area.',
        'og_description': 'Bozeman police blotter, daily activity reports, and Gallatin County arrest and jail resources.',
        'hero_summary': (
            "Bozeman police blotter coverage, Gallatin County arrest resources, municipal court links, "
            "and recent public safety reports for Montana's fastest-growing city market."
        ),
        'description': (
            "The Bozeman Police Department serves one of the fastest-growing cities in the United States. Bozeman's "
            "population has grown dramatically over the past decade, driven by an influx of remote workers, tech "
            "companies, and outdoor recreation tourism around Yellowstone National Park. In 2025, the BPD reported "
            "a 60% increase in traffic violations — a direct consequence of the city's rapid growth and increased "
            "vehicle traffic. The department works closely with the Gallatin County Sheriff's Office and Montana "
            "State University Police. Property crime and drug-related offenses have grown alongside the city's "
            "expanding population."
        ),
        'seo_summary': [
            "Bozeman search traffic is city-first even when the underlying records route through Gallatin County systems, so this page is structured to bridge that gap cleanly.",
            "Readers who search for Bozeman police activity should be able to land here first, then move into Gallatin County jail information, municipal court resources, and broader county reporting without starting over.",
        ],
        'search_targets': [
            'Bozeman police blotter',
            'Bozeman police activity',
            'Bozeman arrests',
            'Gallatin County jail roster',
            'Bozeman municipal court',
        ],
        'source_note_title': 'Bozeman coverage with Gallatin County detention links',
        'source_note': (
            "Montana Blotter uses this page as the Bozeman entry point, then links readers into Gallatin County detention and court resources when they need inmate status or case-level follow-up."
        ),
        'nearby': [
            {'name': 'Belgrade', 'slug': 'belgrade'},
            {'name': 'Manhattan', 'slug': 'manhattan'},
        ],
    },
    'great-falls': {
        'slug': 'great-falls',
        'name': 'Great Falls',
        'county': 'Cascade',
        'county_slug': 'cascade',
        'county_roster_url': 'https://www.cascadecountymt.gov/314/Inmate-Roster',
        'pd_name': 'Great Falls Police Department',
        'pd_phone': '406-455-8500',
        'pd_url': 'https://greatfallsmt.net/police',
        'pd_records_url': None,
        'warrant_url': 'https://greatfallsmt.net/municipalcourt/warrants-list',
        'municipal_court_url': 'https://greatfallsmt.net/municipalcourt',
        'search_terms': ['Great Falls', 'Great Falls Police'],
        'seo_title': 'Great Falls Police Blotter, Warrants, and Cascade Jail Roster',
        'og_title': 'Great Falls Police Blotter, Warrants, and Cascade Jail Roster',
        'meta_description': 'Great Falls, Montana police blotter, daily activity reports, warrant lookup, and Cascade County jail resources for local public safety searches.',
        'og_description': 'Great Falls police blotter, warrant lookup, daily activity reports, and Cascade County arrest resources.',
        'hero_summary': (
            "Great Falls police blotter coverage, active warrant links, Cascade County jail resources, "
            "and recent city public safety reports."
        ),
        'description': (
            "The Great Falls Police Department serves Montana's third-largest city, situated along the Missouri River "
            "in Cascade County. The city is home to Malmstrom Air Force Base, a significant presence that affects "
            "the local population and law enforcement dynamics. Great Falls serves as the commercial and medical hub "
            "for a large swath of north-central Montana. The Great Falls Municipal Court publishes an active online "
            "warrant list. The GFPD works alongside the Cascade County Sheriff's Office and Malmstrom's security "
            "forces. The department has a strong community policing focus and participates in regional drug task "
            "force operations."
        ),
        'seo_summary': [
            "Great Falls is valuable because the city term, warrant term, and county detention term all overlap in real search behavior, which makes this page stronger than a standard city archive page.",
            "This page should be the entry point for Great Falls police activity searches and then hand readers off to Cascade County jail resources and the city's live warrant list when they need current status information.",
        ],
        'search_targets': [
            'Great Falls police blotter',
            'Great Falls warrants',
            'Great Falls police activity',
            'Cascade County jail roster',
            'Great Falls arrests',
        ],
        'source_note_title': 'Great Falls reporting plus live warrant and jail links',
        'source_note': (
            "This page pairs Great Falls police coverage with the city's warrant list and Cascade County detention roster so high-intent searches can move directly into official systems."
        ),
        'nearby': [
            {'name': 'Havre', 'slug': 'havre'},
        ],
    },
    'helena': {
        'slug': 'helena',
        'name': 'Helena',
        'county': 'Lewis and Clark',
        'county_slug': 'lewis-and-clark',
        'county_roster_url': 'https://www.lccountymt.gov/Sheriff/Detention-Center',
        'pd_name': 'Helena Police Department',
        'pd_phone': '406-442-3233',
        'pd_url': 'https://www.helenamt.gov/Departments/Police',
        'pd_records_url': None,
        'warrant_url': 'https://www.helenamt.gov/Departments/Municipal-Court/Arrest-Warrants-Defendants-in-Custody',
        'municipal_court_url': 'https://www.helenamt.gov/Departments/Municipal-Court',
        'search_terms': ['Helena', 'Helena Police'],
        'seo_title': 'Helena Police Blotter, Warrants, and Lewis and Clark Jail',
        'og_title': 'Helena Police Blotter, Warrants, and Lewis and Clark Jail',
        'meta_description': 'Helena, Montana police blotter, daily activity reports, active warrant lookup, and Lewis and Clark County jail resources.',
        'og_description': 'Helena police blotter, active warrant lookup, and Lewis and Clark County arrest and jail resources.',
        'hero_summary': (
            "Helena police blotter coverage, active warrant links, Lewis and Clark County jail resources, "
            "and recent daily activity reports from Montana's capital city."
        ),
        'description': (
            "The Helena Police Department serves Montana's state capital, a city of approximately 33,000 people in "
            "Lewis and Clark County. As the seat of state government, Helena is home to the Montana Legislature, "
            "the Governor's office, the Montana Supreme Court, and numerous state agencies. Montana Blotter currently "
            "receives daily activity reports directly from the Helena Police Department, making it one of our most "
            "consistently covered agencies. The HPD's media log is published each weekday and includes all calls for "
            "service, arrests, and notable incidents. The Helena Municipal Court publishes active arrest warrants "
            "and current defendants in custody online."
        ),
        'seo_summary': [
            "Helena is one of the best city pages on the site for practical search intent because police activity, active warrants, and county detention all connect cleanly here.",
            "That makes this page useful both for readers following Helena daily activity and for users who arrive with a narrower warrant or arrest lookup need tied to the capital region.",
        ],
        'search_targets': [
            'Helena police blotter',
            'Helena warrants',
            'Helena police activity',
            'Lewis and Clark County jail roster',
            'Helena arrests',
        ],
        'source_note_title': 'Helena Police reports with capital-region warrant links',
        'source_note': (
            "Montana Blotter pairs Helena report coverage with Helena Municipal Court warrant access and Lewis and Clark detention links so users can move from media-log searches into official follow-up records."
        ),
        'nearby': [
            {'name': 'East Helena', 'slug': 'east-helena'},
            {'name': 'Havre', 'slug': 'havre'},
        ],
    },
    'kalispell': {
        'slug': 'kalispell',
        'name': 'Kalispell',
        'county': 'Flathead',
        'county_slug': 'flathead',
        'county_roster_url': 'https://apps.flathead.mt.gov/jailroster/',
        'pd_name': 'Kalispell Police Department',
        'pd_phone': '406-758-7780',
        'pd_url': 'https://kalispell.com/police',
        'pd_records_url': None,
        'warrant_url': 'https://apps.flathead.mt.gov/warrants/warrants_list.php',
        'municipal_court_url': None,
        'search_terms': ['Kalispell', 'Kalispell Police'],
        'seo_title': 'Kalispell Police Blotter, Flathead Warrants, and Jail Roster',
        'og_title': 'Kalispell Police Blotter, Flathead Warrants, and Jail Roster',
        'meta_description': 'Kalispell, Montana police blotter, daily activity reports, Flathead County warrant lookup, and jail roster resources for the Flathead Valley.',
        'og_description': 'Kalispell police blotter, Flathead County warrants, daily activity reports, and jail roster resources.',
        'hero_summary': (
            "Kalispell police blotter coverage, Flathead County warrant links, jail roster access, "
            "and recent public safety reports for the Flathead Valley."
        ),
        'description': (
            "The Kalispell Police Department serves the county seat of Flathead County in northwest Montana. "
            "Kalispell is the largest city in the region and the commercial hub for the Flathead Valley, which "
            "includes Whitefish and Columbia Falls. The city's proximity to Glacier National Park and Flathead Lake "
            "draws significant seasonal tourism. The KPD works closely with the Flathead County Sheriff's Office, "
            "which maintains both a public jail roster and a public warrant list online. The Flathead Beacon "
            "newspaper provides detailed daily police blotter coverage for the Flathead Valley."
        ),
        'seo_summary': [
            "Kalispell sits at the center of the Flathead Valley search cluster, so this page needs to compete both for pure Kalispell queries and for users comparing city and county public-safety resources.",
            "The combination of Flathead warrants, jail roster access, and nearby city links makes this one of the stronger city pages on the site even before the archive gets deeper.",
        ],
        'search_targets': [
            'Kalispell police blotter',
            'Kalispell police activity',
            'Flathead County warrants',
            'Flathead County jail roster',
            'Kalispell arrests',
        ],
        'source_note_title': 'Kalispell city coverage with Flathead warrant access',
        'source_note': (
            "This page connects Kalispell-focused coverage to Flathead County's official warrant and detention tools so readers can move from city searches into county follow-up records quickly."
        ),
        'nearby': [
            {'name': 'Whitefish', 'slug': 'whitefish'},
            {'name': 'Columbia Falls', 'slug': 'columbia-falls'},
        ],
    },
    'butte': {
        'slug': 'butte',
        'name': 'Butte',
        'county': 'Silver Bow',
        'county_slug': 'silver-bow',
        'county_roster_url': 'https://co.silverbow.mt.us/3274/Detention-Center',
        'pd_name': 'Butte-Silver Bow Law Enforcement',
        'pd_phone': '406-497-1120',
        'pd_url': 'https://co.silverbow.mt.us/192/Law-Enforcement',
        'pd_records_url': None,
        'warrant_url': None,
        'municipal_court_url': None,
        'search_terms': ['Butte', 'Butte-Silver Bow', 'Butte Silver Bow'],
        'seo_title': 'Butte Police Blotter, Arrests, and Silver Bow Jail Links',
        'og_title': 'Butte Police Blotter, Arrests, and Silver Bow Jail Links',
        'meta_description': 'Butte, Montana police blotter, arrest resources, and Silver Bow detention links for city and county public safety searches.',
        'og_description': 'Butte police blotter, arrest resources, and Silver Bow detention links for southwest Montana searches.',
        'hero_summary': (
            "Butte police blotter coverage, arrest resources, and Silver Bow detention links "
            "for one of Montana's most recognizable city search terms."
        ),
        'description': (
            "Butte-Silver Bow Law Enforcement is the unified law enforcement division of the consolidated "
            "City and County of Butte-Silver Bow — one of the few city-county government consolidations in the "
            "western United States. Butte has a storied mining history and is home to the Berkeley Pit Superfund "
            "site. The city sits at the junction of I-90 and I-15, key corridors for both commerce and, "
            "historically, drug trafficking routes. The consolidated government structure means a single law "
            "enforcement agency handles both municipal and county functions, and the Silver Bow County Detention "
            "Center handles all local inmate booking."
        ),
        'seo_summary': [
            "Butte has stronger brand recognition than most second-tier cities on the site, which makes the city page worth targeting before the archive deepens.",
            "This page is meant to capture Butte police-blotter and arrest searches first, then route readers into Silver Bow detention resources and nearby western Montana pages.",
        ],
        'search_targets': [
            'Butte police blotter',
            'Butte arrests',
            'Butte police activity',
            'Silver Bow jail roster',
            'Butte-Silver Bow police',
        ],
        'source_note_title': 'Recognizable Butte intent with county detention follow-up',
        'source_note': (
            "Montana Blotter uses this page to capture Butte-first searches and connect them to the consolidated Butte-Silver Bow law-enforcement and detention workflow."
        ),
        'nearby': [
            {'name': 'Anaconda', 'slug': 'anaconda'},
            {'name': 'Deer Lodge', 'slug': 'deer-lodge'},
        ],
    },
    'havre': {
        'slug': 'havre',
        'name': 'Havre',
        'county': 'Hill',
        'county_slug': 'hill',
        'county_roster_url': None,
        'pd_name': 'Havre Police Department',
        'pd_phone': '406-265-4397',
        'pd_url': None,
        'pd_records_url': None,
        'warrant_url': None,
        'municipal_court_url': None,
        'search_terms': ['Havre', 'Havre Police', 'HAVRE POLICE'],
        'seo_title': 'Havre Police Blotter, Arrests, and Hill County Jail Links',
        'og_title': 'Havre Police Blotter, Arrests, and Hill County Jail Links',
        'meta_description': 'Havre, Montana police blotter, arrest resources, and Hill County jail links for Hi-Line public safety searches.',
        'og_description': 'Havre police blotter, arrest resources, and Hill County jail links for north-central Montana readers.',
        'hero_summary': (
            "Havre police blotter coverage, Hill County arrest resources, and detention follow-up links "
            "for Montana's Hi-Line."
        ),
        'description': (
            "The Havre Police Department serves Hill County's largest city, located in north-central Montana near "
            "the Canadian border. Havre is home to Montana State University–Northern and serves as a regional hub "
            "for the Hi-Line communities along Highway 2. The city's proximity to the border creates unique law "
            "enforcement challenges including drug smuggling and human trafficking concerns. Montana Blotter "
            "currently receives daily activity reports directly from the Havre Police Department, making it one of "
            "our most consistently covered agencies on the Hi-Line."
        ),
        'seo_summary': [
            "Havre is one of the best second-tier city pages to push because the city already has direct report coverage and unusually strong Hi-Line search recognition.",
            "This page is designed to catch Havre police-activity and arrest queries first, then route readers into Hill County jail, warrant, and county archive pages.",
        ],
        'search_targets': [
            'Havre police blotter',
            'Havre police activity',
            'Havre arrests',
            'Hill County jail roster',
            'Hill County police blotter',
        ],
        'source_note_title': 'Direct Havre reporting with Hill County follow-up',
        'source_note': (
            "Montana Blotter receives Havre Police coverage directly, then uses this page to hand readers into Hill County detention and county-level public-record follow-up."
        ),
        'nearby': [
            {'name': 'Great Falls', 'slug': 'great-falls'},
        ],
    },
    'laurel': {
        'slug': 'laurel',
        'name': 'Laurel',
        'county': 'Yellowstone',
        'county_slug': 'yellowstone',
        'county_roster_url': 'https://www.yellowstonecountymt.gov/sheriff/detention/dcsearch.asp',
        'pd_name': 'Laurel Police Department',
        'pd_phone': None,
        'pd_url': None,
        'pd_records_url': None,
        'warrant_url': None,
        'municipal_court_url': None,
        'search_terms': ['Laurel', 'Laurel Police'],
        'seo_title': 'Laurel Police Blotter, Arrests, and Yellowstone Jail Links',
        'og_title': 'Laurel Police Blotter, Arrests, and Yellowstone Jail Links',
        'meta_description': 'Laurel, Montana police blotter, arrest resources, and Yellowstone County jail links for city-first public safety searches.',
        'og_description': 'Laurel police blotter, arrest resources, and Yellowstone County detention links for Billings-metro readers.',
        'hero_summary': (
            "Laurel police blotter coverage, Yellowstone County arrest resources, and detention links "
            "for the western edge of the Billings metro corridor."
        ),
        'description': (
            "Laurel sits west of Billings in Yellowstone County and functions as part of the larger Billings metro corridor. "
            "This city page gives Montana Blotter a dedicated landing page for Laurel-area reports and for readers who want a narrower search than the full Yellowstone County archive."
        ),
        'seo_summary': [
            "Laurel is useful because many readers search for the city specifically even though the broader public-record workflow runs through Yellowstone County.",
            "This page is built to catch Laurel police-blotter and arrest searches first, then route readers into Yellowstone detention, warrant, and county archive pages when they need more depth.",
        ],
        'search_targets': [
            'Laurel police blotter',
            'Laurel arrests',
            'Laurel police activity',
            'Yellowstone County jail roster',
            'Billings metro police blotter',
        ],
        'source_note_title': 'Laurel city intent linked into Yellowstone County tools',
        'source_note': (
            "Montana Blotter uses Laurel as a city-first entry page inside the Yellowstone County cluster, then connects readers to county detention and warrant resources for follow-up."
        ),
        'nearby': [
            {'name': 'Billings', 'slug': 'billings'},
            {'name': 'Red Lodge', 'slug': 'red-lodge'},
        ],
    },
    'hardin': {
        'slug': 'hardin',
        'name': 'Hardin',
        'county': 'Big Horn',
        'county_slug': 'big-horn',
        'county_roster_url': 'https://www.bighorncountymt.gov/239/Detention',
        'pd_name': 'Hardin Police Department',
        'pd_phone': None,
        'pd_url': None,
        'pd_records_url': None,
        'warrant_url': None,
        'municipal_court_url': None,
        'search_terms': ['Hardin', 'Hardin Police'],
        'description': (
            "Hardin is the county seat of Big Horn County and a high-interest local search term for southeastern Montana. "
            "This page is built to capture city-level police blotter intent while still linking back to county records and detention resources."
        ),
        'nearby': [
            {'name': 'Billings', 'slug': 'billings'},
            {'name': 'Laurel', 'slug': 'laurel'},
        ],
    },
    'belgrade': {
        'slug': 'belgrade',
        'name': 'Belgrade',
        'county': 'Gallatin',
        'county_slug': 'gallatin',
        'county_roster_url': 'https://portal-mt-gallatin-so.centralsquarecloudgov.com/inmates',
        'pd_name': 'Belgrade Police Department',
        'pd_phone': None,
        'pd_url': None,
        'pd_records_url': None,
        'warrant_url': None,
        'municipal_court_url': None,
        'search_terms': ['Belgrade', 'Belgrade Police'],
        'seo_title': 'Belgrade Police Blotter, Arrests, and Gallatin Jail Links',
        'og_title': 'Belgrade Police Blotter, Arrests, and Gallatin Jail Links',
        'meta_description': 'Belgrade, Montana police blotter, arrest resources, and Gallatin County jail links for city and county public safety searches.',
        'og_description': 'Belgrade police blotter, arrest resources, and Gallatin County jail links for the Bozeman-area search cluster.',
        'hero_summary': (
            "Belgrade police blotter coverage, Gallatin County arrest resources, and detention links "
            "for one of the fastest-growing communities in southwest Montana."
        ),
        'description': (
            "Belgrade is one of the fastest-growing communities in Gallatin County and often gets grouped into broader Bozeman coverage. "
            "This city page gives Belgrade its own entry point for blotter and arrest-related search traffic."
        ),
        'seo_summary': [
            "Belgrade has enough growth and name recognition to justify its own city page instead of being swallowed by Bozeman search demand.",
            "This page is designed to catch Belgrade police-blotter and arrest searches, then route readers into Gallatin County jail and county archive pages for the next step.",
        ],
        'search_targets': [
            'Belgrade police blotter',
            'Belgrade arrests',
            'Belgrade police activity',
            'Gallatin County jail roster',
            'Belgrade Montana police',
        ],
        'source_note_title': 'Belgrade growth-market intent connected to Gallatin County',
        'source_note': (
            "Montana Blotter uses this page to pull Belgrade-specific search traffic out of the broader Bozeman cluster and connect it to Gallatin County detention and follow-up pages."
        ),
        'nearby': [
            {'name': 'Bozeman', 'slug': 'bozeman'},
            {'name': 'Manhattan', 'slug': 'manhattan'},
        ],
    },
    'manhattan': {
        'slug': 'manhattan',
        'name': 'Manhattan',
        'county': 'Gallatin',
        'county_slug': 'gallatin',
        'county_roster_url': 'https://portal-mt-gallatin-so.centralsquarecloudgov.com/inmates',
        'pd_name': 'Manhattan Police Department',
        'pd_phone': None,
        'pd_url': None,
        'pd_records_url': None,
        'warrant_url': None,
        'municipal_court_url': None,
        'search_terms': ['Manhattan', 'Manhattan Police'],
        'description': (
            "Manhattan gives Montana Blotter a city-level page for another Gallatin County community that is usually overshadowed by Bozeman. "
            "That makes it useful for long-tail search intent and local internal linking."
        ),
        'nearby': [
            {'name': 'Belgrade', 'slug': 'belgrade'},
            {'name': 'Bozeman', 'slug': 'bozeman'},
        ],
    },
    'whitefish': {
        'slug': 'whitefish',
        'name': 'Whitefish',
        'county': 'Flathead',
        'county_slug': 'flathead',
        'county_roster_url': 'https://apps.flathead.mt.gov/jailroster/',
        'pd_name': 'Whitefish Police Department',
        'pd_phone': '406-863-2420',
        'pd_url': None,
        'pd_records_url': None,
        'warrant_url': None,
        'municipal_court_url': None,
        'search_terms': ['Whitefish', 'Whitefish Police'],
        'seo_title': 'Whitefish Police Blotter, Arrests, and Flathead Jail Roster',
        'og_title': 'Whitefish Police Blotter, Arrests, and Flathead Jail Roster',
        'meta_description': 'Whitefish, Montana police blotter, daily activity reports, and Flathead County jail and warrant resources for local search traffic.',
        'og_description': 'Whitefish police blotter, daily activity reports, and Flathead County jail and warrant resources.',
        'hero_summary': (
            "Whitefish police blotter coverage, Flathead County jail links, and recent public safety reports "
            "for one of northwest Montana's highest-interest city searches."
        ),
        'description': (
            "Whitefish is one of northwest Montana's highest-interest local search terms thanks to tourism, seasonal traffic, and regional nightlife. "
            "This page gives Whitefish its own blotter landing page separate from the broader Flathead County archive."
        ),
        'seo_summary': [
            "Whitefish has stronger search demand than its archive depth because visitors and residents often search for city-specific police activity rather than countywide records.",
            "This page exists to capture that city-first search intent and then route readers into Flathead County jail and warrant tools when they need broader or more official follow-up resources.",
        ],
        'search_targets': [
            'Whitefish police blotter',
            'Whitefish police activity',
            'Whitefish arrests',
            'Flathead County jail roster',
            'Flathead County warrants',
        ],
        'source_note_title': 'Whitefish search intent connected to Flathead County tools',
        'source_note': (
            "Montana Blotter uses this page as the Whitefish-specific entry point, then connects readers to Flathead County detention and warrant resources when city-level reporting is not enough."
        ),
        'nearby': [
            {'name': 'Kalispell', 'slug': 'kalispell'},
            {'name': 'Columbia Falls', 'slug': 'columbia-falls'},
        ],
    },
    'columbia-falls': {
        'slug': 'columbia-falls',
        'name': 'Columbia Falls',
        'county': 'Flathead',
        'county_slug': 'flathead',
        'county_roster_url': 'https://apps.flathead.mt.gov/jailroster/',
        'pd_name': 'Columbia Falls Police Department',
        'pd_phone': '406-892-2222',
        'pd_url': None,
        'pd_records_url': None,
        'warrant_url': None,
        'municipal_court_url': None,
        'search_terms': ['Columbia Falls', 'Columbia Falls Police'],
        'seo_title': 'Columbia Falls Police Blotter, Arrests, and Flathead Jail Links',
        'og_title': 'Columbia Falls Police Blotter, Arrests, and Flathead Jail Links',
        'meta_description': 'Columbia Falls, Montana police blotter, arrest resources, and Flathead County jail links for Flathead Valley public safety searches.',
        'og_description': 'Columbia Falls police blotter, arrest resources, and Flathead County detention links for the Flathead Valley.',
        'hero_summary': (
            "Columbia Falls police blotter coverage, Flathead County arrest resources, and detention links "
            "for a city-level Flathead Valley search."
        ),
        'description': (
            "Columbia Falls is another Flathead Valley city that benefits from a dedicated page because it captures more specific local-intent traffic than county-level coverage alone."
        ),
        'seo_summary': [
            "Columbia Falls is worth targeting because Flathead Valley search demand is split across multiple city names, not just Kalispell and Whitefish.",
            "This page is designed to capture Columbia Falls police-blotter and arrest searches and then route readers into Flathead County detention, warrant, and county archive pages.",
        ],
        'search_targets': [
            'Columbia Falls police blotter',
            'Columbia Falls arrests',
            'Columbia Falls police activity',
            'Flathead County jail roster',
            'Flathead County warrants',
        ],
        'source_note_title': 'Columbia Falls city intent tied to Flathead County tools',
        'source_note': (
            "Montana Blotter uses this page to capture a narrower Flathead Valley search path and connect it to Flathead County jail, warrant, and county archive resources."
        ),
        'nearby': [
            {'name': 'Whitefish', 'slug': 'whitefish'},
            {'name': 'Kalispell', 'slug': 'kalispell'},
        ],
    },
    'east-helena': {
        'slug': 'east-helena',
        'name': 'East Helena',
        'county': 'Lewis and Clark',
        'county_slug': 'lewis-and-clark',
        'county_roster_url': 'https://www.lccountymt.gov/Sheriff/Detention-Center',
        'pd_name': 'East Helena Police Department',
        'pd_phone': '406-227-8222',
        'pd_url': None,
        'pd_records_url': None,
        'warrant_url': None,
        'municipal_court_url': None,
        'search_terms': ['East Helena', 'East Helena Police'],
        'seo_title': 'East Helena Police Blotter, Arrests, and Lewis and Clark Jail',
        'og_title': 'East Helena Police Blotter, Arrests, and Lewis and Clark Jail',
        'meta_description': 'East Helena, Montana police blotter, arrest resources, and Lewis and Clark County jail links for city-first searches.',
        'og_description': 'East Helena police blotter, arrest resources, and Lewis and Clark County detention links.',
        'hero_summary': (
            "East Helena police blotter coverage, Lewis and Clark County arrest resources, "
            "and detention links for capital-region readers."
        ),
        'description': (
            "East Helena gives the Lewis and Clark archive an additional city-level landing page for readers looking beyond Helena proper."
        ),
        'seo_summary': [
            "East Helena is a useful second-tier city page because capital-region search intent does not stop at Helena proper.",
            "This page is built to capture East Helena police-blotter and arrest searches first, then route readers into Lewis and Clark County detention and county archive pages.",
        ],
        'search_targets': [
            'East Helena police blotter',
            'East Helena arrests',
            'East Helena police activity',
            'Lewis and Clark County jail roster',
            'Helena area police blotter',
        ],
        'source_note_title': 'Capital-region city page linked into Lewis and Clark County',
        'source_note': (
            "Montana Blotter uses East Helena as a narrower capital-region entry page and connects it to Lewis and Clark County detention and countywide record searches."
        ),
        'nearby': [
            {'name': 'Helena', 'slug': 'helena'},
            {'name': 'Havre', 'slug': 'havre'},
        ],
    },
    'anaconda': {
        'slug': 'anaconda',
        'name': 'Anaconda',
        'county': 'Deer Lodge',
        'county_slug': 'deer-lodge',
        'county_roster_url': None,
        'pd_name': 'Anaconda-Deer Lodge Law Enforcement Department',
        'pd_phone': None,
        'pd_url': None,
        'pd_records_url': None,
        'warrant_url': None,
        'municipal_court_url': None,
        'search_terms': ['Anaconda', 'Anaconda Police', 'Anaconda-Deer Lodge'],
        'description': (
            "Anaconda is a recognizable western Montana city and a natural city-level expansion for Montana Blotter's location coverage, especially for users searching outside Butte-Silver Bow."
        ),
        'nearby': [
            {'name': 'Butte', 'slug': 'butte'},
        ],
    },
    'red-lodge': {
        'slug': 'red-lodge',
        'name': 'Red Lodge',
        'county': 'Carbon',
        'county_slug': 'carbon',
        'county_roster_url': 'https://carbonmt.gov/sheriff/',
        'pd_name': 'Red Lodge Police Department',
        'pd_phone': None,
        'pd_url': None,
        'pd_records_url': None,
        'warrant_url': None,
        'municipal_court_url': None,
        'search_terms': ['Red Lodge', 'Red Lodge Police'],
        'description': (
            "Red Lodge adds a mountain-tourism city to the Montana Blotter city inventory and creates a focused landing page for Carbon County readers."
        ),
        'nearby': [
            {'name': 'Laurel', 'slug': 'laurel'},
            {'name': 'Billings', 'slug': 'billings'},
        ],
    },
    'livingston': {
        'slug': 'livingston',
        'name': 'Livingston',
        'county': 'Park',
        'county_slug': 'park',
        'county_roster_url': 'https://www.parkcountymt.gov/Government-Departments/Sheriff-s-Office/Inmates-Housed/',
        'pd_name': 'Livingston Police Department',
        'pd_phone': None,
        'pd_url': None,
        'pd_records_url': None,
        'warrant_url': None,
        'municipal_court_url': None,
        'search_terms': ['Livingston', 'Livingston Police'],
        'description': (
            "Livingston is a strong next-step city page for south-central Montana and supports city-level long-tail SEO around Park County public safety searches."
        ),
        'nearby': [
            {'name': 'Bozeman', 'slug': 'bozeman'},
            {'name': 'Red Lodge', 'slug': 'red-lodge'},
        ],
    },
}


@app.route('/cities')
def cities_directory():
    conn = get_db()
    cities = _city_directory_listing(conn)
    featured_new_cities = _featured_city_pages(cities)
    conn.close()
    return render_template(
        'cities.html',
        cities=cities,
        featured_new_cities=featured_new_cities,
        current_year=datetime.now().year,
    )


@app.route('/city/<slug>')
def city_page(slug):
    city = CITY_DATA.get(slug)
    if not city:
        return render_template('404.html'), 404

    page = max(1, request.args.get('page', 1, type=int))
    per_page = 10

    terms = city['search_terms']
    where_sql, params_count = _build_like_clause(
        ['posts.city', 'posts.agency_name'],
        terms,
    )

    conn = get_db()

    count_row = conn.execute(
        f'SELECT COUNT(*) FROM posts WHERE {where_sql}', params_count
    ).fetchone()
    post_count = count_row[0] if count_row else 0
    total_pages = max(1, (post_count + per_page - 1) // per_page)

    params_fetch = params_count + [per_page, (page - 1) * per_page]
    posts = conn.execute(
        f"""SELECT posts.*, blotters.county AS blotter_county
            FROM posts
            JOIN blotters ON posts.blotter_id = blotters.id
            WHERE {where_sql}
            ORDER BY posts.incident_date DESC, posts.created_at DESC
            LIMIT ? OFFSET ?""",
        params_fetch
    ).fetchall()

    rec_where_sql, rec_params = _build_like_clause(['records.location'], terms)
    record_count = conn.execute(
        f'SELECT COUNT(*) FROM records WHERE {rec_where_sql}',
        rec_params
    ).fetchone()[0]

    top_incidents = conn.execute(
        f"""
        SELECT COALESCE(NULLIF(incident_type, ''), 'Other') AS incident_type,
               COUNT(*) AS count
        FROM records
        WHERE {rec_where_sql}
        GROUP BY COALESCE(NULLIF(incident_type, ''), 'Other')
        ORDER BY count DESC, incident_type ASC
        LIMIT 8
        """,
        rec_params
    ).fetchall()

    recent_records = conn.execute(
        f"""
        SELECT
            records.id,
            records.date,
            records.time,
            COALESCE(NULLIF(records.incident_type, ''), NULLIF(records.incident, ''), 'Incident') AS incident_label,
            records.location,
            posts.id AS post_id
        FROM records
        LEFT JOIN posts ON posts.blotter_id = records.blotter_id
        WHERE {rec_where_sql}
        ORDER BY records.date DESC, records.time DESC, records.id DESC
        LIMIT 8
        """,
        rec_params
    ).fetchall()
    recent_records = _annotate_recent_records(conn, recent_records)

    agency_coverage = conn.execute(
        f"""
        SELECT COALESCE(NULLIF(agency_name, ''), 'Unknown agency') AS agency_name,
               COUNT(*) AS report_count
        FROM posts
        WHERE {where_sql}
        GROUP BY COALESCE(NULLIF(agency_name, ''), 'Unknown agency')
        ORDER BY report_count DESC, agency_name ASC
        LIMIT 8
        """,
        params_count
    ).fetchall()

    source_method_rows = conn.execute(
        f"""
        SELECT COALESCE(NULLIF(blotters.source_type, ''), 'pdf') AS source_type,
               COUNT(*) AS count
        FROM posts
        JOIN blotters ON blotters.id = posts.blotter_id
        WHERE {where_sql}
        GROUP BY COALESCE(NULLIF(blotters.source_type, ''), 'pdf')
        ORDER BY count DESC, source_type ASC
        LIMIT 4
        """,
        params_count
    ).fetchall()

    last_row = conn.execute(
        f'SELECT incident_date FROM posts WHERE {where_sql} ORDER BY incident_date DESC LIMIT 1',
        params_count
    ).fetchone()
    last_report = last_row['incident_date'] if last_row else None
    bail_ad_placements = _bail_ad_public_placements(conn, county=city['county'])
    wanted_city = warrant_city_context(conn, city['name'], city['county'], has_access=user_has_warrant_access())

    conn.close()

    linked_nearby = [
        CITY_DATA[nearby['slug']]
        for nearby in city.get('nearby', [])
        if nearby.get('slug') in CITY_DATA
    ]

    return render_template(
        'city_page.html',
        city=city,
        posts=posts,
        post_count=post_count,
        record_count=record_count,
        top_incidents=top_incidents,
        recent_records=recent_records,
        agency_coverage=agency_coverage,
        source_methods=_source_method_rollup(source_method_rows),
        pattern_links=_pattern_links_for_county(city['county_slug']),
        linked_nearby=linked_nearby,
        bail_ad_placements=bail_ad_placements,
        wanted_city=wanted_city,
        last_report=last_report,
        page_last_updated=last_report,
        page=page,
        total_pages=total_pages,
        current_year=datetime.now().year,
        canonical_url=f"https://mtblotter.com/city/{slug}",
        og_image="https://mtblotter.com/static/icons/og-default.png",
    )


# ==========================================
# PERSON AGGREGATION PAGES
# ==========================================

@app.route('/person/<name_slug>')
def person_detail(name_slug):
    conn = get_db()
    bookings = conn.execute(
        """
        SELECT id, person_name, booking_number, booking_at, release_at,
               charges, photo_url, county_slug, is_current,
               first_seen_at, last_seen_at
        FROM jail_bookings
        WHERE name_slug = ?
        ORDER BY COALESCE(booking_at, first_seen_at, created_at) DESC
        LIMIT 50
        """,
        (name_slug,),
    ).fetchall()
    conn.close()
    if not bookings:
        return render_template('404.html'), 404
    from services.monetization.name_suppression import redact_person_name, redact_text

    bookings = [dict(row) for row in bookings]
    county_slug = _slugify_key(bookings[0]['county_slug'] or '')
    county_name = bookings[0].get('county_name') or bookings[0].get('county_slug') or None
    person_name = redact_person_name(bookings[0]['person_name'], county_name)
    for booking in bookings:
        booking['person_name'] = redact_person_name(booking.get('person_name'), county_name)
        if booking.get('charges'):
            booking['charges'] = redact_text(booking['charges'], county_name)

    canonical = f"{BASE_URL}/person/{name_slug}"
    return render_template(
        'person_detail.html',
        person_name=person_name,
        name_slug=name_slug,
        bookings=bookings,
        county_slug=county_slug,
        canonical_url=canonical,
        name_removal_amount_label=config.NAME_SUPPRESS_AMOUNT_LABEL,
        page_title=f"{person_name} — Montana Blotter Public Records",
        meta_description=f"Public booking records for {person_name} in Montana. Data sourced from official jail rosters.",
    )


# ==========================================
# PATTERN PAGES
# ==========================================

@app.route('/patterns')
def patterns_hub():
    conn = get_db()
    pattern_cards = []
    for pattern in PATTERN_DEFINITIONS.values():
        clause, params = _pattern_clause(pattern['slug'], 'records')
        total_records = conn.execute(
            f'SELECT COUNT(*) FROM records WHERE {clause}',
            params,
        ).fetchone()[0]
        top_counties = []
        for row in conn.execute(
            f'''
            SELECT records.county, COUNT(*) AS count
            FROM records
            WHERE {clause}
              AND records.county IS NOT NULL
              AND records.county != ''
            GROUP BY records.county
            ORDER BY count DESC, records.county ASC
            LIMIT 5
            ''',
            params,
        ).fetchall():
            county_slug = _county_slug_for_name(row['county'])
            if county_slug:
                top_counties.append({
                    'name': row['county'],
                    'slug': county_slug,
                    'count': row['count'],
                })
        pattern_cards.append({
            **pattern,
            'total_records': total_records,
            'top_counties': top_counties,
        })
    latest_weekly_digest = _latest_weekly_digest(conn)
    conn.close()
    return render_template(
        'patterns_hub.html',
        pattern_cards=pattern_cards,
        latest_weekly_digest=latest_weekly_digest,
        current_year=datetime.now().year,
    )


@app.route('/patterns/<pattern_slug>')
@app.route('/patterns/<pattern_slug>/<county_slug>')
def pattern_page(pattern_slug, county_slug=None):
    pattern = PATTERN_DEFINITIONS.get(pattern_slug)
    if not pattern:
        return render_template('404.html'), 404

    county = None
    if county_slug:
        county = COUNTY_DATA.get(county_slug)
        if not county:
            return render_template('404.html'), 404

    conn = get_db()
    context = _pattern_page_context(conn, pattern_slug, county=county)
    conn.close()
    if context is None:
        return render_template('404.html'), 404

    return render_template(
        'pattern_page.html',
        active_nav='patterns',
        **context,
        current_year=datetime.now().year,
        og_image="https://mtblotter.com/static/icons/og-default.png",
    )


# ==========================================
# DUI LEADERBOARD
# ==========================================

@app.route('/dui')
def dui_leaderboard():
    conn = get_db()
    record_rows = conn.execute(
        """
        SELECT county, COUNT(*) AS c
        FROM records
        WHERE charge_category = 'dui'
           OR LOWER(COALESCE(incident_type, incident, '')) LIKE '%dui%'
           OR LOWER(COALESCE(incident_type, incident, '')) LIKE '%driving under%'
        GROUP BY county
        """
    ).fetchall()

    booking_rows = conn.execute(
        """
        SELECT jbs.county_name, jbs.county_slug, COUNT(*) AS c
        FROM jail_bookings jb
        JOIN jail_booking_sources jbs ON jb.source_id = jbs.id
        WHERE LOWER(COALESCE(jb.charges_summary, '')) LIKE '%dui%'
           OR LOWER(COALESCE(jb.charges_summary, '')) LIKE '%driving under%'
        GROUP BY jbs.county_slug, jbs.county_name
        """
    ).fetchall()

    recent_bookings = conn.execute(
        """
        SELECT jb.id, jb.person_name, jbs.county_name, jbs.county_slug,
               jb.charges_summary, jb.booking_at
        FROM jail_bookings jb
        JOIN jail_booking_sources jbs ON jb.source_id = jbs.id
        WHERE LOWER(COALESCE(jb.charges_summary, '')) LIKE '%dui%'
           OR LOWER(COALESCE(jb.charges_summary, '')) LIKE '%driving under%'
        ORDER BY jb.booking_at DESC
        LIMIT 12
        """
    ).fetchall()
    try:
        mhp_cad_dui = conn.execute(
            "SELECT COUNT(*) FROM crash_incidents WHERE source = 'mhp_cad' AND dui = 1"
        ).fetchone()[0]
    except Exception:  # noqa: BLE001 - older DBs may not have crash_incidents
        mhp_cad_dui = 0
    conn.close()

    county_counts = {}
    for row in record_rows:
        name = (row['county'] or '').strip()
        if name:
            county_counts[name] = county_counts.get(name, 0) + row['c']
    for row in booking_rows:
        name = (row['county_name'] or '').strip()
        if name:
            county_counts[name] = county_counts.get(name, 0) + row['c']

    leaderboard = sorted(
        [
            {'name': k, 'slug': _county_slug_for_name(k), 'count': v}
            for k, v in county_counts.items() if k
        ],
        key=lambda x: -x['count'],
    )
    total = sum(x['count'] for x in leaderboard)

    return render_template(
        'dui_leaderboard.html',
        leaderboard=leaderboard,
        recent_bookings=recent_bookings,
        total=total,
        mhp_cad_dui=mhp_cad_dui,
        current_year=datetime.now().year,
        canonical_url=f'{BASE_URL}/dui',
        page_title='Montana DUI Leaderboard — County Rankings',
        meta_description='Montana DUI arrests and bookings by county. See which counties lead in impaired driving enforcement and browse recent DUI jail booking records.',
        og_image=f'{BASE_URL}/static/icons/og-default.png',
    )


@app.route('/leaderboard')
def recidivism_leaderboard():
    from services.persons.recidivism import recidivism_leaderboard_context
    county = request.args.get('county', '').strip().lower()
    conn = get_db()
    context = recidivism_leaderboard_context(conn, limit=10, county_slug=county)
    conn.close()

    county_label = ''
    if county and context['counties']:
        for c in context['counties']:
            if c['county_slug'] == county:
                county_label = c['county_name']
                break

    page_title = 'Montana Repeat Booking Leaderboard — Top 10 Frequent Arrests'
    meta_description = 'See the top 10 people with the most repeat jail bookings in Montana — only counting those who were released and booked again.'
    if county_label:
        page_title = f'{county_label} County Repeat Booking Leaderboard — Top 10'
        meta_description = f'See the top 10 people with the most repeat jail bookings in {county_label} County — only counting those who were released and booked again.'

    canonical_url = f'{BASE_URL}/leaderboard'
    if county:
        canonical_url += f'?county={county}'

    return render_template(
        'recidivism_leaderboard.html',
        **context,
        county_label=county_label,
        current_year=datetime.now().year,
        canonical_url=canonical_url,
        page_title=page_title,
        meta_description=meta_description,
        og_title=page_title,
        og_description=meta_description,
        og_image=f'{BASE_URL}/static/icons/og-default.png',
        active_nav='leaderboard',
    )


# ==========================================
# WARRANT PAGES
# ==========================================

# Slim list of counties shown on warrant pages — reuses COUNTY_DATA
_WARRANT_COUNTIES = [
    'yellowstone', 'hill', 'gallatin', 'missoula', 'cascade', 'flathead',
    'lewis-and-clark', 'silver-bow',
]


@app.route('/warrants')
def warrants_hub():
    if not user_has_warrant_access():
        return redirect(url_for('bail_bond_ads.wanted_subscribe', next=request.path))
    counties = [COUNTY_DATA[s] for s in _WARRANT_COUNTIES if s in COUNTY_DATA]
    return render_template(
        'warrants_hub.html',
        counties=counties,
        current_year=datetime.now().year,
        canonical_url="https://mtblotter.com/warrants",
        og_image="https://mtblotter.com/static/icons/og-default.png",
    )


@app.route('/warrants/<slug>')
def warrant_county(slug):
    if not user_has_warrant_access():
        return redirect(url_for('bail_bond_ads.wanted_subscribe', next=request.path))
    county = COUNTY_DATA.get(slug)
    if not county:
        return render_template('404.html'), 404
    all_counties = [COUNTY_DATA[s] for s in _WARRANT_COUNTIES if s in COUNTY_DATA]
    return render_template(
        'warrant_county.html',
        county=county,
        all_counties=all_counties,
        current_year=datetime.now().year,
        canonical_url=f"https://mtblotter.com/warrants/{slug}",
        og_image="https://mtblotter.com/static/icons/og-default.png",
    )


@app.route('/laws')
def montana_laws():
    conn = get_db()
    explainers = conn.execute(
        """SELECT slug, title, excerpt, charge_category, incident_type, view_count
           FROM charge_explainers WHERE published=1
           ORDER BY view_count DESC, charge_category, incident_type"""
    ).fetchall()
    conn.close()
    return render_template('laws.html', explainers=explainers, current_year=datetime.now().year,
                           canonical_url="https://mtblotter.com/laws",
                           og_image="https://mtblotter.com/static/icons/og-default.png")


def _md_to_html_lines(body: str) -> list[str]:
    """Convert markdown body to a list of pre-rendered HTML strings for Jinja."""
    import re as _re
    lines = body.split('\n')
    rendered = []
    for line in lines:
        if line.startswith('## '):
            rendered.append(('h2', escape(line[3:])))
        elif line.startswith('### '):
            rendered.append(('h3', escape(line[4:])))
        elif line.startswith('- '):
            text = _re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', escape(line[2:]))
            rendered.append(('li', text))
        elif line.strip() == '':
            rendered.append(('br', ''))
        else:
            text = _re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', escape(line))
            rendered.append(('p', text))
    return rendered


@app.route('/laws/charge/<slug>')
def charge_explainer(slug):
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM charge_explainers WHERE slug=? AND published=1", (slug,)
    ).fetchone()
    if not row:
        conn.close()
        return render_template('404.html'), 404
    conn.execute(
        "UPDATE charge_explainers SET view_count = view_count + 1 WHERE slug=?", (slug,)
    )
    conn.commit()
    recent = conn.execute(
        """SELECT records.id, records.date, records.county, records.location, records.details
           FROM records
           WHERE incident_type = ?
           ORDER BY records.id DESC LIMIT 6""",
        (row['incident_type'],),
    ).fetchall()
    conn.close()
    body_lines = _md_to_html_lines(row['body'] or '')
    return render_template(
        'charge_explainer.html',
        explainer=row,
        body_lines=body_lines,
        recent_records=recent,
        current_year=datetime.now().year,
        canonical_url=f"https://mtblotter.com/laws/charge/{slug}",
        og_image="https://mtblotter.com/static/icons/og-default.png",
    )


@app.route('/support')
def support_hub():
    support_email = (
        (getattr(config, 'SMTP_USER', '') or '').strip()
        or (getattr(config, 'EMAIL_USER', '') or '').strip()
        or 'support@mtblotter.com'
    )
    return render_template(
        'support.html',
        page_title='Support & Partnerships',
        meta_description=(
            'Support Montana Blotter with reader donations, email subscriptions, '
            'and high-intent Montana advertising programs for bail agencies and recovery centers.'
        ),
        canonical_url=f'{BASE_URL}/support',
        og_title='Support & Partnerships | Montana Blotter',
        og_description=(
            'Keep Montana public records free with donations, or explore bail-bonds '
            'and recovery-center partnership programs.'
        ),
        active_nav='support',
        donation_ready=_donations_enabled() and _stripe_ready_for_checkout(),
        donations_enabled=_donations_enabled(),
        bail_checkout_ready=_bail_ad_checkout_ready(),
        bail_package_count=len(_bail_ad_public_packages()),
        support_email=support_email,
        current_year=datetime.now().year,
    )


@app.route('/bail-bonds')
def bail_bonds_directory():
    return _render_bail_bonds_directory()


def _render_bail_bonds_directory(selected_county=''):
    normalized_county = _normalize_bail_county(selected_county)
    county_slug = _slugify_key(normalized_county) if normalized_county else ''
    lead_submitted = request.args.get('lead_submitted') == '1'
    lead_error = (request.args.get('lead_error') or '').strip()[:80]

    conn = get_db()
    try:
        _ensure_bail_consumer_lead_schema(conn)
        listings = _active_bail_ad_listings(conn)
    except sqlite3.OperationalError:
        listings = []
    finally:
        conn.close()

    county_sections = _bail_county_sections(listings, normalized_county)
    visible_listings = []
    for section in county_sections:
        visible_listings.extend(section['listings'])
    if not normalized_county:
        visible_listings = listings

    default_help_phone = next((listing['phone'] for listing in visible_listings if listing.get('phone')), '')
    help_contact = _bail_help_contact(default_phone=default_help_phone)
    county_links = [
        {'name': county_name, 'slug': _slugify_key(county_name)}
        for county_name in _all_bail_counties()
    ]

    if normalized_county:
        page_title = f'{normalized_county} Bail Bonds Directory'
        meta_description = f'Find licensed bail bond agents serving {normalized_county} County with click-to-call, text support, and rapid intake.'
        canonical_url = f'{BASE_URL}/bail-bonds/{county_slug}'
    else:
        page_title = 'Bail Bonds Directory'
        meta_description = 'County-level bail bonds directory for Montana Blotter partner advertisers.'
        canonical_url = f'{BASE_URL}/bail-bonds'

    return render_template(
        'bail_bonds_directory.html',
        listings=visible_listings,
        county_sections=county_sections,
        selected_county=normalized_county,
        selected_county_slug=county_slug,
        county_links=county_links,
        lead_submitted=lead_submitted,
        lead_error=lead_error,
        lead_form={
            'county': normalized_county or '',
            'callback_preference': 'call_now',
            'source': (request.args.get('source') or 'directory').strip()[:80],
        },
        help_contact=help_contact,
        page_title=page_title,
        meta_description=meta_description,
        canonical_url=canonical_url,
        og_title=f'{page_title} | Montana Blotter',
        og_description=meta_description,
        active_nav='bail_bonds',
        current_year=datetime.now().year,
    )


@app.route('/bail-bonds/<county_slug>')
def bail_bonds_directory_county(county_slug):
    normalized_county = _normalize_bail_county(county_slug)
    if not normalized_county or _slugify_key(normalized_county) != _slugify_key(county_slug):
        return render_template('404.html'), 404
    return _render_bail_bonds_directory(selected_county=normalized_county)


@app.route('/bail-bonds/intake', methods=['POST'])
def bail_bonds_intake():
    return_path = (request.form.get('return_path') or '').strip()
    if not return_path.startswith('/bail-bonds') or return_path.startswith('//'):
        return_path = '/bail-bonds'

    def _redirect_with_flag(flag_key, flag_value='1'):
        separator = '&' if '?' in return_path else '?'
        return redirect(f'{return_path}{separator}{flag_key}={flag_value}')

    full_name = (request.form.get('full_name') or '').strip()[:120]
    phone = (request.form.get('phone') or '').strip()[:40]
    email = (request.form.get('email') or '').strip().lower()[:160]
    county = _normalize_bail_county((request.form.get('county') or '').strip()[:80])
    jail_facility = (request.form.get('jail_facility') or '').strip()[:120]
    callback_preference = (request.form.get('callback_preference') or 'call_now').strip().lower()[:32]
    notes = (request.form.get('notes') or '').strip()[:1200]
    source = (request.form.get('source') or 'directory_form').strip()[:80]
    honeypot = (request.form.get('fax_number') or '').strip()

    if honeypot:
        return _redirect_with_flag('lead_submitted')

    if not full_name or not phone or not county:
        return _redirect_with_flag('lead_error', 'missing_required')

    if callback_preference not in {'call_now', 'text_me', 'email_me', 'call_later'}:
        callback_preference = 'call_now'

    ip_hash = hashlib.sha256((_client_ip() or '').encode()).hexdigest()[:16]
    referrer = (request.referrer or '')[:500]

    conn = get_db()
    try:
        _ensure_bail_consumer_lead_schema(conn)
        listings = _active_bail_ad_listings(conn)
        routed_targets = _bail_lead_routing_targets(listings, county)

        routed_order_ids = ','.join(str(item['id']) for item in routed_targets)
        routed_business_names = ', '.join(item['business_name'] for item in routed_targets)
        routed_emails = ','.join(
            sorted({(item.get('email') or '').strip().lower() for item in routed_targets if item.get('email')})
        )
        routed_phones = ', '.join(
            sorted({(item.get('phone') or '').strip() for item in routed_targets if item.get('phone')})
        )

        cursor = conn.execute(
            '''
            INSERT INTO bail_consumer_leads (
                full_name, phone, email, county, jail_facility, callback_preference, notes, source,
                routed_order_ids, routed_business_names, routed_emails, routed_phones, ip_hash, referrer
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''',
            (
                full_name,
                phone,
                email,
                county,
                jail_facility,
                callback_preference,
                notes,
                source,
                routed_order_ids,
                routed_business_names,
                routed_emails,
                routed_phones,
                ip_hash,
                referrer,
            ),
        )
        lead_id = int(cursor.lastrowid or 0)
        _record_bail_consumer_event(conn, 'form_submit', county=county, source=source, lead_id=lead_id)
        conn.commit()
    except sqlite3.OperationalError:
        conn.rollback()
        return _redirect_with_flag('lead_error', 'schema')
    finally:
        conn.close()

    recipients = _bail_lead_notify_recipients()
    for email_value in (routed_emails or '').split(','):
        clean = (email_value or '').strip().lower()
        if clean and '@' in clean and clean not in recipients:
            recipients.append(clean)

    subject = f'New Bail Lead · {county} · {full_name}'
    body = (
        f'Lead ID: {lead_id}\n'
        f'Name: {full_name}\n'
        f'Phone: {phone}\n'
        f'Email: {email or "-"}\n'
        f'County: {county}\n'
        f'Jail Facility: {jail_facility or "-"}\n'
        f'Callback Preference: {callback_preference}\n'
        f'Source: {source}\n'
        f'Routed Advertisers: {routed_business_names or "-"}\n'
        f'Notes: {notes or "-"}\n'
    )
    _send_bail_lead_notification_email(recipients, subject, body)
    _post_bail_lead_webhook({
        'lead_id': lead_id,
        'county': county,
        'name': full_name,
        'phone': phone,
        'email': email,
        'jail_facility': jail_facility,
        'callback_preference': callback_preference,
        'source': source,
        'routed_order_ids': routed_order_ids,
        'routed_business_names': routed_business_names,
        'created_at': datetime.utcnow().isoformat() + 'Z',
    })
    return _redirect_with_flag('lead_submitted')


@app.route('/terms')
def terms():
    return redirect(url_for('terms_of_use'), code=301)


@app.route('/terms-of-use')
def terms_of_use():
    return render_template('terms_of_use.html', current_year=datetime.now().year)


@app.route('/privacy')
def privacy():
    return render_template('privacy.html', current_year=datetime.now().year)


@app.route('/sensitive-data')
def sensitive_data_policy():
    return render_template(
        'sensitive_data.html',
        current_year=datetime.now().year,
        page_title='Sensitive Data Policy',
        meta_description="How Montana Blotter handles sensitive personal data, victim and survivor privacy, offender labels, suppression requests, and retention.",
        canonical_url=f'{BASE_URL}/sensitive-data',
        og_title='Sensitive Data Policy | Montana Blotter',
        og_description="How Montana Blotter handles sensitive personal data and suppression requests.",
        active_nav='privacy',
    )


@app.route('/standards')
def editorial_standards():
    return render_template('standards.html', current_year=datetime.now().year)


@app.route('/sponsors')
def sponsors_page():
    conn = get_db()
    homepage_sponsors = _homepage_sponsors_context(conn)
    conn.close()
    return render_template(
        'sponsors.html',
        homepage_sponsors=homepage_sponsors,
        active_nav='sponsors',
        current_year=datetime.now().year,
        page_title='Sponsors',
        meta_description="Businesses and law firms supporting Montana Blotter's public-records reporting, and how to reach Montanans through our sponsorship programs.",
        canonical_url=f'{BASE_URL}/sponsors',
        og_title='Sponsors | Montana Blotter',
        og_description="Montana Blotter sponsors and sponsorship programs.",
    )


@app.route('/corrections')
def corrections_policy():
    conn = get_db()
    page = max(1, request.args.get('page', 1, type=int))
    per_page = 20
    offset = (page - 1) * per_page

    total = conn.execute(
        'SELECT COUNT(*) AS n FROM post_corrections WHERE is_public = 1'
    ).fetchone()['n']
    total_pages = max(1, (total + per_page - 1) // per_page)

    rows = conn.execute(
        '''
        SELECT pc.id, pc.post_id, pc.field_name, pc.old_value, pc.new_value,
               pc.reason, pc.corrected_by, pc.created_at,
               p.title AS post_title, p.seo_slug, p.county, p.incident_date
        FROM post_corrections pc
        LEFT JOIN posts p ON p.id = pc.post_id
        WHERE pc.is_public = 1
        ORDER BY pc.created_at DESC, pc.id DESC
        LIMIT ? OFFSET ?
        ''',
        (per_page, offset),
    ).fetchall()
    posts_corrected_row = conn.execute(
        'SELECT COUNT(DISTINCT post_id) AS n FROM post_corrections WHERE is_public = 1'
    ).fetchone()
    conn.close()

    return render_template(
        'corrections.html',
        current_year=datetime.now().year,
        rows=rows,
        total=total,
        posts_corrected=posts_corrected_row['n'] if posts_corrected_row else 0,
        page=page,
        total_pages=total_pages,
    )


@app.route('/transparency')
def pii_transparency():
    """Public PII audit transparency page.

    Aggregates audit counts and PII-flag breakdowns across the post corpus so
    readers can see, in aggregate, what we detect and how often. No raw PII is
    surfaced; only counts, severities, and type names.
    """
    import json
    from collections import Counter

    conn = get_db()

    status_rows = conn.execute(
        'SELECT COALESCE(audit_status, "pending") AS s, COUNT(*) AS n '
        'FROM posts GROUP BY COALESCE(audit_status, "pending")'
    ).fetchall()
    status_counts = {r['s']: r['n'] for r in status_rows}

    type_counter: Counter = Counter()
    severity_counter: Counter = Counter()
    flag_rows = conn.execute(
        "SELECT pii_flags FROM posts "
        "WHERE pii_flags IS NOT NULL AND pii_flags != '' AND pii_flags != '[]'"
    ).fetchall()
    for r in flag_rows:
        try:
            flags = json.loads(r['pii_flags'])
        except (ValueError, TypeError):
            continue
        for f in flags if isinstance(flags, list) else []:
            t = (f or {}).get('pii_type', 'unknown')
            s = (f or {}).get('severity', 'unknown')
            type_counter[t] += 1
            severity_counter[s] += 1

    last_audited_row = conn.execute(
        'SELECT MAX(audited_at) AS last_at FROM posts WHERE audited_at IS NOT NULL'
    ).fetchone()
    total_audited = sum(
        v for k, v in status_counts.items() if k in ('clean', 'manual_review')
    )
    total_with_flags = len(flag_rows)
    flagged_share = (
        round((total_with_flags / total_audited) * 100, 1) if total_audited else 0.0
    )

    conn.close()

    pii_type_rows = [
        {
            'pii_type': t,
            'count': n,
            'label': t.replace('_', ' ').title(),
            'description': _PII_TYPE_DESCRIPTIONS.get(
                t, 'Detected by automated regex scan during publication audit.'
            ),
        }
        for t, n in type_counter.most_common()
    ]

    return render_template(
        'transparency.html',
        current_year=datetime.now().year,
        status_counts=status_counts,
        total_audited=total_audited,
        total_with_flags=total_with_flags,
        flagged_share=flagged_share,
        pii_type_rows=pii_type_rows,
        severity_counts=dict(severity_counter),
        last_audited_at=last_audited_row['last_at'] if last_audited_row else None,
    )


@app.route('/about')
def about_page():
    return render_template(
        'about.html',
        active_nav='about',
        page_title='About Montana Blotter',
        meta_description='Montana Blotter is an open public-records platform that aggregates police blotters, jail bookings, court records, missing-person alerts, and government transparency data from across Montana.',
        canonical_url=f'{BASE_URL}/about',
        og_title='About Montana Blotter',
        og_description='An open public-records platform for Montana, aggregating blotters, bookings, courts, missing persons, and government transparency data.',
        current_year=datetime.now().year,
    )


# ---------------------------------------------------------------------------
# /learn — Know Your Rights course (7 chapters, ~13.5k words, free, public)
# /learn/<slug> — single-chapter reader; markdown rendered via the site-wide
#                 markdown filter + sanitizer.
# /how-to-use — the previous /learn page (product-help guide for using
#               Montana Blotter itself) is preserved here so existing
#               links from emails, social, and bookmarks still resolve.
# ---------------------------------------------------------------------------
import os as _os_learn
import re as _re_learn
from pathlib import Path as _Path_learn

_LEARN_CONTENT_DIR = _Path_learn(_os_learn.path.dirname(_os_learn.path.abspath(__file__))) / 'app_content' / 'learn'

_LEARN_CHAPTER_META = [
    {'number': 1, 'slug': '01-encounters',          'title': 'When a police officer walks up to you',
     'summary': 'Stopped on the street, in your car, at your door. What you must do, what you may refuse, and what the MCA actually says.'},
    {'number': 2, 'slug': '02-traffic',             'title': 'Traffic stops and DUI',
     'summary': 'Why you were pulled over, implied consent, field sobriety, the 10-minute rule, what happens to your license.'},
    {'number': 3, 'slug': '03-home-and-property',   'title': 'Your home and your stuff',
     'summary': 'Warrants, consent searches, landlord entry, eviction notice, property on open range.'},
    {'number': 4, 'slug': '04-outdoors',            'title': 'Outside: hunting, fishing, public land',
     'summary': 'Art. II §12 (constitutional carry), FWP stops, hunter orange, trespass to hunt, recording in the field.'},
    {'number': 5, 'slug': '05-arrest-and-court',    'title': 'If you are arrested or summoned',
     'summary': 'Miranda in Montana, the 48-hour rule, bonds, public defenders, how to read your charging document.'},
    {'number': 6, 'slug': '06-family-and-schools',  'title': 'Kids, schools, and family',
     'summary': 'Search of a minor, school resource officers, CPS contact, juvenile court, parental rights.'},
    {'number': 7, 'slug': '07-records-and-meetings','title': 'Public records and open meetings',
     'summary': 'The Montana Public Records Act, how to file a request, exceptions, the Open Meeting Law, court records.'},
]


def _learn_chapter_word_count(text):
    if not text:
        return 0
    return len(_re_learn.findall(r'\b\w+\b', text))


def _learn_load_chapter(slug):
    md_path = _LEARN_CONTENT_DIR / f'{slug}.md'
    if not md_path.is_file():
        return None
    raw = md_path.read_text(encoding='utf-8')
    h1 = _re_learn.match(r'^\s*#\s+(.+?)\s*\n', raw)
    body = raw[h1.end():].lstrip('\n') if h1 else raw
    wc = _learn_chapter_word_count(body)
    return {
        'slug': slug,
        'body': body,
        'body_html': render_markdown(body),
        'word_count': wc,
        'read_minutes': max(1, round(wc / 220)),
    }


def _learn_load_all_chapters():
    out = []
    for meta in _LEARN_CHAPTER_META:
        ch = _learn_load_chapter(meta['slug'])
        if ch is None:
            continue
        ch.update({'number': meta['number'], 'title': meta['title'], 'summary': meta['summary']})
        out.append(ch)
    return out


def _learn_last_reviewed(chapters):
    if not chapters:
        return datetime.now().strftime('%Y-%m-%d')
    latest = max(
        (_LEARN_CONTENT_DIR / f"{c['slug']}.md").stat().st_mtime
        for c in chapters
        if (_LEARN_CONTENT_DIR / f"{c['slug']}.md").exists()
    )
    return datetime.fromtimestamp(latest).strftime('%Y-%m-%d')


@app.route('/how-to-use')
def how_to_use():
    """The previous /learn content (product-help guide) preserved at its new URL."""
    return render_template(
        'how_to_use.html',
        active_nav='learn',
        page_title='How to Use Montana Blotter',
        meta_description='Learn how to search, filter, and monitor Montana public records on Montana Blotter. Get daily alerts, track cases, and choose the plan that fits your needs.',
        canonical_url=f'{BASE_URL}/how-to-use',
        og_title='How to Use Montana Blotter',
        og_description='A step-by-step guide to searching police blotters, jail bookings, court records, and warrants — plus subscription tiers, alerts, and tips for getting the most out of the platform.',
        current_year=datetime.now().year,
    )


@app.route('/learn')
def learn_index():
    chapters = _learn_load_all_chapters()
    last_reviewed = _learn_last_reviewed(chapters)
    total_words = sum(c['word_count'] for c in chapters)
    return render_template(
        'learn.html',
        current_year=datetime.now().year,
        chapters=chapters,
        total_words=f'{total_words:,}',
        last_reviewed=last_reviewed,
        active_nav='learn',
        page_title='Know Your Rights in Montana',
        meta_description='A free, plain-English course from Montana Blotter on Montana law — written for residents, drivers, renters, outdoorspeople, and parents. Every claim links to the Montana Code Annotated.',
        canonical_url=f'{BASE_URL}/learn',
        og_title='Know Your Rights in Montana | Montana Blotter',
        og_description='A free, plain-English course on Montana law. Every claim links to the Montana Code Annotated.',
    )


@app.route('/learn/<slug>')
def learn_chapter(slug):
    meta_by_slug = {m['slug']: m for m in _LEARN_CHAPTER_META}
    if slug not in meta_by_slug:
        abort(404)
    chapter = _learn_load_chapter(slug)
    if chapter is None:
        abort(404)
    chapter.update({
        'number': meta_by_slug[slug]['number'],
        'title': meta_by_slug[slug]['title'],
        'summary': meta_by_slug[slug]['summary'],
    })
    chapters = _learn_load_all_chapters()
    last_reviewed = _learn_last_reviewed(chapters)
    n = chapter['number']
    prev_chapter = next((c for c in chapters if c['number'] == n - 1), None)
    next_chapter = next((c for c in chapters if c['number'] == n + 1), None)
    return render_template(
        'learn_chapter.html',
        current_year=datetime.now().year,
        chapter=chapter,
        chapters=chapters,
        prev_chapter=prev_chapter,
        next_chapter=next_chapter,
        last_reviewed=last_reviewed,
        active_nav='learn',
        page_title=chapter['title'],
        meta_description=chapter['summary'],
        canonical_url=f'{BASE_URL}/learn/{slug}',
        og_title=f"{chapter['title']} | Know Your Rights in Montana",
        og_description=chapter['summary'],
    )


# ---------------------------------------------------------------------------
# /sources — public coverage page listing every Montana county's jail roster
# source, sync health, and disclosed gaps. Modeled on /court-sources; this is
# the public counterpart of the admin sources view so readers see exactly the
# same state the editors do.
# ---------------------------------------------------------------------------

# 5-minute in-memory cache for the assembled coverage payload. Keyed by
# `id(county_data)`-style sentinel so the cache resets on process restart.
_SOURCES_CACHE_TTL_SECONDS = 300
_SOURCES_CACHE = {'fetched_at': 0.0, 'payload': None}


def _build_sources_payload():
    """Compute the /sources coverage payload with status per county."""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    two_days = now - timedelta(days=2)
    fourteen_days = now - timedelta(days=14)

    conn = get_db()
    source_rows = conn.execute(
        '''
        SELECT id, county_slug, county_name, facility_name, roster_url,
               coverage_tier, is_enabled, is_featured,
               last_checked_at, last_success_at, latest_error,
               created_at, updated_at
        FROM jail_booking_sources
        '''
    ).fetchall()
    conn.close()
    sources_by_slug = {row['county_slug']: dict(row) for row in source_rows}

    counties = []
    for county in COUNTY_DATA.values():
        src = sources_by_slug.get(county['slug'])
        last_success = (src or {}).get('last_success_at') or ''
        last_success_dt = None
        if last_success:
            try:
                last_success_dt = datetime.strptime(last_success[:19], '%Y-%m-%d %H:%M:%S')
            except ValueError:
                last_success_dt = None

        is_enabled = bool((src or {}).get('is_enabled'))
        latest_error = (src or {}).get('latest_error') or ''

        if src is None:
            status = 'none'
            tone = 'red'
            label = 'Not contacted'
            days_since_success = None
        elif latest_error.strip():
            status = 'stalled'
            tone = 'amber'
            label = 'Stalled'
            days_since_success = (
                (now - last_success_dt).days if last_success_dt else None
            )
        elif not is_enabled:
            status = 'paused'
            tone = 'slate'
            label = 'Paused'
            days_since_success = (
                (now - last_success_dt).days if last_success_dt else None
            )
        elif last_success_dt is None:
            status = 'unknown'
            tone = 'slate'
            label = 'Awaiting first sync'
            days_since_success = None
        elif last_success_dt >= two_days:
            status = 'publishing'
            tone = 'emerald'
            label = 'Publishing'
            days_since_success = (now - last_success_dt).days
        elif last_success_dt >= fourteen_days:
            status = 'weekly'
            tone = 'green'
            label = 'Weekly'
            days_since_success = (now - last_success_dt).days
        else:
            status = 'stale'
            tone = 'amber'
            label = 'Stale'
            days_since_success = (now - last_success_dt).days

        counties.append({
            'slug': county['slug'],
            'name': county['name'],
            'seat': county.get('seat', ''),
            'source': src,
            'has_source': src is not None,
            'status': status,
            'tone': tone,
            'label': label,
            'days_since_success': days_since_success,
        })

    # Sort: active statuses first (publishing, weekly), then by name.
    status_order = {
        'publishing': 0,
        'weekly': 1,
        'stalled': 2,
        'paused': 3,
        'stale': 4,
        'unknown': 5,
        'none': 6,
    }
    counties.sort(key=lambda c: (status_order.get(c['status'], 99), c['name']))

    summary = {
        'total': len(counties),
        'publishing': sum(1 for c in counties if c['status'] == 'publishing'),
        'weekly': sum(1 for c in counties if c['status'] == 'weekly'),
        'stale_30d': sum(
            1 for c in counties
            if c['days_since_success'] is not None and c['days_since_success'] > 30
        ),
        'not_contacted': sum(1 for c in counties if c['status'] == 'none'),
    }

    return {
        'counties': counties,
        'summary': summary,
        'computed_at': now.strftime('%Y-%m-%d %H:%M UTC'),
    }


@app.route('/sources')
def public_sources():
    import time as _time

    now_ts = _time.time()
    payload = _SOURCES_CACHE.get('payload')
    fetched_at = _SOURCES_CACHE.get('fetched_at') or 0.0
    if payload is None or (now_ts - fetched_at) > _SOURCES_CACHE_TTL_SECONDS:
        payload = _build_sources_payload()
        _SOURCES_CACHE['payload'] = payload
        _SOURCES_CACHE['fetched_at'] = now_ts

    return render_template(
        'public_sources.html',
        counties=payload['counties'],
        summary=payload['summary'],
        computed_at=payload['computed_at'],
        page_title='Jail Roster Sources by County | Montana Blotter',
        meta_description=(
            'The complete list of Montana county jail roster sources used by '
            'Montana Blotter, with sync recency and disclosed gaps. Every '
            'county shows whether its roster is currently being published, '
            'stalled, or not yet onboarded.'
        ),
        canonical_url=f'{BASE_URL}/sources',
        og_title='Sources by County — Montana Blotter',
        og_description=(
            'Transparency page listing every Montana jail roster source, '
            'when it last synced, and which counties are still awaiting '
            'outreach.'
        ),
        active_nav='sources',
        current_year=datetime.now().year,
    )


@app.route('/careers')
def careers_page():
    return render_template(
        'careers.html',
        active_nav='careers',
        page_title='Careers',
        meta_description='Join the Montana Blotter team. We are building civic technology for Great Falls, Montana and beyond.',
        canonical_url=f'{BASE_URL}/careers',
        og_title='Careers — Montana Blotter',
        og_description='Open positions at Montana Blotter, a civic-tech platform based in Great Falls, Montana.',
        current_year=datetime.now().year,
    )


_PII_TYPE_DESCRIPTIONS = {
    'ssn': 'Social Security numbers — never published. Triggered: any 9-digit pattern with a valid SSN prefix.',
    'dob': 'Dates of birth labeled as personal (DOB, birthday, born on). Birthdays that appear as event context are kept.',
    'mt_dl': 'Montana driver-license numbers. Format-validated against the MT DL pattern.',
    'phone': 'Phone numbers — redaction triggered when the number is paired with a personal label (caller, victim, witness).',
    'home_address': 'Street addresses — redaction triggered when a residential identifier (apartment, trailer, home) is paired with a personal label.',
    'email': 'Personal email addresses paired with a victim, witness, or reporting-party label.',
    'other': 'Other PII surfaced by Claude during tone/context review. Re-reviewed manually before publication.',
}


@app.route('/trends')
def trends():
    conn = get_db()
    weekly_snapshot = _weekly_snapshot(conn)
    latest_weekly_digest = _latest_weekly_digest(conn)
    conn.close()
    return render_template(
        'trends.html',
        weekly_snapshot=weekly_snapshot,
        latest_weekly_digest=latest_weekly_digest,
        current_year=datetime.now().year,
    )


@app.route('/embed')
def embed_widget_demo():
    """Public-facing demo page for the embeddable blotter widget.

    Other Montana sites (city pages, town sites, civic groups) can drop a
    single <script> tag to render recent public-safety calls for a chosen
    county. This page shows what the widget looks like and how to embed it.
    """
    conn = get_db()
    county_rows = conn.execute(
        "SELECT DISTINCT county, COUNT(*) AS n FROM records "
        "WHERE county IS NOT NULL AND county != '' "
        "GROUP BY county ORDER BY n DESC LIMIT 20"
    ).fetchall()
    conn.close()
    return render_template(
        'embed_demo.html',
        current_year=datetime.now().year,
        counties=[r['county'] for r in county_rows],
    )


@app.route('/embed/blotter.js')
def embed_blotter_js():
    """Returns a tiny JS shim that injects the blotter widget.

    Query params:
        county — county name (default 'Gallatin')
        limit — number of records to show (default 8, max 25)
        title — optional custom header
        theme — 'light' or 'dark' (default 'light')
        target — id of the element to render into (default: writes to its own div)
    """
    county = (request.args.get('county') or 'Gallatin')[:60]
    limit = max(1, min(25, request.args.get('limit', 8, type=int)))
    title = (request.args.get('title') or f'{county} County Blotter')[:120]
    theme = (request.args.get('theme') or 'light')
    target = (request.args.get('target') or '')[:80]

    # The JS is generated server-side so query params can be inlined.
    # It is intentionally small and dependency-free.
    js = f"""(function(){{
  var cfg={{county:{county!r},limit:{limit},title:{title!r},theme:{theme!r},target:{target!r}}};
  var api='/api/embed/blotter.json?county='+encodeURIComponent(cfg.county)+'&limit='+cfg.limit;
  var host=document.getElementById(cfg.target);
  if(!host){{
    host=document.createElement('div');
    host.className='mt-blotter-embed';
    host.setAttribute('data-mt-theme',cfg.theme);
    var s=document.getElementById('mt-blotter-embed-'+cfg.county.toLowerCase().replace(/[^a-z0-9]+/g,'-'));
    if(s&&s.parentNode)s.parentNode.insertBefore(host,s);
    else document.body.appendChild(host);
  }}
  host.innerHTML='<div class="mt-blotter-embed__head"><strong>'+cfg.title+'</strong> &middot; <a href="https://mtblotter.com/county/'+encodeURIComponent(cfg.county)+'">more &rarr;</a></div><div class="mt-blotter-embed__list" data-state="loading">Loading&hellip;</div><div class="mt-blotter-embed__foot"><a href="https://mtblotter.com">Montana Blotter</a></div>';
  fetch(api).then(function(r){{return r.json()}}).then(function(d){{
    var list=host.querySelector('.mt-blotter-embed__list');
    if(!d.records||!d.records.length){{list.innerHTML='<em>No recent records.</em>';list.removeAttribute('data-state');return;}}
    list.removeAttribute('data-state');
    list.innerHTML=d.records.map(function(r){{
      var dt=(r.date||'').slice(0,10);
      var loc=(r.location||'').replace(/</g,'&lt;');
      var inc=(r.incident||'').replace(/</g,'&lt;');
      return '<div class="mt-blotter-embed__item"><time>'+dt+'</time> <span>'+inc+'</span> <small>'+loc+'</small></div>';
    }}).join('');
  }}).catch(function(){{
    var list=host.querySelector('.mt-blotter-embed__list');
    list.innerHTML='<em>Could not load records.</em>';
    list.removeAttribute('data-state');
  }});
}})();"""
    resp = Response(js, mimetype='application/javascript')
    resp.headers['Access-Control-Allow-Origin'] = '*'
    resp.headers['Cache-Control'] = 'public, max-age=300'
    return resp


@app.route('/api/embed/blotter.json')
def api_embed_blotter():
    """JSON feed used by the embed widget.

    Returns the most recent public records for a county. No PII, no
    officer names, no personal addresses. Date is YYYY-MM-DD only.
    """
    county = (request.args.get('county') or '').strip()[:60]
    limit = max(1, min(25, request.args.get('limit', 8, type=int)))

    conn = get_db()
    if county:
        rows = conn.execute(
            """
            SELECT id, date, time, location, incident, charge_category
            FROM records
            WHERE county = ?
            ORDER BY date DESC, id DESC
            LIMIT ?
            """,
            (county, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT id, date, time, location, incident, charge_category
            FROM records
            ORDER BY date DESC, id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    conn.close()

    out = {
        'county': county or None,
        'count': len(rows),
        'records': [dict(r) for r in rows],
        'source': 'mtblotter.com',
        'attribution': 'Montana Blotter public records',
    }
    resp = jsonify(out)
    resp.headers['Access-Control-Allow-Origin'] = '*'
    resp.headers['Cache-Control'] = 'public, max-age=300'
    return resp


@app.route('/blog')
def blog():
    conn = get_db()
    page = max(1, request.args.get('page', 1, type=int))
    per_page = 10
    latest_weekly_digest = _latest_weekly_digest(conn)
    category = request.args.get('category', '').strip().lower()

    # The blog uses `primary_category` (guide / analysis / editorial / None for
    # the daily auto-roundups). The old `category` column check was dead code.
    bp_columns = {row[1] for row in conn.execute('PRAGMA table_info(blog_posts)')}
    has_category = 'primary_category' in bp_columns

    # Featured post + category pills only when the column exists (older
    # test/schema snapshots may not have migrated primary_category yet).
    featured = None
    categories = []
    if has_category:
        featured = conn.execute(
            """SELECT * FROM blog_posts
               WHERE published=1 AND primary_category IN ('guide','analysis','editorial')
               ORDER BY created_at DESC LIMIT 1"""
        ).fetchone()
        categories = conn.execute(
            """SELECT lower(primary_category) AS cat, COUNT(*) AS n
               FROM blog_posts WHERE published=1 AND primary_category IS NOT NULL
               GROUP BY lower(primary_category) ORDER BY n DESC"""
        ).fetchall()

    if category and has_category:
        total = conn.execute(
            'SELECT COUNT(*) FROM blog_posts WHERE published=1 AND lower(primary_category)=?',
            (category,)).fetchone()[0]
        posts = conn.execute(
            'SELECT * FROM blog_posts WHERE published=1 AND lower(primary_category)=? ORDER BY created_at DESC LIMIT ? OFFSET ?',
            (category, per_page, (page - 1) * per_page)).fetchall()
    else:
        category = ''
        total = conn.execute(
            'SELECT COUNT(*) FROM blog_posts WHERE published=1').fetchone()[0]
        posts = conn.execute(
            'SELECT * FROM blog_posts WHERE published=1 ORDER BY created_at DESC LIMIT ? OFFSET ?',
            (per_page, (page - 1) * per_page)).fetchall()

    total_pages = max(1, (total + per_page - 1) // per_page)
    conn.close()
    return render_template('blog.html', posts=posts, total=total,
                           page=page, total_pages=total_pages,
                           active_category=category,
                           featured=featured,
                           categories=categories,
                           latest_weekly_digest=latest_weekly_digest,
                           current_year=datetime.now().year)


@app.route('/blog/<slug>')
def blog_post(slug):
    conn = get_db()
    post = conn.execute(
        'SELECT * FROM blog_posts WHERE slug=? AND published=1', (slug,)).fetchone()
    if not post:
        conn.close()
        return render_template('404.html'), 404
    comment_thread = _public_comments_context(conn, 'blog_post', post['id'])

    # Reading time: ~200 wpm, minimum 1 minute.
    word_count = len((post['body'] or '').split())
    reading_time = max(1, round(word_count / 200))

    # Related posts: same primary_category first (excluding this one), then
    # fall back to the most recent other published posts. Older schemas still
    # need a category key for the template when primary_category is absent.
    related = []
    has_category = 'primary_category' in post.keys()
    category_column = 'primary_category' if has_category else 'NULL AS primary_category'
    cat = post['primary_category'] if has_category else None
    if cat:
        related = conn.execute(
            """SELECT slug, title, excerpt, primary_category FROM blog_posts
               WHERE published=1 AND primary_category=? AND id!=?
               ORDER BY created_at DESC LIMIT 3""",
            (cat, int(post['id']))).fetchall()
    if len(related) < 3:
        exclude_slugs = [r['slug'] for r in related]
        if exclude_slugs:
            extra = conn.execute(
                f"""SELECT slug, title, excerpt, {category_column} FROM blog_posts
                    WHERE published=1 AND id!=? AND slug NOT IN (%s)
                    ORDER BY created_at DESC LIMIT ?""" % (
                    ','.join('?' * len(exclude_slugs))),
                [int(post['id'])] + exclude_slugs + [3 - len(related)]).fetchall()
        else:
            extra = conn.execute(
                f"""SELECT slug, title, excerpt, {category_column} FROM blog_posts
                    WHERE published=1 AND id!=?
                    ORDER BY created_at DESC LIMIT ?""",
                [int(post['id']), 3 - len(related)]).fetchall()
        related = list(related) + list(extra)

    conn.close()
    return render_template('blog_post.html', post=post,
                           comment_thread=comment_thread,
                           reading_time=reading_time,
                           related_posts=related,
                           current_year=datetime.now().year)


# ==========================================
# PUBLIC READ-ONLY API (blotter_api.py)
# ==========================================
# NOTE: Disabled while the redesign is consolidated. The /api/records and
# /api/counties endpoints in blueprints/api.py are the canonical versions.
# from blotter_api import api as blotter_api
# app.register_blueprint(blotter_api)

# ==========================================
# ADMIN BLUEPRINT
# ==========================================
from blueprints.admin import register_admin_blueprint
register_admin_blueprint(app)
register_api_blueprint(app)
register_auth_blueprint(app)
register_payments_blueprint(app)
register_black_friday_blueprint(app)
register_datacenter_blueprint(app)
register_code_violations_blueprint(app, get_db=get_db)
register_license_sanctions_blueprint(app, get_db=get_db)
register_sex_offender_blueprint(app, get_db=get_db)
register_public_salaries_blueprint(app, get_db=get_db)
register_government_spending_blueprint(app, get_db=get_db)
register_crime_trends_blueprint(app, get_db=get_db)
register_crime_database_blueprint(app, get_db=get_db)
register_case_lifecycles_blueprint(app, get_db=get_db)
register_watchdog_blueprint(app)
register_api_lea(app)
register_lea_panel(app)
register_lea_portal(app)
register_lea_connect(app)
app.register_blueprint(recovery_ads_bp)
app.register_blueprint(attorney_ads_bp)
app.register_blueprint(attorney_checkout_bp)
app.register_blueprint(bail_bond_ads_bp)
app.register_blueprint(lawyer_ads_bp)
from blueprints.client_portal import client_portal_bp
app.register_blueprint(client_portal_bp)
from blueprints.sponsored_listings import sponsored_bp
app.register_blueprint(sponsored_bp)
from blueprints.api_keys import api_keys_bp
app.register_blueprint(api_keys_bp)
from blueprints.funny import funny_bp
app.register_blueprint(funny_bp)
from blueprints.admin_geocode import admin_geocode_bp
app.register_blueprint(admin_geocode_bp)
app.register_blueprint(threedhub_bp)
app.register_blueprint(chat_agent_bp)
app.register_blueprint(sitemap_bp)
app.after_request(after_api_request)


@app.route("/new")
def new_frontend():
    return app.send_static_file("new/index.html")


@app.route("/docs/<path:filename>")
def serve_docs(filename):
    return send_from_directory(
        os.path.join(app.root_path, "docs"), filename
    )


# ==========================================
# FACEBOOK PUBLISHER ADMIN
# ==========================================

@app.route('/admin/facebook/connect')
@login_required
def admin_facebook_connect():
    import secrets as _secrets
    state = _secrets.token_urlsafe(16)
    session['fb_oauth_state'] = state
    app_id = getattr(config, 'FACEBOOK_APP_ID', '').strip()
    graph_version = getattr(config, 'FACEBOOK_GRAPH_API_VERSION', 'v22.0')
    redirect_uri = url_for('admin_facebook_callback', _external=True)
    scope = 'pages_manage_posts,pages_read_engagement,pages_show_list'
    oauth_url = (
        f"https://www.facebook.com/{graph_version}/dialog/oauth"
        f"?client_id={app_id}&redirect_uri={redirect_uri}"
        f"&scope={scope}&state={state}"
    )
    return redirect(oauth_url)


@app.route('/admin/facebook/callback')
@login_required
def admin_facebook_callback():
    import requests as _req
    error = request.args.get('error')
    if error:
        flash(f"Facebook login cancelled or denied: {error}")
        return redirect(url_for('admin_facebook'))

    state = request.args.get('state')
    if state != session.pop('fb_oauth_state', None):
        flash('Invalid OAuth state — possible CSRF. Please try again.')
        return redirect(url_for('admin_facebook'))

    code = request.args.get('code')
    if not code:
        flash('No code returned from Facebook.')
        return redirect(url_for('admin_facebook'))

    app_id = getattr(config, 'FACEBOOK_APP_ID', '').strip()
    app_secret = getattr(config, 'FACEBOOK_APP_SECRET', '').strip()
    graph_version = getattr(config, 'FACEBOOK_GRAPH_API_VERSION', 'v22.0')
    redirect_uri = url_for('admin_facebook_callback', _external=True)

    # Exchange code for short-lived user token
    token_resp = _req.get(
        f'https://graph.facebook.com/{graph_version}/oauth/access_token',
        params={'client_id': app_id, 'client_secret': app_secret,
                'redirect_uri': redirect_uri, 'code': code},
        timeout=15,
    )
    token_data = token_resp.json()
    short_token = token_data.get('access_token')
    if not short_token:
        flash(f"Failed to get user token: {token_data.get('error', {}).get('message', 'unknown')}")
        return redirect(url_for('admin_facebook'))

    # Exchange for long-lived user token (60-day)
    ll_resp = _req.get(
        f'https://graph.facebook.com/{graph_version}/oauth/access_token',
        params={'grant_type': 'fb_exchange_token', 'client_id': app_id,
                'client_secret': app_secret, 'fb_exchange_token': short_token},
        timeout=15,
    )
    ll_data = ll_resp.json()
    long_token = ll_data.get('access_token', short_token)

    # Get pages this user manages
    accounts_resp = _req.get(
        f'https://graph.facebook.com/{graph_version}/me/accounts',
        params={'access_token': long_token, 'fields': 'id,name,access_token'},
        timeout=15,
    )
    accounts = accounts_resp.json().get('data', [])

    if not accounts:
        flash('No Facebook pages found for this account. Make sure you are an admin of the Montana Blotter page and approved all permissions.')
        return redirect(url_for('admin_facebook'))

    # Find Montana Blotter page by stored page_id, or fall back to first page
    conn = get_db()
    try:
        stored_page_id = conn.execute(
            "SELECT value FROM app_settings WHERE key='facebook_page_id'"
        ).fetchone()
        stored_page_id = (stored_page_id['value'] if stored_page_id else '').strip()

        page = next((p for p in accounts if p['id'] == stored_page_id), accounts[0])
        page_token = page.get('access_token', '')
        page_id = page['id']
        page_name = page.get('name', page_id)

        save_facebook_settings({
            'page_id': page_id,
            'access_token': page_token,
            'enabled': True,
            'auto_enqueue_enabled': True,
            'auto_publish_enabled': True,
            'max_per_run': 3,
            'base_url': 'https://mtblotter.com',
        })
        flash(f'Connected to Facebook page "{page_name}" (ID: {page_id}). Ready to publish!')
    finally:
        conn.close()

    return redirect(url_for('admin_facebook'))


@app.route('/admin/facebook', methods=['GET', 'POST'])
@login_required
def admin_facebook():
    conn = get_db()
    try:
        if request.method == 'POST':
            action = request.form.get('action', '')

            if action == 'save_settings':
                save_facebook_settings({
                    'page_id': request.form.get('page_id', ''),
                    'access_token': request.form.get('access_token', ''),
                    'template': request.form.get('template', ''),
                    'base_url': request.form.get('base_url', ''),
                    'enabled': 'enabled' in request.form,
                    'auto_enqueue_enabled': 'auto_enqueue_enabled' in request.form,
                    'auto_publish_enabled': 'auto_publish_enabled' in request.form,
                    'max_per_run': request.form.get('max_per_run', 3),
                })
                flash('Facebook settings saved.')

            elif action == 'queue_post':
                post_id = request.form.get('post_id')
                if post_id:
                    result = queue_post(
                        post_id=int(post_id),
                        content_type='blotter',
                        enqueue_source='admin_manual',
                        created_by_user_id=current_user.id,
                    )
                    if result.get('ok'):
                        flash(f"Post #{post_id} queued (queue #{result.get('queue_id')}).")
                    else:
                        flash(f"Could not queue post: {result.get('error')}")

            elif action == 'queue_recent':
                limit = int(request.form.get('limit', 10) or 10)
                result = queue_recent_posts(limit=limit, created_by_user_id=current_user.id)
                flash(f"Queued {result['created']} new, requeued {result['requeued']}, skipped {result['skipped']}.")

            elif action == 'run_publisher':
                max_items = int(request.form.get('max_items', 3) or 3)
                result = run_facebook_queue(max_items=max_items, manual_trigger=True)
                flash(f"Publisher ran: posted {result.get('posted', 0)}, failed {result.get('failed', 0)}.")

            elif action == 'publish_queue_item':
                queue_id = request.form.get('queue_id')
                if queue_id:
                    result = publish_queue_item(int(queue_id))
                    if result.get('ok'):
                        flash(f"Posted to Facebook (FB ID: {result.get('facebook_post_id')}).")
                    else:
                        flash(f"Publish failed: {result.get('error')}")

            elif action == 'retry_queue_item':
                queue_id = request.form.get('queue_id')
                if queue_id:
                    conn.execute(
                        "UPDATE facebook_post_queue SET status='queued', last_error=NULL, "
                        "updated_at=datetime('now') WHERE id=? AND status IN ('failed','skipped')",
                        (int(queue_id),),
                    )
                    conn.commit()
                    flash(f'Queue item #{queue_id} reset to queued.')

            return redirect(url_for('admin_facebook'))

        settings = load_facebook_settings(conn)
        token_preview = mask_token(settings.get('access_token', ''))

        recent_posts = conn.execute(
            """
            SELECT p.id, p.title, p.county, p.incident_date,
                   fpq.status AS queue_status
            FROM posts p
            LEFT JOIN facebook_post_queue fpq ON fpq.post_id = p.id
            WHERE COALESCE(p.audit_status, 'pending') = 'clean'
            ORDER BY p.incident_date DESC, p.created_at DESC
            LIMIT 25
            """
        ).fetchall()

        queue_rows = conn.execute(
            """
            SELECT fpq.id, fpq.post_id, fpq.status, fpq.attempts, fpq.max_attempts,
                   fpq.facebook_post_id, fpq.last_error, fpq.created_at,
                   p.title, p.county, p.incident_date
            FROM facebook_post_queue fpq
            LEFT JOIN posts p ON p.id = fpq.post_id
            ORDER BY fpq.created_at DESC
            LIMIT 50
            """
        ).fetchall()

        return render_template(
            'admin_facebook.html',
            settings=settings,
            token_preview=token_preview,
            recent_posts=recent_posts,
            queue_rows=queue_rows,
        )
    finally:
        conn.close()


@app.route('/admin/analytics')
@login_required
def admin_analytics():
    conn = get_db()
    context = _analytics_hub_context(
        conn,
        date_from=request.args.get('date_from'),
        date_to=request.args.get('date_to'),
        path_prefix=request.args.get('path_prefix'),
    )
    conn.close()
    return render_template('admin_analytics_hub.html', analytics=context)


@app.route('/admin/site-stats')
@login_required
def admin_site_stats():
    """Site stats panel — top searches, current viewers, subscribers, visitor stats."""
    conn = get_db()
    pv_conn = connect_page_views()

    # --- Top searched names (from case_status_searches) ---
    top_names = conn.execute('''
        SELECT query_text AS name, COUNT(*) AS search_count
        FROM case_status_searches
        WHERE query_text != ''
        GROUP BY lower(query_text)
        ORDER BY search_count DESC
        LIMIT 20
    ''').fetchall()

    # --- Top searched items (all search types) ---
    top_searches = conn.execute('''
        SELECT query_text, COUNT(*) AS search_count
        FROM case_status_searches
        WHERE query_text != ''
        GROUP BY lower(query_text)
        ORDER BY search_count DESC
        LIMIT 30
    ''').fetchall()

    # --- Current viewers (last 5 minutes) ---
    current_viewers = pv_conn.execute('''
        SELECT COUNT(DISTINCT ip_hash) AS active_now
        FROM page_views
        WHERE created_at >= datetime('now', '-5 minutes')
    ''').fetchone()['active_now']

    # --- Subscriber stats ---
    subscriber_stats = conn.execute('''
        SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN active = 1 THEN 1 ELSE 0 END) AS active,
            SUM(CASE WHEN active = 0 THEN 1 ELSE 0 END) AS inactive,
            SUM(CASE WHEN subscriber_plan = 'free' THEN 1 ELSE 0 END) AS free_plan,
            SUM(CASE WHEN subscriber_plan != 'free' THEN 1 ELSE 0 END) AS paid_plan
        FROM subscribers
    ''').fetchone()

    recent_subscribers = conn.execute('''
        SELECT email, counties, subscriber_plan, created_at
        FROM subscribers
        ORDER BY created_at DESC
        LIMIT 10
    ''').fetchall()

    # --- Site visitor stats (last 30 days) ---
    visitor_stats = pv_conn.execute('''
        SELECT
            COUNT(*) AS total_views,
            COUNT(DISTINCT ip_hash) AS unique_visitors
        FROM page_views
        WHERE created_at >= datetime('now', '-30 days')
    ''').fetchone()

    daily_views = pv_conn.execute('''
        SELECT date(created_at) AS day, COUNT(*) AS views
        FROM page_views
        WHERE created_at >= datetime('now', '-30 days')
        GROUP BY day
        ORDER BY day
    ''').fetchall()

    top_pages = pv_conn.execute('''
        SELECT path, COUNT(*) AS views
        FROM page_views
        WHERE created_at >= datetime('now', '-30 days')
        GROUP BY path
        ORDER BY views DESC
        LIMIT 15
    ''').fetchall()

    top_referrers = pv_conn.execute('''
        SELECT referrer, COUNT(*) AS views
        FROM page_views
        WHERE created_at >= datetime('now', '-30 days')
          AND referrer IS NOT NULL AND referrer != ''
        GROUP BY referrer
        ORDER BY views DESC
        LIMIT 10
    ''').fetchall()

    conn.close()
    pv_conn.close()

    return render_template('admin_site_stats.html',
                         top_names=top_names,
                         top_searches=top_searches,
                         current_viewers=current_viewers,
                         subscriber_stats=subscriber_stats,
                         recent_subscribers=recent_subscribers,
                         visitor_stats=visitor_stats,
                         daily_views=daily_views,
                         top_pages=top_pages,
                         top_referrers=top_referrers)


# ==========================================
# VISITOR ANALYTICS
# ==========================================

@app.route('/admin/visitors')
@login_required
def admin_visitors():
    return redirect(url_for('admin_analytics', tab='traffic'))


# ==========================================
# ERROR HANDLERS
# ==========================================



# ==========================================
# HERMES WORKSPACE WEBSOCKET
# ==========================================

try:
    from flask_sock import Sock as _Sock
    import time as _time

    _sock = _Sock(app)

    @_sock.route('/ws/agents')
    def ws_agents(ws):
        import json as _json
        conn = get_db()
        try:
            payload = build_agent_dashboard_payload(conn)
        finally:
            conn.close()
        ws.send(_json.dumps({'type': 'snapshot', **payload}))
        while True:
            _time.sleep(10)
            conn = get_db()
            try:
                payload = build_agent_dashboard_payload(conn)
            finally:
                conn.close()
            ws.send(_json.dumps({'type': 'snapshot', **payload}))
except ImportError:
    pass

@app.errorhandler(404)
def not_found(e):
    return render_template('404.html'), 404


@app.route('/uploads/<path:filename>')
def serve_upload(filename):
    """Serve files from the uploads directory.

    DOCX files are blocked at this route. The daily HCSO jail roster DOCX
    is a full unredacted roster (names, ages, charges, bond amounts,
    warrant details) that the email worker archives here for operator
    reference — it's never intended for anonymous web distribution. The
    rendered booking data still appears on /jail-bookings/hill, but the
    raw DOCX is no longer fetchable from /uploads/. Police-blotter PDFs
    (the rest of the uploads/ directory) are public records already
    curated by the sending agency and continue to serve normally.
    """
    if filename.lower().endswith('.docx'):
        abort(403)
    response = send_from_directory(config.UPLOAD_DIR, filename)
    ext = os.path.splitext(filename)[1].lower()
    if ext in {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg', '.pdf'}:
        response.headers['Cache-Control'] = 'public, max-age=604800'
    return response


def _booking_photo_response(booking_id: int, sha256: str, *, thumb: bool) -> Response:
    conn = get_db()
    try:
        row = conn.execute(
            '''
            SELECT image_bytes, thumb_bytes, mime
            FROM jail_booking_photos
            WHERE booking_id = ? AND sha256 = ?
            ''',
            (booking_id, sha256),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        abort(404)
    payload = row['thumb_bytes'] if thumb else row['image_bytes']
    response = Response(payload, mimetype=row['mime'] or 'image/jpeg')
    # Photos are immutable: a new photo gets a new sha256 in the URL.
    response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    response.headers['ETag'] = f'"{sha256}"'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@app.route('/booking/<int:booking_id>/photo/<sha256>.jpg')
def booking_photo(booking_id: int, sha256: str):
    """Full-size booking photo stored with the record."""
    return _booking_photo_response(booking_id, sha256, thumb=False)


@app.route('/booking/<int:booking_id>/thumb/<sha256>.jpg')
def booking_thumb(booking_id: int, sha256: str):
    """Thumbnail version of a stored booking photo."""
    return _booking_photo_response(booking_id, sha256, thumb=True)


# ==========================================
# PREMIUM PUBLIC PAGES
# ==========================================

@app.route('/crime-map')
def crime_map():
    return render_template('crime_map.html')


@app.route('/crime-atlas')
def crime_atlas():
    return render_template('crime_atlas.html')


@app.route('/crime-data')
def crime_data():
    from datetime import datetime
    return render_template('crime_data.html', current_year=datetime.now().year)


@app.route('/safety-scorecards')
def safety_scorecards():
    return render_template('safety_scorecards.html')


@app.route('/my-alerts')
def my_alerts():
    return render_template('alert_profiles.html')


# NOTE: /pricing is served by blueprints/bail_bond_ads.py::pricing_page —
# blueprints register before app.py routes, so a shadowed duplicate
# @app.route('/pricing') here (removed 2026-11-19, paywall audit) never ran.
# Do not re-add it; edit the blueprint version.


# ---------------------------------------------------------------------------
# B2B data API (/api/v1/data/*)
# Token-gated bulk data export for researchers, journalists, and civic
# integrators. Marketing page is at /data-api.
# ---------------------------------------------------------------------------
import hashlib as _hashlib
import secrets as _secrets
from datetime import datetime as _dt


def _hash_api_token(plaintext: str) -> str:
    return _hashlib.sha256(plaintext.encode('utf-8')).hexdigest()


def _new_api_token() -> str:
    """Generate a plaintext API token. Format: mb_live_<32 random chars>."""
    return 'mb_live_' + _secrets.token_urlsafe(32)


def _check_api_token():
    """Look up the bearer token from the request and enforce rate limit.

    Returns (token_row, error_response_tuple). On success, error is None.
    On any failure, token_row is None and the caller should return
    error_response_tuple directly.
    """
    auth = request.headers.get('Authorization', '')
    if not auth.startswith('Bearer '):
        return None, (jsonify({'error': 'missing_bearer_token',
                               'message': 'Pass Authorization: Bearer <token>.'}), 401)
    plaintext = auth[7:].strip()
    if not plaintext or len(plaintext) < 16:
        return None, (jsonify({'error': 'invalid_token'}), 401)

    h = _hash_api_token(plaintext)
    conn = get_db()
    row = conn.execute(
        'SELECT * FROM api_data_tokens WHERE token_hash = ? AND is_active = 1',
        (h,),
    ).fetchone()
    if not row:
        conn.close()
        return None, (jsonify({'error': 'invalid_token'}), 401)
    if row['expires_at'] and row['expires_at'] < _dt.utcnow().isoformat():
        conn.close()
        return None, (jsonify({'error': 'token_expired'}), 401)

    # Per-minute rate limit
    minute = _dt.utcnow().strftime('%Y-%m-%dT%H:%M')
    conn.execute(
        '''
        INSERT INTO api_data_token_hits (token_id, hit_minute, hit_count)
        VALUES (?, ?, 1)
        ON CONFLICT(token_id, hit_minute) DO UPDATE SET hit_count = hit_count + 1
        ''',
        (row['id'], minute),
    )
    hit = conn.execute(
        'SELECT hit_count FROM api_data_token_hits WHERE token_id = ? AND hit_minute = ?',
        (row['id'], minute),
    ).fetchone()
    conn.execute(
        'UPDATE api_data_tokens SET last_used_at = datetime("now") WHERE id = ?',
        (row['id'],),
    )
    conn.commit()
    conn.close()
    if hit and hit['hit_count'] > row['rate_limit_per_minute']:
        return None, (jsonify({
            'error': 'rate_limited',
            'limit_per_minute': row['rate_limit_per_minute'],
            'message': 'Slow down — you exceeded your per-minute cap.',
        }), 429)
    return row, None


def _api_v1_records():
    token, err = _check_api_token()
    if err:
        return err
    county = (request.args.get('county') or '').strip()[:60]
    since = (request.args.get('since') or '').strip()[:20]  # YYYY-MM-DD
    until = (request.args.get('until') or '').strip()[:20]
    limit = max(1, min(500, request.args.get('limit', 100, type=int)))
    page = max(1, request.args.get('page', 1, type=int))
    offset = (page - 1) * limit

    where, params = [], []
    if county:
        where.append('county = ?'); params.append(county)
    if since:
        where.append('date >= ?'); params.append(since)
    if until:
        where.append('date <= ?'); params.append(until)
    where_sql = ('WHERE ' + ' AND '.join(where)) if where else ''

    conn = get_db()
    total = conn.execute(
        f'SELECT COUNT(*) AS n FROM records {where_sql}', params
    ).fetchone()['n']
    rows = conn.execute(
        f'''
        SELECT id, date, time, location, incident, status, county,
               incident_type, charge_category, cfs_number
        FROM records
        {where_sql}
        ORDER BY date DESC, id DESC
        LIMIT ? OFFSET ?
        ''',
        params + [limit, offset],
    ).fetchall()
    conn.close()
    return jsonify({
        'tier': token['tier'],
        'page': page,
        'per_page': limit,
        'total': total,
        'count': len(rows),
        'records': [dict(r) for r in rows],
    })


def _api_v1_warrants():
    token, err = _check_api_token()
    if err:
        return err
    county = (request.args.get('county') or '').strip()[:60]
    status = (request.args.get('status') or 'active').strip()[:20]
    limit = max(1, min(500, request.args.get('limit', 100, type=int)))
    page = max(1, request.args.get('page', 1, type=int))
    offset = (page - 1) * limit

    where, params = ['status = ?'], [status]
    if county:
        where.append('county = ?'); params.append(county)
    where_sql = 'WHERE ' + ' AND '.join(where)

    conn = get_db()
    total = conn.execute(
        f'SELECT COUNT(*) AS n FROM warrants {where_sql}', params
    ).fetchone()['n']
    rows = conn.execute(
        f'''
        SELECT id, person_name, dob, county, city, warrant_type, charges_text,
               issued_by, issue_date, bond_amount, bond_type, status, source_url,
               first_seen_at, resolved_at
        FROM warrants
        {where_sql}
        ORDER BY first_seen_at DESC
        LIMIT ? OFFSET ?
        ''',
        params + [limit, offset],
    ).fetchall()
    conn.close()
    return jsonify({
        'tier': token['tier'],
        'page': page,
        'per_page': limit,
        'total': total,
        'count': len(rows),
        'warrants': [dict(r) for r in rows],
    })


def _api_v1_jail_bookings():
    token, err = _check_api_token()
    if err:
        return err
    county = (request.args.get('county') or '').strip()[:60]
    since = (request.args.get('since') or '').strip()[:20]
    limit = max(1, min(500, request.args.get('limit', 100, type=int)))
    page = max(1, request.args.get('page', 1, type=int))
    offset = (page - 1) * limit

    where, params = [], []
    if county:
        where.append('county_name = ?'); params.append(county)
    if since:
        where.append('booking_at >= ?'); params.append(since)
    where_sql = ('WHERE ' + ' AND '.join(where)) if where else ''

    conn = get_db()
    total = conn.execute(
        f'SELECT COUNT(*) AS n FROM jail_bookings {where_sql}', params
    ).fetchone()['n']
    rows = conn.execute(
        f'''
        SELECT id, person_name, age, booking_number, booking_at, release_at,
               charges_summary, arresting_agency, county_name, facility_name,
               booking_status, is_current, source_url
        FROM jail_bookings
        {where_sql}
        ORDER BY booking_at DESC
        LIMIT ? OFFSET ?
        ''',
        params + [limit, offset],
    ).fetchall()
    conn.close()
    return jsonify({
        'tier': token['tier'],
        'page': page,
        'per_page': limit,
        'total': total,
        'count': len(rows),
        'bookings': [dict(r) for r in rows],
    })


def _api_v1_posts():
    token, err = _check_api_token()
    if err:
        return err
    county = (request.args.get('county') or '').strip()[:60]
    limit = max(1, min(200, request.args.get('limit', 50, type=int)))
    page = max(1, request.args.get('page', 1, type=int))
    offset = (page - 1) * limit

    where, params = ["COALESCE(audit_status, 'pending') = 'clean'"], []
    if county:
        where.append('county = ?'); params.append(county)
    where_sql = 'WHERE ' + ' AND '.join(where)

    conn = get_db()
    total = conn.execute(
        f'SELECT COUNT(*) AS n FROM posts {where_sql}', params
    ).fetchone()['n']
    rows = conn.execute(
        f'''
        SELECT id, title, seo_title, seo_slug, summary, county, city, agency_name,
               incident_date, audit_status, meta_description, created_at
        FROM posts
        {where_sql}
        ORDER BY created_at DESC
        LIMIT ? OFFSET ?
        ''',
        params + [limit, offset],
    ).fetchall()
    conn.close()
    return jsonify({
        'tier': token['tier'],
        'page': page,
        'per_page': limit,
        'total': total,
        'count': len(rows),
        'posts': [dict(r) for r in rows],
    })


def _api_v1_summary():
    token, err = _check_api_token()
    if err:
        return err
    conn = get_db()
    out = {
        'tier': token['tier'],
        'totals': {
            'records': conn.execute('SELECT COUNT(*) AS n FROM records').fetchone()['n'],
            'warrants_active': conn.execute(
                "SELECT COUNT(*) AS n FROM warrants WHERE status='active'"
            ).fetchone()['n'],
            'warrants_resolved': conn.execute(
                "SELECT COUNT(*) AS n FROM warrants WHERE status IN ('cleared','resolved')"
            ).fetchone()['n'],
            'jail_bookings_30d': conn.execute(
                "SELECT COUNT(*) AS n FROM jail_bookings "
                "WHERE booking_at >= date('now', '-30 days')"
            ).fetchone()['n'],
            'posts_published': conn.execute(
                "SELECT COUNT(*) AS n FROM posts WHERE COALESCE(audit_status, 'pending') = 'clean'"
            ).fetchone()['n'],
        },
        'counties': [
            {'county': r['county'], 'records': r['n']}
            for r in conn.execute(
                "SELECT county, COUNT(*) AS n FROM records "
                "WHERE county IS NOT NULL AND county != '' "
                "GROUP BY county ORDER BY n DESC"
            ).fetchall()
        ],
    }
    conn.close()
    return jsonify(out)


def _api_v1_jail_wire():
    token, err = _check_api_token()
    if err:
        return err
    conn = get_db()
    try:
        context = _jail_wire_context(conn)
    finally:
        conn.close()
    return jsonify({'tier': token['tier'], 'wire': 'jail', **context})


def _api_v1_court_wire():
    token, err = _check_api_token()
    if err:
        return err
    conn = get_db()
    try:
        context = _court_wire_context(conn)
    finally:
        conn.close()
    return jsonify({'tier': token['tier'], 'wire': 'court', **context})


def _api_v1_consumer_protection():
    token, err = _check_api_token()
    if err:
        return err
    conn = get_db()
    try:
        context = consumer_protection_context(conn)
    finally:
        conn.close()
    return jsonify({'tier': token['tier'], 'consumer_protection': context})


def _api_v1_daily_brief():
    token, err = _check_api_token()
    if err:
        return err
    conn = get_db()
    try:
        context = _daily_brief_context(conn)
    finally:
        conn.close()
    context['generated_at'] = context['generated_at'].isoformat()
    return jsonify({'tier': token['tier'], 'daily_brief': context})


# ---------------------------------------------------------------------------
# /api/v1/disposition/lookup — person → court outcome + jail booking cross-lookup
# ---------------------------------------------------------------------------
def _api_v1_disposition_lookup():
    """Arrest → court disposition lookup. Returns matching court cases + related bookings.

    Accepts both GET (query string) and POST (JSON body). Auth via Bearer token
    (api_data_tokens, same as the /api/v1/data/* siblings).

    Query params (GET) / JSON body (POST):
      name:           Person name in any format ('Brian Laird', 'Laird, Brian',
                      'Laird, Brian Q'). Required if case_number omitted.
      county:         Optional county filter (narrows both court and bookings).
      case_number:    Optional exact case number (e.g. 'DA 17-0348').
      include_bookings: '1'/'0' or true/false. Default true. Skip the jail-booking
                      cross-link for a faster response.
      limit:          Max cases per person. Default 25, max 100.

    Response: JSON with query echo, match_count, matches[], data_as_of, warnings[].
    """
    token, err = _check_api_token()
    if err:
        return err

    if request.method == 'POST':
        body = request.get_json(silent=True) or {}
        name = (body.get('name') or '').strip()[:200]
        county = (body.get('county') or '').strip()[:60]
        case_number = (body.get('case_number') or '').strip()[:60]
        ib_raw = body.get('include_bookings', True)
        include_bookings = ib_raw if isinstance(ib_raw, bool) else str(ib_raw).lower() not in ('0', 'false', 'no')
        try:
            limit = int(body.get('limit', 25))
        except (TypeError, ValueError):
            limit = 25
    else:
        name = (request.args.get('name') or '').strip()[:200]
        county = (request.args.get('county') or '').strip()[:60]
        case_number = (request.args.get('case_number') or '').strip()[:60]
        include_bookings = (request.args.get('include_bookings', '1').lower() not in ('0', 'false', 'no'))
        try:
            limit = int(request.args.get('limit', 25))
        except (TypeError, ValueError):
            limit = 25

    if not name and not case_number:
        return jsonify({
            'error': 'missing_input',
            'message': 'Provide at least a name or case_number query parameter.',
        }), 400

    conn = get_db()
    try:
        result = lookup_disposition(
            conn,
            name=name or None,
            county=county or None,
            case_number=case_number or None,
            include_bookings=include_bookings,
            limit=limit,
        )
    finally:
        conn.close()

    # Enrich response with the caller's tier so they can confirm which plan answered.
    result['tier'] = token['tier'] if token else None
    return jsonify(result)


# ---------------------------------------------------------------------------
# Disposition API — Stripe checkout + webhook handling
# $19/month subscription, creates an api_data_tokens row with tier='disposition'.
# Marketing page is at /disposition-api. Auth: same as warrant checkout
# (must be a logged-in public_user).
# ---------------------------------------------------------------------------
_DISPOSITION_API_PRICE_ID = getattr(config, 'STRIPE_DISPOSITION_API_PRICE_ID', None) or ''
_DISPOSITION_PAYMENT_LINK = getattr(
    config, 'STRIPE_DISPOSITION_PAYMENT_LINK', ''
) or 'https://buy.stripe.com/test_DISPOSITION_API_PLACEHOLDER'


@app.route('/api/v1/disposition/checkout', methods=['POST'])
def disposition_api_checkout():
    """Start a Stripe Checkout Session for the Disposition API subscription.

    Requires login (mirrors warrant_access). On success the user is redirected
    to Stripe; the webhook handler (_apply_disposition_api_stripe_event) creates
    the api_data_tokens row and emails the token.
    """
    public_user_id = session.get('public_user_id')
    if not public_user_id:
        flash('Please log in or create an account to subscribe.', 'info')
        return redirect('/login?next=/disposition-api')
    email = None
    try:
        conn = get_db()
        row = conn.execute(
            'SELECT email FROM public_users WHERE id = ?', (int(public_user_id),)
        ).fetchone()
        conn.close()
        if row:
            email = row['email'] or None
    except Exception:
        app.logger.exception('disposition-api checkout: DB error fetching user %s', public_user_id)

    base_url = (getattr(config, 'BASE_URL', '') or '').strip() or request.host_url.rstrip('/')

    if _DISPOSITION_API_PRICE_ID:
        # Programmatic Checkout Session path
        try:
            keys = config.STRIPE_SECRET_KEY if hasattr(config, 'STRIPE_SECRET_KEY') else None
            if not keys:
                raise RuntimeError('STRIPE_SECRET_KEY not configured')
            import stripe
            stripe.api_key = keys
            checkout_session = stripe.checkout.Session.create(
                mode='subscription',
                client_reference_id=str(public_user_id),
                customer_email=email or None,
                line_items=[{'price': _DISPOSITION_API_PRICE_ID, 'quantity': 1}],
                success_url=f"{base_url}/checkout/disposition-api/success?session_id={{CHECKOUT_SESSION_ID}}",
                cancel_url=f"{base_url}/disposition-api?canceled=1",
                subscription_data={
                    'metadata': {
                        'flow': 'disposition_api',
                        'public_user_id': str(public_user_id),
                    },
                },
                metadata={
                    'flow': 'disposition_api',
                    'public_user_id': str(public_user_id),
                },
            )
            url = checkout_session.url
            if url:
                app.logger.info('disposition-api checkout: created session for user %s', public_user_id)
                return redirect(url)
        except Exception:
            app.logger.exception('disposition-api checkout: session create failed, falling back')

    # Fall back to Payment Link if configured, else 503
    if _DISPOSITION_PAYMENT_LINK and 'PLACEHOLDER' not in _DISPOSITION_PAYMENT_LINK:
        from urllib.parse import urlencode
        params = {'client_reference_id': str(public_user_id)}
        if email:
            params['prefilled_email'] = email
        return redirect(f"{_DISPOSITION_PAYMENT_LINK}?{urlencode(params)}")

    return jsonify({
        'error': 'payments_not_configured',
        'message': 'Disposition API billing is not yet active. Email support@mtblotter.com for early access.',
    }), 503


@app.route('/checkout/disposition-api/success')
def disposition_api_checkout_success():
    return render_template(
        'checkout_disposition_success.html',
        current_year=datetime.now().year,
        page_title='Disposition API — Subscribed',
    )


# Public marketing page for the B2B API
@app.route('/data-api')
def data_api_landing():
    return render_template(
        'data_api.html',
        current_year=datetime.now().year,
        canonical_url=f'{BASE_URL}/data-api',
    )


# Public marketing page for the Arrest → Court Disposition API
@app.route('/disposition-api')
def disposition_api_landing():
    return render_template(
        'disposition_api.html',
        current_year=datetime.now().year,
        canonical_url=f'{BASE_URL}/disposition-api',
    )


# ---------------------------------------------------------------------------
# Attorney referral directory (/attorneys, plus widget for warrant pages)
# ---------------------------------------------------------------------------
def _pick_attorneys_for_county(county: str, limit: int = 1):
    """Return up to `limit` active attorney referrals for a county.

    Sponsored Gold > Silver > free, then by sort_order, then by name.
    """
    if not county:
        return []
    conn = get_db()
    rows = conn.execute(
        '''
        SELECT id, county, name, firm, phone, email, website, practice_areas, blurb,
               sponsored, sponsor_tier, logo_path, photo_path, tagline
        FROM attorney_referrals
        WHERE county = ? AND is_active = 1
        ORDER BY
            CASE sponsor_tier WHEN 'gold' THEN 0 WHEN 'silver' THEN 1 ELSE 2 END,
            sort_order ASC,
            name ASC
        LIMIT ?
        ''',
        (county, limit),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@app.route('/attorneys')
def attorneys_directory():
    """Public directory of Montana defense attorneys by county.

    Sponsored Gold > Silver > free, then by sort_order, then by name.
    One row can cover multiple counties via the JSON `counties` column;
    statewide resources have counties == ["*"] and are duplicated into
    every county bucket.
    """
    import json as _json

    COUNTIES_CANONICAL = [
        'Beaverhead', 'Big Horn', 'Blaine', 'Broadwater', 'Carbon',
        'Carter', 'Cascade', 'Chouteau', 'Custer', 'Daniels',
        'Dawson', 'Deer Lodge', 'Fallon', 'Fergus', 'Flathead',
        'Gallatin', 'Garfield', 'Glacier', 'Golden Valley', 'Granite',
        'Hill', 'Jefferson', 'Judith Basin', 'Lake', 'Lewis and Clark',
        'Liberty', 'Lincoln', 'Madison', 'McCone', 'Meagher',
        'Mineral', 'Missoula', 'Musselshell', 'Park', 'Petroleum',
        'Phillips', 'Pondera', 'Powder River', 'Powell', 'Prairie',
        'Ravalli', 'Richland', 'Roosevelt', 'Rosebud', 'Sanders',
        'Sheridan', 'Silver Bow', 'Stillwater', 'Sweet Grass', 'Teton',
        'Toole', 'Treasure', 'Valley', 'Wheatland', 'Wibaux',
        'Yellowstone',
    ]

    conn = get_db()
    rows = conn.execute(
        '''
        SELECT id, county, name, firm, phone, email, website, practice_areas, blurb,
               sponsored, sponsor_tier, logo_path, photo_path, tagline, counties
        FROM attorney_referrals
        WHERE is_active = 1
        ORDER BY
            CASE sponsor_tier WHEN 'gold' THEN 0 WHEN 'silver' THEN 1 ELSE 2 END,
            sort_order ASC,
            name ASC
        '''
    ).fetchall()
    conn.close()

    by_county: dict = {}
    statewide_entries: list = []
    statewide_count = 0

    for r in rows:
        d = dict(r)
        try:
            counties = _json.loads(d.get('counties') or '[]')
        except Exception:
            counties = []
        if not counties or counties == [d['county']] or d['county'] == 'Statewide':
            # legacy rows: cover only their own county
            coverage = [d['county']] if d['county'] != 'Statewide' else []
        else:
            coverage = counties

        if not coverage:
            statewide_entries.append(d)
            continue

        if '*' in coverage:
            # apply to every canonical county
            for c in COUNTIES_CANONICAL:
                by_county.setdefault(c, []).append(d)
        else:
            for c in coverage:
                by_county.setdefault(c, []).append(d)

    # Make sure every county appears in the dict, even if empty
    for c in COUNTIES_CANONICAL:
        by_county.setdefault(c, [])

    # By-the-numbers: report regional office coverage honestly.
    # total_attorneys counts only regional-office rows; statewide resources
    # get their own counter so users aren't misled by 7× inflation from the
    # "every county bucket" duplication.
    counties_with_listings = sum(1 for v in by_county.values() if v)

    conn = get_db()
    # Regional offices: active rows whose coverage is a real county list,
    # not the "*" statewide sentinel.
    regional_count = conn.execute(
        """
        SELECT COUNT(*) FROM attorney_referrals
        WHERE is_active = 1
          AND counties NOT IN ('["*"]', '[]')
          AND counties NOT LIKE '%"*%'
        """
    ).fetchone()[0]
    statewide_count_db = conn.execute(
        """
        SELECT COUNT(*) FROM attorney_referrals
        WHERE is_active = 1
          AND (counties = '["*"]' OR counties LIKE '%"*%')
        """
    ).fetchone()[0]
    conn.close()

    return render_template(
        'attorneys.html',
        current_year=datetime.now().year,
        by_county=by_county,
        counties_canonical=COUNTIES_CANONICAL,
        statewide_entries=statewide_entries,
        # For the by-the-numbers card: show REGIONAL count, not the inflated
        # total. Statewide gets a separate chip.
        total_attorneys=regional_count,
        total_counties=counties_with_listings,
        total_statewide=statewide_count_db,
        canonical_url=f'{BASE_URL}/attorneys',
        active_nav='resources_attorneys',
    )


@app.route('/treatment-centers')
def treatment_centers_directory():
    """Public directory of Montana addiction & mental-health resources.

    Editorial, content-only — no checkout, no Stripe, no lead capture. Mirrors
    /attorneys in shape and visual treatment. Statewide entries (988, MT 211,
    DPHHS, SAMHSA, IHS) appear in every page load; county-level SAP anchors
    populate the by_county grouping.
    """
    conn = get_db()
    ensure_treatment_center_schema(conn)
    rows = conn.execute(
        '''
        SELECT id, county, name, organization, phone, email, website,
               services, intake_url, blurb
        FROM treatment_centers
        WHERE is_active = 1
        ORDER BY
            CASE WHEN county = 'Statewide' THEN 0 ELSE 1 END,
            county ASC,
            sort_order ASC,
            name ASC
        '''
    ).fetchall()
    conn.close()

    by_county: dict = {}
    for r in rows:
        by_county.setdefault(r['county'], []).append(dict(r))

    statewide = by_county.get('Statewide', [])
    by_county.pop('Statewide', None)

    return render_template(
        'treatment_centers.html',
        current_year=datetime.now().year,
        statewide_entries=statewide,
        by_county=by_county,
        total_entries=len(rows),
        total_counties=len(by_county),
        canonical_url=f'{BASE_URL}/treatment-centers',
        active_nav='resources_treatment',
    )


@app.route('/resources')
def public_resources_index():
    """Editorial landing page that pairs /attorneys and /treatment-centers.

    Two-column layout: legal resources on the left, treatment/recovery on the
    right. Short — meant to be the human-readable index that shows a new user
    why these two directories exist and what they will and won't help with.
    """
    return render_template(
        'resources_index.html',
        current_year=datetime.now().year,
        canonical_url=f'{BASE_URL}/resources',
        active_nav='resources',
    )


# ---------------------------------------------------------------------------
# Public tip submission (/submit-a-tip)
# Anyone can submit a tip about a record, warrant, missing person, or other
# public-safety matter. Tips are queued for admin review.
# ---------------------------------------------------------------------------
TIP_CATEGORIES = [
    ('record_correction', 'A blotter record has an error'),
    ('warrant_clarification', 'A warrant status is wrong'),
    ('missing_person_update', 'I have information on a missing person'),
    ('court_case_update', 'Court case status has changed'),
    ('source_link', 'A source link is broken or moved'),
    ('safety_concern', 'A general public-safety concern'),
    ('other', 'Something else'),
]


@app.route('/submit-a-tip', methods=['GET', 'POST'])
def submit_a_tip():
    if request.method == 'POST':
        category = (request.form.get('category') or 'other').strip()[:40]
        subject = (request.form.get('subject') or '').strip()[:160]
        body = (request.form.get('body') or '').strip()[:4000]
        is_anonymous = 1 if request.form.get('is_anonymous') == 'on' else 0
        name = (request.form.get('name') or '').strip()[:120] or None
        email = (request.form.get('email') or '').strip()[:160].lower() or None
        phone = (request.form.get('phone') or '').strip()[:40] or None
        related_record_id = (request.form.get('related_record_id') or '').strip()[:20]
        related_warrant_id = (request.form.get('related_warrant_id') or '').strip()[:20]

        errors = []
        if category not in {c for c, _ in TIP_CATEGORIES}:
            errors.append('Invalid category.')
        if len(subject) < 4:
            errors.append('Subject is required (at least 4 characters).')
        if len(body) < 20:
            errors.append('Tip body is required (at least 20 characters).')
        if not is_anonymous and not email:
            errors.append('Email is required unless you check "submit anonymously".')

        # Best-effort id parse
        rec_id = int(related_record_id) if related_record_id.isdigit() else None
        war_id = int(related_warrant_id) if related_warrant_id.isdigit() else None

        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template(
                'submit_tip.html',
                current_year=datetime.now().year,
                categories=TIP_CATEGORIES,
                canonical_url=f'{BASE_URL}/submit-a-tip',
                form_data={
                    'category': category, 'subject': subject, 'body': body,
                    'is_anonymous': is_anonymous, 'name': name, 'email': email,
                    'phone': phone, 'related_record_id': related_record_id,
                    'related_warrant_id': related_warrant_id,
                },
            )

        ip = request.headers.get('X-Forwarded-For', '').split(',')[0].strip() or (
            request.remote_addr or ''
        )[:128]
        ua = (request.user_agent.string or '')[:500]

        conn = get_db()
        cur = conn.execute(
            '''
            INSERT INTO public_tips
              (category, subject, body, submitter_name, submitter_email,
               submitter_phone, is_anonymous, related_record_id, related_warrant_id,
               ip_address, user_agent)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''',
            (category, subject, body, name, email, phone, is_anonymous,
             rec_id, war_id, ip or None, ua or None),
        )
        tip_id = cur.lastrowid
        conn.commit()
        conn.close()

        # Best-effort admin notification (do not block the response on SMTP)
        try:
            from services.publishing.morning_briefing import send_email
            admin_email = (
                config.ADMIN_ALERT_EMAILS[0] if getattr(config, 'ADMIN_ALERT_EMAILS', None)
                else (getattr(config, 'EMAIL_USER', '') or 'support@mtblotter.com')
            )
            send_email(
                admin_email,
                f"[{category}] {subject}",
                (
                    f"<p><strong>New public tip submitted (#{tip_id})</strong></p>"
                    f"<p><strong>Category:</strong> {category}<br>"
                    f"<strong>Subject:</strong> {subject}</p>"
                    f"<p><strong>Body:</strong></p><blockquote>{body}</blockquote>"
                    f"<p><strong>Submitter:</strong> "
                    f"{'anonymous' if is_anonymous else (name or 'unknown')}"
                    f"{' &lt;' + email + '&gt;' if email else ''}"
                    f"{' · ' + phone if phone else ''}</p>"
                    f"<p><small>IP: {ip}<br>UA: {ua[:200]}</small></p>"
                ),
            )
        except Exception as e:
            current_app.logger.warning('tip notification email failed: %s', e)

        flash(
            f"Tip submitted. Reference number: #{tip_id}. "
            f"{'We have your email and may follow up.' if email else 'You submitted anonymously.'}",
            'success',
        )
        return redirect(url_for('submit_a_tip'))

    prefill = {
        'category': (request.args.get('category') or 'other')[:40],
        'subject': (request.args.get('subject') or '')[:160],
        'related_record_id': (request.args.get('record_id') or '')[:20],
        'related_warrant_id': (request.args.get('warrant_id') or '')[:20],
    }
    return render_template(
        'submit_tip.html',
        current_year=datetime.now().year,
        categories=TIP_CATEGORIES,
        canonical_url=f'{BASE_URL}/submit-a-tip',
        form_data=prefill,
    )


# v1 endpoints — each token-gated
app.add_url_rule('/api/v1/data/records', view_func=_api_v1_records, methods=['GET'])
app.add_url_rule('/api/v1/data/warrants', view_func=_api_v1_warrants, methods=['GET'])
app.add_url_rule('/api/v1/data/jail-bookings', view_func=_api_v1_jail_bookings, methods=['GET'])
app.add_url_rule('/api/v1/data/jail-wire', view_func=_api_v1_jail_wire, methods=['GET'])
app.add_url_rule('/api/v1/data/court-wire', view_func=_api_v1_court_wire, methods=['GET'])
app.add_url_rule('/api/v1/data/consumer-protection', view_func=_api_v1_consumer_protection, methods=['GET'])
app.add_url_rule('/api/v1/data/daily-brief', view_func=_api_v1_daily_brief, methods=['GET'])
app.add_url_rule('/api/v1/data/posts', view_func=_api_v1_posts, methods=['GET'])
app.add_url_rule('/api/v1/data/summary', view_func=_api_v1_summary, methods=['GET'])
app.add_url_rule('/api/v1/disposition/lookup', view_func=_api_v1_disposition_lookup, methods=['GET', 'POST'])


@app.route('/carousel')
def carousel_preview():
    """Unlinked preview of the TikTok carousel slides. Not indexed, not linked."""
    resp = app.make_response(render_template('carousel.html'))
    resp.headers['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.errorhandler(500)
def server_error(e):
    return render_template('500.html'), 500

if __name__ == "__main__":
    # Ensure directories exist
    os.makedirs(config.UPLOAD_DIR, exist_ok=True)
    os.makedirs(config.RECORDS_DIR, exist_ok=True)
    
    # Run on port 5000
    app.run(host='0.0.0.0', port=5000, debug=config.DEBUG)
