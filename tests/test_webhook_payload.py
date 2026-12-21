import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
import support_triage as st

captured = {}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("content-length", 0))
        captured["body"] = self.rfile.read(length).decode("utf-8")
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def test_webhook_payload():
    # Hermetic: use a temp DB so this never writes a ticket to production, and
    # restore the configured path afterwards so other tests see the real one.
    original_db = config.DB_PATH
    tmp_db = tempfile.NamedTemporaryFile(prefix="mb-webhook-", suffix=".db", delete=False)
    tmp_db.close()
    config.DB_PATH = tmp_db.name
    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        os.environ["MB_SUPPORT_DISCORD_WEBHOOK"] = f"http://127.0.0.1:{port}/webhook"
        ticket = st.latest_ticket("pending_review")
        if ticket is None:
            ticket_id = st.log_ticket(
                channel="test",
                sender_handle="ci",
                category="spam_or_abuse",
                urgency="low",
                summary="CI webhook payload test",
                raw_message="Seeded by tests/test_webhook_payload.py.",
                status="pending_review",
                external_id="ci-webhook-payload",
            )
            ticket = st.get_ticket(ticket_id)
        assert ticket is not None, "could not seed a pending_review ticket"
        ok = st.post_discord(ticket)
        assert ok, "Discord webhook post failed"
        payload = json.loads(captured["body"])
        assert "CI webhook payload test" in json.dumps(payload)
        print("ticket:", ticket["id"], ticket["category"], ticket["urgency"], ticket["status"])
        print("posted:", ok)
        print("payload:", json.dumps(payload, indent=2)[:2000])
    finally:
        server.shutdown()
        os.unlink(tmp_db.name)
        config.DB_PATH = original_db