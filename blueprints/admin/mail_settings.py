"""Admin mail configuration.

Lets the site owner set outbound mail credentials from the admin UI instead of
editing .env by hand. Values are written to .env atomically and are never
echoed back into the page, the audit log, or the session.

Only a fixed allow-list of mail keys can be written.
"""

from __future__ import annotations

import os
import smtplib
import ssl
import stat
from pathlib import Path

from flask import flash, redirect, render_template, request, url_for
from flask_login import login_required

import config
from blueprints.admin import admin_bp, require_role, _log_admin_action
from utils.auth_constants import ADMIN_MANAGEMENT_ROLES

ENV_PATH = Path(__file__).resolve().parents[2] / ".env"

# The only keys this page may write. Anything else in the POST is ignored.
MAIL_KEYS = [
    "MB_SMTP_SERVER",
    "MB_SMTP_PORT",
    "MB_SMTP_USER",
    "MB_SMTP_PASSWORD",
    "MB_ROSTER_SMTP_SERVER",
    "MB_ROSTER_SMTP_PORT",
    "MB_ROSTER_SMTP_USER",
    "MB_ROSTER_SMTP_PASSWORD",
    # Inbound intake. County blotters and jail rosters arrive by email, so a
    # broken IMAP credential silently starves the whole records pipeline.
    "MB_EMAIL_USER",
    "MB_EMAIL_PASSWORD",
    "MB_IMAP_SERVER",
    "MB_IMAP_PORT",
]

# Secrets are shown only as a length, never as a value.
SECRET_KEYS = {
    "MB_SMTP_PASSWORD",
    "MB_ROSTER_SMTP_PASSWORD",
    "MB_EMAIL_PASSWORD",
}


def _read_env() -> dict:
    values = {}
    if not ENV_PATH.is_file():
        return values
    for line in ENV_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def _write_env(updates: dict) -> None:
    """Atomically update allow-listed keys, preserving file mode."""
    lines = []
    if ENV_PATH.is_file():
        lines = ENV_PATH.read_text(encoding="utf-8", errors="replace").splitlines()

    mode = stat.S_IMODE(ENV_PATH.stat().st_mode) if ENV_PATH.exists() else 0o600

    seen = set()
    out = []
    for line in lines:
        stripped = line.strip()
        key = stripped.partition("=")[0].strip() if "=" in stripped else ""
        if key in updates:
            out.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            out.append(line)
    for key, value in updates.items():
        if key not in seen:
            out.append(f"{key}={value}")

    tmp = ENV_PATH.with_suffix(".env.tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, ENV_PATH)


def _test_login(server: str, port: str, user: str, password: str) -> tuple[bool, str]:
    """Try an SMTP STARTTLS login. Never includes the password in the result."""
    if not server or not user or not password:
        return False, "server, user and password are all required"
    try:
        smtp = smtplib.SMTP(server, int(port or 587), timeout=20)
        smtp.starttls(context=ssl.create_default_context())
        try:
            smtp.login(user, password)
        finally:
            try:
                smtp.quit()
            except Exception:
                pass
        return True, "Authenticated"
    except smtplib.SMTPAuthenticationError as exc:
        return False, f"authentication rejected ({exc.smtp_code})"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:120]}"


def _test_imap_login(server: str, port: str, user: str, password: str) -> tuple[bool, str]:
    """Try an IMAP4 SSL login. Never includes the password in the result."""
    if not server or not user or not password:
        return False, "server, user and password are all required"
    try:
        import imaplib
        import ssl

        ctx = ssl.create_default_context()
        with imaplib.IMAP4_SSL(server, int(port or 993), ssl_context=ctx, timeout=20) as mail:
            mail.login(user, password)
            status, boxes = mail.list()
            count = len(boxes) if status == "OK" else 0
        return True, f"Authenticated ({count} folder(s))"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:120]}"


def _organize_inbound_mail(*, dry_run: bool):
    """Re-file consumed mail into outcome folders (shared with the CLI)."""
    from email_worker import EmailWorker
    import mailbox_organizer

    worker = EmailWorker()
    if not worker.accounts:
        raise RuntimeError("no inbound IMAP account is configured")
    return mailbox_organizer.organize_mailbox(worker, dry_run=dry_run)


_OVERVIEW_CACHE: dict = {"at": 0.0, "data": None}
_OVERVIEW_TTL_SECONDS = 60


def _mailbox_overview() -> dict:
    """Folder census + queue health for the inbound mailbox.

    Cached for a minute: an admin page refresh should not re-scan the whole
    mailbox, and the worker only runs every 15 minutes anyway.
    """
    import time

    from core import mail_routing

    now = time.time()
    if _OVERVIEW_CACHE["data"] and now - _OVERVIEW_CACHE["at"] < _OVERVIEW_TTL_SECONDS:
        return _OVERVIEW_CACHE["data"]

    overview = {
        "error": None,
        "account": "",
        "folders": [],
        "queue_depth": None,
        "queue_workers": None,
        "pipeline_mode": (os.getenv("MB_PIPELINE_MODE") or "queue").strip().lower(),
    }
    counts: dict = {}
    try:
        from email_worker import EmailWorker
        import mailbox_organizer

        worker = EmailWorker()
        if not worker.accounts:
            overview["error"] = "No inbound IMAP account configured (MB_EMAIL_USER / MB_EMAIL_PASSWORD)."
        else:
            account = worker.accounts[0]
            overview["account"] = f"{account.user} @ {account.server}"
            mail = worker._connect_imap(account)
            try:
                counts = {
                    row["folder"]: row["count"]
                    for row in mailbox_organizer.folder_census(mail)
                }
            finally:
                try:
                    mail.close()
                except Exception:
                    pass
                try:
                    mail.logout()
                except Exception:
                    pass
    except Exception as exc:
        overview["error"] = f"{type(exc).__name__}: {exc}"

    for kind, folder in mail_routing.folder_names().items():
        overview["folders"].append(
            {
                "kind": kind,
                "label": mail_routing.label(kind),
                "folder": folder,
                "count": counts.get(folder),
            }
        )

    try:
        from rq import Worker
        from core.queue_config import ingestion_q

        overview["queue_depth"] = len(ingestion_q)
        overview["queue_workers"] = len(Worker.all(queue=ingestion_q))
    except Exception:
        pass

    _OVERVIEW_CACHE["at"] = now
    _OVERVIEW_CACHE["data"] = overview
    return overview


@admin_bp.route("/system/mail", methods=["GET", "POST"])
@login_required
@require_role(*ADMIN_MANAGEMENT_ROLES)
def admin_mail_settings():
    current = _read_env()

    if request.method == "POST":
        action = (request.form.get("action") or "").strip()

        if action in ("organize_mail_dry_run", "organize_mail_apply"):
            apply = action == "organize_mail_apply"
            try:
                results = _organize_inbound_mail(dry_run=not apply)
            except Exception as exc:  # keep the page usable on IMAP failure
                flash(f"Could not organize the mailbox: {type(exc).__name__}: {exc}", "error")
                return redirect(url_for("admin.admin_mail_settings"))
            lines = []
            for result in results:
                moved = sum(result["moved"].values())
                verb = "moved" if apply else "would move"
                lines.append(
                    f"{result.get('account', '?')}:{result['folder']} — "
                    f"{result['scanned']} scanned, {verb} {moved}, kept {result['kept']}"
                )
            detail = "; ".join(lines) or "nothing to do"
            _log_admin_action(
                "mail.organize",
                target_type="mailbox",
                metadata={"dry_run": not apply, "results": results},
            )
            flash(
                ("Mailbox organized. " if apply else "Preview only — nothing moved. ") + detail,
                "success" if apply else "info",
            )
            return redirect(url_for("admin.admin_mail_settings"))

        if action == "test":
            ok, detail = _test_login(
                request.form.get("smtp_server", ""),
                request.form.get("smtp_port", "587"),
                request.form.get("smtp_user", ""),
                request.form.get("smtp_password", ""),
            )
            if ok:
                flash(f"SMTP test passed — {detail}.", "success")
            else:
                flash(f"SMTP test failed — {detail}.", "error")
            return redirect(url_for("admin.admin_mail_settings"))

        if action == "test_imap":
            ok, detail = _test_imap_login(
                request.form.get("imap_server", ""),
                request.form.get("imap_port", "993"),
                request.form.get("email_user", ""),
                request.form.get("email_password", ""),
            )
            if ok:
                flash(f"Inbound IMAP test passed — {detail}.", "success")
            else:
                flash(f"Inbound IMAP test failed — {detail}.", "error")
            return redirect(url_for("admin.admin_mail_settings"))

        updates = {}
        for key in MAIL_KEYS:
            raw = request.form.get(key)
            if raw is None:
                continue
            raw = raw.strip()
            # An empty secret field means "leave unchanged".
            if key in SECRET_KEYS and not raw and current.get(key):
                continue
            if key.endswith("_PORT"):
                if raw and not raw.isdigit():
                    flash(f"{key} must be a number.", "error")
                    return redirect(url_for("admin.admin_mail_settings"))
                raw = raw or "587"
            updates[key] = raw

        if not updates:
            flash("Nothing to save.", "info")
            return redirect(url_for("admin.admin_mail_settings"))

        try:
            _write_env(updates)
        except OSError as exc:
            flash(f"Could not write .env: {exc}", "error")
            return redirect(url_for("admin.admin_mail_settings"))

        _log_admin_action(
            "mail.settings.update",
            target_type="env",
            metadata={"keys": sorted(updates)},
        )
        # Config is read at process start, so a restart is required.
        flash(
            "Mail settings saved. Restart mtblotter for them to take effect "
            "(the password itself is never displayed).",
            "success",
        )
        return redirect(url_for("admin.admin_mail_settings"))

    fields = []
    for key in MAIL_KEYS:
        value = current.get(key, "")
        fields.append(
            {
                "key": key,
                "value": ("" if key in SECRET_KEYS else value),
                "secret": key in SECRET_KEYS,
                "set": bool(value),
                "length": len(value) if value else 0,
                "placeholder": "leave blank to keep current" if key in SECRET_KEYS else "",
            }
        )

    return render_template(
        "admin_mail_settings.html",
        fields=fields,
        env_path=str(ENV_PATH),
        mailbox=_mailbox_overview(),
        page_title="Mail Settings",
        current_year=2026,
    )
