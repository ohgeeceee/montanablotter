from email import message_from_string
import smtplib
import ssl
import sys
from datetime import datetime, UTC

sys.path.insert(0, "/opt/montanablotter")
import config

stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
mode = sys.argv[1] if len(sys.argv) > 1 else "bug"
if mode == "faq":
    subject = f"TEST FAQ {stamp} — please ignore"
    body = (
        "How often is the roster updated? This is an automated support test. "
        "Please ignore this message."
    )
else:
    subject = f"TEST bug report {stamp} — please ignore"
    body = (
        "This is an automated support test. The test page is broken and will not load. "
        "Please ignore this message."
    )

raw = (
    "From: Support Test <support-test@mtblotter.com>\r\n"
    "To: support@mtblotter.com\r\n"
    f"Subject: {subject}\r\n"
    f"Message-ID: <support-test-{stamp}@mtblotter.com>\r\n"
    "Content-Type: text/plain; charset=utf-8\r\n"
    "\r\n"
    f"{body}"
)
msg = message_from_string(raw)

context = ssl.create_default_context()
with smtplib.SMTP(config.SMTP_SERVER, int(config.SMTP_PORT), timeout=30) as smtp:
    smtp.ehlo()
    smtp.starttls(context=context)
    smtp.login(config.SMTP_USER, config.SMTP_PASSWORD)
    smtp.send_message(msg)
print("test message sent")