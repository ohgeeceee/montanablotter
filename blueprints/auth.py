from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import smtplib
import urllib.parse
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from flask import Blueprint, flash, g, redirect, render_template, request, session, url_for
from flask_login import current_user

from db import get_db
import config


import requests

auth_bp = Blueprint('auth', __name__)

FACEBOOK_LOGIN_DISABLED_MESSAGE = 'Facebook login is temporarily unavailable.'

# Password reset tokens expire after 1 hour.
RESET_TOKEN_TTL_MINUTES = 60
# Rate-limit: max 3 reset requests per email per hour.
_RESET_RATE_LIMIT_MINUTES = 60
_RESET_RATE_LIMIT_COUNT = 3


def _jail_digest_counties(conn) -> list[str]:
    """Return counties that currently have a configured or ingested jail feed."""
    rows = conn.execute(
        '''
        SELECT county_name
        FROM (
            SELECT DISTINCT county_name FROM jail_booking_sources
            WHERE county_name IS NOT NULL AND trim(county_name) != ''
            UNION
            SELECT DISTINCT county_name FROM jail_bookings
            WHERE county_name IS NOT NULL AND trim(county_name) != ''
        )
        ORDER BY county_name
        '''
    ).fetchall()
    return [row['county_name'] for row in rows]


def _paid_jail_digest_plan(user_row) -> str:
    """Return plus/pro while a reader subscription retains paid access."""
    from services.monetization.paywall import normalize_plan

    if not user_row or not bool(user_row['is_subscribed']):
        return ''
    plan = normalize_plan(user_row['subscriber_plan'])
    status = (user_row['subscription_status'] or '').strip().lower()
    if plan in {'plus', 'pro'} and status in {'active', 'trialing', 'past_due'}:
        return plan
    return ''


def _hash_reset_token(token: str) -> str:
    """Return a SHA-256 hex digest of the raw reset token."""
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _generate_reset_token() -> str:
    """Generate a URL-safe random token for password reset emails."""
    return secrets.token_urlsafe(32)


def _record_reset_request(conn, public_user_id: int, token_hash: str, ip_address: str) -> None:
    """Store a new password reset token."""
    expires_at = datetime.utcnow() + timedelta(minutes=RESET_TOKEN_TTL_MINUTES)
    conn.execute(
        '''
        INSERT INTO password_reset_tokens (public_user_id, token_hash, expires_at, ip_address)
        VALUES (?, ?, ?, ?)
        ''',
        (public_user_id, token_hash, expires_at.isoformat(), ip_address),
    )


def _is_rate_limited(conn, public_user_id: int) -> bool:
    """Return True if this user has requested >= 3 tokens in the last hour."""
    since = (datetime.utcnow() - timedelta(minutes=_RESET_RATE_LIMIT_MINUTES)).isoformat()
    row = conn.execute(
        '''
        SELECT COUNT(*) AS c FROM password_reset_tokens
        WHERE public_user_id = ? AND created_at > ?
        ''',
        (public_user_id, since),
    ).fetchone()
    return bool(row and row['c'] >= _RESET_RATE_LIMIT_COUNT)


def _send_reset_email(to_address: str, reset_url: str) -> None:
    """Send the password reset email via project SMTP config."""
    smtp_user = getattr(config, 'SMTP_USER', config.EMAIL_USER)
    smtp_password = getattr(config, 'SMTP_PASSWORD', config.EMAIL_PASSWORD)
    if not smtp_user or not smtp_password:
        raise RuntimeError('SMTP is not configured')

    subject = 'Reset your Montana Blotter password'
    text_body = (
        f"Someone requested a password reset for your Montana Blotter account.\n\n"
        f"If this was you, use this link to set a new password:\n{reset_url}\n\n"
        f"This link expires in {RESET_TOKEN_TTL_MINUTES} minutes and can only be used once.\n\n"
        f"If you did not request a reset, you can safely ignore this email."
    )
    html_body = f'''
    <html>
    <body style="font-family: Arial, sans-serif; line-height: 1.5; color: #333;">
        <p>Someone requested a password reset for your Montana Blotter account.</p>
        <p>If this was you, click the button below to set a new password:</p>
        <p>
            <a href="{reset_url}" style="display: inline-block; padding: 12px 20px; background: #b45309; color: #fff; text-decoration: none; border-radius: 6px;">Reset password</a>
        </p>
        <p style="font-size: 13px; color: #666;">
            Or copy and paste this link into your browser:<br>
            <a href="{reset_url}">{reset_url}</a>
        </p>
        <p style="font-size: 13px; color: #666;">
            This link expires in {RESET_TOKEN_TTL_MINUTES} minutes and can only be used once.<br>
            If you did not request a reset, you can safely ignore this email.
        </p>
    </body>
    </html>
    '''

    msg = MIMEMultipart('alternative')
    msg['Subject'] = subject
    msg['From'] = smtp_user
    msg['To'] = to_address
    msg.attach(MIMEText(text_body, 'plain'))
    msg.attach(MIMEText(html_body, 'html'))

    with smtplib.SMTP(config.SMTP_SERVER, config.SMTP_PORT, timeout=20) as server:
        server.starttls()
        server.login(smtp_user, smtp_password)
        server.sendmail(smtp_user, to_address, msg.as_string())


def _facebook_app_id() -> str:
    return (config.FACEBOOK_APP_ID or '').strip()


def _facebook_app_secret() -> str:
    return (config.FACEBOOK_APP_SECRET or '').strip()


def _facebook_login_enabled() -> bool:
    # Temporarily disable Facebook auth even if credentials are configured.
    return False


def _facebook_oauth_url(state: str, redirect_uri: str) -> str:
    app_id = _facebook_app_id()
    scope = 'email,public_profile'
    return (
        f"https://www.facebook.com/{config.FACEBOOK_GRAPH_API_VERSION}/dialog/oauth"
        f"?client_id={app_id}"
        f"&redirect_uri={urllib.parse.quote(redirect_uri, safe='')}"  # noqa: F821
        f"&state={urllib.parse.quote(state, safe='')}"  # noqa: F821
        f"&scope={scope}"
    )


def _facebook_token_url(code: str, redirect_uri: str) -> str:
    app_id = _facebook_app_id()
    app_secret = _facebook_app_secret()
    return (
        f"https://graph.facebook.com/{config.FACEBOOK_GRAPH_API_VERSION}/oauth/access_token"
        f"?client_id={app_id}"
        f"&redirect_uri={urllib.parse.quote(redirect_uri, safe='')}"  # noqa: F821
        f"&client_secret={app_secret}"
        f"&code={urllib.parse.quote(code, safe='')}"  # noqa: F821
    )


def _facebook_me_url(access_token: str) -> str:
    fields = 'id,name,email'
    return (
        f"https://graph.facebook.com/{config.FACEBOOK_GRAPH_API_VERSION}/me"
        f"?fields={fields}"
        f"&access_token={urllib.parse.quote(access_token, safe='')}"  # noqa: F821
    )


def _get_or_create_public_user_from_facebook(facebook_id: str, email: str, name: str) -> dict:
    conn = get_db()
    try:
        # Try find by facebook_id first
        row = conn.execute(
            'SELECT * FROM public_users WHERE facebook_id = ?',
            (facebook_id,),
        ).fetchone()
        if row:
            # Update last_login_at
            conn.execute(
                "UPDATE public_users SET last_login_at = datetime('now') WHERE id = ?",
                (row['id'],),
            )
            conn.commit()
            return dict(row)

        # Try find by email and link
        if email:
            row = conn.execute(
                'SELECT * FROM public_users WHERE email = ?',
                (email.lower().strip(),),
            ).fetchone()
            if row:
                conn.execute(
                    'UPDATE public_users SET facebook_id = ?, last_login_at = datetime("now") WHERE id = ?',
                    (facebook_id, row['id']),
                )
                conn.commit()
                return dict(row)

        # Create new user
        display_name = (name or 'Facebook User').strip()[:120]
        cursor = conn.execute(
            '''
            INSERT INTO public_users (
                email, password_hash, display_name, subscription_counties,
                subscribe_digest, is_active, created_at, last_login_at, facebook_id
            ) VALUES (?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'), ?)
            ''',
            (
                (email or f'fb_{facebook_id}@placeholder.local').lower().strip(),
                '',  # no local password
                display_name,
                '',
                0,
                1,
                facebook_id,
            ),
        )
        conn.commit()
        new_id = cursor.lastrowid
        row = conn.execute('SELECT * FROM public_users WHERE id = ?', (new_id,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def _set_public_user_session(user_id: int) -> None:
    m = _app()
    m._set_public_user_session(user_id)


def _safe_next_url(raw_next: str | None, fallback: str = '/') -> str:
    m = _app()
    return m._safe_next_url(raw_next, fallback=fallback)


_UTM_KEYS = ('utm_source', 'utm_medium', 'utm_campaign', 'utm_content', 'utm_term')


def _clean_utm(value: str | None) -> str:
    return (value or '').strip()[:120]


def _registration_utms() -> dict[str, str]:
    """Return first-touch UTMs for a signup, preferring POST/query then session.

    Landing pages store the campaign values in the Flask session so a reader
    can click through to /county/<slug> and still register later. On the
    registration form, hidden fields win when present (e.g. a direct link).
    """
    stored = session.get('signup_utms') or {}
    source = request.form if request.method == 'POST' else request.args
    values = {key: _clean_utm(source.get(key) or stored.get(key)) for key in _UTM_KEYS}
    values['landing_slug'] = _clean_utm(
        source.get('landing_slug') or stored.get('landing_slug')
    )
    return values


def register_auth_blueprint(app):
    """Register the auth blueprint onto the Flask app."""
    app.register_blueprint(auth_bp)


def _app():
    import app as _app_module
    return _app_module


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@auth_bp.route('/register', methods=['GET', 'POST'])
def public_register():
    m = _app()
    if m._get_public_user():
        return redirect(m._safe_next_url(request.values.get('next'), fallback='/account'))

    conn = get_db()
    counties = m._all_subscription_counties(conn)
    next_url = m._safe_next_url(request.values.get('next'), fallback='/welcome')
    utm = _registration_utms()
    form_values = {
        'display_name': '',
        'email': '',
        'subscribe_digest': False,
        'selected_counties': [],
    }

    if request.method == 'POST':
        # reCAPTCHA v3 verification
        recaptcha_token = request.form.get('g-recaptcha-response', '')
        if not m.verify_recaptcha(recaptcha_token, action='register'):
            flash('Security verification failed. Please try again.', 'error')
            return render_template(
                'register.html',
                counties=counties,
                next_url=next_url,
                form_values=form_values,
                utm=utm,
                recaptcha_site_key=config.RECAPTCHA_SITE_KEY if config.RECAPTCHA_ENABLED else '',
                page_title='Create Account',
                meta_description='Create a Montana Blotter account to comment and manage email subscription preferences.',
                canonical_url=f'{m.BASE_URL}/register',
                og_title='Create Account | Montana Blotter',
                og_description='Create a Montana Blotter account to comment and manage email subscription preferences.',
                active_nav='register',
                current_year=datetime.now().year,
            )

        # Bot/abuse defense: cap registrations per network per hour. Anonymous
        # signup is the top-of-funnel conversion path, so it needs a guard rail
        # that does not depend on reCAPTCHA being configured. Reuses the
        # existing auth_login_attempts table (already keyed by ip_address) with
        # a dedicated marker username so it never mixes with admin logins.
        ip_address = (request.headers.get('X-Forwarded-For') or request.remote_addr or '').split(',')[0].strip()
        try:
            recent = conn.execute(
                '''SELECT COUNT(*) FROM auth_login_attempts
                   WHERE username = '__register__'
                     AND ip_address = ?
                     AND created_at >= datetime('now', '-1 hour')''',
                (ip_address,),
            ).fetchone()[0]
        except Exception:
            recent = 0
        if int(recent or 0) >= 5:
            flash('Too many accounts created from this network. Please try again later.', 'error')
            conn.close()
            return render_template(
                'register.html',
                counties=counties,
                next_url=next_url,
                form_values=form_values,
                utm=utm,
                recaptcha_site_key=config.RECAPTCHA_SITE_KEY if config.RECAPTCHA_ENABLED else '',
                page_title='Create Account',
                meta_description='Create a Montana Blotter account to comment and manage email subscription preferences.',
                canonical_url=f'{m.BASE_URL}/register',
                og_title='Create Account | Montana Blotter',
                og_description='Create a Montana Blotter account to comment and manage email subscription preferences.',
                active_nav='register',
                current_year=datetime.now().year,
            )

        display_name = (request.form.get('display_name') or '').strip()
        email = (request.form.get('email') or '').strip().lower()
        password = request.form.get('password') or ''
        confirm_password = request.form.get('confirm_password') or ''
        subscribe_digest = bool(request.form.get('subscribe_digest'))
        selected_counties = m._selected_counties_from_form()
        form_values = {
            'display_name': display_name,
            'email': email,
            'subscribe_digest': subscribe_digest,
            'selected_counties': selected_counties,
        }

        if len(display_name) < 2:
            flash('Choose a display name with at least 2 characters.', 'error')
        elif not email or '@' not in email:
            flash('Enter a valid email address.', 'error')
        elif len(password) < 8:
            flash('Use a password with at least 8 characters.', 'error')
        elif password != confirm_password:
            flash('Password confirmation does not match.', 'error')
        else:
            existing = conn.execute(
                'SELECT id FROM public_users WHERE email = ?',
                (email,),
            ).fetchone()
            if existing:
                flash('That email is already registered. Log in instead.', 'error')
            else:
                password_hash = m.bcrypt.generate_password_hash(password).decode('utf-8')
                cursor = conn.execute(
                    '''
                    INSERT INTO public_users (
                        email,
                        password_hash,
                        display_name,
                        subscription_counties,
                        subscribe_digest,
                        utm_source,
                        utm_medium,
                        utm_campaign,
                        utm_content,
                        utm_term,
                        landing_slug
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''',
                    (
                        email,
                        password_hash,
                        display_name[:120],
                        ','.join(selected_counties),
                        1 if subscribe_digest else 0,
                        utm['utm_source'],
                        utm['utm_medium'],
                        utm['utm_campaign'],
                        utm['utm_content'],
                        utm['utm_term'],
                        utm['landing_slug'],
                    ),
                )
                m._sync_public_user_subscription_from_donations(conn, cursor.lastrowid, email)
                digest_result = None
                if subscribe_digest:
                    # Double opt-in: create a pending subscriber and email a
                    # confirmation link instead of silently adding the address.
                    m._ensure_subscriber_schema(conn)
                    digest_result = m._start_digest_subscription(
                        conn,
                        email,
                        selected_counties,
                        source='account_registration',
                        user_id=cursor.lastrowid,
                        send_confirmation=True,
                    )
                    conn.execute(
                        'UPDATE public_users SET subscribe_digest = 1 WHERE id = ?',
                        (cursor.lastrowid,),
                    )
                conn.execute(
                    "UPDATE public_users SET last_login_at = datetime('now') WHERE id = ?",
                    (cursor.lastrowid,),
                )
                conn.commit()
                try:
                    conn.execute(
                        '''INSERT INTO auth_login_attempts (username, ip_address, success)
                           VALUES ('__register__', ?, 1)''',
                        (ip_address,),
                    )
                    conn.commit()
                except Exception:
                    pass
                m._set_public_user_session(cursor.lastrowid)
                if digest_result and digest_result.get('status') == 'pending':
                    flash(
                        'Account created. Check your email to confirm your free daily digest.',
                        'success',
                    )
                elif digest_result and not digest_result.get('sent'):
                    flash(
                        'Account created. We saved your digest request, but the confirmation email did not send. Try again from your account.',
                        'info',
                    )
                else:
                    flash('Account created. Your comments will enter moderation before they go live.', 'success')
                conn.close()
                if next_url not in ('/', '/welcome'):
                    return redirect('/welcome?next=' + urllib.parse.quote(next_url, safe=''))
                return redirect('/welcome')

    conn.close()
    return render_template(
        'register.html',
        counties=counties,
        next_url=next_url,
        form_values=form_values,
        utm=utm,
        recaptcha_site_key=config.RECAPTCHA_SITE_KEY if config.RECAPTCHA_ENABLED else '',
        page_title='Create Account',
        meta_description='Create a Montana Blotter account to comment and manage email subscription preferences.',
        canonical_url=f'{m.BASE_URL}/register',
        og_title='Create Account | Montana Blotter',
        og_description='Create a Montana Blotter account to comment and manage email subscription preferences.',
        active_nav='register',
        current_year=datetime.now().year,
    )


@auth_bp.route('/login', methods=['GET', 'POST'])
def public_login():
    m = _app()
    if m._get_public_user():
        return redirect(m._safe_next_url(request.values.get('next'), fallback='/account'))

    next_url = m._safe_next_url(request.values.get('next'), fallback='/account')
    email_value = (request.form.get('email') or request.args.get('email') or '').strip().lower()
    if request.method == 'POST':
        # reCAPTCHA v3 verification
        recaptcha_token = request.form.get('g-recaptcha-response', '')
        if not m.verify_recaptcha(recaptcha_token, action='login'):
            flash('Security verification failed. Please try again.', 'error')
            return render_template(
                'login.html',
                next_url=next_url,
                email_value=email_value,
                page_title='Log In',
                meta_description='Log in to your Montana Blotter account to comment and manage subscriptions.',
                canonical_url=f'{m.BASE_URL}/login',
                og_title='Log In | Montana Blotter',
                og_description='Log in to your Montana Blotter account to comment and manage subscriptions.',
                active_nav='login',
                current_year=datetime.now().year,
            )

        password = request.form.get('password') or ''
        conn = get_db()
        row = conn.execute(
            'SELECT * FROM public_users WHERE email = ?',
            (email_value,),
        ).fetchone()
        password_valid = bool(row and m.bcrypt.check_password_hash(row['password_hash'], password))
        is_active_account = bool(row and row['is_active'])
        if password_valid and is_active_account:
            m._sync_public_user_subscription_from_donations(conn, row['id'], email_value)
            conn.execute(
                'UPDATE public_users SET last_login_at = datetime(\'now\') WHERE id = ?',
                (row['id'],),
            )
            conn.commit()
            conn.close()
            m._set_public_user_session(row['id'])
            flash('Signed in successfully.', 'success')
            return redirect(next_url)
        conn.close()
        if password_valid and not is_active_account:
            flash('This account has been disabled.', 'error')
        else:
            flash('Invalid email or password.', 'error')

    return render_template(
        'login.html',
        next_url=next_url,
        email_value=email_value,
        page_title='Log In',
        meta_description='Log in to your Montana Blotter account to comment and manage subscriptions.',
        canonical_url=f'{m.BASE_URL}/login',
        og_title='Log In | Montana Blotter',
        og_description='Log in to your Montana Blotter account to comment and manage subscriptions.',
        active_nav='login',
        current_year=datetime.now().year,
    )


@auth_bp.route('/forgot-password', methods=['GET', 'POST'])
def public_forgot_password():
    m = _app()
    if m._get_public_user():
        return redirect('/')

    email_value = (request.form.get('email') or '').strip().lower()
    if request.method == 'POST':
        recaptcha_token = request.form.get('g-recaptcha-response', '')
        if not m.verify_recaptcha(recaptcha_token, action='forgot_password'):
            flash('Security verification failed. Please try again.', 'error')
            return render_template(
                'forgot_password.html',
                email_value=email_value,
                recaptcha_site_key=config.RECAPTCHA_SITE_KEY if config.RECAPTCHA_ENABLED else '',
                page_title='Forgot Password',
                meta_description='Reset your Montana Blotter account password.',
                canonical_url=f'{m.BASE_URL}/forgot-password',
                og_title='Forgot Password | Montana Blotter',
                og_description='Reset your Montana Blotter account password.',
                active_nav='login',
                current_year=datetime.now().year,
            )

        email = email_value
        conn = get_db()
        row = conn.execute(
            'SELECT id, email, is_active FROM public_users WHERE email = ?',
            (email,),
        ).fetchone()

        if row and row['is_active']:
            public_user_id = row['id']
            if _is_rate_limited(conn, public_user_id):
                conn.close()
                flash('Too many reset requests. Please wait before trying again.', 'error')
                return redirect(url_for('.public_forgot_password'))

            raw_token = _generate_reset_token()
            token_hash = _hash_reset_token(raw_token)
            ip_address = request.remote_addr or ''
            _record_reset_request(conn, public_user_id, token_hash, ip_address)
            conn.commit()
            conn.close()

            reset_url = f"{config.BASE_URL.rstrip('/')}/reset-password/{raw_token}"
            try:
                _send_reset_email(row['email'], reset_url)
            except Exception:
                # Don't expose whether the email failed vs succeeded.
                # Log the failure so ops can investigate.
                import logging
                logging.getLogger(__name__).exception('Failed to send password reset email to %s', email)

        # Same message regardless of whether the email exists — don't leak registered emails.
        flash('If an account exists for that email, a reset link has been sent.', 'success')
        return redirect(url_for('.public_forgot_password'))

    return render_template(
        'forgot_password.html',
        email_value=email_value,
        recaptcha_site_key=config.RECAPTCHA_SITE_KEY if config.RECAPTCHA_ENABLED else '',
        page_title='Forgot Password',
        meta_description='Reset your Montana Blotter account password.',
        canonical_url=f'{m.BASE_URL}/forgot-password',
        og_title='Forgot Password | Montana Blotter',
        og_description='Reset your Montana Blotter account password.',
        active_nav='login',
        current_year=datetime.now().year,
    )


@auth_bp.route('/reset-password/<token>', methods=['GET', 'POST'])
def public_reset_password(token: str):
    m = _app()
    if m._get_public_user():
        return redirect('/')

    conn = get_db()
    token_hash = _hash_reset_token(token)
    row = conn.execute(
        '''
        SELECT t.id, t.public_user_id, t.expires_at, t.used_at, u.email
        FROM password_reset_tokens t
        JOIN public_users u ON u.id = t.public_user_id
        WHERE t.token_hash = ?
        ''',
        (token_hash,),
    ).fetchone()

    now = datetime.utcnow()
    is_valid = bool(
        row
        and row['used_at'] is None
        and datetime.fromisoformat(row['expires_at']) > now
    )

    if request.method == 'POST':
        if not is_valid:
            conn.close()
            flash('This reset link is invalid or has expired. Please request a new one.', 'error')
            return redirect(url_for('.public_forgot_password'))

        new_password = request.form.get('new_password') or ''
        confirm_password = request.form.get('confirm_password') or ''

        if len(new_password) < 8:
            conn.close()
            flash('Password must be at least 8 characters.', 'error')
            return redirect(request.url)
        if new_password != confirm_password:
            conn.close()
            flash('Passwords do not match.', 'error')
            return redirect(request.url)

        new_hash = m.bcrypt.generate_password_hash(new_password).decode('utf-8')
        conn.execute('UPDATE public_users SET password_hash = ? WHERE id = ?', (new_hash, row['public_user_id']))
        conn.execute(
            'UPDATE password_reset_tokens SET used_at = ? WHERE id = ?',
            (now.isoformat(), row['id']),
        )
        conn.commit()
        conn.close()

        flash('Your password has been updated. You can now log in.', 'success')
        return redirect(url_for('.public_login'))

    conn.close()
    if not is_valid:
        flash('This reset link is invalid or has expired. Please request a new one.', 'error')
        return redirect(url_for('.public_forgot_password'))

    return render_template(
        'reset_password.html',
        token=token,
        page_title='Reset Password',
        meta_description='Set a new password for your Montana Blotter account.',
        canonical_url=f'{m.BASE_URL}/reset-password/{token}',
        og_title='Reset Password | Montana Blotter',
        og_description='Set a new password for your Montana Blotter account.',
        active_nav='login',
        current_year=datetime.now().year,
    )


@auth_bp.route('/logout')
def public_logout():
    m = _app()
    m._clear_public_user_session()
    flash('Signed out.', 'success')
    return redirect(m._safe_next_url(request.args.get('next'), fallback='/'))


def _account_activity(conn, public_user_id, limit=5):
    """Counts and recent items shown on the account/welcome control panel."""
    comment_count = conn.execute(
        'SELECT COUNT(*) FROM public_comments WHERE public_user_id = ?',
        (int(public_user_id),),
    ).fetchone()[0]
    pending_comment_count = conn.execute(
        "SELECT COUNT(*) FROM public_comments WHERE public_user_id = ? AND status = 'pending'",
        (int(public_user_id),),
    ).fetchone()[0]
    saved_count = conn.execute(
        'SELECT COUNT(*) FROM public_user_saved_posts WHERE public_user_id = ?',
        (int(public_user_id),),
    ).fetchone()[0]
    alert_profile_count = conn.execute(
        'SELECT COUNT(*) FROM user_alert_profiles WHERE user_id = ? AND is_active = 1',
        (int(public_user_id),),
    ).fetchone()[0]

    latest_comments = []
    for row in conn.execute(
        '''
        SELECT id, body, status, created_at, content_type, content_id
        FROM public_comments
        WHERE public_user_id = ?
        ORDER BY created_at DESC, id DESC
        LIMIT ?
        ''',
        (int(public_user_id), int(limit)),
    ):
        latest_comments.append(
            {
                'id': row['id'],
                'body': row['body'],
                'status': row['status'],
                'created_at': row['created_at'],
                'path': _app()._public_comment_target_path(
                    conn, row['content_type'], row['content_id']
                ),
            }
        )

    latest_saved_posts = []
    for row in conn.execute(
        '''
        SELECT p.id, p.title, p.county, p.incident_date, p.incident_type,
               s.created_at AS saved_at
        FROM public_user_saved_posts s
        JOIN posts p ON p.id = s.post_id
        WHERE s.public_user_id = ?
          AND COALESCE(p.audit_status, 'pending') = 'clean'
        ORDER BY s.created_at DESC, p.id DESC
        LIMIT ?
        ''',
        (int(public_user_id), int(limit)),
    ):
        latest_saved_posts.append(
            {
                'id': row['id'],
                'title': row['title'] or 'Untitled record',
                'county': row['county'] or '',
                'date': row['incident_date'] or row['created_at'] or '',
                'type': row['incident_type'] or '',
                'saved_at': row['saved_at'],
            }
        )

    return {
        'comment_count': int(comment_count or 0),
        'pending_comment_count': int(pending_comment_count or 0),
        'saved_count': int(saved_count or 0),
        'alert_profile_count': int(alert_profile_count or 0),
        'latest_comments': latest_comments,
        'latest_saved_posts': latest_saved_posts,
    }


def _is_recent_account(created_at, days=7):
    """True when the account was created within the onboarding window."""
    if not created_at:
        return False
    try:
        created = datetime.fromisoformat(str(created_at).replace(' ', 'T'))
    except ValueError:
        return False
    if created.tzinfo is not None:
        created = created.astimezone().replace(tzinfo=None)
    return (datetime.utcnow() - created).days <= days


@auth_bp.route('/welcome')
def public_welcome():
    """Post-registration home: a short setup checklist plus account shortcuts."""
    m = _app()
    public_user = m._get_public_user()
    if not public_user:
        return redirect(url_for('.public_login', next=request.path))

    conn = get_db()
    m._sync_public_user_subscription_from_donations(conn, public_user.id, public_user.email)
    refreshed_user = m._load_public_user(public_user.id, conn=conn)
    m._ensure_subscriber_schema(conn)
    digest_status = m._public_user_digest_status(conn, public_user.id)
    activity = _account_activity(conn, public_user.id)
    next_url = m._safe_next_url(request.args.get('next'), fallback='/')
    conn.close()
    g.public_user = refreshed_user

    return render_template(
        'welcome.html',
        account_user=refreshed_user,
        digest_status=digest_status,
        activity=activity,
        next_url=next_url,
        is_new_account=_is_recent_account(refreshed_user.created_at, days=7),
        page_title='Your Home',
        meta_description='Your Montana Blotter account home: setup checklist, saved items, alerts, and account shortcuts.',
        canonical_url=f'{m.BASE_URL}/welcome',
        og_title='Your Home | Montana Blotter',
        og_description='Finish setting up your Montana Blotter account and get back to the records you care about.',
        active_nav='account',
        noindex=True,
        current_year=datetime.now().year,
    )


@auth_bp.route('/dashboard')
def public_dashboard():
    m = _app()
    public_user = m._get_public_user()
    admin_user = current_user if getattr(current_user, 'is_authenticated', False) else None
    if not public_user and not admin_user:
        return redirect(url_for('.public_login', next=request.full_path))

    county = (request.args.get('county') or '').strip()[:80]
    q = (request.args.get('q') or '').strip()[:120]
    page = max(1, request.args.get('page', 1, type=int))
    per_page = 50

    conn = get_db()
    where = []
    params = []
    if county:
        where.append('records.county = ?')
        params.append(county)
    if q:
        term = f'%{q}%'
        where.append(
            '('
            'COALESCE(records.incident_type, \'\') LIKE ? OR '
            'COALESCE(records.incident, \'\') LIKE ? OR '
            'COALESCE(records.details, \'\') LIKE ? OR '
            'COALESCE(records.location, \'\') LIKE ? OR '
            'COALESCE(records.county, \'\') LIKE ?'
            ')'
        )
        params.extend([term, term, term, term, term])

    where_sql = f"WHERE {' AND '.join(where)}" if where else ''
    total = conn.execute(
        f'SELECT COUNT(*) FROM records {where_sql}',
        params,
    ).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)
    if page > total_pages:
        page = total_pages
    records = conn.execute(
        f'''
        SELECT records.*,
               COALESCE(blotters.filename, '') AS filename
        FROM records
        LEFT JOIN blotters ON records.blotter_id = blotters.id
        {where_sql}
        ORDER BY datetime(records.created_at) DESC, records.date DESC, records.id DESC
        LIMIT ? OFFSET ?
        ''',
        params + [per_page, (page - 1) * per_page],
    ).fetchall()
    county_rows = conn.execute(
        '''
        SELECT county, COUNT(*) AS record_count
        FROM records
        WHERE county IS NOT NULL AND trim(county) != ''
        GROUP BY county
        ORDER BY record_count DESC, county ASC
        LIMIT 16
        '''
    ).fetchall()
    conn.close()

    county_options = [row['county'] for row in county_rows]
    can_manage_uploads = bool(admin_user and getattr(admin_user, 'can_access_admin', False))
    can_view_full_details = can_manage_uploads or bool(public_user and getattr(public_user, 'is_subscribed', False))
    logout_url = '/admin/logout' if can_manage_uploads else '/logout'

    return render_template(
        'dashboard.html',
        county=county,
        q=q,
        page=page,
        per_page=per_page,
        records=records,
        total=total,
        total_pages=total_pages,
        county_options=county_options,
        can_manage_uploads=can_manage_uploads,
        can_view_full_details=can_view_full_details,
        logout_url=logout_url,
        public_user=public_user,
        current_year=datetime.now().year,
    )


@auth_bp.route('/login/facebook')
def facebook_login():
    """Initiate Facebook OAuth login."""
    if not _facebook_login_enabled():
        flash(FACEBOOK_LOGIN_DISABLED_MESSAGE, 'error')
        return redirect(url_for('.public_login'))

    next_url = _safe_next_url(request.args.get('next'), fallback='/')
    state_data = json.dumps({'next': next_url, 'nonce': secrets.token_urlsafe(16)})
    session['fb_oauth_state'] = state_data
    redirect_uri = f"{config.BASE_URL.rstrip('/')}/login/facebook/callback"
    return redirect(_facebook_oauth_url(state_data, redirect_uri))


@auth_bp.route('/login/facebook/callback')
def facebook_callback():
    """Handle Facebook OAuth callback."""
    if not _facebook_login_enabled():
        flash(FACEBOOK_LOGIN_DISABLED_MESSAGE, 'error')
        return redirect(url_for('.public_login'))

    error = request.args.get('error')
    if error:
        flash(f'Facebook login failed: {error}', 'error')
        return redirect(url_for('.public_login'))

    code = request.args.get('code', '')
    state = request.args.get('state', '')
    stored_state = session.pop('fb_oauth_state', None)

    if not code:
        flash('Facebook login was cancelled.', 'error')
        return redirect(url_for('.public_login'))

    if not stored_state or state != stored_state:
        flash('Invalid login state. Please try again.', 'error')
        return redirect(url_for('.public_login'))

    try:
        state_payload = json.loads(stored_state)
        next_url = state_payload.get('next', '/')
    except Exception:
        next_url = '/'

    redirect_uri = f"{config.BASE_URL.rstrip('/')}/login/facebook/callback"
    token_url = _facebook_token_url(code, redirect_uri)

    try:
        token_resp = requests.get(token_url, timeout=30)
        token_data = token_resp.json() if token_resp.content else {}
    except Exception as exc:
        flash(f'Failed to exchange Facebook token: {exc}', 'error')
        return redirect(url_for('.public_login'))

    access_token = token_data.get('access_token')
    if not access_token:
        err_msg = token_data.get('error', {}).get('message', 'Unknown error')
        flash(f'Facebook token exchange failed: {err_msg}', 'error')
        return redirect(url_for('.public_login'))

    # Fetch user profile
    me_url = _facebook_me_url(access_token)
    try:
        me_resp = requests.get(me_url, timeout=30)
        me_data = me_resp.json() if me_resp.content else {}
    except Exception as exc:
        flash(f'Failed to fetch Facebook profile: {exc}', 'error')
        return redirect(url_for('.public_login'))

    facebook_id = str(me_data.get('id', ''))
    email = (me_data.get('email') or '').strip().lower()
    name = (me_data.get('name') or '').strip()

    if not facebook_id:
        flash('Could not retrieve Facebook profile.', 'error')
        return redirect(url_for('.public_login'))

    user = _get_or_create_public_user_from_facebook(facebook_id, email, name)
    if not user.get('is_active'):
        flash('This account has been disabled.', 'error')
        return redirect(url_for('.public_login'))

    _set_public_user_session(user['id'])
    flash('Signed in with Facebook successfully.', 'success')
    return redirect(_safe_next_url(next_url, fallback='/'))


@auth_bp.route('/account')
def public_account():
    m = _app()
    public_user = m._get_public_user()
    if not public_user:
        return redirect(url_for('.public_login', next=request.path))

    conn = get_db()
    m._sync_public_user_subscription_from_donations(conn, public_user.id, public_user.email)
    refreshed_user = m._load_public_user(public_user.id, conn=conn)
    from init_db import ensure_jail_roster_digest_schema

    ensure_jail_roster_digest_schema(conn)
    m._ensure_subscriber_schema(conn)
    jail_digest_counties = _jail_digest_counties(conn)
    counties = sorted(set(m._all_subscription_counties(conn)) | set(jail_digest_counties))
    jail_digest_row = conn.execute(
        '''SELECT enabled, counties, last_checked_at, last_sent_at
           FROM jail_roster_digest_subscriptions WHERE public_user_id = ?''',
        (public_user.id,),
    ).fetchone()
    paid_jail_digest_plan = _paid_jail_digest_plan(
        conn.execute(
            '''SELECT is_subscribed, subscriber_plan, subscription_status
               FROM public_users WHERE id = ?''',
            (public_user.id,),
        ).fetchone()
    )
    jail_digest = dict(jail_digest_row) if jail_digest_row else {
        'enabled': 0,
        'counties': '',
        'last_checked_at': None,
        'last_sent_at': None,
    }
    jail_digest['county_list'] = [
        item.strip() for item in (jail_digest.get('counties') or '').split(',') if item.strip()
    ]
    digest_status = m._public_user_digest_status(conn, public_user.id)
    activity = _account_activity(conn, public_user.id)
    conn.commit()
    conn.close()
    g.public_user = refreshed_user

    has_warrant_access = (refreshed_user.subscriber_plan == 'warrant_access' and refreshed_user.is_subscribed)

    return render_template(
        'public_account.html',
        account_user=refreshed_user,
        counties=counties,
        digest_status=digest_status,
        has_warrant_access=has_warrant_access,
        jail_digest=jail_digest,
        jail_digest_counties=jail_digest_counties,
        jail_digest_plan=paid_jail_digest_plan,
        activity=activity,
        is_new_account=_is_recent_account(refreshed_user.created_at, days=7),
        page_title='Account',
        meta_description='Review your Montana Blotter account and subscriber access status.',
        canonical_url=f'{m.BASE_URL}/account',
        og_title='Account | Montana Blotter',
        og_description='Review your Montana Blotter account and subscriber access status.',
        active_nav='account',
        noindex=True,
        current_year=datetime.now().year,
    )


@auth_bp.route('/account/saved')
def public_account_saved():
    """List the daily posts a signed-in user has saved from the feed."""
    m = _app()
    public_user = m._get_public_user()
    if not public_user:
        return redirect(url_for('.public_login', next=request.path))

    page = max(1, request.args.get('page', 1, type=int))
    per_page = 24
    conn = get_db()
    total = conn.execute(
        '''
        SELECT COUNT(*)
        FROM public_user_saved_posts s
        JOIN posts p ON p.id = s.post_id
        WHERE s.public_user_id = ?
          AND COALESCE(p.audit_status, 'pending') = 'clean'
        ''',
        (public_user.id,),
    ).fetchone()[0]
    total_pages = max(1, (int(total) + per_page - 1) // per_page)
    if page > total_pages:
        page = total_pages
    rows = conn.execute(
        '''
        SELECT p.id, p.title, p.county, p.incident_date, p.incident_type,
               p.agency_name, p.created_at, s.created_at AS saved_at
        FROM public_user_saved_posts s
        JOIN posts p ON p.id = s.post_id
        WHERE s.public_user_id = ?
          AND COALESCE(p.audit_status, 'pending') = 'clean'
        ORDER BY s.created_at DESC, p.id DESC
        LIMIT ? OFFSET ?
        ''',
        (public_user.id, per_page, (page - 1) * per_page),
    ).fetchall()
    conn.close()
    g.public_user = public_user

    return render_template(
        'account_saved.html',
        saved_posts=rows,
        total=int(total),
        page=page,
        total_pages=total_pages,
        page_title='Saved Items',
        meta_description='Records you have saved while browsing Montana Blotter.',
        canonical_url=f'{m.BASE_URL}/account/saved',
        og_title='Saved Items | Montana Blotter',
        og_description='Review the Montana records and posts you have saved.',
        active_nav='account',
        noindex=True,
        current_year=datetime.now().year,
    )


@auth_bp.route('/account/saved/add/<int:post_id>', methods=['POST'])
def public_account_saved_add(post_id: int):
    """Save a clean daily report to the signed-in user's saved items."""
    m = _app()
    public_user = m._get_public_user()
    if not public_user:
        return redirect(url_for('.public_login', next=request.path))

    submitted_token = request.form.get('csrf_token') or ''
    expected_token = session.get('_csrf_token') or ''
    if not expected_token or not submitted_token or not hmac.compare_digest(expected_token, submitted_token):
        flash('Security token validation failed. Refresh the page and try again.', 'error')
        return redirect(f'/post/{post_id}')

    conn = get_db()
    post = conn.execute(
        "SELECT id FROM posts WHERE id = ? AND COALESCE(audit_status, 'pending') = 'clean'",
        (int(post_id),),
    ).fetchone()
    if not post:
        conn.close()
        flash('That report is no longer available.', 'error')
        return redirect('/account/saved')

    cursor = conn.execute(
        '''
        INSERT OR IGNORE INTO public_user_saved_posts (public_user_id, post_id)
        VALUES (?, ?)
        ''',
        (public_user.id, int(post_id)),
    )
    conn.commit()
    added = cursor.rowcount > 0
    conn.close()
    m._set_public_user_session(public_user.id)
    return_to = m._safe_next_url(
        request.form.get('next'), fallback=f'/post/{post_id}'
    )
    if added:
        flash('Report saved to your saved items.', 'success')
    else:
        flash('That report is already in your saved items.', 'info')
    return redirect(return_to)


@auth_bp.route('/account/saved/<int:post_id>/remove', methods=['POST'])
def public_account_saved_remove(post_id: int):
    """Remove one saved item from the signed-in user's list."""
    m = _app()
    public_user = m._get_public_user()
    if not public_user:
        return redirect(url_for('.public_login', next='/account/saved'))

    submitted_token = request.form.get('csrf_token') or ''
    expected_token = session.get('_csrf_token') or ''
    if not expected_token or not submitted_token or not hmac.compare_digest(expected_token, submitted_token):
        flash('Security token validation failed. Refresh the page and try again.', 'error')
        return redirect('/account/saved')

    conn = get_db()
    conn.execute(
        'DELETE FROM public_user_saved_posts WHERE public_user_id = ? AND post_id = ?',
        (public_user.id, int(post_id)),
    )
    conn.commit()
    conn.close()
    m._set_public_user_session(public_user.id)
    flash('Removed from your saved items.', 'success')
    return redirect('/account/saved')


@auth_bp.route('/account/comments')
def public_account_comments():
    """List every comment submitted by the signed-in user, with moderation state."""
    m = _app()
    public_user = m._get_public_user()
    if not public_user:
        return redirect(url_for('.public_login', next=request.path))

    page = max(1, request.args.get('page', 1, type=int))
    per_page = 25
    conn = get_db()
    total = conn.execute(
        'SELECT COUNT(*) FROM public_comments WHERE public_user_id = ?',
        (public_user.id,),
    ).fetchone()[0]
    total_pages = max(1, (int(total) + per_page - 1) // per_page)
    if page > total_pages:
        page = total_pages
    rows = conn.execute(
        '''
        SELECT id, body, status, created_at, content_type, content_id
        FROM public_comments
        WHERE public_user_id = ?
        ORDER BY created_at DESC, id DESC
        LIMIT ? OFFSET ?
        ''',
        (public_user.id, per_page, (page - 1) * per_page),
    ).fetchall()
    comments = []
    for row in rows:
        comments.append(
            {
                'id': row['id'],
                'body': row['body'],
                'status': row['status'],
                'created_at': row['created_at'],
                'path': _app()._public_comment_target_path(
                    conn, row['content_type'], row['content_id']
                ),
            }
        )
    conn.close()
    g.public_user = public_user

    return render_template(
        'account_comments.html',
        comments=comments,
        total=int(total),
        page=page,
        total_pages=total_pages,
        page_title='Your Comments',
        meta_description='Comments you have submitted on Montana Blotter and their moderation status.',
        canonical_url=f'{m.BASE_URL}/account/comments',
        og_title='Your Comments | Montana Blotter',
        og_description='Review your comment submissions and moderation status.',
        active_nav='account',
        noindex=True,
        current_year=datetime.now().year,
    )


@auth_bp.route('/account/update-name', methods=['POST'])
def public_account_update_name():
    m = _app()
    public_user = m._get_public_user()
    if not public_user:
        return redirect(url_for('.public_login', next='/account'))

    display_name = (request.form.get('display_name') or '').strip()
    if len(display_name) < 2:
        flash('Display name must be at least 2 characters.', 'error')
        return redirect('/account#name-settings')
    if len(display_name) > 120:
        flash('Display name must be 120 characters or fewer.', 'error')
        return redirect('/account#name-settings')

    conn = get_db()
    conn.execute(
        'UPDATE public_users SET display_name = ? WHERE id = ?',
        (display_name[:120], public_user.id),
    )
    conn.commit()
    conn.close()
    m._set_public_user_session(public_user.id)
    flash('Display name updated.', 'success')
    return redirect('/account#name-settings')


@auth_bp.route('/account/update-counties', methods=['POST'])
def public_account_update_counties():
    m = _app()
    public_user = m._get_public_user()
    if not public_user:
        return redirect(url_for('.public_login', next='/account'))

    selected = m._selected_counties_from_form()

    conn = get_db()
    valid_counties = set(m._all_subscription_counties(conn))
    invalid = [c for c in selected if c not in valid_counties]
    if invalid:
        conn.close()
        flash('One or more county values were invalid.', 'error')
        return redirect('/account#digest')

    conn.execute(
        'UPDATE public_users SET subscription_counties = ? WHERE id = ?',
        (','.join(selected), public_user.id),
    )
    m._sync_public_user_digest_counties(conn, public_user.id, selected)
    conn.commit()
    digest_status = m._public_user_digest_status(conn, public_user.id)
    conn.close()
    m._set_public_user_session(public_user.id)
    if digest_status['status'] == 'pending':
        flash('Digest counties updated. Check your email to confirm your subscription.', 'info')
    elif digest_status['status'] == 'unsubscribed':
        flash('Digest counties updated. You are not subscribed to the daily digest yet.', 'info')
    else:
        flash('Digest counties updated.', 'success')
    return redirect('/account#digest')


@auth_bp.route('/account/update-digest-subscription', methods=['POST'])
def public_account_update_digest_subscription():
    """Toggle the free daily digest with a confirmation email for new opt-ins."""
    m = _app()
    public_user = m._get_public_user()
    if not public_user:
        return redirect(url_for('.public_login', next='/account'))

    conn = get_db()
    enabled = (request.form.get('enabled') or '') == '1'
    result = m._set_public_user_digest(conn, public_user.id, enabled, counties=None)
    conn.commit()
    conn.close()
    m._set_public_user_session(public_user.id)
    if enabled:
        if result.get('status') == 'subscribed':
            flash('You are subscribed to the daily digest.', 'success')
        elif result.get('sent'):
            flash('Check your email to confirm your daily digest subscription.', 'info')
        else:
            flash('We saved your digest subscription, but could not send the confirmation email. Please try again.', 'error')
    else:
        flash('Daily digest unsubscribed.', 'success')
    return redirect('/account#digest')


@auth_bp.route('/account/update-jail-roster-digest', methods=['POST'])
def public_account_update_jail_roster_digest():
    """Save the paid daily jail-roster email preference."""
    m = _app()
    public_user = m._get_public_user()
    if not public_user:
        return redirect(url_for('.public_login', next='/account'))

    from init_db import ensure_jail_roster_digest_schema

    enabled = (request.form.get('enabled') or '') == '1'
    scope = (request.form.get('scope') or 'selected').strip().lower()
    selected = []
    for county in request.form.getlist('jail_counties'):
        value = (county or '').strip()
        if value and value not in selected:
            selected.append(value)

    conn = get_db()
    ensure_jail_roster_digest_schema(conn)
    user_row = conn.execute(
        '''SELECT is_subscribed, subscriber_plan, subscription_status
           FROM public_users WHERE id = ? AND COALESCE(is_active, 1) = 1''',
        (public_user.id,),
    ).fetchone()
    plan = _paid_jail_digest_plan(user_row)

    if enabled and not plan:
        conn.close()
        flash('Daily jail-roster emails require a paid Plus or Pro subscription.', 'error')
        return redirect('/pricing')

    valid_counties = set(_jail_digest_counties(conn))
    if any(county not in valid_counties for county in selected):
        conn.close()
        flash('One or more jail-roster county values were invalid.', 'error')
        return redirect('/account#jail-roster-digest')

    if plan == 'plus' and enabled and not selected:
        conn.close()
        flash('Plus subscribers must select at least one county.', 'error')
        return redirect('/account#jail-roster-digest')
    if plan == 'plus' and len(selected) > 5:
        conn.close()
        flash('Plus includes daily jail-roster emails for up to five counties.', 'error')
        return redirect('/account#jail-roster-digest')

    statewide = plan == 'pro' and scope == 'statewide'
    counties_value = '' if statewide else ','.join(selected)
    conn.execute(
        '''
        INSERT INTO jail_roster_digest_subscriptions (public_user_id, enabled, counties)
        VALUES (?, ?, ?)
        ON CONFLICT(public_user_id) DO UPDATE SET
            enabled = excluded.enabled,
            counties = excluded.counties,
            updated_at = datetime('now')
        ''',
        (public_user.id, int(enabled), counties_value),
    )
    conn.commit()
    conn.close()
    flash('Daily jail-roster email settings updated.', 'success')
    return redirect('/account#jail-roster-digest')


@auth_bp.route('/account/update-password', methods=['POST'])
def public_account_update_password():
    m = _app()
    public_user = m._get_public_user()
    if not public_user:
        return redirect(url_for('.public_login', next='/account'))

    current_password = request.form.get('current_password') or ''
    new_password = request.form.get('new_password') or ''
    confirm_password = request.form.get('confirm_password') or ''

    conn = get_db()
    row = conn.execute(
        'SELECT password_hash FROM public_users WHERE id = ?',
        (public_user.id,),
    ).fetchone()

    if not row or not m.bcrypt.check_password_hash(row['password_hash'], current_password):
        conn.close()
        flash('Current password is incorrect.', 'error')
        return redirect('/account#password-settings')

    if len(new_password) < 8:
        conn.close()
        flash('New password must be at least 8 characters.', 'error')
        return redirect('/account#password-settings')

    if new_password != confirm_password:
        conn.close()
        flash('New passwords do not match.', 'error')
        return redirect('/account#password-settings')

    new_hash = m.bcrypt.generate_password_hash(new_password).decode('utf-8')
    conn.execute(
        'UPDATE public_users SET password_hash = ? WHERE id = ?',
        (new_hash, public_user.id),
    )
    conn.commit()
    conn.close()
    flash('Password changed successfully.', 'success')
    return redirect('/account#password-settings')


@auth_bp.route('/account/subscription')
def public_account_subscription():
    """Plan/status page with self-service cancel/resume and billing links."""
    m = _app()
    public_user = m._get_public_user()
    if not public_user:
        return redirect(url_for('.public_login', next=request.full_path))

    conn = get_db()
    try:
        events = conn.execute(
            '''SELECT event_type, created_at FROM subscription_events
               WHERE user_id = ?
               ORDER BY datetime(created_at) DESC, id DESC LIMIT 20''',
            (public_user.id,),
        ).fetchall()
    finally:
        conn.close()

    stripe_subscription = None
    if public_user.stripe_subscription_id:
        import logging
        import stripe
        keys = m._stripe_keys()
        stripe.api_key = keys['secret_key']
        try:
            sub = stripe.Subscription.retrieve(public_user.stripe_subscription_id)
            stripe_subscription = {
                'id': public_user.stripe_subscription_id,
                'status': sub.get('status'),
                'current_period_end': sub.get('current_period_end'),
                'cancel_at_period_end': bool(sub.get('cancel_at_period_end')),
                'canceled_at': sub.get('canceled_at'),
            }
        except Exception:
            logging.getLogger(__name__).exception(
                'Could not load Stripe subscription %s',
                public_user.stripe_subscription_id,
            )

    return render_template(
        'account_subscription.html',
        account_user=public_user,
        stripe_subscription=stripe_subscription,
        events=events,
        page_title='Subscription & Billing',
        meta_description='Manage your Montana Blotter subscription and billing.',
        canonical_url=f'{m.BASE_URL}/account/subscription',
        active_nav='account',
        current_year=datetime.now().year,
    )


@auth_bp.route('/account/subscription/cancel', methods=['POST'])
def public_account_subscription_cancel():
    """Schedule cancellation at the end of the current billing period."""
    m = _app()
    public_user = m._get_public_user()
    if not public_user:
        return redirect(url_for('.public_login', next='/account'))
    subscription_id = (public_user.stripe_subscription_id or '').strip()
    if not subscription_id:
        flash('No subscription found on this account yet.', 'error')
        return redirect('/account/subscription')

    import logging
    import stripe
    keys = m._stripe_keys()
    stripe.api_key = keys['secret_key']
    try:
        stripe.Subscription.modify(subscription_id, cancel_at_period_end=True)
        flash('Your subscription will cancel at the end of the current billing period.', 'success')
    except Exception:
        logging.getLogger(__name__).exception(
            'Could not cancel subscription %s', subscription_id)
        flash('We could not cancel that subscription right now. Please use “Manage billing” or reply to our emails.', 'error')
    return redirect('/account/subscription')


@auth_bp.route('/account/subscription/resume', methods=['POST'])
def public_account_subscription_resume():
    """Resume a subscription that was canceled at period end."""
    m = _app()
    public_user = m._get_public_user()
    if not public_user:
        return redirect(url_for('.public_login', next='/account'))
    subscription_id = (public_user.stripe_subscription_id or '').strip()
    if not subscription_id:
        flash('No subscription found on this account yet.', 'error')
        return redirect('/account/subscription')

    import logging
    import stripe
    keys = m._stripe_keys()
    stripe.api_key = keys['secret_key']
    try:
        stripe.Subscription.modify(subscription_id, cancel_at_period_end=False)
        flash('Your subscription has been resumed.', 'success')
    except Exception:
        logging.getLogger(__name__).exception(
            'Could not resume subscription %s', subscription_id)
        flash('We could not resume that subscription right now. Please use “Manage billing” or reply to our emails.', 'error')
    return redirect('/account/subscription')
