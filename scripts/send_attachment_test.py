import os
from email.message import EmailMessage
import smtplib
import ssl
import sys
from datetime import datetime, UTC

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config

stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
pdf = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF\n"
)

msg = EmailMessage()
msg["From"] = "Support Test <support-test@mtblotter.com>"
msg["To"] = "support@mtblotter.com"
msg["Subject"] = f"TEST removal with attachment {stamp} — please ignore"
msg["Message-ID"] = f"<support-test-att-{stamp}@mtblotter.com>"
msg.set_content(
    "Please remove my name from the site. I have a court order attached. "
    "This is an automated support test. Please ignore this message."
)
msg.add_attachment(pdf, maintype="application", subtype="pdf", filename="court_order.pdf")

context = ssl.create_default_context()
with smtplib.SMTP(config.SMTP_SERVER, int(config.SMTP_PORT), timeout=30) as smtp:
    smtp.ehlo()
    smtp.starttls(context=context)
    smtp.login(config.SMTP_USER, config.SMTP_PASSWORD)
    smtp.send_message(msg)
print("attachment test sent")