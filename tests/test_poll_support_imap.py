"""Regression tests for support-triage vs. county-blotter separation.

The support poller must not claim county jail rosters/media logs: those belong
to email_worker.py. HCSO/Havre send attachment-only bloters with empty bodies,
so the old body-only heuristic classified them as general FAQs and parked them
in INBOX.Support.Pending.
"""

import unittest
from email.message import EmailMessage

import poll_support_imap as poller


def _message(
    *,
    sender: str,
    subject: str,
    attachment: tuple[str, bytes] | None = None,
    body: str = "",
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "support@mtblotter.com"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<test-{abs(hash((sender, subject))) }@mtblotter.test>"
    msg.set_content(body)
    if attachment is not None:
        filename, payload = attachment
        maintype, subtype = filename.rsplit(".", 1)
        msg.add_attachment(
            payload,
            maintype="application",
            subtype=subtype,
            filename=filename,
        )
    return msg.as_bytes()


class CountyBlotterDetectionTests(unittest.TestCase):
    def test_hillso_docx_roster_with_empty_body_is_blotter(self):
        raw = _message(
            sender="Lucas Wettsch <wetsch@hillso.org>",
            subject="Jail Roster",
            attachment=("JAILROSTER.docx", b"dummy docx"),
        )
        msg = poller.message_from_bytes(raw)
        self.assertTrue(
            poller._looks_like_county_blotter(
                msg,
                "Jail Roster",
                "Lucas Wettsch <wetsch@hillso.org>",
                "wetsch@hillso.org",
            )
        )

    def test_havre_pdf_media_log_with_empty_body_is_blotter(self):
        raw = _message(
            sender="Morgan Williams <mwilliams@ci.havre.mt.us>",
            subject="MEDIA",
            attachment=("MEDIA.pdf", b"%PDF-1.4 dummy"),
        )
        msg = poller.message_from_bytes(raw)
        self.assertTrue(
            poller._looks_like_county_blotter(
                msg,
                "MEDIA",
                "Morgan Williams <mwilliams@ci.havre.mt.us>",
                "mwilliams@ci.havre.mt.us",
            )
        )

    def test_forwarded_docx_roster_from_generic_sender_is_blotter(self):
        raw = _message(
            sender="Some Colleague <colleague@example.com>",
            subject="Forwarding the Hill County jail roster",
            attachment=("JAILROSTER.docx", b"dummy docx"),
        )
        msg = poller.message_from_bytes(raw)
        self.assertTrue(
            poller._looks_like_roster_attachment(
                msg,
                "Forwarding the Hill County jail roster",
                "Some Colleague <colleague@example.com>",
            )
        )

    def test_generic_support_email_with_attachment_is_not_a_blotter(self):
        raw = _message(
            sender="Someone <person@example.com>",
            subject="Question about my record",
            attachment=("court_order.pdf", b"%PDF-1.4 dummy"),
            body="Please review the attached order.",
        )
        msg = poller.message_from_bytes(raw)
        self.assertFalse(
            poller._looks_like_county_blotter(
                msg,
                "Question about my record",
                "Someone <person@example.com>",
                "person@example.com",
            )
        )
        self.assertFalse(
            poller._looks_like_roster_attachment(
                msg,
                "Question about my record",
                "Someone <person@example.com>",
            )
        )


class SupportPollerSkipsBlottersTests(unittest.TestCase):
    class _FakeMail:
        def __init__(self) -> None:
            self.stores: list[tuple] = []

        def uid(self, command: str, *args) -> tuple[str, list[bytes]]:
            self.stores.append((command, args))
            return "OK", [b"OK"]

    def _run(self, raw: bytes) -> tuple[str, "_FakeMail"]:
        mail = self._FakeMail()
        outcome = poller._handle_raw(
            raw,
            num=b"1",
            dry_run=False,
            move=False,
            mail=mail,  # type: ignore[arg-type]
        )
        return outcome, mail

    def test_handle_raw_leaves_hillso_roster_for_email_worker(self):
        raw = _message(
            sender="Lucas Wettsch <wetsch@hillso.org>",
            subject="Jail Roster",
            attachment=("JAILROSTER.docx", b"dummy docx"),
        )
        outcome, mail = self._run(raw)
        self.assertEqual(outcome, "skipped_blotter")
        self.assertEqual(mail.stores[0][0], "STORE")

    def test_handle_raw_leaves_havre_media_log_for_email_worker(self):
        raw = _message(
            sender="Morgan Williams <mwilliams@ci.havre.mt.us>",
            subject="MEDIA",
            attachment=("MEDIA.pdf", b"%PDF-1.4 dummy"),
        )
        outcome, mail = self._run(raw)
        self.assertEqual(outcome, "skipped_blotter")
        self.assertEqual(mail.stores[0][0], "STORE")

    def test_handle_raw_still_triages_generic_support_email(self):
        raw = _message(
            sender="Someone <person@example.com>",
            subject="Question about my record",
            body="Can you check on my case?",
        )
        outcome, _mail = self._run(raw)
        self.assertNotEqual(outcome, "skipped_blotter")


if __name__ == "__main__":
    unittest.main()