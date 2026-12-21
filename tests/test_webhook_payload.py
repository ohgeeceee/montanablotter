import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, "/opt/montanablotter")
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


server = HTTPServer(("127.0.0.1", 8099), Handler)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()

os.environ["MB_SUPPORT_DISCORD_WEBHOOK"] = "http://127.0.0.1:8099/webhook"
ticket = st.latest_ticket("pending_review")
print("ticket:", ticket["id"] if ticket else None, ticket["category"] if ticket else None, ticket["urgency"] if ticket else None, ticket["status"] if ticket else None)
if not ticket:
    server.shutdown()
    raise SystemExit(1)
ok = st.post_discord(ticket)
print("posted:", ok)
print("payload:", json.dumps(json.loads(captured["body"]), indent=2)[:2000])
server.shutdown()