"""Automated lifecycle email cadence for reader subscriptions.

The cron job calls :func:`run_lifecycle` once per day.  Emails are sent only
after a successful SMTP send, and a dedupe row is written so retries and
overlapping runs cannot double-send.  All copy is generic: no raw records,
offender details, or subscriber PII beyond the recipient address.
"""

from __future__ import annotations

import logging
import smtplib
import sqlite3
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape

import config
from init_db import ensure_lifecycle_email_schema

logger = logging.getLogger(__name__)

PAID_PLANS = {'plus', 'pro', 'warrant_access'}
ACTIVE_STATUSES = {'active', 'trialing'}
ENDED_STATUSES = {'canceled', 'unpaid', 'incomplete', 'expired'}
BASE_URL = (getattr(config, 'BASE_URL', '') or 'https://mtblotter.com').rstrip('/')

PLAN_LABELS = {
    'plus': 'Blotter Plus',
    'pro': 'Blotter Pro',
    'warrant_access': 'Warrant Access',
}


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace('Z', '+00:00')
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(str(value)[:19], '%Y-%m-%d %H:%M:%S')
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _days_between(start: datetime | None, end: datetime) -> int:
    if start is None:
        return -1
    return (end.date() - start.date()).days


def _plan_label(plan: str) -> str:
    return PLAN_LABELS.get((plan or '').strip().lower(), 'your subscription')


def _due_stages(user: sqlite3.Row, now: datetime) -> list[tuple[str, str]]:
    """Return (stage, period_key) stages that are due for this user."""
    activated = _parse_dt(user['subscription_activated_at'])
    days = _days_between(activated, now)
    if days < 0:
        return []

    stages: list[tuple[str, str]] = []
    status = (user['subscription_status'] or '').strip().lower()

    if status in ACTIVE_STATUSES and user['is_subscribed']:
        if 0 <= days <= 1:
            stages.append(('welcome', 'welcome'))
        if 2 <= days <= 3:
            stages.append(('day2', '2'))
        if 7 <= days <= 14:
            stages.append(('day7', '7'))
        if days >= 28:
            # Monthly coverage note: one per 28-day cycle after activation.
            cycle = days // 28
            stages.append(('monthly', f'm{cycle}'))
    elif status in ENDED_STATUSES and user['subscription_canceled_at']:
        canceled = _parse_dt(user['subscription_canceled_at'])
        canceled_days = _days_between(canceled, now)
        if 30 <= canceled_days <= 60:
            stages.append(('winback', 'winback'))
    return stages


def _due_users(conn: sqlite3.Connection, now: datetime, limit: int = 100) -> list[sqlite3.Row]:
    """Paid/active and recently ended subscribers who could need an email."""
    rows = conn.execute(
        '''
        SELECT *
        FROM public_users
        WHERE is_active = 1
          AND TRIM(COALESCE(email, '')) <> ''
          AND INSTR(LOWER(email), '@') > 0
          AND (
                (is_subscribed = 1
                 AND subscriber_plan IN ('plus', 'pro', 'warrant_access')
                 AND subscription_status IN ('active', 'trialing')
                 AND COALESCE(subscription_activated_at, '') <> '')
             OR (subscription_status IN ('canceled', 'unpaid', 'incomplete', 'expired')
                 AND COALESCE(subscription_canceled_at, '') <> '')
          )
        ORDER BY COALESCE(subscription_activated_at, subscription_canceled_at) DESC
        LIMIT ?
        ''',
        (int(limit),),
    ).fetchall()
    return rows


def _already_sent(conn: sqlite3.Connection, email: str, stage: str, period_key: str) -> bool:
    row = conn.execute(
        'SELECT 1 FROM lifecycle_emails WHERE email = ? AND stage = ? AND period_key = ?',
        (email.strip().lower(), stage, period_key),
    ).fetchone()
    return row is not None


def _mark_sent(conn: sqlite3.Connection, email: str, stage: str, period_key: str, subject: str) -> None:
    conn.execute(
        '''
        INSERT INTO lifecycle_emails (email, stage, period_key, subject)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(email, stage, period_key) DO UPDATE SET
            subject = excluded.subject,
            sent_at = datetime('now')
        ''',
        (email.strip().lower(), stage, period_key, subject[:240]),
    )
    conn.commit()


def _email_body(user: sqlite3.Row, stage: str) -> tuple[str, str, str]:
    """Return subject, HTML, and plain text for one lifecycle email."""
    name = escape((user['display_name'] or 'there').strip() or 'there')
    email = (user['email'] or '').strip()
    plan = _plan_label(user['subscriber_plan'])
    county_text = (user['subscription_counties'] or '').strip()
    counties = ', '.join(part.strip() for part in county_text.split(',') if part.strip()) if county_text else 'your selected counties'
    account_url = f'{BASE_URL}/account'
    billing_url = f'{BASE_URL}/account/subscription'
    pricing_url = f'{BASE_URL}/pricing'
    observatory_url = f'{BASE_URL}/montana-observatory'

    if stage == 'welcome':
        subject = f'Welcome to {plan}'
        html = f'''
<!DOCTYPE html><html><body style="font-family:Georgia,serif;max-width:560px;margin:0 auto;padding:24px;color:#1E1B18;background:#fff;">
  <div style="border-bottom:3px solid #1E1B18;padding-bottom:12px;margin-bottom:20px;">
    <p style="font-family:'Courier New',monospace;font-size:11px;font-weight:bold;text-transform:uppercase;letter-spacing:0.15em;color:#888;margin:0;">Montana Blotter &middot; Welcome</p>
    <h1 style="font-size:24px;font-weight:bold;margin:8px 0 0;">Your access is active</h1>
  </div>
  <p>Hi {name},</p>
  <p>Thanks for subscribing to <strong>{plan}</strong>. You can now search Montana blotters, jail bookings, warrants, crashes, and court events across the state.</p>
  <p><strong>One next step:</strong> open your account and choose your counties and one alert. That is the fastest way to make the archive work for you.</p>
  <p style="margin:24px 0;"><a href="{account_url}" style="display:inline-block;background:#1E1B18;color:#fff;padding:12px 22px;text-decoration:none;font-weight:bold;font-size:14px;border-radius:6px;">Choose your counties &amp; alerts &rarr;</a></p>
  <p style="font-size:14px;line-height:1.6;color:#555;">If you are on a trial, your access is active until the trial ends. You can review or cancel anytime at <a href="{billing_url}">{billing_url}</a>.</p>
  <hr style="border:none;border-top:1px solid #eee;margin:24px 0;">
  <p style="font-size:12px;line-height:1.6;color:#777;">Questions? Reply to this email or visit <a href="{BASE_URL}/support">{BASE_URL}/support</a>.</p>
  <p style="font-size:11px;color:#aaa;font-family:'Courier New',monospace;">Montana Blotter &middot; <a href="{BASE_URL}/privacy">Privacy</a></p>
</body></html>'''.strip()
        text = f'''Hi {name},

Thanks for subscribing to {plan}. Your access is active.

One next step: open your account and choose your counties and one alert: {account_url}

If you are on a trial, access is active until the trial ends. Review or cancel anytime: {billing_url}

Questions? Reply to this email or visit {BASE_URL}/support.

Montana Blotter
'''
        return subject, html, text

    if stage == 'day2':
        subject = f'Get more out of {plan} in two minutes'
        html = f'''
<!DOCTYPE html><html><body style="font-family:Georgia,serif;max-width:560px;margin:0 auto;padding:24px;color:#1E1B18;background:#fff;">
  <div style="border-bottom:3px solid #1E1B18;padding-bottom:12px;margin-bottom:20px;">
    <p style="font-family:'Courier New',monospace;font-size:11px;font-weight:bold;text-transform:uppercase;letter-spacing:0.15em;color:#888;margin:0;">Montana Blotter &middot; Quick start</p>
    <h1 style="font-size:24px;font-weight:bold;margin:8px 0 0;">Three ways to get more value</h1>
  </div>
  <p>Hi {name},</p>
  <p>Your {plan} access is active. Here is the highest-value next step:</p>
  <ul style="font-size:15px;line-height:1.7;">
    <li><strong>Watchlists and saved searches</strong> — track names or keywords across your counties.</li>
    <li><strong>Deeper history</strong> — Plus keeps 12 months; Pro keeps the full archive.</li>
    <li><strong>Alerts</strong> — get a message when a county, person, or case changes.</li>
  </ul>
  <p style="margin:24px 0;"><a href="{account_url}" style="display:inline-block;background:#1E1B18;color:#fff;padding:12px 22px;text-decoration:none;font-weight:bold;font-size:14px;border-radius:6px;">Open your account &rarr;</a></p>
  <p style="font-size:13px;line-height:1.6;color:#555;">If you want statewide coverage or exports, compare plans here: <a href="{pricing_url}">{pricing_url}</a>.</p>
  <hr style="border:none;border-top:1px solid #eee;margin:24px 0;">
  <p style="font-size:11px;color:#aaa;font-family:'Courier New',monospace;">Montana Blotter &middot; <a href="{BASE_URL}/privacy">Privacy</a></p>
</body></html>'''.strip()
        text = f'''Hi {name},

Your {plan} access is active. Three high-value next steps:

1. Set up watchlists and saved searches.
2. Use deeper history: Plus keeps 12 months; Pro keeps the full archive.
3. Turn on alerts for the counties, people, or cases you follow.

Open your account: {account_url}

Compare plans: {pricing_url}

Montana Blotter
'''
        return subject, html, text

    if stage == 'day7':
        subject = f"What you're missing from {plan}"
        html = f'''
<!DOCTYPE html><html><body style="font-family:Georgia,serif;max-width:560px;margin:0 auto;padding:24px;color:#1E1B18;background:#fff;">
  <div style="border-bottom:3px solid #1E1B18;padding-bottom:12px;margin-bottom:20px;">
    <p style="font-family:'Courier New',monospace;font-size:11px;font-weight:bold;text-transform:uppercase;letter-spacing:0.15em;color:#888;margin:0;">Montana Blotter &middot; A note after a week</p>
    <h1 style="font-size:24px;font-weight:bold;margin:8px 0 0;">A better way to search across Montana</h1>
  </div>
  <p>Hi {name},</p>
  <p>A week in, the biggest jump usually comes from coverage rather than one more search. If you have been working across several counties, Pro gives you statewide alerts, the full archive, watchlists, saved searches, and CSV/PDF exports.</p>
  <p style="margin:24px 0;"><a href="{pricing_url}" style="display:inline-block;background:#1E1B18;color:#fff;padding:12px 22px;text-decoration:none;font-weight:bold;font-size:14px;border-radius:6px;">Compare plans &rarr;</a></p>
  <p style="font-size:14px;line-height:1.6;color:#555;">You can also explore the state-level data and county snapshots at <a href="{observatory_url}">{observatory_url}</a>.</p>
  <hr style="border:none;border-top:1px solid #eee;margin:24px 0;">
  <p style="font-size:11px;color:#aaa;font-family:'Courier New',monospace;">Montana Blotter &middot; <a href="{BASE_URL}/privacy">Privacy</a></p>
</body></html>'''.strip()
        text = f'''Hi {name},

A week in, the biggest jump usually comes from coverage rather than one more search. Pro adds statewide alerts, the full archive, watchlists, saved searches, and CSV/PDF exports.

Compare plans: {pricing_url}

Explore the state-level data: {observatory_url}

Montana Blotter
'''
        return subject, html, text

    if stage == 'monthly':
        subject = 'This month on Montana Blotter'
        html = f'''
<!DOCTYPE html><html><body style="font-family:Georgia,serif;max-width:560px;margin:0 auto;padding:24px;color:#1E1B18;background:#fff;">
  <div style="border-bottom:3px solid #1E1B18;padding-bottom:12px;margin-bottom:20px;">
    <p style="font-family:'Courier New',monospace;font-size:11px;font-weight:bold;text-transform:uppercase;letter-spacing:0.15em;color:#888;margin:0;">Montana Blotter &middot; Monthly note</p>
    <h1 style="font-size:24px;font-weight:bold;margin:8px 0 0;">What is new across the state</h1>
  </div>
  <p>Hi {name},</p>
  <p>This month's note is a quick tour of the state-level archive and the county snapshots: recent blotter activity, jail bookings, crash incidents, court events, and coverage/quality context.</p>
  <p style="margin:24px 0;"><a href="{observatory_url}" style="display:inline-block;background:#1E1B18;color:#fff;padding:12px 22px;text-decoration:none;font-weight:bold;font-size:14px;border-radius:6px;">Open the Montana observatory &rarr;</a></p>
  <p style="font-size:14px;line-height:1.6;color:#555;">Need to review your plan or counties? <a href="{billing_url}">Your subscription</a>.</p>
  <hr style="border:none;border-top:1px solid #eee;margin:24px 0;">
  <p style="font-size:11px;color:#aaa;font-family:'Courier New',monospace;">Montana Blotter &middot; <a href="{BASE_URL}/privacy">Privacy</a></p>
</body></html>'''.strip()
        text = f'''Hi {name},

This month's note is a quick tour of the state-level archive and county snapshots: recent blotter activity, jail bookings, crash incidents, court events, and coverage/quality context.

Open the Montana observatory: {observatory_url}

Review your subscription: {billing_url}

Montana Blotter
'''
        return subject, html, text

    # winback
    subject = "We'd like to keep your Montana records access"
    html = f'''
<!DOCTYPE html><html><body style="font-family:Georgia,serif;max-width:560px;margin:0 auto;padding:24px;color:#1E1B18;background:#fff;">
  <div style="border-bottom:3px solid #1E1B18;padding-bottom:12px;margin-bottom:20px;">
    <p style="font-family:'Courier New',monospace;font-size:11px;font-weight:bold;text-transform:uppercase;letter-spacing:0.15em;color:#888;margin:0;">Montana Blotter &middot; Winback</p>
    <h1 style="font-size:24px;font-weight:bold;margin:8px 0 0;">Your subscription has ended</h1>
  </div>
  <p>Hi {name},</p>
  <p>Your {plan} subscription is no longer active. If your work still needs Montana records, you can restart and keep your account history and saved searches.</p>
  <p style="margin:24px 0;"><a href="{pricing_url}" style="display:inline-block;background:#1E1B18;color:#fff;padding:12px 22px;text-decoration:none;font-weight:bold;font-size:14px;border-radius:6px;">Restart access &rarr;</a></p>
  <p style="font-size:13px;line-height:1.6;color:#555;">If you did not intend to cancel, reply to this email and we will help you get back in.</p>
  <hr style="border:none;border-top:1px solid #eee;margin:24px 0;">
  <p style="font-size:11px;color:#aaa;font-family:'Courier New',monospace;">Montana Blotter &middot; <a href="{BASE_URL}/privacy">Privacy</a></p>
</body></html>'''.strip()
    text = f'''Hi {name},

Your {plan} subscription is no longer active. If your work still needs Montana records, you can restart and keep your account history and saved searches.

Restart access: {pricing_url}

If you did not intend to cancel, reply to this email and we will help you get back in.

Montana Blotter
'''
    return subject, html, text

    return '', '', ''


def _send_email(to_addr: str, subject: str, html_body: str, text_body: str) -> bool:
    smtp_user = getattr(config, 'SMTP_USER', None) or getattr(config, 'EMAIL_USER', '')
    smtp_password = getattr(config, 'SMTP_PASSWORD', None) or getattr(config, 'EMAIL_PASSWORD', '')
    server = getattr(config, 'SMTP_SERVER', '')
    port = int(getattr(config, 'SMTP_PORT', 587) or 587)
    if not server or not smtp_user:
        logger.warning('lifecycle: SMTP not configured; skipping %s', to_addr)
        return False
    msg = MIMEMultipart('alternative')
    msg['Subject'] = subject
    msg['From'] = f'Montana Blotter <{smtp_user}>'
    msg['To'] = to_addr
    msg.attach(MIMEText(text_body, 'plain'))
    msg.attach(MIMEText(html_body, 'html'))
    try:
        with smtplib.SMTP(server, port, timeout=20) as smtp:
            smtp.starttls()
            smtp.login(smtp_user, smtp_password)
            smtp.sendmail(smtp_user, to_addr, msg.as_string())
        return True
    except Exception as exc:
        logger.warning('lifecycle: send to %s failed: %s', to_addr, exc)
        return False


def run_lifecycle(
    conn: sqlite3.Connection,
    sender=None,
    now: datetime | None = None,
    limit: int = 100,
    dry_run: bool = False,
) -> dict:
    """Send due lifecycle emails once and dedupe by (email, stage, period_key)."""
    ensure_lifecycle_email_schema(conn)
    now = now or datetime.now(timezone.utc)
    sender = sender or _send_email
    users = _due_users(conn, now, limit=limit)
    sent = 0
    skipped = 0
    failed = 0
    dry = []
    for user in users:
        email = (user['email'] or '').strip().lower()
        for stage, period_key in _due_stages(user, now):
            if _already_sent(conn, email, stage, period_key):
                skipped += 1
                continue
            subject, html_body, text_body = _email_body(user, stage)
            if dry_run:
                dry.append({'email': email, 'stage': stage, 'period_key': period_key, 'subject': subject})
                continue
            if sender(email, subject, html_body, text_body):
                _mark_sent(conn, email, stage, period_key, subject)
                sent += 1
            else:
                failed += 1
    if dry_run:
        conn.rollback()
        return {'dry_run': True, 'due': dry, 'sent': 0, 'skipped': skipped, 'failed': 0}
    return {'dry_run': False, 'sent': sent, 'skipped': skipped, 'failed': failed}
