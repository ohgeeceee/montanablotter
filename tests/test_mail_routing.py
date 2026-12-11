"""Tests for outcome-based mailbox filing (core/mail_routing + organizer)."""

import sys
import unittest
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import mail_routing  # noqa: E402
import mailbox_organizer  # noqa: E402


def _msg(subject="", sender="", attachment=None):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["Message-ID"] = f"<{abs(hash((subject, sender)))}@example.test>"
    msg.set_content("body")
    if attachment:
        msg.add_attachment(
            b"PK\x03\x04fake",
            maintype="application",
            subtype="octet-stream",
            filename=attachment,
        )
    return msg


class RoutingTests(unittest.TestCase):
    def test_bounce_is_filed_as_bounce_even_on_skip_path(self):
        msg = _msg("Undeliverable: request", "MAILER-DAEMON@pdx1.dreamhost.com")
        self.assertEqual(mail_routing.classify(msg, outcome="bounced"), "bounced")
        self.assertEqual(mail_routing.folder_for("bounced"), "INBOX.Processed.Bounced")

    def test_own_address_is_a_notification(self):
        msg = _msg("Scheduled job recovered", "support@mtblotter.com")
        self.assertEqual(mail_routing.classify(msg, outcome=None), "notification")
        self.assertEqual(mail_routing.folder_for("notification"), "INBOX.Notifications")

    def test_montana_blotter_subject_is_a_notification(self):
        msg = _msg("[Montana Blotter] Meetings source alerts", "alerts@example.com")
        self.assertEqual(mail_routing.classify(msg), "notification")

    def test_agency_address_without_attachment_needs_review(self):
        msg = _msg("Weekly report", "records@ci.havre.mt.us")
        self.assertEqual(mail_routing.classify(msg, outcome="unrelated"), "review")

    def test_vendor_mail_is_unrelated(self):
        msg = _msg("Welcome to Netflix", "info@account.netflix.com")
        self.assertEqual(mail_routing.classify(msg, outcome="unrelated"), "unrelated")
        self.assertEqual(mail_routing.folder_for("unrelated"), "INBOX.Processed.Unrelated")

    def test_public_correction_request_needs_review(self):
        # Not spam: a person asking for a correction must be read by a human.
        msg = _msg("Corrections Request", '"Joshua H. Stevens" <ystevens2000@yahoo.com>')
        self.assertEqual(mail_routing.classify(msg, outcome="unrelated"), "review")
        self.assertEqual(mail_routing.classify(msg), "review")

    def test_ingested_and_queued_keep_their_own_folders(self):
        msg = _msg("JAILROSTER", "reichl@hillso.org")
        self.assertEqual(mail_routing.classify(msg, outcome="ingested"), "ingested")
        self.assertEqual(mail_routing.classify(msg, outcome="queued"), "queued")
        self.assertEqual(mail_routing.folder_for("queued"), "INBOX.Processed.Pending")

    def test_failed_ingest_goes_to_review(self):
        msg = _msg("JAILROSTER", "reichl@hillso.org", attachment="JAILROSTER.docx")
        self.assertEqual(mail_routing.classify(msg, outcome="failed"), "review")

    def test_db_status_drives_reorganisation(self):
        msg = _msg("JAILROSTER", "reichl@hillso.org", attachment="JAILROSTER.docx")
        self.assertEqual(mail_routing.classify(msg, db_status="published"), "ingested")
        self.assertEqual(mail_routing.classify(msg, db_status="failed"), "review")
        self.assertEqual(mail_routing.classify(msg, db_status="idle"), "review")

    def test_attachment_without_db_row_counts_as_ingested(self):
        msg = _msg("media log", "someone@example.com", attachment="media log.pdf")
        self.assertEqual(mail_routing.classify(msg), "ingested")

    def test_unknown_outcome_rejects_typos(self):
        with self.assertRaises(ValueError):
            mail_routing.classify(_msg("x", "y@example.com"), outcome="ingestd")


class _FakeMail:
    """Minimal IMAP stub: UID SEARCH/FETCH/COPY/STORE over a dict of messages."""

    def __init__(self, messages: dict[bytes, bytes]):
        self.messages = messages
        self.copies: list[tuple[bytes, str]] = []
        self.deleted: list[bytes] = []
        self.expunged = False
        self.folders: list[str] = []

    def select(self, mailbox, readonly=False):
        return ("OK", [b""])

    def uid(self, command, *args):
        cmd = str(command).upper()
        if cmd == "SEARCH":
            return ("OK", [b" ".join(u for u in sorted(self.messages))])
        if cmd == "FETCH":
            return ("OK", [(b"1 (RFC822)", self.messages[args[0]])])
        if cmd == "COPY":
            self.copies.append((args[0], args[1]))
            return ("OK", [b""])
        if cmd == "STORE":
            self.deleted.append(args[0])
            return ("OK", [b""])
        raise AssertionError(f"unexpected uid command {command}")

    def create(self, folder):
        self.folders.append(folder)
        return ("OK", [b""])

    def expunge(self):
        self.expunged = True
        return ("OK", [b""])


class OrganizerTests(unittest.TestCase):
    def _payload(self):
        return {
            b"1": _msg("[Montana Blotter] job failed", "support@mtblotter.com").as_bytes(),
            b"2": _msg("Welcome to Netflix", "info@account.netflix.com").as_bytes(),
            b"3": _msg("JAILROSTER", "reichl@hillso.org", attachment="JAILROSTER.docx").as_bytes(),
            b"4": _msg("Undeliverable", "MAILER-DAEMON@dreamhost.com").as_bytes(),
        }

    def test_dry_run_reports_without_moving(self):
        fake = _FakeMail(self._payload())
        result = mailbox_organizer.organize_folder(fake, "INBOX.Processed", dry_run=True)
        self.assertEqual(result["scanned"], 4)
        self.assertEqual(fake.copies, [])
        self.assertEqual(fake.deleted, [])
        self.assertEqual(
            result["moved"],
            {
                "Site notification (self-sent)": 1,
                "Unrelated / no records content": 1,
                "Delivery failure (bounce)": 1,
            },
        )
        self.assertEqual(result["kept"], 1)  # the roster stays in Processed

    def test_apply_moves_each_message_to_its_folder(self):
        fake = _FakeMail(self._payload())
        result = mailbox_organizer.organize_folder(fake, "INBOX.Processed", dry_run=False)
        self.assertEqual(
            sorted(fake.copies),
            sorted([
                (b"1", "INBOX.Notifications"),
                (b"2", "INBOX.Processed.Unrelated"),
                (b"4", "INBOX.Processed.Bounced"),
            ]),
        )
        self.assertTrue(fake.expunged)
        self.assertEqual(result["kept"], 1)
        self.assertNotIn(b"3", fake.deleted)


if __name__ == "__main__":
    unittest.main()
